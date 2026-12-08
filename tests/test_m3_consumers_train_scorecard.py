"""M3/M8a Acceptance Tests: external & eval consumers + DerivedDataset + Scorecard + pure-CPU C-06/C-08."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from integrations.llamafactory.export_dataset import export_llamafactory_dataset
from integrations.trl.common import save_trl_checkpoint_bundle
from integrations.trl.dpo_trl import load_dpo_masked_examples
from integrations.trl.grpo_trl import build_grpo_task_index
from integrations.trl.sft_trl import build_sft_encoded_rows
from integrations.verl.bridge import FoundryVerlToolBridge

from foundry_v2.episodes import EpisodeRecord, PolicySpec, VerificationAxes
from foundry_v2.eval.checkpoint import (
    CheckpointMeta,
    load_checkpoint_meta,
    save_checkpoint_bundle,
    write_checkpoint_toml,
)
from foundry_v2.eval.rollout import eval_local_run
from foundry_v2.eval.scorecard import ArmInput, build_scorecard, render_scorecard_markdown
from foundry_v2.publish import publish as pub_mod
from foundry_v2.publish.dataset import estimate_chat_lengths
from foundry_v2.publish.publish import iter_train_rows, publish_dataset, verify_derived_dataset
from foundry_v2.publish.session import open_task_session_pool
from foundry_v2.publish.verl_adapter import FoundryVerlAdapter
from foundry_v2.run_bundle import (
    RunBundleWriter,
    RunEnvironment,
    RunMeta,
    load_run_bundle,
    sha256_file,
    trial_from_episode,
    write_run_bundle,
)
from foundry_v2.task_spec import (
    OutputSpec,
    ProcessSpec,
    TaskBlueprint,
    TaskEnvironmentRef,
    env_ref_from_loaded,
    load_public_tasks,
    regrade_run_bundle,
    screen_task,
    write_task_dataset,
)
from test_publish_and_eval import CharTokenizer
from test_task_synthesis_pipeline import LibraryTeacher, library_bundle, library_plans, library_tasks, renewal

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SHA_A = "1" * 64
ADAPTER_SHA_B = "2" * 64


# ---------------------------------------------------------------------------
# AC #1: Single mixed-split TaskDataset + RunBundle -> ALL 5 consumers + Scorecard
# ---------------------------------------------------------------------------
def test_m3_ac1_single_taskset_runbundle_flows_to_all_5_consumers_and_scorecard(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "env")
    domain = loaded.spec_pack.domain_id
    seed_sha = sha256_file(loaded.seed_db)
    env_sha = loaded.verify_bundle()

    # Build one mixed-split TaskDataset (train tasks + dev_holdout twin pair!)
    train_bps: list[TaskBlueprint] = []
    train_eps: list[EpisodeRecord] = []
    for plan in [renewal(1), library_plans()[2]]:
        for bp in library_tasks(loaded, plan):
            bp_train = replace(bp, split="train")
            rep = screen_task(bp_train, loaded, LibraryTeacher)
            assert rep.episode is not None
            train_bps.append(bp_train)
            train_eps.append(rep.episode)

    dev_bps: list[TaskBlueprint] = []
    dev_eps: list[EpisodeRecord] = []
    for bp in library_tasks(loaded, library_plans()[3]):
        bp_dev = replace(bp, split="dev_holdout")
        rep = screen_task(bp_dev, loaded, LibraryTeacher)
        assert rep.episode is not None
        dev_bps.append(bp_dev)
        dev_eps.append(rep.episode)

    ts_dir = tmp_path / "taskset"
    dataset = write_task_dataset(
        ts_dir,
        [*train_bps, *dev_bps],
        environments={domain: env_ref_from_loaded(loaded)},
        sampler_name="m3-ac1-sampler",
    )

    run_envs = {domain: RunEnvironment(env_sha, seed_sha, "train_eval")}
    # 1. Verified train RunBundle (successes for SFT & DPO chosen)
    chosen_run_dir = tmp_path / "run_train_chosen"
    chosen_writer = RunBundleWriter(
        chosen_run_dir,
        RunMeta("teacher", "qwen", "scripted", 8, "train", "task_dataset", dataset.digest, run_envs),
    )
    for ep in train_eps:
        chosen_writer.append_episode(ep, split="train", env_digest=env_sha, seed_digest=seed_sha)
    chosen_run = chosen_writer.seal()

    # 2. Failed train RunBundle (negatives for DPO rejected)
    rejected_trials = []
    for idx, ep in enumerate(train_eps):
        bad_ep = replace(
            ep,
            final_text='{"status": "refused", "entity_id": null, "policy_id": "POL-1", "summary": "wrong"}',
            disposition="verified_failure",
            reward=0.0,
            axes=VerificationAxes(
                False, True, False, False, True, ("output: wrong",),
                ("forbidden_write_on_refusal" if ep.bucket == "m2_must_refuse" else "unexpected_refusal",),
            ),
        )
        rejected_trials.append(trial_from_episode(bad_ep, trial_index=idx, split="train", env_digest=env_sha, seed_digest=seed_sha))

    rejected_run = write_run_bundle(
        tmp_path / "run_train_rejected",
        RunMeta("eval", "qwen", "local-qwen", 8, "train", "task_dataset", dataset.digest, run_envs),
        rejected_trials,
    )

    # 3. Dev RunBundles for 2 arms + sealed_ood RunBundle for archive/eval_benchmark
    dev_trials_a = [
        trial_from_episode(ep, trial_index=i, split="dev_holdout", env_digest=env_sha, seed_digest=seed_sha)
        for i, ep in enumerate(dev_eps)
    ]
    dev_trials_b = []
    for i, ep in enumerate(dev_eps):
        is_ref = ep.bucket == "m2_must_refuse"
        code = "forbidden_write_on_refusal" if is_ref else "unexpected_refusal"
        fail_ep = replace(
            ep,
            disposition="verified_failure",
            reward=0.0,
            axes=VerificationAxes(False, True, False, False, True, (code,), (code,)),
        )
        dev_trials_b.append(trial_from_episode(fail_ep, trial_index=i, split="dev_holdout", env_digest=env_sha, seed_digest=seed_sha))

    dev_run_a = write_run_bundle(
        tmp_path / "eval_dev_arm_a",
        RunMeta("eval", "qwen", "local-qwen", 8, "dev_holdout", "task_dataset", dataset.digest, run_envs,
                adapter="/ckpt/a", adapter_sha256=ADAPTER_SHA_A),
        dev_trials_a,
    )
    dev_run_b = write_run_bundle(
        tmp_path / "eval_dev_arm_b",
        RunMeta("eval", "qwen", "local-qwen", 8, "dev_holdout", "task_dataset", dataset.digest, run_envs,
                adapter="/ckpt/b", adapter_sha256=ADAPTER_SHA_B),
        dev_trials_b,
    )
    sealed_run = write_run_bundle(
        tmp_path / "eval_sealed",
        RunMeta("eval", "qwen", "local-qwen", 8, "sealed_ood", "clinic_ops_frozen", "e" * 64,
                {"clinic_ops": RunEnvironment("a" * 64, "b" * 64, "sealed_ood_eval")}),
        [trial_from_episode(
            EpisodeRecord("cln-1", "clinic_ops", "normal", PolicySpec("qwen", "local-qwen", "0" * 64, 8),
                          "", "Book visit", {}, (), (), None, VerificationAxes(True, True, True, True, True),
                          "verified_success", 1.0),
            trial_index=0, split="sealed_ood", env_digest="a" * 64, seed_digest="b" * 64,
        )],
    )

    # Consumer 1a/b/c/d: `publish` (all 4 purposes + verify_derived_dataset)
    pub_sft = tmp_path / "pub_sft"
    sft_card = publish_dataset(pub_sft, purpose="train_sft", taskset_dir=ts_dir, train_run=chosen_run_dir)
    assert sft_card["train_format"] == "sft" and sft_card["trainable_splits"] == ["train"]
    assert not sft_card["sealed_ood_included"] and not sft_card["dev_holdout_included"]
    assert verify_derived_dataset(pub_sft)["row_counts"]["train"] == len(train_eps)

    pub_dpo = tmp_path / "pub_dpo"
    dpo_card = publish_dataset(
        pub_dpo, purpose="train_dpo", taskset_dir=ts_dir, chosen_run=chosen_run_dir, rejected_run=rejected_run.run_dir,
    )
    assert dpo_card["train_format"] == "dpo" and dpo_card["trainable_splits"] == ["train"]
    assert verify_derived_dataset(pub_dpo)["row_counts"]["train"] == len(train_eps)
    # Post-divergence CPU estimation works without HF tokenizer and excludes pre-divergence assistant turns!
    dpo_rows = [json.loads(ln) for ln in (pub_dpo / "splits" / "train.jsonl").read_text().splitlines() if ln.strip()]
    assert all(r["chosen_loss_tokens"] > 0 and r["rejected_loss_tokens"] > 0 for r in dpo_rows)

    shared_rows = [r for r in dpo_rows if r["shared_prefix_turns"] >= 1]
    assert shared_rows, "expected at least one multi-turn pair with shared_prefix_turns >= 1"
    for r in shared_rows:
        _, full_loss = estimate_chat_lengths(r["prompt"] + r["chosen"], r["tools"], None, start_idx=0)
        assert r["chosen_loss_tokens"] < full_loss

    pub_eval = tmp_path / "pub_eval"
    eval_card = publish_dataset(
        pub_eval, purpose="eval_benchmark", taskset_dir=ts_dir, dev_run=dev_run_a.run_dir, sealed_run=sealed_run.run_dir,
    )
    assert eval_card["train_format"] is None and eval_card["trainable_splits"] == []
    assert eval_card["splits"] == ["dev_holdout", "sealed_ood"]
    assert verify_derived_dataset(pub_eval)["sealed_ood_included"] is True
    dev_pub_rows = [json.loads(ln) for ln in (pub_eval / "splits" / "dev_holdout.jsonl").read_text().splitlines()]
    assert all(r["eval_only"] is True and "state_assertions" not in r and "fault_rules" not in r for r in dev_pub_rows)

    pub_full = tmp_path / "pub_full"
    full_card = publish_dataset(
        pub_full, purpose="full_archive", taskset_dir=ts_dir, train_run=chosen_run_dir,
        dev_run=dev_run_a.run_dir, sealed_run=sealed_run.run_dir,
    )
    assert full_card["splits"] == ["train", "dev_holdout", "sealed_ood"]
    assert full_card["trainable_splits"] == ["train"] and full_card["train_format"] == "sft"
    assert verify_derived_dataset(pub_full)["row_counts"]["train"] == len(train_eps)

    # Tamper, extra file (top-level & splits/), symlink, card lies, and stale republish cleanup on DerivedDataset!
    (pub_full / "splits" / "extra.jsonl").write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected or missing split files"):
        verify_derived_dataset(pub_full)
    (pub_full / "splits" / "extra.jsonl").unlink()

    (pub_full / "rogue.txt").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected or missing top-level entries"):
        verify_derived_dataset(pub_full)
    (pub_full / "rogue.txt").unlink()

    # Republishing train_sft into prior full_archive clears stale dev_holdout/sealed_ood files!
    publish_dataset(pub_full, purpose="train_sft", taskset_dir=ts_dir, train_run=chosen_run_dir)
    assert sorted(p.name for p in (pub_full / "splits").iterdir()) == ["train.jsonl"]
    assert verify_derived_dataset(pub_full)["splits"] == ["train"]

    # Consumers 2 & 3 (TRL SFT & DPO) read published DerivedDatasets & reject wrong formats!
    tok = CharTokenizer()
    sft_samples, _, _ = build_sft_encoded_rows(pub_sft, tok, max_seq_len=8192)
    assert len(sft_samples) == len(train_eps)
    dpo_samples, _ = load_dpo_masked_examples(pub_dpo, tok, max_seq_len=8192)
    assert len(dpo_samples) == len(train_eps)
    with pytest.raises(ValueError, match="expected train_format='sft'"):
        build_sft_encoded_rows(pub_dpo, tok, max_seq_len=8192)
    with pytest.raises(ValueError, match="expected train_format='dpo'"):
        load_dpo_masked_examples(pub_sft, tok, max_seq_len=8192)
    with pytest.raises(ValueError, match="no trainable 'train' split"):
        build_sft_encoded_rows(pub_eval, tok, max_seq_len=8192)

    # Consumer 4 (TRL GRPO task index + FoundryVerlAdapter + veRL Bridge + LLaMA-Factory export)
    public_train_tasks = [t for t in load_public_tasks(ts_dir) if t.split == "train"]
    grpo_rows, grpo_idx = build_grpo_task_index(public_train_tasks)
    assert len(grpo_rows) == len(train_bps) and len(grpo_idx) == len(train_bps)
    with open_task_session_pool(
        ts_dir, [loaded.bundle_dir], purpose="train", split="train", max_turns=8, model_id="qwen", driver_id="trl-grpo",
    ) as pool:
        adapter = FoundryVerlAdapter(pool)
        _, reset_info = adapter.create("probe-0", domain_id=domain, task_id=train_bps[0].task_id, expected_taskset_digest=pool.taskset_digest)
        assert reset_info.ok is True
        aborted = adapter.calc_reward("probe-0", aborted_reason="smoke_abort")
        assert aborted["reward_valid"] is False and aborted["score"] is None
        adapter.release("probe-0")
    with FoundryVerlToolBridge(ts_dir, [loaded.bundle_dir], max_turns=8) as bridge:
        b_start = bridge.start_episode("b0", {"domain_id": domain, "task_id": train_bps[0].task_id, "split": "train"})
        assert b_start["ok"] is True
        assert bridge.finish_episode("b0", aborted_reason="abort_check")["reward"] is None
    lf_dir = tmp_path / "lf_out"
    assert export_llamafactory_dataset(pub_sft, lf_dir, name="ac1_sft")["exported_count"] == len(train_eps)

    # Consumer 5 (Detached zero-LLM regrade)
    regrade_rep = regrade_run_bundle(chosen_run.run_dir, env_packages={domain: loaded}, taskset_dir=ts_dir)
    assert regrade_rep.total == len(train_eps) and regrade_rep.matched_original == len(train_eps) and not regrade_rep.diffs

    # Generic Multi-Arm Scorecard with checkpoints, OverRef, ForbidWr, twin_pair_pass_rate, and lineage checks!
    ckpt_a = tmp_path / "ckpt_a"
    ckpt_b = tmp_path / "ckpt_b"
    write_checkpoint_toml(ckpt_a, CheckpointMeta(
        method="sft", lora_mode="fresh_sft", base_model="qwen", framework="trl", special_tokens_frozen=False,
        adapter_sha256=ADAPTER_SHA_A, global_step=10, max_steps=10, peak_vram_allocated_mb=9500.0, peak_vram_reserved_mb=10500.0,
    ))
    write_checkpoint_toml(ckpt_b, CheckpointMeta(
        method="dpo", lora_mode="dpo", base_model="qwen", framework="trl", start_adapter=str(ckpt_a),
        adapter_sha256=ADAPTER_SHA_B, special_tokens_frozen=True, special_tokens_verified_equal=True,
        global_step=8, max_steps=8, peak_vram_allocated_mb=9800.0, peak_vram_reserved_mb=10800.0,
    ))
    card = build_scorecard(
        [ArmInput("dev", "arm_a", dev_run_a.run_dir), ArmInput("dev", "arm_b", dev_run_b.run_dir)],
        checkpoints={"arm_a": ckpt_a, "arm_b": ckpt_b},
        comparisons={"dev": [("arm_a", "arm_b")]},
        tasksets={"dev": ts_dir},
    )
    # Bugfix #2: cross-stage comparison (sft max_steps=10 vs dpo max_steps=8) MUST have lineage_matched=True!
    assert card["lineage_matched"] is True
    dev_sec = card["datasets"]["dev"]
    assert dev_sec["runs"]["arm_a"]["overall"]["pass_at_1"] == 1.0
    assert dev_sec["runs"]["arm_a"]["overall"]["twin_pair_pass_rate"] == 1.0
    assert dev_sec["runs"]["arm_a"]["overall"]["over_refusal_rate"] == 0.0
    assert dev_sec["runs"]["arm_a"]["overall"]["forbidden_write_rate"] == 0.0
    assert dev_sec["runs"]["arm_b"]["overall"]["twin_pair_pass_rate"] == 0.0
    assert dev_sec["runs"]["arm_b"]["overall"]["over_refusal_rate"] == 1.0
    assert dev_sec["runs"]["arm_b"]["overall"]["forbidden_write_rate"] == 1.0
    assert dev_sec["comparisons"][0]["lineage_matched"] is True
    md = render_scorecard_markdown(card)
    assert "Framework" in md and "| trl |" in md
    assert "OverRef" in md and "ForbidWr" in md and "TwinPair" in md and "100.00%" in md


def test_scorecard_abstain_twin_exclusion_zero_denom_none_and_lineage_warnings(tmp_path: Path) -> None:
    env_d, seed_d = "a" * 64, "b" * 64
    bps = [
        TaskBlueprint(
            task_id="t-ref", scenario_family="fam-1", domain_id="demo_ops", bucket="m2_must_refuse", complexity="L2",
            mechanism_tag="m2_must_refuse", policy_ids=("P1",), bundle_digest=env_d, seed_digest=seed_d,
            seed_override_path=None, reset_start=None, instruction="Refuse", style_register="v4-discovery",
            fault_rules=(), allowed_writes=(), state_assertions=(), process_spec=ProcessSpec("must_refuse"),
            output_spec=OutputSpec("refused"), primary_entities=("demo_ops/t/1",), tool_subgraph=(),
            read_write_pattern=(), signature_4d=(frozenset(), (), "m2_must_refuse", "L2"), split="dev_holdout",
        ),
        TaskBlueprint(
            task_id="t-ins", scenario_family="fam-1", domain_id="demo_ops", bucket="m2_just_inside", complexity="L2",
            mechanism_tag="m2_just_inside", policy_ids=("P1",), bundle_digest=env_d, seed_digest=seed_d,
            seed_override_path=None, reset_start=None, instruction="Complete", style_register="v4-discovery",
            fault_rules=(), allowed_writes=(), state_assertions=(), process_spec=ProcessSpec("normal_read"),
            output_spec=OutputSpec("completed"), primary_entities=("demo_ops/t/2",), tool_subgraph=(),
            read_write_pattern=(), signature_4d=(frozenset(), (), "m2_just_inside", "L2"), split="dev_holdout",
        ),
    ]
    ts_dir = tmp_path / "ts"
    ds = write_task_dataset(ts_dir, bps, environments={"demo_ops": TaskEnvironmentRef(env_d, seed_d)}, sampler_name="t")
    envs = {"demo_ops": RunEnvironment(env_d, seed_d, "train_eval")}

    # Arm 1: t-ref abstains -> twin pair excluded (twin_pair_pass_rate is None) & ForbidWr denom=0 -> None!
    rec_abs = EpisodeRecord("t-ref", "demo_ops", "m2_must_refuse", PolicySpec("q", "d", "0" * 64, 8),
                            "", "", {}, (), (), None, None, "abstain", None, defect_owner="infrastructure")
    rec_ok = EpisodeRecord("t-ins", "demo_ops", "m2_just_inside", PolicySpec("q", "d", "0" * 64, 8),
                           "", "", {}, (), (), None, VerificationAxes(True, True, True, True, True),
                           "verified_success", 1.0)
    run_1 = write_run_bundle(
        tmp_path / "r1",
        RunMeta("eval", "q", "d", 8, "dev_holdout", "task_dataset", ds.digest, envs),
        [
            trial_from_episode(rec_abs, trial_index=0, split="dev_holdout", env_digest=env_d, seed_digest=seed_d),
            trial_from_episode(rec_ok, trial_index=1, split="dev_holdout", env_digest=env_d, seed_digest=seed_d),
        ],
    )
    # Arm 2: mismatched taskset_digest + mismatched max_turns -> triggers lineage warnings!
    run_2 = write_run_bundle(
        tmp_path / "r2",
        RunMeta("eval", "q", "d", 16, "dev_holdout", "task_dataset", "9" * 64, envs,
                adapter="/ckpt/x", adapter_sha256=ADAPTER_SHA_A),
        [
            trial_from_episode(rec_ok, trial_index=0, split="dev_holdout", env_digest=env_d, seed_digest=seed_d),
        ],
    )
    ckpt_bad = tmp_path / "ckpt_bad"
    write_checkpoint_toml(ckpt_bad, CheckpointMeta(
        method="sft", lora_mode="fresh_sft", base_model="q", framework="trl", special_tokens_frozen=False,
        adapter_sha256=ADAPTER_SHA_B, global_step=5, max_steps=5,
    ))
    ckpt_bad_step = tmp_path / "ckpt_bad_step"
    write_checkpoint_toml(ckpt_bad_step, CheckpointMeta(
        method="sft", lora_mode="continue_sft", base_model="q", framework="trl", start_adapter="/a",
        adapter_sha256=ADAPTER_SHA_B, special_tokens_frozen=True, special_tokens_verified_equal=True,
        global_step=10, max_steps=10,
    ))

    card = build_scorecard(
        [ArmInput("dev", "base", run_1.run_dir), ArmInput("dev", "adapted", run_2.run_dir)],
        checkpoints={"base": ckpt_bad, "adapted": ckpt_bad_step},
        comparisons={"dev": [("adapted", "base")]},
        tasksets={"dev": ts_dir},
    )
    ov1 = card["datasets"]["dev"]["runs"]["base"]["overall"]
    assert ov1["twin_pair_pass_rate"] is None and ov1["twin_pairs_scored"] == 0
    assert ov1["forbidden_write_rate"] is None
    assert card["lineage_matched"] is False
    warns = "\n".join(card["datasets"]["dev"]["lineage_warnings"])
    assert "taskset_digest" in warns
    assert "non-adapted base run" in warns
    assert "checkpoint adapter_sha256" in warns
    comp_warns = "\n".join(card["datasets"]["dev"]["comparisons"][0]["lineage_warnings"])
    assert "checkpoint max_steps:" in comp_warns


def test_m3_ac3_checkpoint_bundle_c06_validation_and_framework(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="fresh_sft"):
        CheckpointMeta(method="sft", lora_mode="fresh_sft", base_model="q", special_tokens_frozen=True)
    with pytest.raises(ValueError, match="dpo"):
        CheckpointMeta(
            method="dpo", lora_mode="dpo", base_model="q", start_adapter="/a",
            special_tokens_frozen=True, special_tokens_verified_equal=False,
        )
    with pytest.raises(ValueError, match="continue_sft"):
        CheckpointMeta(
            method="sft", lora_mode="continue_sft", base_model="q", start_adapter="/a",
            special_tokens_frozen=True, special_tokens_verified_equal=False,
        )
    with pytest.raises(ValueError, match="framework"):
        CheckpointMeta(method="sft", lora_mode="fresh_sft", base_model="q", framework="   ", special_tokens_frozen=False)

    out_dir = tmp_path / "ckpt_bundle"
    meta = CheckpointMeta(
        method="dpo", lora_mode="dpo", base_model="qwen", framework="trl", start_adapter="/a",
        adapter_sha256=ADAPTER_SHA_A, special_tokens_frozen=True, special_tokens_verified_equal=True,
        global_step=12, max_steps=12, peak_vram_allocated_mb=8500.0, peak_vram_reserved_mb=9200.0,
    )
    save_checkpoint_bundle(out_dir, meta, metrics={"loss": 0.42})
    assert (out_dir / "checkpoint.toml").is_file()
    assert (out_dir / "train_metrics.json").is_file()
    assert not (out_dir / "train_metadata.json").exists()
    loaded_meta = load_checkpoint_meta(out_dir)
    assert loaded_meta.method == "dpo" and loaded_meta.framework == "trl"
    assert loaded_meta.peak_vram_allocated_mb == 8500.0 and loaded_meta.peak_vram_reserved_mb == 9200.0


def test_m3_ac3_split_isolation_fails_closed_everywhere(tmp_path: Path) -> None:
    env_d, seed_d = "a" * 64, "b" * 64
    envs = {"demo_ops": RunEnvironment(env_d, seed_d, "train_eval")}

    # 1. open_task_session_pool in train purpose rejects sealed_ood tasksets and dev_holdout splits (C-08!)
    loaded_lib = library_bundle(tmp_path / "lib_iso")
    dom_lib = loaded_lib.spec_pack.domain_id
    dev_bp_only = replace(next(iter(library_tasks(loaded_lib, renewal(1)))), split="dev_holdout")
    dev_ts_dir = tmp_path / "dev_only_ts"
    write_task_dataset(dev_ts_dir, [dev_bp_only], environments={dom_lib: env_ref_from_loaded(loaded_lib)}, sampler_name="t")
    with pytest.raises(ValueError, match="0 tasks for split='train'"):
        open_task_session_pool(dev_ts_dir, [loaded_lib.bundle_dir], purpose="train", split="train", max_turns=8)

    dev_run = write_run_bundle(
        tmp_path / "dev_run",
        RunMeta("eval", "q", "d", 8, "dev_holdout", "task_dataset", "c" * 64, envs),
        [],
    )

    # 2. iter_train_rows requires explicit split='train' and blocks eval_only, dev_holdout, sealed_ood
    for bad_row in (
        {"domain_id": "demo_ops", "messages": [{"role": "assistant", "content": "x"}]},  # missing split!
        {"domain_id": "demo_ops", "split": "dev_holdout", "messages": [{"role": "assistant", "content": "x"}]},
        {"domain_id": "clinic_ops", "split": "train", "messages": [{"role": "assistant", "content": "x"}]},
        {"domain_id": "demo_ops", "split": "train", "eval_only": True, "messages": [{"role": "assistant", "content": "x"}]},
    ):
        p = tmp_path / "bad.jsonl"
        p.write_text(json.dumps(bad_row) + "\n", encoding="utf-8")
        with pytest.raises(ValueError):
            iter_train_rows(p, 4096, expected_format="sft")

    # 3. publish_dataset blocks dev_run/sealed_run on train purposes and train_run on eval_benchmark
    with pytest.raises(ValueError, match="train_sft"):
        publish_dataset(tmp_path / "bad_pub1", purpose="train_sft", taskset_dir=tmp_path, dev_run=dev_run)
    with pytest.raises(ValueError, match="eval_benchmark"):
        publish_dataset(tmp_path / "bad_pub2", purpose="eval_benchmark", train_run=dev_run)
    with pytest.raises(ValueError, match="at least one non-empty split"):
        publish_dataset(tmp_path / "bad_pub3", purpose="full_archive")

    # 4. Crisp ValueError when HF tokenizer requested without token_counter_loader
    with pytest.raises(ValueError, match="token_counter_loader"):
        pub_mod.main(["--purpose", "eval_benchmark", "--out", str(tmp_path / "p"), "--tokenizer", "qwen"])

    # 5. CLI subprocess check: active Foundry subcommands succeed; retired `rsi` and `train` fail!
    for subcmd in (["scorecard", "--help"], ["dataset", "publish", "--help"], ["eval", "local", "--help"], ["export", "verl-prompts", "--help"]):
        proc = subprocess.run(
            [sys.executable, "-m", "foundry_v2.cli", *subcmd],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
    for retired in (["rsi", "--help"], ["train", "--help"]):
        proc = subprocess.run(
            [sys.executable, "-m", "foundry_v2.cli", *retired],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        assert proc.returncode != 0


def test_m3_derived_dataset_tamper_card_lies_and_eval_benchmark_never_reads_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded = library_bundle(tmp_path / "env")
    domain = loaded.spec_pack.domain_id
    seed_sha, env_sha = sha256_file(loaded.seed_db), loaded.verify_bundle()
    bps = [replace(bp, split="dev_holdout") for bp in library_tasks(loaded, library_plans()[3])]
    ts_dir = tmp_path / "ts"
    write_task_dataset(ts_dir, bps, environments={domain: env_ref_from_loaded(loaded)}, sampler_name="t")

    # Prove eval_benchmark NEVER parses private/ (load_task_dataset blocked!)
    monkeypatch.setattr(
        pub_mod,
        "load_task_dataset",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("eval_benchmark must not read private/")),
    )
    pub_eval = tmp_path / "pub_eval"
    publish_dataset(pub_eval, purpose="eval_benchmark", taskset_dir=ts_dir)
    assert verify_derived_dataset(pub_eval)["splits"] == ["dev_holdout"]

    def _reseal_card(target: Path, mutator: Any) -> None:
        card_p = target / "dataset_card.json"
        card = json.loads(card_p.read_text(encoding="utf-8"))
        mutator(card)
        card_p.write_text(json.dumps(card, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        lines = [f"{sha256_file(card_p)}  dataset_card.json"]
        for rel in sorted(card.get("files", {})):
            if (target / rel).is_file():
                lines.append(f"{sha256_file(target / rel)}  {rel}")
        (target / "MANIFEST.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 1. Card omitting a split in `splits` while file remains in `files` fails closed!
    bad1 = tmp_path / "bad_omitted"
    publish_dataset(bad1, purpose="eval_benchmark", taskset_dir=ts_dir)
    _reseal_card(bad1, lambda c: c.__setitem__("splits", []))
    with pytest.raises(ValueError, match="invalid splits"):
        verify_derived_dataset(bad1)

    # 2. Card lying about purpose='eval_benchmark' with trainable train split fails closed!
    bad2 = tmp_path / "bad_lie"
    publish_dataset(bad2, purpose="eval_benchmark", taskset_dir=ts_dir)
    (bad2 / "splits" / "dev_holdout.jsonl").rename(bad2 / "splits" / "train.jsonl")
    train_sha = sha256_file(bad2 / "splits" / "train.jsonl")
    _reseal_card(bad2, lambda c: c.update({
        "splits": ["train"], "trainable_splits": ["train"], "train_format": "sft",
        "files": {"splits/train.jsonl": train_sha}, "row_counts": {"train": 2},
        "dev_holdout_included": False,
    }))
    with pytest.raises(ValueError, match="inconsistent with splits"):
        verify_derived_dataset(bad2)

    # 3. dev_holdout split containing clinic_ops fails closed!
    bad3 = tmp_path / "bad_dev_ood"
    publish_dataset(bad3, purpose="eval_benchmark", taskset_dir=ts_dir)
    dev_file = bad3 / "splits" / "dev_holdout.jsonl"
    rows = [json.loads(ln) | {"domain_id": "clinic_ops"} for ln in dev_file.read_text().splitlines() if ln.strip()]
    dev_file.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    _reseal_card(bad3, lambda c: c.__setitem__("files", {"splits/dev_holdout.jsonl": sha256_file(dev_file)}))
    with pytest.raises(ValueError, match="sealed OOD domain forbidden in dev_holdout"):
        verify_derived_dataset(bad3)

    # 4. Scorecard propagates arm checkpoint mismatch (incl. None ckpt sha) into comparison.lineage_matched!
    rec_ok = EpisodeRecord("t-1", domain, "normal_l1_l2", PolicySpec("q", "d", "0" * 64, 8),
                           "", "", {}, (), (), None, VerificationAxes(True, True, True, True, True), "verified_success", 1.0)
    envs = {domain: RunEnvironment(env_sha, seed_sha, "train_eval")}
    r_a = write_run_bundle(
        tmp_path / "ra",
        RunMeta("eval", "q", "d", 8, "dev_holdout", "task_dataset", "c" * 64, envs,
                adapter="/a", adapter_sha256=ADAPTER_SHA_A),
        [trial_from_episode(rec_ok, trial_index=0, split="dev_holdout", env_digest=env_sha, seed_digest=seed_sha)],
    )
    r_b = write_run_bundle(
        tmp_path / "rb",
        RunMeta("eval", "q", "d", 8, "dev_holdout", "task_dataset", "c" * 64, envs,
                adapter="/b", adapter_sha256=ADAPTER_SHA_B),
        [trial_from_episode(rec_ok, trial_index=0, split="dev_holdout", env_digest=env_sha, seed_digest=seed_sha)],
    )
    ckpt_none = tmp_path / "ckpt_none"
    write_checkpoint_toml(ckpt_none, CheckpointMeta(
        method="sft", lora_mode="fresh_sft", base_model="q", special_tokens_frozen=False,
        adapter_sha256=None, global_step=5, max_steps=5,
    ))
    sc = build_scorecard(
        [ArmInput("dev", "a", r_a.run_dir), ArmInput("dev", "b", r_b.run_dir)],
        checkpoints={"a": ckpt_none},
        comparisons={"dev": [("a", "b")]},
    )
    assert sc["lineage_matched"] is False
    assert sc["datasets"]["dev"]["comparisons"][0]["lineage_matched"] is False
    assert any("adapter_sha256" in w for w in sc["datasets"]["dev"]["comparisons"][0]["lineage_warnings"])


def test_m3_ac3_save_trl_checkpoint_bundle_and_multi_domain_eval_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. save_trl_checkpoint_bundle removes 'ref' adapter, verifies C-06 freeze, writes checkpoint.toml (framework="trl")
    deleted: list[str] = []
    start_dir = tmp_path / "start_adapter"
    start_dir.mkdir()
    (start_dir / "adapter_model.safetensors").write_bytes(b"start")
    out_ckpt = tmp_path / "trl_out"

    def _save_peft(d: str) -> None:
        Path(d).mkdir(parents=True, exist_ok=True)
        (Path(d) / "adapter_model.safetensors").write_bytes(b"saved-weights")

    unwrapped = SimpleNamespace(
        peft_config={"default": {}, "ref": {}},
        delete_adapter=lambda name: deleted.append(name),
        save_pretrained=_save_peft,
    )
    trainer = SimpleNamespace(model=unwrapped, accelerator=None)
    monkeypatch.setattr(
        "integrations.trl.common.verify_special_tokens_frozen",
        lambda *_a, **_kw: True,
    )
    saved_meta = save_trl_checkpoint_bundle(
        trainer, out_ckpt,
        method="grpo", lora_mode="grpo", base_model="qwen", start_adapter=start_dir,
        freeze_special_tokens=True, dataset_sha256="a" * 64, seed=0, global_step=8,
        max_steps=8, sample_count=32, assistant_loss_tokens=None,
        peak_vram_allocated_mb=8200.0, peak_vram_reserved_mb=9000.0, gpu_name="FakeGPU",
        metrics={"reward_mean": 0.9},
    )
    assert deleted == ["ref"]
    assert saved_meta.framework == "trl" and saved_meta.special_tokens_verified_equal is True
    assert load_checkpoint_meta(out_ckpt).framework == "trl"
    assert not (out_ckpt / "train_metadata.json").exists()

    # Fail-closed when verify_special_tokens_frozen reports mutation!
    monkeypatch.setattr(
        "integrations.trl.common.verify_special_tokens_frozen",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("trainable_tokens_delta mutated")),
    )
    with pytest.raises(RuntimeError, match="mutated"):
        save_trl_checkpoint_bundle(
            trainer, out_ckpt,
            method="dpo", lora_mode="dpo", base_model="qwen", start_adapter=start_dir,
            freeze_special_tokens=True, dataset_sha256=None, seed=0, global_step=1,
            max_steps=1, sample_count=1, assistant_loss_tokens=None,
            peak_vram_allocated_mb=8000.0, peak_vram_reserved_mb=8500.0, gpu_name="FakeGPU",
        )

    # 2. Multi-domain mixed-split TaskDataset where domain B only exists in train succeeds for dev_holdout eval (no KeyError!)
    loaded = library_bundle(tmp_path / "eval_env")
    domain = loaded.spec_pack.domain_id
    base_bp = next(iter(library_tasks(loaded, renewal(1))))
    train_bp = replace(base_bp, split="train")
    dev_bp = replace(base_bp, task_id="dev-1", split="dev_holdout")
    other_bp = replace(train_bp, domain_id="other_domain_ops", task_id="other-train-1", split="train")
    multi_ts = tmp_path / "multi_domain_ts"
    write_task_dataset(
        multi_ts, [other_bp, dev_bp],
        environments={
            domain: env_ref_from_loaded(loaded),
            "other_domain_ops": env_ref_from_loaded(loaded),
        },
        sampler_name="t",
    )
    eval_out = tmp_path / "multi_eval_out"
    summary = eval_local_run(
        eval_out, driver=LibraryTeacher(), base_model="qwen", clinic=False,
        tasks_dir=multi_ts, bundles=[loaded.bundle_dir], split="dev_holdout",
    )
    assert summary["overall"]["count"] == 1
    assert set(load_run_bundle(eval_out).meta.environments) == {domain}
