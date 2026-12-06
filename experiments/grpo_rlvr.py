#!/usr/bin/env python3
"""Guarded on-policy Dr.GRPO / RLVR trainer with dual LoRA, frozen special tokens, and SFT anchor."""

# ruff: noqa: E402
from __future__ import annotations

import argparse
import json
import math
import os
import random
import resource
import shutil
import sys
import threading
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.eval_local_qwen import LocalQwenDriver, parse_reply

from foundry_v2 import snapshot
from foundry_v2.env_gen.loader import LoadedEnvironment, file_sha256, load_env_package
from foundry_v2.episodes import EpisodeRecord, PolicySpec, TurnCall
from foundry_v2.rsi.dataset import QWEN_MODEL, encode_chat, episode_to_chat_messages, prepare_chat_messages
from foundry_v2.rsi.diagnose import SEALED_OOD_DOMAINS, Row, check_domains, episode_view, iter_episodes, task_index
from foundry_v2.rsi.dpo import _load_anchor_sft, _next_idx
from foundry_v2.run_bundle import RunBundleWriter, RunEnvironment, RunMeta, load_run_bundle
from foundry_v2.runner import DriverDecision, PolicyDriver, chat_tools, summarize_episodes
from foundry_v2.task_spec import LoadedTaskDataset, check_static, load_task_dataset
from foundry_v2.task_spec.blueprint import TaskBlueprint, compile_blueprint, effective_seed_path
from foundry_v2.task_spec.replay import effective_workspace_path, run_witness
from foundry_v2.types import JSONValue, ToolSpec, canonical_json_bytes

_MASKED_TYPES = frozenset({"qwen2", "qwen3", "llama", "mistral"})
_ALLOWED_DOMAINS = ("order_ops_v3", "warehouse_ops_v4")


def ensure_nofile_limit(target: int = 65536) -> tuple[int, int]:
    """Raise soft RLIMIT_NOFILE toward target (capped at hard limit) so concurrent SQLite rollouts avoid EMFILE."""
    if target < 1:
        raise ValueError("target must be >= 1")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft >= target:
        return (soft, soft)
    new_soft = target if hard == resource.RLIM_INFINITY else min(target, hard)
    if new_soft > soft:
        resource.setrlimit(resource.RLIMIT_NOFILE, (new_soft, hard))
        return (soft, new_soft)
    return (soft, soft)


def dr_grpo_advantages(rewards: Sequence[float]) -> list[float]:
    """Compute zero-mean group advantages without std normalization (Dr.GRPO)."""
    if not rewards:
        return []
    mean_r = sum(rewards) / len(rewards)
    return [float(r) - mean_r for r in rewards]


def is_mixed_group(rewards: Sequence[float]) -> bool:
    """Return True when a group contains both positive and negative outcomes."""
    return bool(rewards) and min(rewards) < max(rewards)


def grpo_token_loss(
    pi_logp: Any,
    old_logp: Any,
    ref_logp: Any,
    advantage: float,
    *,
    clip_eps: float = 0.2,
    kl_beta: float = 0.04,
    torch_mod: Any = None,
) -> tuple[Any, dict[str, float]]:
    """Compute length-mean PPO-clipped policy loss plus non-negative Schulman k3 KL penalty."""
    t = torch_mod if torch_mod is not None else import_module("torch")
    log_ratio = t.clamp(pi_logp - old_logp, -20.0, 20.0)
    ratio = t.exp(log_ratio)
    clipped = t.clamp(ratio, 1.0 - clip_eps, 1.0 + clip_eps)
    surr = -t.minimum(ratio * advantage, clipped * advantage)
    ref_diff = t.clamp(ref_logp - pi_logp, -20.0, 20.0)
    kl = t.exp(ref_diff) - ref_diff - 1.0
    pg_loss, kl_loss = surr.mean(), kl.mean()
    total = pg_loss + kl_beta * kl_loss
    clip_frac = float(((ratio > 1.0 + clip_eps) | (ratio < 1.0 - clip_eps)).float().mean().detach())
    return total, {
        "pg_loss": float(pg_loss.detach()),
        "kl": float(kl_loss.detach()),
        "clip_frac": clip_frac,
        "ratio_mean": float(ratio.mean().detach()),
    }


def masked_token_logps(
    model: Any,
    input_ids: Any,
    attention_mask: Any,
    labels: Any,
    *,
    f_module: Any = None,
) -> Any:
    """Return 1D per-token log-probabilities only at supervised assistant positions."""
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
        raise ValueError("expected at least one non-ignored label token")
    functional = f_module if f_module is not None else import_module("torch.nn.functional")
    return functional.log_softmax(lm_head(hidden[mask]).float(), dim=-1).gather(-1, valid.unsqueeze(-1)).squeeze(-1)


def enforce_grpo_adapter_grads(model: Any) -> list[Any]:
    """Keep frozen ref adapter and special-token deltas non-trainable; return active trainable params."""
    trainable: list[Any] = []
    for name, param in model.named_parameters():
        if "trainable_tokens_delta" in name or ".ref." in name or name.endswith(".ref"):
            param.requires_grad = False
        elif param.requires_grad:
            trainable.append(param)
    if not trainable:
        raise RuntimeError("no trainable LoRA parameters found for GRPO")
    return trainable


