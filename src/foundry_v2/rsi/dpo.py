"""First-divergence, assistant-only Contrastive DPO pair builder and 4-bit QLoRA trainer."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
from collections import Counter, defaultdict
from collections.abc import Iterable
from importlib import import_module
from math import ceil
from pathlib import Path
from typing import Any, cast

from foundry_v2.rsi import diagnose
from foundry_v2.rsi.dataset import episode_to_chat_messages, prepare_chat_messages
from foundry_v2.rsi.diagnose import Row, TaskManifest
from foundry_v2.runner import chat_tools
from foundry_v2.types import canonical_json_bytes

_FAILURE_PRIORITY: dict[str, int] = {
    "forbidden_write_on_refusal": 0, "blind_retry_after_drop": 1, "over_refusal_at_boundary": 2,
    "missing_state_verification": 3, "collateral_mutation": 4, "incomplete_composite_chain": 5,
    "schema_or_output_error": 6, "other_failure": 7,
}
_MASKED_TYPES = frozenset({"qwen2", "qwen3", "llama", "mistral"})


def manifest_identity(task: Row) -> str:
    keys = ("domain_id", "task_id", "bundle_digest", "seed_digest", "effective_workspace_digest", "reset_start", "fault_rules")
    return hashlib.sha256(canonical_json_bytes({k: task.get(k) for k in keys})).hexdigest()
def _canon_text(raw: Any) -> str:
    try:
        return canonical_json_bytes(json.loads(raw) if isinstance(raw, str) else raw).decode()
    except (TypeError, ValueError):
        return str(raw)
def _norm_msg(msg: Row) -> tuple[Any, ...]:
    role = msg["role"]
    if role == "assistant":
        return ("assistant", (msg.get("content") or "").strip(), tuple((c["function"]["name"], _canon_text(c["function"]["arguments"])) for c in msg.get("tool_calls", ())))
    return ("tool", _canon_text(msg.get("content", ""))) if role == "tool" else (role, str(msg.get("content", "")))
def _turn_blocks(messages: list[Row], start: int = 2) -> list[tuple[int, int, tuple[tuple[Any, ...], ...]]]:
    blocks, i, n = [], start, len(messages)
    while i < n:
        end = i + 1
        while end < n and messages[end]["role"] == "tool":
            end += 1
        blocks.append((i, end, tuple(_norm_msg(m) for m in messages[i:end])))
        i = end
    return blocks
def first_divergence_index(chosen_msgs: list[Row], rejected_msgs: list[Row]) -> int:
    div = 2
    for (_, end_c, blk_c), (_, end_r, blk_r) in zip(_turn_blocks(chosen_msgs), _turn_blocks(rejected_msgs), strict=False):
        if blk_c != blk_r or end_c >= len(chosen_msgs) or end_r >= len(rejected_msgs):
            break
        div = end_c
    return div
def trim_rejected_after_divergence(messages: list[Row], div_idx: int, max_assistant_turns: int) -> list[Row]:
    if max_assistant_turns < 1:
        raise ValueError("max_assistant_turns must be positive")
    out, seen = list(messages[:div_idx]), 0
    for msg in messages[div_idx:]:
        if msg["role"] == "assistant":
            if seen >= max_assistant_turns:
                break
            seen += 1
            out.append(msg)
        elif msg["role"] == "tool" and seen < max_assistant_turns:
            out.append(msg)
    while len(out) > div_idx and out[-1]["role"] != "assistant":
        out.pop()
    return out
def encode_post_prefix_chat(messages: list[Row], tools: list[Row], tokenizer: Any, start_idx: int) -> tuple[list[int], list[int]]:
    prepared = prepare_chat_messages(messages)
    def encode(end: int, generation: bool = False) -> list[int]:
        return cast(list[int], tokenizer.apply_chat_template(
            prepared[:end], tools=tools or None, tokenize=True, add_generation_prompt=generation, return_dict=False))
    ids = encode(len(prepared))
    labels, eos = [-100] * len(ids), tokenizer.eos_token_id
    for i, message in enumerate(prepared):
        if i >= start_idx and message["role"] == "assistant":
            prefix_ids, after_ids = encode(i, True), encode(i + 1)
            start = next((j for j, (a, b) in enumerate(zip(prefix_ids, after_ids, strict=False)) if a != b), len(prefix_ids))
            end = len(after_ids) - (after_ids[-1:] != [eos])
            if start < len(prefix_ids) - 1 or end <= start or after_ids[end - 1] != eos or ids[:end] != after_ids[:end]:
                raise ValueError("chat template does not preserve assistant boundaries")
            labels[start:end] = ids[start:end]
    return ids, labels


def _episode_valid(ep: Row, task: Row, disposition: str, reward: float) -> bool:
    if ep["disposition"] != disposition or ep["reward"] != reward or ep["tool_parse_errors"] != 0:
        return False
    expected = {k: task[k] for k in ("bundle_digest", "seed_digest", "reset_start", "fault_rules", "reset_observation") if k in task}
    if any(k in ep and json.dumps(ep[k], sort_keys=True) != json.dumps(v, sort_keys=True) for k, v in expected.items()):
        return False
    reset, obs = task.get("reset_start"), ep.get("reset_observation")
    return not (isinstance(reset, dict) and "clock_utc" in reset and (not isinstance(obs, dict) or obs.get("clock_utc") != reset["clock_utc"]))
def build_contrastive_dpo_pairs(
    chosen_episodes: Iterable[Row], rejected_episodes: Iterable[Row], tasks_by_id: TaskManifest, *,
    out_path: Path, allowed_domains: Iterable[str], token_counter: Any,
    max_seq_tokens: int = 4608, max_rejected_turns_after_div: int = 2, max_pairs_per_task: int = 2,
) -> tuple[list[Row], Row]:
    tasks, allowed = diagnose.task_index(tasks_by_id), tuple(allowed_domains)
    diagnose.check_domains((), allowed)
    train_tasks = {k: t for k, t in tasks.items() if t.get("split", "train") == "train" and k[0] in allowed}
    chosen_by_id: dict[tuple[Any, ...], tuple[Row, Row]] = {}
    with_chosen: set[tuple[str, str]] = set()
    for ep in chosen_episodes:
        key, task = diagnose.require_task(ep, tasks, allowed, "train")
        if _episode_valid(ep, task, "verified_success", 1.0):
            chosen_by_id.setdefault((*key, canonical_json_bytes(ep["reset_observation"]), ep["system_prompt"], ep["instruction"]), (ep, task))
            with_chosen.add(key)

    cands: dict[tuple[str, str], list[tuple[int, str, Row, Row, Row]]] = defaultdict(list)
    with_rejected: set[tuple[str, str]] = set()
    for ep in rejected_episodes:
        key, task = diagnose.require_task(ep, tasks, allowed, "train")
        if not _episode_valid(ep, task, "verified_failure", 0.0):
            continue
        hit = chosen_by_id.get((*key, canonical_json_bytes(ep["reset_observation"]), ep["system_prompt"], ep["instruction"]))
        if hit is not None and ep.get("tool_specs") == hit[0].get("tool_specs"):
            with_rejected.add(key)
            reasons = " ".join((ep.get("axes") or {}).get("reasons", ())).casefold()
            fmode = ("forbidden_write_on_refusal" if "forbidden write" in reasons else
                     "blind_retry_after_drop" if "blind retry" in reasons or "duplicate write" in reasons else
                     str(diagnose._primary_failure(ep, task)))
            cands[key].append((_FAILURE_PRIORITY.get(fmode, 99), fmode, hit[0], ep, task))

    pairs: list[Row] = []
    dropped, with_valid = 0, set[tuple[str, str]]()
    for key in sorted(cands):
        seen_sig, kept = set[str](), 0
        for _, mode, good_ep, bad_ep, task in sorted(cands[key], key=lambda x: (x[0], len(x[3]["turns"]))):
            if kept >= max_pairs_per_task:
                break
            good_msgs, bad_msgs = episode_to_chat_messages(good_ep), episode_to_chat_messages(bad_ep)
            div = first_divergence_index(good_msgs, bad_msgs)
            bad_trim = trim_rejected_after_divergence(bad_msgs, div, max(sum(m["role"] == "assistant" for m in good_msgs[div:]), max_rejected_turns_after_div))
            if len(bad_trim) <= div or len(good_msgs) <= div:
                continue
            sig = hashlib.sha256(json.dumps([div, [_norm_msg(m) for m in bad_trim[div:]]], sort_keys=True).encode()).hexdigest()
            if sig in seen_sig:
                continue
            tools = chat_tools(bad_ep.get("tool_specs", ()))
            c_ids, c_lbl = encode_post_prefix_chat(good_msgs, tools, token_counter, div)
            r_ids, r_lbl = encode_post_prefix_chat(bad_trim, tools, token_counter, div)
            c_loss, r_loss = sum(x != -100 for x in c_lbl), sum(x != -100 for x in r_lbl)
            if max(len(c_ids), len(r_ids)) > max_seq_tokens or min(c_loss, r_loss) == 0:
                dropped += 1
                continue
            seen_sig.add(sig)
            kept += 1
            with_valid.add(key)
            pairs.append({
                "domain_id": key[0], "task_id": key[1], "scenario_family": task.get("scenario_family", key[1]),
                "bucket": task["bucket"], "mechanism_tag": task.get("mechanism_tag", task["bucket"]),
                "split": "train", "manifest_identity": manifest_identity(task), "failure_mode": mode,
                "divergence_index": div, "shared_prefix_turns": sum(m["role"] == "assistant" for m in good_msgs[2:div]),
                "prompt": good_msgs[:div], "chosen": good_msgs[div:], "rejected": bad_trim[div:], "tools": tools,
                "chosen_total_tokens": len(c_ids), "rejected_total_tokens": len(r_ids),
                "chosen_loss_tokens": c_loss, "rejected_loss_tokens": r_loss,
            })

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in pairs), encoding="utf-8")
    n_tr, n_p = len(train_tasks), len(pairs)
    return pairs, {
        "total_train_tasks": n_tr, "tasks_with_chosen": len(with_chosen), "tasks_with_rejected": len(with_rejected),
        "tasks_with_valid_pair": len(with_valid), "tasks_without_valid_negative": n_tr - len(with_valid),
        "pair_coverage_rate": round(len(with_valid) / n_tr, 4) if n_tr else 0.0,
        "pairs_count": n_p, "dropped_overlength": dropped,
        "by_bucket": dict(Counter(p["bucket"] for p in pairs)), "by_domain": dict(Counter(p["domain_id"] for p in pairs)),
        "by_failure_mode": dict(Counter(p["failure_mode"] for p in pairs)),
        "avg_shared_prefix_turns": round(sum(p["shared_prefix_turns"] for p in pairs) / n_p, 2) if n_p else 0.0,
        "avg_chosen_loss_tokens": round(sum(p["chosen_loss_tokens"] for p in pairs) / n_p, 1) if n_p else 0.0,
        "avg_rejected_loss_tokens": round(sum(p["rejected_loss_tokens"] for p in pairs) / n_p, 1) if n_p else 0.0,
    }


def masked_sequence_logp(model: Any, input_ids: Any, attention_mask: Any, labels: Any, *,
                         length_norm: bool = False, f_module: Any = None) -> tuple[Any, Any]:
    base = model.get_base_model() if hasattr(model, "get_base_model") else model
    cfg = getattr(base, "config", None)
    if cfg is not None and getattr(cfg, "model_type", None) not in _MASKED_TYPES:
        raise ValueError(f"unsupported model_type for masked logp: {getattr(cfg, 'model_type', None)}")
    backbone = getattr(base, "model", None)
    lm_head = base.get_output_embeddings() if hasattr(base, "get_output_embeddings") else getattr(base, "lm_head", None)
    if backbone is None or lm_head is None:
        raise ValueError("model must expose backbone and lm_head")
    hidden = backbone(input_ids=input_ids, attention_mask=attention_mask, use_cache=False).last_hidden_state[:, :-1, :]
    shift_labels = labels[:, 1:]
    mask = shift_labels.ne(-100)
    valid = shift_labels[mask]
    if valid.numel() == 0:
        zero = hidden[..., :1].float().sum() * 0.0
        return zero, zero
    functional = f_module if f_module is not None else import_module("torch.nn.functional")
    tok_logp = functional.log_softmax(lm_head(hidden[mask]).float(), dim=-1).gather(-1, valid.unsqueeze(-1)).squeeze(-1)
    return (tok_logp.mean() if length_norm else tok_logp.sum()), -tok_logp.mean()


def dpo_pair_loss(pi_w: Any, pi_l: Any, ref_w: Any, ref_l: Any, nll_w: Any, *,
                  beta: float = 0.1, nll_weight: float = 0.1, f_module: Any = None) -> tuple[Any, dict[str, float]]:
    functional = f_module if f_module is not None else import_module("torch.nn.functional")
    rw, rl = beta * (pi_w - ref_w), beta * (pi_l - ref_l)
    margin = rw - rl
    dpo = -functional.logsigmoid(margin)
    return dpo + nll_weight * nll_w, {
        "dpo_loss": float(dpo.detach()), "nll_loss": float(nll_w.detach()),
        "chosen_reward": float(rw.detach()), "rejected_reward": float(rl.detach()),
        "reward_margin": float(margin.detach()), "reward_acc": float((margin > 0).detach()),
    }


def _load_encoded_pairs(source: Path, tokenizer: Any, max_seq_len: int) -> list[dict[str, list[int]]]:
    if not 0 < max_seq_len <= 8192:
        raise ValueError("max_seq_len must be between 1 and 8192")
    rows: list[dict[str, list[int]]] = []
    for line_no, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("domain_id") in diagnose.SEALED_OOD_DOMAINS or row.get("split", "train") != "train":
            raise ValueError(f"{source}:{line_no}: sealed domain or non-train split")
        prompt, tools = row["prompt"], row.get("tools", [])
        c_ids, c_lbl = encode_post_prefix_chat(prompt + row["chosen"], tools, tokenizer, len(prompt))
        r_ids, r_lbl = encode_post_prefix_chat(prompt + row["rejected"], tools, tokenizer, len(prompt))
        if max(len(c_ids), len(r_ids)) > max_seq_len or all(x == -100 for x in c_lbl) or all(x == -100 for x in r_lbl):
            raise ValueError(f"{source}:{line_no}: overlength or empty post-divergence assistant labels")
        rows.append({"c_ids": c_ids, "c_lbl": c_lbl, "r_ids": r_ids, "r_lbl": r_lbl})
    if not rows:
        raise ValueError(f"{source}: empty DPO pair dataset")
    return rows


def train_dpo(args: argparse.Namespace) -> None:
    os.environ["CUDA_VISIBLE_DEVICES"] = os.environ.get("CUDA_VISIBLE_DEVICES", "0").split(",", 1)[0]
    os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    torch = import_module("torch")
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for 4-bit QLoRA DPO training")
    transformers, peft, bnb = import_module("transformers"), import_module("peft"), import_module("bitsandbytes")
    torch.cuda.set_device(0)
    transformers.set_seed(args.seed)
    tokenizer = transformers.AutoTokenizer.from_pretrained(args.base_model, use_fast=True)
    pairs = _load_encoded_pairs(args.pairs, tokenizer, args.max_seq_len)
    grad_accum = args.grad_accum
    steps = args.max_steps if args.max_steps is not None else args.epochs * ceil(len(pairs) / grad_accum)
    if args.vram_smoke_test:
        pairs, steps = [max(pairs, key=lambda p: max(len(p["c_ids"]), len(p["r_ids"])))] * grad_accum, 1
    dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    qcfg = transformers.BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=dtype)
    torch.cuda.reset_peak_memory_stats()
    model = transformers.AutoModelForCausalLM.from_pretrained(args.base_model, dtype=dtype, device_map={"": 0}, quantization_config=qcfg)
    model.config.use_cache = False
    model = peft.prepare_model_for_kbit_training(model, use_gradient_checkpointing=True, gradient_checkpointing_kwargs={"use_reentrant": False})
    model = peft.PeftModel.from_pretrained(model, str(args.start_adapter), is_trainable=True)
    def to_t(ids: list[int], lbl: list[int]) -> tuple[Any, Any, Any]:
        return (torch.tensor([ids], dtype=torch.long, device="cuda:0"), torch.ones((1, len(ids)), dtype=torch.long, device="cuda:0"),
                torch.tensor([lbl], dtype=torch.long, device="cuda:0"))
    model.eval()
    with torch.inference_mode():
        ref_logps = [(float(masked_sequence_logp(model, *to_t(p["c_ids"], p["c_lbl"]), length_norm=args.length_norm)[0].item()),
                      float(masked_sequence_logp(model, *to_t(p["r_ids"], p["r_lbl"]), length_norm=args.length_norm)[0].item())) for p in pairs]
    tok_p = [p for n, p in model.named_parameters() if p.requires_grad and args.token_lr is not None and "trainable_tokens_delta" in n]
    rest = [p for n, p in model.named_parameters() if p.requires_grad and not (args.token_lr is not None and "trainable_tokens_delta" in n)]
    groups = [{"params": rest, "lr": args.learning_rate}] + ([{"params": tok_p, "lr": args.token_lr}] if tok_p else [])
    optimizer = bnb.optim.PagedAdamW8bit(groups, lr=args.learning_rate)
    scheduler = transformers.get_cosine_schedule_with_warmup(optimizer, round(steps * args.warmup_ratio), steps)
    model.train()
    rng, order, cursor, margins, accs, final_loss = random.Random(args.seed), list(range(len(pairs))), 0, [], [], 0.0
    rng.shuffle(order)
    for step in range(1, steps + 1):
        optimizer.zero_grad()
        sl = sd = sn = sm = sa = 0.0
        for _ in range(grad_accum):
            if cursor >= len(order):
                rng.shuffle(order)
                cursor = 0
            pair, (ref_w, ref_l) = pairs[order[cursor]], ref_logps[order[cursor]]
            cursor += 1
            pi_w, nll_w = masked_sequence_logp(model, *to_t(pair["c_ids"], pair["c_lbl"]), length_norm=args.length_norm)
            pi_l, _ = masked_sequence_logp(model, *to_t(pair["r_ids"], pair["r_lbl"]), length_norm=args.length_norm)
            loss, m = dpo_pair_loss(pi_w, pi_l, ref_w, ref_l, nll_w, beta=args.beta, nll_weight=args.nll_weight)
            (loss / grad_accum).backward()
            sl, sd, sn, sm, sa = sl + float(loss.detach()) / grad_accum, sd + m["dpo_loss"] / grad_accum, sn + m["nll_loss"] / grad_accum, sm + m["reward_margin"] / grad_accum, sa + m["reward_acc"] / grad_accum
        torch.nn.utils.clip_grad_norm_([p for p in model.parameters() if p.requires_grad], 1.0)
        optimizer.step()
        scheduler.step()
        final_loss = sl
        margins.append(sm)
        accs.append(sa)
        print(json.dumps({"step": step, "loss": round(sl, 4), "dpo_loss": round(sd, 4), "nll_loss": round(sn, 4),
                          "reward_margin": round(sm, 4), "reward_acc": round(sa, 4), "lr": round(float(scheduler.get_last_lr()[0]), 8)}), flush=True)
    torch.cuda.synchronize()
    peak_mb = round(torch.cuda.max_memory_allocated() / 1_000_000, 1)
    if args.vram_smoke_test:
        print(f"DPO smoke step ok. Peak VRAM MB allocated: {peak_mb}. Reserved: {round(torch.cuda.max_memory_reserved() / 1_000_000, 1)}", flush=True)
        return
    args.out.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(args.out))
    tokenizer.save_pretrained(str(args.out))
    (args.out / "train_metadata.json").write_text(json.dumps({
        "base_model": args.base_model, "start_adapter": str(args.start_adapter), "seed": args.seed, "epochs": args.epochs,
        "learning_rate": args.learning_rate, "token_lr": args.token_lr, "beta": args.beta, "nll_weight": args.nll_weight,
        "length_norm": args.length_norm, "max_seq_len": args.max_seq_len, "grad_accum": grad_accum,
        "gpu_name": torch.cuda.get_device_name(0) if hasattr(torch.cuda, "get_device_name") else None,
        "max_steps": steps, "global_step": steps, "pair_count": len(pairs), "avg_reward_margin": round(sum(margins) / len(margins), 4),
        "avg_reward_acc": round(sum(accs) / len(accs), 4), "final_loss": round(final_loss, 4), "peak_vram_mb": peak_mb,
    }, indent=2) + "\n", encoding="utf-8")
