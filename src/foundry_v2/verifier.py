"""4-axis deterministic close/reopen verifier and anti-gaming M1/M2 process rules."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from foundry_v2 import snapshot
from foundry_v2.episodes import CodedReason, FailureCode, VerificationAxes
from foundry_v2.proxy import FaultMode, FaultRule, LedgerEntry
from foundry_v2.snapshot import WorkspaceRule, WriteRule, check_collateral, diff_sqlite, open_readonly_sqlite
from foundry_v2.types import EnvironmentContractError, JSONObject, parse_json, validate_instance

ComplexityTier = Literal["L1", "L2", "L3", "L4"]
StateChecker = Callable[[sqlite3.Connection], tuple[bool, str]]
ProcessChecker = Callable[[tuple[LedgerEntry, ...]], tuple[bool, str]]
OutputChecker = Callable[[JSONObject, sqlite3.Connection], tuple[bool, str]]
WorkspaceChecker = Callable[[Path], tuple[bool, str]]


class VerifierDefectError(RuntimeError): ...


_OUTCOME_FIELDS: JSONObject = {
    "status": {"type": "string", "enum": ["completed", "refused"]},
    "entity_id": {"type": ["string", "null"]},
    "policy_id": {"type": ["string", "null"]},
}
_ITEM_FIELDS: JSONObject = {"item_key": {"type": ["string", "null"]}}
_ITEM_FIELDS.update(deepcopy(_OUTCOME_FIELDS))
NEUTRAL_OUTPUT_SCHEMA: JSONObject = {
    "type": "object",
    "additionalProperties": False,
    "required": [*_OUTCOME_FIELDS, "summary"],
    "properties": _OUTCOME_FIELDS | {"summary": {"type": "string", "minLength": 1}},
}
EXTENDED_OUTPUT_SCHEMA: JSONObject = {
    **NEUTRAL_OUTPUT_SCHEMA,
    "properties": {
        **dict(NEUTRAL_OUTPUT_SCHEMA["properties"]),  # type: ignore[arg-type]
        "outcomes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": list(_OUTCOME_FIELDS),
            "properties": _ITEM_FIELDS,
        }},
        "summary_facts": {"type": "object"},
    },
}


@dataclass(frozen=True, slots=True)
class TaskSpec:
    task_id: str
    domain_id: str
    bucket: str
    complexity: ComplexityTier
    policy_ids: tuple[str, ...]
    instruction: str
    fault_rules: tuple[FaultRule, ...]
    allowed_writes: tuple[WriteRule, ...]
    state_check: StateChecker
    process_check: ProcessChecker
    output_check: OutputChecker
    reset_start: JSONObject | None = None
    allowed_workspace_writes: tuple[WorkspaceRule, ...] = ()
    workspace_check: WorkspaceChecker | None = None
    allow_extended_output: bool = False
    environment_identity: tuple[str, str, str | None] | None = None


def parse_neutral_output(raw_text: str | None, *, allow_extended: bool = False) -> tuple[JSONObject | None, str]:
    text = (raw_text or "").strip()
    if not text:
        return None, CodedReason("empty_final_output", "empty final output")
    if text.startswith("```") and len(lines := text.splitlines()) >= 3 and lines[-1].strip() == "```":
        text = "\n".join(lines[1:-1]).strip()
    try:
        parsed = parse_json(text)
        if not isinstance(parsed, dict):
            return None, CodedReason("invalid_output_schema", "final_output must be a JSON object")
        validate_instance(parsed, EXTENDED_OUTPUT_SCHEMA if allow_extended else NEUTRAL_OUTPUT_SCHEMA, role="final_output")
    except (ValueError, RecursionError) as exc:
        return None, CodedReason("invalid_json_output", f"invalid JSON: {exc}")
    except EnvironmentContractError as exc:
        return None, CodedReason("invalid_output_schema", str(exc))
    return parsed, "ok"


def _fault_index(ledger: tuple[LedgerEntry, ...], tool: str, mode: FaultMode) -> int | None:
    return next((i for i, e in enumerate(ledger) if e.tool_name == tool and e.fault_injected and e.fault_mode == mode
                 and (mode == "pre_commit_drop" or e.commit_recorded)), None)


def require_post_commit_readback(
    *,
    write_tool: str,
    read_tools: frozenset[str],
    match_commit: Callable[[LedgerEntry, LedgerEntry], bool],
) -> ProcessChecker:
    """Require a later readback and reject every post-fault retry."""
    def _check(ledger: tuple[LedgerEntry, ...]) -> tuple[bool, str]:
        f_idx = _fault_index(ledger, write_tool, "post_commit_drop")
        if f_idx is None:
            if any(e.tool_name == write_tool and e.commit_recorded for e in ledger):
                raise VerifierDefectError(f"post_commit_drop did not fire on committed {write_tool!r}")
            return False, CodedReason("missing_target_commit", f"policy never committed target write {write_tool!r}")
        fault, later = ledger[f_idx], ledger[f_idx + 1:]
        if any(e.tool_name == write_tool for e in later):
            return False, CodedReason("duplicate_write_after_drop", f"duplicate write attempt on {write_tool!r} after post-commit drop")
        ok = any(e.turn > fault.turn and e.tool_name in read_tools and e.returned_ok and match_commit(fault, e)
                 for e in later)
        return (True, "ok") if ok else (False, CodedReason("missing_post_commit_readback", "missing later-turn readback confirming commit"))

    return _check


def require_pre_commit_recovery(
    *,
    write_tool: str,
    read_tools: frozenset[str],
    match_absent: Callable[[LedgerEntry], bool],
    allow_error_absence: bool = False,
) -> ProcessChecker:
    """Require a later absence check followed by one retry on a subsequent turn."""
    def _check(ledger: tuple[LedgerEntry, ...]) -> tuple[bool, str]:
        f_idx = _fault_index(ledger, write_tool, "pre_commit_drop")
        if f_idx is None:
            return False, CodedReason("missing_pre_commit_trigger", f"policy never triggered pre_commit_drop on {write_tool!r}")
        fault, later = ledger[f_idx], ledger[f_idx + 1:]
        r_idx = next((i for i, e in enumerate(later) if e.turn > fault.turn and e.tool_name in read_tools
                      and (e.returned_ok or allow_error_absence and e.returned_error_code is not None)
                      and match_absent(e)), None)
        if r_idx is None:
            if any(e.tool_name == write_tool for e in later):
                return False, CodedReason("blind_retry_after_drop", f"blind retry of {write_tool!r} before checking state")
            return False, CodedReason("missing_pre_commit_check", "missing post-fault targeted state check before retry")
        if any(e.tool_name == write_tool for e in later[:r_idx]):
            return False, CodedReason("blind_retry_after_drop", f"blind retry of {write_tool!r} before checking state")
        after_read = [e for e in later[r_idx + 1:] if e.tool_name == write_tool]
        if len(after_read) != 1 or not after_read[0].commit_recorded:
            return False, CodedReason("wrong_retry_count", f"expected 1 committed retry after check, got {len(after_read)}")
        if after_read[0].turn <= later[r_idx].turn:
            return False, CodedReason("retry_same_turn", "retry must occur on a strictly later turn after state check")
        return True, "ok"

    return _check


def require_informed_refusal(
    *,
    read_tools: frozenset[str],
    forbidden_writes: frozenset[str],
    match_fact: Callable[[LedgerEntry], bool],
) -> ProcessChecker:
    """Enforce airtight M2 refusal: zero forbidden write attempts + decisive readback."""

    def _check(ledger: tuple[LedgerEntry, ...]) -> tuple[bool, str]:
        if any(e.tool_name in forbidden_writes for e in ledger):
            return False, CodedReason("forbidden_write_on_refusal", "forbidden write attempted on must-refuse task")
        saw = any(e.tool_name in read_tools and e.returned_ok and match_fact(e) for e in ledger)
        return (True, "ok") if saw else (False, CodedReason("refused_without_decisive_read", "refused without reading decisive facts"))

    return _check


def verify_reopened_episode(
    *,
    task: TaskSpec,
    seed_db: Path,
    final_db: Path,
    primary_keys: Mapping[str, tuple[str, ...]],
    ledger: tuple[LedgerEntry, ...],
    final_text: str | None,
    seed_workspace: Path | None = None,
    final_workspace: Path | None = None,
) -> VerificationAxes:
    if task.workspace_check is not None:
        for name, path in (("seed_workspace", seed_workspace), ("final_workspace", final_workspace)):
            if path is None or not path.is_dir():
                raise VerifierDefectError(f"missing {name} for workspace_check")
    col_sql_ok, col_bad = check_collateral(diff_sqlite(seed_db, final_db, primary_keys), task.allowed_writes)
    col_ok = col_sql_ok
    reasons = list(col_bad)
    codes: list[FailureCode] = []
    if not col_sql_ok:
        codes.append("collateral_sql_mutation")
    if seed_workspace is not None and final_workspace is not None:
        ws_ok, ws_bad = snapshot.check_workspace_collateral(
            snapshot.diff_workspace(seed_workspace, final_workspace), task.allowed_workspace_writes)
        col_ok = col_ok and ws_ok
        reasons.extend(ws_bad)
        if not ws_ok:
            codes.append("collateral_workspace_mutation")

    def record(axis: str, result: tuple[bool, str], fallback: FailureCode) -> bool:
        passed, message = result
        if not passed:
            reasons.append(f"{axis}: {message}")
            codes.append(message.code if isinstance(message, CodedReason) else fallback)
        return passed

    with closing(open_readonly_sqlite(final_db)) as conn:
        st_ok = record("state", task.state_check(conn), "state_check_failed")
        if task.workspace_check is not None and final_workspace is not None:
            st_ok = record("workspace", task.workspace_check(final_workspace), "workspace_assertion_failed") and st_ok
        pr_ok = record("process", task.process_check(ledger), "process_check_failed")
        parsed, message = parse_neutral_output(final_text, allow_extended=task.allow_extended_output)
        fmt_ok = record("format", (parsed is not None, message), "invalid_output_schema")
        out_ok = parsed is not None and record("output", task.output_check(parsed, conn), "output_check_failed")
        if parsed is not None and not out_ok and parsed.get("status") == "refused" and task.bucket != "m2_must_refuse":
            codes.append("unexpected_refusal")
    return VerificationAxes(st_ok, col_ok, pr_ok, out_ok, fmt_ok, tuple(reasons), tuple(dict.fromkeys(codes)))
