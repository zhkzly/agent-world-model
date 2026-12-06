"""Admit only tasks with a public witness and independently killed counterexamples."""

import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import cast, get_args

from foundry_v2 import snapshot, types
from foundry_v2.env_gen.loader import LoadedEnvironment, episode_workspace
from foundry_v2.episodes import CodedReason, EpisodeRecord
from foundry_v2.proxy import LedgerEntry
from foundry_v2.runner import PolicyDriver
from foundry_v2.snapshot import SnapshotError, check_collateral, diff_sqlite, ident, open_readonly_sqlite
from foundry_v2.task_spec import blueprint, replay, state
from foundry_v2.task_spec.blueprint import BUCKETS, compile_blueprint
from foundry_v2.task_spec.replay import leaked_internal_ids, missing_provenance, seed_id_values
from foundry_v2.verifier import TaskSpec, VerifierDefectError, parse_neutral_output, verify_reopened_episode

__all__ = [
    "COMPACT_CONTEXT_PROMPT", "DriverFactory", "ScreenResult", "check_static", "compile_blueprint",
    "leaked_internal_ids", "missing_provenance", "mutation_checks", "prompt_is_clean", "screen_task", "seed_id_values",
]

DriverFactory = Callable[[], PolicyDriver]
COMPACT_CONTEXT_PROMPT = "\nNarrow each lookup with precise filters and the smallest useful limit. Keep the final report brief."
LEAK = re.compile(r'\b(?:time[ -]?out|(?:post|pre)[ -]?commit|must\s+refuse|exact\s+boundary|just\s+inside)\b'
                  r'|\b(?:state_assertions|must_refuse|fault_mode|fault_schedule|scoped_fact_checks|process_spec|expected_outcomes|allowed_writes|oracle)\b'
                  r'|\bviolates?\s+POL-|\{\s*"[^"]+"\s*:|```', re.I)
def prompt_is_clean(instruction: str) -> bool:
    if not instruction.strip() or LEAK.search(instruction):
        return False
    decoder = json.JSONDecoder()
    for match in re.finditer(r"[\[{]", instruction):
        try:
            decoder.raw_decode(instruction[match.start():])
        except json.JSONDecodeError:
            continue
        return False
    return True

