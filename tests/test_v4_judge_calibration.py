"""Regression tests for V4 judge calibration, discovery telemetry, and read-only clinic semantics."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest
from benchmarks.clinic_ops.service import (
    PRIMARY_KEYS,
    WRITE_TOOLS,
    ClinicOpsEnvironment,
    build_clinic_spec_pack,
    seed_clinic_db,
)
from benchmarks.clinic_ops.suite import build_clinic_suite

from foundry_v2.env_gen.clinic_adapter import verify_clinic_freeze as verify_freeze_manifest
from foundry_v2.env_gen.loader import load_env_package
from foundry_v2.episodes import PolicySpec, TurnCall
from foundry_v2.eval import rollout
from foundry_v2.eval.scorecard import render_scorecard_markdown
from foundry_v2.publish.dataset import prepare_sft
from foundry_v2.run_bundle import load_run_bundle
from foundry_v2.runner import DriverCall, DriverDecision, PolicyDriver, ScriptedDriver, run_episode
from foundry_v2.task_gen import admission, pipeline
from foundry_v2.task_spec import SynthesisRequest, TaskBlueprint, compile_blueprint, load_task_dataset, screen_task
from foundry_v2.task_spec.contracts import (
    BehaviorDescriptor,
    CallStep,
    CandidateFamily,
    CandidateMember,
    artifact_payload,
    read_artifacts,
)
from foundry_v2.task_spec.replay import run_witness
from foundry_v2.types import JSONObject, JSONValue

ROOT = Path(__file__).resolve().parents[1]


def _driver(calls: list[CallStep], final: JSONObject) -> ScriptedDriver:
    steps = [DriverDecision((DriverCall(f"{i}.0", c.tool_name, c.arguments),)) for i, c in enumerate(calls, 1)]
    steps.append(DriverDecision(final_text=json.dumps(final)))
    return ScriptedDriver(steps, max_turns=len(steps))


def _by_action_role(path: Path, action: str, role: str) -> tuple[CandidateMember, TaskBlueprint]:
    families = {f.family_id: f for f in read_artifacts(path / "sampler" / "candidates.jsonl") if isinstance(f, CandidateFamily)}
    tasks = {t.task_id: t for t in load_task_dataset(path).blueprints}
    for family in families.values():
        if family.source_kind != "boundary_twin":
            continue
        for member in family.members:
            if member.member_id in tasks and member.metadata.get("action") == action and member.role == role:
                return member, tasks[member.member_id]
    raise AssertionError(f"missing boundary twin member for {action}/{role}")


def test_causal_disjunctive_reads_and_compact_boundary_twins(tmp_path: Path) -> None:
    order_loaded = load_env_package(ROOT / ".artifacts/envs/order_ops_v3")
    wh_loaded = load_env_package(ROOT / ".artifacts/envs/warehouse_ops_v4")
    order_out, wh_out = tmp_path / "order_ops_v3", tmp_path / "warehouse_ops_v4"
    pipeline.run_pipeline(order_loaded, order_out, limit=20)
    pipeline.run_pipeline(wh_loaded, wh_out, limit=20)

    for loaded, out, action, forbidden_reads, keep_pair in (
        (order_loaded, order_out, "cancel_order", {"list_refunds", "list_shipments", "get_customer"}, ("search_customers", "find_orders")),
        (wh_loaded, wh_out, "release_reservation", {"list_transfers", "list_movements", "get_stock"}, ("find_warehouses", "list_reservations")),
    ):
        for role in ("just_inside", "must_refuse"):
            member, bp = _by_action_role(out, action, role)
            assert forbidden_reads.isdisjoint(bp.process_spec.read_tools)
            read_calls = [next(c for g in member.turn_groups for c in g.calls if c.tool_name == name) for name in keep_pair]
            if role == "just_inside":
                read_calls.append(member.turn_groups[-1].calls[0])
            final: JSONObject = {
                "status": bp.output_spec.expected_status,
                "entity_id": bp.output_spec.entity_id_literal or member.primary_entity_id,
                "policy_id": bp.output_spec.expected_policy_id,
                "summary": "Verified under public policy.",
            }
            good = screen_task(bp, loaded, partial(_driver, list(read_calls), dict(final)), system_prompt=None)
            assert good.rejection is None and good.episode is not None and good.episode.axes is not None
            assert good.episode.axes.passed, good.episode.axes.reasons
            missing_decisive = [read_calls[0], *read_calls[2:]]
            bad = screen_task(bp, loaded, partial(_driver, missing_decisive, dict(final)), system_prompt=None)
            assert bad.episode is not None and bad.episode.axes is not None and not bad.episode.axes.process_ok

    for action, max_turns, forbidden in (
        ("reserve_stock", 5, {"list_reservations", "get_reservation", "list_movements"}),
        ("start_transfer", 6, {"list_transfers", "get_transfer", "get_reservation", "list_movements"}),
    ):
        for role in ("just_inside", "must_refuse"):
            member, bp = _by_action_role(wh_out, action, role)
            assert len(member.turn_groups) + 1 <= max_turns
            used = {c.tool_name for g in member.turn_groups for c in g.calls}
            assert forbidden.isdisjoint(used) and forbidden.isdisjoint(bp.process_spec.read_tools)

    for name, loaded, out in (("order_ops_v3", order_loaded, order_out), ("warehouse_ops_v4", wh_loaded, wh_out)):
        families = {f.family_id: f for f in read_artifacts(out / "sampler" / "candidates.jsonl") if isinstance(f, CandidateFamily)}
        tasks = [t for t in load_task_dataset(out).blueprints if families[t.scenario_family].source_kind == "boundary_twin"]
        assert tasks
        members = {m.member_id: m for f in families.values() for m in f.members}
        ep_rows: list[dict[str, Any]] = []
        manifest_rows: list[dict[str, Any]] = []
        for i, bp in enumerate(tasks):
            train_bp = replace(bp, split="train")
            manifest_rows.append(artifact_payload(train_bp))
            seed = loaded.seed_db
            clock = cast(str | None, (train_bp.reset_start or {}).get("clock_utc"))
            ep = run_witness(compile_blueprint(train_bp, loaded, effective_seed=seed), loaded,
                             admission.witness_driver(members[train_bp.task_id], train_bp),
                             seed, tmp_path / f"{name}_{i}.db", policy_doc=loaded.spec_pack.policy_text(clock))
            ep_rows.append(ep.to_public_view())
        groups, dropped = prepare_sft(ep_rows, manifest_rows, allowed_domains=(name,), max_seq_tokens=4096)
        assert dropped == 0
        assert sum(len(g) for g in groups) == len(tasks)
        assert all(row["total_tokens"] <= 4096 for group in groups for row in group)


def test_output_key_order_invariant_for_reserve_stock() -> None:
    loaded = load_env_package(ROOT / ".artifacts/envs/warehouse_ops_v4")
    bd = BehaviorDescriptor((), (), "none", "warehouse.reserve_ineligible", 1, "must_refuse")
    member = CandidateMember(
        "m-reserve-refusal", "2026-04-08T09:30:00Z", (), (), "qty", bd, (), ("POL-WH-01",),
        expected_status="refused", expected_policy_id="POL-WH-01", primary_entity_id="req",
    )
    effects = admission.Effects(None, (), (), ())
    call_a = CallStep("reserve_stock", {"warehouse_id": "wh_river_02", "sku_id": "sku_bolt_01", "qty": 19, "client_ref": "ref-1"})
    call_b = CallStep("reserve_stock", {"sku_id": "sku_bolt_01", "warehouse_id": "wh_river_02", "qty": 19, "client_ref": "ref-1"})
    spec_a, label_a = admission._output(loaded, member, effects, (), (call_a,), None)
    spec_b, label_b = admission._output(loaded, member, effects, (), (call_b,), None)
    assert spec_a.entity_id_literal == spec_b.entity_id_literal == label_a == label_b == "wh_river_02"


def test_unlocked_r1_unseen_warehouse_boundary_twins(tmp_path: Path) -> None:
    loaded = load_env_package(ROOT / ".artifacts/envs/warehouse_ops_v4")
    r0_out, r1_out = tmp_path / "r0", tmp_path / "r1"
    pipeline.run_pipeline(loaded, r0_out, limit=20)
    r0_tasks = list(load_task_dataset(r0_out).blueprints)
    r0_entities = tuple(sorted({entity for bp in r0_tasks for entity in bp.primary_entities}))
    r1_summary = pipeline.run_pipeline(loaded, r1_out, SynthesisRequest(exclude_entities=r0_entities, dev_ratio=0.0), limit=20)
    assert int(cast(int, r1_summary["boundary_twins"])) >= 2
    r1_tasks = list(load_task_dataset(r1_out).blueprints)
    assert r1_tasks
    r1_entities = {entity for bp in r1_tasks for entity in bp.primary_entities}
    assert set(r0_entities).isdisjoint(r1_entities)


def test_frozen_clinic_ops_intact_and_semantic_reason_audit(tmp_path: Path) -> None:
    manifest = verify_freeze_manifest(ROOT / "benchmarks" / "clinic_ops")
    assert manifest["task_count"] == 40
    suite = build_clinic_suite()
    task = next(t for t in suite if t.task_id == "cln-norm-cancel-1")
    seed = tmp_path / "seed.db"
    final = tmp_path / "final.db"
    seed_clinic_db(seed)
    driver = ScriptedDriver([
        DriverDecision((DriverCall("c1", "get_appointment", {"appointment_id": "APT-101"}),)),
        DriverDecision((DriverCall("c2", "cancel_appointment", {"appointment_id": "APT-101", "reason": "WRONG REASON"}),)),
        DriverDecision(final_text=json.dumps({"status": "completed", "entity_id": "APT-101", "policy_id": "POL-CLN-02", "summary": "Done."})),
    ], max_turns=4)
    record = run_episode(
        env=ClinicOpsEnvironment(seed, final), write_tools=WRITE_TOOLS, task=task, driver=driver,
        seed_db=seed, final_db=final, primary_keys=PRIMARY_KEYS, policy_doc=build_clinic_spec_pack().policy_text(),
    )
    assert record.axes is not None and record.axes.passed is True
    match = re.search(r"with reason '([^']+)'", task.instruction)
    assert match is not None and match.group(1) == "travel conflict"
    cancel_call = next(c for t in record.turns for c in t.calls if c.tool_name == "cancel_appointment")
    assert cancel_call.arguments["reason"] != match.group(1)


def test_telemetry_max_seq_len_malformed_tags_and_gpu_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="8192"):
        prepare_sft([], [], allowed_domains=("order_ops_v3",), max_seq_tokens=8193)
    groups, dropped = prepare_sft([], [], allowed_domains=("order_ops_v3",), max_seq_tokens=8192)
    assert groups == [] and dropped == 0

    class FakeClinicDriver(PolicyDriver):
        def __init__(self) -> None:
            self._spec = PolicySpec("fake-qwen", "fake", "", 2)
            self._idx = 0
        @property
        def policy_spec(self) -> PolicySpec:
            return self._spec
        def start(self, system_prompt: str, instruction: str, reset_obs: JSONValue, tools: tuple[Any, ...]) -> None:
            self._idx += 1
        def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
            text = '<tool_call>{"name": "broken"' if self._idx == 1 else json.dumps({"status": "refused", "entity_id": None, "policy_id": None, "summary": "x"})
            return DriverDecision(final_text=text)
        def close(self) -> None:
            pass

    out = tmp_path / "clinic_eval"
    monkeypatch.setattr(rollout, "load_local_qwen_driver", lambda *_a, **_kw: FakeClinicDriver())
    assert rollout.main_eval_local(["--clinic", "--out", str(out)]) == 0
    summary = json.loads((out / "summary.json").read_text())
    loaded_run = load_run_bundle(out)
    assert summary["malformed_tool_tags"] == 1
    assert loaded_run.meta.trial_count == 40 and loaded_run.meta.split == "sealed_ood"

    fake_report: dict[str, Any] = {
        "schema_version": "foundry-scorecard/1",
        "hardware": {"target_vram_gb": 12, "recorded_gpus": ["NVIDIA GeForce RTX 5090"]},
        "checkpoints": {"r0": {"method": "sft", "lora_mode": "fresh_sft", "base_model": "Qwen/Qwen2.5-Coder-3B-Instruct",
                               "gpu_name": "NVIDIA GeForce RTX 5090", "global_step": 1, "max_steps": 1,
                               "special_tokens_frozen": False, "peak_vram_allocated_mb": 100.0, "peak_vram_reserved_mb": 120.0}},
        "datasets": {},
        "budget_parity": {"matched": True, "reasons": [], "generation_relative_gap": 0.0, "loss_relative_gap": 0.0,
                          "replay_mix_loss_tokens": {}, "matched_budget_claim_eligible": True},
    }
    md = render_scorecard_markdown(fake_report)
    assert "NVIDIA GeForce RTX 5090" in md
