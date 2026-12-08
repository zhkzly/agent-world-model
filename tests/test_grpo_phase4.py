"""Unit tests for Phase 4/M8a TRL GRPO/SFT helpers, optimizer freeze guards, and veRL bridge."""

from __future__ import annotations

import json
import resource
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from integrations.trl.common import (
    build_fresh_sft_lora_config,
    build_lora_only_optimizer,
    build_sft_optimizer,
    clear_special_token_grads,
    ensure_fused_lm_head_compatible,
    load_single_adapter_peft,
)
from integrations.trl.grpo_trl import (
    _rollout_inference_mode,
    aborted_rollout_placeholder,
    build_grpo_task_index,
    parse_verdict_reward,
    render_tool_suffix_ids,
    select_smoke_grpo_task,
)
from integrations.trl.sft_trl import build_sft_encoded_rows, select_smoke_sft_rows
from integrations.verl.bridge import FoundryVerlToolBridge, score_from_verdict

from foundry_v2.publish.guards import ensure_nofile_limit
from foundry_v2.publish.publish import publish_dataset
from foundry_v2.run_bundle import RunEnvironment, RunMeta, sha256_file, trial_from_episode, write_run_bundle
from foundry_v2.task_spec import PublicTask, env_ref_from_loaded, screen_task, write_task_dataset
from test_task_synthesis_pipeline import LibraryTeacher, library_bundle, library_tasks, renewal


class _QwenChatTokenizer:
    """Deterministic Qwen-like chat tokenizer supporting <tool_call> and tool responses."""

    eos_token_id = 0x110000
    unk_token_id = 0
    _SPECIAL = {"<tool_call>": 0x110001, "</tool_call>": 0x110002}

    def convert_tokens_to_ids(self, token: str) -> int:
        return self._SPECIAL.get(token, self.unk_token_id)

    def apply_chat_template(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: Any = None,
        tokenize: bool = True,
        add_generation_prompt: bool = False,
        return_dict: bool = False,
    ) -> list[int] | str:
        assert not return_dict
        parts: list[str] = []
        for idx, msg in enumerate(messages):
            body = str(msg.get("content") or "")
            if idx == 0 and tools:
                body += json.dumps(tools, sort_keys=True)
            for call in msg.get("tool_calls", ()):
                body += f"<tool_call>{json.dumps(call['function'], sort_keys=True)}</tool_call>"
            parts.append(f"<|im_start|>{msg['role']}\n{body}<|im_end|>\n")
        text = "".join(parts) + ("<|im_start|>assistant\n" if add_generation_prompt else "")
        return self.encode(text, add_special_tokens=False) if tokenize else text

    def encode(self, text: str, *, add_special_tokens: bool = False) -> list[int]:
        assert not add_special_tokens
        *turns, tail = text.split("<|im_end|>")
        return [tok for turn in turns for tok in (*map(ord, turn), self.eos_token_id)] + list(map(ord, tail))


def test_ensure_nofile_limit(monkeypatch: pytest.MonkeyPatch) -> None:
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


