"""Deterministic gates for generated bundles. Subprocesses provide process isolation."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import traceback
from collections.abc import Mapping, Sequence
from contextlib import closing
from pathlib import Path, PurePosixPath
from shutil import copyfile, rmtree
from tempfile import TemporaryDirectory
from typing import Any, cast
from xml.etree import ElementTree

from foundry_v2 import snapshot, types
from foundry_v2.env_gen.loader import LoadedEnvironment, _load_module, _mount, episode_workspace, load_generated_env
from foundry_v2.proxy import FaultMode, FaultProxy, FaultRule
from foundry_v2.spec_pack import SpecPack, ToolContract, parse_spec_pack

TEST_FILE = "test_business_flows.py"


class QualificationError(RuntimeError): ...


class FrozenTestError(QualificationError): ...


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise QualificationError(message)


def _run(args: Sequence[str], cwd: Path, *, payload: str = "", env: Mapping[str, str] | None = None) -> str:
    src = str(Path(__file__).resolve().parents[2])
    child_env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "LANG") if key in os.environ}
    child_env.update(PYTHONPATH=src, PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    try:
        result = subprocess.run(
            [sys.executable, *args], cwd=cwd, input=payload, text=True, capture_output=True, timeout=30,
            env={**child_env, **(env or {})}, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise QualificationError(f"{args[-1]} subprocess exceeded 30 seconds") from exc
    if result.returncode:
        raise QualificationError(f"subprocess exit {result.returncode}\n{result.stdout}\n{result.stderr}")
    return result.stdout


def _worker(action: str, bundle: Path, cwd: Path, *, args: Sequence[str] = (), spec: SpecPack | None = None) -> str:
    return _run(
        ["-c", "from foundry_v2.env_gen.qualify import _child; _child()", str(bundle), action, *args], cwd,
        payload=json.dumps(spec.to_dict()) if spec is not None else "",
    )


def _keys(spec: SpecPack) -> dict[str, tuple[str, ...]]:
    return {entity.table: entity.primary_key for entity in spec.entities}


def _two_plane(spec: SpecPack) -> bool:
    return any(t.mutates_workspace_paths for t in spec.tools) or any(e.natural_keys for e in spec.entities)


def _seed_stats(db: Path, spec: SpecPack, minimum: int) -> dict[str, int]:
    with closing(snapshot.open_readonly_sqlite(db)) as conn:
        bad = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check")]
        _require(not bad, f"foreign_key_check in {db.name}: {bad[:10]!r}")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        _require(tables == set(_keys(spec)), f"tables {sorted(tables)!r} differ from declared {sorted(_keys(spec))!r}")
        parents: dict[str, set[str]] = {}
        names = {table.lower(): table for table in tables}
        total = 0
        for entity in spec.entities:
            table = entity.table
            metadata = conn.execute("SELECT name, pk FROM pragma_table_info(?) ORDER BY pk", (table,)).fetchall()
            pk = tuple(row[0] for row in metadata if row[1])
            _require(pk == entity.primary_key, f"{table}: primary key {pk!r}, expected {entity.primary_key!r}")
            missing = set(entity.columns + entity.natural_keys) - {row[0] for row in metadata}
            _require(not missing, f"{table}: missing columns {sorted(missing)!r}")
            nulls = " OR ".join(f"{snapshot.ident(col)} IS NULL" for col in pk)
            count, has_null = conn.execute(
                f"SELECT count(*), coalesce(max({nulls}), 0) FROM {snapshot.ident(table)}"
            ).fetchone()
            _require(not has_null, f"{table}: NULL primary key")
            _require(count >= 3, f"{table}: only {count} rows, at least 3 required")
            total += count
            parents[table] = {names[r[0].lower()] for r in conn.execute(
                'SELECT "table" FROM pragma_foreign_key_list(?)', (table,),
            )}
        _require(total >= minimum, f"only {total} seed rows, at least {minimum} required")

    def depth(table: str, seen: frozenset[str]) -> int:
        return max((1 + depth(p, seen | {p}) for p in parents[table] - seen), default=0)

    return {"table_count": len(tables), "seed_row_count": total,
            "fk_depth": max((depth(t, frozenset({t})) for t in tables), default=0)}


def qualify_stage1(bundle_dir: Path, spec_pack: SpecPack, *, min_seed_rows: int = 60) -> dict[str, int]:
    """Qualify two fresh runs before materializing their deterministic seed."""
    bundle = bundle_dir.resolve()
    return _qualify_seed(bundle, spec_pack, bundle / "seed.db", min_seed_rows)


def _qualify_seed(bundle: Path, spec_pack: SpecPack, target: Path, min_seed_rows: int) -> dict[str, int]:
    with TemporaryDirectory(prefix="foundry-seed-") as scratch:
        cwd = Path(scratch)
        first, second = cwd / "first.db", cwd / "second.db"
        first_ws, second_ws = episode_workspace(first), episode_workspace(second)
        for db in (first, second):
            _worker("seed", bundle, cwd, args=(str(db),))
        try:
            stats = _seed_stats(first, spec_pack, min_seed_rows)
            _seed_stats(second, spec_pack, min_seed_rows)
            changes = snapshot.diff_sqlite(first, second, _keys(spec_pack))
            docs = snapshot.diff_workspace(cwd / "empty", first_ws)
            _require(not snapshot.diff_workspace(first_ws, second_ws), "seed workspace is not deterministic")
        except (sqlite3.Error, snapshot.SnapshotError) as exc:
            raise QualificationError(f"seed inspection failed: {exc}") from exc
        _require(not changes, f"seed is not deterministic: {[(c.table, c.op, c.pk) for c in changes[:5]]!r}")
        _require(len(docs) >= 15 or not any(t.mutates_workspace_paths for t in spec_pack.tools),
                 f"seed workspace has only {len(docs)} docs; need 15")
        destination = target.with_name("seed_workspace")
        if first_ws.is_dir() or destination.is_dir():
            rmtree(destination, ignore_errors=True)
            if first_ws.is_dir():
                snapshot.backup_workspace(first_ws, destination)
                stats["seed_workspace_doc_count"] = len(docs)
        snapshot.backup_sqlite(first, target)
        return stats


def _check_clock_source(service: Path) -> None:
    tree = ast.parse(service.read_bytes(), filename=str(service))
    aliases = {"datetime": "datetime", "uuid4": "uuid.uuid4"}
    forbidden = {"datetime.now", "datetime.datetime.now", "datetime.datetime.utcnow", "uuid.uuid4",
                 "time.time", "time.monotonic", "os.urandom", "random.random", "random.randint", "random.choice"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update((item.asname or item.name, item.name) for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            aliases.update((item.asname or item.name, f"{node.module}.{item.name}") for item in node.names)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            head, *tail = ast.unparse(node.func).split(".")
            name = ".".join([aliases.get(head, head), *tail])
            _require(name not in forbidden,
                     f"forbidden nondeterministic call {ast.unparse(node.func)}() in {service.name} on line {node.lineno}")


def _samples(tool: ToolContract, seed: Path, spec: SpecPack) -> list[types.JSONObject]:
    schema: dict[str, Any] = tool.input_schema
    fields = schema.get("properties", {})
    required = schema.get("required", [])
    with closing(snapshot.open_readonly_sqlite(seed)) as conn:
        row_values: dict[str, Any] = {}
        for entity in spec.entities:
            order = ", ".join(map(snapshot.ident, entity.primary_key))
            row = dict(conn.execute(f"SELECT * FROM {snapshot.ident(entity.table)} ORDER BY {order} LIMIT 1").fetchone())
            row_values.update({key: row[key] for key in row.keys() - row_values.keys()})
            if tool.name.endswith(entity.table) and entity.natural_keys:
                row_values["query"] = row[entity.natural_keys[0]]
    for doc in snapshot.diff_workspace(seed.parent / "__missing__", seed.with_name("seed_workspace")):
        if not tool.mutates_workspace_paths or any(
            PurePosixPath(doc.path).is_relative_to(prefix) for prefix in tool.mutates_workspace_paths
        ):
            row_values["path"] = doc.path
            break
    guesses = {}
    for key in required:
        prop = fields.get(key, {})
        fallback = {"string": "probe", "integer": 1, "number": 1, "boolean": True, "array": [], "object": {}}
        guesses[key] = next(iter(prop.get("examples", []) or prop.get("enum", [])), prop.get(
            "default", row_values.get(key, fallback.get(str(prop.get("type")))),
        ))
    valid: list[types.JSONObject] = []
    for candidate in [guesses, *schema.get("examples", []), {}]:
        if types.is_json_object(candidate) and candidate not in valid:
            try:
                types.validate_instance(candidate, tool.input_schema, role=tool.name)
            except types.EnvironmentContractError:
                continue
            valid.append(candidate)
    _require(bool(valid), f"{tool.name}: provide a valid input_schema.examples value for qualification")
    return valid


def _invalid_arguments(tool: ToolContract) -> types.JSONObject:
    candidates: tuple[types.JSONObject, ...] = ({}, {"__foundry_unexpected__": None})
    for candidate in candidates:
        try:
            types.validate_instance(candidate, tool.input_schema, role=tool.name)
        except types.EnvironmentContractError:
            return candidate
    return {"__foundry_invalid_json__": float("nan")}


def _fault(loaded: LoadedEnvironment, env: types.ValidatedEnvironment, name: str, mode: FaultMode) -> FaultProxy:
    rule = FaultRule(name, 1, mode, loaded.timeout_code, loaded.timeout_message)
    return FaultProxy(env, write_tools=loaded.write_tools, rules=(rule,))


def _snapshot(src: Path, dst: Path) -> None:
    snapshot.backup_sqlite(src, dst)
    rmtree(episode_workspace(dst), ignore_errors=True)
    snapshot.backup_workspace(episode_workspace(src), episode_workspace(dst))


def _delta(
    loaded: LoadedEnvironment, before: Path, after: Path, name: str, tool: ToolContract | None = None,
    *, seed: bool = False, sql_error: str = "",
) -> bool:
    tables = {c.table for c in snapshot.diff_sqlite(before, after, loaded.primary_keys)}
    extra = tables - set(tool.mutates_tables if tool else ())
    _require(not extra, sql_error or f"{name}: mutated tables outside declared scope: {sorted(extra)!r}")
    workspace = (before.with_name("seed_workspace") if seed else episode_workspace(before))
    paths = snapshot.diff_workspace(workspace, episode_workspace(after))
    rules = [snapshot.WorkspaceRule(prefix, frozenset({"insert", "update", "delete"}))
             for prefix in (tool.mutates_workspace_paths if tool else ())]
    ok, violations = snapshot.check_workspace_collateral(paths, rules)
    _require(ok, f"{name}: workspace collateral: {violations!r}")
    return bool(tables or paths)


def _probe(loaded: LoadedEnvironment, cwd: Path) -> None:
    spec, seed, work = loaded.spec_pack, loaded.seed_db, cwd / "work.db"
    input_db = cwd / "input.db"
    snapshot.backup_sqlite(seed, input_db)
    if loaded.seed_workspace:
        snapshot.backup_workspace(loaded.seed_workspace, input_db.with_name("seed_workspace"))
    raw = loaded.env_factory(work, seed_override=input_db)
    with closing(types.ValidatedEnvironment(raw)) as env:
        def reset(start: types.JSONObject | None) -> None:
            clock = start["clock_utc"] if start else spec.clock_utc
            _require(env.reset(start) == {"clock_utc": clock} and getattr(raw, "clock_utc", clock) == clock,
                     f"reset({start!r}) did not set clock_utc with the exact payload {{'clock_utc': {clock!r}}}")

        expected = {t.name: {"name": t.name, "description": t.description,
                            "input_schema": t.input_schema, "output_schema": t.output_schema} for t in spec.tools}
        actual = {t["name"]: dict(t) for t in env.tools()}
        _require(actual == expected, f"tool catalog differs from SpecPack; expected {expected!r}, got {actual!r}")
        reset(None)
        unknown = "__foundry_unknown__"
        while unknown in expected:
            unknown += "_"
        error = env.invoke(unknown, {})["error"]
        _require(bool(error and error["code"] == types.CONTRACT_UNKNOWN_TOOL), "unknown tool envelope mismatch")
        for tool in spec.tools:
            error = env.invoke(tool.name, _invalid_arguments(tool))["error"]
            _require(bool(error and error["code"] == types.CONTRACT_INVALID_ARGUMENTS), f"{tool.name}: invalid argument envelope")
            _delta(loaded, seed, work, f"{tool.name}: invalid call", seed=True)
        starts: tuple[types.JSONObject | None, ...] = (None, {"clock_utc": "2004-02-29T01:02:03Z"})
        for start in starts:
            with closing(sqlite3.connect(work)) as conn, conn:
                conn.execute('CREATE TABLE "__foundry_reset_probe__" (id INTEGER PRIMARY KEY)')
            if loaded.seed_workspace:
                ws = episode_workspace(work)
                ws.mkdir(exist_ok=True)
                (ws / "__foundry_reset_probe__").write_text("must disappear")
            reset(start)
            _delta(loaded, seed, work, f"reset({start!r})", seed=True, sql_error=f"reset({start!r}) did not restore seed")
        for tool in spec.tools:
            if not tool.is_write or loaded.seed_workspace or _two_plane(spec):
                for args in _samples(tool, seed, spec):
                    try:
                        result = env.invoke(tool.name, args)
                    except types.EnvironmentRuntimeError as exc:
                        frames = traceback.extract_tb((exc.__cause__ or exc).__traceback__)
                        generated = [f"{Path(f.filename).name}:{f.lineno}: {f.line}" for f in frames if Path(f.filename).parent == loaded.bundle_dir]
                        raise QualificationError(f"{exc}. Generated call sites: {generated!r}") from exc
                    _delta(loaded, seed, work, tool.name, tool if tool.is_write and result["ok"] else None, seed=True,
                           sql_error="" if tool.is_write else f"read tool {tool.name} mutated work_db")
                    if tool.is_write:
                        reset(starts[-1])
        if spec.tools:
            tool = next((t for t in spec.tools if t.is_write), spec.tools[0])
            proxy = _fault(loaded, env, tool.name, "pre_commit_drop")
            dropped = proxy.invoke(tool.name, _samples(tool, seed, spec)[0])
            _require(dropped == types.failure_observation(loaded.timeout_code, loaded.timeout_message),
                     f"{tool.name}: timeout envelope mismatch")
            _delta(loaded, seed, work, f"{tool.name}: pre-commit drop", seed=True)
    _require(not snapshot.diff_sqlite(seed, input_db, loaded.primary_keys), "service mutated its input seed")
    if loaded.seed_workspace:
        _require(not snapshot.diff_workspace(loaded.seed_workspace, input_db.with_name("seed_workspace")), "service mutated its seed workspace")


def qualify_stage2(bundle_dir: Path, spec_pack: SpecPack) -> dict[str, int]:
    with TemporaryDirectory(prefix="foundry-probe-") as scratch:
        _worker("probe", bundle_dir.resolve(), Path(scratch), spec=spec_pack)
    return {"tool_count": len(spec_pack.tools)}


class BusinessFlow:
    """Helpers for generated pytest cases. Use closing(flow) or call close()."""

    def __init__(self, work_db: Path, *, clock_utc: str | None = None, bundle_dir: Path | None = None) -> None:
        self._loaded = load_generated_env(bundle_dir or Path(os.environ["FOUNDRY_BUNDLE_DIR"]))
        self.seed_db = self._loaded.seed_db
        self.work_db = work_db
        self._clock = clock_utc
        self._start: types.JSONObject | None = None if clock_utc is None else {"clock_utc": clock_utc}
        self._env = types.ValidatedEnvironment(self._loaded.env_factory(work_db))
        self._env.reset(self._start)
        self._scopes = {t.name: t for t in self._loaded.spec_pack.tools if t.is_write}
        self._calls: list[tuple[str, types.JSONObject]] = []
        self._writes: set[str] = set()

    def _delta(self, before: Path, after: Path, name: str, *, write: bool = True) -> bool:
        return _delta(self._loaded, before, after, name, self._scopes.get(name) if write else None)

    def _record(self, **extra: Any) -> None:
        if path := os.getenv("FOUNDRY_FLOW_WITNESSES"):
            with Path(path).open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"clock": self._clock, "calls": self._calls, **extra}) + "\n")

    def invoke(self, name: str, args: types.JSONObject) -> types.ToolObservation:
        with TemporaryDirectory(prefix="foundry-call-") as scratch:
            before = Path(scratch) / "before.db"
            _snapshot(self.work_db, before)
            result = self._env.invoke(name, args)
            if self._delta(before, self.work_db, name, write=result["ok"]) and result["ok"]:
                self._writes.add(name)
        self._calls.append((name, args))
        if name in self._scopes:
            self._record()
        return result

    def assert_paired_drop(self, write: str, args: types.JSONObject, read: str, read_args: types.JSONObject) -> None:
        loaded = self._loaded
        reads = {t.name for t in loaded.spec_pack.tools if not t.is_write}
        _require(write in self._scopes and read in reads, "paired drop requires one write and one public read")
        observations = []
        with TemporaryDirectory(prefix="foundry-drop-") as scratch:
            before = Path(scratch) / "before.db"
            for mode in ("pre_commit_drop", "post_commit_drop"):
                work = Path(scratch) / f"{mode}.db"
                with closing(types.ValidatedEnvironment(loaded.env_factory(work))) as env:
                    env.reset(self._start)
                    for name, arguments in self._calls:
                        env.invoke(name, arguments)
                    _snapshot(work, before)
                    baseline = env.invoke(read, read_args)
                    self._delta(before, work, read, write=False)
                    proxy = _fault(loaded, env, write, mode)
                    expected = types.failure_observation(loaded.timeout_code, loaded.timeout_message)
                    _require(proxy.invoke(write, args) == expected, f"{write}: {mode} did not produce timeout")
                changed = self._delta(before, work, write)
                _require(changed == (mode == "post_commit_drop"), f"{write}: unexpected state diff for {mode}")
                _snapshot(work, before)
                with closing(types.ValidatedEnvironment(loaded.env_factory(work))) as reopened:
                    observations.append(reopened.invoke(read, read_args))
                self._delta(before, work, read, write=False)
                _require((baseline != observations[-1]) == (mode == "post_commit_drop"),
                         f"{write}: {read} reported unexpected state after {mode}")
        pre, post = observations
        _require(post["ok"] and pre != post, f"{write}: {read} cannot distinguish paired drops")
        self._writes.add(write)
        self._record(pair=[write, args, read, read_args])

    def close(self) -> None:
        self._env.close()


def _audit(loaded: LoadedEnvironment, witness_path: Path) -> dict[str, Any]:
    written: set[str] = set()
    paired: set[str] = set()
    for line in witness_path.read_text(encoding="utf-8").splitlines():
        witness = json.loads(line)
        with TemporaryDirectory(prefix="foundry-witness-") as scratch:
            with closing(BusinessFlow(Path(scratch) / "work.db", clock_utc=witness["clock"],
                                      bundle_dir=loaded.bundle_dir)) as flow:
                for name, args in witness["calls"]:
                    flow.invoke(name, args)
                if pair := witness.get("pair"):
                    flow.assert_paired_drop(*pair)
                    paired.add(pair[0])
                written.update(flow._writes)
    _require(written == loaded.write_tools, f"write tools without a state-changing witness: {sorted(loaded.write_tools - written)!r}")
    _require(paired == loaded.write_tools, f"write tools without paired pre/post-commit drop witness: {sorted(loaded.write_tools - paired)!r}")
    return {"write_readback_ready_tools": sorted(paired)}


def _frozen_bytes(path: Path, expected: str) -> bytes:
    if path.is_symlink() or not path.is_file() or hashlib.sha256(data := path.read_bytes()).hexdigest() != expected:
        raise FrozenTestError(f"{path.name} SHA-256 differs from frozen hash {expected}")
    return data


def frozen_test_bytes(bundle: Path, expected: str) -> bytes:
    return _frozen_bytes(bundle / TEST_FILE, expected)


def _copy_runtime(bundle: Path, runtime: Path) -> None:
    runtime.mkdir()
    for src in [*(bundle / n for n in ("service.py", "spec_pack.json", "schema.sql")), *bundle.glob("tools_*.py")]:
        copyfile(src, runtime / src.name)
    snapshot.backup_sqlite(bundle / "seed.db", runtime / "seed.db")
    if (source := bundle / "seed_workspace").is_dir():
        snapshot.backup_workspace(source, runtime / source.name)


def qualify_stage3(bundle_dir: Path, spec_pack: SpecPack, expected_test_sha256: str) -> dict[str, Any]:
    bundle = bundle_dir.resolve()
    test_bytes = frozen_test_bytes(bundle, expected_test_sha256)
    index = {}
    with TemporaryDirectory(prefix="foundry-flows-") as scratch:
        cwd = Path(scratch)
        witness = cwd / "witness.jsonl"
        witness.touch()
        runtime = cwd / "bundle"
        _copy_runtime(bundle, runtime)
        (cwd / TEST_FILE).write_bytes(test_bytes)
        try:
            _run(["-m", "pytest", "-q", "-v", TEST_FILE, "--junitxml=results.xml"], cwd, env={
                "FOUNDRY_BUNDLE_DIR": str(runtime), "FOUNDRY_FLOW_WITNESSES": str(witness),
            })
        finally:
            frozen_test_bytes(bundle, expected_test_sha256)
            frozen_test_bytes(cwd, expected_test_sha256)
        cases = ElementTree.parse(cwd / "results.xml").iter("testcase")
        passed = {case.attrib["name"].split("[")[0] for case in cases if not len(case)}
        for policy in spec_pack.policies:
            tools = [t for t in spec_pack.tools if policy.policy_id in t.policy_ids]
            _require(bool(tools), f"{policy.policy_id}: no tools in policy_index")
            index[policy.policy_id] = {"tools": sorted(t.name for t in tools),
                                       "tables": sorted({table for t in tools for table in t.mutates_tables})}
            prefix = "test_" + re.sub(r"[^a-z0-9]+", "_", policy.policy_id.lower())
            missing = {f"{prefix}_positive", f"{prefix}_negative"} - passed
            _require(not missing, f"{policy.policy_id}: missing passing policy tests {sorted(missing)!r}")
        result: dict[str, Any] = json.loads(_worker("audit", bundle, cwd, args=(str(witness),), spec=spec_pack).splitlines()[-1])
        return {**result, "policy_index": index}


def _evidence(action: str, bundle: Path, spec: SpecPack) -> dict[str, Any]:
    with TemporaryDirectory(prefix=f"foundry-{action}-") as scratch:
        return cast(dict[str, Any], json.loads(_worker(action, bundle.resolve(), Path(scratch), spec=spec).splitlines()[-1]))


def qualify_public_discovery(bundle_dir: Path, spec_pack: SpecPack) -> dict[str, Any]:
    return _evidence("discovery", bundle_dir, spec_pack)


def qualify_hidden_sensitivity(bundle_dir: Path, spec_pack: SpecPack) -> dict[str, Any]:
    return _evidence("hidden", bundle_dir, spec_pack)


def _child() -> None:
    bundle, action, *args = sys.argv[1:]
    root = Path(bundle)
    if action == "seed":
        seed = _load_module(root / "seeder.py")
        db = Path(args[0])
        seed.seed_db(db)
        if workspace := getattr(seed, "seed_workspace", None):
            ws = episode_workspace(db)
            ws.mkdir()
            workspace(ws)
    else:
        if action == "probe":
            for module in sorted(root.glob("*.py")):
                _check_clock_source(module)
        loaded = _mount(root, parse_spec_pack(json.load(sys.stdin)))
        if action == "probe":
            _probe(loaded, Path.cwd())
        elif action == "audit":
            print(json.dumps(_audit(loaded, Path(args[0]))))
        else:
            from foundry_v2.env_gen.discovery import hidden_sensitivity, public_discovery

            gate = hidden_sensitivity if action == "hidden" else public_discovery
            print(json.dumps(gate(loaded, Path.cwd())))
