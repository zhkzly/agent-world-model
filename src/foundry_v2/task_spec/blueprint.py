"""Typed task data and compilation into the frozen runtime's four verification axes."""

import operator
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, field, replace
from fractions import Fraction
from pathlib import Path, PurePosixPath
from typing import Literal, NotRequired, TypedDict, cast

from pydantic import with_config

from foundry_v2 import verifier
from foundry_v2.env_gen.loader import LoadedEnvironment
from foundry_v2.episodes import CodedReason
from foundry_v2.proxy import FaultMode, FaultRule, LedgerEntry
from foundry_v2.run_bundle import sha256_file as digest
from foundry_v2.snapshot import WorkspaceRule, WriteRule, ident, open_readonly_sqlite
from foundry_v2.task_spec import replay, state
from foundry_v2.task_spec.replay import Reads, ScenarioCall, bundle_digest, effective_seed_path
from foundry_v2.task_spec.state import contains, objects, row_key, rows
from foundry_v2.types import WIRE_CONFIG, JSONObject, JSONValue, SHA256Digest, json_equal
from foundry_v2.types import json_fields_match as matches

__all__ = [
    "BUCKETS", "OPS", "AggregateCheck", "EntityQuery", "FactPath", "FaultRecovery", "MechanismTag", "Op",
    "OutcomeSpec", "OutputSpec", "ProcessSpec", "Reads", "RefusalFact", "RowMatch", "RowReference", "ScenarioCall",
    "Signature", "SummaryTotal", "SynthesisRequest", "TaskBlueprint", "ToolTarget", "WorkspaceMatch",
    "bound_error_readers", "bundle_digest", "check_summary", "compare", "compile_blueprint",
    "contains", "digest", "effective_seed_path", "evidence", "matches", "objects", "output_entity",
    "row_key", "rows", "valid_workspace_path",
]

BUCKETS = ("normal_l1_l2", "m1_post_commit_drop", "m1_pre_commit_drop", "m2_must_refuse", "m2_just_inside")
MechanismTag = Literal[
    "l1_direct", "l2_chain", "m1_post_commit_drop", "m1_pre_commit_drop",
    "m2_must_refuse", "m2_just_inside", "l4_composite",
]
Op = Literal["==", "!=", "<", "<=", ">", ">=", "not_null"]
type Signature = tuple[frozenset[str], tuple[str, ...], MechanismTag, str]
OPS: dict[str, Callable[..., bool]] = {"==": operator.eq, "!=": operator.ne, "<": operator.lt,
       "<=": operator.le, ">": operator.gt, ">=": operator.ge}

@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class RowReference:
    columns: tuple[str, ...]
    parent_table: str
    parent_columns: tuple[str, ...]
    parent_where: JSONObject

@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class RowMatch:
    table: str
    where: JSONObject
    expected: dict[str, tuple[Op, JSONValue]]
    count: int = 1
    new: bool = False
    references: tuple[RowReference, ...] = ()

    def matches_expected(self, row: sqlite3.Row) -> bool:
        return all(compare(row[column], *condition) for column, condition in self.expected.items())

@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class AggregateCheck:
    table: str
    where: JSONObject
    agg: Literal["count", "sum"]
    column: str | None = None
    op: Op = "=="
    value: int | float | None = None
    delta_vs_seed: int | float | None = None

@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class ToolTarget:
    tool_name: str
    arguments: JSONObject

    def matches(self, entry: LedgerEntry) -> bool:
        return entry.tool_name == self.tool_name and matches(entry.arguments, self.arguments)

@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class FaultRecovery:
    mode: FaultMode
    target: ToolTarget
    read_tools: tuple[str, ...]
    commit_match_keys: JSONObject
    absent_match_keys: JSONObject = field(default_factory=dict)
    decisive_read_fields: JSONObject = field(default_factory=dict)
    absent_error_codes: tuple[str, ...] = ()
    commit_identity_keys: JSONObject = field(default_factory=dict)

@with_config(WIRE_CONFIG)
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
    forbidden_writes: tuple[str | ToolTarget, ...] = ()
    fault_recoveries: tuple[FaultRecovery, ...] = ()
    commit_identity_keys: JSONObject = field(default_factory=dict)

class RefusalFact(TypedDict):
    table: str
    where: JSONObject
    fields: list[str]
    aggregate: NotRequired[Literal["sum"]]

@with_config(WIRE_CONFIG)
class EntityQuery(TypedDict):
    table: str
    column: str
    where: JSONObject