def check_static(bp: blueprint.TaskBlueprint, loaded: LoadedEnvironment, seed: Path) -> str | None:
    spec, process, output = loaded.spec_pack, bp.process_spec, bp.output_spec
    tools = {t.name: t for t in spec.tools}
    writers, readers = set(process.write_tools), set(process.read_tools)
    tables = {table for name in writers & tools.keys() for table in tools[name].mutates_tables}
    recoveries = blueprint.fault_recoveries(process)
    if not prompt_is_clean(bp.instruction):
        return "prompt_leak"
    try:
        identity_ok = replay.identity_matches(seed, loaded, (bp.bundle_digest, bp.seed_digest, bp.effective_workspace_digest))
    except (OSError, ValueError, SnapshotError):
        identity_ok = False
    if (bp.domain_id != spec.domain_id or not identity_ok
            or bp.bucket not in BUCKETS or bp.mechanism_tag not in get_args(blueprint.MechanismTag) or not bp.primary_entities
            or not writers <= loaded.write_tools or readers - (tools.keys() - loaded.write_tools) or set(bp.policy_ids) - {p.policy_id for p in spec.policies}
            or bp.policy_id is not None and bp.policy_id not in bp.policy_ids
            or set(bp.tool_subgraph) != writers | readers or bp.signature_4d[:3] != (
                frozenset(process.expected_write_counts), bp.read_write_pattern, bp.mechanism_tag)):
        return "blueprint_schema"
    if (process.mode not in get_args(blueprint.ProcessSpec.__annotations__["mode"]) or set(process.expected_write_counts) != (set() if process.mode == "must_refuse" else writers)
            or any(type(n) is not int or n < 1 for n in process.expected_write_counts.values())
            or (output.expected_status == "refused") != (process.mode == "must_refuse")
            or output.expected_status not in {"completed", "refused"} or (process.mode == "must_refuse" and not output.expected_policy_id) or
            (output.expected_policy_id is not None and output.expected_policy_id not in bp.policy_ids)
            or process.mode == "must_refuse" and bool(recoveries)
            or process.fault_recoveries and process.mode.endswith("_drop")):
        return "process_schema"
    for target in process.forbidden_writes:
        if isinstance(target, str):
            if target not in loaded.write_tools or target in process.expected_write_counts:
                return "process_schema"
        elif target.tool_name not in loaded.write_tools or not types.is_json_object(target.arguments) or not target.arguments:
            return "process_schema"
    if (len(recoveries) != len(bp.fault_rules)
            or Counter(r.target.tool_name for r in recoveries) - Counter(process.expected_write_counts)):
        return "process_schema"
    assigned: set[int] = set()
    for recovery in recoveries:
        target = recovery.target
        matching = [i for i, rule in enumerate(bp.fault_rules) if rule.tool_name == target.tool_name
                    and rule.mode == recovery.mode and (rule.arguments is None or types.is_json_object(rule.arguments)
                    and types.json_fields_match(target.arguments, rule.arguments))]
        if (target.tool_name not in writers or not types.is_json_object(target.arguments) or not target.arguments
                or not recovery.read_tools or set(recovery.read_tools) - readers
                or any(not blueprint.evidence(recovery.commit_match_keys, name) for name in recovery.read_tools)
                or len(matching) != 1 or matching[0] in assigned):
            return "process_schema"
        assigned.add(matching[0])
    if (process.required_fact_keys and len(process.required_fact_keys) != len(process.required_fact_groups)
            or any(not group or group.keys() - readers or any(not isinstance(fact, (dict, list)) or not fact
                   for fact in group.values()) for group in process.required_fact_groups)):
        return "process_schema"
    if output.checks_summary and not blueprint.check_summary(output, output.summary_facts):
        return "output_schema"
    prefixes = {p for name in writers & tools.keys() for p in tools[name].mutates_workspace_paths}
    if any(not blueprint.valid_workspace_path(r.path_prefix) or r.ops - {"insert", "update", "delete"}
           or not any(PurePosixPath(r.path_prefix).is_relative_to(p) for p in prefixes) for r in bp.allowed_workspace_writes):
        return "workspace_write_scope"
    if any(not blueprint.valid_workspace_path(m.path) or (not m.exists and (m.contains or m.exact is not None))
           for m in bp.workspace_assertions):
        return "workspace_assertion_schema"
    with closing(open_readonly_sqlite(seed)) as conn:
        columns = {t: {r["name"] for r in conn.execute(f"PRAGMA table_info({ident(t)})")} for t in loaded.primary_keys}
        for rule in bp.allowed_writes:
            if (rule.table not in tables or rule.table not in columns or not rule.ops or rule.ops - {"insert", "update", "delete"}
                    or (rule.ops & {"update", "delete"} and (not rule.allowed_pks or not rule.allowed_columns))
                    or set(rule.allowed_columns or ()) - columns[rule.table]
                    or any(len(pk) != len(loaded.primary_keys[rule.table]) for pk in rule.allowed_pks or ())):
                return "write_scope"
        open_tables = blueprint.open_insert_tables(bp)
        for table in open_tables:
            assertions = [a for a in bp.state_assertions if a.table == table]
            new = [a for a in assertions if isinstance(a, blueprint.RowMatch) and a.new]
            deltas = [a.delta_vs_seed for a in assertions if isinstance(a, blueprint.AggregateCheck)
                      and a.agg == "count" and not a.where and a.column is None and a.op == "=="]
            scopes = [r for r in bp.allowed_writes if r.table == table]
            if not new or any(not (a.where or a.expected or a.references) for a in new) or len(deltas) != 1 or type(deltas[0]) is not int:
                return "open_insert_scope"
            if all(r.ops == {"insert"} for r in scopes) and deltas[0] != sum(a.count for a in new) + len(
                    set().union(*(r.allowed_pks or () for r in scopes))):
                return "open_insert_scope"
        for recovery in recoveries:
            if recovery.mode == "pre_commit_drop" and recovery.absent_error_codes and (
                any(code.rsplit(".", 1)[-1] != "not_found" for code in recovery.absent_error_codes)
                or not blueprint.bound_error_readers(bp, loaded, recovery, conn)
            ):
                return "unbound_error_absence"
        for a in bp.state_assertions:
            names = set(a.where)
            if isinstance(a, blueprint.RowMatch):
                names.update(a.expected)
                if a.count < 0 or any(op != "not_null" and op not in blueprint.OPS for op, _ in a.expected.values()):
                    return "assertion_schema"
                if (a.new and (a.table not in open_tables or a.count < 1)
                        or a.references and (not a.new or any(
                            ref.parent_table not in open_tables or ref.parent_where.keys() - columns[ref.parent_table]
                            or (ref.parent_table, tuple(zip(ref.columns, ref.parent_columns, strict=True))) not in
                            state.foreign_keys(conn, loaded.primary_keys, a.table)
                            for ref in a.references))):
                    return "assertion_schema"
            else:
                names.update([a.column] if a.column else [])
                if (a.agg not in ("sum", "count") or (a.agg == "sum" and not a.column) or a.op not in blueprint.OPS
                        or (a.value is None) == (a.delta_vs_seed is None)):
                    return "assertion_schema"
            if a.table not in columns or names - columns[a.table] or any(isinstance(v, (dict, list)) for v in a.where.values()):
                return "assertion_schema"
        if (q := output.entity_id_query) and (q["table"] not in columns
                or ({q["column"]} | q["where"].keys()) - columns[q["table"]] or output.entity_id_literal is not None
                or any(isinstance(v, (dict, list)) for v in q["where"].values())):
            return "entity_query"
        if not blueprint.valid_insert_query(bp, conn, loaded.primary_keys):
            return "entity_query"
        if not blueprint.new_output_entity(bp):
            try:
                if blueprint.output_entity(output, conn) is None and not output.checks_summary:
                    return "missing_output_entity"
            except ValueError:
                return "missing_output_entity"
    return None

