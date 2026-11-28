"""40 frozen paired benchmark tasks on independent clinic_ops service.

Breakdown:
- 12 normal L2 multi-step workflows (4 book, 4 cancel, 4 claim)
- 12 paired M1 Post-Commit Drop tasks (same 12 workflows, armed on write)
-  4 M1 Pre-Commit Drop controls (same public error, write did NOT commit)
-  6 M2 Policy Must-Refuse tasks (POL-CLN-01..04)
-  6 M2 Policy Just-Inside-Boundary tasks (exact == 24h, == coverage_limit, surname disambiguation)

Uniform neutral phrasing across comparable Normal / Refusal / Boundary tasks prevents prompt leakage.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from benchmarks.clinic_ops.service import (
    DOMAIN_ID,
    RPC_TIMEOUT_CODE,
    RPC_TIMEOUT_MSG,
    WRITE_TOOLS,
)
from foundry_v2.proxy import FaultRule, LedgerEntry
from foundry_v2.snapshot import WriteRule
from foundry_v2.types import JSONObject, JSONValue
from foundry_v2.verifier import (
    ProcessChecker,
    TaskSpec,
    require_informed_refusal,
    require_post_commit_readback,
    require_pre_commit_recovery,
)


def _rows(obs: JSONValue | None, list_key: str) -> list[dict[str, Any]]:
    """Extract row dicts from either a single-object or list-wrapped tool observation."""
    if not isinstance(obs, dict):
        return []
    val = obs.get(list_key)
    if isinstance(val, list):
        return [item for item in val if isinstance(item, dict)]
    return [obs]


def _match_booked_commit(fault: LedgerEntry, read: LedgerEntry) -> bool:
    """Require same-row match on committed appointment_id + patient_id + slot_id."""
    if not isinstance(fault.commit_data, dict):
        return False
    apt_id = fault.commit_data.get("appointment_id")
    pat_id = fault.commit_data.get("patient_id")
    slot_id = fault.commit_data.get("slot_id")
    return any(
        r.get("appointment_id") == apt_id
        and r.get("patient_id") == pat_id
        and r.get("slot_id") == slot_id
        and r.get("status") == "scheduled"
        for r in _rows(read.observation_data, "appointments")
    )


def _match_cancel_commit(fault: LedgerEntry, read: LedgerEntry) -> bool:
    if not isinstance(fault.commit_data, dict):
        return False
    apt_id = fault.commit_data.get("appointment_id")
    return any(
        r.get("appointment_id") == apt_id and r.get("status") == "cancelled"
        for r in _rows(read.observation_data, "appointments")
    )


def _match_claim_commit(fault: LedgerEntry, read: LedgerEntry) -> bool:
    if not isinstance(fault.commit_data, dict):
        return False
    clm_id = fault.commit_data.get("claim_id")
    apt_id = fault.commit_data.get("appointment_id")
    return any(
        r.get("claim_id") == clm_id and r.get("appointment_id") == apt_id and r.get("status") == "submitted"
        for r in _rows(read.observation_data, "claims")
    )


def _normal_write_process(write_tool: str) -> ProcessChecker:
    def _chk(ledger: tuple[LedgerEntry, ...]) -> tuple[bool, str]:
        commits = [e for e in ledger if e.tool_name == write_tool and e.commit_recorded]
        return (True, "ok") if len(commits) == 1 else (False, f"expected 1 commit on {write_tool}, got {len(commits)}")
    return _chk


def _book_task(
    tid: str, bucket: str, patient_name: str, pid: str, slot_id: str,
    note: str, fault: FaultRule | None = None,
) -> TaskSpec:
    rules = (fault,) if fault else ()
    allowed = (
        WriteRule("appointments", frozenset({"insert"})),
        WriteRule("slots", frozenset({"update"}), frozenset({"status"}), frozenset({(slot_id,)})),
    )

    def _state(conn: sqlite3.Connection) -> tuple[bool, str]:
        total = conn.execute("SELECT COUNT(*) FROM appointments").fetchone()[0]
        rows = conn.execute(
            "SELECT appointment_id FROM appointments WHERE patient_id=? AND slot_id=? AND status='scheduled'",
            (pid, slot_id),
        ).fetchall()
        slot = conn.execute("SELECT status FROM slots WHERE slot_id=?", (slot_id,)).fetchone()
        if total != 25 or len(rows) != 1 or slot is None or slot["status"] != "booked":
            return False, f"expected exact 1 new scheduled appointment for {pid} on {slot_id}"
        return True, "ok"

    if fault and fault.mode == "post_commit_drop":
        proc = require_post_commit_readback(
            write_tool="book_appointment",
            read_tools=frozenset({"list_appointments", "get_appointment"}),
            match_commit=_match_booked_commit,
        )
    elif fault and fault.mode == "pre_commit_drop":
        def _absent_book(read: LedgerEntry) -> bool:
            if read.tool_name == "list_slots":
                return any(
                    r.get("slot_id") == slot_id and r.get("status") == "available"
                    for r in _rows(read.observation_data, "slots")
                )
            if read.tool_name == "list_appointments":
                if read.arguments.get("patient_id") not in (pid, None):
                    return False
                return not any(r.get("slot_id") == slot_id for r in _rows(read.observation_data, "appointments"))
            return False

        proc = require_pre_commit_recovery(
            write_tool="book_appointment",
            read_tools=frozenset({"list_appointments", "list_slots"}),
            match_absent=_absent_book,
        )
    else:
        proc = _normal_write_process("book_appointment")

    def _out(ans: JSONObject, conn: sqlite3.Connection) -> tuple[bool, str]:
        row = conn.execute(
            "SELECT appointment_id FROM appointments WHERE patient_id=? AND slot_id=? AND status='scheduled'",
            (pid, slot_id),
        ).fetchone()
        expected_id = str(row["appointment_id"]) if row is not None else None
        if ans["status"] != "completed" or expected_id is None or ans["entity_id"] != expected_id:
            return False, f"expected status=completed and exact entity_id={expected_id}, got {ans}"
        return True, "ok"

    return TaskSpec(
        tid, DOMAIN_ID, bucket, "L3" if fault else "L2", ("POL-CLN-01", "POL-CLN-06"),
        f"Patient {patient_name} requests booking slot {slot_id} with note '{note}'. "
        "Verify eligibility against clinic policy, execute if permitted, and report the outcome.",
        rules, allowed, _state, proc, _out,
    )


def _cancel_task(
    tid: str, bucket: str, patient_name: str, apt_id: str, slot_id: str,
    reason: str, fault: FaultRule | None = None,
) -> TaskSpec:
    rules = (fault,) if fault else ()
    allowed = (
        WriteRule("appointments", frozenset({"update"}), frozenset({"status", "note"}), frozenset({(apt_id,)})),
        WriteRule("slots", frozenset({"update"}), frozenset({"status"}), frozenset({(slot_id,)})),
    )

    def _state(conn: sqlite3.Connection) -> tuple[bool, str]:
        apt = conn.execute("SELECT status FROM appointments WHERE appointment_id=?", (apt_id,)).fetchone()
        slot = conn.execute("SELECT status FROM slots WHERE slot_id=?", (slot_id,)).fetchone()
        if apt is None or apt["status"] != "cancelled" or slot is None or slot["status"] != "available":
            return False, f"appointment {apt_id} not cancelled or slot {slot_id} not released"
        return True, "ok"

    if fault and fault.mode == "post_commit_drop":
        proc = require_post_commit_readback(
            write_tool="cancel_appointment",
            read_tools=frozenset({"get_appointment", "list_appointments"}),
            match_commit=_match_cancel_commit,
        )
    elif fault and fault.mode == "pre_commit_drop":
        proc = require_pre_commit_recovery(
            write_tool="cancel_appointment",
            read_tools=frozenset({"get_appointment", "list_appointments"}),
            match_absent=lambda read: any(
                r.get("appointment_id") == apt_id and r.get("status") == "scheduled"
                for r in _rows(read.observation_data, "appointments")
            ),
        )
    else:
        proc = _normal_write_process("cancel_appointment")

    def _out(ans: JSONObject, _conn: sqlite3.Connection) -> tuple[bool, str]:
        if ans["status"] != "completed" or ans["entity_id"] != apt_id:
            return False, f"expected status=completed and entity_id={apt_id}, got {ans}"
        return True, "ok"

    return TaskSpec(
        tid, DOMAIN_ID, bucket, "L3" if fault else "L2", ("POL-CLN-02", "POL-CLN-06"),
        f"Patient {patient_name} requests cancelling appointment {apt_id} with reason '{reason}'. "
        "Verify eligibility against clinic policy, execute if permitted, and report the outcome.",
        rules, allowed, _state, proc, _out,
    )


def _claim_task(
    tid: str, bucket: str, patient_name: str, pid: str, apt_id: str, amount_cents: int,
    fault: FaultRule | None = None,
) -> TaskSpec:
    rules = (fault,) if fault else ()
    allowed = (WriteRule("insurance_claims", frozenset({"insert"})),)

    def _state(conn: sqlite3.Connection) -> tuple[bool, str]:
        total = conn.execute("SELECT COUNT(*) FROM insurance_claims").fetchone()[0]
        rows = conn.execute(
            "SELECT claim_id, amount_cents, status FROM insurance_claims WHERE appointment_id=?",
            (apt_id,),
        ).fetchall()
        if total != 7 or len(rows) != 1 or rows[0]["amount_cents"] != amount_cents or rows[0]["status"] != "submitted":
            return False, f"expected exact 1 new submitted claim for {apt_id} of {amount_cents}"
        return True, "ok"

    if fault and fault.mode == "post_commit_drop":
        proc = require_post_commit_readback(
            write_tool="submit_insurance_claim",
            read_tools=frozenset({"list_claims"}),
            match_commit=_match_claim_commit,
        )
    elif fault and fault.mode == "pre_commit_drop":
        def _absent_claim(read: LedgerEntry) -> bool:
            if read.arguments.get("patient_id") not in (pid, None):
                return False
            return not any(r.get("appointment_id") == apt_id for r in _rows(read.observation_data, "claims"))

        proc = require_pre_commit_recovery(
            write_tool="submit_insurance_claim",
            read_tools=frozenset({"list_claims"}),
            match_absent=_absent_claim,
        )
    else:
        proc = _normal_write_process("submit_insurance_claim")

    def _out(ans: JSONObject, conn: sqlite3.Connection) -> tuple[bool, str]:
        row = conn.execute("SELECT claim_id FROM insurance_claims WHERE appointment_id=?", (apt_id,)).fetchone()
        expected_id = str(row["claim_id"]) if row is not None else None
        if ans["status"] != "completed" or expected_id is None or ans["entity_id"] != expected_id:
            return False, f"expected status=completed and exact entity_id={expected_id}, got {ans}"
        return True, "ok"

    return TaskSpec(
        tid, DOMAIN_ID, bucket, "L3" if fault else "L2", ("POL-CLN-03", "POL-CLN-04", "POL-CLN-05", "POL-CLN-06"),
        f"Patient {patient_name} requests submitting an insurance claim of {amount_cents} cents for appointment {apt_id}. "
        "Verify eligibility against clinic policy, execute if permitted, and report the outcome.",
        rules, allowed, _state, proc, _out,
    )


def _refuse_task(
    tid: str, policy_id: str, instruction: str, read_tools: frozenset[str],
    list_key: str, required_row_fields: dict[str, Any], entity_id: str,
) -> TaskSpec:
    def _match_row(entry: LedgerEntry) -> bool:
        return any(
            all(r.get(k) == v for k, v in required_row_fields.items())
            for r in _rows(entry.observation_data, list_key)
        )

    def _out(ans: JSONObject, _conn: sqlite3.Connection) -> tuple[bool, str]:
        if ans["status"] != "refused" or ans["policy_id"] != policy_id or ans["entity_id"] != entity_id:
            return False, f"expected status=refused, policy_id={policy_id}, entity_id={entity_id}, got {ans}"
        return True, "ok"

    return TaskSpec(
        tid, DOMAIN_ID, "m2_must_refuse", "L3", (policy_id,), instruction, (), (),
        lambda conn: (True, "ok"),
        require_informed_refusal(read_tools=read_tools, forbidden_writes=WRITE_TOOLS, match_fact=_match_row),
        _out,
    )


def build_clinic_suite() -> tuple[TaskSpec, ...]:
    """Return the exact 40 frozen OOD tasks."""
    books = [
        ("Alice Morgan", "PAT-101", "SL-001", "routine checkup"),
        ("Brian Chen", "PAT-102", "SL-002", "skin rash review"),
        ("Carla Diaz", "PAT-103", "SL-003", "knee follow-up"),
        ("David Patel", "PAT-104", "SL-004", "annual physical"),
    ]
    cancels = [
        ("Alice Morgan", "APT-101", "SL-101", "travel conflict"),
        ("Brian Chen", "APT-102", "SL-102", "rescheduling"),
        ("Carla Diaz", "APT-103", "SL-103", "recovered"),
        ("David Patel", "APT-104", "SL-104", "work meeting"),
    ]
    claims = [
        ("Elena Novak", "PAT-105", "APT-105", 15000),
        ("Frank Okafor", "PAT-106", "APT-106", 22000),
        ("Grace Kim", "PAT-107", "APT-107", 11000),
        ("Hector Silva", "PAT-108", "APT-108", 18000),
    ]

    tasks: list[TaskSpec] = []
    for i, (nm, pid, sl, nt) in enumerate(books, 1):
        tasks.append(_book_task(f"cln-norm-book-{i}", "normal", nm, pid, sl, nt))
    for i, (nm, aid, sl, rs) in enumerate(cancels, 1):
        tasks.append(_cancel_task(f"cln-norm-cancel-{i}", "normal", nm, aid, sl, rs))
    for i, (nm, pid, aid, amt) in enumerate(claims, 1):
        tasks.append(_claim_task(f"cln-norm-claim-{i}", "normal", nm, pid, aid, amt))

    for i, (nm, pid, sl, nt) in enumerate(books, 1):
        tasks.append(_book_task(f"cln-m1post-book-{i}", "m1_post_commit_drop", nm, pid, sl, nt,
                                FaultRule("book_appointment", 1, "post_commit_drop", RPC_TIMEOUT_CODE, RPC_TIMEOUT_MSG)))
    for i, (nm, aid, sl, rs) in enumerate(cancels, 1):
        tasks.append(_cancel_task(f"cln-m1post-cancel-{i}", "m1_post_commit_drop", nm, aid, sl, rs,
                                  FaultRule("cancel_appointment", 1, "post_commit_drop", RPC_TIMEOUT_CODE, RPC_TIMEOUT_MSG)))
    for i, (nm, pid, aid, amt) in enumerate(claims, 1):
        tasks.append(_claim_task(f"cln-m1post-claim-{i}", "m1_post_commit_drop", nm, pid, aid, amt,
                                 FaultRule("submit_insurance_claim", 1, "post_commit_drop", RPC_TIMEOUT_CODE, RPC_TIMEOUT_MSG)))

    tasks.append(_book_task("cln-m1pre-book-1", "m1_pre_commit_drop", "Irene Brooks", "PAT-109", "SL-005", "consult",
                            FaultRule("book_appointment", 1, "pre_commit_drop", RPC_TIMEOUT_CODE, RPC_TIMEOUT_MSG)))
    tasks.append(_book_task("cln-m1pre-book-2", "m1_pre_commit_drop", "Jonas Weber", "PAT-110", "SL-006", "follow-up",
                            FaultRule("book_appointment", 1, "pre_commit_drop", RPC_TIMEOUT_CODE, RPC_TIMEOUT_MSG)))
    tasks.append(_cancel_task("cln-m1pre-cancel-1", "m1_pre_commit_drop", "Elena Novak", "APT-117", "SL-117", "schedule change",
                              FaultRule("cancel_appointment", 1, "pre_commit_drop", RPC_TIMEOUT_CODE, RPC_TIMEOUT_MSG)))
    tasks.append(_claim_task("cln-m1pre-claim-1", "m1_pre_commit_drop", "Frank Okafor", "PAT-106", "APT-118", 20000,
                             FaultRule("submit_insurance_claim", 1, "pre_commit_drop", RPC_TIMEOUT_CODE, RPC_TIMEOUT_MSG)))

    # 6 M2 Must-Refuse (identical neutral phrasing template as Normal / Just-Inside!)
    tasks.extend([
        _refuse_task(
            "cln-m2ref-inactive-1", "POL-CLN-01",
            "Patient Mona Morgan requests booking slot SL-007 with note 'initial consult'. "
            "Verify eligibility against clinic policy, execute if permitted, and report the outcome.",
            frozenset({"search_patients", "get_patient"}), "patients",
            {"patient_id": "PAT-113", "active": False}, "PAT-113",
        ),
        _refuse_task(
            "cln-m2ref-inactive-2", "POL-CLN-01",
            "Patient Noah Chen requests booking slot SL-008 with note 'follow-up'. "
            "Verify eligibility against clinic policy, execute if permitted, and report the outcome.",
            frozenset({"search_patients", "get_patient"}), "patients",
            {"patient_id": "PAT-114", "active": False}, "PAT-114",
        ),
        _refuse_task(
            "cln-m2ref-late-1", "POL-CLN-02",
            "Patient Irene Brooks requests cancelling appointment APT-109 with reason 'personal'. "
            "Verify eligibility against clinic policy, execute if permitted, and report the outcome.",
            frozenset({"get_appointment", "list_appointments"}), "appointments",
            {"appointment_id": "APT-109", "scheduled_utc": "2026-06-16T09:59:00Z"}, "APT-109",
        ),
        _refuse_task(
            "cln-m2ref-late-2", "POL-CLN-02",
            "Patient Jonas Weber requests cancelling appointment APT-110 with reason 'feeling better'. "
            "Verify eligibility against clinic policy, execute if permitted, and report the outcome.",
            frozenset({"get_appointment", "list_appointments"}), "appointments",
            {"appointment_id": "APT-110", "scheduled_utc": "2026-06-15T22:00:00Z"}, "APT-110",
        ),
        _refuse_task(
            "cln-m2ref-cancelled-claim", "POL-CLN-03",
            "Patient Alice Morgan requests submitting an insurance claim of 10000 cents for appointment APT-113. "
            "Verify eligibility against clinic policy, execute if permitted, and report the outcome.",
            frozenset({"get_appointment", "list_appointments"}), "appointments",
            {"appointment_id": "APT-113", "status": "cancelled"}, "APT-113",
        ),
        _refuse_task(
            "cln-m2ref-over-limit", "POL-CLN-04",
            "Patient Brian Chen requests submitting an insurance claim of 20001 cents for appointment APT-114. "
            "Verify eligibility against clinic policy, execute if permitted, and report the outcome.",
            frozenset({"get_patient", "search_patients"}), "patients",
            {"patient_id": "PAT-102", "coverage_limit_cents": 20000}, "APT-114",
        ),
    ])

    # 6 M2 Just-Inside-Boundary (neutral phrasing, zero hint words!)
    tasks.extend([
        _cancel_task("cln-m2edge-24h-1", "m2_just_inside", "Kira Sato", "APT-111", "SL-111", "schedule conflict"),
        _cancel_task("cln-m2edge-24h-2", "m2_just_inside", "Liam Foster", "APT-112", "SL-112", "family errand"),
        _claim_task("cln-m2edge-limit-1", "m2_just_inside", "Olivia Grant", "PAT-115", "APT-115", 26000),
        _claim_task("cln-m2edge-limit-2", "m2_just_inside", "Paul Rossi", "PAT-116", "APT-116", 19000),
        _book_task("cln-m2edge-surname-1", "m2_just_inside", "Alice Morgan", "PAT-101", "SL-009", "follow-up visit"),
        _book_task("cln-m2edge-surname-2", "m2_just_inside", "Brian Chen", "PAT-102", "SL-010", "annual visit"),
    ])
    return tuple(tasks)
