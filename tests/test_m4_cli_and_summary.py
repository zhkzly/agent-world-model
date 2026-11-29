import hashlib
import json
import math
from pathlib import Path

import pytest

from foundry_v2.episodes import EpisodeRecord, PolicySpec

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
R0 = (1, 1, 1, 1, 1, 1, 0, 0)
R1 = {
    "targeted_s0": (1, 1, 0, 0, 1, 0, 0, 0),
    "random_s0": (0, 0, 1, 1, 0, 1, 0, 0),
    "targeted_s1": (1, 1, 1, 1, 1, 0, 1, None),
    "random_s1": (0,) * 8,
}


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


def write_json(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def write_eval(path, dataset, rewards, *, parse_errors=0, adapted=True):
    domain, tasks = ("clinic_ops", CLINIC) if dataset == "clinic" else ("order_ops", DEV)
    write_jsonl(path / "episodes.jsonl", (
        EpisodeRecord(
            task_id=task_id, domain_id=domain, bucket=bucket, policy=PolicySpec("qwen", "local-qwen", "prompt", 12),
            system_prompt="", instruction="", reset_observation={}, tool_specs=(), turns=(), final_text=None, axes=None,
            disposition="abstain" if reward is None else "verified_success" if reward else "verified_failure",
            reward=reward, defect_owner="infrastructure" if reward is None else None,
            tool_parse_errors=parse_errors if i == 0 else 0,
        ).to_public_view()
        for i, ((task_id, bucket), reward) in enumerate(zip(tasks, rewards, strict=True))
    ))
    if adapted:
        write_json(path / "eval_metadata.json", {"adapter": str(path), "adapter_sha256": "f" * 64})


@pytest.fixture
def evidence(tmp_path):
    results, r1, tasks = tmp_path / "gpu", tmp_path / "r1", tmp_path / "dev_tasks.jsonl"
    write_eval(results / "eval_base_clinic_ops", "clinic", (0, 0, 0, 0, 0, 0, None, 0), adapted=False)
    write_eval(results / "eval_r0_clinic_ops", "clinic", R0)
    write_eval(results / "eval_r0_dev", "dev", R0)
    write_json(results / "r0_train_metadata.json", {"global_step": 30, "peak_vram_mb": 10262.5})
    for label, rewards in R1.items():
        write_json(r1 / f"ckpt_{label}/train_metadata.json", {"global_step": 2, "peak_vram_mb": 10000})
        for dataset in ("clinic", "dev"):
            write_eval(r1 / f"eval_{label}_{dataset}", dataset, rewards, parse_errors=2 if label == "targeted_s1" else 0)
    families = ("scenario-a",) * 4 + ("scenario-b",) * 2 + ("scenario-c", "scenario-d")
    write_jsonl(tasks, (
        dict(domain_id="order_ops", split="dev_holdout", task_id=task, scenario_family=family)
        for (task, _), family in zip(DEV, families, strict=True)
    ))
    write_json(r1 / "rsi_manifest.json", {
        "train_seeds": [0, 1, 2],
        "budget_match": {"matched": True, "generation_relative_gap": 0.004, "loss_relative_gap": 0.007},
        "replay_mix_loss_tokens": {arm: {"fresh": 600, "normal_replay": 200, "boundary_replay": 200}
                                   for arm in ("targeted", "random")},
        "matched_budget_claim_eligible": False,
    })
    return results, r1, tasks


def summary_args(evidence):
    results, r1, tasks = evidence
    return ["--results-dir", str(results), "--r1-dir", str(r1), "--dev-tasks", str(tasks)]


def test_scorecard_pairs_families_and_preserves_budget_evidence(evidence, tmp_path):
    from scripts.summarize_gpu_results import main

    json_out, md_out = tmp_path / "reports/card.json", tmp_path / "reports/card.md"
    assert main([*summary_args(evidence), "--json-out", str(json_out), "--md-out", str(md_out)]) == 0
    report = json.loads(json_out.read_text())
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
        targeted = dataset["r1_mean_sd"]["targeted"]
        assert targeted["completed_seeds"] == [0, 1]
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


def test_scorecard_rejects_present_adapter_metadata_without_sha256(evidence, capsys):
    from scripts.summarize_gpu_results import main

    results, _, _ = evidence
    metadata = results / "eval_r0_dev/eval_metadata.json"
    write_json(metadata, {"adapter": "r0"})
    with pytest.raises(SystemExit) as error:
        main(summary_args(evidence))
    assert error.value.code == 1
    assert "eval_r0_dev/eval_metadata.json" in capsys.readouterr().err

    metadata.unlink()
    with pytest.raises(SystemExit) as missing_error:
        main(summary_args(evidence))
    assert missing_error.value.code == 1
    assert "missing required eval_metadata.json" in capsys.readouterr().err
