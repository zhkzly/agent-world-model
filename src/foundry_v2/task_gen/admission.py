"""Convert public plans into screened blueprints using measured sandbox effects."""

import json
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, cast

from foundry_v2 import types
from foundry_v2.env_gen.loader import LoadedEnvironment, episode_workspace, workspace_texts
from foundry_v2.env_gen.mechanism_graph import Table, build_static_mechanism_graph, distinct_roles
from foundry_v2.episodes import EpisodeRecord, PolicyTurn, TurnCall
from foundry_v2.proxy import FaultProxy, FaultRule, LedgerEntry
from foundry_v2.runner import DriverCall, DriverDecision, ScriptedDriver
from foundry_v2.snapshot import RowChange, WorkspaceChange, WorkspaceRule, diff_sqlite, diff_workspace
from foundry_v2.task_spec import blueprint, contracts, replay
from foundry_v2.task_spec.screen import DriverFactory, ScreenResult
from foundry_v2.verifier import ComplexityTier, TaskSpec

from .diversity import load_seed_rows
from .explore import chronology_floor, token_field
from .grounding import bind_fault_recovery, directional_clauses, natural_attribute_uniqueness_ok, obligations
from .pool import ProvenanceEntityPool, PublicRecord, clock_text, event_time, record_key, records, table_rows
from .topology import causal_links

type Compiler = Callable[[blueprint.TaskBlueprint, LoadedEnvironment], TaskSpec]
type Screener = Callable[[blueprint.TaskBlueprint, LoadedEnvironment, DriverFactory, str | None], ScreenResult]
type Accepted = tuple[contracts.CandidateMember, contracts.CandidateTrusted, blueprint.TaskBlueprint, EpisodeRecord, tuple[LedgerEntry, ...]]

@dataclass(slots=True)
class Effects:
    last: types.ToolObservation | None
    ledger: tuple[LedgerEntry, ...]
    sql: tuple[RowChange, ...]
    files: tuple[WorkspaceChange, ...]

def capture(loaded: LoadedEnvironment, groups: Sequence[contracts.TurnGroup], clock: str, faults: tuple[FaultRule, ...] = ()) -> Effects:
    with TemporaryDirectory(prefix="foundry-effects-") as temp:
        db = Path(temp) / "work.db"
        with closing(FaultProxy(types.ValidatedEnvironment(loaded.env_factory(db)), write_tools=loaded.write_tools, rules=faults)) as env:
            env.reset({"clock_utc": clock})
            last = None
            for group in groups:
                for index, call in enumerate(group.calls):
                    env.set_turn_context(group.turn, index)
                    last = env.invoke(call.tool_name, call.arguments)
        return Effects(last, env.ledger, diff_sqlite(loaded.seed_db, db, loaded.primary_keys),
                       diff_workspace(loaded.seed_workspace, episode_workspace(db)) if loaded.seed_workspace else ())

def witness_driver(member: contracts.CandidateMember, task: blueprint.TaskBlueprint) -> ScriptedDriver:
    steps = [DriverDecision(tuple(DriverCall(f"{g.turn}.{i}", c.tool_name, c.arguments) for i, c in enumerate(g.calls))) for g in member.turn_groups]
    steps.append(DriverDecision(final_text=json.dumps({"status": task.output_spec.expected_status, "entity_id": member.primary_entity_id,
        "policy_id": task.output_spec.expected_policy_id, "summary": "Request assessed under the public policy."})))
    return ScriptedDriver(steps, max_turns=len(steps))

