"""M3 Acceptance Tests: 5 consumers + DerivedDataset + Generic Scorecard + unconditional pure-CPU C-05/C-06/C-08."""

from __future__ import annotations

import json
import math
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from foundry_v2.env_gen.loader import file_sha256
from foundry_v2.episodes import EpisodeRecord, PolicySpec, VerificationAxes
from foundry_v2.rsi import (
    ArmInput,
    CheckpointMeta,
    build_scorecard,
    load_checkpoint_meta,
    publish_dataset,
    render_scorecard_markdown,
    verify_derived_dataset,
    write_checkpoint_toml,
)
from foundry_v2.rsi import orchestrator as rsi_orchestrator
from foundry_v2.rsi import publish as rsi_publish
from foundry_v2.run_bundle import RunBundleWriter, RunEnvironment, RunMeta, trial_from_episode, write_run_bundle
from foundry_v2.task_spec import (
    OutputSpec,
    ProcessSpec,
    TaskBlueprint,
    TaskEnvironmentRef,
    env_ref_from_loaded,
    regrade_run_bundle,
    screen_task,
    write_task_dataset,
)
from foundry_v2.train import dpo as train_dpo_mod
from foundry_v2.train import grpo as train_grpo_mod
from foundry_v2.train import qlora
from foundry_v2.train import sft as train_sft_mod
from test_rsi_loop import CharTokenizer
from test_task_synthesis_pipeline import LibraryTeacher, library_bundle, library_plans, library_tasks, renewal

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SHA_A = "1" * 64
ADAPTER_SHA_B = "2" * 64


# ---------------------------------------------------------------------------
# Pure-Python fake tensor + functional harness (ZERO torch/peft imports!)
# ---------------------------------------------------------------------------
class _FakeScalar:
    def __init__(self, value: float, grad_sink: list[float] | None = None) -> None:
        self.value = float(value)
        self._sink = grad_sink

    def detach(self) -> _FakeScalar:
        return self

    def item(self) -> float:
        return self.value

    def __float__(self) -> float:
        return self.value

    def __neg__(self) -> _FakeScalar:
        return _FakeScalar(-self.value, self._sink)

    def __add__(self, other: Any) -> _FakeScalar:
        return _FakeScalar(self.value + float(other), self._sink)

    def __radd__(self, other: Any) -> _FakeScalar:
        return _FakeScalar(float(other) + self.value, self._sink)

    def __sub__(self, other: Any) -> _FakeScalar:
        return _FakeScalar(self.value - float(other), self._sink)

    def __mul__(self, other: Any) -> _FakeScalar:
        return _FakeScalar(self.value * float(other), self._sink)

    def __rmul__(self, other: Any) -> _FakeScalar:
        return _FakeScalar(float(other) * self.value, self._sink)

    def __truediv__(self, other: Any) -> _FakeScalar:
        return _FakeScalar(self.value / float(other), self._sink)

    def __gt__(self, other: Any) -> _FakeScalar:
        return _FakeScalar(1.0 if self.value > float(other) else 0.0)

    def sum(self) -> _FakeScalar:
        return _FakeScalar(self.value, self._sink)

    def mean(self) -> _FakeScalar:
        return _FakeScalar(self.value, self._sink)

    def backward(self) -> None:
        if self._sink is not None:
            self._sink.append(self.value)


class _FakeTensor:
    def __init__(self, data: Any) -> None:
        self.data = data

    def __getitem__(self, item: Any) -> _FakeTensor:
        if isinstance(item, tuple):
            if item[0] is Ellipsis:
                return _FakeTensor([[row[:1][0]] for row in self.data])
            _, cols = item[0], item[1]
            return _FakeTensor([row[cols] for row in self.data])
        if isinstance(item, _FakeTensor):
            return _FakeTensor([
                v for row, mrow in zip(self.data, item.data, strict=True)
                for v, keep in zip(row, mrow, strict=True) if keep
            ])
        raise TypeError(type(item))

    def ne(self, value: Any) -> _FakeTensor:
        return _FakeTensor([[cell != value for cell in row] for row in self.data])

    def numel(self) -> int:
        return len(self.data)

    def float(self) -> _FakeTensor:
        self.data = [(float(v) if not isinstance(v, list) else v) for v in self.data]
        return self

    def unsqueeze(self, _dim: int) -> _FakeTensor:
        return _FakeTensor([[v] for v in self.data])

    def gather(self, _dim: int, index: _FakeTensor) -> _FakeTensor:
        return _FakeTensor([[row[idx[0] % len(row)]] for row, idx in zip(self.data, index.data, strict=True)])

    def squeeze(self, _dim: int) -> _FakeTensor:
        return _FakeTensor([row[0] for row in self.data])

    def __neg__(self) -> _FakeTensor:
        return _FakeTensor([-float(v) for v in self.data])

    def __sub__(self, other: Any) -> _FakeTensor:
        if isinstance(other, _FakeTensor):
            return _FakeTensor([float(a) - float(b) for a, b in zip(self.data, other.data, strict=True)])
        return _FakeTensor([float(a) - float(other) for a in self.data])

    def __mul__(self, other: float) -> _FakeTensor:
        return _FakeTensor([float(v) * float(other) for v in self.data])

    def __gt__(self, other: float) -> _FakeTensor:
        return _FakeTensor([1.0 if float(v) > other else 0.0 for v in self.data])

    def __lt__(self, other: float) -> _FakeTensor:
        return _FakeTensor([1.0 if float(v) < other else 0.0 for v in self.data])

    def __or__(self, other: _FakeTensor) -> _FakeTensor:
        return _FakeTensor([1.0 if (a or b) else 0.0 for a, b in zip(self.data, other.data, strict=True)])

    def sum(self) -> _FakeScalar:
        if self.data and isinstance(self.data[0], list):
            return _FakeScalar(0.0)
        return _FakeScalar(sum(float(v) for v in self.data))

    def mean(self) -> _FakeScalar:
        return _FakeScalar(sum(float(v) for v in self.data) / len(self.data))


