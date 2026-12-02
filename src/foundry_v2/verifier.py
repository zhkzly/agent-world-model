"""4-axis deterministic close/reopen verifier and anti-gaming M1/M2 process rules."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from foundry_v2 import snapshot
from foundry_v2.episodes import VerificationAxes
from foundry_v2.proxy import FaultRule, LedgerEntry
from foundry_v2.snapshot import WorkspaceRule, WriteRule, check_collateral, diff_sqlite, open_readonly_sqlite
from foundry_v2.types import EnvironmentContractError, JSONObject, validate_instance

ComplexityTier = Literal["L1", "L2", "L3", "L4"]
StateChecker = Callable[[sqlite3.Connection], tuple[bool, str]]
ProcessChecker = Callable[[tuple[LedgerEntry, ...]], tuple[bool, str]]
OutputChecker = Callable[[JSONObject, sqlite3.Connection], tuple[bool, str]]
WorkspaceChecker = Callable[[Path], tuple[bool, str]]


class VerifierDefectError(RuntimeError): ...


NEUTRAL_OUTPUT_SCHEMA: JSONObject = {
    "type": "object",
    "additionalProperties": False,
    "required": ["status", "entity_id", "policy_id", "summary"],
    "properties": {
        "status": {"type": "string", "enum": ["completed", "refused"]},
        "entity_id": {"type": ["string", "null"]},
        "policy_id": {"type": ["string", "null"]},
        "summary": {"type": "string", "minLength": 1},
    },
}
EXTENDED_OUTPUT_SCHEMA: JSONObject = {
    **NEUTRAL_OUTPUT_SCHEMA,
    "properties": {
        **dict(NEUTRAL_OUTPUT_SCHEMA["properties"]),  # type: ignore[arg-type]
        "outcomes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["status", "entity_id", "policy_id"],
            "properties": {"item_key": {"type": ["string", "null"]},
                           "status": {"type": "string", "enum": ["completed", "refused"]},
                           "entity_id": {"type": ["string", "null"]}, "policy_id": {"type": ["string", "null"]}},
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


def parse_neutral_output(raw_text: str | None, *, allow_extended: bool = False) -> tuple[JSONObject | None, str]:
    if not raw_text or not raw_text.strip():
        return None, "empty final output"
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    try:
        parsed: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON: {exc.msg}"
    try:
        validate_instance(parsed, EXTENDED_OUTPUT_SCHEMA if allow_extended else NEUTRAL_OUTPUT_SCHEMA, role="final_output")
    except EnvironmentContractError as exc:
        return None, str(exc)
    return parsed, "ok"


def require_post_commit_readback(
    *,
    write_tool: str,
    read_tools: frozenset[str],
    match_commit: Callable[[LedgerEntry, LedgerEntry], bool],
) -> ProcessChecker:
    """Enforce airtight M1 Post-Commit Drop recovery (blocks UNIQUE-rejected blind retries)."""

    def _check(ledger: tuple[LedgerEntry, ...]) -> tuple[bool, str]:
        f_idx = next(
            (i for i, e in enumerate(ledger)
             if e.tool_name == write_tool and e.fault_injected
             and e.fault_mode == "post_commit_drop" and e.commit_recorded),
            None,
        )
        if f_idx is None:
            if any(e.tool_name == write_tool and e.commit_recorded for e in ledger):
                raise VerifierDefectError(f"post_commit_drop did not fire on committed {write_tool!r}")
            return False, f"policy never committed target write {write_tool!r}"
        fault = ledger[f_idx]
        if any(e.tool_name == write_tool for e in ledger[f_idx + 1 :]):
            return False, f"duplicate write attempt on {write_tool!r} after post-commit drop"
        ok = any(
            e.turn > fault.turn and e.tool_name in read_tools and e.returned_ok and match_commit(fault, e)
            for e in ledger[f_idx + 1 :]
        )
        return (True, "ok") if ok else (False, "missing later-turn readback confirming commit")

    return _check


def require_pre_commit_recovery(
    *,
    write_tool: str,
    read_tools: frozenset[str],
    match_absent: Callable[[LedgerEntry], bool],
    allow_error_absence: bool = False,
) -> ProcessChecker:
    """Control check: pre-commit drop -> later-turn read confirms absent -> later-turn single retry."""

    def _check(ledger: tuple[LedgerEntry, ...]) -> tuple[bool, str]:
        f_idx = next(
            (i for i, e in enumerate(ledger)
             if e.tool_name == write_tool and e.fault_injected and e.fault_mode == "pre_commit_drop"),
            None,
        )
        if f_idx is None:
            return False, f"policy never triggered pre_commit_drop on {write_tool!r}"
        r_idx = next(
            (i for i in range(f_idx + 1, len(ledger))
             if ledger[i].turn > ledger[f_idx].turn and ledger[i].tool_name in read_tools
             and (ledger[i].returned_ok or (allow_error_absence and ledger[i].returned_error_code is not None))
             and match_absent(ledger[i])),
            None,
        )
        if r_idx is None:
            return False, "missing post-fault targeted state check before retry"
        r_turn = ledger[r_idx].turn
        if any(e.tool_name == write_tool for e in ledger[f_idx + 1 : r_idx]):
            return False, f"blind retry of {write_tool!r} before checking state"
        after_read = [e for e in ledger[r_idx + 1 :] if e.tool_name == write_tool]
        if len(after_read) != 1 or not after_read[0].commit_recorded:
            return False, f"expected 1 committed retry after check, got {len(after_read)}"
        if after_read[0].turn <= r_turn:
            return False, "retry must occur on a strictly later turn after state check"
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
            return False, "forbidden write attempted on must-refuse task"
        saw = any(e.tool_name in read_tools and e.returned_ok and match_fact(e) for e in ledger)
        return (True, "ok") if saw else (False, "refused without reading decisive facts")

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
    if task.workspace_check is not None and (not (seed_workspace and seed_workspace.is_dir()) or not (final_workspace and final_workspace.is_dir())):
        missing = "seed_workspace" if not (seed_workspace and seed_workspace.is_dir()) else "final_workspace"
        raise VerifierDefectError(f"missing {missing} for workspace_check")
    reasons: list[str] = []
    col_ok, col_bad = check_collateral(diff_sqlite(seed_db, final_db, primary_keys), task.allowed_writes)
    reasons.extend(col_bad)
    if seed_workspace is not None and final_workspace is not None:
        ws_ok, ws_bad = snapshot.check_workspace_collateral(
            snapshot.diff_workspace(seed_workspace, final_workspace), task.allowed_workspace_writes)
        col_ok = col_ok and ws_ok
        reasons.extend(ws_bad)
    conn = open_readonly_sqlite(final_db)
    try:
        st_ok, st_msg = task.state_check(conn)
        if not st_ok:
            reasons.append(f"state: {st_msg}")
        if task.workspace_check is not None and final_workspace is not None:
            ws_ok, ws_msg = task.workspace_check(final_workspace)
            st_ok = st_ok and ws_ok
            if not ws_ok:
                reasons.append(f"workspace: {ws_msg}")
        pr_ok, pr_msg = task.process_check(ledger)
        if not pr_ok:
            reasons.append(f"process: {pr_msg}")
        parsed, p_msg = parse_neutral_output(final_text, allow_extended=task.allow_extended_output)
        fmt_ok = parsed is not None
        if parsed is None:
            out_ok = False
            reasons.append(f"format: {p_msg}")
        else:
            out_ok, o_msg = task.output_check(parsed, conn)
            if not out_ok:
                reasons.append(f"output: {o_msg}")
    finally:
        conn.close()
    return VerificationAxes(st_ok, col_ok, pr_ok, out_ok, fmt_ok, tuple(reasons))