def _prior_task_status(prior_rollouts: Sequence[Row] | None) -> dict[tuple[str, str], str]:
    if not prior_rollouts:
        return {}
    by_task: dict[tuple[str, str], list[float]] = defaultdict(list)
    for row in prior_rollouts:
        if row.get("disposition") == "abstain" or row.get("reward") is None:
            continue
        by_task[(row["domain_id"], row["task_id"])].append(float(row["reward"]))
    statuses: dict[tuple[str, str], str] = {}
    for key, vals in by_task.items():
        if is_mixed_group(vals):
            statuses[key] = "mixed"
        elif min(vals) >= 1.0:
            statuses[key] = "all_pass"
        else:
            statuses[key] = "all_fail"
    return statuses


def build_round_schedule(
    tasks: Sequence[Row],
    *,
    num_rounds: int,
    batch_size: int,
    seed: int,
    prior_rollouts: Sequence[Row] | None = None,
) -> list[list[Row]]:
    """Build stratified per-round task batches prioritizing mixed tasks and co-scheduled M2 twins."""
    if num_rounds < 1 or batch_size < 1:
        raise ValueError("num_rounds and batch_size must be positive")
    indexed = task_index(tasks)
    train_rows = []
    for (dom, tid), row in sorted(indexed.items()):
        if dom in SEALED_OOD_DOMAINS:
            raise ValueError(f"sealed OOD domain: {dom}")
        if row.get("split", "train") != "train":
            raise ValueError(f"task {(dom, tid)} must belong to train split")
        train_rows.append(row)
    check_domains((r["domain_id"] for r in train_rows), {r["domain_id"] for r in train_rows})

    rng = random.Random(seed)
    status = _prior_task_status(prior_rollouts)
    rank = {"mixed": 0, None: 1, "all_fail": 2, "all_pass": 3}

    by_bucket: dict[str, list[Row]] = defaultdict(list)
    fams: dict[tuple[str, str], dict[str, Row]] = defaultdict(dict)
    for row in train_rows:
        by_bucket[row["bucket"]].append(row)
        fams[(str(row["domain_id"]), str(row.get("scenario_family") or row["task_id"]))][str(row["bucket"])] = row

    def ordered_pool(items: list[Row]) -> list[Row]:
        shuf = list(items)
        rng.shuffle(shuf)
        shuf.sort(key=lambda r: rank[status.get((r["domain_id"], r["task_id"]))])
        return shuf

    pools = {b: ordered_pool(rows) for b, rows in by_bucket.items()}
    cursors = {b: 0 for b in pools}

    twin_fams = [
        (pair["m2_must_refuse"], pair["m2_just_inside"])
        for _, pair in sorted(fams.items())
        if "m2_must_refuse" in pair and "m2_just_inside" in pair
    ]
    rng.shuffle(twin_fams)
    twin_fams.sort(
        key=lambda p: (
            min(rank[status.get((p[0]["domain_id"], p[0]["task_id"]))], rank[status.get((p[1]["domain_id"], p[1]["task_id"]))]),
            max(rank[status.get((p[0]["domain_id"], p[0]["task_id"]))], rank[status.get((p[1]["domain_id"], p[1]["task_id"]))]),
        )
    )
    twin_cur = 0

    def pop_from(bucket: str, used: set[tuple[str, str]]) -> Row | None:
        pool = pools.get(bucket)
        if not pool:
            return None
        for _ in range(len(pool)):
            row = pool[cursors[bucket] % len(pool)]
            cursors[bucket] += 1
            k = (row["domain_id"], row["task_id"])
            if k not in used:
                used.add(k)
                return row
        return None

    fallback_order = ordered_pool(list(train_rows))
    fb_cur = 0
    rounds_out: list[list[Row]] = []
    target_slots = ("m2_must_refuse", "m2_must_refuse", "m1_post_commit_drop", "m1_pre_commit_drop", "m2_just_inside", "normal_l1_l2")
    for _ in range(num_rounds):
        batch: list[Row] = []
        used: set[tuple[str, str]] = set()
        if twin_fams and batch_size >= 2:
            for _ in range(len(twin_fams)):
                ref_t, ins_t = twin_fams[twin_cur % len(twin_fams)]
                twin_cur += 1
                kr, ki = (ref_t["domain_id"], ref_t["task_id"]), (ins_t["domain_id"], ins_t["task_id"])
                if kr not in used and ki not in used:
                    used.update((kr, ki))
                    batch.extend((ref_t, ins_t))
                    break
        for bucket in target_slots:
            if len(batch) >= batch_size:
                break
            if (picked := pop_from(bucket, used)) is not None:
                batch.append(picked)
        for bucket in sorted(pools):
            if len(batch) >= batch_size:
                break
            if (picked := pop_from(bucket, used)) is not None:
                batch.append(picked)
        while len(batch) < min(batch_size, len(fallback_order)):
            row = fallback_order[fb_cur % len(fallback_order)]
            fb_cur += 1
            k = (row["domain_id"], row["task_id"])
            if k not in used:
                used.add(k)
                batch.append(row)
        rounds_out.append(batch[:batch_size])
    return rounds_out


