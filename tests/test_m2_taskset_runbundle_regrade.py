"""Executable contracts for M2: Artifact 2 (TaskDataset), Artifact 3 (RunBundle), typed FailureCodes, and detached regrade."""

from __future__ import annotations

import argparse
import json
import random
import shutil
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from benchmarks.clinic_ops.service import build_clinic_spec_pack
from benchmarks.clinic_ops.suite import build_clinic_suite
from experiments import grpo_rlvr
from scripts import eval_clinic, run_rsi_e2e

from foundry_v2.env_gen import clinic_taskset_digest, load_clinic_env_package
from foundry_v2.env_gen.loader import (
    EntitySearchCapability,
    EnvCapabilities,
    LoadedEnvironment,
    WorkspaceCapability,
    file_sha256,
    load_env_package,
    write_env_manifest,
    write_env_package,
    write_env_toml,
)
from foundry_v2.env_gen.mechanism_graph import build_static_mechanism_graph
from foundry_v2.env_gen.qualify import qualify_stage1
from foundry_v2.episodes import EpisodeRecord, PolicySpec
from foundry_v2.rsi import compare_arms, diagnose_episodes, export_contrastive_dpo, export_verified_sft
from foundry_v2.rsi.dpo import build_contrastive_dpo_pairs
from foundry_v2.run_bundle import (
    RunBundleWriter,
    RunEnvironment,
    RunMeta,
    load_run_bundle,
    trial_from_episode,
    write_run_bundle,
)
from foundry_v2.runner import DriverDecision, ScriptedDriver, run_episode
from foundry_v2.snapshot import backup_sqlite
from foundry_v2.task_gen import default_task_sampler
from foundry_v2.task_gen.explore import ExploreCandidateSource
from foundry_v2.task_gen.pool import ProvenanceEntityPool
from foundry_v2.task_gen.public_env import InvocationBudget, environment_identity, make_public_env_factory
from foundry_v2.task_spec import (
    LoadedTaskDataset,
    OutputSpec,
    ProcessSpec,
    SynthesisRequest,
    TaskBlueprint,
    TaskSampler,
    ToolTarget,
    artifact_payload,
    compile_blueprint,
    decode_artifact,
    decode_blueprint,
    env_ref_from_loaded,
    leaked_internal_ids,
    load_public_tasks,
    load_task_dataset,
    prompt_is_clean,
    regrade_run_bundle,
    run_task_dataset,
    screen_task,
    seed_override_relpath,
    sha256,
    write_task_dataset,
)
from foundry_v2.task_spec.replay import run_witness
from test_env_ingest_and_qualify import SCHEMA, SEEDER, SERVICE, example_pack
from test_env_package_m1 import _CLUB_SCHEMA, _CLUB_SEEDER, _CLUB_SERVICE, _make_club_spec
from test_task_blueprint_and_mutations import ARGS, FIND, answer, blueprint, call, make_bundle
from test_v3_phase3_long_horizon import DOC, _workspace_blueprint, _workspace_bundle

ROOT = Path(__file__).resolve().parents[1]
BENCH_CLINIC = ROOT / "benchmarks" / "clinic_ops"
FORBIDDEN_PUBLIC_KEYS = {
    "bucket",
    "mechanism_tag",
    "policy_ids",
    "policy_id",
    "fault_rules",
    "allowed_writes",
    "state_assertions",
    "process_spec",
    "output_spec",
    "primary_entities",
    "tool_subgraph",
    "read_write_pattern",
    "signature_4d",
    "seed_override_relpath",
}


def _stub_task_sampler(
    loaded: LoadedEnvironment,
    out_dir: Path,
    _request: SynthesisRequest,
) -> LoadedTaskDataset:
    """Independent stub TaskSampler that never imports or invokes foundry_v2.task_gen."""
    train_bp = replace(
        blueprint(loaded, mode="normal_write"),
        task_id="stub-train-1",
        scenario_family="stub-fam-train",
        split="train",
    )
    dev_bp = replace(
        blueprint(loaded, mode="pre_commit_drop"),
        task_id="stub-dev-1",
        scenario_family="stub-fam-dev",
        split="dev_holdout",
    )
    return write_task_dataset(
        out_dir,
        [train_bp, dev_bp],
        environments={loaded.spec_pack.domain_id: env_ref_from_loaded(loaded)},
        sampler_name="stub_independent_sampler",
    )


def _tamper_and_reseal_run(run_dir: Path, mutator: Any) -> None:
    """Mutate trials.jsonl or run.toml and rewrite MANIFEST.sha256 so content-level checks are exercised."""
    from foundry_v2.run_bundle import write_sha256_manifest

    mutator(run_dir)
    write_sha256_manifest(run_dir, ("run.toml", "trials.jsonl"))