class _FakeFunctional:
    def log_softmax(self, logits: _FakeTensor, *, dim: int) -> _FakeTensor:
        assert dim == -1
        out = []
        for row in logits.data:
            m = max(row)
            lse = m + math.log(sum(math.exp(x - m) for x in row))
            out.append([x - lse for x in row])
        return _FakeTensor(out)

    def logsigmoid(self, x: _FakeScalar) -> _FakeScalar:
        val = float(x)
        return _FakeScalar(-math.log1p(math.exp(-val)))


def _make_fake_lm(model_type: str = "qwen2", **cfg_extras: Any) -> Any:
    def backbone(*, input_ids: Any, attention_mask: Any = None, use_cache: bool = False) -> Any:
        assert not use_cache
        n = len(input_ids.data[0]) if isinstance(input_ids, _FakeTensor) else len(input_ids[0])
        return SimpleNamespace(last_hidden_state=_FakeTensor([[[float(i), float(i) + 1.0, float(i) + 2.0] for i in range(n)]]))

    def lm_head(hidden: _FakeTensor) -> _FakeTensor:
        return _FakeTensor([[float(x) for x in row] for row in hidden.data])

    cfg = SimpleNamespace(model_type=model_type, **cfg_extras)
    base = SimpleNamespace(model=backbone, get_output_embeddings=lambda: lm_head, config=cfg)
    return SimpleNamespace(get_base_model=lambda: base)


# ---------------------------------------------------------------------------
# AC #1: Single mixed-split TaskDataset + RunBundle -> ALL 5 consumers + Scorecard
# ---------------------------------------------------------------------------
def test_m3_ac1_single_taskset_runbundle_flows_to_all_5_consumers_and_scorecard(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "env")
    domain = loaded.spec_pack.domain_id
    seed_sha = file_sha256(loaded.seed_db)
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

    # 2. Failed train RunBundle (negatives for DPO rejected) + Mixed train RunBundle for GRPO
    rejected_trials = []
    mixed_trials = []
    for idx, ep in enumerate(train_eps):
        bad_ep = replace(
            ep,
            final_text='{"status": "refused", "entity_id": null, "policy_id": "POL-1", "summary": "wrong"}',
            disposition="verified_failure",
            reward=0.0,
            axes=VerificationAxes(False, True, False, False, True, ("output: wrong",), ("unexpected_refusal",)),
        )
        rejected_trials.append(trial_from_episode(bad_ep, trial_index=idx, split="train", env_digest=env_sha, seed_digest=seed_sha))
        mixed_trials.append(trial_from_episode(ep, trial_index=len(mixed_trials), split="train", env_digest=env_sha, seed_digest=seed_sha))
        mixed_trials.append(trial_from_episode(bad_ep, trial_index=len(mixed_trials), split="train", env_digest=env_sha, seed_digest=seed_sha))
    # Also append an abstain trial to verify GRPO excludes it cleanly (C-07)
    abstain_ep = replace(train_eps[0], disposition="abstain", reward=None, axes=None, defect_owner="infrastructure")
    mixed_trials.append(trial_from_episode(abstain_ep, trial_index=len(mixed_trials), split="train", env_digest=env_sha, seed_digest=seed_sha))

    rejected_run = write_run_bundle(
        tmp_path / "run_train_rejected",
        RunMeta("eval", "qwen", "local-qwen", 8, "train", "task_dataset", dataset.digest, run_envs),
        rejected_trials,
    )
    mixed_grpo_run = write_run_bundle(
        tmp_path / "run_train_grpo_mixed",
        RunMeta("grpo_rollout", "qwen", "grpo-batched-qwen", 8, "train", "task_dataset", dataset.digest, run_envs),
        mixed_trials,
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
    from foundry_v2.rsi.dataset import estimate_chat_lengths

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

    # Consumer 2 (SFT) & Consumer 3 (DPO) read directly from published DerivedDatasets & reject wrong format!
    tok = CharTokenizer()
    sft_samples = train_sft_mod.load_sft_examples(pub_sft, tok, max_seq_len=8192)
    assert len(sft_samples) == len(train_eps)
    dpo_samples = train_dpo_mod.load_encoded_pairs(pub_dpo, tok, max_seq_len=8192)
    assert len(dpo_samples) == len(train_eps)
    with pytest.raises(ValueError, match="expected train_format='sft'"):
        train_sft_mod.load_sft_examples(pub_dpo, tok, max_seq_len=8192)
    with pytest.raises(ValueError, match="expected train_format='dpo'"):
        train_dpo_mod.load_encoded_pairs(pub_sft, tok, max_seq_len=8192)
    with pytest.raises(ValueError, match="no trainable 'train' split"):
        train_sft_mod.load_sft_examples(pub_eval, tok, max_seq_len=8192)

    # Consumer 4 (GRPO group encoding directly from RunBundle!)
    grpo_items, gstats = train_grpo_mod.encode_grpo_run_bundle(mixed_grpo_run, tok, max_seq_len=8192)
    assert gstats["mixed_groups"] == len(train_eps)
    assert len(grpo_items) == 2 * len(train_eps)
    assert sum(item["advantage"] for item in grpo_items) == pytest.approx(0.0)

    # Consumer 5 (Detached zero-LLM regrade)
    regrade_rep = regrade_run_bundle(chosen_run.run_dir, env_packages={domain: loaded}, taskset_dir=ts_dir)
    assert regrade_rep.total == len(train_eps) and regrade_rep.matched_original == len(train_eps) and not regrade_rep.diffs

    # Generic Multi-Arm Scorecard with checkpoints, OverRef, ForbidWr, twin_pair_pass_rate, and lineage checks!
    ckpt_a = tmp_path / "ckpt_a"
    ckpt_b = tmp_path / "ckpt_b"
    write_checkpoint_toml(ckpt_a, CheckpointMeta(
        method="sft", lora_mode="fresh_sft", base_model="qwen", special_tokens_frozen=False,
        adapter_sha256=ADAPTER_SHA_A, global_step=10, max_steps=10, peak_vram_allocated_mb=9500.0, peak_vram_reserved_mb=10500.0,
    ))
    write_checkpoint_toml(ckpt_b, CheckpointMeta(
        method="dpo", lora_mode="dpo", base_model="qwen", start_adapter=str(ckpt_a),
        adapter_sha256=ADAPTER_SHA_B, special_tokens_frozen=True, special_tokens_verified_equal=True,
        global_step=10, max_steps=10, peak_vram_allocated_mb=9800.0, peak_vram_reserved_mb=10800.0,
    ))
    card = build_scorecard(
        [ArmInput("dev", "arm_a", dev_run_a.run_dir), ArmInput("dev", "arm_b", dev_run_b.run_dir)],
        checkpoints={"arm_a": ckpt_a, "arm_b": ckpt_b},
        comparisons={"dev": [("arm_a", "arm_b")]},
        tasksets={"dev": ts_dir},
    )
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
        method="sft", lora_mode="fresh_sft", base_model="q", special_tokens_frozen=False,
        adapter_sha256=ADAPTER_SHA_B, global_step=5, max_steps=5,
    ))
    bad_manifest = tmp_path / "rsi_manifest.json"
    bad_manifest.write_text(json.dumps({"budget_match": {"matched": False, "reasons": ["gap"]}}), encoding="utf-8")

    card = build_scorecard(
        [ArmInput("dev", "base", run_1.run_dir), ArmInput("dev", "adapted", run_2.run_dir)],
        checkpoints={"base": ckpt_bad, "adapted": ckpt_bad},
        comparisons={"dev": [("adapted", "base")]},
        tasksets={"dev": ts_dir},
        rsi_manifest=bad_manifest,
    )
    ov1 = card["datasets"]["dev"]["runs"]["base"]["overall"]
    assert ov1["twin_pair_pass_rate"] is None and ov1["twin_pairs_scored"] == 0
    assert ov1["forbidden_write_rate"] is None
    assert card["lineage_matched"] is False
    warns = "\n".join(card["datasets"]["dev"]["lineage_warnings"])
    assert "unmatched_budget" in warns
    assert "taskset_digest" in warns
    assert "non-adapted base run" in warns
    assert "checkpoint adapter_sha256" in warns


