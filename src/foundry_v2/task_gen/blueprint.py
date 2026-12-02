"""Typed task data and compilation into the frozen runtime's four verification axes."""

import hashlib
import json
import operator
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Literal, TypedDict, cast

from foundry_v2 import verifier
from foundry_v2.env_gen.loader import LoadedEnvironment
from foundry_v2.proxy import FaultRule, LedgerEntry
from foundry_v2.snapshot import RowChange, WorkspaceRule, WriteRule, ident, open_readonly_sqlite
from foundry_v2.types import JSONObject, JSONValue, ToolObservation

BUCKETS = ("normal_l1_l2", "m1_post_commit_drop", "m1_pre_commit_drop", "m2_must_refuse", "m2_just_inside")
MechanismTag = Literal[
    "l1_direct", "l2_chain", "m1_post_commit_drop", "m1_pre_commit_drop",
    "m2_must_refuse", "m2_just_inside", "l4_composite",
]
Op = Literal["==", "!=", "<", "<=", ">", ">=", "not_null"]
type Signature = tuple[frozenset[str], tuple[str, ...], MechanismTag, str]
OPS: dict[str, Callable[..., bool]] = {"==": operator.eq, "!=": operator.ne, "<": operator.lt,
       "<=": operator.le, ">": operator.gt, ">=": operator.ge}

@dataclass(frozen=True, slots=True)
class RowMatch:
    table: str
    where: JSONObject
    expected: dict[str, tuple[Op, JSONValue]]
    count: int = 1

@dataclass(frozen=True, slots=True)
class AggregateCheck:
    table: str
    where: JSONObject
    agg: Literal["count", "sum"]
    column: str | None = None
    op: Op = "=="
    value: int | float | None = None
    delta_vs_seed: int | float | None = None

@dataclass(frozen=True, slots=True)
class ProcessSpec:
    mode: Literal["normal_read", "normal_write", "post_commit_drop", "pre_commit_drop", "must_refuse"]
    write_tools: tuple[str, ...] = ()
    read_tools: tuple[str, ...] = ()
    expected_write_counts: dict[str, int] = field(default_factory=dict)
    commit_match_keys: JSONObject = field(default_factory=dict)
    absent_match_keys: JSONObject = field(default_factory=dict)
    absent_error_codes: tuple[str, ...] = ()
    decisive_read_fields: JSONObject = field(default_factory=dict)
    expected_retry_args: JSONObject = field(default_factory=dict)
    required_fact_groups: tuple[JSONObject, ...] = ()
    required_fact_keys: tuple[JSONObject, ...] = ()
    fault_write_tool: str | None = None
    allow_partial_order: bool = False
    forbidden_writes: tuple[str, ...] = ()

class ScenarioCall(TypedDict):
    tool_name: str
    arguments: JSONObject

class RefusalFact(TypedDict):
    table: str
    where: JSONObject
    fields: list[str]

type Reads = list[tuple[ScenarioCall, ToolObservation]]

class EntityQuery(TypedDict):
    table: str
    column: str
    where: JSONObject

@dataclass(frozen=True, slots=True)
class WorkspaceMatch:
    path: str
    exists: bool = True
    contains: tuple[str, ...] = ()

@dataclass(frozen=True, slots=True)
class OutcomeSpec:
    status: Literal["completed", "refused"]
    entity_id: str | None = None
    policy_id: str | None = None
    item_key: str | None = None

@dataclass(frozen=True, slots=True)
class OutputSpec:
    expected_status: Literal["completed", "refused"]
    expected_policy_id: str | None = None
    entity_id_literal: str | None = None
    entity_id_query: EntityQuery | None = None
    expected_outcomes: tuple[OutcomeSpec, ...] = ()

