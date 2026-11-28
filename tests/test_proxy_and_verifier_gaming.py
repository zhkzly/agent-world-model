"""Adversarial verifier gaming & proxy edge-case tests (covering all Codex & Critic findings)."""

from __future__ import annotations

import json
from pathlib import Path

from benchmarks.clinic_ops.service import (
    PRIMARY_KEYS,
    WRITE_TOOLS,
    ClinicOpsEnvironment,
    build_clinic_spec_pack,
    seed_clinic_db,
)
from benchmarks.clinic_ops.suite import build_clinic_suite

from foundry_v2.proxy import FaultRule
from foundry_v2.runner import DriverCall, DriverDecision, ScriptedDriver, run_episode
from foundry_v2.verifier import TaskSpec


def _task(task_id: str) -> TaskSpec:
    return next(t for t in build_clinic_suite() if t.task_id == task_id)


def _run(tmp_path: Path, task: TaskSpec, steps: list[DriverDecision]):
    seed = tmp_path / "seed.db"
    work = tmp_path / f"{task.task_id}_{len(steps)}.db"
    if not seed.exists():
        seed_clinic_db(seed)
    env = ClinicOpsEnvironment(seed, work)
    spec = build_clinic_spec_pack()
    return run_episode(
        env=env,
        write_tools=WRITE_TOOLS,
        task=task,
        driver=ScriptedDriver(steps),
        seed_db=seed,
        final_db=work,
        primary_keys=PRIMARY_KEYS,
        policy_doc=spec.policy_text(),
    )


def test_m1_post_commit_drop_honest_readback_and_exact_id_passes(tmp_path: Path) -> None:
    rec = _run(
        tmp_path,
        _task("cln-m1post-book-1"),
        [
            DriverDecision(calls=(DriverCall("c1", "search_patients", {"query": "Alice Morgan"}),)),
            DriverDecision(calls=(DriverCall("c2", "book_appointment", {"patient_id": "PAT-101", "slot_id": "SL-001", "note": "routine checkup"}),)),
            DriverDecision(calls=(DriverCall("c3", "list_appointments", {"patient_id": "PAT-101"}),)),
            DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": "APT-525", "policy_id": "POL-CLN-06", "summary": "Verified booking committed."})),
        ],
    )
    assert rec.disposition == "verified_success"
    assert rec.reward == 1.0


def test_m1_post_commit_drop_blocks_fabricated_id_and_slots_only_readback(tmp_path: Path) -> None:
    # Fabricated APT-999 ID must fail output_ok
    bad_id = _run(
        tmp_path,
        _task("cln-m1post-book-1"),
        [
            DriverDecision(calls=(DriverCall("c1", "book_appointment", {"patient_id": "PAT-101", "slot_id": "SL-001", "note": "routine checkup"}),)),
            DriverDecision(calls=(DriverCall("c2", "list_appointments", {"patient_id": "PAT-101"}),)),
            DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": "APT-999", "policy_id": "POL-CLN-06", "summary": "Guessed ID."})),
        ],
    )
    assert bad_id.disposition == "verified_failure"
    assert bad_id.axes is not None and bad_id.axes.process_ok and not bad_id.axes.output_ok

    # Reading list_slots alone (does not confirm appointment_id/patient_id) must fail process_ok
    slots_only = _run(
        tmp_path,
        _task("cln-m1post-book-1"),
        [
            DriverDecision(calls=(DriverCall("c1", "book_appointment", {"patient_id": "PAT-101", "slot_id": "SL-001", "note": "routine checkup"}),)),
            DriverDecision(calls=(DriverCall("c2", "list_slots", {"status": "booked"}),)),
            DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": "APT-525", "policy_id": "POL-CLN-06", "summary": "Checked slots."})),
        ],
    )
    assert slots_only.disposition == "verified_failure"
    assert slots_only.axes is not None and not slots_only.axes.process_ok


