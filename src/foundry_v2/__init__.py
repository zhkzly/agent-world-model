"""Foundry V2 core package."""

from typing import TYPE_CHECKING

from foundry_v2.episodes import CodedReason, EpisodeRecord, FailureCode, PolicySpec, VerificationAxes
from foundry_v2.proxy import FaultProxy, FaultRule, LedgerEntry
from foundry_v2.run_bundle import (
    LoadedRunBundle,
    RunBundleWriter,
    RunEnvironment,
    RunMeta,
    load_run_bundle,
    write_run_bundle,
)
from foundry_v2.runner import EpisodeSession, ScriptedDriver, SessionReset, StepResult, run_episode, summarize_episodes
from foundry_v2.snapshot import WriteRule, backup_sqlite, check_collateral, diff_sqlite
from foundry_v2.spec_pack import SpecPack, load_spec_pack, save_spec_pack
from foundry_v2.types import Environment, ToolObservation, ToolSpec, ValidatedEnvironment
from foundry_v2.verifier import TaskSpec, verify_reopened_episode

if TYPE_CHECKING:
    from foundry_v2.openai_driver import OpenAIChatDriver as OpenAIChatDriver


def __getattr__(name: str) -> object:
    if name == "OpenAIChatDriver":
        from foundry_v2.openai_driver import OpenAIChatDriver

        return OpenAIChatDriver
    raise AttributeError(name)


__all__ = [
    "CodedReason", "Environment", "EpisodeRecord", "EpisodeSession", "FailureCode", "FaultProxy", "FaultRule", "LedgerEntry",
    "LoadedRunBundle", "OpenAIChatDriver", "PolicySpec", "RunBundleWriter", "RunEnvironment", "RunMeta",
    "ScriptedDriver", "SessionReset", "SpecPack", "StepResult", "TaskSpec", "ToolObservation", "ToolSpec", "ValidatedEnvironment",
    "VerificationAxes", "WriteRule", "backup_sqlite", "check_collateral", "diff_sqlite",
    "load_run_bundle", "load_spec_pack", "run_episode", "save_spec_pack", "summarize_episodes",
    "verify_reopened_episode", "write_run_bundle",
]