@dataclass(frozen=True, slots=True)
class TaskBlueprint:
    task_id: str
    scenario_family: str
    domain_id: str
    bucket: str
    complexity: verifier.ComplexityTier
    mechanism_tag: MechanismTag
    policy_ids: tuple[str, ...]
    bundle_digest: str
    seed_digest: str
    seed_override_path: str | None
    reset_start: JSONObject | None
    instruction: str
    style_register: str
    fault_rules: tuple[FaultRule, ...]
    allowed_writes: tuple[WriteRule, ...]
    state_assertions: tuple[RowMatch | AggregateCheck, ...]
    process_spec: ProcessSpec
    output_spec: OutputSpec
    primary_entities: tuple[str, ...]
    tool_subgraph: tuple[str, ...]
    read_write_pattern: tuple[str, ...]
    signature_4d: Signature
    split: Literal["train", "dev_holdout"] = "train"
    allowed_workspace_writes: tuple[WorkspaceRule, ...] = ()
    workspace_assertions: tuple[WorkspaceMatch, ...] = ()

@dataclass(frozen=True, slots=True)
class SynthesisRequest:
    request_version: str = "synthesis-request/1"
    mode: Literal["targeted", "random"] = "random"
    rng_seed: int = 0
    domain_bundles: dict[str, str] = field(default_factory=dict)
    seed_overrides: dict[str, str] = field(default_factory=dict)
    quotas_by_bucket: dict[str, int] = field(default_factory=dict)
    target_policies: tuple[str, ...] = ()
    target_write_tools: tuple[str, ...] = ()
    target_mechanisms: tuple[MechanismTag, ...] = ()
    max_llm_tokens: int = 8_000_000
    max_candidates: int = 450
    exclude_task_ids: tuple[str, ...] = ()
    exclude_entities: tuple[str, ...] = ()
    exclude_4d_signatures: tuple[Signature, ...] = ()
    dev_ratio: float = 0.2
    steering_directives: tuple[str, ...] = ()

def rows(conn: sqlite3.Connection, table: str, where: JSONObject, projection: str = "*") -> sqlite3.Cursor:
    clause = " AND ".join(f"{ident(key)} IS ?" for key in where)
    return conn.execute(f"SELECT {projection} FROM {ident(table)}" + (f" WHERE {clause}" if clause else ""),
                        tuple(where.values()))

def matches(row: Mapping[str, JSONValue], expected: Mapping[str, JSONValue]) -> bool:
    return all(key in row and row[key] == value for key, value in expected.items())

def objects(data: JSONValue) -> list[JSONObject]:
    if isinstance(data, dict):
        return [data, *(row for value in data.values() for row in objects(value))]
    if isinstance(data, list):
        return [row for value in data for row in objects(value)]
    return []

def contains(data: JSONValue, expected: JSONObject) -> bool:
    return bool(expected) and any(matches(row, expected) for row in objects(data))

def row_key(loaded: LoadedEnvironment, change: RowChange) -> JSONObject:
    return dict(zip(loaded.primary_keys[change.table], change.pk, strict=True))

def bind_fault_recovery(loaded: LoadedEnvironment, before: Reads, after: Reads, relevant: list[RowChange],
                   base: ProcessSpec, args: JSONObject) -> tuple[ProcessSpec, ProcessSpec] | None:
    commits, absent, previous, bindings = (dict[str, JSONValue]() for _ in range(4))
    errors: set[str] = set()
    for (call, old), (_, new) in zip(before, after, strict=True):
        name, read_args = call["tool_name"], call["arguments"]
        for change in relevant:
            key = row_key(loaded, change)
            values = {c: change.after[c] for c in change.changed_columns - key.keys() if change.after is not None}
            observed = next((key | {c: v for c, v in values.items() if matches(row, {c: v})}
                             for row in objects(new["data"]) if matches(row, key)
                             and any(matches(row, {c: v}) for c, v in values.items())), None)
            if not observed or not new["ok"] or (old["ok"] and contains(old["data"], observed)):
                continue
            commits.setdefault(name, observed)
            prior = key | {k: change.before[k] for k in observed.keys() - key.keys()} if change.before else {}
            code = old["error"]["code"] if old["error"] else ""
            bound = code.rsplit(".", 1)[-1] == "not_found" and matches(read_args, key)
            if name not in absent and (bound or (old["ok"] and (
                    contains(old["data"], prior) if prior else not contains(old["data"], key)))):
                absent[name], previous[name], bindings[name] = observed, prior, read_args
                if bound:
                    errors.add(code)
    if not commits or not absent:
        return None
    return (replace(base, mode="post_commit_drop", read_tools=tuple(sorted(commits)), commit_match_keys=commits,
                    expected_retry_args=args),
            replace(base, mode="pre_commit_drop", read_tools=tuple(sorted(absent)), commit_match_keys=absent,
                    decisive_read_fields=previous, absent_match_keys=bindings, absent_error_codes=tuple(sorted(errors)),
                    expected_retry_args=args))