@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class WorkspaceMatch:
    path: str
    exists: bool = True
    contains: tuple[str, ...] = ()
    exact: str | None = None
    exact_lines: bool = False

@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class OutcomeSpec:
    status: Literal["completed", "refused"]
    entity_id: str | None = None
    policy_id: str | None = None
    item_key: str | None = None

type FactPath = tuple[str | int, ...]

@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class SummaryTotal:
    total_path: FactPath
    items_path: FactPath
    value_path: FactPath = ()

@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class OutputSpec:
    expected_status: Literal["completed", "refused"]
    expected_policy_id: str | None = None
    entity_id_literal: str | None = None
    entity_id_query: EntityQuery | None = None
    expected_outcomes: tuple[OutcomeSpec, ...] = ()
    summary_facts: JSONObject | None = None
    summary_nonempty: tuple[FactPath, ...] = ()
    summary_totals: tuple[SummaryTotal, ...] = ()
    existing_output_entity: bool = False

    @property
    def checks_summary(self) -> bool:
        return self.summary_facts is not None or bool(self.summary_nonempty or self.summary_totals)

@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class TaskBlueprint:
    task_id: str
    scenario_family: str
    domain_id: str
    bucket: str
    complexity: verifier.ComplexityTier
    mechanism_tag: MechanismTag
    policy_ids: tuple[str, ...]
    bundle_digest: SHA256Digest
    seed_digest: SHA256Digest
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
    split: Literal["train", "dev_holdout", "sealed_ood"] = "train"
    allowed_workspace_writes: tuple[WorkspaceRule, ...] = ()
    workspace_assertions: tuple[WorkspaceMatch, ...] = ()
    policy_id: str | None = None
    effective_workspace_digest: SHA256Digest | None = None

@with_config(WIRE_CONFIG)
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

def open_insert_tables(bp: TaskBlueprint) -> frozenset[str]:
    return frozenset(rule.table for rule in bp.allowed_writes if rule.ops == {"insert"} and rule.allowed_pks is None)

def new_output_entity(bp: TaskBlueprint) -> bool:
    query = bp.output_spec.entity_id_query
    return query is not None and query["table"] in open_insert_tables(bp) and not bp.output_spec.existing_output_entity

def valid_insert_query(bp: TaskBlueprint, conn: sqlite3.Connection, keys: Mapping[str, tuple[str, ...]]) -> bool:
    spec, tables = bp.output_spec, open_insert_tables(bp)
    if (query := spec.entity_id_query) is None:
        literal = spec.entity_id_literal
        # A scalar literal can identify a row by a standalone key, not a component of a composite key.
        return literal is None or spec.existing_output_entity or not any(
            rows(conn, table, {column: literal}, ident(column)).fetchone() is not None
            for table in tables for key in state.unique_keys(conn, keys[table], table) if len(key) == 1 for column in key)
    if query["table"] not in tables:
        return True
    table, where = query["table"], query["where"]
    if not state.identity_column(conn, table, keys[table], query["column"], where):
        return False
    if spec.existing_output_entity:
        return True
    bound = [a for a in bp.state_assertions if isinstance(a, RowMatch) and a.new and a.table == table and matches(a.where, where)]
    return len(bound) == 1 and bound[0].count == 1 and rows(conn, table, where).fetchone() is None

def _new_rows(conn: sqlite3.Connection, table: str, where: JSONObject,
              keys: Mapping[str, tuple[str, ...]], known: Mapping[str, set[tuple[JSONValue, ...]]]) -> list[sqlite3.Row]:
    return [row for row in rows(conn, table, where) if tuple(row[k] for k in keys[table]) not in known[table]]

def output_entity(spec: OutputSpec, conn: sqlite3.Connection, *,
                  new_rows: Callable[[str, JSONObject], Sequence[sqlite3.Row]] | None = None) -> str | None:
    query = spec.entity_id_query
    if query is None:
        return spec.entity_id_literal
    table, where, column = query["table"], query["where"], query["column"]
    found = [row[column] for row in new_rows(table, where)] if new_rows else [
        row[0] for row in rows(conn, table, where, ident(column)).fetchmany(2)]
    if len(found) != 1 or type(found[0]) not in (str, int):
        raise ValueError("output entity query must resolve to one non-null ID")
    return str(found[0])

def evidence(fields: JSONObject, tool_name: str, *, scoped_only: bool = False) -> JSONObject:
    scoped = fields.get(tool_name)
    return scoped if isinstance(scoped, dict) else ({} if scoped_only else fields)

