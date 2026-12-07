"""Unified first-divergence, assistant-only Contrastive DPO trainer on shared lazy-GPU QLoRA primitives."""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from importlib import import_module
from math import ceil
from pathlib import Path
from typing import Any

from foundry_v2.env_gen.loader import file_sha256
from foundry_v2.rsi.checkpoint import CheckpointMeta, compute_adapter_sha256
from foundry_v2.rsi.dataset import QWEN_MODEL
from foundry_v2.rsi.dpo import encode_post_prefix_chat
from foundry_v2.train.qlora import (
    assert_vram_budget,
    configure_lora_for_mode,
    ensure_nofile_limit,
    iter_train_rows,
    load_anchor_sft,
    load_qlora_base_model,
    masked_token_logps,
    next_idx,
    resolve_train_jsonl,
    save_checkpoint_bundle,
    verify_special_tokens_frozen,
)

_METRICS = ("loss", "dpo_loss", "nll_loss", "anchor_loss", "chosen_reward", "rejected_reward", "reward_margin", "reward_acc")


def masked_sequence_logp(
    model: Any,
    input_ids: Any,
    attention_mask: Any,
    labels: Any,
    *,
    length_norm: bool = False,
    f_module: Any = None,
) -> tuple[Any, Any]:
    """Compute (sequence_logp, mean_nll) over supervised positions via the single masked_token_logps kernel."""
    tok_logp = masked_token_logps(model, input_ids, attention_mask, labels, allow_empty=True, f_module=f_module)
    return (tok_logp.mean() if length_norm else tok_logp.sum()), -tok_logp.mean()


def dpo_pair_loss(
    pi_w: Any,
    pi_l: Any,
    ref_w: Any,
    ref_l: Any,
    nll_w: Any,
    *,
    beta: float = 0.1,
    nll_weight: float = 0.1,
    f_module: Any = None,
) -> tuple[Any, dict[str, float]]:
    """Compute DPO margin loss plus auxiliary chosen-trajectory NLL."""
    functional = f_module if f_module is not None else import_module("torch.nn.functional")
    rw, rl = beta * (pi_w - ref_w), beta * (pi_l - ref_l)
    margin = rw - rl
    dpo = -functional.logsigmoid(margin)
    return dpo + nll_weight * nll_w, {
        "dpo_loss": float(dpo.detach()),
        "nll_loss": float(nll_w.detach()),
        "chosen_reward": float(rw.detach()),
        "rejected_reward": float(rl.detach()),
        "reward_margin": float(margin.detach()),
        "reward_acc": float((margin > 0).detach()),
    }


def load_encoded_pairs(source: Path, tokenizer: Any, max_seq_len: int) -> list[dict[str, list[int]]]:
    """Load, validate, and post-prefix tokenize train-only contrastive DPO pairs."""
    rows = [
        {"c_ids": c_i, "c_lbl": c_l, "r_ids": r_i, "r_lbl": r_l}
        for r in iter_train_rows(source, max_seq_len, expected_format="dpo")
        for c_i, c_l in [encode_post_prefix_chat(r["prompt"] + r["chosen"], r.get("tools", []), tokenizer, len(r["prompt"]))]
        for r_i, r_l in [encode_post_prefix_chat(r["prompt"] + r["rejected"], r.get("tools", []), tokenizer, len(r["prompt"]))]
    ]
    if any(max(len(p["c_ids"]), len(p["r_ids"])) > max_seq_len
           or all(x == -100 for x in p["c_lbl"]) or all(x == -100 for x in p["r_lbl"]) for p in rows):
        raise ValueError(f"{source}: overlength or empty post-divergence assistant labels")
    return rows


def _to_tensors(torch: Any, ids: list[int], lbl: list[int]) -> tuple[Any, Any, Any]:
    return (
        torch.tensor([ids], dtype=torch.long, device="cuda:0"),
        torch.ones((1, len(ids)), dtype=torch.long, device="cuda:0"),
        torch.tensor([lbl], dtype=torch.long, device="cuda:0"),
    )


