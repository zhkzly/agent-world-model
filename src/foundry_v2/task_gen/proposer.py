"""Propose from public contracts, ground in SQLite, and submit blind evidence for audit."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from itertools import islice, product
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, NotRequired, TypedDict, cast, get_args

from foundry_v2.env_gen.backend import CodeGenBackend
from foundry_v2.env_gen.loader import LoadedEnvironment
from foundry_v2.proxy import FaultRule
from foundry_v2.snapshot import RowChange, backup_sqlite, diff_sqlite, ident, open_readonly_sqlite, workspace_digest
from foundry_v2.task_gen import blueprint as bp
from foundry_v2.task_gen.blueprint import RefusalFact, ScenarioCall
from foundry_v2.task_gen.diversity import load_seed_rows, relevant_seed_rows, stratified_sample, timestamp
from foundry_v2.task_gen.synthesizer import REGISTERS, SynthesisUsage, TokenBudgetExhausted, complete_packet
from foundry_v2.task_spec import effective_workspace_path, seed_override_relpath
from foundry_v2.types import JSONObject, JSONValue, ToolObservation, ValidatedEnvironment
from foundry_v2.verifier import ComplexityTier

Kind = Literal["l1_direct", "l2_chain", "m1_fault_twin", "m2_boundary_twin", "l4_composite"]
TWIN_KINDS = ("m1_fault_twin", "m2_boundary_twin")
PREVIOUS = re.compile(r"\{\{\$prev\.([^{}]+)\}\}")
POLICY_ID = re.compile(r"POL-[\w-]+")

class Boundary(TypedDict, total=False):
    reset_clock_utc: str
    target_calls: list[ScenarioCall]
    instruction: str

class ScenarioRecipe(TypedDict):
    kind: Kind
    instruction: str
    style_register: str
    reset_clock_utc: str
    target_entity: bp.EntityQuery
    target_calls: list[ScenarioCall]
    read_probes: list[ScenarioCall]
    expected_outcome: Literal["succeed", "refuse"]
    expected_policy_id: NotRequired[str]
    refusal_facts: NotRequired[list[RefusalFact]]
    outside: NotRequired[Boundary]

@dataclass(frozen=True, slots=True)
class GroundedRecipe:
    blueprint: bp.TaskBlueprint
    audit_case: dict[str, object]
    refusal_tables: frozenset[str] = frozenset()

class GroundingError(ValueError):
    def __init__(self, reason: str, policy: str | None = None) -> None:
        super().__init__(reason)
        self.unobservable_policy = policy

def pack_world_context(loaded: LoadedEnvironment, effective_seed: Path) -> dict[str, object]:
    data = load_seed_rows(effective_seed, loaded.primary_keys)
    with closing(open_readonly_sqlite(effective_seed)) as conn:
        tables = {table: {
            "columns": [dict(r) for r in conn.execute(f"PRAGMA table_info({ident(table)})")],
            "foreign_keys": [dict(r) for r in conn.execute(f"PRAGMA foreign_key_list({ident(table)})")],
            "row_count": len(records), "sample_rows": stratified_sample(records),
        } for table, records in data.items()}
    pack = loaded.spec_pack
    return {"clock_utc": pack.clock_utc, "tables": tables, "policies": [asdict(p) for p in pack.policies],
            "tools": [asdict(t) for t in pack.tools]}

PROPOSAL_PROMPT = """Propose tasks using the supplied policies, contracts, sample rows, targets, quotas and steering directives.
Never repeat any scenario in already_tried_scenarios or reuse excluded_entities; focus only on buckets with remaining_quotas_by_bucket > 0 and explore diverse tools, policies and seed rows.
Cover all unfilled buckets in request.quotas_by_bucket, or choose any bucket when no quotas are specified.
Use m1_fault_twin and m2_boundary_twin for their paired buckets.
For normal_l1_l2, vary l1_direct, l2_chain and l4_composite across proposals.
Return {"recipes": [...]}. Each recipe has kind, instruction, style_register (supplied), reset_clock_utc (ISO-8601 UTC),
target_entity {"table": "...", "where": {...}, "column": "reported ID column"} (unique seed or new row),
target_calls and read_probes (lists of {"tool_name": "...", "arguments": {...}}), and expected_outcome "succeed".
l1_direct uses one write. l2_chain uses a lookup supplying a write operand. l4_composite uses two or three dependent writes.
Use {{$prev.field}} to copy a full argument value from the prior write or last read.
m1_fault_twin uses one non-idempotent write and a public read that distinguishes pre- and post-write state.
m2_boundary_twin uses one write, expected_policy_id and outside (overrides reset_clock_utc, target_calls or instruction).
Use the exact boundary clock or operand value on the allowed side and a clock or value just outside it on the refusal side.
Supply refusal_facts [{"table": "...", "where": {full primary key or parent foreign key}, "fields": ["column", ...]}] with the decisive existing row facts that prove the refusal.
For a balance based on detail rows, use the parent selector and list every decisive numeric column with aggregate "sum".
Provide reachable reads. The two sides share the entity, action and style.
Only omit an operand or ID if a public read tool in tools can uniquely look it up from public facts given in instruction.
Put every other required operand and ID, including IDs for related entities, explicitly in instruction.
Use a human name alone only if a public read tool can uniquely resolve it.
State exactly which public ID to report in entity_id. Keep instructions neutral and omit procedural hints and raw JSON.
Each twin uses two slots."""

def _calls(value: JSONValue) -> bool:
    return isinstance(value, list) and all(isinstance(c, dict) and isinstance(c.get("tool_name"), str)
                                           and isinstance(c.get("arguments"), dict) for c in value)

def _valid_recipe(raw: JSONValue) -> bool:
    if not isinstance(raw, dict) or raw.get("kind") not in get_args(Kind) or raw.get("expected_outcome") != "succeed":
        return False
    entity, outside = raw.get("target_entity"), raw.get("outside")
    return (all(isinstance(raw.get(k), str) and raw[k] for k in ("instruction", "reset_clock_utc"))
            and raw.get("style_register") in REGISTERS and _calls(raw.get("target_calls")) and _calls(raw.get("read_probes"))
            and isinstance(entity, dict) and isinstance(entity.get("where"), dict)
            and all(isinstance(entity.get(k), str) for k in ("table", "column"))
            and isinstance(raw.get("expected_policy_id", ""), str) and isinstance(raw.get("refusal_facts", []), list)
            and (outside is None if raw["kind"] != "m2_boundary_twin" else (
                 isinstance(outside, dict) and bool(outside) and bool(raw.get("expected_policy_id"))
                 and all(_calls(v) if k == "target_calls" else k in Boundary.__annotations__ and isinstance(v, str) and v
                         for k, v in outside.items()))))

def propose_recipes(
    context: dict[str, object], request: bp.SynthesisRequest, backend: CodeGenBackend, stats: SynthesisUsage, *,
    remaining: Callable[[], int] | None = None, candidate_limit: int | None = None, batch_size: int = 4,
) -> Iterator[list[ScenarioRecipe]]:
    stop = min(request.max_candidates, candidate_limit if candidate_limit is not None else request.max_candidates)
    invalid_batches = 0
    while (limit := min(batch_size, stop - stats.candidates)) > 0:
        packet = {**context, "request": {k: getattr(request, k) for k in (
            "mode", "rng_seed", "target_mechanisms", "target_policies", "target_write_tools", "quotas_by_bucket",
            "steering_directives")},
            "style_registers": REGISTERS, "max_candidates": limit, "batch": stats.drafts}
        over_budget = False
        try:
            drafts = complete_packet(backend, stats.proposal, PROPOSAL_PROMPT, packet,
                remaining=remaining() if remaining else request.max_llm_tokens - stats.total_tokens,
                maximum=max(2400, 1400 * limit)).get("recipes")
        except TokenBudgetExhausted as exc:
            over_budget, drafts = True, exc.args[0].get("recipes", []) if exc.args else []
        except ValueError:
            drafts = None
        if not isinstance(drafts, list) or not drafts:
            if over_budget or not isinstance(drafts, list):
                stats.rejected["proposal:token_budget" if over_budget else "proposal:invalid_batch"] += 1
                invalid_batches += 1
                if not over_budget and invalid_batches < 2:
                    continue
            return
        invalid_batches = 0
        accepted, start = [], stats.candidates
        for raw in drafts:
            size = 2 if isinstance(raw, dict) and raw.get("kind") in TWIN_KINDS else 1
            stats.drafts += 1
            stats.proposed += size
            if size > limit:
                stats.rejected["proposal:candidate_budget"] += size
            else:
                limit -= size
                stats.candidates += size
                if not over_budget and _valid_recipe(raw):
                    accepted.append(cast(ScenarioRecipe, raw))
                else:
                    stats.rejected["proposal:token_budget" if over_budget else "proposal:invalid_recipe"] += size
        if over_budget or stats.candidates == start:
            return
        yield accepted

def _resolve(value: JSONValue, previous: JSONValue) -> JSONValue:
    if isinstance(value, dict):
        return {k: _resolve(v, previous) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, previous) for v in value]
    if isinstance(value, str) and (match := PREVIOUS.fullmatch(value)):
        if isinstance(previous, dict) and match[1] in previous:
            return previous[match[1]]
        for row in bp.objects(previous):
            if match[1] in row:
                return row[match[1]]
        raise GroundingError(f"unresolved_previous_field:{match[1]}")
    return value

def _error(obs: ToolObservation) -> str:
    return obs["error"]["code"] if obs["error"] else ""

def _discover(loaded: LoadedEnvironment, sources: list[JSONObject], max_calls: int = 64) -> Iterator[ScenarioCall]:
    return islice(_read_calls(loaded, sources), max_calls)

def _read_calls(loaded: LoadedEnvironment, sources: list[JSONObject]) -> Iterator[ScenarioCall]:
    for tool in loaded.spec_pack.tools:
        if tool.is_write:
            continue
        required = cast(list[str], tool.input_schema.get("required", []))
        properties = cast(dict[str, JSONObject], tool.input_schema.get("properties", {}))
        choices = [{json.dumps(row[k], sort_keys=True): row[k] for row in sources if k in row}.values() for k in required]
        for values in product(*choices):
            keys = dict(zip(required, values, strict=True))
            yield {"tool_name": tool.name, "arguments": keys}
            for row in sources:
                if extra := {k: row[k] for k in properties.keys() & row.keys() - keys.keys()}:
                    yield {"tool_name": tool.name, "arguments": keys | extra}

def _run_case(loaded: LoadedEnvironment, recipe: ScenarioRecipe, seed: Path,
              family: str, tags: tuple[bp.MechanismTag, ...]) -> list[GroundedRecipe]:
    clock = recipe["reset_clock_utc"]
    calls, probes = recipe["target_calls"], recipe["read_probes"]
    tools = {tool.name: tool for tool in loaded.spec_pack.tools}
    kind, target = recipe["kind"], recipe["target_entity"]
    refused = recipe["expected_outcome"] == "refuse"
    if ((start_time := timestamp(clock)) is None or target["table"] not in loaded.primary_keys
            or len(calls) not in (range(2, 4) if kind == "l4_composite" else (1,))
            or any(c["tool_name"] not in loaded.write_tools for c in calls)
            or any(c["tool_name"] not in tools.keys() - loaded.write_tools for c in probes)):
        raise GroundingError("invalid_case_contract")
    policies = tuple(dict.fromkeys(p for c in calls for p in tools[c["tool_name"]].policy_ids))
    if recipe.get("expected_policy_id", "") not in ("", *policies):
        raise GroundingError("unknown_case_policy")
    with TemporaryDirectory(prefix="foundry-ground-") as temp:
        work, prior, post = (Path(temp) / name for name in ("work.db", "prior.db", "post.db"))
        def snapshot(path: Path) -> tuple[RowChange, ...]:
            return diff_sqlite(path, work, loaded.primary_keys)
        reset: JSONObject = {"clock_utc": clock}
        with closing(ValidatedEnvironment(loaded.env_factory(work, seed_override=seed))) as env:
            initial = env.reset(reset)
            if not isinstance(initial, dict) or initial.get("clock_utc") != clock or snapshot(seed):
                raise GroundingError("reset_clock_or_state")
            def read(call: ScenarioCall, baseline: Path = seed) -> ToolObservation:
                observation = env.invoke(call["tool_name"], call["arguments"])
                if snapshot(baseline):
                    raise GroundingError(f"dirty_read:{call['tool_name']}")
                return observation
            explicit = [(call, read(call)) for call in probes]
            before = explicit
            if kind == "m1_fault_twin" or refused:
                sources = [target["where"], *bp.objects(initial), *(c["arguments"] for c in calls if not PREVIOUS.search(json.dumps(c))),
                           *(r for c, obs in explicit for r in [c["arguments"], *bp.objects(obs["data"])])]
                unique = {json.dumps(c, sort_keys=True): (c, obs) for c, obs in explicit}
                for call in _discover(loaded, sources):
                    key = json.dumps(call, sort_keys=True)
                    if key not in unique:
                        unique[key] = call, read(call)
                before = list(unique.values())
            executed: list[ScenarioCall] = []
            creation_args: dict[tuple[str, tuple[JSONValue, ...]], JSONObject] = {}
            first: tuple[RowChange, ...] = ()
            previous = explicit[-1][1]["data"] if explicit else None
            error = ""
            for call in calls:
                tool, args = call["tool_name"], cast(JSONObject, _resolve(call["arguments"], previous))
                executed.append({"tool_name": tool, "arguments": args})
                backup_sqlite(work, prior)
                result = env.invoke(tool, args)
                step, error, previous = snapshot(prior), _error(result), result["data"]
                if refused:
                    if result["ok"] or step or error == loaded.timeout_code or error.startswith("contract.") or error.rsplit(".", 1)[-1] in {"invalid_arguments", "timeout"}:
                        raise GroundingError(f"expected_business_refusal:{tool}:{error or 'success'}")
                elif not result["ok"] or not step or any(c.table not in tools[tool].mutates_tables for c in step):
                    raise GroundingError(f"expected_in_scope_write:{tool}:{error or 'empty_or_out_of_scope_diff'}")
                for change in step:
                    if change.op == "insert":
                        creation_args[change.table, change.pk] = args
                    for col in change.changed_columns:
                        if change.after is not None and col.endswith("_utc") and (value := change.after[col]) is not None:
                            written = timestamp(value)
                            if written is None or written < start_time:
                                raise GroundingError(f"write_clock:{change.table}.{col}={value!r}; expected at or after {clock}")
                if len(executed) == 1:
                    first = step
            changes = snapshot(seed)
            for path in (work, seed):
                with closing(open_readonly_sqlite(path)) as conn:
                    if found := bp.rows(conn, target["table"], target["where"]).fetchmany(2):
                        break
            if len(found) != 1:
                raise GroundingError("unresolved_target_entity")
            row = dict(found[0])
            if target["column"] not in row:
                raise GroundingError("invalid_target_column")
            if not isinstance(row[target["column"]], (str, int)):
                raise GroundingError("unresolved_target_entity")
            root = {k: row[k] for k in loaded.primary_keys[target["table"]]}
            identity = target["table"], tuple(root.values())
            writers = tuple(c["tool_name"] for c in executed)
            base = bp.ProcessSpec("normal_write", writers, expected_write_counts=dict(Counter(writers)))
            if kind == "l4_composite":
                touched = {(c.table, c.pk) for c in changes}
                primary = [c for c in first if (c.table, c.pk) == identity] or [
                    c for c in first if c.op == "insert" or bp.matches(executed[0]["arguments"], bp.row_key(loaded, c))]
                if not changes or not primary or any((c.table, c.pk) not in touched for c in primary):
                    raise GroundingError("reverted_first_subgoal")
            if kind == "l2_chain":
                operands = executed[0]["arguments"]
                facts: JSONObject = {}
                for call, obs in explicit:
                    for item in bp.objects(obs["data"]):
                        learned = {k: v for k, v in operands.items() if k not in call["arguments"] and bp.matches(item, {k: v})}
                        if learned and obs["ok"]:
                            facts.setdefault(call["tool_name"], learned)
                if not facts:
                    raise GroundingError("no_public_lookup_operand")
                base = replace(base, read_tools=tuple(sorted(facts)), decisive_read_fields=facts)
            processes: tuple[bp.ProcessSpec, ...] = (base,)
            if refused:
                denial = bp.bind_refusal(loaded, seed, recipe.get("refusal_facts", []), before, base)
                if denial is None:
                    raise GroundingError("unobservable_refusal_facts", recipe.get("expected_policy_id"))
                processes = (denial,)
            elif kind == "m1_fault_twin":
                backup_sqlite(work, post)
                repeat = Path(temp) / "repeat.db"
                with closing(ValidatedEnvironment(loaded.env_factory(repeat, seed_override=post))) as scratch:
                    repeated_reset = scratch.reset(reset)
                    if not isinstance(repeated_reset, dict) or repeated_reset.get("clock_utc") != clock or diff_sqlite(post, repeat, loaded.primary_keys):
                        raise GroundingError("idempotency_probe_reset")
                    duplicate = scratch.invoke(writers[0], executed[0]["arguments"])
                if duplicate["ok"] and not diff_sqlite(post, repeat, loaded.primary_keys):
                    raise GroundingError("idempotent_write")
                relevant = [c for c in changes if c.op == "insert" or (c.table, c.pk) == identity]
                after = [(call, read(call, post)) for call, _ in before]
                recovery = bp.bind_fault_recovery(loaded, before, after, relevant, base, executed[0]["arguments"], seed=seed)
                if recovery is None:
                    raise GroundingError("no_entity_bound_recovery")
                processes = recovery
        if snapshot(seed) != changes:
            raise GroundingError("close_changed_state")
    anchors: defaultdict[str, list[JSONObject]] = defaultdict(list, {target["table"]: [root]})
    for change in changes:
        if record := change.after or change.before:
            anchors[change.table].append(record)
    for table, pk in loaded.primary_keys.items():
        anchors[table].extend({k: c["arguments"][k] for k in pk} for c in executed if set(pk) <= c["arguments"].keys())
    if refused:
        for fact in recipe.get("refusal_facts", []):
            anchors[fact["table"]].append(fact["where"])
    audit: dict[str, object] = {"policy_text": loaded.spec_pack.policy_text(clock), "tool_contracts": [asdict(t) for t in tools.values()],
             "pre_state": relevant_seed_rows(seed, loaded.primary_keys, anchors), "instruction": recipe["instruction"],
             "reset_clock_utc": clock, "target_calls": executed,
             **({"error_code": error} if refused else {"observed_diff": [
                 {"table": c.table, "op": c.op, "pk": c.pk, "before": c.before, "after": c.after} for c in changes]})}
    rules, assertions = bp.obligations(loaded, changes, seed=seed, creation_args=creation_args)
    domain = loaded.spec_pack.domain_id
    entities = {f"{domain}/{identity[0]}/{list(identity[1])!r}"}
    entities.update(f"{domain}/{c.table}/{list(c.pk)!r}" for c in changes)
    if refused:
        for fact in recipe.get("refusal_facts", []):
            table, where = fact["table"], fact["where"]
            pk = loaded.primary_keys[table]
            selector = [where[k] for k in pk] if set(pk) <= where.keys() else sorted(where.items())
            entities.add(f"{domain}/{table}/{selector!r}")
    hashes = bp.bundle_digest(loaded), bp.digest(seed)
    override = seed_override_relpath(seed, loaded.bundle_dir) if seed.resolve() != loaded.seed_db else None
    ws = effective_workspace_path(seed, loaded) if override else None
    result_cases: list[GroundedRecipe] = []
    for tag, process in zip(tags, processes, strict=True):
        tiers: dict[bp.MechanismTag, ComplexityTier] = {"l1_direct": "L1", "l2_chain": "L2", "l4_composite": "L4"}
        tier = tiers.get(tag, "L3")
        reads = tuple(f"read:{r}" for r in process.read_tools)
        writes = tuple(f"write:{w}" for w in writers)
        pattern = reads if refused else (*reads, *writes)
        faults: tuple[FaultRule, ...] = ()
        if process.mode in ("pre_commit_drop", "post_commit_drop"):
            faults = (FaultRule(writers[0], 1, process.mode, loaded.timeout_code, loaded.timeout_message),)
            pattern = (*writes, *reads, *(writes if process.mode == "pre_commit_drop" else ()))
        policy = recipe.get("expected_policy_id")
        task = bp.TaskBlueprint(f"{family}-{tag}", family, domain, tag if tag in bp.BUCKETS else bp.BUCKETS[0], tier, tag,
            policies, *hashes, override,
            reset, recipe["instruction"],
            recipe["style_register"], faults, rules, assertions, process,
            bp.OutputSpec("refused" if refused else "completed", policy if refused else None, str(row[target["column"]])),
            tuple(sorted(entities)), tuple(sorted(set(process.read_tools + writers))), pattern,
            (frozenset(process.expected_write_counts), pattern, tag, policy or tier), policy_id=policy or None,
            effective_workspace_digest=workspace_digest(ws) if ws is not None else None)
        result_cases.append(GroundedRecipe(task, audit,
            frozenset(fact["table"] for fact in recipe.get("refusal_facts", ())) if refused else frozenset()))
    return result_cases

def ground_recipe(loaded: LoadedEnvironment, recipe: ScenarioRecipe, *, seed_override: Path | None = None) -> list[GroundedRecipe]:
    """Ground all members of a recipe atomically, without a model or service-source inspection."""
    seed = seed_override or loaded.seed_db
    family = hashlib.sha256(json.dumps([loaded.spec_pack.domain_id, recipe["kind"], recipe["reset_clock_utc"],
        recipe["target_entity"], recipe["target_calls"], {k: v for k, v in recipe.get("outside", {}).items() if k != "instruction"}],
        sort_keys=True).encode()).hexdigest()[:24]
    kind = recipe["kind"]
    if kind == "m2_boundary_twin":
        outside = cast(ScenarioRecipe, {**recipe, **recipe["outside"], "expected_outcome": "refuse"})
        if ([c["tool_name"] for c in recipe["target_calls"]] != [c["tool_name"] for c in outside["target_calls"]]):
            raise GroundingError("boundary_action_changed")
        inside = _run_case(loaded, recipe, seed, family, ("m2_just_inside",))
        denied = _run_case(loaded, outside, seed, family, ("m2_must_refuse",))
        if inside[0].blueprint.output_spec.entity_id_literal != denied[0].blueprint.output_spec.entity_id_literal:
            raise GroundingError("boundary_entity_changed")
        return inside + denied
    tags: tuple[bp.MechanismTag, ...] = ("m1_post_commit_drop", "m1_pre_commit_drop") if kind == "m1_fault_twin" else (kind,)
    return _run_case(loaded, recipe, seed, family, tags)

def audit_spec_compliance(
    cases: list[GroundedRecipe], backend: CodeGenBackend, stats: SynthesisUsage, *, remaining: int,
) -> dict[str, tuple[str, str]]:
    packet: dict[str, object] = {}
    case_ids: dict[str, str] = {}
    unique: dict[str, str] = {}
    for case in cases:
        serialized = json.dumps(case.audit_case, sort_keys=True)
        case_id = unique.setdefault(serialized, f"case_{len(unique) + 1}")
        case_ids[case.blueprint.task_id] = case_id
        packet.setdefault(case_id, case.audit_case)
    if not packet:
        return {}
    try:
        response = complete_packet(backend, stats.audit,
            'Independently compare each observed outcome with its policies, tool contracts, pre-state and request. '
            'Check the authorized operands, every item outcome, applicable refusal policy, and all durable effects including files. '
            'For a refusal, identify the exact deciding policy and list in required_fact_tables only tables that hold decisive facts '
            'proving the refusal. Include an empty or absent child table only if that absence causes the refusal. '
            'Apply the same refusal reporting to a refused item in a mixed result. For success without a refusal, use null and []. '
            'Use "ambiguous" for unclear or publicly unsolvable requests or missing decisive evidence, '
            '"mismatch" for policy disagreements, '
            'and "pass" only when the observed outcome complies. Return an object keyed by case ID with '
            '{"verdict":"pass|mismatch|ambiguous","policy_id":null,"required_fact_tables":[],"reason":"specific explanation"} '
            'for each case. Use a POL-... string for an applicable refusal policy.',
            packet, remaining=remaining, maximum=210 * len(packet))
    except (ValueError, TokenBudgetExhausted) as exc:
        return dict.fromkeys(case_ids, ("reject", "token_budget" if isinstance(exc, TokenBudgetExhausted) else "invalid_response"))
    results = {}
    for case in cases:
        task = case.blueprint
        expected = task.output_spec.expected_policy_id or next(
            (o.policy_id for o in task.output_spec.expected_outcomes if o.status == "refused"), None)
        item = response.get(case_ids[task.task_id])
        if (not isinstance(item, dict) or (verdict := item.get("verdict")) not in ("pass", "mismatch", "ambiguous")
                or not isinstance(reason := item.get("reason"), str) or not reason.strip()
                or re.fullmatch(r"[^\w]*POL-[\w-]+[^\w]*", reason) or "policy_id" not in item
                or not isinstance(tables := item.get("required_fact_tables", [] if expected is not None else None), list)
                or not all(isinstance(table, str) for table in tables)):
            results[task.task_id] = ("reject", "invalid_verdict")
            continue
        policy = item["policy_id"]
        if verdict == "pass":
            if expected is None:
                if policy is not None or tables:
                    verdict, reason = "mismatch", f"successful outcome has refusal policy or fact tables: {reason}"
            elif policy != expected:
                verdict, reason = "mismatch", f"refusal policy {policy!r} differs from {expected}: {reason}"
            elif not tables:
                verdict, reason = "mismatch", f"refusal audit has no required fact tables: {reason}"
            elif missing := set(cast(list[str], tables)) - case.refusal_tables:
                verdict, reason = "mismatch", f"uncompiled refusal facts in {', '.join(sorted(missing))}: {reason}"
        elif policy is not None and (not isinstance(policy, str) or not POLICY_ID.fullmatch(policy)):
            verdict, reason = "reject", "invalid_verdict"
        results[task.task_id] = (str(verdict), reason)
    return results