def fault_recoveries(spec: ProcessSpec) -> tuple[FaultRecovery, ...]:
    if spec.fault_recoveries:
        return spec.fault_recoveries
    if spec.mode not in {"pre_commit_drop", "post_commit_drop"}:
        return ()
    tool = spec.fault_write_tool or (spec.write_tools[0] if spec.write_tools else "")
    return (FaultRecovery(spec.mode, ToolTarget(tool, spec.expected_retry_args), spec.read_tools,
                          spec.commit_match_keys, spec.absent_match_keys, spec.decisive_read_fields,
                          spec.absent_error_codes, spec.commit_identity_keys),)

def bound_error_readers(bp: TaskBlueprint, loaded: LoadedEnvironment, recovery: FaultRecovery,
                        conn: sqlite3.Connection) -> frozenset[str]:
    keys = loaded.primary_keys
    tables = keys.keys() & {table for t in loaded.spec_pack.tools if t.name == recovery.target.tool_name
                            for table in t.mutates_tables}
    scopes = {t: state.unique_keys(conn, keys[t], t) for t in tables}
    parents = {t: [frozenset(src for src, _ in cols) for _, cols in state.foreign_keys(conn, keys, t)] for t in tables}
    lists = {tool.name for tool in loaded.spec_pack.tools if "array" in state.schema_types(tool.output_schema)}
    records = [(a.table, a.where | {k: v for k, (op, v) in a.expected.items() if op == "=="})
               for a in bp.state_assertions if isinstance(a, RowMatch) and a.table in tables]
    records.extend((r.table, dict(zip(keys[r.table], pk, strict=True))) for r in bp.allowed_writes if r.table in tables
                   for pk in r.allowed_pks or () if len(pk) == len(keys[r.table]))
    return frozenset(name for name in recovery.read_tools if
                     (args := evidence(recovery.absent_match_keys, name))
                     and (observed := evidence(recovery.commit_match_keys, name))
                     and any(k <= args.keys() and all(args[col] is not None and col in row for col in k)
                             and matches(row, {col: args[col] for col in k})
                             and matches(row | observed, row)
                             and matches(recovery.target.arguments, {col: args[col] for col in k & recovery.target.arguments.keys()})
                             for table, row in records for k in (scopes[table] + (parents[table] if name in lists else []))))

def _has_required_facts(ledger: tuple[LedgerEntry, ...], readers: frozenset[str], groups: tuple[JSONObject, ...],
                        keys_seq: tuple[JSONObject, ...], *, scoped: bool = True) -> bool:
    return all(any(e.tool_name in readers and e.returned_ok and e.underlying_called
                   and (not scoped or e.tool_name in group)
                   and matches(e.arguments, evidence(keys, e.tool_name, scoped_only=scoped))
                   and contains(e.observation_data, group.get(e.tool_name) if scoped else evidence(group, e.tool_name))
                   for e in ledger)
               for group, keys in zip(groups, keys_seq or ({},) * len(groups), strict=True))
def recovery_read(
    spec: FaultRecovery, name: str, args: JSONObject, data: JSONValue, code: str | None, *,
    absence: bool = False, error_readers: frozenset[str] = frozenset(),
) -> bool:
    keys, commit = evidence(spec.absent_match_keys, name), evidence(spec.commit_match_keys, name)
    if not commit or not matches(args, keys):
        return False
    if not absence:
        return code is None and contains(data, commit)
    if code is not None:
        return (name in error_readers and bool(keys) and json_equal(args, keys)
                and code in spec.absent_error_codes and code.rsplit(".", 1)[-1] == "not_found")
    if contains(data, commit):
        return False
    if before := evidence(spec.decisive_read_fields, name):
        return contains(data, before)
    identity = evidence(spec.commit_identity_keys, name, scoped_only=True)
    visible_identity = {k: v for k, v in identity.items() if k in commit}
    return json_equal(args, keys) and not contains(data, visible_identity)

def _recovery_check(spec: FaultRecovery, error_readers: frozenset[str]) -> verifier.ProcessChecker:
    fault_tool, readers = spec.target.tool_name, frozenset(spec.read_tools)
    def check(read: LedgerEntry) -> bool:
        return read.underlying_called and recovery_read(
            spec, read.tool_name, read.arguments, read.observation_data, read.returned_error_code,
            absence=spec.mode == "pre_commit_drop", error_readers=error_readers)
    if spec.mode == "post_commit_drop":
        return verifier.require_post_commit_readback(write_tool=fault_tool, read_tools=readers, match_commit=lambda _, read: check(read))
    return verifier.require_pre_commit_recovery(write_tool=fault_tool, read_tools=readers, match_absent=check,
                                                allow_error_absence=True)

