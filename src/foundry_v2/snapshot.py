"""Consistent SQLite and workspace snapshots with collateral checks."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from shutil import copytree
from tempfile import TemporaryDirectory
from typing import Any, Literal

from pydantic import with_config

from foundry_v2.types import WIRE_CONFIG, SHA256Digest, canonical_json_bytes

WriteOp = Literal["insert", "update", "delete"]

class SnapshotError(RuntimeError): ...

def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'
@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class RowChange:
    table: str
    op: WriteOp
    pk: tuple[Any, ...]
    changed_columns: frozenset[str]
    before: dict[str, Any] | None
    after: dict[str, Any] | None

@with_config(WIRE_CONFIG)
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
    if set(pk_cols) - {column[0] for column in cur.description}:
        raise SnapshotError(f"table {table!r} missing primary key column in {pk_cols!r}")
    rows: dict[tuple[Any, ...], dict[str, Any]] = {}
    for raw in cur:
        rec = dict(raw)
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
                if b == a:
                    continue
                op: WriteOp = "insert" if b is None else "delete" if a is None else "update"
                cols = (k for k in b.keys() | a.keys() if b.get(k) != a.get(k)) if b is not None and a is not None else (b or a or {})
                changes.append(RowChange(tbl, op, pk, frozenset(cols), b, a))
        return tuple(changes)

def check_collateral(changes: Sequence[RowChange], allowlist: Sequence[WriteRule]) -> tuple[bool, tuple[str, ...]]:
    bad = tuple(f"unauthorized {c.op} on {c.table} pk={c.pk!r} cols={sorted(c.changed_columns)}"
                for c in changes if not any(r.matches(c) for r in allowlist))
    return not bad, bad

@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class WorkspaceChange:
    path: str
    op: WriteOp
    before_sha256: SHA256Digest | None
    after_sha256: SHA256Digest | None
    before_text: str | None
    after_text: str | None

@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class WorkspaceRule:
    path_prefix: str
    ops: frozenset[WriteOp]

def _workspace_files(root: Path) -> dict[str, Path]:
    if ".." in root.parts or root.is_symlink() or (root.exists() and not root.is_dir()):
        raise SnapshotError(f"invalid workspace directory: {root}")
    entries = tuple(root.rglob("*"))
    if bad := next((p for p in entries if p.is_symlink() or not (p.is_file() or p.is_dir())), None):
        raise SnapshotError(f"invalid workspace entry: {bad}")
    return {p.relative_to(root).as_posix(): p for p in entries if p.is_file()}

def workspace_digest(root: Path) -> str:
    return sha256(canonical_json_bytes({name: sha256(path.read_bytes()).hexdigest()
                                        for name, path in _workspace_files(root).items()})).hexdigest()

def backup_workspace(src: Path, dst: Path) -> None:
    _workspace_files(src)
    if ".." in dst.parts or dst.is_symlink() or dst.resolve().is_relative_to(src.resolve()):
        raise SnapshotError(f"invalid workspace backup destination: {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dst.parent) as directory:
        if src.is_dir():
            copytree(src, directory, symlinks=True, dirs_exist_ok=True)
        Path(directory).rename(dst)

def _workspace_state(path: Path | None) -> tuple[str | None, str | None]:
    if path is None:
        return None, None
    data = path.read_bytes()
    return sha256(data).hexdigest(), data.decode(errors="replace")

def diff_workspace(before: Path, after: Path) -> tuple[WorkspaceChange, ...]:
    before_files, after_files = _workspace_files(before), _workspace_files(after)
    changes: list[WorkspaceChange] = []
    for path in sorted(before_files.keys() | after_files.keys()):
        before_sha, before_text = _workspace_state(before_files.get(path))
        after_sha, after_text = _workspace_state(after_files.get(path))
        if before_sha != after_sha:
            op: WriteOp = "insert" if before_sha is None else "delete" if after_sha is None else "update"
            changes.append(WorkspaceChange(path, op, before_sha, after_sha, before_text, after_text))
    return tuple(changes)

def check_workspace_collateral(changes: Sequence[WorkspaceChange], allowlist: Sequence[WorkspaceRule]) -> tuple[bool, tuple[str, ...]]:
    rules = [(PurePosixPath(rule.path_prefix), rule.ops) for rule in allowlist]
    paths = [(PurePosixPath(change.path), change.op) for change in changes]
    for path, _ in rules + paths:
        if path.is_absolute() or ".." in path.parts or "\\" in path.as_posix():
            raise SnapshotError(f"invalid workspace path: {path}")
    bad = tuple(f"unauthorized {op} on {path}" for path, op in paths
                if not any(op in ops and path.is_relative_to(prefix) for prefix, ops in rules))
    return not bad, bad
