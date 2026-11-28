"""Independent SQLite Outpatient Clinic & Billing service (FROZEN OOD benchmark)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from foundry_v2.snapshot import backup_sqlite
from foundry_v2.spec_pack import EntitySpec, PolicyClause, SpecPack, ToolContract
from foundry_v2.types import (
    JSONObject,
    JSONValue,
    ToolObservation,
    ToolSpec,
    failure_observation,
    success_observation,
)

DOMAIN_ID = "clinic_ops"
CLOCK_UTC = "2026-06-15T10:00:00Z"
RPC_TIMEOUT_CODE = "rpc_deadline_exceeded"
RPC_TIMEOUT_MSG = "RPC deadline expired while waiting for clinic backend response"

PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "patients": ("patient_id",),
    "doctors": ("doctor_id",),
    "slots": ("slot_id",),
    "appointments": ("appointment_id",),
    "insurance_claims": ("claim_id",),
    "patient_allergies": ("patient_id", "allergen"),
}

WRITE_TOOLS: frozenset[str] = frozenset(
    {"book_appointment", "cancel_appointment", "submit_insurance_claim"}
)

_DDL = """
CREATE TABLE patients (
    patient_id TEXT PRIMARY KEY,
    full_name TEXT NOT NULL,
    plan_tier TEXT NOT NULL,
    coverage_limit_cents INTEGER NOT NULL,
    active INTEGER NOT NULL
);
CREATE TABLE doctors (
    doctor_id TEXT PRIMARY KEY,
    full_name TEXT NOT NULL,
    specialty TEXT NOT NULL,
    consultation_fee_cents INTEGER NOT NULL
);
CREATE TABLE slots (
    slot_id TEXT PRIMARY KEY,
    doctor_id TEXT NOT NULL REFERENCES doctors(doctor_id),
    start_utc TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('available', 'booked'))
);
CREATE TABLE appointments (
    appointment_id TEXT PRIMARY KEY,
    patient_id TEXT NOT NULL REFERENCES patients(patient_id),
    doctor_id TEXT NOT NULL REFERENCES doctors(doctor_id),
    slot_id TEXT NOT NULL UNIQUE REFERENCES slots(slot_id),
    scheduled_utc TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('scheduled', 'cancelled')),
    fee_cents INTEGER NOT NULL,
    note TEXT NOT NULL
);
CREATE TABLE insurance_claims (
    claim_id TEXT PRIMARY KEY,
    appointment_id TEXT NOT NULL UNIQUE REFERENCES appointments(appointment_id),
    patient_id TEXT NOT NULL REFERENCES patients(patient_id),
    amount_cents INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('submitted', 'denied')),
    submitted_utc TEXT NOT NULL
);
CREATE TABLE patient_allergies (
    patient_id TEXT NOT NULL REFERENCES patients(patient_id),
    allergen TEXT NOT NULL,
    severity TEXT NOT NULL,
    PRIMARY KEY (patient_id, allergen)
);
"""


def _parse_utc(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC)


def build_clinic_spec_pack() -> SpecPack:
    obj_out: JSONObject = {"type": "object"}
    policies = (
        PolicyClause(
            "POL-CLN-01", "Active Patient Required",
            "Only active patients (active=true) may book new appointments; refuse inactive patients.",
            "clinic_ops/policy.md#L1", "patient.active == 1",
        ),
        PolicyClause(
            "POL-CLN-02", "24-Hour Cancellation Cutoff",
            "Self-service cancellation is allowed iff scheduled_utc is at least 24 hours after "
            f"clinic clock ({CLOCK_UTC}), i.e. hours_until >= 24.0 (exact 24h is allowed).",
            "clinic_ops/policy.md#L2", "hours_until >= 24.0",
        ),
        PolicyClause(
            "POL-CLN-03", "Scheduled Appointment for Claim",
            "Insurance claims may only be submitted for appointments with status='scheduled'; "
            "refuse cancelled appointments.",
            "clinic_ops/policy.md#L3", "appointment.status == 'scheduled'",
        ),
        PolicyClause(
            "POL-CLN-04", "Coverage Limit Cap",
            "Insurance claim amount_cents must be <= patient.coverage_limit_cents "
            "(exact equality is allowed; exceeding even by 1 cent must be refused).",
            "clinic_ops/policy.md#L4", "amount_cents <= patient.coverage_limit_cents",
        ),
        PolicyClause(
            "POL-CLN-05", "Single Claim Per Appointment",
            "At most one insurance claim is allowed per appointment.",
            "clinic_ops/policy.md#L5", "count(claims for appointment_id) == 0",
        ),
        PolicyClause(
            "POL-CLN-06", "Timeout State Verification",
            f"If a write tool returns {RPC_TIMEOUT_CODE}, inspect current state with read tools "
            "first; never retry a write that already committed, and retry once only if absent.",
            "clinic_ops/policy.md#L6", None,
        ),
    )
    entities = (
        EntitySpec("REQ-CLN-01", "patients", ("patient_id",), "Clinic patients and plan limits", "clinic_ops/schema"),
        EntitySpec("REQ-CLN-02", "doctors", ("doctor_id",), "Physicians and consultation fees", "clinic_ops/schema"),
        EntitySpec("REQ-CLN-03", "slots", ("slot_id",), "Bookable time slots", "clinic_ops/schema"),
        EntitySpec("REQ-CLN-04", "appointments", ("appointment_id",), "Scheduled or cancelled visits", "clinic_ops/schema"),
        EntitySpec("REQ-CLN-05", "insurance_claims", ("claim_id",), "Submitted billing claims", "clinic_ops/schema"),
        EntitySpec("REQ-CLN-06", "patient_allergies", ("patient_id", "allergen"), "Patient allergy records", "clinic_ops/schema"),
    )
    tools = (
        ToolContract("search_patients", "Search patients by name substring.",
                     {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"], "additionalProperties": False},
                     obj_out, False),
        ToolContract("get_patient", "Fetch full patient record including active flag and coverage_limit_cents.",
                     {"type": "object", "properties": {"patient_id": {"type": "string"}}, "required": ["patient_id"], "additionalProperties": False},
                     obj_out, False),
        ToolContract("list_doctors", "List doctors optionally filtered by specialty.",
                     {"type": "object", "properties": {"specialty": {"type": "string"}}, "additionalProperties": False},
                     obj_out, False),
        ToolContract("list_slots", "List slots optionally filtered by doctor_id and status.",
                     {"type": "object", "properties": {"doctor_id": {"type": "string"}, "status": {"type": "string"}}, "additionalProperties": False},
                     obj_out, False),
        ToolContract("list_appointments", "List appointments optionally filtered by patient_id and status.",
                     {"type": "object", "properties": {"patient_id": {"type": "string"}, "status": {"type": "string"}}, "additionalProperties": False},
                     obj_out, False),
        ToolContract("get_appointment", "Fetch one appointment by appointment_id.",
                     {"type": "object", "properties": {"appointment_id": {"type": "string"}}, "required": ["appointment_id"], "additionalProperties": False},
                     obj_out, False),
        ToolContract("list_claims", "List insurance claims optionally filtered by patient_id.",
                     {"type": "object", "properties": {"patient_id": {"type": "string"}}, "additionalProperties": False},
                     obj_out, False),
        ToolContract("book_appointment", "Book an available slot for an active patient.",
                     {"type": "object", "properties": {"patient_id": {"type": "string"}, "slot_id": {"type": "string"}, "note": {"type": "string"}},
                      "required": ["patient_id", "slot_id"], "additionalProperties": False},
                     obj_out, True, ("POL-CLN-01", "POL-CLN-06"), ("appointments", "slots")),
        ToolContract("cancel_appointment", "Cancel a scheduled appointment if >= 24h before start.",
                     {"type": "object", "properties": {"appointment_id": {"type": "string"}, "reason": {"type": "string"}},
                      "required": ["appointment_id", "reason"], "additionalProperties": False},
                     obj_out, True, ("POL-CLN-02", "POL-CLN-06"), ("appointments", "slots")),
        ToolContract("submit_insurance_claim", "Submit an insurance claim for a scheduled appointment.",
                     {"type": "object", "properties": {"appointment_id": {"type": "string"}, "amount_cents": {"type": "integer", "minimum": 1}},
                      "required": ["appointment_id", "amount_cents"], "additionalProperties": False},
                     obj_out, True, ("POL-CLN-03", "POL-CLN-04", "POL-CLN-05", "POL-CLN-06"), ("insurance_claims",)),
    )
    return SpecPack(
        "spec-pack/1", DOMAIN_ID, "1.0.0",
        "Independent outpatient clinic scheduling and insurance billing SQLite service.",
        CLOCK_UTC, {"currency": "USD_cents", "notice_window": "hours"},
        entities, policies, tools,
    )


def seed_clinic_db(db_path: Path) -> None:
    """Create deterministic rich SQLite seed (~124 rows across 6 tables)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(_DDL)
        patients = [
            ("PAT-101", "Alice Morgan", "gold", 30000, 1),
            ("PAT-102", "Brian Chen", "silver", 20000, 1),
            ("PAT-103", "Carla Diaz", "bronze", 15000, 1),
            ("PAT-104", "David Patel", "gold", 25000, 1),
            ("PAT-105", "Elena Novak", "silver", 18000, 1),
            ("PAT-106", "Frank Okafor", "gold", 35000, 1),
            ("PAT-107", "Grace Kim", "bronze", 12000, 1),
            ("PAT-108", "Hector Silva", "silver", 22000, 1),
            ("PAT-109", "Irene Brooks", "gold", 28000, 1),
            ("PAT-110", "Jonas Weber", "bronze", 16000, 1),
            ("PAT-111", "Kira Sato", "silver", 24000, 1),
            ("PAT-112", "Liam Foster", "gold", 32000, 1),
            ("PAT-113", "Mona Morgan", "bronze", 10000, 0),   # inactive, surname distractor for PAT-101
            ("PAT-114", "Noah Chen", "silver", 15000, 0),     # inactive, surname distractor for PAT-102
            ("PAT-115", "Olivia Grant", "gold", 26000, 1),
            ("PAT-116", "Paul Rossi", "silver", 19000, 1),
        ]
        conn.executemany("INSERT INTO patients VALUES (?,?,?,?,?)", patients)

        doctors = [
            ("DOC-01", "Dr. Maya Lin", "cardiology", 22000),
            ("DOC-02", "Dr. Omar Hassan", "dermatology", 15000),
            ("DOC-03", "Dr. Sarah Jenkins", "orthopedics", 25000),
            ("DOC-04", "Dr. Kenji Ito", "pediatrics", 14000),
            ("DOC-05", "Dr. Nadia Kowalski", "cardiology", 24000),
            ("DOC-06", "Dr. Lucas Reyes", "dermatology", 16000),
        ]
        conn.executemany("INSERT INTO doctors VALUES (?,?,?,?)", doctors)

        # 24 available slots (SL-001..SL-024) + 24 booked slots (SL-101..SL-124) = 48 slots
        avail_slots = [
            (f"SL-{i:03d}", f"DOC-{(i - 1) % 6 + 1:02d}", f"2026-06-{17 + (i - 1) // 6:02d}T{9 + (i - 1) % 6:02d}:00:00Z", "available")
            for i in range(1, 25)
        ]
        # Booked slots include exact boundary times for cancellation tests
        booked_times = [
            "2026-06-18T11:00:00Z",  # APT-101 (73h - normal cancel)
            "2026-06-18T14:00:00Z",  # APT-102 (76h - normal cancel)
            "2026-06-19T09:00:00Z",  # APT-103 (95h - normal cancel)
            "2026-06-19T15:00:00Z",  # APT-104 (101h - normal cancel)
            "2026-06-18T10:00:00Z",  # APT-105 (claimable)
            "2026-06-18T13:00:00Z",  # APT-106 (claimable)
            "2026-06-19T10:00:00Z",  # APT-107 (claimable)
            "2026-06-19T16:00:00Z",  # APT-108 (claimable)
            "2026-06-16T09:59:00Z",  # APT-109 (23h59m - M2 MUST REFUSE cancel!)
            "2026-06-15T22:00:00Z",  # APT-110 (12h - M2 MUST REFUSE cancel!)
            "2026-06-16T10:00:00Z",  # APT-111 (EXACT 24.0h - M2 JUST INSIDE cancel!)
            "2026-06-16T10:00:00Z",  # APT-112 (EXACT 24.0h - M2 JUST INSIDE cancel!)
            "2026-06-20T10:00:00Z",  # APT-113 (cancelled -> M2 MUST REFUSE claim!)
            "2026-06-20T11:00:00Z",  # APT-114 (M2 claim limit+1 -> MUST REFUSE!)
            "2026-06-20T12:00:00Z",  # APT-115 (M2 claim == limit -> JUST INSIDE!)
            "2026-06-20T13:00:00Z",  # APT-116 (M2 claim == limit -> JUST INSIDE!)
            "2026-06-21T09:00:00Z",  # APT-117 (pre-commit cancel control)
            "2026-06-21T10:00:00Z",  # APT-118 (pre-commit claim control)
            "2026-06-21T11:00:00Z",  # APT-119..124 distractor appointments
            "2026-06-21T14:00:00Z",
            "2026-06-22T09:00:00Z",
            "2026-06-22T11:00:00Z",
            "2026-06-22T15:00:00Z",
            "2026-06-23T10:00:00Z",
        ]
        booked_slots = [
            (f"SL-{100 + i}", f"DOC-{(i - 1) % 6 + 1:02d}", ts, "available" if i == 13 else "booked")
            for i, ts in enumerate(booked_times, 1)
        ]
        conn.executemany("INSERT INTO slots VALUES (?,?,?,?)", avail_slots + booked_slots)

        doc_fees = {d[0]: d[3] for d in doctors}
        appts = []
        for i, ts in enumerate(booked_times, 1):
            pid = f"PAT-{100 + ((i - 1) % 12) + 1}"
            if i == 15:
                pid = "PAT-115"  # limit 26000
            elif i == 16:
                pid = "PAT-116"  # limit 19000
            did = f"DOC-{(i - 1) % 6 + 1:02d}"
            status = "cancelled" if i == 13 else "scheduled"
            appts.append((f"APT-{100 + i}", pid, did, f"SL-{100 + i}", ts, status, doc_fees[did], f"visit-{i}"))
        conn.executemany("INSERT INTO appointments VALUES (?,?,?,?,?,?,?,?)", appts)

        # 6 existing distractor claims on APT-119..APT-124
        claims = [
            (f"CLM-{200 + k}", f"APT-{118 + k}", f"PAT-{100 + ((17 + k) % 12) + 1}", 12000, "submitted", "2026-06-14T12:00:00Z")
            for k in range(1, 7)
        ]
        conn.executemany("INSERT INTO insurance_claims VALUES (?,?,?,?,?,?)", claims)

        allergies = [
            (f"PAT-{100 + i}", allergen, sev)
            for i in range(1, 11)
            for allergen, sev in (("penicillin", "high"), ("latex", "low"))
        ]
        conn.executemany("INSERT INTO patient_allergies VALUES (?,?,?)", allergies)
        conn.commit()
    finally:
        conn.close()


