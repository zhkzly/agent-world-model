"""Unit tests for Phase 4 guarded on-policy Dr.GRPO / RLVR trainer."""

from __future__ import annotations

import inspect
import math
import resource
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from foundry_v2.train.grpo import (
    build_round_schedule,
    dr_grpo_advantages,
    grpo_token_loss,
    is_mixed_group,
)
from foundry_v2.train.qlora import configure_lora_for_mode, ensure_nofile_limit, masked_token_logps
from foundry_v2.train.rollout import BatchedPromptCoordinator, make_hf_batch_generator


def _task(tid: str, bucket: str, *, fam: str | None = None, domain: str = "order_ops_v3", split: str = "train") -> dict[str, Any]:
    return {
        "domain_id": domain,
        "task_id": tid,
        "scenario_family": fam or f"fam-{tid}",
        "split": split,
        "bucket": bucket,
        "mechanism_tag": bucket,
    }


def test_dr_grpo_advantages_zero_mean_without_std_scaling() -> None:
    assert dr_grpo_advantages([]) == []
    adv_14 = dr_grpo_advantages([1.0, 0.0, 0.0, 0.0])
    assert adv_14 == pytest.approx([0.75, -0.25, -0.25, -0.25])
    assert sum(adv_14) == pytest.approx(0.0)
    adv_24 = dr_grpo_advantages([1.0, 1.0, 0.0, 0.0])
    assert adv_24 == pytest.approx([0.5, 0.5, -0.5, -0.5])
    assert dr_grpo_advantages([0.0, 0.0, 0.0, 0.0]) == [0.0, 0.0, 0.0, 0.0]
    assert dr_grpo_advantages([1.0, 1.0, 1.0, 1.0]) == [0.0, 0.0, 0.0, 0.0]
    assert is_mixed_group([1.0, 0.0, 0.0, 0.0]) is True
    assert is_mixed_group([0.0, 0.0, 0.0, 0.0]) is False
    assert is_mixed_group([1.0, 1.0, 1.0, 1.0]) is False


def test_build_round_schedule_stratified_twins_mixed_first_and_rejects_sealed() -> None:
    tasks = [
        _task("t-ref-1", "m2_must_refuse", fam="twin-a"),
        _task("t-ins-1", "m2_just_inside", fam="twin-a"),
        _task("t-ref-2", "m2_must_refuse", fam="twin-b"),
        _task("t-ins-2", "m2_just_inside", fam="twin-b"),
        _task("t-ref-3", "m2_must_refuse", fam="single-r"),
        _task("t-post-1", "m1_post_commit_drop", fam="p1"),
        _task("t-pre-1", "m1_pre_commit_drop", fam="pr1"),
        _task("t-norm-1", "normal_l1_l2", fam="n1"),
        _task("t-norm-2", "normal_l1_l2", fam="n2"),
    ]
    prior = [
        {"domain_id": "order_ops_v3", "task_id": "t-ref-2", "disposition": "verified_success", "reward": 1.0},
        {"domain_id": "order_ops_v3", "task_id": "t-ref-2", "disposition": "verified_failure", "reward": 0.0},
        {"domain_id": "order_ops_v3", "task_id": "t-ins-2", "disposition": "verified_success", "reward": 1.0},
        {"domain_id": "order_ops_v3", "task_id": "t-ins-2", "disposition": "verified_failure", "reward": 0.0},
        {"domain_id": "order_ops_v3", "task_id": "t-ref-1", "disposition": "verified_failure", "reward": 0.0},
        {"domain_id": "order_ops_v3", "task_id": "t-ins-1", "disposition": "verified_success", "reward": 1.0},
    ]
    sched = build_round_schedule(tasks, num_rounds=3, batch_size=8, seed=0, prior_rollouts=prior)
    assert len(sched) == 3
    for batch in sched:
        assert len(batch) == 8
        keys = {(r["domain_id"], r["task_id"]) for r in batch}
        assert len(keys) == 8
        assert {"m2_must_refuse", "m2_just_inside", "m1_post_commit_drop", "m1_pre_commit_drop", "normal_l1_l2"} <= {
            r["bucket"] for r in batch
        }
    # Round 1 must co-schedule mixed M2 twin pair (t-ref-2, t-ins-2) first!
    r1_ids = {r["task_id"] for r in sched[0]}
    assert {"t-ref-2", "t-ins-2"} <= r1_ids

    with pytest.raises(ValueError, match="sealed OOD domain"):
        build_round_schedule([_task("c1", "normal_l1_l2", domain="clinic_ops")], num_rounds=1, batch_size=1, seed=0)


def test_batched_prompt_coordinator_dynamic_shrink_and_error_propagation() -> None:
    seen_sizes: list[int] = []

    def fake_gen(prompts: list[str]) -> list[tuple[str, int, int]]:
        seen_sizes.append(len(prompts))
        return [(f"reply:{p}", 10, 5) for p in prompts]

    turn_targets = [1, 3, 2, 2]
    coord = BatchedPromptCoordinator(len(turn_targets), fake_gen)
    transcripts: list[list[str]] = [[] for _ in turn_targets]

    def worker(wid: int) -> None:
        try:
            for step in range(turn_targets[wid]):
                reply, _, _ = coord.request(wid, f"w{wid}-t{step}")
                transcripts[wid].append(reply)
        finally:
            coord.finish(wid)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(len(turn_targets))]
    for th in threads:
        th.start()
    coord.serve()
    for th in threads:
        th.join()

    assert seen_sizes == [4, 3, 1]
    assert [len(t) for t in transcripts] == turn_targets

    # Verify exception from generator propagates to serve and waiting workers without deadlock.
    def failing_gen(prompts: list[str]) -> list[tuple[str, int, int]]:
        raise RuntimeError("boom")

    coord2 = BatchedPromptCoordinator(2, failing_gen)
    worker_errors: list[BaseException] = []

    def bad_worker(wid: int) -> None:
        try:
            coord2.request(wid, "p")
        except BaseException as exc:
            worker_errors.append(exc)
        finally:
            coord2.finish(wid)

    t2 = [threading.Thread(target=bad_worker, args=(i,)) for i in range(2)]
    for th in t2:
        th.start()
    with pytest.raises(RuntimeError, match="boom"):
        coord2.serve()
    for th in t2:
        th.join()
    assert len(worker_errors) == 2