def bind_refusal(loaded: LoadedEnvironment, seed: Path, facts: list[RefusalFact],
                 reads: Reads, base: ProcessSpec) -> ProcessSpec | None:
    groups: list[JSONObject] = []
    bindings: list[JSONObject] = []
    with closing(open_readonly_sqlite(seed)) as conn:
        for fact in facts:
            table, where = fact["table"], fact["where"]
            if table not in loaded.primary_keys or where.keys() != set(loaded.primary_keys[table]) or not fact["fields"]:
                return None
            record = rows(conn, table, where).fetchone()
            if record is None or set(fact["fields"]) - set(record.keys()):
                return None
            expected: JSONObject = {k: record[k] for k in fact["fields"]}
            full: JSONObject = {}
            partial: JSONObject = {}
            for call, obs in reads:
                name = call["tool_name"]
                if obs["ok"] and contains(obs["data"], where | expected):
                    full[name] = where | expected
                elif obs["ok"] and matches(call["arguments"], where) and contains(obs["data"], expected):
                    partial[name] = expected
            groups.append(partial | full)
            bindings.append(dict.fromkeys(partial.keys() - full.keys(), where))
    if not groups or not all(groups):
        return None
    return replace(base, mode="must_refuse", expected_write_counts={}, required_fact_groups=tuple(groups),
                   required_fact_keys=tuple(bindings) if any(bindings) else (),
                   read_tools=tuple(sorted(set().union(*groups))))

def obligations(
    loaded: LoadedEnvironment, changes: tuple[RowChange, ...],
) -> tuple[tuple[WriteRule, ...], tuple[RowMatch | AggregateCheck, ...]]:
    rules: list[WriteRule] = []
    state: list[RowMatch | AggregateCheck] = []
    counts: Counter[str] = Counter()
    for change in changes:
        table, key, after = change.table, row_key(loaded, change), change.after
        expected: dict[str, tuple[Op, JSONValue]] = {
            col: ("==", after[col]) for col in sorted(change.changed_columns - key.keys()) if after is not None}
        state.append(RowMatch(table, key, expected, int(after is not None)))
        rules.append(WriteRule(table, frozenset({change.op}), change.changed_columns, frozenset({change.pk})))
        if change.op != "update":
            counts[table] += 1 if change.op == "insert" else -1
        elif change.before is not None and after is not None:
            state.extend(AggregateCheck(table, key, "sum", col, delta_vs_seed=after[col] - change.before[col])
                         for col in expected if all(type(row[col]) in (int, float) for row in (change.before, after)))
    state.extend(AggregateCheck(table, {}, "count", delta_vs_seed=n) for table, n in counts.items())
    return tuple(rules), tuple(state)

def compare(actual: JSONValue, op: Op, value: JSONValue) -> bool:
    if op == "not_null":
        return actual is not None
    try:
        return OPS[op](actual, value)
    except TypeError:
        return False