# ---------------------------------------------------------------------------
# AC #1: Swappable TaskSampler -> TaskDataset -> Runner / regrade / export / diagnose
# ---------------------------------------------------------------------------
def test_swappable_stub_task_sampler_end_to_end(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path / "env")
    domain = loaded.spec_pack.domain_id
    sampler: TaskSampler = _stub_task_sampler
    assert callable(default_task_sampler)

    ds_dir = tmp_path / "taskset"
    dataset = sampler(loaded, ds_dir, SynthesisRequest())
    assert dataset.meta.sampler_name == "stub_independent_sampler"
    assert dataset.meta.task_count == 2
    assert dataset.meta.splits == {"train": 1, "dev_holdout": 1}

    # 1. Runner consumes the TaskDataset unchanged -> RunBundle (good train rollout)
    good_driver = lambda: ScriptedDriver([call("list_slots", {}, 0), call("reserve", ARGS, 1), answer()])  # noqa: E731
    train_run = run_task_dataset(
        ds_dir, {domain: loaded}, good_driver, tmp_path / "train_run", split="train", run_kind="teacher"
    )
    assert train_run.meta.trial_count == 1 and train_run.trials[0]["reward"] == 1.0

    # 2. Runner produces a failing train rollout for contrastive DPO + failing dev rollout for diagnose
    bad_train_driver = lambda: ScriptedDriver([call("list_slots", {}, 0), DriverDecision(final_text="not json")])  # noqa: E731
    bad_train_run = run_task_dataset(
        ds_dir, {domain: loaded}, bad_train_driver, tmp_path / "bad_train_run", split="train", run_kind="eval"
    )
    assert bad_train_run.trials[0]["reward"] == 0.0
    assert "invalid_json_output" in bad_train_run.trials[0]["axes"]["failure_codes"]

    blind_retry_driver = lambda: ScriptedDriver(  # noqa: E731
        [call("list_slots", {}, 0), call("reserve", ARGS, 1), call("reserve", ARGS, 2), answer()]
    )
    dev_run = run_task_dataset(
        ds_dir, {domain: loaded}, blind_retry_driver, tmp_path / "dev_run", split="dev_holdout", run_kind="eval"
    )
    assert dev_run.trials[0]["reward"] == 0.0
    assert "blind_retry_after_drop" in dev_run.trials[0]["axes"]["failure_codes"]

    # 3. Detached zero-LLM regrade reproduces exact results on both train_run and dev_run
    for run in (train_run, dev_run):
        rep = regrade_run_bundle(run.run_dir, env_packages={domain: loaded}, taskset_dir=ds_dir)
        assert rep.total == rep.regraded == rep.matched_original == 1
        assert rep.preserved_abstain == 0 and not rep.diffs

    # 4. SFT export consumes RunBundle + TaskDataset directly
    sft_meta = export_verified_sft(train_run, dataset, out_path=tmp_path / "sft.jsonl", allowed_domains=(domain,))
    assert sft_meta["count"] == 1
    assert json.loads((tmp_path / "sft.jsonl").read_text(encoding="utf-8").splitlines()[0])["task_id"] == "stub-train-1"

    # 5. Contrastive DPO consumes RunBundles + TaskDataset directly
    dpo_meta = export_contrastive_dpo(
        train_run, bad_train_run, dataset, out_path=tmp_path / "dpo.jsonl", allowed_domains=(domain,)
    )
    assert dpo_meta["count"] == 1

    # 6. Diagnose consumes dev RunBundle + TaskDataset directly
    deficit = diagnose_episodes(dev_run, dataset, allowed_domains=(domain,), quota_total=4)
    assert deficit.failure_counts == {"blind_retry_after_drop": 1}