def test_grpo_trl_task_index_reward_placeholder_tool_suffix_and_smoke_selector() -> None:
    pubs = [
        PublicTask("t1", "order_ops_v3", "normal", "L1", "I1", None, (), None, ("e1",), "train"),
        PublicTask("t2", "warehouse_ops_v4", "m2_must_refuse", "L2", "I2", None, (), None, ("e2",), "train"),
    ]
    rows, idx = build_grpo_task_index(pubs)
    assert len(rows) == 2
    assert idx[rows[0]["prompt"]] == ("order_ops_v3", "t1")
    assert idx[rows[1]["prompt"]] == ("warehouse_ops_v4", "t2")
    with pytest.raises(ValueError, match="duplicate"):
        build_grpo_task_index([pubs[0], pubs[0]])
    with pytest.raises(ValueError, match="empty"):
        build_grpo_task_index([])

    assert parse_verdict_reward({"reward_valid": True, "score": 1.0}) == 1.0
    assert parse_verdict_reward({"reward_valid": False, "score": 0.0}) is None
    assert parse_verdict_reward({"reward_valid": True, "score": None}) is None
    assert aborted_rollout_placeholder(151643) == ([151643], [0.0], [0], None)

    tok = _QwenChatTokenizer()
    suffix = render_tool_suffix_ids(tok, [{"role": "tool", "content": '{"ok":true}', "tool_call_id": "c1"}])
    decoded_suffix = "".join(chr(c) if c != tok.eos_token_id else "<EOS>" for c in suffix)
    assert decoded_suffix.startswith("\n<|im_start|>tool\n")
    assert '"ok":true' in decoded_suffix
    assert decoded_suffix.endswith("<EOS>\n<|im_start|>assistant\n")

    no_eos_tok = SimpleNamespace(eos_token_id=None, apply_chat_template=lambda *_a, **_kw: [1, 2, 3])
    with pytest.raises(ValueError, match="eos_token_id"):
        render_tool_suffix_ids(no_eos_tok, [{"role": "tool", "content": "{}"}])

    # Smoke selector picks longest initial prompt and releases every probe instance!
    released: list[str] = []
    prompts_by_tid = {"t1": "short", "t2": "much longer initial instruction"}
    fake_adapter = SimpleNamespace(
        pool=SimpleNamespace(taskset_digest="d" * 64),
        create=lambda inst_id, *, domain_id, task_id, expected_taskset_digest: (
            del_or_check(expected_taskset_digest),
            SimpleNamespace(
                initial_messages=[{"role": "user", "content": prompts_by_tid[task_id]}],
                chat_tools=[],
            ),
        )[1],
        release=lambda inst_id: released.append(inst_id),
    )

    def del_or_check(dig: str) -> None:
        assert dig == "d" * 64

    fake_adapter.create = lambda inst_id, *, domain_id, task_id, expected_taskset_digest: (
        None,
        SimpleNamespace(initial_messages=[{"role": "user", "content": prompts_by_tid[task_id]}], chat_tools=[]),
    )
    selected = select_smoke_grpo_task(rows, idx, fake_adapter, tok)  # type: ignore[arg-type]
    assert selected == [rows[1]] and len(released) == 2

    # Rollout inference context toggles cache + gradient checkpointing and re-freezes special tokens on exit
    calls: list[str] = []
    p_tok = SimpleNamespace(requires_grad=True)
    p_ref = SimpleNamespace(requires_grad=True)
    unwrapped = SimpleNamespace(
        training=True,
        config=SimpleNamespace(use_cache=False),
        set_adapter=lambda name: calls.append(f"set_adapter:{name}"),
        eval=lambda: calls.append("eval"),
        train=lambda flag: calls.append(f"train:{flag}"),
        gradient_checkpointing_disable=lambda: calls.append("gc_off"),
        gradient_checkpointing_enable=lambda **kw: calls.append(f"gc_on:{kw}"),
        named_parameters=lambda: [
            ("embed_tokens.trainable_tokens_delta.default", p_tok),
            ("layers.0.lora_A.ref.weight", p_ref),
        ],
    )
    with _rollout_inference_mode(unwrapped, SimpleNamespace()):
        assert unwrapped.config.use_cache is True
    assert unwrapped.config.use_cache is False
    assert p_tok.requires_grad is False and p_ref.requires_grad is False
    assert "gc_off" in calls and any(c.startswith("gc_on:") for c in calls) and "train:True" in calls