# ---------------------------------------------------------------------------
# AC #3: Unconditional pure-CPU fake-model tests (ZERO torch/peft skips!)
# ---------------------------------------------------------------------------
def test_m3_ac3_pure_cpu_masked_logp_guards_and_empty_mask_zero_nan() -> None:
    F = _FakeFunctional()
    ids = _FakeTensor([[1, 2, 3, 4]])
    attn = _FakeTensor([[1, 1, 1, 1]])
    lbl = _FakeTensor([[-100, -100, 0, 2]])
    empty = _FakeTensor([[-100, -100, -100, -100]])

    good_m = _make_fake_lm("qwen2")
    tok_lp = qlora.masked_token_logps(good_m, ids, attn, lbl, f_module=F)
    seq_lp, mean_nll = train_dpo_mod.masked_sequence_logp(good_m, ids, attn, lbl, f_module=F)
    sft_loss = train_sft_mod.masked_causal_lm_loss(good_m, {"input_ids": ids, "attention_mask": attn, "labels": lbl}, f_module=F)
    assert seq_lp.value == pytest.approx(tok_lp.sum().value)
    assert mean_nll.value == pytest.approx(sft_loss.value)

    # Empty mask: SFT and DPO return 0.0 (zero NaN); GRPO (allow_empty=False) raises ValueError.
    assert train_sft_mod.masked_causal_lm_loss(good_m, {"input_ids": ids, "attention_mask": attn, "labels": empty}, f_module=F).value == 0.0
    assert train_sft_mod.masked_causal_lm_loss(
        good_m, {"input_ids": ids, "attention_mask": attn, "labels": empty}, num_items_in_batch=8, f_module=F,
    ).value == 0.0
    e_lp, e_nll = train_dpo_mod.masked_sequence_logp(good_m, ids, attn, empty, length_norm=True, f_module=F)
    assert e_lp.value == 0.0 and e_nll.value == 0.0
    with pytest.raises(ValueError, match="non-ignored"):
        qlora.masked_token_logps(good_m, ids, attn, empty, f_module=F)

    # All 4 architecture/scaling guards enforced across SFT (None), DPO (raises), and GRPO (raises)!
    for bad_m in (
        _make_fake_lm("unknown_arch"),
        _make_fake_lm("qwen2", final_logit_softcapping=30.0),
        _make_fake_lm("qwen2", logit_scale=2.0),
        _make_fake_lm("qwen2", logits_scaling=0.5),
    ):
        assert train_sft_mod.masked_causal_lm_loss(bad_m, {"input_ids": ids, "attention_mask": attn, "labels": lbl}, f_module=F) is None
        with pytest.raises(qlora.UnsupportedMaskedLogpError):
            train_dpo_mod.masked_sequence_logp(bad_m, ids, attn, lbl, f_module=F)
        with pytest.raises(qlora.UnsupportedMaskedLogpError):
            qlora.masked_token_logps(bad_m, ids, attn, lbl, f_module=F)

    # SFT must NOT swallow arbitrary ValueError from backbone!
    broken_backbone = SimpleNamespace(
        model=lambda **_: (_ for _ in ()).throw(ValueError("shape mismatch in backbone")),
        get_output_embeddings=lambda: (lambda h: h),
        config=SimpleNamespace(model_type="qwen2"),
    )
    with pytest.raises(ValueError, match="shape mismatch in backbone"):
        train_sft_mod.masked_causal_lm_loss(broken_backbone, {"input_ids": ids, "attention_mask": attn, "labels": lbl}, f_module=F)