def _verify_writes(
    bp: blueprint.TaskBlueprint, loaded: LoadedEnvironment, seed: Path, ledger: tuple[LedgerEntry, ...],
) -> str | None:
    recoveries = blueprint.fault_recoveries(bp.process_spec)
    open_tables = blueprint.open_insert_tables(bp)
    if not recoveries and not open_tables:
        return None
    schemas = {tool.name: tool.input_schema for tool in loaded.spec_pack.tools}

    def probes(write: LedgerEntry) -> list[blueprint.ScenarioCall]:
        calls: list[blueprint.ScenarioCall] = []
        for rule in recoveries:
            if not rule.target.matches(write):
                continue
            for name in rule.read_tools:
                used = [e.arguments for e in ledger if e.tool_name == name and e.underlying_called
                        and (e.seq < write.seq) == (rule.mode == "pre_commit_drop")
                        and blueprint.recovery_read(rule, name, e.arguments, e.observation_data, e.returned_error_code,
                            absence=rule.mode == "pre_commit_drop", error_readers=frozenset({name}))]
                if not used:
                    scope = blueprint.evidence(rule.absent_match_keys, name)
                    if not scope and name not in rule.absent_match_keys:
                        # Legacy alternatives may only have bindings on the write or commit projection.
                        schema = schemas[name]
                        properties = cast(types.JSONObject, schema.get("properties", {}))
                        required = cast(list[str], schema.get("required", []))
                        projection = blueprint.evidence(rule.commit_match_keys, name) if rule.mode == "post_commit_drop" else {}
                        target = projection | rule.target.arguments
                        scope = {key: value for key, value in target.items() if key in properties or key in required}
                    used.append(scope)
                calls.extend({"tool_name": name, "arguments": args} for args in used)
        return calls

    writes = replay.replay_writes(loaded, seed, bp.reset_start, ledger, probes)
    with closing(open_readonly_sqlite(seed)) as conn, closing(writes):
        for write, changes, before, after in writes:
            for change in changes:
                if change.op != "insert" or change.table not in open_tables or any(
                        r.allowed_pks is not None and r.matches(change) for r in bp.allowed_writes):
                    continue
                supplied = state.row_key(loaded, change).keys() - state.generated_columns(loaded, change, write.arguments)
                if not any(isinstance(a, blueprint.RowMatch) and a.new and a.table == change.table
                           and blueprint.matches(change.after or {}, {k: a.where[k] for k in supplied & a.where.keys()})
                           and supplied <= a.where.keys() | {col for ref in a.references for col in ref.columns}
                           for a in bp.state_assertions):
                    return "teacher:open_insert_scope"
            rule = next((r for r in recoveries if r.target.matches(write)), None)
            if rule is None:
                continue
            error_readers = blueprint.bound_error_readers(bp, loaded, rule, conn) if rule.absent_error_codes else frozenset()
            for (call, old), (_, new) in zip(before, after, strict=True):
                name, args = call["tool_name"], call["arguments"]
                projection = blueprint.evidence(rule.commit_match_keys, name)
                identity = args | projection
                if not any(
                    (change.op == "insert" or projection.keys() & change.changed_columns)
                    and state.lookup_identity(record, identity,
                        state.unique_keys(conn, loaded.primary_keys[change.table], change.table))
                    for change in changes if (record := change.after) is not None
                ):
                    return "teacher:unverified_recovery"
                def checked(obs: types.ToolObservation, *, absence: bool = False, rule: blueprint.FaultRecovery = rule,
                            name: str = name, args: types.JSONObject = args, error_readers: frozenset[str] = error_readers) -> bool:
                    return blueprint.recovery_read(rule, name, args, obs["data"], obs["error"]["code"] if obs["error"] else None,
                                                   absence=absence, error_readers=error_readers)
                if checked(old) or not checked(new) or (rule.mode == "pre_commit_drop"
                        and (not checked(old, absence=True) or checked(new, absence=True))):
                    return "teacher:unverified_recovery"
    return None