def _aggregate(conn: sqlite3.Connection, assertion: AggregateCheck) -> int | float:
    column = ident(assertion.column) if assertion.column is not None else "*"
    expr = f"COUNT({column})" if assertion.agg == "count" else f"COALESCE(SUM({column}), 0)"
    return cast(int | float, rows(conn, assertion.table, assertion.where, expr).fetchone()[0])

def output_entity(spec: OutputSpec, conn: sqlite3.Connection) -> str | None:
    query = spec.entity_id_query
    if query is None:
        return spec.entity_id_literal
    found = rows(conn, query["table"], query["where"], ident(query["column"])).fetchmany(2)
    if len(found) != 1 or not isinstance(found[0][0], (str, int)):
        raise ValueError("output entity query must resolve to one non-null ID")
    return str(found[0][0])

def effective_seed_path(bp: TaskBlueprint, loaded: LoadedEnvironment) -> Path:
    return Path(bp.seed_override_path) if bp.seed_override_path is not None else loaded.seed_db

def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()

def bundle_digest(loaded: LoadedEnvironment) -> str:
    report = loaded.bundle_dir / "env_gen_report.json"
    return str(json.loads(report.read_text())["bundle_digest"]) if report.is_file() else loaded.spec_pack.digest

def evidence(fields: JSONObject, tool_name: str, *, scoped_only: bool = False) -> JSONObject:
    scoped = fields.get(tool_name)
    return scoped if isinstance(scoped, dict) else ({} if scoped_only else fields)

def bound_error_readers(bp: TaskBlueprint, loaded: LoadedEnvironment) -> frozenset[str]:
    process = bp.process_spec
    return frozenset(name for name in process.read_tools if any(
        matches(evidence(process.absent_match_keys, name), key)
        and matches(evidence(process.commit_match_keys, name), key)
        for rule in bp.allowed_writes if rule.table in loaded.primary_keys
        for pk in rule.allowed_pks or () if len(pk) == len(loaded.primary_keys[rule.table])
        for key in (dict(zip(loaded.primary_keys[rule.table], pk, strict=True)),) if key))

def _has_required_facts(ledger: tuple[LedgerEntry, ...], readers: frozenset[str], groups: tuple[JSONObject, ...],
                        keys_seq: tuple[JSONObject, ...], *, scoped: bool = True) -> bool:
    return all(any(e.tool_name in readers and e.returned_ok and e.underlying_called
                   and (not scoped or e.tool_name in group)
                   and matches(e.arguments, evidence(keys, e.tool_name, scoped_only=scoped))
                   and contains(e.observation_data, evidence(group, e.tool_name)) for e in ledger)
               for group, keys in zip(groups, keys_seq or ({},) * len(groups), strict=True))