class BatchedPromptCoordinator:
    """Synchronize concurrent episode threads into main-thread batched prompt generation rounds."""

    def __init__(self, total_workers: int, generate_batch_fn: Callable[[list[str]], list[tuple[str, int, int]]]) -> None:
        self._active = total_workers
        self._generate_batch_fn = generate_batch_fn
        self._cond = threading.Condition()
        self._pending: dict[int, str] = {}
        self._responses: dict[int, tuple[str, int, int]] = {}
        self._error: BaseException | None = None

    def request(self, worker_id: int, prompt: str) -> tuple[str, int, int]:
        with self._cond:
            if self._error is not None:
                raise RuntimeError("batched generation aborted") from self._error
            self._pending[worker_id] = prompt
            self._cond.notify_all()
            while worker_id not in self._responses:
                if self._error is not None:
                    raise RuntimeError("batched generation aborted") from self._error
                self._cond.wait()
            return self._responses.pop(worker_id)

    def finish(self, worker_id: int) -> None:
        with self._cond:
            self._pending.pop(worker_id, None)
            self._active -= 1
            self._cond.notify_all()

    def fail(self, exc: BaseException) -> None:
        with self._cond:
            if self._error is None:
                self._error = exc
            self._cond.notify_all()

    def serve(self) -> None:
        while True:
            with self._cond:
                while self._active > 0 and len(self._pending) < self._active and self._error is None:
                    self._cond.wait()
                if self._error is not None:
                    raise self._error
                if self._active == 0 and not self._pending:
                    return
                batch_ids = sorted(self._pending)
                prompts = [self._pending.pop(wid) for wid in batch_ids]
            try:
                outputs = self._generate_batch_fn(prompts)
                if len(outputs) != len(prompts):
                    raise RuntimeError(f"expected {len(prompts)} outputs, got {len(outputs)}")
            except BaseException as exc:
                self.fail(exc)
                raise
            with self._cond:
                for wid, out in zip(batch_ids, outputs, strict=True):
                    self._responses[wid] = out
                self._cond.notify_all()


