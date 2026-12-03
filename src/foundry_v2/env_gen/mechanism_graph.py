"""Name-erased mechanism signatures derived from declarations and SQLite schema."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from foundry_v2.env_gen.loader import LoadedEnvironment
from foundry_v2.snapshot import ident, open_readonly_sqlite
from foundry_v2.spec_pack import PolicyClause, SpecPack, ToolContract
from foundry_v2.types import JSONObject, JSONValue

TIME_UNITS = re.compile(r"clock|elapsed|seconds?|minutes?|hours?|days?|weeks?", re.I)
type Mechanism = tuple[object, ...]


@dataclass(frozen=True, slots=True)
class ForeignKey:
    parent: str
    columns: tuple[tuple[str, str], ...]
    actions: tuple[str, str]


@dataclass(frozen=True, slots=True)
class Table:
    columns: tuple[str, ...]
    pk: tuple[str, ...]
    uniques: frozenset[tuple[str, ...]]
    foreign_keys: tuple[ForeignKey, ...]


@dataclass(frozen=True, slots=True)
class StaticMechanismGraph:
    tables: Mapping[str, Table]
    mechanisms: frozenset[Mechanism]


def properties(schema: JSONObject) -> dict[str, JSONObject]:
    return cast(dict[str, JSONObject], schema.get("properties", {}))


def required(schema: JSONObject) -> tuple[str, ...]:
    return tuple(cast(list[str], schema.get("required", [])))


def tool_guards(pack: SpecPack, tool: ToolContract) -> tuple[tuple[str, PolicyClause], ...]:
    guards: list[tuple[str, PolicyClause]] = []
    for clause in pack.policies:
        if clause.policy_id not in tool.policy_ids or not (expression := clause.boundary_expression):
            continue
        scalars = [name for name, field in properties(tool.input_schema).items()
                   if field.get("type") in ("integer", "number") and re.search(rf"\b{re.escape(name)}\b", expression)]
        guards.extend((name, clause) for name in scalars)
        if not scalars and TIME_UNITS.search(expression):
            guards.append(("reset_start.clock_utc", clause))
    return tuple(guards)


def _tables(conn: sqlite3.Connection, names: tuple[str, ...]) -> dict[str, Table]:
    data = {name: list(conn.execute(f"PRAGMA table_info({ident(name)})")) for name in names}
    pks = {name: tuple(row["name"] for row in sorted(rows, key=lambda r: r["pk"]) if row["pk"]) for name, rows in data.items()}
    tables = {}
    for name, rows in data.items():
        indexes = frozenset(tuple(r["name"] for r in conn.execute(f"PRAGMA index_info({ident(index['name'])})"))
                            for index in conn.execute(f"PRAGMA index_list({ident(name)})")
                            if index["unique"] and not index["partial"] and index["origin"] != "pk")
        groups: dict[int, list[sqlite3.Row]] = defaultdict(list)
        for row in conn.execute(f"PRAGMA foreign_key_list({ident(name)})"):
            groups[row["id"]].append(row)
        foreign = []
        for group in groups.values():
            head = group[0]
            parent = next((n for n in data if n.casefold() == head["table"].casefold()), head["table"])
            columns = tuple((r["from"], r["to"] or pks[parent][r["seq"]]) for r in sorted(group, key=lambda r: r["seq"]))
            foreign.append(ForeignKey(parent, columns, (head["on_update"], head["on_delete"])))
        tables[name] = Table(tuple(r["name"] for r in rows), pks[name],
                             frozenset(key for key in indexes if None not in key), tuple(foreign))
    return tables


def distinct_roles(tables: Mapping[str, Table], tool: ToolContract) -> tuple[tuple[str, str, str], ...]:
    """Actual FK roles that resolve two different operands to one parent column."""
    args = set(properties(tool.input_schema))
    roles: set[tuple[str, str, str]] = set()
    for table in tool.mutates_tables:
        links = tables[table].foreign_keys
        for a in links:
            for b in links:
                if a.parent == b.parent:
                    roles.update((x, y, parent) for x, parent in a.columns for y, other in b.columns
                                 if parent == other and x < y and {x, y} <= args)
    return tuple(sorted(roles))


def _mechanisms(pack: SpecPack, tables: Mapping[str, Table]) -> frozenset[Mechanism]:
    def key_shape(table: Table) -> tuple[int, ...]:
        return len(table.pk), *sorted(map(len, table.uniques))

    result: set[Mechanism] = set()
    for table in tables.values():
        result.add(("key_constraints", *key_shape(table)))
        for fk in table.foreign_keys:
            result.add(("foreign_key", key_shape(table), key_shape(tables[fk.parent]), len(fk.columns),
                        tuple(src in table.pk for src, _ in fk.columns), *fk.actions))
        for i, first in enumerate(table.foreign_keys):
            for second in table.foreign_keys[i + 1:]:
                shared = {col for col, _ in first.columns} & {col for col, _ in second.columns}
                result.add(("foreign_key_pair", first.parent == second.parent, len(shared),
                            *sorted((len(first.columns), len(second.columns)))))
    for tool in pack.tools:
        if not tool.is_write:
            continue
        writes = set(tool.mutates_tables)
        coupling = sum(fk.parent in writes for table_name in writes for fk in tables[table_name].foreign_keys)
        result.add(("atomic_write", len(writes), tuple(sorted(key_shape(tables[t]) for t in writes)), coupling,
                    len(tool.mutates_workspace_paths)))
        distinct = any(re.search(r"\bdistinct\b|must differ|cannot be the same|!=|<>", clause.rule_text, re.I)
                       for clause in pack.policies if clause.policy_id in tool.policy_ids)
        if distinct and (roles := distinct_roles(tables, tool)):
            result.add(("distinct_entity_pair", len(roles), len(writes)))
        for var, clause in tool_guards(pack, tool):
            expression = clause.boundary_expression or ""
            operators = tuple(sorted(re.findall(r"<=|>=|!=|==|<|>", expression)))
            result.add(("time_guard" if var == "reset_start.clock_utc" else "scalar_guard", operators,
                        bool(re.search(r"[-+*/]|\bsum\b", expression)), len(writes)))
        for field in properties(tool.input_schema).values():
            limits = tuple(k for k in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum") if k in field)
            if limits or field.get("format") == "date-time":
                result.add(("argument_guard", field.get("format") == "date-time", limits))
    return frozenset(result)


def build_static_mechanism_graph(loaded: LoadedEnvironment) -> StaticMechanismGraph:
    with closing(open_readonly_sqlite(loaded.seed_db)) as conn:
        tables = _tables(conn, tuple(loaded.primary_keys))
    return StaticMechanismGraph(tables, _mechanisms(loaded.spec_pack, tables))


def compare_static_mechanisms(base: StaticMechanismGraph, candidate: StaticMechanismGraph) -> JSONObject:
    new = candidate.mechanisms - base.mechanisms
    return {"new_mechanisms": len(new), "signatures": cast(list[JSONValue], sorted(map(repr, new))),
            "base_mechanisms": len(base.mechanisms), "candidate_mechanisms": len(candidate.mechanisms)}


def verify_static_rename_invariance(loaded: LoadedEnvironment) -> JSONObject:
    """Re-extract from a physically renamed schema-only database and renamed declarations."""
    base = build_static_mechanism_graph(loaded)
    table_names = {t: f"relation_{i}" for i, t in enumerate(reversed(sorted(base.tables)))}
    pack = loaded.spec_pack
    def schema_fields(value: JSONValue) -> set[str]:
        if isinstance(value, dict):
            return set(properties(value)) | set().union(*(schema_fields(v) for v in value.values()))
        if isinstance(value, list):
            return set().union(*(schema_fields(v) for v in value))
        return set()
    names = {c for table in base.tables.values() for c in table.columns}
    names.update(c for t in pack.tools for schema in (t.input_schema, t.output_schema) for c in schema_fields(schema))
    columns = {c: f"attribute_{i}" for i, c in enumerate(reversed(sorted(names)))}
    def rename_schema(value: JSONValue) -> JSONValue:
        if isinstance(value, dict):
            result = {k: rename_schema(v) for k, v in value.items()}
            if props := properties(value):
                result["properties"] = {columns[c]: rename_schema(v) for c, v in props.items()}
            if req := required(value):
                result["required"] = [cast(JSONValue, columns.get(c, c)) for c in req]
            return result
        return [rename_schema(item) for item in value] if isinstance(value, list) else value
    renamed = replace(pack, domain_id="renamed_environment", policies=tuple(
        replace(p, boundary_expression=re.sub(r"\b\w+\b", lambda m: columns.get(m[0], m[0]), p.boundary_expression))
        if p.boundary_expression else p for p in pack.policies), tools=tuple(
        replace(t, name=f"action_{i}", mutates_tables=tuple(table_names[n] for n in t.mutates_tables),
                input_schema=cast(JSONObject, rename_schema(t.input_schema)),
                output_schema=cast(JSONObject, rename_schema(t.output_schema)))
        for i, t in enumerate(reversed(pack.tools))),
        entities=tuple(replace(e, table=table_names[e.table], primary_key=tuple(columns[c] for c in e.primary_key),
                               columns=tuple(columns[c] for c in e.columns),
                               natural_keys=tuple(columns[c] for c in e.natural_keys)) for e in pack.entities))
    with (TemporaryDirectory() as temp, closing(open_readonly_sqlite(loaded.seed_db)) as original,
          closing(sqlite3.connect(Path(temp) / "schema.db")) as db):
        for (sql,) in original.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL AND type IN ('table','index') "
                                       "AND name NOT LIKE 'sqlite_%' ORDER BY type DESC, name"):
            db.execute(sql)
        for old, new in table_names.items():
            db.execute(f"ALTER TABLE {ident(old)} RENAME TO {ident(new)}")
            for col in base.tables[old].columns:
                db.execute(f"ALTER TABLE {ident(new)} RENAME COLUMN {ident(col)} TO {ident(columns[col])}")
        db.row_factory = sqlite3.Row
        renamed_tables = _tables(db, tuple(table_names.values()))
    other = StaticMechanismGraph(renamed_tables, _mechanisms(renamed, renamed_tables))
    return compare_static_mechanisms(base, other) | {"passed": base.mechanisms == other.mechanisms}