def _run_dpo_loop(
    model: Any,
    torch: Any,
    optimizer: Any,
    scheduler: Any,
    pairs: list[dict[str, list[int]]],
    ref_logps: list[tuple[float, float]],
    anchors: list[dict[str, list[int]]],
    args: argparse.Namespace,
    steps: int,
    f_module: Any = None,
) -> dict[str, list[float]]:
    rng, order, anc_order = random.Random(args.seed), list(range(len(pairs))), list(range(len(anchors)))
    rng.shuffle(order)
    rng.shuffle(anc_order)
    cursor = anc_cur = 0
    hist: dict[str, list[float]] = defaultdict(list)
    grad_accum = args.grad_accum
    anchor_weight = float(getattr(args, "anchor_weight", 0.0))
    for step in range(1, steps + 1):
        optimizer.zero_grad()
        st: Counter[str] = Counter()
        for _ in range(grad_accum):
            idx, cursor = next_idx(order, cursor, rng)
            pair, (ref_w, ref_l) = pairs[idx], ref_logps[idx]
            pi_w, nll_w = masked_sequence_logp(
                model, *_to_tensors(torch, pair["c_ids"], pair["c_lbl"]),
                length_norm=args.length_norm, f_module=f_module,
            )
            pi_l, _ = masked_sequence_logp(
                model, *_to_tensors(torch, pair["r_ids"], pair["r_lbl"]),
                length_norm=args.length_norm, f_module=f_module,
            )
            loss, m = dpo_pair_loss(
                pi_w, pi_l, ref_w, ref_l, nll_w, beta=args.beta, nll_weight=args.nll_weight, f_module=f_module,
            )
            (loss / grad_accum).backward()
            st["loss"] += float(loss.detach()) / grad_accum
            for k, v in m.items():
                st[k] += v / grad_accum
            if anchors:
                a_idx, anc_cur = next_idx(anc_order, anc_cur, rng)
                _, anc_nll = masked_sequence_logp(
                    model, *_to_tensors(torch, anchors[a_idx]["ids"], anchors[a_idx]["lbl"]), f_module=f_module,
                )
                (anchor_weight * anc_nll / grad_accum).backward()
                anc_v = float(anc_nll.detach())
                st["anchor_loss"] += anc_v / grad_accum
                st["loss"] += anchor_weight * anc_v / grad_accum
        torch.nn.utils.clip_grad_norm_([p for p in model.parameters() if p.requires_grad], 1.0)
        optimizer.step()
        scheduler.step()
        for k in _METRICS:
            hist[k].append(st[k])
        print(json.dumps({"step": step, **{k: round(st[k], 4) for k in _METRICS},
                          "lr": round(float(scheduler.get_last_lr()[0]), 8)}), flush=True)
    return hist