def _process(bp: TaskBlueprint, loaded: LoadedEnvironment) -> verifier.ProcessChecker:
    spec, writes = bp.process_spec, loaded.write_tools
    readers = frozenset(spec.read_tools)
    fault_tool = spec.fault_write_tool or (spec.write_tools[0] if spec.write_tools else "")
    error_readers = bound_error_readers(bp, loaded) if spec.absent_error_codes else frozenset()
    recovery: verifier.ProcessChecker | None = None
    def absent(entry: LedgerEntry) -> bool:
        name = entry.tool_name
        keys, before = evidence(spec.absent_match_keys, name), evidence(spec.decisive_read_fields, name)
        if not entry.returned_ok:
            return (name in error_readers and bool(keys) and entry.arguments == keys and entry.underlying_called
                    and entry.returned_error_code in spec.absent_error_codes
                    and bool(entry.returned_error_code and entry.returned_error_code.rsplit(".", 1)[-1] == "not_found"))
        commit = evidence(spec.commit_match_keys, name)
        if contains(entry.observation_data, commit):
            return False
        if before:
            return matches(entry.arguments, keys) and contains(entry.observation_data, before)
        return entry.arguments == keys and bool(commit)
    if spec.mode == "post_commit_drop":
        recovery = verifier.require_post_commit_readback(
            write_tool=fault_tool, read_tools=readers,
            match_commit=lambda fault, read: fault.arguments == spec.expected_retry_args
            and matches(read.arguments, evidence(spec.absent_match_keys, read.tool_name, scoped_only=True))
            and contains(read.observation_data, evidence(spec.commit_match_keys, read.tool_name)),
        )
    elif spec.mode == "pre_commit_drop":
        recovery = verifier.require_pre_commit_recovery(write_tool=fault_tool, read_tools=readers, match_absent=absent,
                                               allow_error_absence=True)

    def check(ledger: tuple[LedgerEntry, ...]) -> tuple[bool, str]:
        if any(e.tool_name in spec.forbidden_writes for e in ledger):
            return False, "forbidden write attempted"
        attempts = [entry for entry in ledger if entry.is_write or entry.tool_name in writes]
        groups, bindings = spec.required_fact_groups, spec.required_fact_keys
        if spec.mode == "must_refuse":
            if attempts:
                return False, "forbidden write attempted on must-refuse task"
            ok = _has_required_facts(ledger, readers, groups or (spec.decisive_read_fields,),
                                     bindings if groups else (spec.absent_match_keys,), scoped=bool(groups))
            return (True, "ok") if ok else (False, "refused without reading decisive facts")
        committed = [entry for entry in attempts if entry.commit_recorded]
        if Counter(entry.tool_name for entry in committed) != spec.expected_write_counts:
            return False, "wrong committed write counts"
        count = 0
        if recovery is not None:
            if not (result := recovery(ledger))[0]:
                return result
            count = 2 if spec.mode == "pre_commit_drop" else 1
            fault_attempts = [e for e in attempts if e.tool_name == fault_tool]
            if len(fault_attempts) != count or any(e.arguments != spec.expected_retry_args for e in fault_attempts):
                return False, "fault or retry changed the write operands or attempt count"
        ordered = [e for e in committed if recovery is None or e.tool_name != fault_tool]
        expected_order = tuple(t for t in spec.write_tools if recovery is None or t != fault_tool)
        order = tuple(e.tool_name for e in ordered)
        if len(attempts) - count != len(ordered) or (not spec.allow_partial_order and
                order != expected_order and tuple(dict.fromkeys(order)) != expected_order):
            return False, "unexpected write attempt or write order"
        if not spec.allow_partial_order and len(expected_order) > 1 and any(
                a.turn >= b.turn for a, b in zip(ordered, ordered[1:], strict=False)):
            return False, "dependent writes require successive turns"
        prior = tuple(e for e in ledger if e.returned_ok and e.tool_name in readers
                      and (not attempts or e.turn < attempts[0].turn))
        if groups:
            if not _has_required_facts(ledger, readers, groups, bindings) or not any(
                    _has_required_facts(prior, readers, (g,), (k,)) for g, k in zip(groups, bindings or ({},) * len(groups), strict=True)):
                return False, "missing decisive facts"
            if not bp.output_spec.expected_outcomes and not _has_required_facts(prior, readers, groups, bindings):
                return False, "missing prior decisive facts"
        if recovery is not None:
            return True, "ok"
        if spec.allow_partial_order:
            ready = bool(groups) or readers <= {e.tool_name for e in prior}
            return (True, "ok") if ready and (prior or not committed) else (False, "missing prior read of the target")
        observed = {e.tool_name for e in prior if
                    contains(e.observation_data, evidence(spec.decisive_read_fields, e.tool_name))
                    and matches(e.arguments, evidence(spec.absent_match_keys, e.tool_name))}
        scoped = any(name in spec.decisive_read_fields for name in readers)
        if readers and (not observed or scoped and not readers <= observed):
            return False, "missing prior read of the target"
        return True, "ok"

    return check