def test_trl_common_adapter_loading_and_optimizers(tmp_path: Path) -> None:
    tok = _QwenChatTokenizer()
    fake_peft_cfg_mod = SimpleNamespace(LoraConfig=lambda **kw: SimpleNamespace(**kw))
    cfg = build_fresh_sft_lora_config(tok, peft_mod=fake_peft_cfg_mod)
    assert cfg.trainable_token_indices == [0x110001, 0x110002]
    bad_tok = SimpleNamespace(unk_token_id=0, convert_tokens_to_ids=lambda tag: 0 if tag == "</tool_call>" else 9)
    with pytest.raises(ValueError, match="special tool tag"):
        build_fresh_sft_lora_config(bad_tok, peft_mod=fake_peft_cfg_mod)

    class _FakeParam:
        def __init__(self, *, requires_grad: bool = True, grad: Any = 1.0) -> None:
            self.requires_grad = requires_grad
            self.grad = grad

    def make_model() -> tuple[Any, dict[str, _FakeParam]]:
        named = [
            ("base_model.layers.0.lora_A.default.weight", _FakeParam()),
            ("base_model.layers.0.lora_A.ref.weight", _FakeParam()),
            ("base_model.embed_tokens.trainable_tokens_delta.default", _FakeParam()),
            ("base_model.embed_tokens.trainable_tokens_delta.ref", _FakeParam()),
        ]
        return SimpleNamespace(named_parameters=lambda: named), dict(named)

    # load_single_adapter_peft immediately freezes trainable_tokens_delta.default BEFORE trainer init
    raw_model, raw_params = make_model()
    peft_loader = SimpleNamespace(PeftModel=SimpleNamespace(from_pretrained=lambda m, *_a, **_kw: m))
    loaded = load_single_adapter_peft(raw_model, tmp_path / "start", peft_mod=peft_loader)
    assert loaded is raw_model
    assert raw_params["base_model.layers.0.lora_A.default.weight"].requires_grad is True
    assert raw_params["base_model.embed_tokens.trainable_tokens_delta.default"].requires_grad is False
    assert raw_params["base_model.embed_tokens.trainable_tokens_delta.ref"].requires_grad is False
    assert raw_params["base_model.layers.0.lora_A.ref.weight"].requires_grad is False

    # build_lora_only_optimizer + clear_special_token_grads
    rl_model, rl_params = make_model()
    captured: list[Any] = []
    opt = build_lora_only_optimizer(rl_model, 3e-5, optim_cls=lambda g: (captured.append(g), g)[1])
    assert opt == [{"params": [rl_params["base_model.layers.0.lora_A.default.weight"]], "lr": 3e-5}]
    assert rl_params["base_model.embed_tokens.trainable_tokens_delta.default"].requires_grad is False
    rl_params["base_model.embed_tokens.trainable_tokens_delta.default"].requires_grad = True
    rl_params["base_model.embed_tokens.trainable_tokens_delta.default"].grad = 0.5
    clear_special_token_grads(rl_model)
    assert rl_params["base_model.embed_tokens.trainable_tokens_delta.default"].grad is None
    assert rl_params["base_model.embed_tokens.trainable_tokens_delta.default"].requires_grad is False
    assert rl_params["base_model.layers.0.lora_A.default.weight"].grad == 1.0

    # build_sft_optimizer across fresh_sft and continue_sft
    m_fresh, p_fresh = make_model()
    g_fresh_split = build_sft_optimizer(m_fresh, "fresh_sft", 2e-4, token_lr=5e-3, optim_cls=lambda g: g)
    assert len(g_fresh_split) == 2 and g_fresh_split[1]["lr"] == 5e-3
    assert p_fresh["base_model.embed_tokens.trainable_tokens_delta.default"].requires_grad is True
    assert p_fresh["base_model.embed_tokens.trainable_tokens_delta.ref"].requires_grad is False

    m_same, p_same = make_model()
    g_fresh_same = build_sft_optimizer(m_same, "fresh_sft", 2e-4, token_lr=None, optim_cls=lambda g: g)
    assert len(g_fresh_same) == 1 and p_same["base_model.embed_tokens.trainable_tokens_delta.default"] in g_fresh_same[0]["params"]
    with pytest.raises(ValueError, match="fresh_sft"):
        build_sft_optimizer(m_same, "fresh_sft", 2e-4, token_lr=0.0, optim_cls=lambda g: g)

    no_tok = SimpleNamespace(named_parameters=lambda: [("lora_A.default", _FakeParam())])
    with pytest.raises(RuntimeError, match="trainable_tokens_delta"):
        build_sft_optimizer(no_tok, "fresh_sft", 2e-4, optim_cls=lambda g: g)

    m_cont, p_cont = make_model()
    g_cont = build_sft_optimizer(m_cont, "continue_sft", 1e-4, token_lr=0.0, optim_cls=lambda g: g)
    assert p_cont["base_model.embed_tokens.trainable_tokens_delta.default"].requires_grad is False
    assert g_cont == [{"params": [p_cont["base_model.layers.0.lora_A.default.weight"]], "lr": 1e-4}]


