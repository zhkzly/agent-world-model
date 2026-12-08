"""Meter sandbox calls without giving candidate sources the sandbox paths."""

from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from foundry_v2 import types
from foundry_v2.env_gen.loader import LoadedEnvironment
from foundry_v2.run_bundle import sha256_file
from foundry_v2.snapshot import workspace_digest
from foundry_v2.task_spec.contracts import PublicEnvironmentFactory, sha256

Phase = Literal["pool", "explore", "boundaries", "replay", "verify"]

@dataclass(slots=True)
class InvocationBudget:
    limit: int = 15_000
    by_phase: Counter[Phase] = field(default_factory=Counter, init=False)
    exhausted: bool = field(default=False, init=False)
    @property
    def total(self) -> int:
        return self.by_phase.total()
    def charge(self, phase: Phase) -> None:
        if self.total >= self.limit:
            self.exhausted = True
            raise RuntimeError(f"{phase}: invocation budget exhausted ({self.limit})")
        self.by_phase[phase] += 1

class TrackedEnvironment:
    def __init__(self, env: types.Environment, budget: InvocationBudget, phase: Phase, clock: str,
                 temp: TemporaryDirectory[str] | None = None) -> None:
        self._env, self._budget, self._phase, self._clock, self._temp = env, budget, phase, clock, temp
    def reset(self, start: types.JSONObject | None = None) -> types.JSONValue:
        observation = self._env.reset(start)
        if not isinstance(observation, dict) or observation.get("clock_utc") != (start or {}).get("clock_utc", self._clock):
            raise types.EnvironmentRuntimeError("reset clock_utc differs from requested clock")
        return observation
    def tools(self) -> tuple[types.ToolSpec, ...]:
        return self._env.tools()
    def invoke(self, tool_name: str, arguments: types.JSONObject) -> types.ToolObservation:
        self._budget.charge(self._phase)
        return self._env.invoke(tool_name, arguments)
    def close(self) -> None:
        try:
            self._env.close()
        finally:
            if self._temp is not None:
                self._temp.cleanup()

def make_public_env_factory(loaded: LoadedEnvironment, budget: InvocationBudget, *,
                            phase: Phase = "explore") -> PublicEnvironmentFactory:
    def factory(work_label: str) -> types.Environment:
        temp = TemporaryDirectory(prefix="foundry-public-")
        try:
            inner = types.ValidatedEnvironment(loaded.env_factory(Path(temp.name) / "episode.db"))
        except BaseException:
            temp.cleanup()
            raise
        return TrackedEnvironment(inner, budget, phase, loaded.spec_pack.clock_utc, temp)
    return factory

def metered_mount(loaded: LoadedEnvironment, budget: InvocationBudget, phase: Phase) -> LoadedEnvironment:
    def build(work_db: Path, seed_override: Path | None = None) -> types.Environment:
        return TrackedEnvironment(loaded.env_factory(work_db, seed_override), budget, phase, loaded.spec_pack.clock_utc)
    return replace(loaded, env_factory=build)

def environment_identity(loaded: LoadedEnvironment) -> tuple[str, str, str]:
    return (
        loaded.verify_bundle(),
        sha256_file(loaded.seed_db),
        workspace_digest(loaded.seed_workspace) if loaded.seed_workspace else sha256(b"{}"),
    )