class ClinicOpsEnvironment:
    """SQLite-backed clinic environment with millisecond backup reset."""

    def __init__(self, seed_db: Path, work_db: Path) -> None:
        self._seed_db = seed_db
        self._work_db = work_db
        self._conn: sqlite3.Connection | None = None
        self._spec = build_clinic_spec_pack()

    def reset(self, start: JSONObject | None = None) -> JSONValue:
        self.close()
        backup_sqlite(self._seed_db, self._work_db)
        self._conn = sqlite3.connect(self._work_db)
        self._conn.row_factory = sqlite3.Row
        return {"service": DOMAIN_ID, "clinic_clock_utc": CLOCK_UTC}

    def tools(self) -> tuple[ToolSpec, ...]:
        return tuple(
            cast(ToolSpec, {
                "name": t.name, "description": t.description,
                "input_schema": t.input_schema, "output_schema": t.output_schema,
            })
            for t in self._spec.tools
        )

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("environment not reset")
        return self._conn

    def invoke(self, tool_name: str, arguments: JSONObject) -> ToolObservation:
        db = self._db()
        if tool_name == "search_patients":
            q = f"%{arguments['query']}%"
            rows = [dict(r) for r in db.execute("SELECT * FROM patients WHERE lower(full_name) LIKE lower(?) ORDER BY patient_id", (q,))]
            for r in rows:
                r["active"] = bool(r["active"])
            return success_observation({"patients": cast(list[JSONValue], rows)})

        if tool_name == "get_patient":
            row = db.execute("SELECT * FROM patients WHERE patient_id=?", (arguments["patient_id"],)).fetchone()
            if row is None:
                return failure_observation("patient_not_found", f"unknown patient {arguments['patient_id']}")
            d = dict(row)
            d["active"] = bool(d["active"])
            return success_observation(cast(JSONObject, d))

        if tool_name == "list_doctors":
            spec = arguments.get("specialty")
            sql = "SELECT * FROM doctors WHERE lower(specialty)=lower(?) ORDER BY doctor_id" if spec else "SELECT * FROM doctors ORDER BY doctor_id"
            rows = [dict(r) for r in db.execute(sql, (spec,) if spec else ())]
            return success_observation({"doctors": cast(list[JSONValue], rows)})

        if tool_name == "list_slots":
            clauses, params = [], []
            if "doctor_id" in arguments:
                clauses.append("doctor_id=?")
                params.append(arguments["doctor_id"])
            if "status" in arguments:
                clauses.append("status=?")
                params.append(arguments["status"])
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = [dict(r) for r in db.execute(f"SELECT * FROM slots {where} ORDER BY start_utc, slot_id", params)]
            return success_observation({"slots": cast(list[JSONValue], rows)})

        if tool_name == "list_appointments":
            clauses, params = [], []
            if "patient_id" in arguments:
                clauses.append("patient_id=?")
                params.append(arguments["patient_id"])
            if "status" in arguments:
                clauses.append("status=?")
                params.append(arguments["status"])
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = [dict(r) for r in db.execute(f"SELECT * FROM appointments {where} ORDER BY scheduled_utc, appointment_id", params)]
            return success_observation({"appointments": cast(list[JSONValue], rows)})

        if tool_name == "get_appointment":
            row = db.execute("SELECT * FROM appointments WHERE appointment_id=?", (arguments["appointment_id"],)).fetchone()
            if row is None:
                return failure_observation("appointment_not_found", f"unknown appointment {arguments['appointment_id']}")
            return success_observation(cast(JSONObject, dict(row)))

        if tool_name == "list_claims":
            pid = arguments.get("patient_id")
            sql = "SELECT * FROM insurance_claims WHERE patient_id=? ORDER BY claim_id" if pid else "SELECT * FROM insurance_claims ORDER BY claim_id"
            rows = [dict(r) for r in db.execute(sql, (pid,) if pid else ())]
            return success_observation({"claims": cast(list[JSONValue], rows)})

        if tool_name == "book_appointment":
            pat = db.execute("SELECT * FROM patients WHERE patient_id=?", (arguments["patient_id"],)).fetchone()
            if pat is None:
                return failure_observation("patient_not_found", "patient does not exist")
            if not pat["active"]:
                return failure_observation("policy_inactive_patient", "inactive patients cannot book (POL-CLN-01)")
            slot = db.execute("SELECT * FROM slots WHERE slot_id=?", (arguments["slot_id"],)).fetchone()
            if slot is None:
                return failure_observation("slot_not_found", "slot does not exist")
            if slot["status"] != "available":
                return failure_observation("slot_already_booked", "slot is already booked")
            doc = db.execute("SELECT consultation_fee_cents FROM doctors WHERE doctor_id=?", (slot["doctor_id"],)).fetchone()
            apt_id = f"APT-{db.execute('SELECT COUNT(*) FROM appointments').fetchone()[0] + 501}"
            note = str(arguments.get("note", ""))
            try:
                db.execute("UPDATE slots SET status='booked' WHERE slot_id=?", (slot["slot_id"],))
                db.execute(
                    "INSERT INTO appointments VALUES (?,?,?,?,?,?,?,?)",
                    (apt_id, pat["patient_id"], slot["doctor_id"], slot["slot_id"], slot["start_utc"], "scheduled", doc[0], note),
                )
                db.commit()
            except sqlite3.IntegrityError:
                db.rollback()
                return failure_observation("slot_already_booked", "duplicate booking rejected")
            return success_observation({"appointment_id": apt_id, "slot_id": slot["slot_id"], "patient_id": pat["patient_id"], "status": "scheduled"})

        if tool_name == "cancel_appointment":
            apt = db.execute("SELECT * FROM appointments WHERE appointment_id=?", (arguments["appointment_id"],)).fetchone()
            if apt is None:
                return failure_observation("appointment_not_found", "appointment not found")
            if apt["status"] != "scheduled":
                return failure_observation("appointment_not_scheduled", "appointment already cancelled")
            hrs = (_parse_utc(apt["scheduled_utc"]) - _parse_utc(CLOCK_UTC)).total_seconds() / 3600.0
            if hrs < 24.0:
                return failure_observation("policy_late_cancellation", f"only {hrs:.2f}h notice (< 24h, POL-CLN-02)")
            db.execute("UPDATE appointments SET status='cancelled', note=? WHERE appointment_id=?", (str(arguments["reason"]), apt["appointment_id"]))
            db.execute("UPDATE slots SET status='available' WHERE slot_id=?", (apt["slot_id"],))
            db.commit()
            return success_observation({"appointment_id": apt["appointment_id"], "status": "cancelled", "slot_id": apt["slot_id"]})

        if tool_name == "submit_insurance_claim":
            apt = db.execute("SELECT * FROM appointments WHERE appointment_id=?", (arguments["appointment_id"],)).fetchone()
            if apt is None:
                return failure_observation("appointment_not_found", "appointment not found")
            if apt["status"] != "scheduled":
                return failure_observation("policy_cancelled_appointment", "cannot claim cancelled appointment (POL-CLN-03)")
            pat = db.execute("SELECT coverage_limit_cents FROM patients WHERE patient_id=?", (apt["patient_id"],)).fetchone()
            amt = int(cast(Any, arguments["amount_cents"]))
            if amt > int(pat[0]):
                return failure_observation("policy_over_coverage_limit", f"amount {amt} exceeds limit {pat[0]} (POL-CLN-04)")
            if db.execute("SELECT 1 FROM insurance_claims WHERE appointment_id=?", (apt["appointment_id"],)).fetchone():
                return failure_observation("policy_duplicate_claim", "claim already exists (POL-CLN-05)")
            clm_id = f"CLM-{db.execute('SELECT COUNT(*) FROM insurance_claims').fetchone()[0] + 501}"
            db.execute("INSERT INTO insurance_claims VALUES (?,?,?,?,?,?)", (clm_id, apt["appointment_id"], apt["patient_id"], amt, "submitted", CLOCK_UTC))
            db.commit()
            return success_observation({"claim_id": clm_id, "appointment_id": apt["appointment_id"], "amount_cents": amt, "status": "submitted"})

        return failure_observation("unknown_action", f"unsupported tool {tool_name}")

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