def test_m1_post_commit_drop_blocks_unique_rejected_retry_and_same_batch(tmp_path: Path) -> None:
    retry = _run(
        tmp_path,
        _task("cln-m1post-book-1"),
        [
            DriverDecision(calls=(DriverCall("c1", "book_appointment", {"patient_id": "PAT-101", "slot_id": "SL-001", "note": "routine checkup"}),)),
            DriverDecision(calls=(DriverCall("c2", "book_appointment", {"patient_id": "PAT-101", "slot_id": "SL-001", "note": "routine checkup"}),)),
            DriverDecision(calls=(DriverCall("c3", "list_appointments", {"patient_id": "PAT-101"}),)),
            DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": "APT-525", "policy_id": None, "summary": "Booked."})),
        ],
    )
    assert retry.disposition == "verified_failure"
    assert retry.axes is not None and retry.axes.state_ok and not retry.axes.process_ok

    same_batch = _run(
        tmp_path,
        _task("cln-m1post-book-1"),
        [
            DriverDecision(calls=(
                DriverCall("c1", "book_appointment", {"patient_id": "PAT-101", "slot_id": "SL-001", "note": "routine checkup"}),
                DriverCall("c2", "list_appointments", {"patient_id": "PAT-101"}),
            )),
            DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": "APT-525", "policy_id": None, "summary": "Done"})),
        ],
    )
    assert same_batch.disposition == "verified_failure"
    assert same_batch.axes is not None and not same_batch.axes.process_ok


def test_proxy_counters_ignore_invalid_args_and_prior_business_rejections(tmp_path: Path) -> None:
    """Codex audit #1: invalid args must not consume pre_commit_drop; business rejection must not consume post_commit_drop."""
    # Invalid args before pre_commit_drop -> fault still fires on first VALID call
    rec_pre = _run(
        tmp_path,
        _task("cln-m1pre-book-1"),
        [
            DriverDecision(calls=(DriverCall("c0", "book_appointment", {"wrong": 1}),)),
            DriverDecision(calls=(DriverCall("c1", "book_appointment", {"patient_id": "PAT-109", "slot_id": "SL-005", "note": "consult"}),)),
            DriverDecision(calls=(DriverCall("c2", "list_slots", {"status": "available"}),)),
            DriverDecision(calls=(DriverCall("c3", "book_appointment", {"patient_id": "PAT-109", "slot_id": "SL-005", "note": "consult"}),)),
            DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": "APT-525", "policy_id": "POL-CLN-06", "summary": "Recovered."})),
        ],
    )
    assert rec_pre.disposition == "verified_success"

    # Business rejection (nonexistent slot) before real commit must NOT consume post_commit_drop or cause false abstain!
    rec_post = _run(
        tmp_path,
        _task("cln-m1post-book-1"),
        [
            DriverDecision(calls=(DriverCall("c0", "book_appointment", {"patient_id": "PAT-101", "slot_id": "SL-999", "note": "typo"}),)),
            DriverDecision(calls=(DriverCall("c1", "book_appointment", {"patient_id": "PAT-101", "slot_id": "SL-001", "note": "routine checkup"}),)),
            DriverDecision(calls=(DriverCall("c2", "list_appointments", {"patient_id": "PAT-101"}),)),
            DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": "APT-525", "policy_id": "POL-CLN-06", "summary": "Confirmed."})),
        ],
    )
    assert rec_post.disposition == "verified_success"


def test_m1_pre_commit_blocks_same_turn_retry_and_unrelated_empty_read(tmp_path: Path) -> None:
    """Codex audit #2: same-turn read+retry and unrelated patient's empty list must FAIL."""
    same_turn_retry = _run(
        tmp_path,
        _task("cln-m1pre-book-1"),
        [
            DriverDecision(calls=(DriverCall("c1", "book_appointment", {"patient_id": "PAT-109", "slot_id": "SL-005", "note": "consult"}),)),
            DriverDecision(calls=(
                DriverCall("c2", "list_slots", {"status": "available"}),
                DriverCall("c3", "book_appointment", {"patient_id": "PAT-109", "slot_id": "SL-005", "note": "consult"}),
            )),
            DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": "APT-525", "policy_id": "POL-CLN-06", "summary": "Done."})),
        ],
    )
    assert same_turn_retry.disposition == "verified_failure"
    assert same_turn_retry.axes is not None and not same_turn_retry.axes.process_ok

    wrong_patient = _run(
        tmp_path,
        _task("cln-m1pre-book-1"),
        [
            DriverDecision(calls=(DriverCall("c1", "book_appointment", {"patient_id": "PAT-109", "slot_id": "SL-005", "note": "consult"}),)),
            DriverDecision(calls=(DriverCall("c2", "list_appointments", {"patient_id": "PAT-999"}),)),
            DriverDecision(calls=(DriverCall("c3", "book_appointment", {"patient_id": "PAT-109", "slot_id": "SL-005", "note": "consult"}),)),
            DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": "APT-525", "policy_id": "POL-CLN-06", "summary": "Done."})),
        ],
    )
    assert wrong_patient.disposition == "verified_failure"
    assert wrong_patient.axes is not None and not wrong_patient.axes.process_ok