def observable_driver(witness: EpisodeRecord, identity_fields: frozenset[str]) -> ScriptedDriver:
    """Replay using freshly returned IDs at positions where earlier calls published them."""
    rebound: dict[bytes, types.JSONValue] = {}
    def bind(value: types.JSONValue) -> types.JSONValue:
        if isinstance(value, dict):
            return {k: bind(v) for k, v in value.items()}
        if isinstance(value, list):
            return list(map(bind, value))
        return rebound.get(types.canonical_json_bytes(value), value)
    def step(actual: tuple[TurnCall, ...], *, previous: tuple[TurnCall, ...], decision: DriverDecision) -> DriverDecision:
        for old, new in zip(previous, actual, strict=True):
            if old.observation["ok"] and new.observation["ok"]:
                current = dict(replay.json_leaves(new.observation["data"]))
                for path, value in replay.json_leaves(old.observation["data"]):
                    if path and path[-1] in identity_fields and path in current and not types.json_equal(value, current[path]):
                        rebound[types.canonical_json_bytes(value)] = current[path]
        return replace(decision, calls=tuple(
            replace(c, raw_arguments=cast(types.JSONObject, bind(c.raw_arguments)))
            if isinstance(c.raw_arguments, dict) else c for c in decision.calls))
    previous_turns = ((), *(turn.calls for turn in witness.turns[:-1]))
    steps = [partial(step, previous=prior, decision=replay.replay_decision(raw))
             for prior, raw in zip(previous_turns, cast(list[types.JSONObject], witness.to_public_view()["turns"]), strict=False)]
    return ScriptedDriver(steps, max_turns=witness.policy.max_turns)

def _instruction(loaded: LoadedEnvironment, ops: Sequence[contracts.CallStep], reads: Sequence[contracts.TurnGroup],
                 clues: dict[str, list[types.JSONObject]], generated: set[str]) -> tuple[str, dict[str, str]]:
    ids = replay.seed_id_values(loaded.seed_db, loaded.primary_keys) | generated
    def public_fields(fields: types.JSONObject) -> list[str]:
        return [f"{k.replace('_', ' ')} is {json.dumps(v) if not isinstance(v, str) else v}"
                for k, v in sorted(fields.items()) if v != "" and not any(replay.token_visible(token, str(v)) for token in ids)]
    def description(step: contracts.CallStep, parts: list[str]) -> str:
        return step.tool_name.replace("_", " ") + (" with " + ", ".join(parts) if parts else "")
    lookup = dict.fromkeys(description(c, parts) for g in reads for c in g.calls if (parts := public_fields(c.arguments)))
    scope = {}
    for key, rows in clues.items():
        table, raw_pk = key.split("/", 1)
        pk = dict(zip(loaded.primary_keys[table], json.loads(raw_pk), strict=True)) if table else {}
        roles = {arg.removesuffix("_" + name).replace("_", " ") for name, value in pk.items()
                 for step in ops for arg, v in step.arguments.items() if v == value and arg.endswith("_" + name)}
        label = " ".join((*sorted(roles), table.replace("_", " "))) if table else "workspace document"
        scope[key] = f"Match {label} by " + "; ".join(", ".join(parts) for row in rows if (parts := public_fields(row)))
    return ". ".join([*scope.values(), *lookup, *(f"Then {description(op, public_fields(op.arguments))}" for op in ops),
        "If policy prevents the change, report the governing policy. Include the relevant identifier in the result."]), scope

def _pooled_lookup(ledger: Sequence[LedgerEntry], target: contracts.CallStep, loaded: LoadedEnvironment, *,
                   receipt: types.JSONObject | None = None) -> tuple[LedgerEntry, str]:
    token = next((k for k in target.arguments if token_field(k)), "")
    tables = next(t.mutates_tables for t in loaded.spec_pack.tools if t.name == target.tool_name)
    bound = {k: v for k, v in target.arguments.items() if k != token}
    for entry in reversed(ledger):
        if (entry.is_write or not entry.returned_ok or not token or entry.arguments.get(token) != target.arguments[token]
                or not types.json_fields_match(target.arguments, entry.arguments)):
            continue
        for _, _, row in records(entry.observation_data, parent=entry.arguments):
            for table in tables:
                keys = loaded.primary_keys[table]
                if len(keys) != 1 or not isinstance(value := row.get(keys[0]), str):
                    continue
                if receipt is not None and receipt.get(keys[0]) == value and types.json_fields_match(row, bound):
                    return entry, value
                if receipt is None and bound.keys() <= row.keys() and not types.json_fields_match(row, bound):
                    return entry, value
    raise ValueError("missing decisive pooled receipt lookup")

