"""Flat EpisodeRecord contract with 1.0/0.0/null attribution and non-leaking view."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal, cast

from foundry_v2.types import JSONObject, JSONValue, ToolObservation, ToolSpec, canonical_json_bytes

DefectOwner = Literal["provider", "infrastructure", "environment", "proxy", "verifier", "adapter"]
RewardDisposition = Literal["verified_success", "verified_failure", "abstain"]


@dataclass(frozen=True, slots=True)
class PolicySpec:
    model_id: str
    driver_id: str
    system_prompt_digest: str
    max_turns: int


@dataclass(frozen=True, slots=True)
class TurnCall:
    call_id: str
    tool_name: str
    arguments: JSONObject
    observation: ToolObservation
    raw_arguments: str | None = None


@dataclass(frozen=True, slots=True)
class PolicyTurn:
    turn_index: int
    calls: tuple[TurnCall, ...]
    raw_text: str | None
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass(frozen=True, slots=True)
class VerificationAxes:
    state_ok: bool
    collateral_ok: bool
    process_ok: bool
    output_ok: bool
    format_ok: bool
    reasons: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return self.state_ok and self.collateral_ok and self.process_ok and self.output_ok


@dataclass(frozen=True, slots=True)
class EpisodeRecord:
    task_id: str
    domain_id: str
    bucket: str
    policy: PolicySpec
    system_prompt: str
    instruction: str
    reset_observation: JSONValue
    tool_specs: tuple[ToolSpec, ...]
    turns: tuple[PolicyTurn, ...]
    final_text: str | None
    axes: VerificationAxes | None
    disposition: RewardDisposition
    reward: float | None
    defect_owner: DefectOwner | None = None
    defect_code: str | None = None
    tool_parse_errors: int = 0
    max_tokens_seen: int = 0
    unmetered: bool = False

    def __post_init__(self) -> None:
        if self.disposition == "verified_success" and self.reward != 1.0:
            raise ValueError("verified_success must carry reward=1.0")
        if self.disposition == "verified_failure" and self.reward != 0.0:
            raise ValueError("verified_failure must carry reward=0.0")
        if self.disposition == "abstain" and (self.reward is not None or self.defect_owner is None):
            raise ValueError("abstain must carry reward=None and defect_owner")

    @property
    def episode_id(self) -> str:
        return hashlib.sha256(canonical_json_bytes(self.to_public_view())).hexdigest()

    def to_public_view(self) -> JSONObject:
        axes_doc: JSONObject | None = None
        if self.axes is not None:
            axes_doc = cast(JSONObject, {**asdict(self.axes), "passed": self.axes.passed, "reasons": list(self.axes.reasons)})
        return cast(JSONObject, {
            "format": "foundry-v2-episode/1",
            "task_id": self.task_id, "domain_id": self.domain_id, "bucket": self.bucket,
            "policy": asdict(self.policy), "system_prompt": self.system_prompt,
            "instruction": self.instruction, "reset_observation": self.reset_observation,
            "tool_specs": [dict(t) for t in self.tool_specs],
            "turns": [{"turn_index": t.turn_index, "calls": [
                {k: v for k, v in asdict(c).items() if k != "raw_arguments" or v is not None} for c in t.calls],
                       "raw_text": t.raw_text, "prompt_tokens": t.prompt_tokens,
                       "completion_tokens": t.completion_tokens} for t in self.turns],
            "final_text": self.final_text, "axes": axes_doc,
            "disposition": self.disposition, "reward": self.reward,
            "defect_owner": self.defect_owner, "defect_code": self.defect_code,
            "tool_parse_errors": self.tool_parse_errors, "max_tokens_seen": self.max_tokens_seen,
        })


def append_episode_jsonl(path: Path, record: EpisodeRecord) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record.to_public_view(), ensure_ascii=False) + "\n")
