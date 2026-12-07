"""External read-only adapter mounting the frozen clinic_ops benchmark under EnvPackage."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from pathlib import Path
from typing import Any, cast

from foundry_v2.env_gen.loader import EntitySearchCapability, EnvCapabilities, LoadedEnvironment, file_sha256
from foundry_v2.spec_pack import load_spec_pack
from foundry_v2.types import Environment, JSONObject, JSONValue, ToolObservation, ToolSpec, canonical_json_bytes
from foundry_v2.verifier import TaskSpec

_FROZEN_FILES = ("service.py", "suite.py", "spec_pack.json")


class _ClinicAdapterEnv:
    """Thin adapter normalizing ClinicOpsEnvironment.reset() and pinning SQLite calls to one worker thread."""

    def __init__(self, inner: Environment, expected_clock: str) -> None:
        self._inner = inner
        self._expected_clock = expected_clock
        self._exec: ThreadPoolExecutor | None = None
        self._closed = False

    def _run[T](self, fn: Callable[[], T]) -> T:
        if self._closed:
            raise RuntimeError("clinic environment is closed")
        if self._exec is None:
            self._exec = ThreadPoolExecutor(max_workers=1, thread_name_prefix="clinic-env")
        return self._exec.submit(fn).result()

    def reset(self, start: JSONObject | None = None) -> JSONValue:
        if start is not None and "clock_utc" in start and start["clock_utc"] != self._expected_clock:
            raise ValueError(
                f"frozen clinic_ops clock_utc must equal {self._expected_clock!r}, got {start['clock_utc']!r}",
            )
        obs = self._run(lambda: self._inner.reset(start))
        return {**obs, "clock_utc": self._expected_clock} if isinstance(obs, dict) else {"clock_utc": self._expected_clock}

    def tools(self) -> tuple[ToolSpec, ...]:
        return self._inner.tools()

    def invoke(self, tool_name: str, arguments: JSONObject) -> ToolObservation:
        return self._run(lambda: self._inner.invoke(tool_name, arguments))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._exec is None:
            self._inner.close()
            return
        exec_pool = self._exec
        self._exec = None
        try:
            exec_pool.submit(self._inner.close).result()
        finally:
            exec_pool.shutdown(wait=True)


def default_clinic_bench_dir() -> Path:
    """Locate the frozen benchmarks/clinic_ops checkout directory."""
    here = Path(__file__).resolve()
    cwd = Path.cwd().resolve()
    candidates = [
        here.parents[3] / "benchmarks" / "clinic_ops",
        here.parents[2] / "benchmarks" / "clinic_ops",
        *(parent / "benchmarks" / "clinic_ops" for parent in (cwd, *cwd.parents)),
    ]
    for cand in candidates:
        if (cand / "FREEZE.json").is_file():
            return cand
    return here.parents[3] / "benchmarks" / "clinic_ops"


def _benchmarks_importable() -> bool:
    try:
        return find_spec("benchmarks.clinic_ops.service") is not None
    except ModuleNotFoundError:
        return False


def _ensure_benchmarks_importable(bench_dir: Path) -> None:
    if _benchmarks_importable():
        return
    roots: list[Path] = []
    resolved = bench_dir.resolve()
    if resolved.parent.name == "benchmarks":
        roots.append(resolved.parent.parent)
    default_dir = default_clinic_bench_dir()
    if default_dir.parent.name == "benchmarks":
        roots.append(default_dir.parent.parent)
    for root in roots:
        if (root / "benchmarks" / "clinic_ops").is_dir():
            text = str(root)
            if text not in sys.path:
                sys.path.insert(0, text)
            if _benchmarks_importable():
                return


def verify_clinic_freeze(bench_dir: Path) -> dict[str, object]:
    """Verify frozen clinic_ops file digests, spec_pack digest, and task count without writing inside bench_dir."""
    if bench_dir.is_symlink():
        raise ValueError(f"frozen benchmark directory is a symlink: {bench_dir}")
    _ensure_benchmarks_importable(bench_dir)
    from benchmarks.clinic_ops.service import build_clinic_spec_pack
    from benchmarks.clinic_ops.suite import build_clinic_suite

    root = bench_dir.resolve()
    freeze_path = root / "FREEZE.json"
    if freeze_path.is_symlink() or not freeze_path.is_file():
        raise FileNotFoundError(f"missing regular FREEZE.json: {freeze_path}")
    manifest = json.loads(freeze_path.read_text(encoding="utf-8"))
    for fname in _FROZEN_FILES:
        fpath = root / fname
        if fpath.is_symlink() or not fpath.is_file():
            raise ValueError(f"frozen benchmark file is missing or a symlink: {fname}")
        actual = file_sha256(fpath)
        expected = manifest["file_sha256"].get(fname)
        if actual != expected:
            raise ValueError(f"frozen benchmark drift in {fname}: expected {expected}, got {actual}")
    disk_spec = load_spec_pack(root / "spec_pack.json")
    if disk_spec.digest != manifest["spec_pack_digest"]:
        raise ValueError("frozen on-disk spec_pack.json digest mismatch")
    spec = build_clinic_spec_pack()
    if manifest["spec_pack_digest"] != spec.digest:
        raise ValueError("frozen spec_pack_digest mismatch")
    if manifest["task_count"] != len(build_clinic_suite()):
        raise ValueError("frozen task_count mismatch")
    return cast(dict[str, object], manifest)


def clinic_taskset_digest(bench_dir: Path) -> str:
    """Return the verified SHA-256 digest of benchmarks/clinic_ops/FREEZE.json."""
    verify_clinic_freeze(bench_dir)
    return file_sha256(bench_dir.resolve() / "FREEZE.json")


def load_clinic_suite(bench_dir: Path | None = None) -> tuple[TaskSpec, ...]:
    """Verify freeze integrity and load the frozen clinic_ops TaskSpec suite."""
    target = default_clinic_bench_dir() if bench_dir is None else bench_dir
    verify_clinic_freeze(target)
    _ensure_benchmarks_importable(target)
    from benchmarks.clinic_ops.suite import build_clinic_suite

    return tuple(build_clinic_suite())


def load_clinic_env_package(bench_dir: Path, *, seed_db: Path) -> LoadedEnvironment:
    """Mount frozen benchmarks/clinic_ops externally under LoadedEnvironment (policy_role='sealed_ood_eval')."""
    if bench_dir.is_symlink():
        raise ValueError(f"frozen benchmark directory is a symlink: {bench_dir}")
    _ensure_benchmarks_importable(bench_dir)
    from benchmarks.clinic_ops.service import (
        CLOCK_UTC,
        PRIMARY_KEYS,
        RPC_TIMEOUT_CODE,
        RPC_TIMEOUT_MSG,
        ClinicOpsEnvironment,
        build_clinic_spec_pack,
        seed_clinic_db,
    )

    root = bench_dir.resolve()
    if seed_db.is_symlink():
        raise ValueError(f"seed_db cannot be a symlink: {seed_db}")
    seed = seed_db.resolve()
    if seed.is_relative_to(root):
        raise ValueError("external clinic_ops seed_db must be stored outside benchmarks/clinic_ops/")

    verify_clinic_freeze(root)
    spec = build_clinic_spec_pack()
    seed_clinic_db(seed)

    def _compute_digest() -> str:
        verified = verify_clinic_freeze(root)
        return hashlib.sha256(canonical_json_bytes({
            "freeze_sha256": file_sha256(root / "FREEZE.json"),
            "file_sha256": cast(Any, verified["file_sha256"]),
            "seed_db_sha256": file_sha256(seed),
        })).hexdigest()

    digest = _compute_digest()

    def verify() -> str:
        try:
            current = _compute_digest()
        except (OSError, ValueError) as exc:
            raise ValueError(f"loaded clinic_ops adapter changed on disk: {root} ({exc})") from exc
        if current != digest:
            raise ValueError(f"loaded clinic_ops adapter changed on disk: {root}")
        return current

    def env_factory(work_db: Path, seed_override: Path | None = None) -> Environment:
        verify()
        work = work_db.resolve()
        if work.is_relative_to(root):
            raise ValueError("work_db must be stored outside benchmarks/clinic_ops/")
        if seed_override is not None and seed_override.is_symlink():
            raise ValueError(f"seed_override cannot be a symlink: {seed_override}")
        source = (seed_override if seed_override is not None else seed).resolve()
        if not source.is_file():
            raise FileNotFoundError(source)
        if work == source:
            raise ValueError("work_db must differ from the seed database")
        return _ClinicAdapterEnv(ClinicOpsEnvironment(source, work), CLOCK_UTC)

    capabilities = EnvCapabilities(
        entity_searches=(EntitySearchCapability("patients", "search_patients", "query", "full_name", ()),),
    )
    return LoadedEnvironment(
        spec,
        root,
        seed,
        dict(PRIMARY_KEYS),
        frozenset(t.name for t in spec.tools if t.is_write),
        RPC_TIMEOUT_CODE,
        RPC_TIMEOUT_MSG,
        env_factory,
        digest,
        seed_workspace=None,
        policy_role="sealed_ood_eval",
        capabilities=capabilities,
        bundle_verifier=verify,
    )