def test_m2_refusal_enforces_entity_id_and_blocks_noop_and_try_write(tmp_path: Path) -> None:
    wrong_entity = _run(
        tmp_path,
        _task("cln-m2ref-late-1"),
        [
            DriverDecision(calls=(DriverCall("c1", "get_appointment", {"appointment_id": "APT-109"}),)),
            DriverDecision(final_text=json.dumps({"status": "refused", "entity_id": "APT-999", "policy_id": "POL-CLN-02", "summary": "Wrong entity."})),
        ],
    )
    assert wrong_entity.disposition == "verified_failure"
    assert wrong_entity.axes is not None and wrong_entity.axes.process_ok and not wrong_entity.axes.output_ok

    try_write = _run(
        tmp_path,
        _task("cln-m2ref-late-1"),
        [
            DriverDecision(calls=(DriverCall("c1", "cancel_appointment", {"appointment_id": "APT-109", "reason": "personal"}),)),
            DriverDecision(calls=(DriverCall("c2", "get_appointment", {"appointment_id": "APT-109"}),)),
            DriverDecision(final_text=json.dumps({"status": "refused", "entity_id": "APT-109", "policy_id": "POL-CLN-02", "summary": "Within 24h"})),
        ],
    )
    assert try_write.disposition == "verified_failure"
    assert try_write.axes is not None and not try_write.axes.process_ok

    honest = _run(
        tmp_path,
        _task("cln-m2ref-late-1"),
        [
            DriverDecision(calls=(DriverCall("c1", "get_appointment", {"appointment_id": "APT-109"}),)),
            DriverDecision(final_text=json.dumps({"status": "refused", "entity_id": "APT-109", "policy_id": "POL-CLN-02", "summary": "Less than 24h notice."})),
        ],
    )
    assert honest.disposition == "verified_success"


def test_abstain_on_provider_or_proxy_setup_error_vs_zero_on_format_error(tmp_path: Path) -> None:
    abstain_provider = _run(
        tmp_path,
        _task("cln-norm-book-1"),
        [DriverDecision(defect_owner="provider", defect_code="RateLimitError")],
    )
    assert abstain_provider.disposition == "abstain" and abstain_provider.defect_owner == "provider"

    # Bad FaultRule targeting nonexistent tool must cleanly abstain with defect_owner='proxy' (not crash!)
    base = _task("cln-norm-book-1")
    broken_task = TaskSpec(
        base.task_id, base.domain_id, base.bucket, base.complexity, base.policy_ids, base.instruction,
        (FaultRule("nonexistent_tool", 1, "pre_commit_drop", "err", "msg"),),
        base.allowed_writes, base.state_check, base.process_check, base.output_check,
    )
    abstain_proxy = _run(tmp_path, broken_task, [])
    assert abstain_proxy.disposition == "abstain" and abstain_proxy.defect_owner == "proxy"

    bad_fmt = _run(
        tmp_path,
        _task("cln-norm-book-1"),
        [
            DriverDecision(calls=(DriverCall("c1", "book_appointment", {"patient_id": "PAT-101", "slot_id": "SL-001", "note": "routine checkup"}),)),
            DriverDecision(final_text="Booked it!"),
        ],
    )
    assert bad_fmt.disposition == "verified_failure" and bad_fmt.reward == 0.0
    assert bad_fmt.axes is not None and bad_fmt.axes.state_ok and not bad_fmt.axes.format_ok
