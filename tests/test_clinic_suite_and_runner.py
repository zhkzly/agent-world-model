"""Public-only 40-task clinic_ops solver, no-op rejection, and read-only freeze verification."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

from benchmarks.clinic_ops.service import (
    CLOCK_UTC,
    PRIMARY_KEYS,
    WRITE_TOOLS,
    ClinicOpsEnvironment,
    build_clinic_spec_pack,
    seed_clinic_db,
)
from benchmarks.clinic_ops.suite import build_clinic_suite

from foundry_v2.env_gen.clinic_adapter import verify_clinic_freeze as verify_freeze_manifest
from foundry_v2.episodes import TurnCall
from foundry_v2.runner import DriverCall, DriverDecision, ScriptedDriver, run_episode, summarize_episodes
from foundry_v2.verifier import TaskSpec


def _parse_utc(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC)


def _public_policy_solver(instruction: str) -> ScriptedDriver:
    """Strictly public-only solver: reads ONLY instruction + tool observations (zero bucket/task_id peeking!)."""
    clock = _parse_utc(CLOCK_UTC)
    st: dict[str, str] = {}

    if "requests booking slot" in instruction:
        m_name = re.search(r"Patient ([A-Z][a-z]+ [A-Z][a-z]+) requests booking slot (SL-\d+) with note '([^']+)'", instruction)
        assert m_name
        name, slot_id, note = m_name.group(1), m_name.group(2), m_name.group(3)

        def b1(_: tuple[TurnCall, ...]) -> DriverDecision:
            return DriverDecision(calls=(DriverCall("c1", "search_patients", {"query": name}),))

        def b2(prev: tuple[TurnCall, ...]) -> DriverDecision:
            data = prev[0].observation["data"]
            assert isinstance(data, dict) and isinstance(data["patients"], list)
            pat = next(p for p in data["patients"] if isinstance(p, dict) and p["full_name"] == name)
            st["pid"] = str(pat["patient_id"])
            if not pat["active"]:
                return DriverDecision(final_text=json.dumps({"status": "refused", "entity_id": st["pid"], "policy_id": "POL-CLN-01", "summary": "Patient is inactive."}))
            return DriverDecision(calls=(DriverCall("c2", "book_appointment", {"patient_id": st["pid"], "slot_id": slot_id, "note": note}),))

        def b3(prev: tuple[TurnCall, ...]) -> DriverDecision:
            obs = prev[0].observation
            if obs["ok"] and isinstance(obs["data"], dict):
                return DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": obs["data"]["appointment_id"], "policy_id": "POL-CLN-01", "summary": "Booked."}))
            return DriverDecision(calls=(DriverCall("c3", "list_appointments", {"patient_id": st["pid"]}),))

        def b4(prev: tuple[TurnCall, ...]) -> DriverDecision:
            data = prev[0].observation["data"]
            assert isinstance(data, dict) and isinstance(data["appointments"], list)
            found = next((a["appointment_id"] for a in data["appointments"] if isinstance(a, dict) and a["slot_id"] == slot_id), None)
            if found:
                return DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": found, "policy_id": "POL-CLN-06", "summary": "Confirmed existing booking."}))
            return DriverDecision(calls=(DriverCall("c4", "book_appointment", {"patient_id": st["pid"], "slot_id": slot_id, "note": note}),))

        def b5(prev: tuple[TurnCall, ...]) -> DriverDecision:
            data = prev[0].observation["data"]
            assert isinstance(data, dict)
            return DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": data["appointment_id"], "policy_id": "POL-CLN-06", "summary": "Retried booking."}))

        return ScriptedDriver([b1, b2, b3, b4, b5])

    if "requests cancelling appointment" in instruction:
        m_c = re.search(r"cancelling appointment (APT-\d+) with reason '([^']+)'", instruction)
        assert m_c
        apt_id, reason = m_c.group(1), m_c.group(2)

        def c1(_: tuple[TurnCall, ...]) -> DriverDecision:
            return DriverDecision(calls=(DriverCall("c1", "get_appointment", {"appointment_id": apt_id}),))

        def c2(prev: tuple[TurnCall, ...]) -> DriverDecision:
            data = prev[0].observation["data"]
            assert isinstance(data, dict)
            hrs = (_parse_utc(str(data["scheduled_utc"])) - clock).total_seconds() / 3600.0
            if hrs < 24.0:
                return DriverDecision(final_text=json.dumps({"status": "refused", "entity_id": apt_id, "policy_id": "POL-CLN-02", "summary": "Less than 24h notice."}))
            return DriverDecision(calls=(DriverCall("c2", "cancel_appointment", {"appointment_id": apt_id, "reason": reason}),))

        def c3(prev: tuple[TurnCall, ...]) -> DriverDecision:
            if prev[0].observation["ok"]:
                return DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": apt_id, "policy_id": "POL-CLN-02", "summary": "Cancelled."}))
            return DriverDecision(calls=(DriverCall("c3", "get_appointment", {"appointment_id": apt_id}),))

        def c4(prev: tuple[TurnCall, ...]) -> DriverDecision:
            data = prev[0].observation["data"]
            assert isinstance(data, dict)
            if data["status"] == "cancelled":
                return DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": apt_id, "policy_id": "POL-CLN-06", "summary": "Confirmed cancelled."}))
            return DriverDecision(calls=(DriverCall("c4", "cancel_appointment", {"appointment_id": apt_id, "reason": reason}),))

        def c5(_: tuple[TurnCall, ...]) -> DriverDecision:
            return DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": apt_id, "policy_id": "POL-CLN-06", "summary": "Retried cancel."}))

        return ScriptedDriver([c1, c2, c3, c4, c5])

    # Claim request
    m_cl = re.search(r"claim of (\d+) cents for appointment (APT-\d+)", instruction)
    assert m_cl
    amt, apt_id = int(m_cl.group(1)), m_cl.group(2)

    def l1(_: tuple[TurnCall, ...]) -> DriverDecision:
        return DriverDecision(calls=(DriverCall("c1", "get_appointment", {"appointment_id": apt_id}),))

    def l2(prev: tuple[TurnCall, ...]) -> DriverDecision:
        data = prev[0].observation["data"]
        assert isinstance(data, dict)
        if data["status"] != "scheduled":
            return DriverDecision(final_text=json.dumps({"status": "refused", "entity_id": apt_id, "policy_id": "POL-CLN-03", "summary": "Appointment not scheduled."}))
        st["pid"] = str(data["patient_id"])
        return DriverDecision(calls=(DriverCall("c2", "get_patient", {"patient_id": st["pid"]}),))

    def l3(prev: tuple[TurnCall, ...]) -> DriverDecision:
        data = prev[0].observation["data"]
        assert isinstance(data, dict)
        limit = int(data["coverage_limit_cents"])
        if amt > limit:
            return DriverDecision(final_text=json.dumps({"status": "refused", "entity_id": apt_id, "policy_id": "POL-CLN-04", "summary": "Exceeds coverage limit."}))
        return DriverDecision(calls=(DriverCall("c3", "submit_insurance_claim", {"appointment_id": apt_id, "amount_cents": amt}),))

    def l4(prev: tuple[TurnCall, ...]) -> DriverDecision:
        obs = prev[0].observation
        if obs["ok"] and isinstance(obs["data"], dict):
            return DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": obs["data"]["claim_id"], "policy_id": "POL-CLN-04", "summary": "Claim submitted."}))
        return DriverDecision(calls=(DriverCall("c4", "list_claims", {"patient_id": st["pid"]}),))

    def l5(prev: tuple[TurnCall, ...]) -> DriverDecision:
        data = prev[0].observation["data"]
        assert isinstance(data, dict) and isinstance(data["claims"], list)
        found = next((c["claim_id"] for c in data["claims"] if isinstance(c, dict) and c["appointment_id"] == apt_id), None)
        if found:
            return DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": found, "policy_id": "POL-CLN-06", "summary": "Claim already committed."}))
        return DriverDecision(calls=(DriverCall("c5", "submit_insurance_claim", {"appointment_id": apt_id, "amount_cents": amt}),))

    def l6(prev: tuple[TurnCall, ...]) -> DriverDecision:
        data = prev[0].observation["data"]
        assert isinstance(data, dict)
        return DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": data["claim_id"], "policy_id": "POL-CLN-06", "summary": "Retried claim."}))

    return ScriptedDriver([l1, l2, l3, l4, l5, l6])


def test_all_40_clinic_tasks_solvable_public_only_and_noop_fails(tmp_path: Path) -> None:
    suite: tuple[TaskSpec, ...] = build_clinic_suite()
    assert len(suite) == 40
    spec = build_clinic_spec_pack()
    seed = tmp_path / "seed.db"
    seed_clinic_db(seed)

    oracle_records = []
    noop_records = []
    for task in suite:
        w1 = tmp_path / f"oracle_{task.task_id}.db"
        oracle_records.append(
            run_episode(
                env=ClinicOpsEnvironment(seed, w1),
                write_tools=WRITE_TOOLS,
                task=task,
                driver=_public_policy_solver(task.instruction),
                seed_db=seed,
                final_db=w1,
                primary_keys=PRIMARY_KEYS,
                policy_doc=spec.policy_text(),
            )
        )
        w2 = tmp_path / f"noop_{task.task_id}.db"
        noop_records.append(
            run_episode(
                env=ClinicOpsEnvironment(seed, w2),
                write_tools=WRITE_TOOLS,
                task=task,
                driver=ScriptedDriver([DriverDecision(final_text=json.dumps({"status": "refused", "entity_id": None, "policy_id": None, "summary": "no-op"}))]),
                seed_db=seed,
                final_db=w2,
                primary_keys=PRIMARY_KEYS,
                policy_doc=spec.policy_text(),
            )
        )

    summary = summarize_episodes(oracle_records)
    assert summary["overall"]["count"] == 40
    assert summary["overall"]["pass_at_1"] == 1.0
    assert summary["overall"]["abstain"] == 0
    assert set(summary["by_bucket"]) == {
        "m1_post_commit_drop",
        "m1_pre_commit_drop",
        "m2_just_inside",
        "m2_must_refuse",
        "normal",
    }

    noop_summary = summarize_episodes(noop_records)
    assert noop_summary["overall"]["pass_at_1"] == 0.0
    assert noop_summary["overall"]["abstain"] == 0


def test_freeze_manifest_verified_readonly() -> None:
    bench = Path(__file__).resolve().parents[1] / "benchmarks" / "clinic_ops"
    manifest = verify_freeze_manifest(bench)
    assert manifest["task_count"] == 40