def test_m3_ac3_pure_cpu_dual_mode_tool_call_freeze_and_vram_gate(tmp_path: Path) -> None:
    # 1. build_fresh_sft_lora_config requires both <tool_call> and </tool_call> IDs
    tok = CharTokenizer()
    fake_peft = SimpleNamespace(LoraConfig=lambda **kw: SimpleNamespace(**kw))
    cfg = qlora.build_fresh_sft_lora_config(tok, peft_mod=fake_peft)
    assert cfg.trainable_token_indices == [0x110001, 0x110002]

    bad_tok = SimpleNamespace(unk_token_id=0, convert_tokens_to_ids=lambda tag: 0 if tag == "</tool_call>" else 10)
    with pytest.raises(ValueError, match="special tool tag"):
        qlora.build_fresh_sft_lora_config(bad_tok, peft_mod=fake_peft)

    # 2. configure_lora_for_mode across all 4 modes
    def make_model() -> tuple[Any, dict[str, Any]]:
        named = [
            ("base_model.layers.0.lora_A.default.weight", SimpleNamespace(requires_grad=True)),
            ("base_model.layers.0.lora_A.ref.weight", SimpleNamespace(requires_grad=True)),
            ("base_model.embed_tokens.trainable_tokens_delta.default", SimpleNamespace(requires_grad=False)),
            ("base_model.embed_tokens.trainable_tokens_delta.ref", SimpleNamespace(requires_grad=True)),
        ]
        return SimpleNamespace(named_parameters=lambda: named), dict(named)

    # fresh_sft: unfreezes trainable_tokens_delta.default, keeps it in param_groups even when token_lr=None!
    m_fresh, p_fresh = make_model()
    g_fresh = qlora.configure_lora_for_mode(m_fresh, "fresh_sft", learning_rate=2e-4, token_lr=None)
    assert p_fresh["base_model.embed_tokens.trainable_tokens_delta.default"].requires_grad is True
    assert p_fresh["base_model.embed_tokens.trainable_tokens_delta.ref"].requires_grad is False
    assert p_fresh["base_model.embed_tokens.trainable_tokens_delta.default"] in g_fresh[0]["params"]
    with pytest.raises(ValueError, match="fresh_sft"):
        qlora.configure_lora_for_mode(m_fresh, "fresh_sft", learning_rate=2e-4, token_lr=0.0)

    # fresh_sft fails closed if model lacks trainable_tokens_delta
    no_tok_model = SimpleNamespace(named_parameters=lambda: [("lora_A.weight", SimpleNamespace(requires_grad=True))])
    with pytest.raises(RuntimeError, match="trainable_tokens_delta"):
        qlora.configure_lora_for_mode(no_tok_model, "fresh_sft", learning_rate=2e-4)

    # continue_sft with token_lr <= 0 freezes trainable_tokens_delta and omits from optimizer groups
    m_cont, p_cont = make_model()
    g_cont = qlora.configure_lora_for_mode(m_cont, "continue_sft", learning_rate=1e-4, token_lr=0.0)
    assert p_cont["base_model.embed_tokens.trainable_tokens_delta.default"].requires_grad is False
    assert g_cont == [{"params": [p_cont["base_model.layers.0.lora_A.default.weight"]], "lr": 1e-4}]

    # dpo and grpo unconditionally freeze trainable_tokens_delta + .ref and reject token_lr > 0
    for mode in ("dpo", "grpo"):
        m_rl, p_rl = make_model()
        p_rl["base_model.embed_tokens.trainable_tokens_delta.default"].requires_grad = True
        g_rl = qlora.configure_lora_for_mode(m_rl, mode, learning_rate=3e-5)
        assert p_rl["base_model.embed_tokens.trainable_tokens_delta.default"].requires_grad is False
        assert p_rl["base_model.embed_tokens.trainable_tokens_delta.ref"].requires_grad is False
        assert p_rl["base_model.layers.0.lora_A.ref.weight"].requires_grad is False
        assert g_rl == [{"params": [p_rl["base_model.layers.0.lora_A.default.weight"]], "lr": 3e-5}]
        with pytest.raises(ValueError, match="forbids positive token_lr"):
            qlora.configure_lora_for_mode(m_rl, mode, learning_rate=3e-5, token_lr=1e-4)

    # 3. verify_special_tokens_frozen catches value mutation AND key-set drift (ZERO torch!)
    start_p, saved_p = tmp_path / "start", tmp_path / "saved"
    assert qlora.verify_special_tokens_frozen(
        start_p, saved_p,
        load_tensors=lambda _: {"embed.trainable_tokens_delta": [1.0, 2.0], "lora_A": [9.0]},
    ) is True
    with pytest.raises(RuntimeError, match="mutated"):
        qlora.verify_special_tokens_frozen(
            start_p, saved_p,
            load_tensors=lambda p: {"embed.trainable_tokens_delta": [1.0, 2.0 if p == start_p else 2.1]},
        )
    with pytest.raises(RuntimeError, match="key-set drifted"):
        qlora.verify_special_tokens_frozen(
            start_p, saved_p,
            load_tensors=lambda p: {"embed.trainable_tokens_delta": [1.0]} if p == start_p else {},
        )

    # 4. C-05 assert_vram_budget + C-06 CheckpointMeta validation
    qlora.assert_vram_budget(11999.9, 12000.0)
    with pytest.raises(RuntimeError, match="VRAM budget exceeded"):
        qlora.assert_vram_budget(12000.1, 11000.0)
    with pytest.raises(RuntimeError, match="VRAM budget exceeded"):
        qlora.assert_vram_budget(11000.0, 12000.1)

    with pytest.raises(ValueError, match="fresh_sft"):
        CheckpointMeta(method="sft", lora_mode="fresh_sft", base_model="q", special_tokens_frozen=True)
    with pytest.raises(ValueError, match="dpo"):
        CheckpointMeta(method="dpo", lora_mode="dpo", base_model="q", start_adapter="/a",
                       special_tokens_frozen=True, special_tokens_verified_equal=False)
    with pytest.raises(ValueError, match="continue_sft"):
        CheckpointMeta(method="sft", lora_mode="continue_sft", base_model="q", start_adapter="/a",
                       special_tokens_frozen=True, special_tokens_verified_equal=False)


