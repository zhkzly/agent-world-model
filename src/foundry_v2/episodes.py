"""Flat EpisodeRecord contract with typed FailureCodes, 1.0/0.0/null attribution, and non-leaking view."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, Final, Literal, cast

from foundry_v2.proxy import LedgerEntry
from foundry_v2.types import JSONObject, JSONValue, ToolObservation, ToolSpec, canonical_json_bytes, is_json_value

TRIAL_SCHEMA_VERSION: Final = "foundry-trial/1"

DefectOwner = Literal["provider", "infrastructure", "environment", "proxy", "verifier", "adapter"]
RewardDisposition = Literal["verified_success", "verified_failure", "abstain"]
FailureCode = Literal[
    "empty_final_output",
    "invalid_json_output",
    "invalid_output_schema",
    "tool_parse_error",
    "collateral_sql_mutation",
    "collateral_workspace_mutation",
    "state_assertion_failed",
    "unexpected_inserted_row",
    "workspace_assertion_failed",
    "missing_target_commit",
    "duplicate_write_after_drop",
    "missing_post_commit_readback",
    "missing_pre_commit_trigger",
    "missing_pre_commit_check",
    "blind_retry_after_drop",
    "wrong_retry_count",
    "retry_same_turn",
    "changed_retry_operands",
    "forbidden_write_attempted",
    "forbidden_write_on_refusal",
    "refused_without_decisive_read",
    "wrong_write_counts",
    "unexpected_write_order",
    "dependent_write_same_turn",
    "missing_prior_read",
    "missing_decisive_facts",
    "unexpected_refusal",
    "output_entity_unresolved",
    "output_mismatch",
    "summary_facts_mismatch",
    "outcomes_mismatch",
    "state_check_failed",
    "process_check_failed",
    "output_check_failed",
]


class CodedReason(str):
    """A str carrying a typed FailureCode so 2-tuple (bool, str) checkers remain 100% compatible."""

    __slots__ = ("code",)
    code: FailureCode

    def __new__(cls, code: FailureCode, message: str) -> CodedReason:
        obj = super().__new__(cls, message)
        obj.code = code
        return obj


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
    failure_codes: tuple[FailureCode, ...] = ()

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
    ledger: tuple[LedgerEntry, ...] = ()

    def __post_init__(self) -> None:
        if self.disposition == "verified_success" and self.reward != 1.0:
            raise ValueError("verified_success must carry reward=1.0")
        if self.disposition == "verified_failure" and self.reward != 0.0:
            raise ValueError("verified_failure must carry reward=0.0")
        if self.disposition == "abstain" and (self.reward is not None or self.defect_owner is None):
            raise ValueError("abstain must carry reward=None and defect_owner")

    @property
    def reward_valid(self) -> bool:
        return self.disposition != "abstain"

    @property
    def episode_id(self) -> str:
        return hashlib.sha256(episode_json(self.to_public_view(), canonical=True)).hexdigest()

    def to_public_view(self) -> JSONObject:
        public = asdict(self)
        del public["unmetered"]
        del public["ledger"]
        public["schema_version"] = TRIAL_SCHEMA_VERSION
        public["reward_valid"] = self.reward_valid
        public["tool_specs"] = list(public["tool_specs"])
        public["turns"] = list(public["turns"])
        archive_raw_text(public, "final_text")
        for turn in public["turns"]:
            archive_raw_text(turn, "raw_text")
            turn["calls"] = list(turn["calls"])
            for call in turn["calls"]:
                if call["raw_arguments"] is None:
                    del call["raw_arguments"]
                archive_raw_text(call, "raw_arguments")
        if self.axes is not None:
            public["axes"].update(
                passed=self.axes.passed,
                reasons=list(self.axes.reasons),
                failure_codes=list(self.axes.failure_codes),
            )
        return cast(JSONObject, public)


def archive_raw_text(fields: dict[str, Any], name: str) -> None:
    """Preserve lone UTF-16 surrogate code units alongside JSON-decoded text."""
    if (raw := fields.get(name)) is not None and not is_json_value(raw):
        fields[f"{name}_surrogate_utf8"] = raw.encode(errors="surrogatepass").hex()


def restore_raw_text(fields: Mapping[str, Any], name: str) -> str | None:
    encoded = fields.get(f"{name}_surrogate_utf8")
    return bytes.fromhex(encoded).decode(errors="surrogatepass") if encoded is not None else cast(str | None, fields.get(name))


def episode_json(public: Mapping[str, Any], *, canonical: bool = False) -> bytes:
    separators = (",", ":") if canonical else None
    try:
        return json.dumps(public, ensure_ascii=False, sort_keys=canonical, separators=separators, allow_nan=False).encode()
    except UnicodeEncodeError:
        return json.dumps(public, ensure_ascii=True, sort_keys=canonical, separators=separators, allow_nan=False).encode()


def episode_to_messages(episode: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Render tokenizer-neutral OpenAI chat messages from a recorded episode or trial."""
    context = canonical_json_bytes(episode["reset_observation"]).decode()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": episode["system_prompt"]},
        {"role": "user", "content": f"{episode['instruction']}\n\nInitial context: {context}"},
    ]
    max_turns = episode.get("policy", {}).get("max_turns")
    for index, turn in enumerate(episode["turns"], 1):
        if calls := turn["calls"]:
            raw_text = restore_raw_text(turn, "raw_text")
            tool_calls = []
            for call in calls:
                raw_args = restore_raw_text(call, "raw_arguments")
                arg_text = raw_args if raw_args is not None else json.dumps(call["arguments"], ensure_ascii=False, sort_keys=True)
                tool_calls.append({
                    "id": call["call_id"],
                    "type": "function",
                    "function": {"name": call["tool_name"], "arguments": arg_text},
                })
            messages.append({"role": "assistant", "content": raw_text or "", "tool_calls": tool_calls})
            if index != max_turns:
                messages.extend(
                    {"role": "tool", "tool_call_id": call["call_id"], "content": canonical_json_bytes(call["observation"]).decode()}
                    for call in calls
                )
    final_text = restore_raw_text(episode, "final_text")
    if final_text is not None:
        messages.append({"role": "assistant", "content": final_text})
    return messages
