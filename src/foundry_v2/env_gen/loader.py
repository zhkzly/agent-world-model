"""Cold-mount generated services under the existing runtime contract."""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from importlib.abc import MetaPathFinder
from importlib.machinery import SOURCE_SUFFIXES, FileFinder, ModuleSpec, SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import CodeType, ModuleType
from typing import Protocol
from uuid import uuid4

from foundry_v2.spec_pack import SpecPack, load_spec_pack
from foundry_v2.types import Environment, canonical_json_bytes

_GENERATED_PREFIX = "_foundry_generated_"


class EnvironmentFactory(Protocol):
    def __call__(self, work_db: Path, seed_override: Path | None = None) -> Environment: ...


@dataclass(frozen=True, slots=True)
class LoadedEnvironment:
    spec_pack: SpecPack
    bundle_dir: Path
    seed_db: Path
    primary_keys: dict[str, tuple[str, ...]]
    write_tools: frozenset[str]
    timeout_code: str
    timeout_message: str
    env_factory: EnvironmentFactory
    bundle_digest: str
    seed_workspace: Path | None = None

    def verify_bundle(self) -> str:
        return _verify_digest(self.bundle_dir, self.bundle_digest)

    def with_seed(self, seed: Path, workspace: Path | None) -> LoadedEnvironment:
        def build(work_db: Path, seed_override: Path | None = None) -> Environment:
            return self.env_factory(work_db, seed_override or seed)
        return replace(self, seed_db=seed, seed_workspace=workspace, env_factory=build)


class _FreshSourceLoader(SourceFileLoader):
    def get_code(self, fullname: str) -> CodeType:
        # Preserve the original loader's inherited future annotations.
        return compile(self.get_data(self.path), self.path, "exec")


class _BundleFinder(MetaPathFinder):
    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        if path is None or not fullname.startswith(_GENERATED_PREFIX):
            return None
        for directory in path:
            finder = FileFinder(directory, (_FreshSourceLoader, SOURCE_SUFFIXES))
            if spec := finder.find_spec(fullname):
                return spec
        raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)


sys.meta_path.insert(0, _BundleFinder())


def _load_module(path: Path) -> ModuleType:
    """Load an entry point and its relative imports directly from source."""
    pkg_name = f"{_GENERATED_PREFIX}{uuid4().hex}"
    package = ModuleType(pkg_name)
    package.__path__ = [str(path.parent)]
    package.__package__ = pkg_name
    source = _FreshSourceLoader(f"{pkg_name}.{path.stem}", str(path))
    spec = spec_from_file_location(source.name, path, loader=source)
    assert spec is not None
    module = module_from_spec(spec)
    sys.modules[pkg_name] = package
    sys.modules[module.__name__] = module
    try:
        source.exec_module(module)
    except BaseException:
        for name in tuple(sys.modules):
            if name == pkg_name or name.startswith(f"{pkg_name}."):
                sys.modules.pop(name, None)
        raise
    setattr(package, path.stem, module)
    return module


def episode_workspace(work_db: Path) -> Path:
    return work_db.with_suffix(".workspace")

def workspace_texts(workspace: Path) -> Iterator[tuple[Path, str]]:
    for path in sorted(workspace.rglob("*")):
        if path.is_file() and not path.is_symlink():
            yield path.relative_to(workspace), path.read_text(encoding="utf-8", errors="replace")


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def compute_bundle_digest(bundle_dir: Path) -> str:
    """Hash the same relative paths and file bytes at build and at task admission."""
    required = {"spec_pack.json", "seed.db", "service.py"}
    hashes = {}
    for path in bundle_dir.rglob("*"):
        relative = path.relative_to(bundle_dir)
        name = relative.as_posix()
        tree = relative.parts[0] in {"seed_workspace", "sources", "resources"}
        source = path.suffix in {".py", ".sql"} and not any(
            part.startswith(".") or part == "__pycache__" for part in relative.parts)
        if name not in required and not (tree or source):
            continue
        if path.is_symlink():
            raise ValueError(f"bundle artifact is a symlink: {relative}")
        if path.is_file():
            hashes[name] = file_sha256(path)
    if missing := required - hashes.keys():
        raise FileNotFoundError(f"missing bundle artifacts: {sorted(missing)}")
    return hashlib.sha256(canonical_json_bytes(hashes)).hexdigest()


def load_generated_env(bundle_dir: Path) -> LoadedEnvironment:
    return _mount(bundle_dir.resolve())


def _verify_digest(bundle: Path, digest: str) -> str:
    if compute_bundle_digest(bundle) != digest:
        raise ValueError(f"loaded bundle changed on disk: {bundle}")
    return digest


def _mount(bundle: Path, spec: SpecPack | None = None) -> LoadedEnvironment:
    digest = compute_bundle_digest(bundle)
    spec = spec if spec is not None else load_spec_pack(bundle / "spec_pack.json")
    seed = bundle / "seed.db"
    seed_workspace = bundle / "seed_workspace"
    build = _load_module(bundle / "service.py").build_environment
    _verify_digest(bundle, digest)

    def env_factory(work_db: Path, seed_override: Path | None = None) -> Environment:
        _verify_digest(bundle, digest)
        source = (seed_override if seed_override is not None else seed).resolve()
        if not source.is_file():
            raise FileNotFoundError(source)
        if work_db.resolve() == source:
            raise ValueError("work_db must differ from the seed database")
        env = build(source, work_db.resolve())
        if not isinstance(env, Environment):
            raise TypeError("build_environment must return an Environment")
        return env

    return LoadedEnvironment(
        spec, bundle, seed, {entity.table: entity.primary_key for entity in spec.entities},
        frozenset(tool.name for tool in spec.tools if tool.is_write),
        spec.timeout_error_code if spec.timeout_error_code is not None else f"{spec.domain_id}.timeout",
        spec.timeout_error_message if spec.timeout_error_message is not None else "Tool call timed out",
        env_factory, digest, seed_workspace if seed_workspace.is_dir() else None,
    )
