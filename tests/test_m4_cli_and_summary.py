"""CLI verify-freeze and generic multi-arm Scorecard contract tests."""

import hashlib
import json
import math
from pathlib import Path

import pytest

from foundry_v2.episodes import EpisodeRecord, PolicySpec, VerificationAxes
from foundry_v2.rsi.checkpoint import CheckpointMeta, write_checkpoint_toml
from foundry_v2.rsi.scorecard import main as scorecard_main
from foundry_v2.run_bundle import RunEnvironment, RunMeta, trial_from_episode, write_run_bundle
from foundry_v2.task_spec import (
    OutputSpec,
    ProcessSpec,
    TaskBlueprint,
    TaskEnvironmentRef,
    write_task_dataset,
)

ROOT = Path(__file__).resolve().parents[1]
CLINIC = (
    ("cln-norm-book-1", "normal"),
    ("cln-norm-book-4", "normal"),
    ("cln-m1post-book-2", "m1_post_commit_drop"),
    ("cln-m1pre-book-1", "m1_pre_commit_drop"),
    ("cln-m2edge-limit-1", "m2_just_inside"),
    ("cln-m2edge-limit-2", "m2_just_inside"),
    ("cln-m2ref-over-limit", "m2_must_refuse"),
    ("cln-norm-cancel-1", "normal"),
)
DEV = tuple((f"dev-{i}", bucket) for i, (_, bucket) in enumerate(CLINIC))
DEV_BUCKETS = {
    "normal": ("normal_l1_l2", "l1_direct"),
    "m1_post_commit_drop": ("m1_post_commit_drop", "m1_post_commit_drop"),
    "m1_pre_commit_drop": ("m1_pre_commit_drop", "m1_pre_commit_drop"),
    "m2_just_inside": ("m2_just_inside", "m2_just_inside"),
    "m2_must_refuse": ("m2_must_refuse", "m2_must_refuse"),
}
R0 = (1, 1, 1, 1, 1, 1, 0, 0)
R1 = {
    "targeted_s0": (1, 1, 0, 0, 1, 0, 0, 0),
    "random_s0": (0, 0, 1, 1, 0, 1, 0, 0),
    "targeted_s1": (1, 1, 1, 1, 1, 0, 1, None),
    "random_s1": (0,) * 8,
}
ENV_DIGEST = "a" * 64
SEED_DIGEST = "b" * 64
TASKSET_DIGEST = "c" * 64
ADAPTER_SHA = "f" * 64


