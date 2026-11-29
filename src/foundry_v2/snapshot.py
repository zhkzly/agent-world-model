"""Consistent SQLite snapshots and row/op/column Collateral Diff Guard."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

WriteOp = Literal["insert", "update", "delete"]


class SnapshotError(RuntimeError): ...

def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'
@dataclass(frozen=True, slots=True)
class RowChange:
    table: str
    op: WriteOp
    pk: tuple[Any, ...]
    changed_columns: frozenset[str]
    before: dict[str, Any] | None
    after: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class WriteRule:
    table: str
    ops: frozenset[WriteOp]
    allowed_columns: frozenset[str] | None = None
    allowed_pks: frozenset[tuple[Any, ...]] | None = None

    def matches(self, change: RowChange) -> bool:
        if change.table != self.table or change.op not in self.ops:
            return False
        if self.allowed_pks is not None and change.pk not in self.allowed_pks:
            return False
        return self.allowed_columns is None or change.changed_columns <= self.allowed_columns


def backup_sqlite(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    with closing(open_readonly_sqlite(src)) as s_conn, closing(sqlite3.connect(dst)) as d_conn:
        s_conn.backup(d_conn)
        d_conn.commit()


def open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _read_table(conn: sqlite3.Connection, table: str, pk_cols: tuple[str, ...]) -> dict[tuple[Any, ...], dict[str, Any]]:
    if not pk_cols:
        raise SnapshotError(f"table {table!r} must declare non-empty primary key")
    cur = conn.execute(f"SELECT * FROM {ident(table)}")
    cols = [d[0] for d in cur.description]
    if any(c not in cols for c in pk_cols):
        raise SnapshotError(f"table {table!r} missing primary key column in {pk_cols!r}")
    rows: dict[tuple[Any, ...], dict[str, Any]] = {}
    for raw in cur.fetchall():
        rec = dict(zip(cols, raw, strict=True))
        pk = tuple(rec[c] for c in pk_cols)
        if any(p is None for p in pk) or pk in rows:
            raise SnapshotError(f"table {table!r} has NULL or duplicate primary key {pk!r}")
        rows[pk] = rec
    return rows


def diff_sqlite(before: Path, after: Path, primary_keys: Mapping[str, tuple[str, ...]]) -> tuple[RowChange, ...]:
    with closing(open_readonly_sqlite(before)) as b_conn, closing(open_readonly_sqlite(after)) as a_conn:
        q = "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        tables = {str(r[0]) for r in b_conn.execute(q)} | {str(r[0]) for r in a_conn.execute(q)}
        if missing := tables - set(primary_keys):
            raise SnapshotError(f"tables missing primary_keys: {sorted(missing)}")
        changes: list[RowChange] = []
        for tbl in sorted(tables):
            b_rows, a_rows = _read_table(b_conn, tbl, primary_keys[tbl]), _read_table(a_conn, tbl, primary_keys[tbl])
            for pk in sorted(set(b_rows) | set(a_rows), key=repr):
                b, a = b_rows.get(pk), a_rows.get(pk)
                if b is None and a is not None:
                    changes.append(RowChange(tbl, "insert", pk, frozenset(a), None, a))
                elif b is not None and a is None:
                    changes.append(RowChange(tbl, "delete", pk, frozenset(b), b, None))
                elif b is not None and a is not None and b != a:
                    cols = frozenset(k for k in set(b) | set(a) if b.get(k) != a.get(k))
                    changes.append(RowChange(tbl, "update", pk, cols, b, a))
        return tuple(changes)


def check_collateral(changes: Sequence[RowChange], allowlist: Sequence[WriteRule]) -> tuple[bool, tuple[str, ...]]:
    bad = tuple(
        f"unauthorized {c.op} on {c.table} pk={c.pk!r} cols={sorted(c.changed_columns)}"
        for c in changes
        if not any(r.matches(c) for r in allowlist)
    )
    return (len(bad) == 0, bad)
