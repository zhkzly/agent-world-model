"""Unit tests for Phase 3 first-divergence assistant-only Contrastive DPO."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from integrations.llamafactory.export_dataset import export_llamafactory_dataset
from integrations.trl.common import (
    assert_vram_budget,
    step0_parity_probe_ids,
    sync_and_verify_ref_adapter,
    verify_special_tokens_frozen,
    verify_step0_ref_parity,
)
from integrations.trl.dpo_trl import AssistantOnlyPreferenceCollator, build_dpo_masked_example, select_smoke_dpo_rows

from foundry_v2.episodes import VerificationAxes
from foundry_v2.publish.dataset import episode_to_chat_messages
from foundry_v2.publish.dpo import (
    build_contrastive_dpo_pairs,
    encode_post_prefix_chat,
    first_divergence_index,
    manifest_identity,
    trim_rejected_after_divergence,
)
from foundry_v2.publish.publish import publish_dataset
from foundry_v2.run_bundle import RunEnvironment, RunMeta, sha256_file, trial_from_episode, write_run_bundle
from foundry_v2.task_spec import env_ref_from_loaded, screen_task, write_task_dataset
from test_task_synthesis_pipeline import LibraryTeacher, library_bundle, library_plans, library_tasks, renewal


class _StubTokenizer:
    """Minimal chat-template tokenizer preserving assistant turn boundaries with EOS=99."""

    eos_token_id = 99

    def apply_chat_template(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: Any = None,
        tokenize: bool = True,
        add_generation_prompt: bool = False,
        return_dict: bool = False,
    ) -> list[int]:
        del tools, tokenize, return_dict
        ids: list[int] = [1]
        for msg in messages:
            role_id = {"system": 10, "user": 11, "assistant": 12, "tool": 13}[msg["role"]]
            ids.append(role_id)
            body = str(msg.get("content", ""))
            if "tool_calls" in msg:
                body += json.dumps(msg["tool_calls"], sort_keys=True)
            ids.extend(20 + (b % 70) for b in body.encode("utf-8")[:16])
            ids.append(self.eos_token_id)
        if add_generation_prompt:
            ids.append(12)
        return ids


def _task(task_id: str = "t-ref-1", domain: str = "order_ops_v3", bucket: str = "m2_must_refuse") -> dict[str, Any]:
    return {
        "domain_id": domain,
        "task_id": task_id,
        "scenario_family": f"fam-{task_id}",
        "split": "train",
        "bucket": bucket,
        "mechanism_tag": bucket,
        "complexity": "L3",
        "bundle_digest": "b" * 64,
        "seed_digest": "s" * 64,
        "effective_workspace_digest": None,
        "reset_start": {"clock_utc": "2026-03-12T12:00:00Z"},
        "fault_rules": [],
        "process_spec": {"read_tools": ["get_order"], "write_tools": ["cancel_order"]},
    }


def _episode(task: dict[str, Any], turns: list[dict[str, Any]], final_text: str | None, *, passed: bool) -> dict[str, Any]:
    return {
        "domain_id": task["domain_id"],
        "task_id": task["task_id"],
        "bucket": task["bucket"],
        "system_prompt": "Follow policy.",
        "instruction": "Cancel order O-1.",
        "reset_observation": {"clock_utc": "2026-03-12T12:00:00Z"},
        "tool_specs": [{"name": "get_order", "description": "read", "input_schema": {"type": "object"}}],
        "policy": {"model_id": "m", "driver_id": "d", "system_prompt_digest": "x", "max_turns": 12},
        "turns": turns,
        "final_text": final_text,
        "disposition": "verified_success" if passed else "verified_failure",
        "reward": 1.0 if passed else 0.0,
        "tool_parse_errors": 0,
        "axes": {
            "state_ok": True,
            "collateral_ok": True,
            "process_ok": passed,
            "output_ok": passed,
            "format_ok": final_text is not None,
            "reasons": [] if passed else ["process: forbidden write attempted on must-refuse task"],
            "failure_codes": [] if passed else ["forbidden_write_on_refusal"],
        },
    }


def _read_turn(idx: int) -> dict[str, Any]:
    return {
        "turn_index": idx,
        "raw_text": None,
        "calls": [
            {
                "call_id": f"c{idx}",
                "tool_name": "get_order",
                "arguments": {"order_id": "O-1"},
                "observation": {"ok": True, "data": {"status": "delivered"}},
            }
        ],
    }


def _write_turn(idx: int) -> dict[str, Any]:
    return {
        "turn_index": idx,
        "raw_text": None,
        "calls": [
            {
                "call_id": f"w{idx}",
                "tool_name": "cancel_order",
                "arguments": {"order_id": "O-1"},
                "observation": {"ok": False, "error": {"code": "window_expired"}},
            }
        ],
    }


def test_first_divergence_and_loop_trimming_and_post_prefix_masking(tmp_path: Path) -> None:
    task = _task()
    chosen_ep = _episode(task, [_read_turn(1)], '{"status": "refused", "entity_id": "O-1"}', passed=True)
    # 6 repeated forbidden writes (loop bloat) after sharing identical turn 1 read!
    rejected_ep = _episode(task, [_read_turn(1), *(_write_turn(i) for i in range(2, 8))], None, passed=False)

    good_msgs = episode_to_chat_messages(chosen_ep)
    bad_msgs = episode_to_chat_messages(rejected_ep)
    div = first_divergence_index(good_msgs, bad_msgs)
    assert div == 4  # [system, user, asst_read_1, tool_read_1] shared!

    trimmed = trim_rejected_after_divergence(bad_msgs, div, max_assistant_turns=2)
    assert trimmed[-1]["role"] == "assistant"
    assert sum(1 for m in trimmed[div:] if m["role"] == "assistant") == 2

    tok = _StubTokenizer()
    ids, labels = encode_post_prefix_chat(trimmed, [], tok, div)
    # Shared prefix + all tool messages must be masked to -100; only 2 post-div assistant turns supervised.
    prefix_len = len(tok.apply_chat_template(trimmed[:div], tokenize=True, add_generation_prompt=True))
    assert all(x == -100 for x in labels[: prefix_len - 1])
    supervised = [x for x in labels if x != -100]
    assert len(supervised) > 0
    assert len(ids) == len(labels)

    out_path = tmp_path / "dpo_pairs.jsonl"
    pairs, stats = build_contrastive_dpo_pairs(
        [chosen_ep],
        [rejected_ep],
        [task],
        out_path=out_path,
        allowed_domains=("order_ops_v3",),
        token_counter=tok,
        max_rejected_turns_after_div=2,
    )
    assert len(pairs) == 1
    pair = pairs[0]
    assert pair["divergence_index"] == 4
    assert pair["shared_prefix_turns"] == 1
    assert pair["failure_mode"] == "forbidden_write_on_refusal"
    assert pair["manifest_identity"] == manifest_identity(task)
    assert pair["rejected"][-1]["role"] == "assistant"
    assert stats["tasks_with_valid_pair"] == 1
    assert stats["tasks_without_valid_negative"] == 0
    assert stats["pair_coverage_rate"] == 1.0


def test_build_dpo_pairs_rejects_manifest_mismatch_and_sealed_domains(tmp_path: Path) -> None:
    task = _task()
    chosen_ep = _episode(task, [_read_turn(1)], '{"status": "refused"}', passed=True)
    bad_ep = _episode(task, [_read_turn(1), _write_turn(2)], None, passed=False)
    tok = _StubTokenizer()

    # Mismatched explicit reset_start or fault_rules or bundle_digest is rejected.
    bad_variants = [
        bad_ep | {"reset_start": {"clock_utc": "2026-03-13T00:00:00Z"}},
        bad_ep | {"fault_rules": [{"mode": "post_commit_drop"}]},
        bad_ep | {"bundle_digest": "0" * 64},
    ]
    pairs, stats = build_contrastive_dpo_pairs(
        [chosen_ep],
        bad_variants,
        [task],
        out_path=tmp_path / "empty.jsonl",
        allowed_domains=("order_ops_v3",),
        token_counter=tok,
    )
    assert pairs == []
    assert stats["tasks_without_valid_negative"] == 1

    with pytest.raises(ValueError, match="sealed OOD domain"):
        build_contrastive_dpo_pairs(
            [chosen_ep], [bad_ep], [task], out_path=tmp_path / "x.jsonl",
            allowed_domains=("clinic_ops",), token_counter=tok,
        )


def test_refusal_share_cap_exact_fraction_round_robin_and_publish_defaults(tmp_path: Path) -> None:
    tok = _StubTokenizer()

    def _make_pair_inputs(
        tid: str, domain: str, bucket: str,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        t = _task(tid, domain=domain, bucket=bucket)
        if bucket == "m2_must_refuse":
            good = _episode(t, [_read_turn(1)], '{"status": "refused", "entity_id": "O-1"}', passed=True)
            bad = _episode(t, [_read_turn(1), _write_turn(2)], None, passed=False)
        else:
            good = _episode(t, [_read_turn(1), _write_turn(2)], '{"status": "completed", "entity_id": "O-1"}', passed=True)
            bad = {
                **_episode(t, [_read_turn(1)], '{"status": "refused", "entity_id": "O-1"}', passed=False),
                "axes": {
                    "state_ok": False, "collateral_ok": True, "process_ok": False, "output_ok": False,
                    "format_ok": True, "reasons": ["unexpected_refusal"], "failure_codes": ["unexpected_refusal"],
                },
            }
        return t, good, bad

    # 1. Domain round-robin + exact Fraction cap + with_valid recompute:
    # 4 non-refusal pairs + 6 refusal pairs across 2 domains with max_refusal_share=0.4 -> cap = int(4 * 2/3) = 2
    tasks, chosen, rejected = [], [], []
    for i in range(4):
        t, g, b = _make_pair_inputs(f"t-norm-{i}", "order_ops_v3", "normal_l1_l2")
        tasks.append(t)
        chosen.append(g)
        rejected.append(b)
    for i, dom in enumerate(("order_ops_v3", "order_ops_v3", "order_ops_v3", "warehouse_ops_v4", "warehouse_ops_v4", "warehouse_ops_v4")):
        t, g, b = _make_pair_inputs(f"t-ref-{i}", dom, "m2_must_refuse")
        tasks.append(t)
        chosen.append(g)
        rejected.append(b)
    pairs, stats = build_contrastive_dpo_pairs(
        chosen, rejected, tasks,
        out_path=tmp_path / "capped.jsonl",
        allowed_domains=("order_ops_v3", "warehouse_ops_v4"),
        token_counter=tok,
        max_refusal_share=0.4,
    )
    assert len(pairs) == 6
    assert stats["dropped_refusal_cap"] == 4
    assert stats["tasks_with_valid_pair"] == 6
    assert stats["by_bucket"] == {"m2_must_refuse": 2, "normal_l1_l2": 4}
    ref_domains = [p["domain_id"] for p in pairs if p["bucket"] == "m2_must_refuse"]
    assert ref_domains == ["order_ops_v3", "warehouse_ops_v4"]

    # 2. IEEE-754 float trap: 3 non-refusal + 8 refusal at max_refusal_share=0.7.
    # Naive float: int(3 * 0.7 / (1 - 0.7)) == 6; exact Fraction("0.7"): 3 * (7/10) / (3/10) == 7!
    f_tasks, f_ch, f_rj = [], [], []
    for i in range(3):
        t, g, b = _make_pair_inputs(f"fn-{i}", "order_ops_v3", "normal_l1_l2")
        f_tasks.append(t)
        f_ch.append(g)
        f_rj.append(b)
    for i in range(8):
        t, g, b = _make_pair_inputs(f"fr-{i}", "order_ops_v3", "m2_must_refuse")
        f_tasks.append(t)
        f_ch.append(g)
        f_rj.append(b)
    f_pairs, f_stats = build_contrastive_dpo_pairs(
        f_ch, f_rj, f_tasks, out_path=tmp_path / "exact_frac.jsonl",
        allowed_domains=("order_ops_v3",), token_counter=tok, max_refusal_share=0.7,
    )
    assert len(f_pairs) == 10 and f_stats["dropped_refusal_cap"] == 1
    assert f_stats["by_bucket"]["m2_must_refuse"] == 7

    # 3. 0 non-refusal pairs + max_refusal_share=0.4 -> cap=0, with_valid empty
    zero_pairs, zero_stats = build_contrastive_dpo_pairs(
        chosen[4:], rejected[4:], tasks[4:], out_path=tmp_path / "zero_nonref.jsonl",
        allowed_domains=("order_ops_v3", "warehouse_ops_v4"), token_counter=tok, max_refusal_share=0.4,
    )
    assert zero_pairs == [] and zero_stats["dropped_refusal_cap"] == 6 and zero_stats["tasks_with_valid_pair"] == 0

    for bad_share in (0.0, 1.0, -0.1, 1.5, True, float("nan")):
        with pytest.raises(ValueError, match="max_refusal_share"):
            build_contrastive_dpo_pairs(
                chosen[:1], rejected[:1], tasks[:1], out_path=tmp_path / "bad.jsonl",
                allowed_domains=("order_ops_v3",), max_refusal_share=bad_share,  # type: ignore[arg-type]
            )

    # 4. publish_dataset defaults to max_refusal_share=0.4 and allows max_refusal_share=None (--no-refusal-cap)
    lib = library_bundle(tmp_path / "lib")
    dom = lib.spec_pack.domain_id
    env_sha, seed_sha = lib.verify_bundle(), sha256_file(lib.seed_db)
    bps, eps = [], []
    for p in [*library_plans()[2:4], renewal(1)]:
        for bp in library_tasks(lib, p):
            rep = screen_task(bp, lib, LibraryTeacher)
            assert rep.episode is not None
            bps.append(bp)
            eps.append(rep.episode)
    # Add 2 extra m2_must_refuse tasks so refusal pairs exceed 40% (> 2/5 -> 4/7 = 57.1%)
    ref_base = [(bp, ep) for bp, ep in zip(bps, eps, strict=True) if bp.bucket == "m2_must_refuse"][0]
    for dup_i in range(2):
        dup_tid = f"{ref_base[0].task_id}-extra-{dup_i}"
        bps.append(replace(ref_base[0], task_id=dup_tid, scenario_family=f"{ref_base[0].scenario_family}-extra-{dup_i}"))
        eps.append(replace(ref_base[1], task_id=dup_tid))
    ts_dir = tmp_path / "ts"
    ds = write_task_dataset(ts_dir, bps, environments={dom: env_ref_from_loaded(lib)}, sampler_name="t")
    run_envs = {dom: RunEnvironment(env_sha, seed_sha, "train_eval")}
    c_run = write_run_bundle(
        tmp_path / "c_run", RunMeta("teacher", "q", "scripted", 8, "train", "task_dataset", ds.digest, run_envs),
        [trial_from_episode(ep, trial_index=i, split="train", env_digest=env_sha, seed_digest=seed_sha) for i, ep in enumerate(eps)],
    )
    r_eps = [
        replace(
            ep,
            final_text='{"status": "wrong"}',
            disposition="verified_failure",
            reward=0.0,
            axes=VerificationAxes(
                False, True, False, False, True, ("wrong",),
                ("forbidden_write_on_refusal" if ep.bucket == "m2_must_refuse" else "unexpected_refusal",),
            ),
        )
        for ep in eps
    ]
    r_run = write_run_bundle(
        tmp_path / "r_run", RunMeta("eval", "q", "local-qwen", 8, "train", "task_dataset", ds.digest, run_envs),
        [trial_from_episode(ep, trial_index=i, split="train", env_digest=env_sha, seed_digest=seed_sha) for i, ep in enumerate(r_eps)],
    )
    capped_dir, uncapped_dir = tmp_path / "pub_capped", tmp_path / "pub_uncapped"
    c_card = publish_dataset(capped_dir, purpose="train_dpo", taskset_dir=ts_dir, chosen_run=c_run.run_dir, rejected_run=r_run.run_dir)
    u_card = publish_dataset(uncapped_dir, purpose="train_dpo", taskset_dir=ts_dir, chosen_run=c_run.run_dir, rejected_run=r_run.run_dir, max_refusal_share=None)
    assert u_card["row_counts"]["train"] > c_card["row_counts"]["train"]
    capped_rows = [json.loads(ln) for ln in (capped_dir / "splits" / "train.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    ref_count = sum(1 for r in capped_rows if r["bucket"] == "m2_must_refuse")
    assert ref_count * 5 <= len(capped_rows) * 2  # <= 40% refusal share


def test_trl_dpo_masked_example_collator_and_smoke_selector(tmp_path: Path) -> None:
    tok = _StubTokenizer()
    task = _task()
    chosen_ep = _episode(task, [_read_turn(1)], '{"status": "refused", "entity_id": "O-1"}', passed=True)
    rejected_ep = _episode(task, [_read_turn(1), _write_turn(2), _write_turn(3)], None, passed=False)
    pairs, _ = build_contrastive_dpo_pairs(
        [chosen_ep], [rejected_ep], [task],
        out_path=tmp_path / "pairs.jsonl", allowed_domains=("order_ops_v3",), token_counter=tok,
    )
    row = pairs[0]
    ex = build_dpo_masked_example(row, tok, max_seq_len=4096)
    assert len(ex["chosen_ids"]) == len(ex["chosen_assistant_mask"])
    assert len(ex["rejected_ids"]) == len(ex["rejected_assistant_mask"])
    assert sum(ex["chosen_assistant_mask"]) > 0 and sum(ex["rejected_assistant_mask"]) > 0
    # Wait: rejected contains a tool turn followed by an assistant turn -> mask must include 0 tokens on tool role!
    assert any(m == 0 for m in ex["rejected_assistant_mask"])

    with pytest.raises(ValueError, match="max_seq_len"):
        build_dpo_masked_example(row, tok, max_seq_len=10)

    class _MaskTensor:
        def __init__(self, rows: list[list[int]]) -> None:
            self.rows = rows
            self.shape = (len(rows), len(rows[0]))
            self.dtype = "int64"
            self.device = "cpu"

        def __mul__(self, other: _MaskTensor) -> _MaskTensor:
            return _MaskTensor([[a * b for a, b in zip(r1, r2, strict=True)] for r1, r2 in zip(self.rows, other.rows, strict=True)])

    seq_len = len(ex["prompt_ids"]) + max(len(ex["chosen_ids"]), len(ex["rejected_ids"]))
    fake_torch = SimpleNamespace(tensor=lambda data, **_: _MaskTensor(data))
    collator = AssistantOnlyPreferenceCollator(
        lambda items: {
            "prompt_input_ids": items,
            "completion_mask": _MaskTensor([[1] * seq_len, [1] * seq_len]),
        },
        torch_mod=fake_torch,
    )
    batch = collator([ex])
    assert batch["completion_mask"].rows[0][: len(ex["prompt_ids"])] == [0] * len(ex["prompt_ids"])
    assert batch["completion_mask"].rows[1][len(ex["prompt_ids"]) : len(ex["prompt_ids"]) + len(ex["rejected_assistant_mask"])] == ex["rejected_assistant_mask"]

    trunc_collator = AssistantOnlyPreferenceCollator(
        lambda _items: {"completion_mask": _MaskTensor([[1] * 4, [1] * 4])},
        torch_mod=fake_torch,
    )
    with pytest.raises(ValueError, match="truncated"):
        trunc_collator([ex])

    short_ex = {**ex, "chosen_ids": ex["chosen_ids"][:2], "chosen_assistant_mask": ex["chosen_assistant_mask"][:2]}
    long_ex = {**ex, "prompt_ids": [*ex["prompt_ids"], 55, 56]}
    smoked = select_smoke_dpo_rows([short_ex, long_ex], grad_accum=3)
    assert len(smoked) == 3 and all(s is long_ex for s in smoked)


def test_trl_common_ref_sync_step0_parity_and_vram_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeData:
        dtype = "f32"
        device = "cpu"

        def __init__(self, v: float) -> None:
            self.v = v

        def to(self, **_kw: Any) -> _FakeData:
            return self

        def copy_(self, other: _FakeData) -> None:
            self.v = other.v

    class _FakeParam:
        def __init__(self, v: float, *, requires_grad: bool = True) -> None:
            self.data = _FakeData(v)
            self.requires_grad = requires_grad

        def __eq__(self, other: object) -> bool:
            return isinstance(other, _FakeParam) and self.data.v == other.data.v

    named = [
        ("base_model.layers.0.lora_A.default.weight", _FakeParam(1.25)),
        ("base_model.layers.0.lora_A.ref.weight", _FakeParam(9.99)),
        ("base_model.embed_tokens.trainable_tokens_delta.default", _FakeParam(2.5)),
        ("base_model.embed_tokens.trainable_tokens_delta.ref", _FakeParam(0.0)),
    ]
    adapters: list[str] = []
    peft_model = SimpleNamespace(
        peft_config={"default": {}, "ref": {}},
        named_parameters=lambda: named,
        set_adapter=lambda name: adapters.append(name),
    )
    trainer_ok = SimpleNamespace(ref_model=None, model=peft_model, accelerator=None)
    sync_and_verify_ref_adapter(trainer_ok, tmp_path / "start")
    assert named[1][1].data.v == 1.25 and named[1][1].requires_grad is False
    # Critical PEFT bug regression: `.default` suffix (not `.default.`) MUST also sync & freeze!
    assert named[3][1].data.v == 2.5 and named[3][1].requires_grad is False
    assert named[2][1].requires_grad is False
    assert adapters[-1] == "default"

    with pytest.raises(RuntimeError, match="duplicate ref_model"):
        sync_and_verify_ref_adapter(SimpleNamespace(ref_model=object()), tmp_path / "start")

    class _LogitTensor:
        def __init__(self, vals: list[float]) -> None:
            self.vals = vals

        def float(self) -> _LogitTensor:
            return self

        def __sub__(self, other: _LogitTensor) -> _LogitTensor:
            return _LogitTensor([a - b for a, b in zip(self.vals, other.vals, strict=True)])

        def abs(self) -> _LogitTensor:
            return _LogitTensor([abs(v) for v in self.vals])

        def max(self) -> _LogitTensor:
            return _LogitTensor([max(self.vals)])

        def item(self) -> float:
            return self.vals[0]

    class _NoGrad:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_: object) -> None:
            return None

    monkeypatch.setitem(__import__("sys").modules, "torch", SimpleNamespace(no_grad=_NoGrad))
    active_adapter = ["default"]
    logit_model = SimpleNamespace(
        set_adapter=lambda n: active_adapter.__setitem__(0, n),
        named_parameters=lambda: [],
        __call__=lambda **_kw: SimpleNamespace(
            logits=_LogitTensor([1.0, 2.0] if active_adapter[0] == "default" else [1.0, 2.0])
        ),
    )
    # Using callable class so `unwrapped(...)` works directly:
    class _CallableModel:
        def __init__(self, ref_vals: list[float]) -> None:
            self.mode = "default"
            self.ref_vals = ref_vals

        def set_adapter(self, name: str) -> None:
            self.mode = name

        def named_parameters(self) -> list[tuple[str, Any]]:
            return []

        def __call__(self, **_kw: Any) -> Any:
            return SimpleNamespace(logits=_LogitTensor([1.0, 2.0] if self.mode == "default" else self.ref_vals))

    del logit_model
    assert verify_step0_ref_parity(_CallableModel([1.0, 2.0 + 1e-6]), [1], [1]) < 1e-4
    with pytest.raises(RuntimeError, match="parity failed"):
        verify_step0_ref_parity(_CallableModel([1.0, 2.5]), [1], [1])

    probe_tok = SimpleNamespace(convert_tokens_to_ids=lambda tag: {"<tool_call>": 151657, "</tool_call>": 151658}[tag])
    assert step0_parity_probe_ids(probe_tok, list(range(100)), prefix_len=8) == [*range(8), 151657, 151658]

    assert_vram_budget(11999.9, 12000.0)
    with pytest.raises(RuntimeError, match="VRAM budget exceeded"):
        assert_vram_budget(12000.1, 11000.0)
    assert verify_special_tokens_frozen(
        tmp_path / "a", tmp_path / "b",
        load_tensors=lambda _: {"embed.trainable_tokens_delta": [1.0, 2.0], "lora_A": [9.0]},
    ) is True


def test_llamafactory_export_sft_dpo_and_c08_guards(tmp_path: Path) -> None:
    lib = library_bundle(tmp_path / "lib")
    dom = lib.spec_pack.domain_id
    env_sha, seed_sha = lib.verify_bundle(), sha256_file(lib.seed_db)
    bps, eps = [], []
    for bp in library_tasks(lib, renewal(1)):
        rep = screen_task(bp, lib, LibraryTeacher)
        assert rep.episode is not None
        bps.append(bp)
        eps.append(rep.episode)
    dev_bp = replace(bps[0], task_id="dev-1", split="dev_holdout")
    ts_dir = tmp_path / "ts"
    ds = write_task_dataset(ts_dir, [*bps, dev_bp], environments={dom: env_ref_from_loaded(lib)}, sampler_name="t")
    run_envs = {dom: RunEnvironment(env_sha, seed_sha, "train_eval")}
    train_run = write_run_bundle(
        tmp_path / "tr", RunMeta("teacher", "q", "scripted", 8, "train", "task_dataset", ds.digest, run_envs),
        [trial_from_episode(eps[0], trial_index=0, split="train", env_digest=env_sha, seed_digest=seed_sha)],
    )
    pub_sft = tmp_path / "pub_sft"
    publish_dataset(pub_sft, purpose="train_sft", taskset_dir=ts_dir, train_run=train_run.run_dir)
    lf_out = tmp_path / "lf_out"
    sft_summary = export_llamafactory_dataset(pub_sft, lf_out, name="foundry_sft")
    assert sft_summary["exported_count"] == 1
    info = json.loads((lf_out / "dataset_info.json").read_text(encoding="utf-8"))
    assert info["foundry_sft"]["formatting"] == "sharegpt"
    sft_rows = json.loads((lf_out / "foundry_sft.json").read_text(encoding="utf-8"))
    assert sft_rows[0]["system"] and sft_rows[0]["conversations"][-1]["from"] == "gpt"

    # eval_benchmark must fail closed (C-08)
    dev_run = write_run_bundle(
        tmp_path / "dev_r", RunMeta("eval", "q", "local-qwen", 8, "dev_holdout", "task_dataset", ds.digest, run_envs),
        [trial_from_episode(replace(eps[0], task_id="dev-1"), trial_index=0, split="dev_holdout", env_digest=env_sha, seed_digest=seed_sha)],
    )
    pub_eval = tmp_path / "pub_eval"
    publish_dataset(pub_eval, purpose="eval_benchmark", taskset_dir=ts_dir, dev_run=dev_run.run_dir)
    with pytest.raises(ValueError, match="no trainable 'train' split"):
        export_llamafactory_dataset(pub_eval, lf_out, name="bad")

    # DPO ShareGPT export skips multi-turn & parallel_or_mixed, keeping single-turn tool_call/gpt
    dpo_dir = tmp_path / "pub_dpo"
    single_row = {
        "domain_id": dom, "task_id": "t1", "split": "train", "bucket": "m2_must_refuse",
        "prompt": [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}],
        "chosen": [{"role": "assistant", "content": "No."}],
        "rejected": [{"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "cancel", "arguments": '{"id": 1}'}}]}],
        "tools": [],
    }
    multi_row = {**single_row, "chosen": [{"role": "assistant", "content": "A"}, {"role": "assistant", "content": "B"}]}
    (dpo_dir / "splits").mkdir(parents=True)
    (dpo_dir / "splits" / "train.jsonl").write_text(json.dumps(single_row) + "\n" + json.dumps(multi_row) + "\n", encoding="utf-8")
    t_sha = sha256_file(dpo_dir / "splits" / "train.jsonl")
    card = {
        "schema_version": "foundry-derived-dataset/1",
        "purpose": "train_dpo",
        "splits": ["train"],
        "trainable_splits": ["train"],
        "train_format": "dpo",
        "dev_holdout_included": False,
        "sealed_ood_included": False,
        "domains": [dom],
        "row_counts": {"train": 2},
        "files": {"splits/train.jsonl": t_sha},
    }
    (dpo_dir / "dataset_card.json").write_text(json.dumps(card, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    c_sha = sha256_file(dpo_dir / "dataset_card.json")
    (dpo_dir / "MANIFEST.sha256").write_text(f"{c_sha}  dataset_card.json\n{t_sha}  splits/train.jsonl\n", encoding="utf-8")
    dpo_summary = export_llamafactory_dataset(dpo_dir, lf_out, name="foundry_dpo")
    assert dpo_summary["exported_count"] == 1 and dpo_summary["skipped"]["multi_turn"] == 1
    dpo_recs = json.loads((lf_out / "foundry_dpo.json").read_text(encoding="utf-8"))
    assert dpo_recs[0]["chosen"] == {"from": "gpt", "value": "No."}
    assert dpo_recs[0]["rejected"]["from"] == "function_call"