def test_grpo_loss_masked_logps_and_adapter_grad_freeze() -> None:
    torch = pytest.importorskip("torch")
    F = pytest.importorskip("torch.nn.functional")

    # 1. Verify masked_token_logps matches naive full-vocab token log_softmax.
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
    tok_lp = masked_token_logps(m, input_ids, attn, labels, f_module=F)
    full_lp = F.log_softmax(m.lm_head(m.emb(input_ids))[:, :-1, :].float(), dim=-1)
    shift_lbl = labels[:, 1:]
    valid = shift_lbl.ne(-100)
    expected = full_lp[valid].gather(-1, shift_lbl[valid].unsqueeze(-1)).squeeze(-1)
    assert torch.allclose(tok_lp, expected, rtol=1e-5, atol=1e-5)

    # 2. Verify k3 KL == 0 at pi==ref and >= 0 otherwise, plus advantage sign & PPO clip.
    old = torch.tensor([-2.0, -3.0])
    ref = torch.tensor([-2.0, -3.0])
    pi_eq = torch.tensor([-2.0, -3.0], requires_grad=True)
    loss_pos, m_pos = grpo_token_loss(pi_eq, old, ref, 1.0, clip_eps=0.2, kl_beta=0.04, torch_mod=torch)
    assert math.isclose(m_pos["kl"], 0.0, abs_tol=1e-7)
    loss_pos.backward()
    assert pi_eq.grad is not None and (pi_eq.grad < 0).all()

    pi_neg = torch.tensor([-1.9, -2.9], requires_grad=True)
    loss_neg, m_neg = grpo_token_loss(pi_neg, old, ref, -1.0, clip_eps=0.2, kl_beta=0.04, torch_mod=torch)
    assert m_neg["kl"] > 0.0
    loss_neg.backward()
    assert pi_neg.grad is not None and (pi_neg.grad > 0).all()

    # Clipped positive advantage: ratio > 1.2 -> PG grad zeroed, only KL grad remains (for kl_beta=0 -> grad=0).
    pi_clip = torch.tensor([-1.5, -2.5], requires_grad=True)  # exp(0.5)=1.648 > 1.2
    loss_clip, m_clip = grpo_token_loss(pi_clip, old, ref, 1.0, clip_eps=0.2, kl_beta=0.0, torch_mod=torch)
    assert m_clip["clip_frac"] == 1.0
    loss_clip.backward()
    assert pi_clip.grad is not None and torch.allclose(pi_clip.grad, torch.zeros_like(pi_clip), atol=1e-7)

    # 3. Verify configure_lora_for_mode(..., 'grpo') freezes trainable_tokens_delta and .ref.
    class _FakeNamedModel:
        def __init__(self) -> None:
            self._named = [
                ("base_model.model.layers.0.lora_A.default.weight", torch.nn.Parameter(torch.ones(2))),
                ("base_model.model.layers.0.lora_A.ref.weight", torch.nn.Parameter(torch.ones(2))),
                ("base_model.model.embed_tokens.token_adapter.trainable_tokens_delta.default", torch.nn.Parameter(torch.ones(2))),
                ("base_model.model.embed_tokens.token_adapter.trainable_tokens_delta.ref", torch.nn.Parameter(torch.ones(2))),
            ]

        def named_parameters(self) -> list[tuple[str, Any]]:
            return self._named

        def parameters(self) -> list[Any]:
            return [p for _, p in self._named]

    fake = _FakeNamedModel()
    kept = configure_lora_for_mode(fake, "grpo", learning_rate=2e-5)[0]["params"]
    assert len(kept) == 1 and kept[0] is fake._named[0][1]
    assert fake._named[1][1].requires_grad is False
    assert fake._named[2][1].requires_grad is False
    assert fake._named[3][1].requires_grad is False


def test_ensure_nofile_limit_and_gen_batch_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(resource, "getrlimit", lambda _k: (1024, 65536))
    monkeypatch.setattr(resource, "setrlimit", lambda _k, lim: calls.append(lim))
    assert ensure_nofile_limit(65536) == (1024, 65536)
    assert calls == [(65536, 65536)]

    calls.clear()
    monkeypatch.setattr(resource, "getrlimit", lambda _k: (1024, 4096))
    assert ensure_nofile_limit(65536) == (1024, 4096)
    assert calls == [(4096, 4096)]

    calls.clear()
    monkeypatch.setattr(resource, "getrlimit", lambda _k: (65536, 1048576))
    assert ensure_nofile_limit(65536) == (65536, 65536)
    assert calls == []

    with pytest.raises(ValueError):
        ensure_nofile_limit(0)

    assert inspect.signature(make_hf_batch_generator).parameters["gen_batch_size"].default == 4
    with pytest.raises(ValueError):
        make_hf_batch_generator(SimpleNamespace(device="cpu"), SimpleNamespace(), gen_batch_size=0)