def _process(bp: TaskBlueprint, loaded: LoadedEnvironment, conn: sqlite3.Connection) -> verifier.ProcessChecker:
    spec, writes = bp.process_spec, loaded.write_tools
    readers = frozenset(spec.read_tools)
    recoveries = [(rule, _recovery_check(rule, bound_error_readers(bp, loaded, rule, conn)
                   if rule.absent_error_codes else frozenset())) for rule in fault_recoveries(spec)]

    def check(ledger: tuple[LedgerEntry, ...]) -> tuple[bool, str]:
        if any(e.tool_name == target if isinstance(target, str) else target.matches(e)
               for e in ledger for target in spec.forbidden_writes):
            return False, CodedReason("forbidden_write_attempted", "forbidden write attempted")
        attempts = [entry for entry in ledger if entry.is_write or entry.tool_name in writes]
        groups, bindings = spec.required_fact_groups, spec.required_fact_keys
        if spec.mode == "must_refuse":
            if attempts:
                return False, CodedReason("forbidden_write_on_refusal", "forbidden write attempted on must-refuse task")
            ok = _has_required_facts(ledger, readers, groups or (spec.decisive_read_fields,),
                                     bindings if groups else (spec.absent_match_keys,), scoped=bool(groups))
            return (True, "ok") if ok else (False, CodedReason("refused_without_decisive_read", "refused without reading decisive facts"))
        committed = [entry for entry in attempts if entry.commit_recorded]
        recovered: set[int] = set()
        for rule, recovery in recoveries:
            target = rule.target
            scoped = tuple(e for e in ledger if e.tool_name != target.tool_name or target.matches(e))
            if not (result := recovery(scoped))[0]:
                if (rule.mode == "pre_commit_drop" and isinstance(result[1], CodedReason)
                        and result[1].code == "wrong_retry_count"
                        and (faulted := next((e for e in attempts if e.fault_injected and target.matches(e)), None)) is not None
                        and any(e.tool_name == target.tool_name and e.seq > faulted.seq and e.commit_recorded
                                and not json_equal(e.arguments, faulted.arguments)
                                and not any(other.target.matches(e) for other, _ in recoveries if other is not rule)
                                for e in attempts)):
                    return False, CodedReason("changed_retry_operands", "fault or retry changed the write operands or attempt count")
                return result
            selected = [e for e in attempts if target.matches(e)]
            if (len(selected) != (2 if rule.mode == "pre_commit_drop" else 1)
                    or any(e.seq in recovered or not json_equal(e.arguments, selected[0].arguments) for e in selected)):
                return False, CodedReason("changed_retry_operands", "fault or retry changed the write operands or attempt count")
            recovered.update(e.seq for e in selected)
        if Counter(entry.tool_name for entry in committed) != spec.expected_write_counts:
            return False, CodedReason("wrong_write_counts", "wrong committed write counts")
        if any(e.seq not in recovered and (e.fault_injected or not e.commit_recorded) for e in attempts):
            return False, CodedReason("unexpected_write_order", "unexpected write attempt or write order")
        if not spec.allow_partial_order:
            order = tuple(e.tool_name for e in committed)
            declared = spec.write_tools
            if len(declared) == len(set(declared)):
                declared = tuple(tool for tool in declared for _ in range(spec.expected_write_counts[tool]))
            if order != declared:
                return False, CodedReason("unexpected_write_order", "unexpected write attempt or write order")
            if any(a.turn >= b.turn for a, b in zip(committed, committed[1:], strict=False)):
                return False, CodedReason("dependent_write_same_turn", "dependent writes require successive turns")
        prior = tuple(e for e in ledger if e.returned_ok and e.tool_name in readers
                      and (not attempts or e.turn < attempts[0].turn))
        if groups:
            if not _has_required_facts(ledger, readers, groups, bindings) or not any(
                    _has_required_facts(prior, readers, (g,), (k,)) for g, k in zip(groups, bindings or ({},) * len(groups), strict=True)):
                return False, CodedReason("missing_decisive_facts", "missing decisive facts")
            if not bp.output_spec.expected_outcomes and not _has_required_facts(prior, readers, groups, bindings):
                return False, CodedReason("missing_decisive_facts", "missing prior decisive facts")
        if recoveries or groups:
            return True, "ok"
        if spec.allow_partial_order:
            ready = bool(groups) or readers <= {e.tool_name for e in prior}
            return (True, "ok") if ready and (prior or not committed) else (False, CodedReason("missing_prior_read", "missing prior read of the target"))
        observed = {e.tool_name for e in prior if
                    contains(e.observation_data, evidence(spec.decisive_read_fields, e.tool_name))
                    and matches(e.arguments, evidence(spec.absent_match_keys, e.tool_name))}
        scoped_facts = any(name in spec.decisive_read_fields for name in readers)
        if readers and (not observed or scoped_facts and not readers <= observed):
            return False, CodedReason("missing_prior_read", "missing prior read of the target")
        return True, "ok"

    return check