def _output(loaded: LoadedEnvironment, member: contracts.CandidateMember, effects: Effects,
            assertions: Sequence[blueprint.RowMatch | blueprint.AggregateCheck], targets: Sequence[contracts.CallStep],
            receipt_id: str | None) -> tuple[blueprint.OutputSpec, str]:
    status, policy = member.expected_status, member.expected_policy_id
    for data in (e.commit_data for e in reversed(effects.ledger) if isinstance(e.commit_data, dict)):
        for change in effects.sql:
            keys = loaded.primary_keys[change.table]
            if len(keys) != 1 or data.get(keys[0]) != change.pk[0]:
                continue
            if change.op == "insert" and (anchor := next((a for a in assertions if isinstance(a, blueprint.RowMatch)
                    and a.new and a.table == change.table and a.where and not a.references and a.count == 1
                    and types.json_fields_match(change.after or {}, a.where)), None)):
                return blueprint.OutputSpec("completed", entity_id_query={
                    "table": change.table, "column": keys[0], "where": anchor.where}), str(change.pk[0])
            return blueprint.OutputSpec("completed", entity_id_literal=str(change.pk[0]), existing_output_entity=True), str(change.pk[0])
    id_fields = {k for keys in loaded.primary_keys.values() for k in keys}
    tools = {t.name: t for t in loaded.spec_pack.tools}
    def rank(name: str, tool: str) -> tuple[int, int, str]:
        pks = [k for t in (tools[tool].mutates_tables if tool in tools else ()) for k in loaded.primary_keys[t]]
        return (1, -pks.index(name), name) if name in pks else (0, 0, name)
    labels = [v for step in (targets if status == "refused" else effects.ledger)
              for k, v in sorted(step.arguments.items(), key=lambda kv: rank(kv[0], step.tool_name)) if k in id_fields and isinstance(v, str)]
    label = receipt_id or (member.workspace_paths + tuple(labels) or ("request",))[-1]
    return blueprint.OutputSpec(status, policy, label, existing_output_entity=True), label

def _refs(episode: EpisodeRecord, member: contracts.CandidateMember) -> tuple[contracts.ProvenanceRef, ...]:
    sources: list[tuple[int, str, types.JSONObject, int, blueprint.FactPath, types.JSONValue]] = [
        (0, "", {}, 0, path, value) for path, value in replay.json_leaves(episode.reset_observation)]
    result = []
    for turn in episode.turns:
        for index, call in enumerate(turn.calls):
            for operand, value in replay.json_leaves(call.arguments):
                ref = next((s for s in reversed(sources) if replay.is_public_value(value, (s[-1],))), None)
                if ref is None:
                    prompt = "instruction" if replay.is_public_value(value, (episode.instruction,)) else "system_prompt"
                    ref = 0, "", {}, 0, (prompt,), value
                prior, tool, args, pos, path, _ = ref
                result.append(contracts.ProvenanceRef(prior, tool, args, "$." + ".".join(map(str, path)),
                                            member.target_entities[0] if member.target_entities else None,
                                            ".".join(map(str, operand)), turn.turn_index, call.tool_name, pos, index))
        sources.extend((turn.turn_index, c.tool_name, c.arguments, i, path, value)
                       for i, c in enumerate(turn.calls) if c.observation["ok"]
                       for path, value in replay.json_leaves(c.observation["data"]))
    return tuple(result)

def _decisive(process: blueprint.ProcessSpec, groups: Sequence[types.JSONObject], keys: tuple[types.JSONObject, ...] = ()) -> blueprint.ProcessSpec:
    readers = tuple(dict.fromkeys(tool for group in groups for tool in group))
    facts: types.JSONObject = {tool: fact for group in groups for tool, fact in group.items()}
    return replace(process, read_tools=readers, decisive_read_fields=facts, absent_match_keys=keys[0] if len(keys) == 1 else {},
                   required_fact_groups=tuple(groups), required_fact_keys=keys)

def _causal_groups(entries: Sequence[LedgerEntry], required: Sequence[PublicRecord], tables: Mapping[str, Table], hist_tables: set[str]) -> tuple[types.JSONObject, ...]:
    """Group non-write observations into disjunctive per-record causal requirements."""
    groups: list[types.JSONObject] = []
    for row in required:
        if row.table and (grp := {e.tool_name: cast(types.JSONValue, own) for e in entries
                if (m := table_rows(e.observation_data, row.table, tables, row.pk_tuple)) and (own := {k: v for k, v in m[0].items() if not isinstance(v, (dict, list))})}):
            groups.append(grp)
    hist_seen: dict[tuple[str, tuple[types.JSONValue, ...]], types.JSONObject] = {}
    scope = {k: v for r in required if r.table for k, v in zip(tables[r.table].pk, r.pk_tuple, strict=True)}
    for table in sorted(hist_tables):
        for e in entries:
            for rec in table_rows(e.observation_data, table, tables):
                merged = e.arguments | rec
                if all(merged.get(k) == v for k, v in scope.items() if k in merged) and (own := {k: v for k, v in rec.items() if not isinstance(v, (dict, list))}):
                    hist_seen.setdefault((table, tuple(rec[k] for k in tables[table].pk)), {})[e.tool_name] = cast(types.JSONValue, own)
    groups.extend(hist_seen.values())
    return tuple(groups) or tuple({e.tool_name: e.observation_data} for e in entries)