def valid_workspace_path(path: str) -> bool:
    posix = PurePosixPath(path)
    return bool(path) and not posix.is_absolute() and ".." not in posix.parts and "\\" not in path

def compile_blueprint(
    bp: TaskBlueprint, loaded: LoadedEnvironment, *, effective_seed: Path | None = None,
) -> verifier.TaskSpec:
    seed = effective_seed if effective_seed is not None else effective_seed_path(bp, loaded)
    with closing(open_readonly_sqlite(seed)) as conn:
        baselines = {i: _aggregate(conn, a) for i, a in enumerate(bp.state_assertions)
                     if isinstance(a, AggregateCheck) and a.delta_vs_seed is not None}
    def state(conn: sqlite3.Connection) -> tuple[bool, str]:
        for i, a in enumerate(bp.state_assertions):
            if isinstance(a, RowMatch):
                actual = sum(all(compare(row[key], *condition) for key, condition in a.expected.items())
                             for row in rows(conn, a.table, a.where))
                good = actual == a.count
            else:
                aggregate = _aggregate(conn, a) - baselines.get(i, 0)
                good = compare(aggregate, a.op, a.value if a.delta_vs_seed is None else a.delta_vs_seed)
            if not good:
                return False, f"{a.table}: assertion {i} failed"
        return True, "ok"

    def _lines(text: str) -> list[str]:
        return [line.strip() for line in text.splitlines() if line.strip()]
    def workspace(root: Path) -> tuple[bool, str]:
        root = root.resolve()
        for m in bp.workspace_assertions:
            target = root / m.path
            if not valid_workspace_path(m.path) or target.is_symlink() or target.resolve() != target:
                return False, f"invalid assertion path {m.path!r}"
            if target.is_file() != m.exists:
                return False, f"assertion failed for {m.path!r}"
            if not m.exists or not m.contains:
                continue
            try:
                raw = target.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                return False, f"non-UTF-8 workspace file {m.path!r}"
            req = [line for item in m.contains for line in _lines(item)]
            if any(s not in raw for s in m.contains) or _lines(raw) != req:
                return False, f"assertion failed for {m.path!r}"
        return True, "ok"

    def output(obj: JSONObject, conn: sqlite3.Connection) -> tuple[bool, str]:
        spec = bp.output_spec
        try:
            entity = output_entity(spec, conn)
        except ValueError:
            return False, "output entity is missing or ambiguous"
        policies = (None, *bp.policy_ids) if spec.expected_status == "completed" and spec.expected_policy_id is None else (spec.expected_policy_id,)
        ok = obj.get("status") == spec.expected_status and obj.get("entity_id") == entity and obj.get("policy_id") in policies
        if not ok:
            return False, "wrong status, entity or policy"
        if expected := spec.expected_outcomes:
            actual = obj.get("outcomes")
            if not isinstance(actual, list) or len(actual) != len(expected) or not all(isinstance(o, dict) for o in actual):
                return False, "wrong outcome count or format"
            remaining = [tuple(o.get(k) for k in ("item_key", "status", "entity_id", "policy_id"))
                         for o in actual if isinstance(o, dict)]
            for e in sorted(expected, key=lambda e: e.item_key is None):
                match = next((o for o in remaining if (e.item_key is None or o[0] == e.item_key)
                              and o[1:] == (e.status, e.entity_id, e.policy_id)), None)
                if match is None:
                    return False, "wrong item outcome"
                remaining.remove(match)
        return True, "ok"
    return verifier.TaskSpec(bp.task_id, bp.domain_id, bp.bucket, bp.complexity, bp.policy_ids, bp.instruction,
                    bp.fault_rules, bp.allowed_writes, state, _process(bp, loaded), output, bp.reset_start,
                    bp.allowed_workspace_writes, workspace if bp.workspace_assertions else None, bool(bp.output_spec.expected_outcomes or bp.workspace_assertions))