def train_dpo(
    args: argparse.Namespace,
    *,
    import_mod: Callable[[str], Any] = import_module,
    load_tensors: Callable[[Path], Mapping[str, Any]] | None = None,
    f_module: Any = None,
) -> CheckpointMeta | None:
    """Train assistant-only first-divergence DPO with frozen special tokens (C-06) and emit checkpoint.toml."""
    ensure_nofile_limit()
    resolved_jsonl = resolve_train_jsonl(args.pairs, expected_format="dpo")
    iter_train_rows(args.pairs, args.max_seq_len, expected_format="dpo")
    anchor_sft, anchor_weight = getattr(args, "anchor_sft", None), float(getattr(args, "anchor_weight", 0.0))
    if anchor_sft is not None and anchor_weight > 0.0:
        iter_train_rows(anchor_sft, args.max_seq_len, expected_format="sft")
    dataset_sha = file_sha256(resolved_jsonl)
    model, tokenizer, torch, transformers, peft, bnb, _ = load_qlora_base_model(
        args.base_model, seed=args.seed, import_mod=import_mod,
    )
    pairs = load_encoded_pairs(args.pairs, tokenizer, args.max_seq_len)
    anchors = load_anchor_sft(anchor_sft, tokenizer, args.max_seq_len) if anchor_sft is not None and anchor_weight > 0.0 else []
    grad_accum = args.grad_accum
    steps = args.max_steps if args.max_steps is not None else args.epochs * ceil(len(pairs) / grad_accum)
    if args.vram_smoke_test:
        pairs, steps = [max(pairs, key=lambda p: max(len(p["c_ids"]), len(p["r_ids"])))] * grad_accum, 1
        anchors = [max(anchors, key=lambda a: len(a["ids"]))] * grad_accum if anchors else []

    model = peft.PeftModel.from_pretrained(model, str(args.start_adapter), is_trainable=True)
    param_groups = configure_lora_for_mode(
        model, "dpo", learning_rate=args.learning_rate, token_lr=getattr(args, "token_lr", None),
    )
    model.eval()
    with torch.inference_mode():
        ref_logps = [
            (
                float(masked_sequence_logp(model, *_to_tensors(torch, p["c_ids"], p["c_lbl"]),
                                           length_norm=args.length_norm, f_module=f_module)[0].item()),
                float(masked_sequence_logp(model, *_to_tensors(torch, p["r_ids"], p["r_lbl"]),
                                           length_norm=args.length_norm, f_module=f_module)[0].item()),
            )
            for p in pairs
        ]
    optimizer = bnb.optim.PagedAdamW8bit(param_groups, lr=args.learning_rate)
    scheduler = transformers.get_cosine_schedule_with_warmup(optimizer, round(steps * args.warmup_ratio), steps)
    model.train()
    hist = _run_dpo_loop(model, torch, optimizer, scheduler, pairs, ref_logps, anchors, args, steps, f_module=f_module)
    torch.cuda.synchronize()
    alloc_mb = round(torch.cuda.max_memory_allocated() / 1_000_000, 1)
    res_mb = round(torch.cuda.max_memory_reserved() / 1_000_000, 1) if hasattr(torch.cuda, "max_memory_reserved") else 0.0
    if args.vram_smoke_test:
        assert_vram_budget(alloc_mb, res_mb)
        print(f"DPO smoke step ok. Peak VRAM MB allocated: {alloc_mb}. Reserved: {res_mb}", flush=True)
        return None

    args.out.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(args.out))
    tokenizer.save_pretrained(str(args.out))
    verified = verify_special_tokens_frozen(args.start_adapter, args.out, load_tensors=load_tensors)
    meta = CheckpointMeta(
        method="dpo",
        lora_mode="dpo",
        base_model=args.base_model,
        start_adapter=str(args.start_adapter),
        adapter_sha256=compute_adapter_sha256(args.out),
        special_tokens_frozen=True,
        special_tokens_verified_equal=verified,
        dataset_sha256=dataset_sha,
        seed=args.seed,
        global_step=steps,
        max_steps=steps,
        sample_count=len(pairs),
        peak_vram_allocated_mb=alloc_mb,
        peak_vram_reserved_mb=res_mb,
        gpu_name=torch.cuda.get_device_name(0) if hasattr(torch.cuda, "get_device_name") else None,
    )
    metrics = {
        "beta": args.beta,
        "nll_weight": args.nll_weight,
        "length_norm": args.length_norm,
        "anchor_sft": str(anchor_sft) if anchor_sft is not None else None,
        "anchor_weight": anchor_weight,
        "anchor_count": len(anchors),
        "grad_accum": grad_accum,
        "max_seq_len": args.max_seq_len,
        **{f"avg_{k}": round(sum(hist[k]) / steps, 4) for k in ("chosen_reward", "rejected_reward", "reward_margin", "reward_acc", "anchor_loss")},
        "final_loss": round(hist["loss"][-1], 4),
    }
    save_checkpoint_bundle(args.out, meta, metrics=metrics)
    return meta


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="foundry train dpo", description=__doc__)
    parser.add_argument("--pairs", type=Path, required=True, help="Contrastive DPO pairs JSONL or DerivedDataset dir.")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--base-model", default=QWEN_MODEL)
    parser.add_argument("--start-adapter", type=Path, required=True, help="Shared Round-0 LoRA adapter.")
    parser.add_argument("--beta", type=float, default=0.1)
    parser.add_argument("--nll-weight", type=float, default=0.1)
    parser.add_argument("--anchor-sft", type=Path, default=None)
    parser.add_argument("--anchor-weight", type=float, default=0.0)
    parser.add_argument("--length-norm", action="store_true")
    parser.add_argument("--learning-rate", type=float, default=5e-5)
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--max-steps", type=int, default=None)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--max-seq-len", type=int, default=4608)
    parser.add_argument("--warmup-ratio", type=float, default=0.1)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--vram-smoke-test", action="store_true")
    parsed = parser.parse_args(argv)
    if parsed.epochs < 1 or parsed.grad_accum < 1 or (parsed.max_steps is not None and parsed.max_steps < 1):
        parser.error("--epochs, --grad-accum, and --max-steps must be positive")
    train_dpo(parsed)
    return 0