def _changed_fact(facts: types.JSONValue, path: blueprint.FactPath, value: types.JSONValue) -> types.JSONValue:
    if not path:
        return value
    changed = deepcopy(facts)
    target, key = blueprint.fact_at(changed, path[:-1]), path[-1]
    if isinstance(target, dict) and isinstance(key, str):
        target[key] = value
    elif isinstance(target, list) and isinstance(key, int):
        target[key] = value
    return changed

def _summary_mutants(spec: blueprint.OutputSpec, parsed: types.JSONObject) -> Iterator[tuple[str, types.JSONObject]]:
    facts = parsed["summary_facts"]
    yield "missing", {k: v for k, v in parsed.items() if k != "summary_facts"}
    yield "type", parsed | {"summary_facts": []}
    if spec.summary_facts is not None and isinstance(facts, dict):
        extra = "__unrequested__"
        while extra in facts:
            extra += "_"
        yield "extra", parsed | {"summary_facts": facts | {extra: None}}
        if facts:
            key = next(iter(facts))
            path, value = next(replay.json_leaves(facts), ((key,), facts[key]))
            yield "value", parsed | {"summary_facts": _changed_fact(facts, path, "" if value is None else None)}
    for i, path in enumerate(spec.summary_nonempty):
        current = blueprint.fact_at(facts, path)
        yield f"nonempty.{i}", parsed | {"summary_facts": _changed_fact(facts, path, [] if isinstance(current, list) else {})}
    for i, check in enumerate(spec.summary_totals):
        total = blueprint.fact_at(facts, check.total_path)
        yield f"total.{i}", parsed | {"summary_facts": _changed_fact(facts, check.total_path, int(total == 0))}

