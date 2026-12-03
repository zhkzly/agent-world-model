"""Flat EpisodeRecord contract with 1.0/0.0/null attribution and non-leaking view."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, cast

from foundry_v2.types import JSONObject, JSONValue, ToolObservation, ToolSpec, is_json_value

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
        return hashlib.sha256(_episode_json(self.to_public_view(), canonical=True)).hexdigest()

    def to_public_view(self) -> JSONObject:
        public = asdict(self)
        del public["unmetered"]
        public["format"] = "foundry-v2-episode/1"
        public["tool_specs"] = list(public["tool_specs"])
        public["turns"] = list(public["turns"])
        _archive_raw_text(public, "final_text")
        for turn in public["turns"]:
            _archive_raw_text(turn, "raw_text")
            turn["calls"] = list(turn["calls"])
            for call in turn["calls"]:
                if call["raw_arguments"] is None:
                    del call["raw_arguments"]
                _archive_raw_text(call, "raw_arguments")
        if self.axes is not None:
            public["axes"].update(passed=self.axes.passed, reasons=list(self.axes.reasons))
        return cast(JSONObject, public)

def _archive_raw_text(fields: dict[str, Any], name: str) -> None:
    # JSON decoders combine escaped surrogate pairs. Preserve the original code units alongside the text.
    if (raw := fields.get(name)) is not None and not is_json_value(raw):
        fields[f"{name}_surrogate_utf8"] = raw.encode(errors="surrogatepass").hex()

def restore_raw_text(fields: Mapping[str, Any], name: str) -> str | None:
    encoded = fields.get(f"{name}_surrogate_utf8")
    return bytes.fromhex(encoded).decode(errors="surrogatepass") if encoded is not None else cast(str | None, fields.get(name))

def _episode_json(public: JSONObject, *, canonical: bool = False) -> bytes:
    separators = (",", ":") if canonical else None
    try:
        return json.dumps(public, ensure_ascii=False, sort_keys=canonical, separators=separators, allow_nan=False).encode()
    except UnicodeEncodeError:
        return json.dumps(public, ensure_ascii=True, sort_keys=canonical, separators=separators, allow_nan=False).encode()

def append_episode_jsonl(path: Path, record: EpisodeRecord) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(_episode_json(record.to_public_view()).decode() + "\n")
