"""Synthesis grounding from observed reads and durable writes."""

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import cast

from foundry_v2.env_gen.loader import LoadedEnvironment
from foundry_v2.snapshot import RowChange, WriteRule, open_readonly_sqlite
from foundry_v2.task_spec.blueprint import AggregateCheck, Op, ProcessSpec, RefusalFact, RowMatch, RowReference
from foundry_v2.task_spec.replay import Reads
from foundry_v2.task_spec.state import (
    ColumnPairs,
    _projects,
    contains,
    foreign_keys,
    generated_columns,
    lookup_identity,
    objects,
    row_key,
    rows,
    schema_types,
    unique_keys,
)
from foundry_v2.types import JSONObject, JSONValue, canonical_json_bytes
from foundry_v2.types import json_fields_match as matches


def list_schema(schema: JSONObject) -> bool:
    return "array" in schema_types(schema)

def project_details(
    data: JSONObject, schema: JSONObject, related: list[JSONObject], *, root: bool,
) -> JSONObject | None:
    if not related:
        return {}
    projection: JSONObject = {}
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return projection
    for name, definition in properties.items():
        if not root and name not in data:
            continue
        items = definition.get("items") if isinstance(definition, dict) else None
        fields = items.get("properties") if isinstance(items, dict) else None
        if not isinstance(fields, dict) or not (shared := fields.keys() & related[0].keys()):
            continue
        expected: list[JSONValue] = [{k: row[k] for k in shared} for row in related]
        if not _projects(data.get(name), expected):
            return None
        projection[name] = expected
    return projection

def parent_projection(data: JSONValue, args: JSONObject, where: JSONObject, expected: list[JSONValue]) -> JSONValue:
    if matches(args, where) and isinstance(data, list) and _projects(data, expected):
        return expected
    if not matches(args, {k: where[k] for k in args.keys() & where.keys()}):
        return None
    for row in objects(data):
        if matches(args | row, where):
            anchor = {k: row[k] for k in where.keys() & row.keys()}
            for key, value in row.items():
                if isinstance(value, list) and _projects(value, expected):
                    return anchor | {key: expected}
    return None

type ParentInsert = tuple[RowChange, ColumnPairs]

def _generated_from_effects(loaded: LoadedEnvironment, change: RowChange, writers: Sequence[str]) -> set[str]:
    # Effect-only synthesis has no call arguments. Another writer's input
    # schema alone cannot prove a key was supplied on creation.
    return {col for col in row_key(loaded, change) if any(
        col not in cast(dict[str, JSONValue], tool.input_schema.get("properties", {}))
        for tool in loaded.spec_pack.tools if tool.is_write and change.table in tool.mutates_tables
        and (not writers or tool.name in writers))}

def insert_identities(
    loaded: LoadedEnvironment, seed: Path, inserts: Sequence[RowChange],
    creation_args: Mapping[tuple[str, tuple[JSONValue, ...]], JSONObject], writers: Sequence[str],
) -> tuple[dict[int, set[str]], dict[int, list[ParentInsert]]]:
    """Locate generated key columns and links to other inserts with generated keys."""
    generated = {
        id(c): generated_columns(loaded, c, args) if (args := creation_args.get((c.table, c.pk))) is not None
        else _generated_from_effects(loaded, c, writers)
        for c in inserts
    }
    edges: dict[int, list[ParentInsert]] = defaultdict(list)
    with closing(open_readonly_sqlite(seed)) as conn:
        for child in inserts:
            assert child.after is not None
            for table, pairs in foreign_keys(conn, loaded.primary_keys, child.table):
                where = {dst: child.after[src] for src, dst in pairs}
                if None in where.values():
                    continue
                if rows(conn, table, where).fetchone() is not None:
                    generated[id(child)].difference_update(src for src, _ in pairs)
                edges[id(child)].extend((p, pairs) for p in inserts
                                        if p.table == table and matches(p.after or {}, where))
    while True:
        size = sum(map(len, generated.values()))
        for child in inserts:
            generated[id(child)].update(src for parent, pairs in edges[id(child)] for src, dst in pairs
                                        if dst in generated[id(parent)] and src in loaded.primary_keys[child.table])
        if sum(map(len, generated.values())) == size:
            break
    refs = {id(c): [(p, pairs) for p, pairs in edges[id(c)] if any(dst in generated[id(p)] for _, dst in pairs)]
            for c in inserts}
    return generated, refs