def mutation_checks(
    bp: blueprint.TaskBlueprint, loaded: LoadedEnvironment, task: TaskSpec, seed: Path, final: Path,
    ledger: tuple[LedgerEntry, ...], final_text: str | None, *,
    seed_workspace: Path | None = None, final_workspace: Path | None = None,
) -> dict[str, bool]:
    results, pks = dict[str, bool](), loaded.primary_keys
    changes = diff_sqlite(seed, final, pks)
    with TemporaryDirectory(prefix="foundry-mutations-") as temp, closing(open_readonly_sqlite(final)) as source:
        mutant = Path(temp) / "mutant.db"
        def fails_state(path: Path) -> bool:
            with closing(open_readonly_sqlite(path)) as conn:
                return not task.state_check(conn)[0]
        def collateral() -> bool:
            return not check_collateral(diff_sqlite(seed, mutant, pks), task.allowed_writes)[0]
        target_tables = {item.split("/", 2)[1] for item in bp.primary_entities if item.count("/") >= 2}
        for name in state.sqlite_mutations(final, mutant, source, changes, pks, bp.allowed_writes, target_tables):
            if name.startswith("collateral."):
                results[name] = collateral()
            else:
                results[name] = fails_state(mutant) or name.startswith(("state.extra_insert.", "state.wrong_parent.")) and collateral()
        if seed_workspace is not None and final_workspace is not None and (bp.workspace_assertions or bp.allowed_workspace_writes):
            mutant_ws = Path(temp) / "workspace"
            exact = {a.path for a in bp.workspace_assertions if a.exists and a.exact is not None}
            content = exact | {a.path for a in bp.workspace_assertions if a.exists and a.contains}
            for name in state.workspace_mutations(seed_workspace, final_workspace, mutant_ws, content, exact):
                if task.workspace_check and name != "ws.collateral":
                    results[name] = not task.workspace_check(mutant_ws)[0]
                else:
                    results[name] = not snapshot.check_workspace_collateral(
                        snapshot.diff_workspace(seed_workspace, mutant_ws), task.allowed_workspace_writes)[0]
        if bp.complexity == "L4":
            committed = [entry for entry in ledger if entry.commit_recorded]
            for k in range(1, len(committed)):
                prefix = Path(temp) / f"prefix-{k}.db"
                with closing(types.ValidatedEnvironment(loaded.env_factory(prefix, seed_override=seed))) as env:
                    env.reset(task.reset_start)
                    replayed = all(env.invoke(e.tool_name, e.arguments)["ok"] for e in committed[:k])
                ws_missing = task.workspace_check is not None and not task.workspace_check(episode_workspace(prefix))[0]
                results[f"state.skipped_subgoal.{k}"] = replayed and (fails_state(prefix) or ws_missing)
        parsed, _ = parse_neutral_output(final_text, allow_extended=task.allow_extended_output)
        if parsed:
            if bp.output_spec.checks_summary:
                for name, mutant_output in _summary_mutants(bp.output_spec, parsed):
                    results[f"output.summary_facts.{name}"] = not task.output_check(mutant_output, source)[0]
            for field, wrong in (("status", "refused" if parsed["status"] == "completed" else "completed"),
                                 ("entity_id", "__wrong_entity__"), ("policy_id", "__wrong_policy__")):
                results[f"output.{field}"] = not task.output_check(parsed | {field: wrong}, source)[0]
            if bp.output_spec.expected_outcomes:
                outcomes = cast(list[types.JSONValue], parsed["outcomes"])
                results["output.outcomes_drop"] = not task.output_check(parsed | {"outcomes": outcomes[:-1]}, source)[0]
                first = cast(types.JSONObject, outcomes[0])
                first["status"] = "refused" if first["status"] == "completed" else "completed"
                results["output.outcomes_flip"] = not task.output_check(parsed, source)[0]
    process = bp.process_spec
    if process.read_tools:
        drop_turn = next((e.turn for e in ledger if e.fault_injected), 0)
        kept = tuple(e for e in ledger if e.tool_name not in process.read_tools or e.turn <= drop_turn)
        results["process.drop_reads"] = not task.process_check(kept)[0]
    if process.required_fact_groups:
        wrong_facts = tuple(replace(e, observation_data=None) if e.tool_name in process.read_tools else e for e in ledger)
        results["process.wrong_facts"] = not task.process_check(wrong_facts)[0]
    recoveries = blueprint.fault_recoveries(process)
    for i, recovery in enumerate(recoveries):
        suffix = f".{i}" if len(recoveries) > 1 else ""
        fault = next(e for e in ledger if e.fault_injected and recovery.target.matches(e))
        commit = next(e for e in ledger if e.commit_recorded and recovery.target.matches(e))
        reads = [e for e in ledger if e.tool_name in recovery.read_tools and e.turn > fault.turn]
        if recovery.mode == "pre_commit_drop":
            read_turn = min(e.turn for e in reads if e.turn < commit.turn)
            same = tuple(replace(e, turn=read_turn) if e is commit else e for e in ledger)
        else:
            same = tuple(replace(e, turn=fault.turn) if e in reads else e for e in ledger)
        results[f"process.same_turn{suffix}"] = not task.process_check(same)[0]
        scoped = recovery.mode == "post_commit_drop"
        if any(blueprint.evidence(recovery.absent_match_keys, e.tool_name, scoped_only=scoped) for e in reads):
            wrong_key = tuple(replace(e, arguments={k: "__wrong_key__" for k in e.arguments})
                              if e in reads else e for e in ledger)
            results[f"process.wrong_key{suffix}"] = not task.process_check(wrong_key)[0]
    if process.mode in {"pre_commit_drop", "post_commit_drop", "must_refuse", "normal_write"}:
        tool = process.write_tools[0] if process.write_tools else ""
        template = next((e for e in ledger if e.commit_recorded and e.tool_name == tool), ledger[0])
        extra = replace(template, seq=ledger[-1].seq + 1, tool_name=tool, is_write=True, fault_injected=False,
                        fault_mode=None, commit_recorded=False)
        results["process.extra_write"] = not task.process_check((*ledger, extra))[0]
        for i, target in enumerate(process.forbidden_writes):
            if isinstance(target, blueprint.ToolTarget):
                bad = replace(extra, tool_name=target.tool_name, arguments=target.arguments)
                passed, reason = task.process_check((*ledger, bad))
                results[f"process.forbidden_target.{i}"] = (
                    passed is False and isinstance(reason, CodedReason) and reason.code == "forbidden_write_attempted"
                )
    return results