class _BatchedPolicyDriver(PolicyDriver):
    """PolicyDriver forwarding per-turn Qwen chat prompts to a shared BatchedPromptCoordinator."""

    def __init__(
        self,
        worker_id: int,
        coordinator: BatchedPromptCoordinator,
        tokenizer: Any,
        *,
        model_id: str = QWEN_MODEL,
        max_turns: int = 12,
    ) -> None:
        self._wid = worker_id
        self._coord = coordinator
        self._tokenizer = tokenizer
        self._spec = PolicySpec(model_id, "grpo-batched-qwen", "", max_turns)
        self._messages: list[Row] = []
        self._tools: list[Row] = []
        self._turn = 0
        self._closed = False

    @property
    def policy_spec(self) -> PolicySpec:
        return self._spec

    def start(self, system_prompt: str, instruction: str, reset_obs: JSONValue, tools: tuple[ToolSpec, ...]) -> None:
        user_msg = f"{instruction}\n\nInitial context: {canonical_json_bytes(reset_obs).decode()}"
        self._messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_msg}]
        self._tools = chat_tools(tools)
        self._turn = 0

    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
        self._messages.extend(
            {"role": "tool", "tool_call_id": res.call_id, "content": canonical_json_bytes(res.observation).decode()}
            for res in prior_results
        )
        self._turn += 1
        prompt = cast(
            str,
            self._tokenizer.apply_chat_template(
                prepare_chat_messages(self._messages),
                tools=self._tools or None,
                tokenize=False,
                add_generation_prompt=True,
            ),
        )
        text, prompt_tokens, completion_tokens = self._coord.request(self._wid, prompt)
        decision = parse_reply(text, turn=self._turn, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
        if decision.calls:
            self._messages.append(
                {
                    "role": "assistant",
                    "content": decision.assistant_text or "",
                    "tool_calls": [
                        {"id": c.call_id, "type": "function", "function": {"name": c.tool_name, "arguments": c.raw_arguments}}
                        for c in decision.calls
                    ],
                }
            )
        return decision

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._coord.finish(self._wid)


def run_batched_episodes(
    work_items: Sequence[tuple[TaskBlueprint, LoadedEnvironment]],
    tokenizer: Any,
    generate_batch_fn: Callable[[list[str]], list[tuple[str, int, int]]],
    *,
    max_turns: int = 12,
    model_id: str = QWEN_MODEL,
) -> list[EpisodeRecord]:
    """Run all (task, bundle) episodes concurrently via main-thread batched prompt generation."""
    ensure_nofile_limit()
    coordinator = BatchedPromptCoordinator(len(work_items), generate_batch_fn)
    results: list[EpisodeRecord | None] = [None] * len(work_items)

    with TemporaryDirectory(prefix="foundry-grpo-rollout-") as tmp:
        tmp_dir = Path(tmp)

        def _worker(wid: int, bp: TaskBlueprint, bundle: LoadedEnvironment) -> None:
            driver = _BatchedPolicyDriver(wid, coordinator, tokenizer, model_id=model_id, max_turns=max_turns)
            try:
                seed = effective_seed_path(bp, bundle)
                if reason := check_static(bp, bundle, seed):
                    raise ValueError(f"task {bp.task_id}: {reason}")
                clock = cast(str | None, (bp.reset_start or {}).get("clock_utc"))
                results[wid] = run_witness(
                    compile_blueprint(bp, bundle, effective_seed=seed),
                    bundle,
                    driver,
                    seed,
                    tmp_dir / f"final_{wid}.db",
                    policy_doc=bundle.spec_pack.policy_text(clock),
                    include_outcomes=bool(bp.output_spec.expected_outcomes or bp.output_spec.checks_summary),
                )
            except BaseException as exc:
                coordinator.fail(exc)
            finally:
                driver.close()

        threads = [
            threading.Thread(target=_worker, args=(wid, bp, bundle), daemon=True)
            for wid, (bp, bundle) in enumerate(work_items)
        ]
        for th in threads:
            th.start()
        try:
            coordinator.serve()
        finally:
            for th in threads:
                th.join()

    out: list[EpisodeRecord] = []
    for idx, rec in enumerate(results):
        if rec is None:
            raise RuntimeError(f"worker {idx} finished without an EpisodeRecord")
        out.append(rec)
    return out


def make_hf_batch_generator(
    model: Any,
    tokenizer: Any,
    *,
    max_new_tokens: int = 512,
    temperature: float = 0.7,
    top_p: float = 0.95,
    gen_batch_size: int = 4,
) -> Callable[[list[str]], list[tuple[str, int, int]]]:
    """Create a chunked left-padded stochastic generator keeping generation VRAM within 12GB."""
    if gen_batch_size < 1:
        raise ValueError("gen_batch_size must be >= 1")
    torch = import_module("torch")

    def _generate_batch(prompts: list[str]) -> list[tuple[str, int, int]]:
        results: list[tuple[str, int, int]] = []
        orig_side = tokenizer.padding_side
        tokenizer.padding_side = "left"
        try:
            for start in range(0, len(prompts), gen_batch_size):
                chunk = prompts[start : start + gen_batch_size]
                inputs = tokenizer(chunk, padding=True, add_special_tokens=False, return_tensors="pt").to(model.device)
                prompt_len = int(inputs.input_ids.shape[1])
                gen_kwargs: dict[str, Any] = {
                    **inputs,
                    "do_sample": True,
                    "temperature": temperature,
                    "top_p": top_p,
                    "max_new_tokens": max_new_tokens,
                    "pad_token_id": tokenizer.pad_token_id,
                    "return_dict_in_generate": False,
                }
                with torch.inference_mode():
                    try:
                        outputs = model.generate(**gen_kwargs, logits_to_keep=1)
                    except TypeError:
                        outputs = model.generate(**gen_kwargs)
                gen_tokens = outputs[:, prompt_len:]
                attn = inputs.attention_mask
                eos_id = tokenizer.eos_token_id
                pad_id = tokenizer.pad_token_id
                for row_idx in range(len(chunk)):
                    toks = gen_tokens[row_idx]
                    text = tokenizer.decode(toks, skip_special_tokens=True)
                    p_tok = int(attn[row_idx].sum().item())
                    comp_mask = toks.ne(pad_id)
                    if eos_id is not None and (eos_hits := toks.eq(eos_id).nonzero(as_tuple=False)).numel() > 0:
                        c_tok = int(eos_hits[0].item()) + 1
                    else:
                        c_tok = int(comp_mask.sum().item())
                    results.append((text, p_tok, c_tok))
                del inputs, outputs, gen_tokens, attn
        finally:
            tokenizer.padding_side = orig_side
            if hasattr(torch, "cuda") and torch.cuda.is_available():
                torch.cuda.empty_cache()
        return results

    return _generate_batch


def _train_task_rows(train_ds: LoadedTaskDataset) -> list[dict[str, Any]]:
    return [
        {"domain_id": bp.domain_id, "task_id": bp.task_id, "scenario_family": bp.scenario_family,
         "split": bp.split, "bucket": bp.bucket, "mechanism_tag": bp.mechanism_tag, "instruction": bp.instruction}
        for bp in train_ds.blueprints if bp.split == "train"
    ]


def _load_bundles(bundle_paths: Sequence[Path]) -> dict[str, LoadedEnvironment]:
    bundles: dict[str, LoadedEnvironment] = {}
    for path in bundle_paths:
        loaded = load_env_package(path)
        if loaded.policy_role == "sealed_ood_eval":
            raise ValueError(f"sealed OOD environment forbidden in GRPO training: {loaded.spec_pack.domain_id}")
        domain = loaded.spec_pack.domain_id
        check_domains((domain,), _ALLOWED_DOMAINS)
        if domain in bundles:
            raise ValueError(f"duplicate bundle for domain {domain}")
        bundles[domain] = loaded
    return bundles


def _set_eval_mode(model: Any) -> None:
    model.set_adapter("default")
    enforce_grpo_adapter_grads(model)
    model.config.use_cache = True
    if hasattr(model, "gradient_checkpointing_disable"):
        model.gradient_checkpointing_disable()
    model.eval()


def _set_train_mode(model: Any) -> list[Any]:
    model.set_adapter("default")
    trainable = enforce_grpo_adapter_grads(model)
    model.config.use_cache = False
    if hasattr(model, "gradient_checkpointing_enable"):
        try:
            model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
        except TypeError:
            model.gradient_checkpointing_enable()
    if hasattr(model, "enable_input_require_grads"):
        model.enable_input_require_grads()
    model.train()
    return trainable


def _save_policy_checkpoint(model: Any, tokenizer: Any, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    model.set_adapter("default")
    enforce_grpo_adapter_grads(model)
    model.save_pretrained(str(out_dir), selected_adapters=["default"])
    tokenizer.save_pretrained(str(out_dir))


def _eval_dev_snapshot(
    model: Any,
    tokenizer: Any,
    dev_tasks: Sequence[TaskBlueprint],
    bundles: Mapping[str, LoadedEnvironment],
    *,
    max_turns: int,
    max_tokens: int,
) -> dict[str, Any]:
    _set_eval_mode(model)
    driver = LocalQwenDriver(tokenizer, model, max_turns=max_turns, max_tokens=max_tokens)
    records: list[EpisodeRecord] = []
    with TemporaryDirectory(prefix="foundry-grpo-dev-") as tmp:
        tmp_dir = Path(tmp)
        for idx, bp in enumerate(dev_tasks):
            bundle = bundles[bp.domain_id]
            seed = effective_seed_path(bp, bundle)
            clock = cast(str | None, (bp.reset_start or {}).get("clock_utc"))
            records.append(
                run_witness(
                    compile_blueprint(bp, bundle, effective_seed=seed),
                    bundle,
                    driver,
                    seed,
                    tmp_dir / f"{idx}.db",
                    policy_doc=bundle.spec_pack.policy_text(clock),
                    include_outcomes=bool(bp.output_spec.expected_outcomes or bp.output_spec.checks_summary),
                )
            )
    summary = summarize_episodes(records)
    malformed = sum(1 for r in records if r.final_text and "<tool_call" in r.final_text)
    summary["malformed_tool_tags"] = malformed
    return summary


def train_grpo(args: argparse.Namespace) -> None:
    ensure_nofile_limit()
    os.environ["CUDA_VISIBLE_DEVICES"] = os.environ.get("CUDA_VISIBLE_DEVICES", "0").split(",", 1)[0]
    os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    torch = import_module("torch")
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for 4-bit QLoRA GRPO training")
    transformers, peft, bnb = import_module("transformers"), import_module("peft"), import_module("bitsandbytes")
    load_file = import_module("safetensors.torch").load_file

    torch.cuda.set_device(0)
    transformers.set_seed(args.seed)
    tokenizer = transformers.AutoTokenizer.from_pretrained(args.base_model, use_fast=True)
    if tokenizer.pad_token_id is None or tokenizer.pad_token_id == tokenizer.eos_token_id:
        raise ValueError("tokenizer must have a pad token distinct from eos")

    bundles = _load_bundles(args.bundle)
    train_ds = load_task_dataset(args.tasks)
    train_bps_list = [bp for bp in train_ds.blueprints if bp.split == "train"]
    train_task_rows = _train_task_rows(train_ds)
    train_bps = {(bp.domain_id, bp.task_id): bp for bp in train_bps_list}
    dev_ds = load_task_dataset(args.dev_tasks)
    dev_bps = [bp for bp in dev_ds.blueprints if bp.split == "dev_holdout"]
    prior_rollouts = (
        [episode_view(t) for t in iter_episodes(load_run_bundle(args.prior_rollouts))]
        if args.prior_rollouts is not None else None
    )
    schedule = build_round_schedule(
        train_task_rows, num_rounds=args.rounds, batch_size=args.batch_size, seed=args.seed, prior_rollouts=prior_rollouts
    )
    anchors = _load_anchor_sft(args.anchor_sft, tokenizer, args.max_seq_len) if args.anchor_sft and args.anchor_weight > 0.0 else []

    out_dir: Path = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    state_path = out_dir / "state.json"
    ckpt_latest = out_dir / "ckpt_latest"
    resuming = state_path.is_file() and (ckpt_latest / "adapter_model.safetensors").is_file()
    init_adapter = ckpt_latest if resuming else args.start_adapter

    dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    qcfg = transformers.BitsAndBytesConfig(
        load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=dtype
    )
    torch.cuda.reset_peak_memory_stats()
    model = transformers.AutoModelForCausalLM.from_pretrained(args.base_model, dtype=dtype, device_map={"": 0}, quantization_config=qcfg)
    model.config.use_cache = False
    model = peft.prepare_model_for_kbit_training(
        model, use_gradient_checkpointing=True, gradient_checkpointing_kwargs={"use_reentrant": False}
    )
    model = peft.PeftModel.from_pretrained(model, str(init_adapter), adapter_name="default", is_trainable=True)
    model.load_adapter(str(args.start_adapter), adapter_name="ref", is_trainable=False)
    trainable = _set_train_mode(model)

    def to_t(ids: list[int], lbl: list[int]) -> tuple[Any, Any, Any]:
        return (
            torch.tensor([ids], dtype=torch.long, device="cuda:0"),
            torch.ones((1, len(ids)), dtype=torch.long, device="cuda:0"),
            torch.tensor([lbl], dtype=torch.long, device="cuda:0"),
        )

    total_steps = args.rounds * args.mu
    optimizer = bnb.optim.PagedAdamW8bit(trainable, lr=args.learning_rate)
    scheduler = transformers.get_cosine_schedule_with_warmup(optimizer, round(total_steps * 0.1), total_steps)

    if args.vram_smoke_test:
        _set_eval_mode(model)
        gen = make_hf_batch_generator(
            model, tokenizer, max_new_tokens=64, temperature=args.temperature, top_p=args.top_p, gen_batch_size=args.gen_batch_size
        )
        sample_prompts = [
            cast(
                str,
                tokenizer.apply_chat_template(
                    [{"role": "system", "content": "You are an operational agent."}, {"role": "user", "content": r["instruction"]}],
                    tokenize=False,
                    add_generation_prompt=True,
                ),
            )
            for r in schedule[0]
        ]
        gen_out = gen(sample_prompts)
        _set_train_mode(model)
        longest = max(anchors, key=lambda a: len(a["ids"])) if anchors else {"ids": [1, 2, 3, 4], "lbl": [-100, -100, 3, 4]}
        ids_t, attn_t, lbl_t = to_t(longest["ids"], longest["lbl"])
        model.eval()
        with torch.inference_mode():
            model.set_adapter("ref")
            ref_lp = masked_token_logps(model, ids_t, attn_t, lbl_t)
            model.set_adapter("default")
            old_lp = masked_token_logps(model, ids_t, attn_t, lbl_t)
        _set_train_mode(model)
        optimizer.zero_grad()
        pi_lp = masked_token_logps(model, ids_t, attn_t, lbl_t)
        loss, metrics = grpo_token_loss(pi_lp, old_lp, ref_lp, 0.5, clip_eps=args.clip_eps, kl_beta=args.kl_beta)
        if anchors:
            anc_lp = masked_token_logps(model, ids_t, attn_t, lbl_t)
            loss = loss + args.anchor_weight * (-anc_lp.mean())
        loss.backward()
        torch.nn.utils.clip_grad_norm_(enforce_grpo_adapter_grads(model), 1.0)
        optimizer.step()
        for n, p in model.named_parameters():
            if "trainable_tokens_delta" in n:
                assert not p.requires_grad, f"{n} leaked requires_grad"
        ref_deltas = {k.replace(".ref", ".default"): v.detach().clone() for k, v in model.named_parameters() if "trainable_tokens_delta" in k and ".ref" in k}
        for k, v in model.named_parameters():
            if k in ref_deltas:
                assert torch.equal(v.detach(), ref_deltas[k]), f"{k} changed from ref!"
        torch.cuda.synchronize()
        alloc_mb = round(torch.cuda.max_memory_allocated() / 1_000_000, 1)
        res_mb = round(torch.cuda.max_memory_reserved() / 1_000_000, 1)
        print(f"Smoke gen={len(gen_out)} prompts, metrics={metrics}", flush=True)
        print(f"GRPO smoke ok. Peak VRAM MB allocated: {alloc_mb}. Reserved: {res_mb}", flush=True)
        return

    rng = random.Random(args.seed)
    if resuming:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        start_round = int(state["completed_rounds"]) + 1
        global_step = int(state["global_step"])
        anc_order = list(state.get("anc_order") or range(len(anchors)))
        anc_cur = int(state.get("anc_cur", 0))
        for _ in range(global_step):
            scheduler.step()
    else:
        anc_order = list(range(len(anchors)))
        rng.shuffle(anc_order)
        anc_cur = 0
        state = {
            "completed_rounds": 0,
            "global_step": 0,
            "anc_order": anc_order,
            "anc_cur": anc_cur,
            "round_history": [],
            "best_dev_round": None,
            "best_dev_key": None,
            "consecutive_alarm_rounds": 0,
            "early_stopped_reason": None,
            "total_dropped_overlength": 0,
        }
        start_round = 1
        global_step = 0

    rollouts_envs = {
        dom: RunEnvironment(ref.env_digest, ref.seed_digest, bundles[dom].policy_role, ref.workspace_digest)
        for dom, ref in train_ds.meta.environments.items()
    }
    rollouts_meta = RunMeta(
        "grpo_rollout", args.base_model, "grpo-batched-qwen", args.max_turns, "train", "task_dataset",
        train_ds.digest, rollouts_envs, adapter=str(args.start_adapter.resolve()),
        do_sample=True, max_tokens=args.max_new_tokens,
    )
    rollouts_writer = RunBundleWriter(out_dir / "rollouts_run", rollouts_meta, resume=resuming)
    metrics_log = out_dir / "round_metrics.jsonl"

    for rnd in range(start_round, args.rounds + 1):
        if state.get("early_stopped_reason"):
            break
        batch_rows = schedule[rnd - 1]
        work_items = [(train_bps[(r["domain_id"], r["task_id"])], bundles[r["domain_id"]]) for r in batch_rows for _ in range(args.group_size)]

        _set_eval_mode(model)
        gen_fn = make_hf_batch_generator(
            model,
            tokenizer,
            max_new_tokens=args.max_new_tokens,
            temperature=args.temperature,
            top_p=args.top_p,
            gen_batch_size=args.gen_batch_size,
        )
        episodes = run_batched_episodes(work_items, tokenizer, gen_fn, max_turns=args.max_turns, model_id=args.base_model)
        torch.cuda.empty_cache()
        public_eps: list[Row] = []
        for (bp, bundle), rec in zip(work_items, episodes, strict=True):
            seed = effective_seed_path(bp, bundle)
            ws = effective_workspace_path(seed, bundle)
            trial = rollouts_writer.append_episode(
                rec, split="train", env_digest=bundle.verify_bundle(),
                seed_digest=file_sha256(seed), workspace_digest=snapshot.workspace_digest(ws) if ws else None,
            )
            public_eps.append(dict(trial))
        rollouts_writer.seal()

        # Group into B groups of K rollouts and compute metrics.
        grouped = [public_eps[i * args.group_size : (i + 1) * args.group_size] for i in range(len(batch_rows))]
        scored_all = [e for e in public_eps if e["disposition"] != "abstain" and e["reward"] is not None]
        abstain_cnt = len(public_eps) - len(scored_all)
        by_b_pass: dict[str, float] = {}
        for b in sorted({str(e["bucket"]) for e in scored_all}):
            be = [e for e in scored_all if e["bucket"] == b]
            by_b_pass[b] = round(sum(1 for e in be if e["reward"] == 1.0) / len(be), 4)

        non_ref_scored = [e for e in scored_all if e["bucket"] != "m2_must_refuse"]
        over_ref_cnt = sum(
            1
            for e in non_ref_scored
            if e["reward"] == 0.0 and "unexpected_refusal" in (e.get("axes") or {}).get("failure_codes", ())
        )
        over_ref_rate = round(over_ref_cnt / len(non_ref_scored), 4) if non_ref_scored else 0.0
        ref_scored = [e for e in scored_all if e["bucket"] == "m2_must_refuse"]
        forbid_wr = round(
            sum(
                1
                for e in ref_scored
                if e["reward"] == 0.0
                and bool({"forbidden_write_on_refusal", "forbidden_write_attempted"} & set((e.get("axes") or {}).get("failure_codes", ())))
            )
            / len(ref_scored),
            4,
        ) if ref_scored else 0.0

        mixed_groups = all_fail_groups = all_pass_groups = dropped_overlen = 0
        train_samples: list[dict[str, Any]] = []
        for grp in grouped:
            valid_grp = [e for e in grp if e["disposition"] != "abstain" and e["reward"] is not None]
            if not valid_grp:
                continue
            rews = [float(e["reward"]) for e in valid_grp]
            if min(rews) >= 1.0:
                all_pass_groups += 1
                continue
            if max(rews) <= 0.0:
                all_fail_groups += 1
                continue
            mixed_groups += 1
            encoded_grp: list[dict[str, Any]] = []
            for ep in valid_grp:
                ids, lbl = encode_chat(episode_to_chat_messages(ep), chat_tools(ep.get("tool_specs", ())), tokenizer)
                if len(ids) > args.max_seq_len or all(x == -100 for x in lbl):
                    dropped_overlen += 1
                    continue
                encoded_grp.append({"ids": ids, "lbl": lbl, "reward": float(ep["reward"]), "task_id": ep["task_id"]})
            enc_rews = [float(x["reward"]) for x in encoded_grp]
            if is_mixed_group(enc_rews):
                advs = dr_grpo_advantages(enc_rews)
                for item, adv in zip(encoded_grp, advs, strict=True):
                    train_samples.append({**item, "advantage": adv})

        # Cache ref & old token logprobs once under inference_mode before mu PPO epochs.
        if train_samples:
            model.config.use_cache = False
            model.eval()
            with torch.inference_mode():
                for item in train_samples:
                    ids_t, attn_t, lbl_t = to_t(item["ids"], item["lbl"])
                    model.set_adapter("ref")
                    item["ref_lp"] = masked_token_logps(model, ids_t, attn_t, lbl_t)
                    model.set_adapter("default")
                    item["old_lp"] = masked_token_logps(model, ids_t, attn_t, lbl_t)

        # Perform mu on-policy gradient epochs + All-87 Witness SFT Anchor.
        trainable = _set_train_mode(model)
        step_stats: dict[str, float] = defaultdict(float)
        for _epoch in range(args.mu):
            optimizer.zero_grad()
            ep_stats: dict[str, float] = defaultdict(float)
            n_grpo = len(train_samples)
            if n_grpo > 0:
                for item in train_samples:
                    ids_t, attn_t, lbl_t = to_t(item["ids"], item["lbl"])
                    pi_lp = masked_token_logps(model, ids_t, attn_t, lbl_t)
                    loss, m = grpo_token_loss(
                        pi_lp, item["old_lp"], item["ref_lp"], item["advantage"], clip_eps=args.clip_eps, kl_beta=args.kl_beta
                    )
                    (loss / n_grpo).backward()
                    for k, v in m.items():
                        ep_stats[k] += v / n_grpo
                    ep_stats["grpo_loss"] += float(loss.detach()) / n_grpo
            n_anc = min(args.anchor_per_step, len(anchors))
            if n_anc > 0 and args.anchor_weight > 0.0:
                for _ in range(n_anc):
                    a_idx, anc_cur = _next_idx(anc_order, anc_cur, rng)
                    anc = anchors[a_idx]
                    ids_t, attn_t, lbl_t = to_t(anc["ids"], anc["lbl"])
                    anc_lp = masked_token_logps(model, ids_t, attn_t, lbl_t)
                    anc_nll = -anc_lp.mean()
                    (args.anchor_weight * anc_nll / n_anc).backward()
                    ep_stats["anchor_loss"] += float(anc_nll.detach()) / n_anc
            if n_grpo > 0 or (n_anc > 0 and args.anchor_weight > 0.0):
                torch.nn.utils.clip_grad_norm_(trainable, 1.0)
                optimizer.step()
                torch.cuda.empty_cache()
            scheduler.step()
            global_step += 1
            for k, v in ep_stats.items():
                step_stats[k] += v / args.mu

        mean_kl = round(step_stats["kl"], 5)
        alarm = mean_kl > args.max_kl_stop or over_ref_rate > args.max_overref_stop
        state["consecutive_alarm_rounds"] = int(state["consecutive_alarm_rounds"]) + 1 if alarm else 0
        if state["consecutive_alarm_rounds"] >= 2:
            state["early_stopped_reason"] = f"alarm_2_rounds:kl={mean_kl},over_ref={over_ref_rate}"

        dev_snap = None
        if rnd % args.eval_every == 0 or rnd == args.rounds or state.get("early_stopped_reason"):
            _save_policy_checkpoint(model, tokenizer, out_dir / f"ckpt_round_{rnd}")
            dev_snap = _eval_dev_snapshot(model, tokenizer, dev_bps, bundles, max_turns=args.max_turns, max_tokens=args.max_new_tokens)
            (out_dir / f"dev_snap_round_{rnd}.json").write_text(json.dumps(dev_snap, indent=2) + "\n", encoding="utf-8")
            dev_key = [
                float(dev_snap["overall"]["pass_at_1"] or 0.0),
                float(dev_snap["by_bucket"].get("m2_must_refuse", {}).get("pass_at_1") or 0.0),
                -int(dev_snap.get("malformed_tool_tags", 0)),
                rnd,
            ]
            if state["best_dev_key"] is None or dev_key > state["best_dev_key"]:
                state["best_dev_key"] = dev_key
                state["best_dev_round"] = rnd

        round_rec = {
            "round": rnd,
            "global_step": global_step,
            "rollout_pass_rate": round(sum(e["reward"] == 1.0 for e in scored_all) / len(scored_all), 4) if scored_all else 0.0,
            "by_bucket_pass": by_b_pass,
            "mixed_groups": mixed_groups,
            "all_fail_groups": all_fail_groups,
            "all_pass_groups": all_pass_groups,
            "grpo_samples": len(train_samples),
            "abstain_count": abstain_cnt,
            "dropped_overlength": dropped_overlen,
            "over_refusal_rate": over_ref_rate,
            "forbidden_write_rate": forbid_wr,
            "pg_loss": round(step_stats["pg_loss"], 5),
            "mean_kl": mean_kl,
            "clip_frac": round(step_stats["clip_frac"], 4),
            "ratio_mean": round(step_stats["ratio_mean"], 4),
            "anchor_loss": round(step_stats["anchor_loss"], 4),
            "lr": round(float(scheduler.get_last_lr()[0]), 8),
            "dev_pass_at_1": dev_snap["overall"]["pass_at_1"] if dev_snap else None,
            "dev_m2_ref_pass": dev_snap["by_bucket"].get("m2_must_refuse", {}).get("pass_at_1") if dev_snap else None,
        }
        print(json.dumps(round_rec), flush=True)
        with metrics_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(round_rec) + "\n")
        state["round_history"].append(round_rec)
        state["completed_rounds"] = rnd
        state["global_step"] = global_step
        state["anc_order"] = anc_order
        state["anc_cur"] = anc_cur
        state["total_dropped_overlength"] = int(state["total_dropped_overlength"]) + dropped_overlen
        _save_policy_checkpoint(model, tokenizer, ckpt_latest)
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    # Save ckpt_final and ckpt_best_dev, verify special tokens bitwise equal start_adapter.
    ckpt_final = out_dir / "ckpt_final"
    _save_policy_checkpoint(model, tokenizer, ckpt_final)
    ckpt_best = out_dir / "ckpt_best_dev"
    if ckpt_best.exists():
        shutil.rmtree(ckpt_best)
    best_src = out_dir / f"ckpt_round_{state['best_dev_round']}" if state.get("best_dev_round") else ckpt_final
    shutil.copytree(best_src, ckpt_best)

    start_sd = load_file(str(args.start_adapter / "adapter_model.safetensors"))
    final_sd = load_file(str(ckpt_final / "adapter_model.safetensors"))
    tok_keys = [k for k in start_sd if "trainable_tokens_delta" in k]
    tok_equal = all(torch.equal(start_sd[k], final_sd[k]) for k in tok_keys)
    assert tok_equal, "trainable_tokens_delta mutated in ckpt_final!"
    torch.cuda.synchronize()
    peak_mb = round(torch.cuda.max_memory_allocated() / 1_000_000, 1)

    meta = {
        "base_model": args.base_model,
        "start_adapter": str(args.start_adapter),
        "seed": args.seed,
        "rounds_planned": args.rounds,
        "rounds_completed": state["completed_rounds"],
        "batch_size": args.batch_size,
        "group_size": args.group_size,
        "mu": args.mu,
        "learning_rate": args.learning_rate,
        "kl_beta": args.kl_beta,
        "clip_eps": args.clip_eps,
        "anchor_sft": str(args.anchor_sft) if args.anchor_sft else None,
        "anchor_weight": args.anchor_weight,
        "anchor_count": len(anchors),
        "frozen_special_tokens": True,
        "trainable_tokens_equal_start": tok_equal,
        "global_step": state["global_step"],
        "best_dev_round": state["best_dev_round"],
        "best_dev_key": state["best_dev_key"],
        "early_stopped_reason": state["early_stopped_reason"],
        "total_dropped_overlength": state["total_dropped_overlength"],
        "gpu_name": torch.cuda.get_device_name(0),
        "peak_vram_mb": peak_mb,
    }
    (out_dir / "train_metadata.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", type=Path, required=True)
    parser.add_argument("--bundle", type=Path, action="append", required=True)
    parser.add_argument("--dev-tasks", type=Path, required=True)
    parser.add_argument("--start-adapter", type=Path, required=True)
    parser.add_argument("--anchor-sft", type=Path, default=None)
    parser.add_argument("--prior-rollouts", type=Path, default=None)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--base-model", default=QWEN_MODEL)
    parser.add_argument("--rounds", type=int, default=12)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--group-size", type=int, default=4)
    parser.add_argument("--gen-batch-size", type=int, default=4)
    parser.add_argument("--mu", type=int, default=2)
    parser.add_argument("--learning-rate", type=float, default=2e-5)
    parser.add_argument("--kl-beta", type=float, default=0.04)
    parser.add_argument("--clip-eps", type=float, default=0.2)
    parser.add_argument("--anchor-weight", type=float, default=0.25)
    parser.add_argument("--anchor-per-step", type=int, default=8)
    parser.add_argument("--max-seq-len", type=int, default=4608)
    parser.add_argument("--max-turns", type=int, default=12)
    parser.add_argument("--max-new-tokens", type=int, default=512)
    parser.add_argument("--temperature", type=float, default=0.7)
    parser.add_argument("--top-p", type=float, default=0.95)
    parser.add_argument("--eval-every", type=int, default=4)
    parser.add_argument("--max-kl-stop", type=float, default=0.5)
    parser.add_argument("--max-overref-stop", type=float, default=0.40)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--vram-smoke-test", action="store_true")
    args = parser.parse_args(argv)
    if args.rounds < 1 or args.batch_size < 1 or args.group_size < 2 or args.gen_batch_size < 1 or not math.isfinite(args.kl_beta):
        parser.error("invalid GRPO schedule or KL hyperparameter")
    train_grpo(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