def test_trl_sft_encoded_rows_smoke_and_c08_guards(tmp_path: Path) -> None:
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
    tr = write_run_bundle(
        tmp_path / "tr", RunMeta("teacher", "q", "scripted", 8, "train", "task_dataset", ds.digest, run_envs),
        [trial_from_episode(ep, trial_index=i, split="train", env_digest=env_sha, seed_digest=seed_sha) for i, ep in enumerate(eps)],
    )
    pub_sft = tmp_path / "pub_sft"
    publish_dataset(pub_sft, purpose="train_sft", taskset_dir=ts_dir, train_run=tr.run_dir)
    tok = _QwenChatTokenizer()
    encoded, loss_tokens, sha = build_sft_encoded_rows(pub_sft, tok, max_seq_len=8192)
    assert len(encoded) == len(eps) and loss_tokens > 0 and len(sha) == 64
    assert select_smoke_sft_rows(encoded, grad_accum=2) == [max(encoded, key=lambda r: len(r["input_ids"]))] * 2

    with pytest.raises(ValueError, match="max_seq_len"):
        build_sft_encoded_rows(pub_sft, tok, max_seq_len=8)

    bad_eval = tmp_path / "pub_eval"
    dev_r = write_run_bundle(
        tmp_path / "dev_r", RunMeta("eval", "q", "local-qwen", 8, "dev_holdout", "task_dataset", ds.digest, run_envs),
        [trial_from_episode(replace(eps[0], task_id="dev-1"), trial_index=0, split="dev_holdout", env_digest=env_sha, seed_digest=seed_sha)],
    )
    publish_dataset(bad_eval, purpose="eval_benchmark", taskset_dir=ts_dir, dev_run=dev_r.run_dir)
    with pytest.raises(ValueError, match="no trainable 'train' split"):
        build_sft_encoded_rows(bad_eval, tok, max_seq_len=8192)

    bad_clinic = tmp_path / "clinic.jsonl"
    bad_clinic.write_text(json.dumps({
        "domain_id": "clinic_ops", "split": "train",
        "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}],
    }) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sealed OOD"):
        build_sft_encoded_rows(bad_clinic, tok, max_seq_len=8192)


def test_verl_bridge_episode_lifecycle_abstain_and_c08_guards(tmp_path: Path) -> None:
    lib = library_bundle(tmp_path / "lib")
    dom = lib.spec_pack.domain_id
    train_bp = next(iter(library_tasks(lib, renewal(1))))
    bps = [train_bp, replace(train_bp, task_id="dev-1", split="dev_holdout")]
    ts_dir = tmp_path / "ts"
    write_task_dataset(ts_dir, bps, environments={dom: env_ref_from_loaded(lib)}, sampler_name="t")
    rep0 = screen_task(bps[0], lib, LibraryTeacher)
    assert rep0.episode is not None

    with FoundryVerlToolBridge(ts_dir, [lib.bundle_dir], max_turns=8) as bridge:
        # C-08 blocks dev_holdout and eval_only rows
        for bad_info in (
            {"domain_id": dom, "task_id": bps[1].task_id, "split": "dev_holdout"},
            {"domain_id": dom, "task_id": bps[0].task_id, "split": "train", "eval_only": True},
        ):
            with pytest.raises(ValueError, match="C-08"):
                bridge.start_episode("bad-inst", bad_info)

        start = bridge.start_episode("inst-ok", {"domain_id": dom, "task_id": bps[0].task_id, "split": "train"})
        assert start["ok"] is True and start["tools"] and start["initial_messages"]
        for turn in rep0.episode.turns:
            if not turn.calls:
                continue
            step = bridge.step_tool_turn(
                "inst-ok",
                [
                    {"id": c.call_id, "type": "function", "function": {"name": c.tool_name, "arguments": json.dumps(c.arguments)}}
                    for c in turn.calls
                ],
                assistant_text=turn.raw_text,
            )
            assert step["done"] is False and len(step["tool_messages"]) == len(turn.calls)
        verdict = bridge.finish_episode("inst-ok", final_text=rep0.episode.final_text)
        assert verdict["reward_valid"] is True and verdict["reward"] == 1.0

        # Aborted infrastructure/abstain episode maps reward to None (C-07)
        bridge.start_episode("inst-abort", {"domain_id": dom, "task_id": bps[0].task_id, "split": "train"})
        abstain_v = bridge.finish_episode("inst-abort", aborted_reason="max_seq_len_exceeded")
        assert abstain_v["reward_valid"] is False and abstain_v["reward"] is None
        assert score_from_verdict({"reward_valid": False, "score": 0.0}) is None


def test_ensure_fused_lm_head_compatible() -> None:
    class _WrappedLMHead:
        def __init__(self, base_bias: Any) -> None:
            self.token_adapter = SimpleNamespace(base_layer=SimpleNamespace(bias=base_bias))

    wrapped_ok = _WrappedLMHead(None)
    ensure_fused_lm_head_compatible(SimpleNamespace(get_output_embeddings=lambda: wrapped_ok))
    assert wrapped_ok.bias is None  # type: ignore[attr-defined]

    wrapped_bias = _WrappedLMHead([0.1])
    with pytest.raises(RuntimeError, match="non-None bias"):
        ensure_fused_lm_head_compatible(SimpleNamespace(get_output_embeddings=lambda: wrapped_bias))

    plain_head = SimpleNamespace(weight=object())
    ensure_fused_lm_head_compatible(SimpleNamespace(get_output_embeddings=lambda: plain_head))
    assert not hasattr(plain_head, "bias")
