"""Cold-mount generated services under the existing runtime contract."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Protocol
from uuid import uuid4

from foundry_v2.spec_pack import SpecPack, load_spec_pack
from foundry_v2.types import Environment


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


def _load_module(path: Path) -> ModuleType:
    """Execute fresh source so a same-size repair cannot reuse stale bytecode."""
    module = ModuleType(f"_foundry_generated_{uuid4().hex}")
    module.__file__ = str(path)
    sys.modules[module.__name__] = module
    try:
        exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    except BaseException:
        del sys.modules[module.__name__]
        raise
    return module


def load_generated_env(bundle_dir: Path) -> LoadedEnvironment:
    bundle = bundle_dir.resolve()
    return _mount(bundle, load_spec_pack(bundle / "spec_pack.json"))


def _mount(bundle: Path, spec: SpecPack) -> LoadedEnvironment:
    seed = bundle / "seed.db"
    if not seed.is_file():
        raise FileNotFoundError(seed)
    build = _load_module(bundle / "service.py").build_environment

    def env_factory(work_db: Path, seed_override: Path | None = None) -> Environment:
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
        env_factory,
    )