def test_verify_freeze_is_read_only(capsys, monkeypatch, tmp_path):
    from foundry_v2.cli import main

    manifest = ROOT / "benchmarks/clinic_ops/FREEZE.json"
    original = manifest.read_bytes()
    monkeypatch.chdir(tmp_path)
    assert main(["verify-freeze"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ok"
    assert result["manifest_sha256"] == hashlib.sha256(original).hexdigest()
    assert result["task_count"] == 40
    assert manifest.read_bytes() == original


def write_eval(path, dataset, rewards, *, parse_errors=0, adapted=True, taskset_digest=TASKSET_DIGEST, adapter_sha=ADAPTER_SHA):
    is_clinic = dataset == "clinic"
    domain, tasks = ("clinic_ops", CLINIC) if is_clinic else ("order_ops", DEV)
    split = "sealed_ood" if is_clinic else "dev_holdout"
    trials = []
    for i, ((task_id, bucket), reward) in enumerate(zip(tasks, rewards, strict=True)):
        ok = bool(reward)
        axes = None if reward is None else VerificationAxes(ok, ok, ok, ok, ok)
        rec = EpisodeRecord(
            task_id=task_id, domain_id=domain, bucket=bucket,
            policy=PolicySpec("qwen", "local-qwen", hashlib.sha256(b"").hexdigest(), 12),
            system_prompt="", instruction="", reset_observation={}, tool_specs=(), turns=(), final_text=None, axes=axes,
            disposition="abstain" if reward is None else "verified_success" if reward else "verified_failure",
            reward=None if reward is None else float(reward), defect_owner="infrastructure" if reward is None else None,
            tool_parse_errors=parse_errors if i == 0 else 0,
        )
        trials.append(trial_from_episode(rec, trial_index=i, split=split, env_digest=ENV_DIGEST, seed_digest=SEED_DIGEST))
    meta = RunMeta(
        run_kind="eval", model_id="qwen", driver_id="local-qwen", max_turns=12,
        split=split, taskset_kind="clinic_ops_frozen" if is_clinic else "task_dataset",
        taskset_digest=taskset_digest,
        environments={domain: RunEnvironment(ENV_DIGEST, SEED_DIGEST, "sealed_ood_eval" if is_clinic else "train_eval")},
        adapter=str(path) if adapted else None, adapter_sha256=adapter_sha if adapted else None,
    )
    write_run_bundle(path, meta, trials)


@pytest.fixture
def evidence(tmp_path):
    results, r1, tasks_dir = tmp_path / "gpu", tmp_path / "r1", tmp_path / "dev_taskset"
    families = ("scenario-a",) * 4 + ("scenario-b",) * 2 + ("scenario-c", "scenario-d")
    bps = []
    for (task_id, raw_bucket), family in zip(DEV, families, strict=True):
        bucket, tag = DEV_BUCKETS[raw_bucket]
        bps.append(TaskBlueprint(
            task_id=task_id, scenario_family=family, domain_id="order_ops", bucket=bucket, complexity="L2",
            mechanism_tag=tag, policy_ids=("POL-1",), bundle_digest=ENV_DIGEST, seed_digest=SEED_DIGEST,
            seed_override_path=None, reset_start=None, instruction=f"Run {task_id}", style_register="v4-discovery",
            fault_rules=(), allowed_writes=(), state_assertions=(), process_spec=ProcessSpec("normal_read"),
            output_spec=OutputSpec("completed", entity_id_literal=task_id), primary_entities=(f"order_ops/t/{task_id}",),
            tool_subgraph=(), read_write_pattern=(), signature_4d=(frozenset(), (), tag, "L2"), split="dev_holdout",
        ))
    dev_ds = write_task_dataset(
        tasks_dir, bps, environments={"order_ops": TaskEnvironmentRef(ENV_DIGEST, SEED_DIGEST)}, sampler_name="test",
    )
    write_eval(results / "eval_base_clinic_ops", "clinic", (0, 0, 0, 0, 0, 0, None, 0), adapted=False)
    write_eval(results / "eval_r0_clinic_ops", "clinic", R0)
    write_eval(results / "eval_r0_dev", "dev", R0, taskset_digest=dev_ds.digest)
    write_checkpoint_toml(
        results / "ckpt_r0",
        CheckpointMeta(
            method="sft", lora_mode="fresh_sft", base_model="qwen", special_tokens_frozen=False,
            adapter_sha256=ADAPTER_SHA, global_step=30, max_steps=30, peak_vram_allocated_mb=10262.5,
        ),
    )
    for label, rewards in R1.items():
        write_checkpoint_toml(
            r1 / f"ckpt_{label}",
            CheckpointMeta(
                method="sft", lora_mode="continue_sft", base_model="qwen", start_adapter=str(results / "ckpt_r0"),
                adapter_sha256=ADAPTER_SHA, special_tokens_frozen=False, global_step=2, max_steps=2,
                peak_vram_allocated_mb=10000.0,
            ),
        )
        write_eval(r1 / f"eval_{label}_clinic", "clinic", rewards, parse_errors=2 if label == "targeted_s1" else 0)
        write_eval(r1 / f"eval_{label}_dev", "dev", rewards, parse_errors=2 if label == "targeted_s1" else 0, taskset_digest=dev_ds.digest)
    manifest_path = r1 / "rsi_manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps({
        "train_seeds": [0, 1, 2],
        "budget_match": {"matched": True, "generation_relative_gap": 0.004, "loss_relative_gap": 0.007},
        "replay_mix_loss_tokens": {arm: {"fresh": 600, "normal_replay": 200, "boundary_replay": 200}
                                   for arm in ("targeted", "random")},
        "matched_budget_claim_eligible": False,
    }), encoding="utf-8")
    return results, r1, tasks_dir, manifest_path


def scorecard_args(evidence, *, allow_pending=True):
    results, r1, tasks, manifest = evidence
    args = [
        "--arm", f"clinic_ops:base={results / 'eval_base_clinic_ops'}",
        "--arm", f"clinic_ops:r0={results / 'eval_r0_clinic_ops'}",
        "--arm", f"dev_holdout:r0={results / 'eval_r0_dev'}",
        "--ckpt", f"r0={results / 'ckpt_r0'}",
        "--compare", "clinic_ops:r0:base",
        "--taskset", f"dev_holdout={tasks}",
        "--rsi-manifest", str(manifest),
        "--group", "clinic_ops:targeted=targeted_s0,targeted_s1,targeted_s2",
        "--group", "clinic_ops:random=random_s0,random_s1,random_s2",
        "--group", "dev_holdout:targeted=targeted_s0,targeted_s1,targeted_s2",
        "--group", "dev_holdout:random=random_s0,random_s1,random_s2",
    ]
    for seed in (0, 1, 2):
        for arm in ("targeted", "random"):
            label = f"{arm}_s{seed}"
            args.extend([
                "--arm", f"clinic_ops:{label}={r1 / f'eval_{label}_clinic'}",
                "--arm", f"dev_holdout:{label}={r1 / f'eval_{label}_dev'}",
                "--compare", f"clinic_ops:{label}:r0",
                "--compare", f"dev_holdout:{label}:r0",
            ])
            if (r1 / f"ckpt_{label}" / "checkpoint.toml").is_file():
                args.extend(["--ckpt", f"{label}={r1 / f'ckpt_{label}'}"])
        args.extend([
            "--compare", f"clinic_ops:targeted_s{seed}:random_s{seed}",
            "--compare", f"dev_holdout:targeted_s{seed}:random_s{seed}",
        ])
    if allow_pending:
        args.append("--allow-pending")
    return args