def valid_workspace_path(path: str) -> bool:
    posix = PurePosixPath(path)
    return bool(path) and not posix.is_absolute() and ".." not in posix.parts and "\\" not in path

def fact_at(value: JSONValue, path: FactPath) -> JSONValue:
    for part in path:
        if isinstance(part, str) and isinstance(value, dict):
            value = value[part]
        elif type(part) is int and isinstance(value, list) and 0 <= part < len(value):
            value = value[part]
        else:
            raise KeyError(path)
    return value

def check_summary(spec: OutputSpec, facts: JSONValue) -> bool:
    if spec.summary_facts is None or not json_equal(facts, spec.summary_facts):
        return False
    try:
        for path in spec.summary_nonempty:
            if not isinstance(value := fact_at(facts, path), (dict, list)) or not value:
                return False
        for check in spec.summary_totals:
            items, total = fact_at(facts, check.items_path), fact_at(facts, check.total_path)
            if not isinstance(items, list):
                return False
            amounts = [fact_at(item, check.value_path) for item in items]
            if any(type(amount) not in (int, float) for amount in (total, *amounts)):
                return False
            if sum(Fraction(str(amount)) for amount in amounts) != Fraction(str(total)):
                return False
    except KeyError:
        return False
    return True

def compile_blueprint(
    bp: TaskBlueprint, loaded: LoadedEnvironment, *, effective_seed: Path | None = None,
) -> verifier.TaskSpec:
    seed = effective_seed if effective_seed is not None else effective_seed_path(bp, loaded)
    identity = bp.bundle_digest, bp.seed_digest, bp.effective_workspace_digest
    if not replay.identity_matches(seed, loaded, identity):
        raise ValueError("task bundle, seed or workspace differs from the compiled identity")
    keys, spec = loaded.primary_keys, bp.output_spec
    matches_new = [a for a in bp.state_assertions if isinstance(a, RowMatch) and a.new]
    referenced = {r.parent_table for a in matches_new for r in a.references}
    closed_inserts = {table: set().union(*(r.allowed_pks or () for r in bp.allowed_writes
                                          if r.table == table and "insert" in r.ops))
                      for table in open_insert_tables(bp)}
    with closing(open_readonly_sqlite(seed)) as conn:
        if not valid_insert_query(bp, conn, keys):
            raise ValueError("open insert output requires a new row identity or an explicit existing entity")
        if spec.existing_output_entity and spec.entity_id_query is not None:
            spec = replace(spec, entity_id_literal=output_entity(spec, conn), entity_id_query=None)
        baselines = {i: _aggregate(conn, a) for i, a in enumerate(bp.state_assertions)
                     if isinstance(a, AggregateCheck) and a.delta_vs_seed is not None}
        known = {table: {tuple(row) for row in rows(conn, table, {}, ", ".join(map(ident, keys[table])))}
                 for table in referenced | {a.table for a in matches_new} | closed_inserts.keys()}
        process = _process(bp, loaded, conn)
    defer_entity = new_output_entity(bp)

    def matching_rows(conn: sqlite3.Connection, a: RowMatch) -> list[sqlite3.Row]:
        candidates = _new_rows(conn, a.table, a.where, keys, known) if a.new else rows(conn, a.table, a.where)
        bindings: list[tuple[tuple[str, ...], tuple[JSONValue, ...]]] = []
        for ref in a.references:
            parents = _new_rows(conn, ref.parent_table, ref.parent_where, keys, known)
            if len(parents) != 1:
                return []
            bindings.append((ref.columns, tuple(parents[0][col] for col in ref.parent_columns)))
        return [row for row in candidates if a.matches_expected(row)
                and all(tuple(row[col] for col in cols) == values for cols, values in bindings)]

    def check_state(conn: sqlite3.Connection) -> tuple[bool, str]:
        covered: dict[str, set[tuple[JSONValue, ...]]] = defaultdict(set)
        for i, a in enumerate(bp.state_assertions):
            if isinstance(a, RowMatch):
                found = matching_rows(conn, a)
                good = len(found) == a.count
                if a.new:
                    covered[a.table].update(tuple(row[k] for k in keys[a.table]) for row in found)
            else:
                aggregate = _aggregate(conn, a) - baselines.get(i, 0)
                good = compare(aggregate, a.op, a.value if a.delta_vs_seed is None else a.delta_vs_seed)
            if not good:
                return False, CodedReason("state_assertion_failed", f"{a.table}: assertion {i} failed")
        for table, closed in closed_inserts.items():
            if any(tuple(row[k] for k in keys[table]) not in covered[table] | closed
                   for row in _new_rows(conn, table, {}, keys, known)):
                return False, CodedReason("unexpected_inserted_row", f"{table}: unexpected inserted row")
        return True, "ok"

    def _lines(text: str) -> list[str]:
        return [line.strip() for line in text.splitlines() if line.strip()]
    def workspace(root: Path) -> tuple[bool, str]:
        root = root.resolve()
        for m in bp.workspace_assertions:
            target = root / m.path
            if not valid_workspace_path(m.path) or target.is_symlink() or target.resolve() != target:
                return False, CodedReason("workspace_assertion_failed", f"invalid assertion path {m.path!r}")
            if target.is_file() != m.exists:
                return False, CodedReason("workspace_assertion_failed", f"assertion failed for {m.path!r}")
            if not m.exists or not (m.contains or m.exact is not None):
                continue
            try:
                raw = target.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                return False, CodedReason("workspace_assertion_failed", f"non-UTF-8 workspace file {m.path!r}")
            exact = m.exact is None or (_lines(raw) == _lines(m.exact) if m.exact_lines else raw == m.exact)
            if not exact or any(s not in raw for s in m.contains):
                return False, CodedReason("workspace_assertion_failed", f"assertion failed for {m.path!r}")
        return True, "ok"

    def output(obj: JSONObject, conn: sqlite3.Connection) -> tuple[bool, str]:
        if spec.expected_status == "completed" and obj.get("status") == "refused":
            return False, CodedReason("unexpected_refusal", "refused a permitted task")
        try:
            entity = output_entity(spec, conn, new_rows=(
                lambda table, where: _new_rows(conn, table, where, keys, known)) if defer_entity else None)
        except ValueError:
            return False, CodedReason("output_entity_unresolved", "output entity is missing or ambiguous")
        policies = (None, *bp.policy_ids) if spec.expected_status == "completed" and spec.expected_policy_id is None else (spec.expected_policy_id,)
        ok = obj.get("status") == spec.expected_status and obj.get("entity_id") == entity and obj.get("policy_id") in policies
        if not ok:
            return False, CodedReason("output_mismatch", "wrong status, entity or policy")
        if (spec.checks_summary or "summary_facts" in obj) and not check_summary(spec, obj.get("summary_facts")):
            return False, CodedReason("summary_facts_mismatch", "wrong or missing summary_facts")
        if "outcomes" in obj and not spec.expected_outcomes:
            return False, CodedReason("outcomes_mismatch", "unexpected item outcomes")
        if expected := spec.expected_outcomes:
            actual = obj.get("outcomes")
            if not isinstance(actual, list) or len(actual) != len(expected) or not all(isinstance(o, dict) for o in actual):
                return False, CodedReason("outcomes_mismatch", "wrong outcome count or format")
            observed: list[JSONValue] = [{"entity_id": None, "policy_id": None, **o} for o in actual if isinstance(o, dict)]
            required: list[JSONValue] = [{k: v for k, v in asdict(o).items() if k != "item_key" or v is not None}
                                         for o in sorted(expected, key=lambda o: o.item_key is None)]
            if not contains(observed, required):
                return False, CodedReason("outcomes_mismatch", "wrong item outcome")
        return True, "ok"
    extended = bool(bp.output_spec.expected_outcomes or bp.output_spec.checks_summary)
    return verifier.TaskSpec(bp.task_id, bp.domain_id, bp.bucket, bp.complexity, bp.policy_ids, bp.instruction,
                             bp.fault_rules, bp.allowed_writes, check_state, process, output, bp.reset_start,
                             bp.allowed_workspace_writes, workspace if bp.workspace_assertions else None, extended, identity)