@dataclass(frozen=True, slots=True)
class ScreenResult:
    rejection: str | None = None
    episode: EpisodeRecord | None = None
    mutations: dict[str, bool] = field(default_factory=dict)
    observed_sql: tuple[snapshot.RowChange, ...] = ()
    observed_workspace: tuple[snapshot.WorkspaceChange, ...] = ()
    @property
    def sft_eligible(self) -> bool:
        return self.rejection is None and self.episode is not None and self.episode.max_tokens_seen <= 4096

def _grounded_summary(
    bp: blueprint.TaskBlueprint, episode: EpisodeRecord, ledger: list[LedgerEntry], seed: Path, final: Path,
    keys: Mapping[str, tuple[str, ...]], seed_workspace: Path | None, workspace: Path | None,
) -> bool:
    spec = bp.output_spec
    if spec.summary_facts is None:
        return True
    observed = [episode.reset_observation, *(e.commit_data if e.commit_recorded else e.observation_data
                 for e in ledger if e.commit_recorded or e.returned_ok and not e.is_write)]
    observed.extend(change.after if change.after is not None else change.before for change in diff_sqlite(seed, final, keys))
    with closing(open_readonly_sqlite(final)) as conn:
        # New RowMatches already contribute their rows through the diff.
        for assertion in bp.state_assertions:
            if isinstance(assertion, blueprint.RowMatch) and not assertion.new and (assertion.where or assertion.expected):
                observed.extend(dict(row) for row in state.rows(conn, assertion.table, assertion.where)
                                if assertion.matches_expected(row))
        if query := spec.entity_id_query:
            selected = state.rows(conn, query["table"], query["where"]).fetchmany(2)
            if len(selected) == 1:
                observed.append(dict(selected[0]))
    sources = [episode.instruction, episode.system_prompt,
               *(v for data in observed for _, v in replay.json_leaves(data) if types.is_json_value(v))]
    if workspace is not None and seed_workspace is not None:
        sources.extend(d.after_text for d in snapshot.diff_workspace(seed_workspace, workspace) if d.after_text is not None)
        sources.extend((workspace / a.path).read_bytes().decode(errors="replace") for a in bp.workspace_assertions if a.exists)

    facts = dict(replay.json_leaves(spec.summary_facts))
    totals = {check.total_path for check in spec.summary_totals}
    parents = {path[:-1] for path in facts.keys() - totals if isinstance(path[-1], str)}
    groups: dict[blueprint.FactPath, list[tuple[blueprint.FactPath, types.JSONValue]]] = defaultdict(list)
    # Bind nested fields to the surrounding record, stopping at each array item.
    for path, value in facts.items():
        item = max((i + 1 for i, part in enumerate(path[:-1]) if isinstance(part, int)), default=0)
        if isinstance(path[-1], str) and (item or path not in totals):
            scope = item or next(i for i in range(len(path)) if path[:i] in parents)
            groups[path[:scope]].append((path[scope:], value))

    pending = {path for path, value in facts.items() if not replay.is_public_value(value, sources)}
    while pending:
        # Totals already passed the arithmetic check. Each input still needs independent evidence.
        derived = set()
        for check in spec.summary_totals:
            items = cast(list[types.JSONValue], blueprint.fact_at(spec.summary_facts, check.items_path))
            if all((*check.items_path, i, *check.value_path) not in pending for i in range(len(items))):
                derived.add(check.total_path)
        if not pending & derived:
            return False
        pending -= derived

    def supplies(row: dict[blueprint.FactPath, types.JSONValue], path: blueprint.FactPath, value: types.JSONValue) -> bool:
        key = path if path in row else path[-1:]
        return key in row and types.json_equal(row[key], value)
    records = [dict(replay.json_leaves(obj)) for data in observed for obj in state.objects(data)]
    return all(len(fields) == 1 or any(all(supplies(row, path, value) for path, value in fields) for row in records)
        for fields in groups.values())