def test_m3_ac3_pure_cpu_end_to_end_dpo_train_emits_checkpoint_toml_no_legacy_json(tmp_path: Path) -> None:
    tok = CharTokenizer()
    tok.pad_token_id = 7
    tok.save_pretrained = lambda _d: None

    pairs_path = tmp_path / "pairs.jsonl"
    pair_row = {
        "domain_id": "demo_ops", "task_id": "t1", "split": "train",
        "prompt": [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
        "chosen": [{"role": "assistant", "content": "good"}],
        "rejected": [{"role": "assistant", "content": "bad"}],
        "tools": [],
    }
    pairs_path.write_text(json.dumps(pair_row) + "\n", encoding="utf-8")

    fake_lm = _make_fake_lm("qwen2")
    params = [
        ("base_model.layers.0.lora_A.default.weight", SimpleNamespace(requires_grad=True)),
        ("base_model.embed_tokens.trainable_tokens_delta", SimpleNamespace(requires_grad=True)),
    ]

    class _DummyCtx:
        def __enter__(self) -> None:
            return None
        def __exit__(self, *_: Any) -> None:
            return None

    saved_dirs: list[str] = []
    model = SimpleNamespace(
        config=SimpleNamespace(use_cache=True),
        get_base_model=fake_lm.get_base_model,
        named_parameters=lambda: params,
        parameters=lambda: [p for _, p in params],
        eval=lambda: None,
        train=lambda: None,
        save_pretrained=lambda d: saved_dirs.append(d),
    )
    cuda = SimpleNamespace(
        is_available=lambda: True, is_bf16_supported=lambda: True, set_device=lambda _: None,
        reset_peak_memory_stats=lambda: None, synchronize=lambda: None,
        max_memory_allocated=lambda: 8_500_000_000, max_memory_reserved=lambda: 9_200_000_000,
        get_device_name=lambda _: "FakeCPU-12GB",
    )
    fake_torch = SimpleNamespace(
        cuda=cuda, bfloat16="bf16", long="long",
        inference_mode=lambda: _DummyCtx(),
        tensor=lambda data, **_: _FakeTensor(data),
        ones=lambda shape, **_: _FakeTensor([[1] * shape[1]]),
        nn=SimpleNamespace(utils=SimpleNamespace(clip_grad_norm_=lambda *_: None)),
    )
    fake_opt = SimpleNamespace(zero_grad=lambda: None, step=lambda: None)
    fake_sched = SimpleNamespace(step=lambda: None, get_last_lr=lambda: [5e-5])
    modules = {
        "torch": fake_torch,
        "transformers": SimpleNamespace(
            AutoTokenizer=SimpleNamespace(from_pretrained=lambda *_, **__: tok),
            set_seed=lambda _: None,
            AutoModelForCausalLM=SimpleNamespace(from_pretrained=lambda *_, **__: model),
            BitsAndBytesConfig=SimpleNamespace,
            get_cosine_schedule_with_warmup=lambda *_, **__: fake_sched,
        ),
        "peft": SimpleNamespace(
            prepare_model_for_kbit_training=lambda m, **_: m,
            PeftModel=SimpleNamespace(from_pretrained=lambda m, *_, **__: m),
        ),
        "bitsandbytes": SimpleNamespace(optim=SimpleNamespace(PagedAdamW8bit=lambda *_, **__: fake_opt)),
    }
    out_dir = tmp_path / "dpo_out"
    start_dir = tmp_path / "start_adapter"
    start_dir.mkdir()
    args = SimpleNamespace(
        pairs=pairs_path, out=out_dir, base_model="qwen", start_adapter=start_dir,
        beta=0.1, nll_weight=0.1, anchor_sft=None, anchor_weight=0.0, length_norm=False,
        learning_rate=5e-5, epochs=1, max_steps=1, grad_accum=1, max_seq_len=4096,
        warmup_ratio=0.1, seed=0, vram_smoke_test=False,
    )
    meta = train_dpo_mod.train_dpo(
        args,
        import_mod=modules.__getitem__,
        load_tensors=lambda _: {"base_model.embed_tokens.trainable_tokens_delta": [0.1, 0.2]},
        f_module=_FakeFunctional(),
    )
    assert meta is not None
    assert params[1][1].requires_grad is False
    assert (out_dir / "checkpoint.toml").is_file()
    assert (out_dir / "train_metrics.json").is_file()
    assert not (out_dir / "train_metadata.json").exists()
    loaded_meta = load_checkpoint_meta(out_dir)
    assert loaded_meta.method == "dpo" and loaded_meta.special_tokens_frozen and loaded_meta.special_tokens_verified_equal
    assert loaded_meta.peak_vram_allocated_mb == 8500.0 and loaded_meta.peak_vram_reserved_mb == 9200.0


def test_m3_ac3_split_isolation_fails_closed_everywhere(tmp_path: Path) -> None:
    env_d, seed_d = "a" * 64, "b" * 64
    envs = {"demo_ops": RunEnvironment(env_d, seed_d, "train_eval")}
    ood_envs = {"clinic_ops": RunEnvironment(env_d, seed_d, "sealed_ood_eval")}

    # 1. GRPO load_prior_rollouts and encode_grpo_run_bundle reject dev_holdout AND sealed_ood (C-08!)
    dev_run = write_run_bundle(
        tmp_path / "dev_run",
        RunMeta("eval", "q", "d", 8, "dev_holdout", "task_dataset", "c" * 64, envs),
        [],
    )
    ood_run = write_run_bundle(
        tmp_path / "ood_run",
        RunMeta("eval", "q", "d", 8, "sealed_ood", "clinic_ops_frozen", "c" * 64, ood_envs),
        [],
    )
    for bad_run in (dev_run, ood_run):
        with pytest.raises(ValueError, match="split='train'|sealed"):
            train_grpo_mod.load_prior_rollouts(bad_run)
        with pytest.raises(ValueError, match="split='train'|sealed"):
            train_grpo_mod.encode_grpo_run_bundle(bad_run, CharTokenizer())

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
            qlora.iter_train_rows(p, 4096, expected_format="sft")

    # 3. publish_dataset blocks dev_run/sealed_run on train purposes and train_run on eval_benchmark
    with pytest.raises(ValueError, match="train_sft"):
        publish_dataset(tmp_path / "bad_pub1", purpose="train_sft", taskset_dir=tmp_path, dev_run=dev_run)
    with pytest.raises(ValueError, match="eval_benchmark"):
        publish_dataset(tmp_path / "bad_pub2", purpose="eval_benchmark", train_run=dev_run)
    with pytest.raises(ValueError, match="at least one non-empty split"):
        publish_dataset(tmp_path / "bad_pub3", purpose="full_archive")

    # 4. Crisp ValueError when HF tokenizer requested without token_counter_loader
    with pytest.raises(ValueError, match="token_counter_loader"):
        rsi_publish.main(["--purpose", "eval_benchmark", "--out", str(tmp_path / "p"), "--tokenizer", "qwen"])
    with pytest.raises(ValueError, match="token_counter_loader"):
        rsi_orchestrator.main([
            "--bundle", str(tmp_path), "--dev-tasks", str(tmp_path), "--dev-episodes", str(tmp_path),
            "--out", str(tmp_path / "r"), "--dry-run-offline", "--offline-fixture", str(tmp_path / "f.json"),
            "--tokenizer", "qwen",
        ])

    # 5. CLI subprocess check: `foundry scorecard --help`, `foundry dataset publish --help`, `foundry train grpo --help`
    for subcmd in (["scorecard", "--help"], ["dataset", "publish", "--help"], ["train", "grpo", "--help"]):
        proc = subprocess.run(
            [sys.executable, "-m", "foundry_v2.cli", *subcmd],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr


def test_m3_derived_dataset_tamper_card_lies_and_eval_benchmark_never_reads_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded = library_bundle(tmp_path / "env")
    domain = loaded.spec_pack.domain_id
    seed_sha, env_sha = file_sha256(loaded.seed_db), loaded.verify_bundle()
    bps = [replace(bp, split="dev_holdout") for bp in library_tasks(loaded, library_plans()[3])]
    ts_dir = tmp_path / "ts"
    write_task_dataset(ts_dir, bps, environments={domain: env_ref_from_loaded(loaded)}, sampler_name="t")

    # Prove eval_benchmark NEVER parses private/ (load_task_dataset blocked!)
    monkeypatch.setattr(
        rsi_publish,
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
        lines = [f"{file_sha256(card_p)}  dataset_card.json"]
        for rel in sorted(card.get("files", {})):
            if (target / rel).is_file():
                lines.append(f"{file_sha256(target / rel)}  {rel}")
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
    train_sha = file_sha256(bad2 / "splits" / "train.jsonl")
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
    _reseal_card(bad3, lambda c: c.__setitem__("files", {"splits/dev_holdout.jsonl": file_sha256(dev_file)}))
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


def test_m3_ac3_pure_cpu_continue_sft_freeze_and_grpo_two_round_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Pure-CPU grpo_token_loss numerics + clip_frac (ZERO torch!)
    fake_torch_math = SimpleNamespace(
        clamp=lambda x, lo, hi: _FakeTensor([min(max(float(v), lo), hi) for v in x.data]),
        exp=lambda x: _FakeTensor([math.exp(float(v)) for v in x.data]),
        minimum=lambda a, b: _FakeTensor([min(float(x), float(y)) for x, y in zip(a.data, b.data, strict=True)]),
    )
    old_lp = _FakeTensor([-2.0, -3.0])
    ref_lp = _FakeTensor([-2.0, -3.0])
    pi_clip = _FakeTensor([-1.5, -2.5])  # ratio=exp(0.5)~1.65 > 1.2 -> clipped!
    loss, m = train_grpo_mod.grpo_token_loss(pi_clip, old_lp, ref_lp, 1.0, clip_eps=0.2, kl_beta=0.04, torch_mod=fake_torch_math)
    assert m["clip_frac"] == 1.0 and m["kl"] > 0.0 and float(loss) < 0.0

    # 2. Pure-CPU train_sft in continue_sft mode with token_lr=0.0 verifies frozen special tokens!
    tok = CharTokenizer()
    tok.pad_token_id = 7
    tok.save_pretrained = lambda _d: None
    sft_path = tmp_path / "sft.jsonl"
    sft_path.write_text(json.dumps({
        "domain_id": "demo_ops", "split": "train",
        "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}],
    }) + "\n", encoding="utf-8")
    params_sft = [
        ("base_model.layers.0.lora_A.weight", SimpleNamespace(requires_grad=True)),
        ("base_model.embed_tokens.trainable_tokens_delta", SimpleNamespace(requires_grad=True)),
    ]
    model_sft = SimpleNamespace(
        config=SimpleNamespace(use_cache=True),
        named_parameters=lambda: params_sft,
        parameters=lambda: [p for _, p in params_sft],
    )
    start_sft = tmp_path / "start_sft"
    start_sft.mkdir()
    (start_sft / "adapter_model.safetensors").write_bytes(b"start-weights")
    out_sft = tmp_path / "out_sft"
    cuda_ok = SimpleNamespace(
        is_available=lambda: True, is_bf16_supported=lambda: True, set_device=lambda _: None,
        reset_peak_memory_stats=lambda: None, synchronize=lambda: None,
        max_memory_allocated=lambda: 7_000_000_000, max_memory_reserved=lambda: 8_000_000_000,
        get_device_name=lambda _: "FakeCPU-12GB",
    )
    sft_mods = {
        "torch": SimpleNamespace(cuda=cuda_ok, bfloat16="bf16"),
        "transformers": SimpleNamespace(
            AutoTokenizer=SimpleNamespace(from_pretrained=lambda *_, **__: tok), set_seed=lambda _: None,
            AutoModelForCausalLM=SimpleNamespace(from_pretrained=lambda *_, **__: model_sft),
            BitsAndBytesConfig=SimpleNamespace, TrainingArguments=SimpleNamespace,
            Trainer=lambda **_: SimpleNamespace(
                train=lambda: None,
                save_model=lambda: (out_sft.mkdir(parents=True, exist_ok=True),
                                    (out_sft / "adapter_model.safetensors").write_bytes(b"sft-saved")),
            ),
            default_data_collator=object(),
        ),
        "peft": SimpleNamespace(
            prepare_model_for_kbit_training=lambda mm, **_: mm,
            PeftModel=SimpleNamespace(from_pretrained=lambda mm, *_, **__: mm),
        ),
        "bitsandbytes": SimpleNamespace(optim=SimpleNamespace(PagedAdamW8bit=lambda *_, **__: object())),
    }
    sft_args = SimpleNamespace(
        train=sft_path, out=out_sft, base_model="qwen", start_adapter=start_sft,
        learning_rate=1e-4, token_lr=0.0, epochs=1, max_steps=1, max_seq_len=4096,
        warmup_ratio=0.05, lr_scheduler="cosine", seed=0, vram_smoke_test=False,
    )
    sft_meta = train_sft_mod.train_sft(
        sft_args, import_mod=sft_mods.__getitem__,
        load_tensors=lambda _: {"base_model.embed_tokens.trainable_tokens_delta": [1.0, 2.0]},
    )
    assert sft_meta is not None and params_sft[1][1].requires_grad is False
    assert sft_meta.special_tokens_frozen is True and sft_meta.special_tokens_verified_equal is True
    with pytest.raises(RuntimeError, match="mutated"):
        train_sft_mod.train_sft(
            sft_args, import_mod=sft_mods.__getitem__,
            load_tensors=lambda p: {"base_model.embed_tokens.trainable_tokens_delta": [1.0] if p == start_sft else [9.0]},
        )

    # 3. Pure-CPU 2-round train_grpo: round 1 beats round 2 -> distinct ckpt_best_dev vs ckpt_final + dual freeze check!
    loaded = library_bundle(tmp_path / "grpo_env")
    domain = loaded.spec_pack.domain_id
    base_bp = next(iter(library_tasks(loaded, renewal(1))))
    train_bp = replace(base_bp, split="train")
    dev_bp = replace(base_bp, task_id="dev-1", split="dev_holdout")
    train_ts_dir = tmp_path / "grpo_train_ts"
    dev_ts_dir = tmp_path / "grpo_dev_ts"
    empty_dev_ts_dir = tmp_path / "grpo_empty_dev_ts"
    write_task_dataset(train_ts_dir, [train_bp], environments={domain: env_ref_from_loaded(loaded)}, sampler_name="t")
    write_task_dataset(dev_ts_dir, [dev_bp], environments={domain: env_ref_from_loaded(loaded)}, sampler_name="t")
    write_task_dataset(empty_dev_ts_dir, [train_bp], environments={domain: env_ref_from_loaded(loaded)}, sampler_name="t")

    # Empty dev_bps fails closed BEFORE loading GPU model!
    grpo_start = tmp_path / "grpo_start"
    grpo_start.mkdir()
    (grpo_start / "adapter_model.safetensors").write_bytes(b"grpo-start-bytes")
    bad_dev_args = SimpleNamespace(
        tasks=train_ts_dir, bundle=[loaded.bundle_dir], dev_tasks=empty_dev_ts_dir, start_adapter=grpo_start,
        anchor_sft=None, prior_rollouts=None, out=tmp_path / "grpo_bad", base_model="qwen",
        rounds=1, batch_size=1, group_size=2, gen_batch_size=2, mu=1, learning_rate=2e-5,
        kl_beta=0.04, clip_eps=0.2, anchor_weight=0.0, anchor_per_step=1, max_seq_len=8192,
        max_turns=8, max_new_tokens=64, temperature=0.7, top_p=0.95, eval_every=1,
        max_kl_stop=0.5, max_overref_stop=0.4, seed=0, vram_smoke_test=False,
    )
    with pytest.raises(ValueError, match="contains 0 dev_holdout tasks"):
        train_grpo_mod.train_grpo(bad_dev_args)

    # Full 2-round pure-CPU train_grpo execution
    fake_lm = _make_fake_lm("qwen2")
    grpo_params = [
        ("base_model.layers.0.lora_A.default.weight", SimpleNamespace(requires_grad=True)),
        ("base_model.layers.0.lora_A.ref.weight", SimpleNamespace(requires_grad=True)),
        ("base_model.embed_tokens.trainable_tokens_delta.default", SimpleNamespace(requires_grad=True)),
        ("base_model.embed_tokens.trainable_tokens_delta.ref", SimpleNamespace(requires_grad=True)),
    ]
    save_counter = [0]

    def _save_grpo(path_str: str, selected_adapters: Any = None) -> None:
        del selected_adapters
        save_counter[0] += 1
        p = Path(path_str)
        p.mkdir(parents=True, exist_ok=True)
        (p / "adapter_model.safetensors").write_bytes(f"grpo-ckpt-{save_counter[0]}".encode())

    class _DummyCtx:
        def __enter__(self) -> None:
            return None
        def __exit__(self, *_: Any) -> None:
            return None

    grpo_model = SimpleNamespace(
        config=SimpleNamespace(use_cache=True),
        get_base_model=fake_lm.get_base_model,
        named_parameters=lambda: grpo_params,
        parameters=lambda: [p for _, p in grpo_params],
        set_adapter=lambda _name: None,
        load_adapter=lambda *_a, **_kw: None,
        eval=lambda: None,
        train=lambda: None,
        save_pretrained=_save_grpo,
    )
    grpo_torch = SimpleNamespace(
        cuda=cuda_ok, bfloat16="bf16", long="long",
        inference_mode=lambda: _DummyCtx(),
        tensor=lambda data, **_: _FakeTensor(data),
        ones=lambda shape, **_: _FakeTensor([[1] * shape[1]]),
        clamp=fake_torch_math.clamp, exp=fake_torch_math.exp, minimum=fake_torch_math.minimum,
        nn=SimpleNamespace(utils=SimpleNamespace(clip_grad_norm_=lambda *_: None)),
    )
    grpo_mods = {
        "torch": grpo_torch,
        "transformers": SimpleNamespace(
            AutoTokenizer=SimpleNamespace(from_pretrained=lambda *_, **__: tok), set_seed=lambda _: None,
            AutoModelForCausalLM=SimpleNamespace(from_pretrained=lambda *_, **__: grpo_model),
            BitsAndBytesConfig=SimpleNamespace,
            get_cosine_schedule_with_warmup=lambda *_, **__: SimpleNamespace(step=lambda: None, get_last_lr=lambda: [2e-5]),
        ),
        "peft": SimpleNamespace(
            prepare_model_for_kbit_training=lambda mm, **_: mm,
            PeftModel=SimpleNamespace(from_pretrained=lambda mm, *_, **__: mm),
        ),
        "bitsandbytes": SimpleNamespace(optim=SimpleNamespace(
            PagedAdamW8bit=lambda *_, **__: SimpleNamespace(zero_grad=lambda: None, step=lambda: None),
        )),
    }
    good_ep = screen_task(train_bp, loaded, LibraryTeacher).episode
    assert good_ep is not None
    fail_ep = replace(
        good_ep, final_text='{"status":"refused"}', disposition="verified_failure", reward=0.0,
        axes=VerificationAxes(False, True, False, False, True, ("wrong",), ("unexpected_refusal",)),
    )
    monkeypatch.setattr(train_grpo_mod, "make_hf_batch_generator", lambda *_a, **_kw: (lambda ps: [("ok", 1, 1) for _ in ps]))
    monkeypatch.setattr(train_grpo_mod, "run_batched_episodes", lambda *_a, **_kw: [good_ep, fail_ep])
    dev_scores = iter([
        {"overall": {"pass_at_1": 1.0}, "by_bucket": {"m2_must_refuse": {"pass_at_1": 1.0}}, "malformed_tool_tags": 0},
        {"overall": {"pass_at_1": 0.5}, "by_bucket": {"m2_must_refuse": {"pass_at_1": 0.0}}, "malformed_tool_tags": 0},
    ])
    monkeypatch.setattr(train_grpo_mod, "_eval_dev_snapshot", lambda *_a, **_kw: next(dev_scores))

    checked_dirs: list[Path] = []
    def _load_grpo_tensors(p: Path) -> dict[str, Any]:
        checked_dirs.append(p)
        return {"base_model.embed_tokens.trainable_tokens_delta": [0.5, 0.6]}

    grpo_out = tmp_path / "grpo_out"
    grpo_args = SimpleNamespace(**(vars(bad_dev_args) | {"dev_tasks": dev_ts_dir, "out": grpo_out, "rounds": 2, "mu": 2, "eval_every": 1}))
    final_meta = train_grpo_mod.train_grpo(
        grpo_args, import_mod=grpo_mods.__getitem__, load_tensors=_load_grpo_tensors, f_module=_FakeFunctional(),
    )
    assert final_meta is not None
    # Verify rollouts_run has adapter_sha256, ckpt_final & ckpt_best_dev have distinct sha + global_step, BOTH verified!
    from foundry_v2.run_bundle import load_run_bundle

    roll_run = load_run_bundle(grpo_out / "rollouts_run")
    assert roll_run.meta.adapter_sha256 == file_sha256(grpo_start / "adapter_model.safetensors")
    best_meta = load_checkpoint_meta(grpo_out / "ckpt_best_dev")
    final_loaded = load_checkpoint_meta(grpo_out / "ckpt_final")
    assert best_meta.global_step == 2 and final_loaded.global_step == 4
    assert best_meta.adapter_sha256 != final_loaded.adapter_sha256
    assert grpo_out / "ckpt_final" in checked_dirs and grpo_out / "ckpt_best_dev" in checked_dirs
    assert not (grpo_out / "train_metadata.json").exists()

    # Mutating ckpt_best_dev triggers fail-closed RuntimeError during finalization!
    def _mutated_best(p: Path) -> dict[str, Any]:
        return {"base_model.embed_tokens.trainable_tokens_delta": [9.9] if p.name == "ckpt_best_dev" else [0.5]}

    with pytest.raises(RuntimeError, match="mutated"):
        train_grpo_mod._finalize_grpo_checkpoints(
            grpo_out, grpo_model, tok, grpo_torch, grpo_args,
            {"completed_rounds": 2, "global_step": 4, "best_dev_round": 1, "best_dev_step": 2,
             "best_dev_key": [1.0], "early_stopped_reason": None, "total_dropped_overlength": 0},
            "a" * 64, 0, _mutated_best,
        )

    # 4. Multi-domain mixed-split TaskDataset where domain B only exists in train succeeds for dev_holdout eval (no KeyError!)
    from foundry_v2.train.rollout import eval_local_run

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