def bind_fault_recovery(loaded: LoadedEnvironment, before: Reads, after: Reads, relevant: list[RowChange],
                   base: ProcessSpec, args: JSONObject, *, seed: Path | None = None) -> tuple[ProcessSpec, ProcessSpec] | None:
    commits, absent, previous, bindings, identities, commit_args = (dict[str, JSONValue]() for _ in range(6))
    errors: set[str] = set()
    schemas = {tool.name: tool.output_schema for tool in loaded.spec_pack.tools}
    keys = loaded.primary_keys
    with closing(open_readonly_sqlite(seed or loaded.seed_db)) as conn:
        unique = {t: unique_keys(conn, keys[t], t) for t in {c.table for c in relevant}}
        fks = {t: foreign_keys(conn, keys, t) for t in unique}
    for (call, old), (replayed, new) in zip(before, after, strict=True):
        if call != replayed or not new["ok"]:
            continue
        name, read_args = call["tool_name"], call["arguments"]
        for change in relevant:
            if (record := change.after) is None or not matches(
                read_args, {k: record[k] for k in read_args.keys() & record.keys()}
            ):
                continue
            pk = row_key(loaded, change)
            related = [c.after for c in relevant if c is not change and c.after is not None
                       and any(parent == change.table and all(c.after[src] == record[dst] for src, dst in cols)
                               for parent, cols in fks[c.table])]
            proof = None
            for row in objects(new["data"]):
                identity = lookup_identity(record, read_args | row, unique[change.table])
                visible = {k: record[k] for k in change.changed_columns - pk.keys() if k in row}
                if not visible and change.op == "insert":
                    visible = {k: record[k] for k in pk.keys() & row.keys()}
                if not identity or not visible or not matches(row, visible):
                    continue
                if (details := project_details(row, schemas.get(name, {}), related, root=row is new["data"])) is None:
                    continue
                proof = identity, {k: record[k] for k in identity.keys() & row.keys()} | visible | details
                break
            if proof is None:
                continue
            identity, observed = proof
            if old["ok"] and contains(old["data"], observed):
                continue
            prior = {k: change.before[k] for k in observed.keys() & change.before.keys()} if change.before else {}
            shown_identity = {k: v for k, v in identity.items() if k in observed}
            code = old["error"]["code"] if old["error"] else ""
            scopes = unique[change.table] + [frozenset(src for src, _ in cols) for _, cols in fks[change.table]
                                             if list_schema(schemas.get(name, {}))]
            bound = code.rsplit(".", 1)[-1] == "not_found" and any(
                keys <= read_args.keys() and all(record[k] is not None for k in keys)
                and matches(read_args, {k: record[k] for k in keys})
                for keys in scopes)
            if name not in commits:
                commits[name], commit_args[name] = observed, read_args
            if name not in absent and (bound or (old["ok"] and (
                    contains(old["data"], prior) if prior else not contains(old["data"], shown_identity)))):
                absent[name], previous[name], bindings[name] = observed, prior, read_args
                identities[name] = identity
                if bound:
                    errors.add(code)
    if not commits or not absent:
        return None
    return (replace(base, mode="post_commit_drop", read_tools=tuple(sorted(commits)), commit_match_keys=commits,
                    absent_match_keys=commit_args, expected_retry_args=args),
            replace(base, mode="pre_commit_drop", read_tools=tuple(sorted(absent)), commit_match_keys=absent,
                    decisive_read_fields=previous, absent_match_keys=bindings, absent_error_codes=tuple(sorted(errors)),
                    expected_retry_args=args, commit_identity_keys=identities))