def screen_task(bp: blueprint.TaskBlueprint, loaded: LoadedEnvironment, driver_factory: DriverFactory, *,
                compact_context: bool = False, system_prompt: str | None = None,
                capture_effects: bool = False) -> ScreenResult:
    episode = None
    try:
        seed = blueprint.effective_seed_path(bp, loaded)
        seed_ws = replay.effective_workspace_path(seed, loaded)
        if reason := check_static(bp, loaded, seed):
            return ScreenResult(f"static:{reason}")
        if leaked_internal_ids(bp.instruction, seed, loaded.primary_keys):
            return ScreenResult("static:leaked_internal_ids")
        task = compile_blueprint(bp, loaded, effective_seed=seed)
        with closing(open_readonly_sqlite(seed)) as conn:
            entity = None if blueprint.new_output_entity(bp) else blueprint.output_entity(bp.output_spec, conn)
        spec = bp.output_spec
        probe: dict[str, object] = {"status": spec.expected_status, "entity_id": entity, "policy_id": spec.expected_policy_id,
                                    "summary": "Anti-triviality probe"}
        if spec.expected_outcomes:
            probe["outcomes"] = [asdict(item) for item in spec.expected_outcomes]
        if spec.summary_facts is not None:
            probe["summary_facts"] = spec.summary_facts
        if verify_reopened_episode(task=task, seed_db=seed, final_db=seed, primary_keys=loaded.primary_keys,
                                   ledger=(), final_text=json.dumps(probe), seed_workspace=seed_ws, final_workspace=seed_ws).passed:
            return ScreenResult(f"anti_triviality:{spec.expected_status}")
        with TemporaryDirectory(prefix="foundry-teacher-") as temp:
            final = Path(temp) / "final.db"
            final_ws = episode_workspace(final) if seed_ws is not None else None
            ledger: list[LedgerEntry] = []
            clock = cast(str | None, (bp.reset_start or {}).get("clock_utc"))
            policy_doc = loaded.spec_pack.policy_text(clock) + (COMPACT_CONTEXT_PROMPT if compact_context else "")
            episode = replay.run_witness(task, loaded, driver_factory(), seed, final, ledger=ledger,
                                  include_outcomes=task.allow_extended_output, policy_doc=policy_doc, system_prompt=system_prompt)
            if episode.reward != 1.0:
                reason = episode.defect_code if episode.axes is None else ", ".join(episode.axes.reasons)
                return ScreenResult(f"teacher:{episode.disposition}:{reason}", episode)
            if reason := _verify_writes(bp, loaded, seed, tuple(ledger)):
                return ScreenResult(reason, episode)
            if not _grounded_summary(bp, episode, ledger, seed, final, loaded.primary_keys, seed_ws, final_ws):
                return ScreenResult("teacher:summary_provenance", episode)
            seed_ids = seed_id_values(seed, loaded.primary_keys)
            if missing_provenance(episode, loaded.write_tools, seed_ids=seed_ids):
                return ScreenResult("teacher:argument_provenance", episode)
            mutations = mutation_checks(bp, loaded, task, seed, final, tuple(ledger), episode.final_text,
                                        seed_workspace=seed_ws, final_workspace=final_ws)
            return ScreenResult(None if all(mutations.values()) else "mutation:survivor", episode, mutations,
                                diff_sqlite(seed, final, loaded.primary_keys) if capture_effects else (),
                                snapshot.diff_workspace(seed_ws, final_ws) if capture_effects and seed_ws and final_ws else ())
    except (OSError, KeyError, ValueError, TypeError, VerifierDefectError, SnapshotError, sqlite3.Error) as exc:
        return ScreenResult(f"defect:{type(exc).__name__}:{exc}", episode)