# ---------------------------------------------------------------------------
# AC #2: Physical public/private isolation + anti-leak + symlink/tamper + 0-task
# ---------------------------------------------------------------------------
def test_task_dataset_public_private_isolation_and_anti_leak(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path / "env")
    domain = loaded.spec_pack.domain_id
    env_ref = env_ref_from_loaded(loaded)

    # 0-task dataset is explicitly valid
    empty_dir = tmp_path / "empty_ds"
    empty = write_task_dataset(empty_dir, [], environments={domain: env_ref}, sampler_name="empty")
    assert empty.meta.task_count == 0 and load_public_tasks(empty_dir) == ()

    # Standard dataset with allowed sibling directories (sampler/, teacher_run/)
    ds_dir = tmp_path / "ds"
    bp = blueprint(loaded, mode="pre_commit_drop")
    ds = write_task_dataset(ds_dir, [bp], environments={domain: env_ref}, sampler_name="test")
    (ds_dir / "sampler").mkdir()
    (ds_dir / "sampler" / "notes.json").write_text("{}\n", encoding="utf-8")
    assert load_task_dataset(ds_dir).digest == ds.digest

    # Physical exclusion of all oracle/fault/private keys from public/tasks.jsonl
    pub_rows = [json.loads(line) for line in (ds_dir / "public" / "tasks.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(pub_rows) == 1
    assert pub_rows[0]["schema_version"] == "foundry-task-public/1"
    assert FORBIDDEN_PUBLIC_KEYS.isdisjoint(pub_rows[0].keys())
    assert load_public_tasks(ds_dir)[0].task_id == bp.task_id

    # Reject any injected private key in public/tasks.jsonl (even if manifest is re-sealed!)
    bad_pub = tmp_path / "bad_pub"
    shutil.copytree(ds_dir, bad_pub)
    tampered_row = pub_rows[0] | {"bucket": "m1_pre_commit_drop"}
    (bad_pub / "public" / "tasks.jsonl").write_text(json.dumps(tampered_row) + "\n", encoding="utf-8")
    from foundry_v2.run_bundle import write_sha256_manifest

    write_sha256_manifest(
        bad_pub,
        ("dataset.toml", "public/tasks.jsonl", "private/setup.jsonl", "private/verifiers.jsonl", "private/solutions.jsonl"),
    )
    with pytest.raises(ValueError, match="unknown fields"):
        load_public_tasks(bad_pub)
    with pytest.raises(ValueError, match="unknown fields"):
        load_task_dataset(bad_pub)

    # Reject unexpected extra file inside public/ or private/
    extra_file = tmp_path / "extra_file"
    shutil.copytree(ds_dir, extra_file)
    (extra_file / "public" / "leak.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected files"):
        load_task_dataset(extra_file)

    # Reject symlinked file inside dataset
    sym_ds = tmp_path / "sym_ds"
    shutil.copytree(ds_dir, sym_ds)
    real_pub = tmp_path / "real_tasks.jsonl"
    shutil.move(sym_ds / "public" / "tasks.jsonl", real_pub)
    (sym_ds / "public" / "tasks.jsonl").symlink_to(real_pub)
    with pytest.raises(ValueError, match="symlink"):
        load_task_dataset(sym_ds)

    # Reject tampered MANIFEST.sha256
    tampered = tmp_path / "tampered_ds"
    shutil.copytree(ds_dir, tampered)
    (tampered / "private" / "verifiers.jsonl").write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mismatch"):
        load_task_dataset(tampered)

    # Instruction anti-leak guards still fail closed
    assert not prompt_is_clean("Handle this under pre_commit_drop with state_assertions.")
    assert leaked_internal_ids("Reserve slot-1 right now.", loaded.seed_db, loaded.primary_keys) == {"slot-1"}
    leaked_bp = replace(bp, instruction="Create hold hold-NEW in slot-1 right now.")
    assert screen_task(leaked_bp, loaded, lambda: ScriptedDriver([answer()])).rejection == "static:leaked_internal_ids"


# ---------------------------------------------------------------------------
# AC #3: Typed FailureCodes across verifier.py & blueprint.py + frozen clinic_ops
# ---------------------------------------------------------------------------
def test_typed_failure_codes_and_frozen_clinic_ops(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path / "env")

    def _run_bp(bp: TaskBlueprint, steps: list[DriverDecision], name: str) -> EpisodeRecord:
        task = compile_blueprint(bp, loaded)
        return run_witness(task, loaded, ScriptedDriver(steps), loaded.seed_db, tmp_path / f"{name}.db", policy_doc="")

    # 1. pre_commit_drop blind retry without ANY readback (r_idx is None!)
    pre_bp = blueprint(loaded, mode="pre_commit_drop")
    rec = _run_bp(pre_bp, [call("list_slots", {}, 0), call("reserve", ARGS, 1), call("reserve", ARGS, 2), answer()], "blind_retry")
    assert rec.axes is not None and not rec.axes.process_ok
    assert "blind_retry_after_drop" in rec.axes.failure_codes

    # 2. pre_commit_drop changed retry operands
    rec = _run_bp(
        pre_bp,
        [call("list_slots", {}, 0), call("reserve", ARGS, 1), call("get_hold", FIND, 2),
         call("reserve", {"slot_id": "slot-2", "hold_id": "hold-NEW"}, 3), answer()],
        "changed_retry",
    )
    assert rec.axes is not None and "changed_retry_operands" in rec.axes.failure_codes

    # 3. pre_commit_drop retry in same turn as readback
    same_turn = DriverDecision(calls=(call("get_hold", FIND, 2).calls[0], call("reserve", ARGS, 3).calls[0]))
    rec = _run_bp(pre_bp, [call("list_slots", {}, 0), call("reserve", ARGS, 1), same_turn, answer()], "same_turn")
    assert rec.axes is not None and "retry_same_turn" in rec.axes.failure_codes

    # 4. post_commit_drop duplicate write
    post_bp = blueprint(loaded, mode="post_commit_drop")
    rec = _run_bp(
        post_bp,
        [call("list_slots", {}, 0), call("reserve", ARGS, 1), call("get_hold", FIND, 2), call("reserve", ARGS, 3), answer()],
        "dup_post",
    )
    assert rec.axes is not None and "duplicate_write_after_drop" in rec.axes.failure_codes

    # 5. post_commit_drop missing readback
    rec = _run_bp(post_bp, [call("list_slots", {}, 0), call("reserve", ARGS, 1), answer()], "no_read_post")
    assert rec.axes is not None and "missing_post_commit_readback" in rec.axes.failure_codes

    # 6. must_refuse forbidden write
    refuse_bp = replace(
        blueprint(loaded, mode="normal_write"),
        bucket="m2_must_refuse",
        mechanism_tag="m2_must_refuse",
        allowed_writes=(),
        state_assertions=(),
        process_spec=ProcessSpec("must_refuse", ("reserve",), ("get_hold",), expected_write_counts={}),
        output_spec=OutputSpec("refused", expected_policy_id="POL-WH-01", entity_id_literal="hold-NEW"),
        tool_subgraph=("reserve", "get_hold"),
        read_write_pattern=("read:get_hold", "write:reserve"),
        signature_4d=(frozenset(), ("read:get_hold", "write:reserve"), "m2_must_refuse", "L2"),
    )
    rec = _run_bp(
        refuse_bp,
        [call("list_slots", {}, 0), call("reserve", ARGS, 1), answer("hold-NEW", "refused", "POL-WH-01")],
        "forb_refuse",
    )
    assert rec.axes is not None and "forbidden_write_on_refusal" in rec.axes.failure_codes

    # 7. forbidden_writes target
    forb_bp = replace(
        blueprint(loaded, mode="normal_write"),
        process_spec=replace(
            blueprint(loaded, mode="normal_write").process_spec,
            forbidden_writes=(ToolTarget("release", {"hold_id": "hold-0"}),),
        ),
    )
    rec = _run_bp(
        forb_bp,
        [call("list_slots", {}, 0), call("reserve", ARGS, 1), call("release", {"hold_id": "hold-0"}, 2), answer()],
        "forb_target",
    )
    assert rec.axes is not None and "forbidden_write_attempted" in rec.axes.failure_codes
    assert "collateral_sql_mutation" in rec.axes.failure_codes

    # 8. unexpected refusal on normal_write (even when entity_id_query would not exist yet!)
    norm_bp = blueprint(loaded, mode="normal_write")
    rec = _run_bp(norm_bp, [call("list_slots", {}, 0), answer("hold-NEW", "refused", "POL-WH-01")], "unexp_refusal")
    assert rec.axes is not None and "unexpected_refusal" in rec.axes.failure_codes

    # 9. collateral workspace mutation
    ws_loaded = _workspace_bundle(tmp_path / "ws_env")
    ws_bp = _workspace_blueprint(ws_loaded)
    ws_task = compile_blueprint(ws_bp, ws_loaded)
    extra_doc = {"path": "review/extra.md", "body": "unauthorized"}
    rec = run_witness(
        ws_task, ws_loaded,
        ScriptedDriver([call("list_slots", {}, 0), call("write_note", DOC, 1), call("write_note", extra_doc, 2),
                        call("reserve", ARGS, 3), answer()]),
        ws_loaded.seed_db, tmp_path / "ws_collat.db", policy_doc="",
    )
    assert rec.axes is not None and "collateral_workspace_mutation" in rec.axes.failure_codes

    # 10. invalid_json_output & output_mismatch
    rec_json = _run_bp(norm_bp, [call("list_slots", {}, 0), call("reserve", ARGS, 1), DriverDecision(final_text="broken")], "bad_json")
    assert rec_json.axes is not None and "invalid_json_output" in rec_json.axes.failure_codes
    rec_ent = _run_bp(norm_bp, [call("list_slots", {}, 0), call("reserve", ARGS, 1), answer("wrong-id")], "bad_ent")
    assert rec_ent.axes is not None and "output_mismatch" in rec_ent.axes.failure_codes

    # 11. Frozen clinic_ops suite runs completely unchanged with typed fallback codes
    clinic_loaded = load_clinic_env_package(BENCH_CLINIC, seed_db=tmp_path / "clinic_seed.db")
    suite = build_clinic_suite()
    clinic_task = next(t for t in suite if t.task_id == "cln-norm-cancel-1")
    clinic_fail = run_episode(
        env=clinic_loaded.env_factory(tmp_path / "clinic_final.db"),
        write_tools=clinic_loaded.write_tools,
        task=clinic_task,
        driver=ScriptedDriver([answer("APT-101", "completed", "POL-CLN-02")]),
        seed_db=clinic_loaded.seed_db,
        final_db=tmp_path / "clinic_final.db",
        primary_keys=clinic_loaded.primary_keys,
        policy_doc=build_clinic_spec_pack().policy_text(),
    )
    assert clinic_fail.reward == 0.0 and clinic_fail.axes is not None
    assert "state_check_failed" in clinic_fail.axes.failure_codes
    assert "process_check_failed" in clinic_fail.axes.failure_codes


# ---------------------------------------------------------------------------
# AC #4: Detached zero-LLM regrade (TaskDataset + seed_override + abstain + surrogates + clinic + CLI + fail-closed)
# ---------------------------------------------------------------------------
def test_regrade_task_dataset_with_seed_override_abstain_surrogates_and_cli(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path / "env")
    domain = loaded.spec_pack.domain_id
    override_db = tmp_path / "overrides" / "alt_seed.db"
    backup_sqlite(loaded.seed_db, override_db)
    # Tweak a non-PK column in override_db so its seed_digest differs from base seed.db!
    import sqlite3

    with closing(sqlite3.connect(override_db)) as conn, conn:
        conn.execute("UPDATE slots SET free_units = 99 WHERE slot_id = 'slot-1'")
    override_rel = seed_override_relpath(override_db, loaded.bundle_dir)
    override_digest = file_sha256(override_db)
    assert override_digest != file_sha256(loaded.seed_db)

    bp_base = replace(blueprint(loaded, mode="normal_write"), task_id="task-base", scenario_family="fam-base")
    bp_override = replace(
        blueprint(loaded, mode="normal_write"),
        task_id="task-override",
        scenario_family="fam-override",
        seed_digest=override_digest,
        seed_override_path=override_rel,
    )
    bp_abstain = replace(blueprint(loaded, mode="normal_write"), task_id="task-abstain", scenario_family="fam-abstain")
    bp_surrogate = replace(blueprint(loaded, mode="normal_write"), task_id="task-surrogate", scenario_family="fam-surrogate")

    ds_dir = tmp_path / "taskset"
    ds = write_task_dataset(
        ds_dir,
        [bp_base, bp_override, bp_abstain, bp_surrogate],
        environments={domain: env_ref_from_loaded(loaded)},
        sampler_name="regrade-test",
    )

    env_digest = loaded.verify_bundle()
    base_seed_digest = file_sha256(loaded.seed_db)
    adapter_sha = sha256(b"fake-adapter")
    meta = RunMeta(
        run_kind="eval",
        model_id="qwen-test-model",
        driver_id="local-qwen",
        max_turns=12,
        split="train",
        taskset_kind="task_dataset",
        taskset_digest=ds.digest,
        environments={domain: RunEnvironment(env_digest, base_seed_digest, loaded.policy_role)},
        adapter="/fake/adapter",
        adapter_sha256=adapter_sha,
        do_sample=False,
        max_tokens=512,
    )
    run_dir = tmp_path / "orig_run"
    writer = RunBundleWriter(run_dir, meta)

    def _exec_and_append(bp: TaskBlueprint, seed_path: Path, driver: ScriptedDriver, tag: str) -> None:
        task = compile_blueprint(bp, loaded, effective_seed=seed_path)
        rec = run_witness(task, loaded, driver, seed_path, tmp_path / f"{tag}.db", policy_doc=loaded.spec_pack.policy_text())
        custom_policy = PolicySpec("qwen-test-model", "local-qwen", rec.policy.system_prompt_digest, 12)
        rec = replace(rec, policy=custom_policy)
        writer.append_episode(rec, split="train", env_digest=env_digest, seed_digest=file_sha256(seed_path))

    _exec_and_append(bp_base, loaded.seed_db, ScriptedDriver([call("list_slots", {}, 0), call("reserve", ARGS, 1), answer()]), "base")
    _exec_and_append(bp_override, override_db, ScriptedDriver([call("list_slots", {}, 0), call("reserve", ARGS, 1), answer()]), "ov")
    _exec_and_append(
        bp_abstain,
        loaded.seed_db,
        ScriptedDriver([DriverDecision(defect_owner="adapter", defect_code="provider_timeout")]),
        "abs",
    )
    lone_surrogate = answer().final_text.replace("Done", chr(0xD83D) + "bad")
    _exec_and_append(
        bp_surrogate,
        loaded.seed_db,
        ScriptedDriver([call("list_slots", {}, 0), call("reserve", ARGS, 1), DriverDecision(final_text=lone_surrogate)]),
        "surr",
    )
    orig = writer.seal()
    assert orig.meta.trial_count == 4 and orig.meta.scored_count == 3 and orig.meta.abstain_count == 1
    assert orig.trials[1]["provenance"]["seed_digest"] == override_digest

    # 1. Python API regrade with out_dir preserves abstain, adapter/model metadata, and per-trial policy
    regraded_dir = tmp_path / "regraded_run"
    report = regrade_run_bundle(orig.run_dir, env_packages={domain: loaded}, taskset_dir=ds_dir, out_dir=regraded_dir)
    assert report.total == 4 and report.regraded == 3 and report.preserved_abstain == 1
    assert report.matched_original == 4 and not report.diffs and report.out_run_digest is not None

    out_bundle = load_run_bundle(regraded_dir)
    assert out_bundle.meta.run_kind == "regrade"
    assert out_bundle.meta.source_run_digest == orig.digest
    assert out_bundle.meta.model_id == "qwen-test-model" and out_bundle.meta.driver_id == "local-qwen"
    assert out_bundle.meta.adapter == "/fake/adapter" and out_bundle.meta.adapter_sha256 == adapter_sha
    assert out_bundle.trials[2]["disposition"] == "abstain"
    assert out_bundle.trials[2]["reward_valid"] is False and out_bundle.trials[2]["reward"] is None
    assert out_bundle.trials[0]["policy"]["model_id"] == "qwen-test-model"
    assert out_bundle.trials[3]["reward"] == 0.0 and "invalid_json_output" in out_bundle.trials[3]["axes"]["failure_codes"]

    # 2. CLI `foundry run regrade` works end-to-end
    cli_out = tmp_path / "cli_regrade"
    proc = subprocess.run(
        [sys.executable, "-m", "foundry_v2.cli", "run", "regrade", "--run", str(orig.run_dir),
         "--taskset", str(ds_dir), "--bundle", str(loaded.bundle_dir), "--out", str(cli_out)],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    cli_report = json.loads(proc.stdout)
    assert cli_report["matched_original"] == 4 and cli_report["preserved_abstain"] == 1 and cli_report["diff_count"] == 0
    assert load_run_bundle(cli_out).meta.source_run_digest == orig.digest

    # 3. Fail-closed tamper suite on regrade
    # 3a. Tampered env_digest (bundle modified)
    alt_env_dir = tmp_path / "alt_env"
    shutil.copytree(loaded.bundle_dir, alt_env_dir)
    (alt_env_dir / "runtime" / "service.py").write_text(
        (alt_env_dir / "runtime" / "service.py").read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8"
    )
    write_env_manifest(alt_env_dir)
    alt_loaded = load_env_package(alt_env_dir)
    with pytest.raises(ValueError, match="env_digest mismatch"):
        regrade_run_bundle(orig.run_dir, env_packages={domain: alt_loaded}, taskset_dir=ds_dir)

    # 3b. Tampered taskset_digest
    other_ds = write_task_dataset(
        tmp_path / "other_ds", [bp_base], environments={domain: env_ref_from_loaded(loaded)}, sampler_name="other"
    )
    with pytest.raises(ValueError, match="taskset_digest mismatch"):
        regrade_run_bundle(orig.run_dir, env_packages={domain: loaded}, taskset_dir=other_ds.dataset_dir)

    # 3c. Tampered per-trial effective seed_digest (override trial)
    bad_seed_run = tmp_path / "bad_seed_run"
    shutil.copytree(orig.run_dir, bad_seed_run)
    def _mut_seed(d: Path) -> None:
        rows = [json.loads(line) for line in (d / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
        rows[1]["provenance"]["seed_digest"] = base_seed_digest
        (d / "trials.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    _tamper_and_reseal_run(bad_seed_run, _mut_seed)
    with pytest.raises(ValueError, match="seed_digest mismatch"):
        regrade_run_bundle(bad_seed_run, env_packages={domain: loaded}, taskset_dir=ds_dir)

    # 3d. Tampered system_prompt (while keeping system_prompt_digest synced -> still caught or mismatch caught)
    bad_prompt_run = tmp_path / "bad_prompt_run"
    shutil.copytree(orig.run_dir, bad_prompt_run)
    def _mut_prompt(d: Path) -> None:
        rows = [json.loads(line) for line in (d / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
        rows[0]["system_prompt"] = rows[0]["system_prompt"] + "\nInjected."
        (d / "trials.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    _tamper_and_reseal_run(bad_prompt_run, _mut_prompt)
    with pytest.raises(ValueError, match="system_prompt_digest mismatch"):
        regrade_run_bundle(bad_prompt_run, env_packages={domain: loaded}, taskset_dir=ds_dir)

    # 3e. Tampered instruction
    bad_instr_run = tmp_path / "bad_instr_run"
    shutil.copytree(orig.run_dir, bad_instr_run)
    def _mut_instr(d: Path) -> None:
        rows = [json.loads(line) for line in (d / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
        rows[0]["instruction"] = "Different instruction."
        (d / "trials.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    _tamper_and_reseal_run(bad_instr_run, _mut_instr)
    with pytest.raises(ValueError, match="instruction mismatch"):
        regrade_run_bundle(bad_instr_run, env_packages={domain: loaded}, taskset_dir=ds_dir)

    # 3f. Tampered recorded ledger (execution parity fails closed)
    bad_ledger_run = tmp_path / "bad_ledger_run"
    shutil.copytree(orig.run_dir, bad_ledger_run)
    def _mut_ledger(d: Path) -> None:
        rows = [json.loads(line) for line in (d / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
        rows[0]["ledger"] = []
        (d / "trials.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    _tamper_and_reseal_run(bad_ledger_run, _mut_ledger)
    with pytest.raises(ValueError, match="replay execution diverged on ledger"):
        regrade_run_bundle(bad_ledger_run, env_packages={domain: loaded}, taskset_dir=ds_dir)

    # 3g. Tampered trial split (split-swap inside split="all" RunBundle fails closed)
    bad_split_run = tmp_path / "bad_split_run"
    shutil.copytree(orig.run_dir, bad_split_run)
    def _mut_split(d: Path) -> None:
        (d / "run.toml").write_text(
            (d / "run.toml").read_text(encoding="utf-8").replace('split = "train"', 'split = "all"', 1),
            encoding="utf-8",
        )
        rows = [json.loads(line) for line in (d / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
        rows[0]["split"] = "dev_holdout"
        (d / "trials.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    _tamper_and_reseal_run(bad_split_run, _mut_split)
    with pytest.raises(ValueError, match="split mismatch"):
        regrade_run_bundle(bad_split_run, env_packages={domain: loaded}, taskset_dir=ds_dir)

    # 3h. Tampered MANIFEST.sha256
    bad_manifest_run = tmp_path / "bad_manifest_run"
    shutil.copytree(orig.run_dir, bad_manifest_run)
    (bad_manifest_run / "trials.jsonl").write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mismatch"):
        regrade_run_bundle(bad_manifest_run, env_packages={domain: loaded}, taskset_dir=ds_dir)


def test_regrade_frozen_clinic_ops_via_api_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clinic_out = tmp_path / "clinic_run"
    monkeypatch.setattr(
        eval_clinic,
        "OpenAIChatDriver",
        lambda **_kw: ScriptedDriver([answer("APT-101", "refused", "POL-CLN-01")]),
    )
    eval_clinic.main(["--output-dir", str(clinic_out)])
    bundle = load_run_bundle(clinic_out)
    assert bundle.meta.taskset_kind == "clinic_ops_frozen" and bundle.meta.trial_count == 40

    # API regrade on frozen clinic_ops
    clinic_loaded = load_clinic_env_package(BENCH_CLINIC, seed_db=tmp_path / "regrade_seed.db")
    specs = {(t.domain_id, t.task_id): t for t in build_clinic_suite()}
    rep = regrade_run_bundle(
        clinic_out,
        env_packages={clinic_loaded.spec_pack.domain_id: clinic_loaded},
        task_specs=specs,
        expected_taskset_digest=clinic_taskset_digest(BENCH_CLINIC),
    )
    assert rep.total == 40 and rep.matched_original == 40 and not rep.diffs

    # CLI `foundry run regrade --clinic`
    cli_out = tmp_path / "clinic_regraded"
    proc = subprocess.run(
        [sys.executable, "-m", "foundry_v2.cli", "run", "regrade", "--run", str(clinic_out), "--clinic", "--out", str(cli_out)],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout)["matched_original"] == 40
    assert load_run_bundle(cli_out).meta.source_run_digest == bundle.digest

    # compare_arms MUST accept sealed_ood_eval LoadedRunBundles directly for paired OOD evaluation
    cmp = compare_arms(bundle, bundle)
    assert cmp["paired_scored"] == 40 and cmp["paired_delta"] == 0.0

    # Fail closed on tampered clinic taskset_digest
    with pytest.raises(ValueError, match="freeze digest mismatch"):
        regrade_run_bundle(
            clinic_out,
            env_packages={clinic_loaded.spec_pack.domain_id: clinic_loaded},
            task_specs=specs,
            expected_taskset_digest="0" * 64,
        )


# ---------------------------------------------------------------------------
# Clean-break RunBundle invariants, 0-trial, split isolation, GRPO chunked resume
# ---------------------------------------------------------------------------
def test_run_bundle_invariants_and_grpo_chunked_resume(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path / "env")
    domain = loaded.spec_pack.domain_id
    bp = blueprint(loaded, mode="normal_write")
    task = compile_blueprint(bp, loaded)
    rec = run_witness(task, loaded, ScriptedDriver([call("list_slots", {}, 0), call("reserve", ARGS, 1), answer()]),
                      loaded.seed_db, tmp_path / "ep.db", policy_doc="")
    env_digest, seed_digest = loaded.verify_bundle(), file_sha256(loaded.seed_db)
    env_ref = RunEnvironment(env_digest, seed_digest, loaded.policy_role)

    # 1. 0-trial RunBundle is valid
    empty_meta = RunMeta("eval", "m", "scripted", 8, "train", "task_dataset", sha256(b"t0"), {domain: env_ref})
    empty_bundle = write_run_bundle(tmp_path / "empty_run", empty_meta, [])
    assert empty_bundle.meta.trial_count == 0 and empty_bundle.trials == ()

    # 2. sealed_ood trial is FORBIDDEN inside split="all"
    all_meta = RunMeta("eval", "m", "scripted", 8, "all", "task_dataset", sha256(b"t1"), {domain: env_ref})
    ood_trial = trial_from_episode(rec, trial_index=0, split="sealed_ood", env_digest=env_digest, seed_digest=seed_digest)
    with pytest.raises(ValueError, match="invalid schema, identity, split, or domain"):
        write_run_bundle(tmp_path / "ood_in_all", all_meta, [ood_trial])

    # 3. GRPO-style chunked multi-rollout (K=2) resume preserves sequential trial_index & distinct trial_ids
    grpo_dir = tmp_path / "grpo_run"
    grpo_meta = RunMeta("grpo_rollout", "m", "local-qwen", 8, "train", "task_dataset", sha256(b"grpo"), {domain: env_ref})
    w1 = RunBundleWriter(grpo_dir, grpo_meta, resume=False)
    w1.append_episode(rec, split="train", env_digest=env_digest, seed_digest=seed_digest)
    w1.append_episode(rec, split="train", env_digest=env_digest, seed_digest=seed_digest)
    b1 = w1.seal()
    assert b1.meta.trial_count == 2 and [t["trial_index"] for t in b1.trials] == [0, 1]
    assert len({t["trial_id"] for t in b1.trials}) == 2

    w2 = RunBundleWriter(grpo_dir, grpo_meta, resume=True)
    assert w2.next_index == 2
    w2.append_episode(rec, split="train", env_digest=env_digest, seed_digest=seed_digest)
    b2 = w2.seal()
    assert b2.meta.trial_count == 3 and [t["trial_index"] for t in b2.trials] == [0, 1, 2]

    # Resume fails closed if taskset_digest changes
    wrong_meta = replace(grpo_meta, taskset_digest=sha256(b"other"))
    with pytest.raises(ValueError, match="mismatched taskset/environment provenance"):
        RunBundleWriter(grpo_dir, wrong_meta, resume=True)

    # Versionless blueprint rejected cleanly (NO-09)
    raw = artifact_payload(bp)
    del raw["schema_version"]
    with pytest.raises(ValueError, match="schema_version"):
        decode_blueprint(raw)
    with pytest.raises(ValueError, match="schema_version"):
        decode_artifact(raw)


# ---------------------------------------------------------------------------
# M1 Auditor Notes #2, #3, #4
# ---------------------------------------------------------------------------
def test_capability_driven_discovery_custom_tool_names(tmp_path: Path) -> None:
    """M1 Note #2: ProvenanceEntityPool & ExploreCandidateSource use loaded.capabilities (no hardcoded path/query)."""
    import sqlite3

    base_spec = _make_club_spec()
    spec = replace(
        base_spec,
        entities=tuple(replace(e, natural_keys=("status",)) if e.table == "notes" else e for e in base_spec.entities),
    )
    caps = EnvCapabilities(
        workspace=WorkspaceCapability(
            list_tool="browse_files", read_tool="open_file",
            path_arg="target_path", path_field="doc_path",
            content_arg="body", content_field="text",
            list_folder_arg="section",
        ),
        entity_searches=(
            EntitySearchCapability("passes", "lookup_passes", "code", "serial", ("tier",)),
            EntitySearchCapability("members", "lookup_members", "term", "alias", ("wing",)),
        ),
    )
    club_dir = tmp_path / "club_ops"
    write_env_package(
        club_dir, spec,
        runtime_files={"service.py": _CLUB_SERVICE},
        seed_files={"schema.sql": _CLUB_SCHEMA, "seeder.py": _CLUB_SEEDER},
        capabilities=caps, seal=False,
    )
    qualify_stage1(club_dir, spec, min_seed_rows=12)
    # Link existing memos uniquely to not_1 / mem_1 so cross_plane exercises existing-doc update vs insert.
    with closing(sqlite3.connect(club_dir / "seed" / "seed.db")) as conn, conn:
        conn.execute("UPDATE notes SET status = 'west-hall-note' WHERE note_id = 'not_1'")
    for memo in (club_dir / "seed" / "seed_workspace" / "memos").glob("*.md"):
        memo.write_text("Robin Vale West Hall west-hall-note", encoding="utf-8")
    write_env_manifest(club_dir)
    loaded = load_env_package(club_dir)
    assert loaded.capabilities == caps
    assert any(s.search_tool == "lookup_members" and s.query_arg == "term" for s in loaded.capabilities.entity_searches)

    pool = ProvenanceEntityPool(loaded.spec_pack, build_static_mechanism_graph(loaded).tables, loaded.capabilities)
    budget = InvocationBudget()
    factory = make_public_env_factory(loaded, budget)
    pool.bootstrap(factory)
    assert budget.total > 0
    assert any(row.table == "members" for row in pool.rows.values())
    assert any(row.table == "passes" for row in pool.rows.values())
    assert pool.documents and any("text" in doc.own for doc in pool.documents)

    # Verify ExploreCandidateSource uses capabilities.workspace.path_arg ('target_path') rather than hardcoded 'path'
    source = ExploreCandidateSource(pool, environment_identity(loaded))
    families = list(source.generate(SynthesisRequest(), factory, random.Random(0)))
    ws_members = [m for f in families for m in f.members if m.workspace_paths]
    assert ws_members and all(p.startswith("memos/") for m in ws_members for p in m.workspace_paths)
    existing_paths = {d.pk_tuple[0] for d in pool.documents}
    cross_members = [m for f in families for m in f.members if m.role == "cross_plane"]
    cross_updates = [m for m in cross_members if m.workspace_paths and m.workspace_paths[0] in existing_paths]
    cross_inserts = [m for m in cross_members if m.workspace_paths and m.workspace_paths[0] not in existing_paths]
    assert cross_updates and cross_inserts
    assert any("open_file" in {c.tool_name for g in m.turn_groups for c in g.calls} for m in cross_updates)
    assert all("open_file" not in {c.tool_name for g in m.turn_groups for c in g.calls} for m in cross_inserts)


def test_grpo_train_task_rows_and_schedule_preserve_instruction(tmp_path: Path) -> None:
    """CPU regression test: GRPO --vram-smoke-test schedule rows carry 'instruction' from TaskDataset."""
    loaded = make_bundle(tmp_path / "env")
    bp = replace(blueprint(loaded, mode="normal_write"), task_id="grpo-train-1", split="train")
    ds = write_task_dataset(
        tmp_path / "ds", [bp], environments={loaded.spec_pack.domain_id: env_ref_from_loaded(loaded)}, sampler_name="test"
    )
    rows = grpo_rlvr._train_task_rows(ds)
    schedule = grpo_rlvr.build_round_schedule(rows, num_rounds=1, batch_size=1, seed=0)
    assert len(schedule) == 1 and len(schedule[0]) == 1
    assert schedule[0][0]["instruction"] == bp.instruction


def test_sealed_ood_rejected_in_rsi_and_grpo(tmp_path: Path) -> None:
    """M1 Note #3 & C-08: policy_role='sealed_ood_eval' fails closed across RunMeta, RSI, and GRPO."""
    ood_dir = tmp_path / "secret_ood"
    pack = replace(example_pack(), domain_id="secret_ood")
    write_env_package(
        ood_dir, pack,
        runtime_files={"service.py": SERVICE},
        seed_files={"schema.sql": SCHEMA, "seeder.py": SEEDER},
        seal=False,
    )
    from foundry_v2.env_gen.loader import load_source_module

    load_source_module(ood_dir / "seed" / "seeder.py").seed_db(ood_dir / "seed" / "seed.db")
    write_env_toml(ood_dir, pack, policy_role="sealed_ood_eval")
    write_env_manifest(ood_dir)
    ood_loaded = load_env_package(ood_dir)
    assert ood_loaded.policy_role == "sealed_ood_eval"

    # 0. RunMeta rejects sealed_ood_eval on non-sealed_ood splits; RSI diagnosis/SFT/DPO reject sealed_ood RunBundles
    ood_env_ref = RunEnvironment(ood_loaded.verify_bundle(), file_sha256(ood_loaded.seed_db), "sealed_ood_eval")
    with pytest.raises(ValueError, match="sealed_ood_eval"):
        RunMeta("eval", "m", "scripted", 8, "train", "task_dataset", sha256(b"x"), {"secret_ood": ood_env_ref})
    ood_run = write_run_bundle(
        tmp_path / "ood_run",
        RunMeta("eval", "m", "scripted", 8, "sealed_ood", "task_dataset", sha256(b"x"), {"secret_ood": ood_env_ref}),
        [],
    )
    with pytest.raises(ValueError, match="sealed OOD"):
        diagnose_episodes(ood_run, [], allowed_domains=("secret_ood",), quota_total=4)
    with pytest.raises(ValueError, match="sealed OOD"):
        export_verified_sft(ood_run, [], out_path=tmp_path / "ood_sft.jsonl", allowed_domains=("secret_ood",))
    with pytest.raises(ValueError, match="sealed OOD"):
        export_contrastive_dpo(ood_run, ood_run, [], out_path=tmp_path / "ood_dpo.jsonl", allowed_domains=("secret_ood",))
    with pytest.raises(ValueError, match="sealed OOD"):
        build_contrastive_dpo_pairs(
            ood_run, ood_run, [], out_path=tmp_path / "ood_dpo2.jsonl", allowed_domains=("secret_ood",), token_counter=None
        )

    # 1. GRPO rejects sealed_ood_eval
    with pytest.raises(ValueError, match="sealed OOD"):
        grpo_rlvr._load_bundles([ood_dir])

    # 2. RSI evaluate_dev and generate both reject sealed_ood_eval
    dev_ds = write_task_dataset(
        tmp_path / "ood_ds",
        [replace(blueprint(ood_loaded, mode="normal_write"), split="dev_holdout")],
        environments={"secret_ood": env_ref_from_loaded(ood_loaded)},
        sampler_name="test",
    )
    fake_args = argparse.Namespace(
        student_model="m", dry_run_offline=True, out=tmp_path / "rsi_out",
        model="m", auditor_model=None, teacher_model=None, base_url="", teacher_base_url=None,
    )
    with pytest.raises(ValueError, match="sealed OOD"):
        run_rsi_e2e.evaluate_dev(dev_ds, {"secret_ood": str(ood_dir)}, fake_args, {"student_episodes": []})
    req = SynthesisRequest(
        mode="targeted",
        domain_bundles={"secret_ood": str(ood_dir)},
        quotas_by_bucket={"normal_l1_l2": 1},
        max_candidates=2,
    )
    with pytest.raises(ValueError, match="sealed OOD"):
        run_rsi_e2e.generate(req, fake_args, {"targeted": {"verbalizer": [], "blind_auditor": []}, "teacher_episodes": []})


def test_symlink_rejected_on_spec_pack_and_clinic_seed_override(tmp_path: Path) -> None:
    """M1 Note #4: Symlinks rejected on spec_pack.json in load_env_package and seed_override in clinic_adapter."""
    env_dir = tmp_path / "env"
    make_bundle(env_dir)
    real_spec = tmp_path / "external_spec_pack.json"
    shutil.move(env_dir / "spec_pack.json", real_spec)
    (env_dir / "spec_pack.json").symlink_to(real_spec)
    with pytest.raises(ValueError, match="symlink"):
        load_env_package(env_dir)

    clinic_loaded = load_clinic_env_package(BENCH_CLINIC, seed_db=tmp_path / "clinic_seed.db")
    sym_override = tmp_path / "sym_override.db"
    sym_override.symlink_to(clinic_loaded.seed_db)
    with pytest.raises(ValueError, match="symlink"):
        clinic_loaded.env_factory(tmp_path / "work.db", seed_override=sym_override)