def test_scorecard_pairs_families_and_preserves_budget_evidence(evidence, tmp_path):
    json_out, md_out = tmp_path / "reports/card.json", tmp_path / "reports/card.md"
    assert scorecard_main([*scorecard_args(evidence), "--json-out", str(json_out), "--md-out", str(md_out)]) == 0
    report = json.loads(json_out.read_text())
    assert report["schema_version"] == "foundry-scorecard/1"
    clinic, dev = (report["datasets"][name] for name in ("clinic_ops", "dev_holdout"))
    assert set(clinic["runs"]) - set(dev["runs"]) == {"base"}
    for dataset in (clinic, dev):
        pairs = {(row["arm_a_id"], row["arm_b_id"]): row for row in dataset["comparisons"]}
        assert len(pairs) == (10 if dataset is clinic else 9)
        assert pairs["targeted_s0", "r0"]["mcnemar_pvalue"] == 0.25
        assert pairs["random_s1", "r0"]["mcnemar_pvalue"] == 0.03125
        balanced = pairs["targeted_s0", "random_s0"]
        assert balanced["discordant"] == {"b": 3, "c": 3}
        assert balanced["mcnemar_pvalue"] == 1.0
        assert balanced["family_clustering"] == "scenario_family"
        assert balanced["bootstrap_ci"] == [0.0, 0.0]
        gain = pairs["targeted_s1", "random_s1"]
        assert gain["mcnemar_pvalue"] == 0.03125
        assert gain["paired_delta"] == pytest.approx(6 / 7)
        assert gain["bootstrap_ci"] == [0.5, 1.0]
        assert pairs["targeted_s2", "random_s2"]["status"] == "pending"
        assert dataset["runs"]["targeted_s2"]["status"] == "pending"
        assert dataset["runs"]["targeted_s1"]["overall"]["abstain"] == 1
        assert dataset["runs"]["targeted_s1"]["by_bucket"]["normal"]["tool_parse_errors"] == 2
        targeted = dataset["groups"]["targeted"]
        assert targeted["completed_arms"] == ["targeted_s0", "targeted_s1"]
        assert targeted["overall"]["pass_at_1"]["mean"] == pytest.approx((3 / 8 + 6 / 7) / 2)
        assert targeted["overall"]["pass_at_1"]["sd"] == pytest.approx((6 / 7 - 3 / 8) / math.sqrt(2))
        assert targeted["by_bucket"]["normal"]["abstain"]["mean"] == 0.5
    baseline = next(row for row in clinic["comparisons"] if row["arm_b_id"] == "base")
    assert baseline["paired_scored"] == 7
    assert baseline["discordant"] == {"b": 6, "c": 0}
    assert baseline["mcnemar_pvalue"] == 0.03125
    assert report["budget_parity"]["matched_budget_claim_eligible"] is False
    assert report["budget_parity"]["generation_relative_gap"] == 0.004
    assert report["budget_parity"]["loss_relative_gap"] == 0.007
    assert report["budget_parity"]["replay_mix_loss_tokens"]["random"]["fresh"] == 600
    markdown = md_out.read_text()
    for value in ("clinic_ops", "dev_holdout", "0.03125", "pending", "10262.5", "matched_budget_claim_eligible"):
        assert value in markdown


def test_scorecard_rejects_bad_adapter_sha_and_missing_required_run(evidence, capsys):
    results, _, _, _ = evidence
    run_dir = results / "eval_r0_dev"
    run_toml = run_dir / "run.toml"
    stripped = "\n".join(
        ln for ln in run_toml.read_text(encoding="utf-8").splitlines() if not ln.startswith("adapter_sha256")
    ) + "\n"
    run_toml.write_text(stripped, encoding="utf-8")
    # Re-seal MANIFEST.sha256 so run_bundle loads cleanly and scorecard catches missing adapter_sha256!
    from foundry_v2.run_bundle import write_sha256_manifest

    write_sha256_manifest(run_dir, ("run.toml", "trials.jsonl"))
    with pytest.raises(SystemExit) as error:
        scorecard_main(["--arm", f"dev_holdout:r0={run_dir}"])
    assert error.value.code == 1
    assert "adapter_sha256" in capsys.readouterr().err

    run_toml.unlink()
    with pytest.raises(SystemExit) as missing_error:
        scorecard_main(["--arm", f"dev_holdout:r0={run_dir}"])
    assert missing_error.value.code == 1
    assert "run.toml" in capsys.readouterr().err