def bind_refusal(loaded: LoadedEnvironment, seed: Path, facts: list[RefusalFact],
                 reads: Reads, base: ProcessSpec) -> ProcessSpec | None:
    groups: list[JSONObject] = []
    bindings: list[JSONObject] = []
    with closing(open_readonly_sqlite(seed)) as conn:
        for fact in facts:
            table, where = fact["table"], fact["where"]
            if table not in loaded.primary_keys or not where or not fact["fields"]:
                return None
            result = rows(conn, table, where)
            fields = fact["fields"]
            names = {column[0] for column in result.description}
            if set(fields) - names or where.keys() - names:
                return None
            records = [{k: row[k] for k in fields} for row in result]
            direct = where.keys() == set(loaded.primary_keys[table])
            if not direct and not any(all(src in where for src, _ in cols) for _, cols in foreign_keys(conn, loaded.primary_keys, table)):
                return None
            if not records or direct and len(records) != 1:
                return None
            full: JSONObject = {}
            partial: JSONObject = {}
            args_by_tool: JSONObject = {}
            aggregate: JSONObject = {}
            if fact.get("aggregate") == "sum":
                for key in fields:
                    values = [item[key] for item in records]
                    if any(type(value) not in (int, float) for value in values):
                        return None
                    aggregate[key] = sum(cast(list[int | float], values))
            for call, obs in reads:
                name = call["tool_name"]
                if not obs["ok"]:
                    continue
                args, data = call["arguments"], obs["data"]
                if not direct:
                    proof = parent_projection(data, args, where, list(records))
                    if proof is not None:
                        partial[name], args_by_tool[name] = proof, args
                        continue
                    if not aggregate:
                        continue
                expected = aggregate or records[0]
                if contains(data, where | expected):
                    full[name] = where | expected
                elif matches(args, where) and contains(data, expected):
                    partial[name] = expected
                    args_by_tool[name] = where
            groups.append(partial | full)
            bindings.append({k: args_by_tool[k] for k in partial.keys() - full.keys()})
    if not groups or not all(groups):
        return None
    return replace(base, mode="must_refuse", expected_write_counts={}, required_fact_groups=tuple(groups),
                   required_fact_keys=tuple(bindings) if any(bindings) else (),
                   read_tools=tuple(sorted(set().union(*groups))))

def obligations(
    loaded: LoadedEnvironment, changes: tuple[RowChange, ...], *,
    seed: Path | None = None, open_pk_tables: frozenset[str] | None = None,
    creation_args: Mapping[tuple[str, tuple[JSONValue, ...]], JSONObject] | None = None,
    writers: Sequence[str] = (),
) -> tuple[tuple[WriteRule, ...], tuple[RowMatch | AggregateCheck, ...]]:
    rules: list[WriteRule] = []
    state: list[RowMatch | AggregateCheck] = []
    counts: Counter[str] = Counter()
    inserts = [c for c in changes if c.op == "insert" and (open_pk_tables is None or c.table in open_pk_tables)]
    generated_keys, refs = insert_identities(loaded, seed or loaded.seed_db, inserts, creation_args or {}, writers)
    generated = [c for c in inserts if generated_keys[id(c)]]
    stable: dict[int, JSONObject] = {
        id(c): {col: value for col, value in (c.after or {}).items() if col not in
                generated_keys[id(c)].union(src for p, cols in refs[id(c)] for src, dst in cols if dst in generated_keys[id(p)])}
        for c in generated
    }
    requirements: dict[bytes, RowMatch] = {}
    for c in generated:
        links = tuple(RowReference(tuple(src for src, _ in cols), p.table, tuple(dst for _, dst in cols), stable[id(p)])
                      for p, cols in refs[id(c)])
        selector = stable[id(c)]
        identity = canonical_json_bytes([c.table, selector, [
            [list(r.columns), r.parent_table, list(r.parent_columns), r.parent_where] for r in links]])
        existing = requirements.get(identity)
        requirements[identity] = RowMatch(c.table, selector, {}, 1 if existing is None else existing.count + 1, True, links)
    state.extend(requirements.values())
    for change in changes:
        table, key, after = change.table, row_key(loaded, change), change.after
        is_open = id(change) in stable
        expected: dict[str, tuple[Op, JSONValue]] = {
            col: ("==", after[col]) for col in sorted(change.changed_columns - key.keys()) if after is not None}
        if not is_open:
            state.append(RowMatch(table, key, expected, int(after is not None)))
        rules.append(WriteRule(table, frozenset({change.op}), change.changed_columns, None if is_open else frozenset({change.pk})))
        if change.op != "update":
            counts[table] += 1 if change.op == "insert" else -1
        elif change.before is not None and after is not None:
            state.extend(AggregateCheck(table, key, "sum", col, delta_vs_seed=after[col] - change.before[col])
                         for col in expected if all(type(row[col]) in (int, float) for row in (change.before, after)))
    state.extend(AggregateCheck(table, {}, "count", delta_vs_seed=n) for table, n in counts.items())
    return tuple(rules), tuple(state)