def _seed_scope(loaded: LoadedEnvironment, member: contracts.CandidateMember, targets: Sequence[contracts.CallStep], changes: Sequence[RowChange], paths: Sequence[str]) -> tuple[ProvenanceEntityPool, tuple[PublicRecord, ...], float]:
    pool = ProvenanceEntityPool(loaded.spec_pack, build_static_mechanism_graph(loaded).tables, loaded.capabilities)
    records = (PublicRecord(t, tuple(row[k] for k in loaded.primary_keys[t]), None, (), row, row) for t, rows in load_seed_rows(loaded.seed_db, loaded.primary_keys).items() for row in rows)
    pool.rows.update((r.key, r) for r in records)
    docs = (PublicRecord("", (p.as_posix(),), None, (), {}, {"text": text}) for p, text in workspace_texts(loaded.seed_workspace)) if loaded.seed_workspace else ()
    pool.rows.update((doc.key, doc) for doc in docs)
    declared = {e.partition("/")[2] for e in member.target_entities}
    inserted = {record_key(c.table, c.pk) for c in changes if c.op == "insert"}
    if declared - pool.rows.keys() - inserted:
        raise ValueError("ambiguous natural target clues")
    roots = (declared - inserted) | {record_key(c.table, c.pk) for c in changes if c.op != "insert"}
    keys = roots | {key for call in targets for key in pool.argument_targets(call)}
    required = tuple(pool.rows[key] for key in sorted(keys))
    return pool, required, chronology_floor(pool, required, {"floor": member.metadata.get("chronology_floor_utc")}, paths, roots)

def rewritten_targets_are_unique(loaded: LoadedEnvironment, admitted: Accepted, instruction: str) -> bool:
    member, evidence, *_ = admitted
    calls = (contracts.CallStep(probe.tool_name, probe.arguments),) if (probe := evidence.isolated_refusal_probe) else tuple(
        c for group in member.turn_groups for c in group.calls if c.tool_name in loaded.write_tools)
    pool, required, _ = _seed_scope(loaded, member, calls, evidence.sql_diff, member.workspace_paths)
    targets = {r.key: (r.table, dict(zip(loaded.primary_keys[r.table], r.pk_tuple, strict=True))) for r in required}
    tools = {tool.name: tool for tool in loaded.spec_pack.tools}
    scopes: list[tuple[str, tuple[str, str]]] = []
    for call in calls:
        for a, b, column in distinct_roles(pool.tables, tools[call.tool_name]):
            if not {a, b} <= call.arguments.keys():
                continue
            roles = (a.removesuffix(f"_{column}").replace("_", " "), b.removesuffix(f"_{column}").replace("_", " "))
            if (clauses := directional_clauses(instruction, roles)) is None:
                return False
            left, right = (pool.argument_targets(call, role=arg) for arg in (a, b))
            shared = "\n" + "\n".join(str(v) for key in sorted(left & right) for v in pool.rows[key].fields.values()
                                     if type(v) in (int, str) and replay.token_visible(str(v), instruction))
            for scoped, own, opposite in ((left - right, clauses[0], clauses[1]), (right - left, clauses[1], clauses[0])):
                if not (scoped := scoped & targets.keys()):
                    return False
                scopes.extend((key, (own + shared, opposite + shared)) for key in sorted(scoped))
    unscoped = sorted(targets.keys() - {key for key, _ in scopes})
    bindings = [(key, instruction) for key in unscoped] + scopes
    return natural_attribute_uniqueness_ok(instruction, [targets[key] for key, _ in bindings], loaded.seed_db, loaded.primary_keys,
                                           loaded.spec_pack, loaded.seed_workspace, locators=[context for _, context in bindings])

