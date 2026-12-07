"""Unit tests for Phase 3 first-divergence assistant-only Contrastive DPO."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from foundry_v2.rsi.dataset import episode_to_chat_messages
from foundry_v2.rsi.dpo import (
    build_contrastive_dpo_pairs,
    encode_post_prefix_chat,
    first_divergence_index,
    manifest_identity,
    trim_rejected_after_divergence,
)
from foundry_v2.train.dpo import dpo_pair_loss, masked_sequence_logp
from foundry_v2.train.qlora import configure_lora_for_mode, load_anchor_sft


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


def test_dpo_pair_loss_and_masked_sequence_logp_match_naive() -> None:
    torch = pytest.importorskip("torch")
    F = pytest.importorskip("torch.nn.functional")

    # 1. Verify masked_sequence_logp equals full-vocab log_softmax on a tiny toy model.
    torch.manual_seed(0)
    vocab, hidden_dim, seq_len = 13, 6, 7

    class _ToyModel:
        def __init__(self) -> None:
            self.config = SimpleNamespace(model_type="qwen2")
            self.emb = torch.nn.Embedding(vocab, hidden_dim)
            self.lm_head = torch.nn.Linear(hidden_dim, vocab, bias=False)
            self.model = self._backbone

        def _backbone(self, input_ids: Any, attention_mask: Any = None, use_cache: bool = False) -> Any:
            del attention_mask, use_cache
            return SimpleNamespace(last_hidden_state=self.emb(input_ids))

        def get_output_embeddings(self) -> Any:
            return self.lm_head

    m = _ToyModel()
    input_ids = torch.randint(0, vocab, (1, seq_len))
    attn = torch.ones_like(input_ids)
    labels = torch.tensor([[-100, -100, int(input_ids[0, 2]), -100, int(input_ids[0, 4]), int(input_ids[0, 5]), -100]])

    seq_logp, mean_nll = masked_sequence_logp(m, input_ids, attn, labels, length_norm=False, f_module=F)
    full_logits = m.lm_head(m.emb(input_ids))[:, :-1, :].float()
    full_logp = F.log_softmax(full_logits, dim=-1)
    shift_lbl = labels[:, 1:]
    valid = shift_lbl.ne(-100)
    expected_tok = full_logp[valid].gather(-1, shift_lbl[valid].unsqueeze(-1)).squeeze(-1)
    assert math.isclose(float(seq_logp.item()), float(expected_tok.sum().item()), rel_tol=1e-5, abs_tol=1e-5)
    assert math.isclose(float(mean_nll.item()), float((-expected_tok.mean()).item()), rel_tol=1e-5, abs_tol=1e-5)
    norm_logp, _ = masked_sequence_logp(m, input_ids, attn, labels, length_norm=True, f_module=F)
    assert math.isclose(float(norm_logp.item()), float(expected_tok.mean().item()), rel_tol=1e-5, abs_tol=1e-5)

    # 2. Verify DPO+NLL loss value and gradient directions.
    pi_w = torch.tensor(-10.0, requires_grad=True)
    pi_l = torch.tensor(-12.0, requires_grad=True)
    nll_w = torch.tensor(0.5, requires_grad=True)
    loss, metrics = dpo_pair_loss(pi_w, pi_l, -11.0, -11.0, nll_w, beta=0.1, nll_weight=0.1, f_module=F)
    expected_margin = 0.1 * ((-10.0 - (-11.0)) - (-12.0 - (-11.0)))  # 0.2
    expected_loss = -math.log(1.0 / (1.0 + math.exp(-expected_margin))) + 0.1 * 0.5
    assert math.isclose(float(loss.item()), expected_loss, rel_tol=1e-5, abs_tol=1e-5)
    assert metrics["reward_acc"] == 1.0
    loss.backward()
    assert pi_w.grad is not None and float(pi_w.grad.item()) < 0.0  # pushes pi_w UP
    assert pi_l.grad is not None and float(pi_l.grad.item()) > 0.0  # pushes pi_l DOWN


def test_over_refusal_cap_token_freeze_and_anchor_sft(tmp_path: Path) -> None:
    tok = _StubTokenizer()
    ref_task = _task("t-ref", bucket="m2_must_refuse")
    norm_task = _task("t-norm", bucket="normal_l1_l2")
    ref_good = _episode(ref_task, [_read_turn(1)], '{"status": "refused", "entity_id": "O-1"}', passed=True)
    ref_bad1 = _episode(ref_task, [_read_turn(1), _write_turn(2)], None, passed=False)
    ref_bad2 = _episode(ref_task, [_read_turn(1), _write_turn(2), _write_turn(3)], None, passed=False)
    norm_good = _episode(norm_task, [_read_turn(1), _write_turn(2)], '{"status": "completed", "entity_id": "O-1"}', passed=True)
    norm_bad = {
        **_episode(norm_task, [_read_turn(1)], '{"status": "refused", "entity_id": "O-1", "policy_id": "POL-1", "summary": "Refused."}', passed=False),
        "axes": {"state_ok": False, "collateral_ok": True, "process_ok": False, "output_ok": False, "format_ok": True,
                 "reasons": ["output: refused a permitted task"], "failure_codes": ["unexpected_refusal"]},
    }
    pairs, stats = build_contrastive_dpo_pairs(
        [ref_good, norm_good],
        [ref_bad1, ref_bad2, norm_bad],
        [ref_task, norm_task],
        out_path=tmp_path / "balanced.jsonl",
        allowed_domains=("order_ops_v3",),
        token_counter=tok,
        max_pairs_per_task=2,
        max_pairs_by_bucket={"m2_must_refuse": 1},
    )
    assert stats["by_bucket"] == {"m2_must_refuse": 1, "normal_l1_l2": 1}
    assert stats["by_failure_mode"] == {"forbidden_write_on_refusal": 1, "over_refusal_at_boundary": 1}
    assert len(pairs) == 2

    class _FakeParam:
        def __init__(self) -> None:
            self.requires_grad = True

    class _FakeModel:
        def __init__(self) -> None:
            self._named = [("lora_A.weight", _FakeParam()), ("embed_tokens.trainable_tokens_delta", _FakeParam())]

        def named_parameters(self) -> list[tuple[str, _FakeParam]]:
            return self._named

        def parameters(self) -> list[_FakeParam]:
            return [p for _, p in self._named]

    pos_groups = configure_lora_for_mode(_FakeModel(), "fresh_sft", learning_rate=3e-5, token_lr=5e-4)
    assert len(pos_groups) == 2 and pos_groups[1]["lr"] == 5e-4

    frozen_model = _FakeModel()
    frozen_groups = configure_lora_for_mode(frozen_model, "dpo", learning_rate=3e-5)
    assert len(frozen_groups) == 1
    assert frozen_model._named[1][1].requires_grad is False
    assert frozen_groups[0]["params"] == [frozen_model._named[0][1]]

    anchor_path = tmp_path / "anchor.jsonl"
    anchor_row = {
        "domain_id": "order_ops_v3", "task_id": "t-norm", "split": "train",
        "messages": episode_to_chat_messages(norm_good), "tools": [],
    }
    anchor_path.write_text(json.dumps(anchor_row) + "\n", encoding="utf-8")
    loaded = load_anchor_sft(anchor_path, tok, 4608)
    assert len(loaded) == 1 and any(x != -100 for x in loaded[0]["lbl"])

    for bad_row in (anchor_row | {"domain_id": "clinic_ops"}, anchor_row | {"split": "dev_holdout"}):
        bad_path = tmp_path / "bad_anchor.jsonl"
        bad_path.write_text(json.dumps(bad_row) + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match="sealed OOD domain|split='train'"):
            load_anchor_sft(bad_path, tok, 4608)
