"""SQLite state, workspace counterexamples and read evidence for task admission."""

import shutil
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from pathlib import Path

from foundry_v2.env_gen.loader import LoadedEnvironment
from foundry_v2.snapshot import RowChange, WriteRule, backup_sqlite, backup_workspace, diff_workspace, ident
from foundry_v2.types import JSONObject, JSONValue, json_equal, json_fields_match

type ColumnPairs = tuple[tuple[str, str], ...]

def schema_types(schema: JSONObject) -> Iterator[JSONValue]:
    """Yield the declared types at the root and its immediate properties."""
    yield schema.get("type")
    if isinstance(props := schema.get("properties"), dict):
        yield from (field.get("type") for field in props.values() if isinstance(field, dict))

def objects(data: JSONValue) -> list[JSONObject]:
    if isinstance(data, dict):
        return [data, *(row for value in data.values() for row in objects(value))]
    if isinstance(data, list):
        return [row for value in data for row in objects(value)]
    return []

def _projects(actual: JSONValue, expected: JSONValue) -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and _projects(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return False
        remaining = actual.copy()
        for item in expected:
            index = next((i for i, other in enumerate(remaining) if _projects(other, item)), None)
            if index is None:
                return False
            remaining.pop(index)
        return True
    return json_equal(actual, expected)

def contains(data: JSONValue, expected: JSONValue) -> bool:
    if isinstance(expected, list):
        return bool(expected) and _projects(data, expected)
    return isinstance(expected, dict) and bool(expected) and any(_projects(row, expected) for row in objects(data))

def _where(fields: JSONObject) -> str:
    return " AND ".join(f"{ident(key)} IS ?" for key in fields)

def rows(conn: sqlite3.Connection, table: str, where: JSONObject, projection: str = "*") -> sqlite3.Cursor:
    return conn.execute(f"SELECT {projection} FROM {ident(table)}" + (f" WHERE {_where(where)}" if where else ""),
                        tuple(where.values()))

def foreign_keys(conn: sqlite3.Connection, keys: Mapping[str, tuple[str, ...]], table: str) -> list[tuple[str, ColumnPairs]]:
    groups: dict[int, list[sqlite3.Row]] = defaultdict(list)
    names = {name.casefold(): name for name in keys}
    for row in conn.execute("SELECT * FROM pragma_foreign_key_list(?) ORDER BY id, seq", (table,)):
        groups[row["id"]].append(row)
    return [(parent, tuple((r["from"], r["to"] or keys[parent][r["seq"]]) for r in group))
            for group in groups.values() if (parent := names.get(group[0]["table"].casefold())) is not None]

def unique_keys(conn: sqlite3.Connection, pk: tuple[str, ...], table: str) -> list[frozenset[str]]:
    keys = {frozenset(pk)}
    for name, in conn.execute('SELECT name FROM pragma_index_list(?) WHERE "unique" AND NOT partial', (table,)):
        cols = frozenset(row[0] for row in conn.execute("SELECT name FROM pragma_index_info(?)", (name,)))
        if cols and None not in cols:
            keys.add(cols)
    return sorted(keys, key=lambda k: (k == frozenset(pk), sorted(k)))

def lookup_identity(record: JSONObject, fields: JSONObject, alternatives: Sequence[frozenset[str]]) -> JSONObject:
    """Return the first non-null unique selector confirmed by the projection."""
    for columns in alternatives:
        key = {col: record[col] for col in columns}
        if None not in key.values() and json_fields_match(fields, key):
            return key
    return {}

def _edit(db: Path, table: str, where: JSONObject, values: JSONObject | None, *,
          insert: bool = False, check_links: bool = False) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        if check_links:
            conn.execute("PRAGMA foreign_keys = ON")
        target = ident(table)
        if insert and values is not None:
            conn.execute(f"INSERT INTO {target} ({','.join(map(ident, values))}) VALUES ({','.join('?' for _ in values)})",
                         tuple(values.values()))
        elif values is None:
            conn.execute(f"DELETE FROM {target} WHERE {_where(where)}", tuple(where.values()))
        else:
            assignments = ", ".join(f"{ident(k)}=?" for k in values)
            conn.execute(f"UPDATE {target} SET {assignments} WHERE {_where(where)}", (*values.values(), *where.values()))

def _alternatives(value: JSONValue, seen: Sequence[JSONValue]) -> Iterator[JSONValue]:
    if isinstance(value, (int, float)):
        yield value + 1
        yield value - 1
    if isinstance(value, str):
        yield value + " changed"
    yield from (item for item in (*seen, None, "changed") if item != value)

def sqlite_mutations(
    final: Path, mutant: Path, source: sqlite3.Connection, changes: tuple[RowChange, ...],
    pks: Mapping[str, tuple[str, ...]], rules: Sequence[WriteRule], target_tables: set[str],
) -> Iterator[str]:
    """Yield each probe name while its candidate state is available at mutant."""
    open_tables = {r.table for r in rules if r.ops == {"insert"} and r.allowed_pks is None}
    def try_edits(table: str, key: JSONObject, candidates: Iterable[JSONObject | None], *, insert: bool = False,
                  check_links: bool = False) -> bool:
        for values in candidates:
            try:
                _edit(mutant, table, key, values, insert=insert, check_links=check_links)
            except (sqlite3.IntegrityError, OverflowError):
                continue
            return True
        return False

    def perturb(table: str, key: JSONObject, column: str, value: JSONValue) -> bool:
        seen = [row[column] for row in rows(source, table, {})]
        return try_edits(table, key, ({column: other} for other in _alternatives(value, seen)))

    def changed_values(table: str, key: JSONObject, record: JSONObject, columns: Iterable[str]) -> Iterator[str]:
        for column in sorted(columns):
            backup_sqlite(final, mutant)
            if perturb(table, key, column, record[column]):
                yield column

    for i, c in enumerate(changes):
        key = dict(zip(pks[c.table], c.pk, strict=True))
        backup_sqlite(final, mutant)
        _edit(mutant, c.table, key, c.before, insert=c.op == "delete")
        yield f"state.revert.{i}"
        if c.after is None:
            continue
        if c.op == "insert" and c.table in open_tables:
            links = [{src: row[dst] for src, dst in pairs}
                     for parent, pairs in foreign_keys(source, pks, c.table)
                     for row in rows(source, parent, {})]
            backup_sqlite(final, mutant)
            wrong_parents = (link for link in links if not json_fields_match(c.after, link))
            if try_edits(c.table, key, wrong_parents, check_links=True):
                yield f"state.wrong_parent.{i}"
            fresh = [{col: replacement} for col in key for replacement in _alternatives(c.after[col], ())
                     if type(replacement) is type(c.after[col])]
            unique = {col: next(_alternatives(c.after[col], ())) for columns in unique_keys(source, pks[c.table], c.table)
                      for col in columns - key.keys() if c.after[col] is not None}
            backup_sqlite(final, mutant)
            extras = (c.after | change | extra for extra in ({}, unique, *links) for change in fresh)
            if try_edits(c.table, {}, extras, insert=True, check_links=True):
                yield f"state.extra_insert.{i}"
        for column in changed_values(c.table, key, c.after, c.changed_columns - key.keys()):
            yield f"state.value.{i}.{column}"
        restricted = [r for r in rules if r.matches(c) and r.allowed_columns is not None]
        if restricted:
            allowed = set().union(*(r.allowed_columns or () for r in restricted))
            if next(changed_values(c.table, key, c.after, c.after.keys() - key.keys() - allowed), None) is not None:
                yield f"collateral.column.{i}"
    touched = {c.table for c in changes}
    target_tables = touched or target_tables or set(pks)
    for label, tables in (("sibling" if changes else "forbidden", target_tables), ("other_table", pks.keys() - target_tables)):
        sibling = next(((t, dict(r)) for t in sorted(tables & pks.keys()) for r in rows(source, t, {})
                        if not any(c.table == t and c.pk == tuple(r[k] for k in pks[t]) for c in changes)), None)
        if sibling:
            table, value = sibling
            backup_sqlite(final, mutant)
            key = {k: value[k] for k in pks[table]}
            cols = {col for c in changes if c.table == table and c.op == "update" for col in c.changed_columns}
            changed = label == "sibling" and any(perturb(table, key, col, value[col]) for col in sorted(cols))
            if changed or try_edits(table, key, (None,)):
                yield f"collateral.{label}"

def workspace_mutations(
    seed: Path, final: Path, mutant: Path, content: set[str], exact: set[str],
) -> Iterator[str]:
    def clone() -> None:
        shutil.rmtree(mutant, ignore_errors=True)
        backup_workspace(final, mutant)

    for i, change in enumerate(diff_workspace(seed, final)):
        clone()
        path = mutant / change.path
        if change.before_sha256 is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(seed / change.path, path)
        yield f"ws.revert.{i}"
        if change.after_text is not None and change.path in content:
            clone()
            path.write_text("" if change.after_text.strip() else "__corrupted__", encoding="utf-8")
            yield f"ws.corrupt.{i}"
            if change.path in exact:
                path.write_text(change.after_text + "\nUnrequested extra line.", encoding="utf-8")
                yield f"ws.extra_line.{i}"
    clone()
    path = mutant / "__unauthorized__" / "mutant.txt"
    path.parent.mkdir(exist_ok=True)
    path.write_text("__unauthorized__", encoding="utf-8")
    yield "ws.collateral"

def row_key(loaded: LoadedEnvironment, change: RowChange) -> JSONObject:
    return dict(zip(loaded.primary_keys[change.table], change.pk, strict=True))

def generated_columns(loaded: LoadedEnvironment, change: RowChange, args: JSONObject) -> set[str]:
    operands = objects(args)
    return {col for col, value in row_key(loaded, change).items()
            if not any(json_fields_match(operand, {col: value}) for operand in operands)}

def identity_column(conn: sqlite3.Connection, table: str, pk: tuple[str, ...], column: str, where: JSONObject) -> bool:
    return bool(where) and any(column in key and key - {column} <= where.keys() for key in unique_keys(conn, pk, table))