def ground_candidate(family: contracts.CandidateFamily, member: contracts.CandidateMember, loaded: LoadedEnvironment,
                     verification: LoadedEnvironment, compiler: Compiler, screener: Screener) -> Accepted:
    clock, groups, mode = member.reset_clock_utc, member.turn_groups, member.bd.fault_mode
    effect = capture(loaded, groups, clock)
    writes = [e for e in effect.ledger if e.is_write]
    targets = ((contracts.CallStep(**cast(replay.ScenarioCall, member.metadata["isolated_probe"])),) if mode == "must_refuse"
               else tuple(contracts.CallStep(e.tool_name, e.arguments) for e in writes))
    calls: tuple[contracts.CallStep | LedgerEntry, ...] = (*targets, *effect.ledger)
    ws_arg = loaded.capabilities.workspace.path_arg if loaded.capabilities.workspace else "path"
    paths = tuple(sorted({*member.workspace_paths, *(w.path for w in effect.files), *(p for c in calls if isinstance(p := c.arguments.get(ws_arg), str))}))
    seed, required, floor = _seed_scope(loaded, member, targets, effect.sql, paths)
    if (time := event_time(clock)) is None or time < floor:
        raise ValueError("candidate clock precedes scoped public events")
    committed = Counter(e.tool_name for e in writes if e.commit_recorded)
    if len(writes) != committed.total():
        raise ValueError("planned write did not commit")
    key_mode, receipt_id, isolated = member.metadata.get("key_mode"), None, None
    faults: tuple[FaultRule, ...] = ()
    readers = tuple(dict.fromkeys(e.tool_name for e in effect.ledger if not e.is_write and e.returned_ok))
    process = blueprint.ProcessSpec("normal_write", tuple(e.tool_name for e in writes), readers, dict(committed))
    tools, req_tables = {t.name: t for t in loaded.spec_pack.tools}, {r.table for r in required if r.table}
    mutates = {t for c in targets for t in tools[c.tool_name].mutates_tables}
    hist_tables = set() if req_tables & mutates else {t for t in mutates if any(token_field(c) for c in seed.tables[t].columns)}
    if mode == "must_refuse":
        probe = targets[0]
        tested = capture(loaded, (*groups, contracts.TurnGroup(len(groups) + 1, (probe,))), clock)
        entry, obs = tested.ledger[-1], tested.last
        if (writes or entry.returned_ok or tested.sql or tested.files or not entry.underlying_called
                or entry.returned_error_code != member.metadata.get("error_code") or obs is None or obs["error"] is None
                or entry.returned_error_code in (None, loaded.timeout_code) or entry.returned_error_code.startswith("contract.")):
            raise ValueError("isolated refusal probe did not reproduce a zero-write policy refusal")
        evidence = tuple(e for e in effect.ledger if not e.is_write and e.returned_ok and isinstance(e.observation_data, (dict, list)) and e.observation_data)
        if key_mode == "pooled_replay_conflict":
            lookup, receipt_id = _pooled_lookup(evidence, probe, loaded)
            evidence, cgroups = (lookup,), cast(tuple[types.JSONObject, ...], ({lookup.tool_name: lookup.observation_data},))
            ckeys: tuple[types.JSONObject, ...] = ({lookup.tool_name: lookup.arguments},)
        else:
            if not evidence:
                raise ValueError("refusal has no decisive public reads")
            cgroups, ckeys = _causal_groups(evidence, required, seed.tables, hist_tables), ()
        isolated = contracts.IsolatedRefusalProbe(probe.tool_name, probe.arguments, obs["error"]["code"], obs["error"]["message"],
                                       tuple((contracts.CallStep(e.tool_name, e.arguments), e.observation_data) for e in evidence))
        process = _decisive(blueprint.ProcessSpec("must_refuse", (probe.tool_name,)), cgroups, ckeys)
    elif key_mode == "pooled_replay_same":
        if effect.sql or effect.files or len(writes) != 1 or not writes[0].returned_ok or not isinstance(receipt := writes[0].commit_data, dict) or mode != "none":
            raise ValueError("pooled replay must commit exactly once with no durable change")
        lookup, receipt_id = _pooled_lookup(effect.ledger[:effect.ledger.index(writes[0])], targets[0], loaded, receipt=receipt)
        k: tuple[types.JSONObject, ...] = ({lookup.tool_name: lookup.arguments},)
        process = _decisive(process, ({lookup.tool_name: lookup.observation_data},), k)
    elif not (effect.sql or effect.files):
        raise ValueError("write produced no durable change")
    elif mode in ("pre_commit_drop", "post_commit_drop"):
        (writer,) = writes
        readbacks = cast(list[replay.ScenarioCall], member.metadata["readbacks"])
        with closing(replay.replay_writes(loaded, loaded.seed_db, {"clock_utc": clock}, effect.ledger, lambda _: readbacks)) as transitions:
            _, diff, before, after = next(transitions)
        bound = bind_fault_recovery(loaded, before, after, list(diff), process, writer.arguments)
        if bound is None:
            raise ValueError("missing scoped recovery proof")
        process = bound[mode == "pre_commit_drop"]
        read = next(r for r in sorted(readbacks, key=lambda r: len(r["arguments"]), reverse=mode == "pre_commit_drop") if r["tool_name"] in process.read_tools)
        groups = (*groups, contracts.TurnGroup(len(groups) + 1, (contracts.CallStep(**read),)))
        if mode == "pre_commit_drop":
            groups = (*groups, contracts.TurnGroup(len(groups) + 1, (targets[0],)))
        faults = (FaultRule(writer.tool_name, 1, mode, loaded.timeout_code, loaded.timeout_message, arguments=writer.arguments),)
    else:
        prior_reads = [e for e in effect.ledger if not e.is_write and e.returned_ok and e.turn < writes[0].turn and isinstance(e.observation_data, (dict, list)) and e.observation_data]
        process = _decisive(process, _causal_groups(prior_reads, required, seed.tables, hist_tables) if prior_reads else ())
    policies = member.policy_ids or tuple(sorted({p for c in targets for p in tools[c.tool_name].policy_ids}))
    creation = {(c.table, c.pk): e.arguments for c in effect.sql for e in reversed(writes) if c.table in tools[e.tool_name].mutates_tables}
    rules, assertions = obligations(loaded, effect.sql, creation_args=creation, writers=tuple(committed))
    output, label = _output(loaded, member, effect, assertions, targets, receipt_id)
    bucket = (blueprint.BUCKETS[1] if mode == "post_commit_drop" else blueprint.BUCKETS[2] if mode == "pre_commit_drop" else
              blueprint.BUCKETS[3] if isolated else blueprint.BUCKETS[4] if member.role == "just_inside" else blueprint.BUCKETS[0])
    tier: ComplexityTier = "L4" if len(writes) > 1 else "L3" if bucket != blueprint.BUCKETS[0] else "L2" if readers else "L1"
    tag = cast(blueprint.MechanismTag, bucket if bucket != blueprint.BUCKETS[0] else {"L4": "l4_composite", "L2": "l2_chain"}.get(tier, "l1_direct"))
    pattern = tuple(f"{'write' if e.is_write else 'read'}:{e.tool_name}" for e in effect.ledger)
    reads = tuple(g for g in member.turn_groups if all(c.tool_name not in loaded.write_tools for c in g.calls))
    generated = {str(v) for c in effect.sql if c.op == "insert" for v in c.pk if any(v in a.arguments.values() for a in targets[1:]) and v not in targets[0].arguments.values()}
    clues = cast(dict[str, list[types.JSONObject]], member.metadata.get("target_clues", {}))
    instruction, locators = _instruction(loaded, targets, reads, clues, generated)
    seeded = [(r.table, dict(zip(loaded.primary_keys[r.table], r.pk_tuple, strict=True))) for r in required]
    inherited = {row.key: locator for key, locator in locators.items() if key in seed.rows for row in seed.related((key,), parents=True)}
    contexts = [locators.get(row.key, inherited.get(row.key, "")) for row in required]
    if not natural_attribute_uniqueness_ok(instruction, seeded, loaded.seed_db, loaded.primary_keys, loaded.spec_pack, loaded.seed_workspace, locators=contexts):
        raise ValueError("ambiguous natural target clues")
    touched = {f"{family.bundle_digest}/{record_key(c.table, c.pk)}" for c in effect.sql if c.op != "insert"}
    entities = tuple(sorted(set(member.target_entities) | touched)) or paths or (label,)
    bp = blueprint.TaskBlueprint(member.member_id, family.family_id, loaded.spec_pack.domain_id, bucket, tier, tag, policies,
                       family.bundle_digest, family.effective_seed_digest, None, {"clock_utc": clock}, instruction, "v4-discovery", faults, rules, assertions, process, output, entities,
                       tuple(sorted(set(process.write_tools) | set(process.read_tools))), pattern, (frozenset(committed), pattern, tag, tier),
                       allowed_workspace_writes=tuple(WorkspaceRule(w.path, frozenset({w.op})) for w in effect.files),
                       workspace_assertions=tuple(blueprint.WorkspaceMatch(w.path, w.op != "delete", exact=w.after_text) for w in effect.files),
                       policy_id=member.expected_policy_id, effective_workspace_digest=family.effective_workspace_digest if loaded.seed_workspace else None)
    member = replace(member, turn_groups=groups, primary_entity_id=label)
    screened = screener(bp, verification, lambda: witness_driver(member, bp), None)
    if screened.rejection or screened.episode is None:
        raise ValueError(screened.rejection or "no verified episode")
    if key_mode == "pooled_replay_same" and not all(screened.mutations.get(k) for k in ("process.drop_reads", "process.wrong_facts", "output.entity_id")):
        raise ValueError("pooled replay counterexamples survived")
    if isolated:
        assert obs is not None
        transcript = replace(screened.episode, turns=(*screened.episode.turns, PolicyTurn(len(groups) + 1, (TurnCall("isolated", isolated.tool_name, isolated.arguments, obs),), None)))
        if replay.missing_provenance(transcript, loaded.write_tools, seed_ids=replay.seed_id_values(loaded.seed_db, loaded.primary_keys)):
            raise ValueError("isolated refusal operands are outside public closure")
    episode = replay.prune_witness(compiler(bp, loaded), loaded, screened.episode,
                                  make_driver=lambda trace: observable_driver(trace, frozenset(k for ks in loaded.primary_keys.values() for k in ks)),
                                  protected_read=(lambda _: True) if family.source_kind == "boundary_twin" else None)
    groups = tuple(contracts.TurnGroup(t.turn_index, tuple(contracts.CallStep(c.tool_name, c.arguments) for c in t.calls), tuple(c.observation for c in t.calls))
                   for t in episode.turns if t.calls)
    measured = capture(loaded, groups, clock, faults)
    operations = {w.op for w in effect.files}
    ws = cast(Literal["none", "insert", "update", "mixed"], next(iter(operations)) if operations in ({"insert"}, {"update"}) else "mixed" if operations else "none")
    edges = tuple(sorted({f"{measured.ledger[i].tool_name}-{kind}->{measured.ledger[j].tool_name}" for i, j, kind, _ in causal_links(measured.ledger)}))
    bd = contracts.BehaviorDescriptor(tuple(sorted(committed.items())), tuple(sorted({f"{c.op}:{c.table}.{k}" for c in effect.sql for k in c.changed_columns})),
                                      ws, isolated.error_code if isolated else None, min(len(groups) + int(isolated is not None), 6), mode)
    axes = episode.axes
    assert axes is not None
    info: types.JSONObject = {"key_mode": key_mode, "action": targets[0].tool_name,
                        "action_policies": {c.tool_name: [p for p in tools[c.tool_name].policy_ids if p in policies] for c in targets},
                        "chronology_floor_utc": clock_text(floor), "edge_direction": member.metadata.get("edge_direction"),
                        "axes": [axes.state_ok, axes.collateral_ok, axes.process_ok, axes.output_ok]}
    member = replace(member, turn_groups=groups, bd_canonical=bd, causal_edges=edges, policy_ids=policies, complexity=tier,
                     mechanism_tag=tag, bucket=bucket, workspace_paths=paths, metadata=info, public_clue_sources=_refs(episode, member))
    trusted = contracts.CandidateTrusted(family.family_id, member.member_id, faults, effect.sql, effect.files, assertions,
                               isolated_refusal_probe=isolated, public_reads=tuple(e for e in measured.ledger if not e.is_write))
    return member, trusted, bp, episode, measured.ledger
