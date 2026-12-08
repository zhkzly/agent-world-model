"""Guarded on-policy Dr.GRPO / RLVR trainer with dual LoRA, frozen special tokens, and SFT anchor."""

from __future__ import annotations

import argparse
import json
import math
import random
import shutil
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from foundry_v2 import snapshot
from foundry_v2.env_gen.loader import LoadedEnvironment, file_sha256, load_env_package
from foundry_v2.episodes import EpisodeRecord
from foundry_v2.rsi.checkpoint import CheckpointMeta, compute_adapter_sha256
from foundry_v2.rsi.dataset import QWEN_MODEL, encode_chat, episode_to_chat_messages
from foundry_v2.rsi.diagnose import SEALED_OOD_DOMAINS, Row, check_domains, episode_view, iter_episodes, task_index
from foundry_v2.run_bundle import LoadedRunBundle, RunBundleWriter, RunEnvironment, RunMeta, load_run_bundle
from foundry_v2.runner import chat_tools, summarize_episodes
from foundry_v2.task_spec import LoadedTaskDataset, load_task_dataset
from foundry_v2.task_spec.blueprint import TaskBlueprint, compile_blueprint, effective_seed_path
from foundry_v2.task_spec.replay import effective_workspace_path, run_witness
from foundry_v2.train.qlora import (
    assert_vram_budget,
    configure_lora_for_mode,
    ensure_nofile_limit,
    load_anchor_sft,
    load_qlora_base_model,
    masked_token_logps,
    next_idx,
    save_checkpoint_bundle,
    verify_special_tokens_frozen,
)
from foundry_v2.train.rollout import (
    LocalQwenDriver,
    has_malformed_tool_tag,
    make_hf_batch_generator,
    run_batched_episodes,
)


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


def _prior_task_status(prior_rollouts: Sequence[Row] | None) -> dict[tuple[str, str], str]:
    if not prior_rollouts:
        return {}
    by_task: dict[tuple[str, str], list[float]] = defaultdict(list)
    for row in prior_rollouts:
        if row.get("disposition") == "abstain" or row.get("reward_valid") is False or row.get("reward") is None:
            continue
        by_task[(str(row["domain_id"]), str(row["task_id"]))].append(float(row["reward"]))
    statuses: dict[tuple[str, str], str] = {}
    for key, vals in by_task.items():
        statuses[key] = "mixed" if is_mixed_group(vals) else ("all_pass" if min(vals) >= 1.0 else "all_fail")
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
        if row.get("split") != "train":
            raise ValueError(f"task {(dom, tid)} must belong to train split")
        train_rows.append(row)
    if not train_rows:
        raise ValueError("no train tasks available for GRPO round schedule")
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
            if len(batch) < batch_size and (picked := pop_from(bucket, used)) is not None:
                batch.append(picked)
        for bucket in sorted(pools):
            if len(batch) < batch_size and (picked := pop_from(bucket, used)) is not None:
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


def train_task_rows(train_ds: LoadedTaskDataset) -> list[Row]:
    """Extract train-split TaskBlueprint rows needed by GRPO scheduling and smoke tests."""
    return [
        {
            "domain_id": bp.domain_id,
            "task_id": bp.task_id,
            "scenario_family": bp.scenario_family,
            "split": bp.split,
            "bucket": bp.bucket,
            "mechanism_tag": bp.mechanism_tag,
            "instruction": bp.instruction,
        }
        for bp in train_ds.blueprints
        if bp.split == "train"
    ]


def load_training_bundles(bundle_paths: Sequence[Path]) -> dict[str, LoadedEnvironment]:
    """Load non-sealed EnvPackages for GRPO training without hardcoded training domain allowlists."""
    if not bundle_paths:
        raise ValueError("at least one --bundle is required for GRPO training")
    bundles: dict[str, LoadedEnvironment] = {}
    for path in bundle_paths:
        loaded = load_env_package(path)
        domain = loaded.spec_pack.domain_id
        if loaded.policy_role == "sealed_ood_eval" or domain in SEALED_OOD_DOMAINS:
            raise ValueError(f"sealed OOD environment forbidden in GRPO training: {domain}")
        if domain in bundles:
            raise ValueError(f"duplicate bundle for domain {domain}")
        bundles[domain] = loaded
    return bundles


def _validate_train_run_bundle(bundle: LoadedRunBundle, label: str) -> None:
    if bundle.meta.split != "train":
        raise ValueError(f"{label} RunBundle requires split='train', got {bundle.meta.split!r}")
    if any(env.policy_role == "sealed_ood_eval" for env in bundle.meta.environments.values()):
        raise ValueError(f"{label} RunBundle contains sealed_ood_eval environment")
    if blocked := set(bundle.meta.environments) & SEALED_OOD_DOMAINS:
        raise ValueError(f"{label} RunBundle contains sealed OOD domain(s): {sorted(blocked)}")


def load_prior_rollouts(source: Path | LoadedRunBundle) -> list[Row]:
    """Load train-only prior rollouts for mixed-task prioritization (rejecting dev_holdout and sealed_ood)."""
    bundle = source if isinstance(source, LoadedRunBundle) else load_run_bundle(source)
    _validate_train_run_bundle(bundle, "prior_rollouts")
    rows = [episode_view(t) for t in iter_episodes(bundle)]
    for row in rows:
        if row.get("split", "train") != "train" or row.get("domain_id") in SEALED_OOD_DOMAINS:
            raise ValueError(f"prior_rollouts contains non-train or sealed OOD trial: {row.get('domain_id')}/{row.get('task_id')}")
    return rows


def encode_grpo_groups(
    grouped_episodes: Sequence[Sequence[Row]],
    tokenizer: Any,
    *,
    max_seq_len: int = 4608,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Filter abstain trials, keep mixed groups, compute Dr.GRPO advantages, and tokenize assistant masks."""
    mixed_groups = all_fail_groups = all_pass_groups = dropped_overlen = 0
    train_samples: list[dict[str, Any]] = []
    for grp in grouped_episodes:
        valid_grp = [e for e in grp if e["disposition"] != "abstain" and e.get("reward_valid") is not False and e["reward"] is not None]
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
            if len(ids) > max_seq_len or all(x == -100 for x in lbl):
                dropped_overlen += 1
                continue
            encoded_grp.append({
                "ids": ids,
                "lbl": lbl,
                "reward": float(ep["reward"]),
                "domain_id": ep["domain_id"],
                "task_id": ep["task_id"],
            })
        enc_rews = [float(x["reward"]) for x in encoded_grp]
        if is_mixed_group(enc_rews):
            for item, adv in zip(encoded_grp, dr_grpo_advantages(enc_rews), strict=True):
                train_samples.append({**item, "advantage": adv})
    return train_samples, {
        "mixed_groups": mixed_groups,
        "all_fail_groups": all_fail_groups,
        "all_pass_groups": all_pass_groups,
        "dropped_overlength": dropped_overlen,
    }


def encode_grpo_run_bundle(
    source: Path | LoadedRunBundle,
    tokenizer: Any,
    *,
    max_seq_len: int = 4608,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Consume a train RunBundle directly into mixed-group Dr.GRPO encoded samples."""
    bundle = source if isinstance(source, LoadedRunBundle) else load_run_bundle(source)
    _validate_train_run_bundle(bundle, "grpo")
    by_task: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for trial in iter_episodes(bundle):
        row = episode_view(trial)
        if row.get("split", "train") != "train" or row.get("domain_id") in SEALED_OOD_DOMAINS:
            raise ValueError(f"GRPO forbids non-train/sealed trial: {row.get('domain_id')}/{row.get('task_id')}")
        by_task[(str(row["domain_id"]), str(row["task_id"]))].append(row)
    grouped = [by_task[k] for k in sorted(by_task)]
    return encode_grpo_groups(grouped, tokenizer, max_seq_len=max_seq_len)


def _set_eval_mode(model: Any, learning_rate: float) -> None:
    model.set_adapter("default")
    configure_lora_for_mode(model, "grpo", learning_rate=learning_rate)
    model.config.use_cache = True
    if hasattr(model, "gradient_checkpointing_disable"):
        model.gradient_checkpointing_disable()
    model.eval()


def _set_train_mode(model: Any, learning_rate: float) -> list[Any]:
    model.set_adapter("default")
    groups = configure_lora_for_mode(model, "grpo", learning_rate=learning_rate)
    model.config.use_cache = False
    if hasattr(model, "gradient_checkpointing_enable"):
        try:
            model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
        except TypeError:
            model.gradient_checkpointing_enable()
    if hasattr(model, "enable_input_require_grads"):
        model.enable_input_require_grads()
    model.train()
    return cast(list[Any], groups[0]["params"])


def _save_policy_checkpoint(model: Any, tokenizer: Any, out_dir: Path, learning_rate: float) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    model.set_adapter("default")
    configure_lora_for_mode(model, "grpo", learning_rate=learning_rate)
    model.save_pretrained(str(out_dir), selected_adapters=["default"])
    tokenizer.save_pretrained(str(out_dir))


def _eval_dev_snapshot(
    model: Any,
    tokenizer: Any,
    dev_tasks: Sequence[TaskBlueprint],
    bundles: Mapping[str, LoadedEnvironment],
    *,
    learning_rate: float,
    max_turns: int,
    max_tokens: int,
) -> dict[str, Any]:
    _set_eval_mode(model, learning_rate)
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
    summary["malformed_tool_tags"] = sum(1 for r in records if has_malformed_tool_tag(r.final_text))
    return summary


def _to_tensors(torch: Any, ids: list[int], lbl: list[int]) -> tuple[Any, Any, Any]:
    return (
        torch.tensor([ids], dtype=torch.long, device="cuda:0"),
        torch.ones((1, len(ids)), dtype=torch.long, device="cuda:0"),
        torch.tensor([lbl], dtype=torch.long, device="cuda:0"),
    )


def _load_grpo_inputs(args: argparse.Namespace) -> tuple[
    dict[str, LoadedEnvironment], LoadedTaskDataset, dict[tuple[str, str], TaskBlueprint],
    list[TaskBlueprint], list[list[Row]],
]:
    bundles = load_training_bundles(args.bundle)
    train_ds = load_task_dataset(args.tasks)
    if "sealed_ood" in train_ds.meta.splits:
        raise ValueError(f"{args.tasks}: sealed_ood TaskDataset forbidden in GRPO training")
    rows = train_task_rows(train_ds)
    if not rows:
        raise ValueError(f"{args.tasks}: contains 0 train tasks")
    check_domains((r["domain_id"] for r in rows), bundles)
    train_bps = {(bp.domain_id, bp.task_id): bp for bp in train_ds.blueprints if bp.split == "train"}
    dev_ds = load_task_dataset(args.dev_tasks)
    if "sealed_ood" in dev_ds.meta.splits:
        raise ValueError(f"{args.dev_tasks}: sealed_ood TaskDataset forbidden in GRPO dev validation")
    dev_bps = [bp for bp in dev_ds.blueprints if bp.split == "dev_holdout"]
    if not dev_bps:
        raise ValueError(f"{args.dev_tasks}: contains 0 dev_holdout tasks")
    check_domains((bp.domain_id for bp in dev_bps), bundles)
    prior_rollouts = load_prior_rollouts(args.prior_rollouts) if args.prior_rollouts is not None else None
    schedule = build_round_schedule(
        rows, num_rounds=args.rounds, batch_size=args.batch_size, seed=args.seed, prior_rollouts=prior_rollouts,
    )
    return bundles, train_ds, train_bps, dev_bps, schedule


def _run_grpo_smoke(
    model: Any,
    tokenizer: Any,
    torch: Any,
    optimizer: Any,
    schedule: list[list[Row]],
    anchors: list[dict[str, list[int]]],
    args: argparse.Namespace,
    f_module: Any = None,
) -> None:
    _set_eval_mode(model, args.learning_rate)
    gen = make_hf_batch_generator(
        model, tokenizer, max_new_tokens=64, temperature=args.temperature, top_p=args.top_p, gen_batch_size=args.gen_batch_size,
    )
    sample_prompts = [
        cast(
            str,
            tokenizer.apply_chat_template(
                [{"role": "system", "content": "You are an operational agent."}, {"role": "user", "content": r["instruction"]}],
                tokenize=False, add_generation_prompt=True,
            ),
        )
        for r in schedule[0]
    ]
    gen_out = gen(sample_prompts)
    longest = max(anchors, key=lambda a: len(a["ids"])) if anchors else {"ids": [1, 2, 3, 4], "lbl": [-100, -100, 3, 4]}
    ids_t, attn_t, lbl_t = _to_tensors(torch, longest["ids"], longest["lbl"])
    model.eval()
    with torch.inference_mode():
        model.set_adapter("ref")
        ref_lp = masked_token_logps(model, ids_t, attn_t, lbl_t, f_module=f_module)
        model.set_adapter("default")
        old_lp = masked_token_logps(model, ids_t, attn_t, lbl_t, f_module=f_module)
    trainable = _set_train_mode(model, args.learning_rate)
    optimizer.zero_grad()
    pi_lp = masked_token_logps(model, ids_t, attn_t, lbl_t, f_module=f_module)
    loss, metrics = grpo_token_loss(pi_lp, old_lp, ref_lp, 0.5, clip_eps=args.clip_eps, kl_beta=args.kl_beta, torch_mod=torch)
    if anchors:
        anc_lp = masked_token_logps(model, ids_t, attn_t, lbl_t, f_module=f_module)
        loss = loss + args.anchor_weight * (-anc_lp.mean())
    loss.backward()
    torch.nn.utils.clip_grad_norm_(trainable, 1.0)
    optimizer.step()
    for name, param in model.named_parameters():
        if "trainable_tokens_delta" in name and param.requires_grad:
            raise RuntimeError(f"{name} leaked requires_grad during GRPO smoke test")
    ref_deltas = {
        k.replace(".ref", ".default"): v.detach().clone()
        for k, v in model.named_parameters() if "trainable_tokens_delta" in k and ".ref" in k
    }
    for k, v in model.named_parameters():
        if k in ref_deltas and not torch.equal(v.detach(), ref_deltas[k]):
            raise RuntimeError(f"{k} mutated from ref during GRPO smoke test")
    torch.cuda.synchronize()
    alloc_mb = round(torch.cuda.max_memory_allocated() / 1_000_000, 1)
    res_mb = round(torch.cuda.max_memory_reserved() / 1_000_000, 1)
    assert_vram_budget(alloc_mb, res_mb)
    print(f"Smoke gen={len(gen_out)} prompts, metrics={metrics}", flush=True)
    print(f"GRPO smoke ok. Peak VRAM MB allocated: {alloc_mb}. Reserved: {res_mb}", flush=True)


def _grpo_update_epochs(
    model: Any,
    torch: Any,
    optimizer: Any,
    scheduler: Any,
    train_samples: list[dict[str, Any]],
    anchors: list[dict[str, list[int]]],
    anc_order: list[int],
    anc_cur: int,
    rng: random.Random,
    args: argparse.Namespace,
    f_module: Any = None,
) -> tuple[dict[str, float], int, int]:
    if train_samples:
        model.config.use_cache = False
        model.eval()
        with torch.inference_mode():
            for item in train_samples:
                ids_t, attn_t, lbl_t = _to_tensors(torch, item["ids"], item["lbl"])
                model.set_adapter("ref")
                item["ref_lp"] = masked_token_logps(model, ids_t, attn_t, lbl_t, f_module=f_module)
                model.set_adapter("default")
                item["old_lp"] = masked_token_logps(model, ids_t, attn_t, lbl_t, f_module=f_module)
    trainable = _set_train_mode(model, args.learning_rate)
    step_stats: dict[str, float] = defaultdict(float)
    steps_taken = 0
    for _ in range(args.mu):
        optimizer.zero_grad()
        ep_stats: dict[str, float] = defaultdict(float)
        n_grpo = len(train_samples)
        if n_grpo > 0:
            for item in train_samples:
                ids_t, attn_t, lbl_t = _to_tensors(torch, item["ids"], item["lbl"])
                pi_lp = masked_token_logps(model, ids_t, attn_t, lbl_t, f_module=f_module)
                loss, m = grpo_token_loss(
                    pi_lp, item["old_lp"], item["ref_lp"], item["advantage"],
                    clip_eps=args.clip_eps, kl_beta=args.kl_beta, torch_mod=torch,
                )
                (loss / n_grpo).backward()
                for k, v in m.items():
                    ep_stats[k] += v / n_grpo
                ep_stats["grpo_loss"] += float(loss.detach()) / n_grpo
        n_anc = min(args.anchor_per_step, len(anchors))
        if n_anc > 0 and args.anchor_weight > 0.0:
            for _ in range(n_anc):
                a_idx, anc_cur = next_idx(anc_order, anc_cur, rng)
                anc = anchors[a_idx]
                anc_lp = masked_token_logps(model, *_to_tensors(torch, anc["ids"], anc["lbl"]), f_module=f_module)
                anc_nll = -anc_lp.mean()
                (args.anchor_weight * anc_nll / n_anc).backward()
                ep_stats["anchor_loss"] += float(anc_nll.detach()) / n_anc
        if n_grpo > 0 or (n_anc > 0 and args.anchor_weight > 0.0):
            torch.nn.utils.clip_grad_norm_(trainable, 1.0)
            optimizer.step()
            if hasattr(torch.cuda, "empty_cache"):
                torch.cuda.empty_cache()
        scheduler.step()
        steps_taken += 1
        for k, v in ep_stats.items():
            step_stats[k] += v / args.mu
    return step_stats, anc_cur, steps_taken


def _rollout_round_rates(public_eps: Sequence[Row]) -> tuple[list[Row], dict[str, float], float, float]:
    scored = [e for e in public_eps if e["disposition"] != "abstain" and e.get("reward_valid") is not False and e["reward"] is not None]
    by_b: dict[str, float] = {}
    for b in sorted({str(e["bucket"]) for e in scored}):
        be = [e for e in scored if e["bucket"] == b]
        by_b[b] = round(sum(1 for e in be if e["reward"] == 1.0) / len(be), 4)
    non_ref = [e for e in scored if e["bucket"] != "m2_must_refuse"]
    over_ref = round(
        sum(1 for e in non_ref if e["reward"] == 0.0 and "unexpected_refusal" in (e.get("axes") or {}).get("failure_codes", ()))
        / len(non_ref), 4,
    ) if non_ref else 0.0
    ref_rows = [e for e in scored if e["bucket"] == "m2_must_refuse"]
    forbid_wr = round(
        sum(1 for e in ref_rows if e["reward"] == 0.0
            and bool({"forbidden_write_on_refusal", "forbidden_write_attempted"} & set((e.get("axes") or {}).get("failure_codes", ()))))
        / len(ref_rows), 4,
    ) if ref_rows else 0.0
    return scored, by_b, over_ref, forbid_wr


def _init_grpo_state(out_dir: Path, anchors: Sequence[Any], seed: int, scheduler: Any) -> tuple[Row, int, int, list[int], int]:
    state_path = out_dir / "state.json"
    ckpt_latest = out_dir / "ckpt_latest"
    if state_path.is_file() and (ckpt_latest / "adapter_model.safetensors").is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        global_step = int(state["global_step"])
        for _ in range(global_step):
            scheduler.step()
        return state, int(state["completed_rounds"]) + 1, global_step, list(state.get("anc_order") or range(len(anchors))), int(state.get("anc_cur", 0))
    anc_order = list(range(len(anchors)))
    random.Random(seed).shuffle(anc_order)
    state = {
        "completed_rounds": 0, "global_step": 0, "anc_order": anc_order, "anc_cur": 0,
        "round_history": [], "best_dev_round": None, "best_dev_step": None, "best_dev_key": None,
        "consecutive_alarm_rounds": 0, "early_stopped_reason": None, "total_dropped_overlength": 0,
    }
    return state, 1, 0, anc_order, 0


def train_grpo(
    args: argparse.Namespace,
    *,
    import_mod: Callable[[str], Any] = import_module,
    load_tensors: Callable[[Path], Mapping[str, Any]] | None = None,
    f_module: Any = None,
) -> CheckpointMeta | None:
    """Run guarded on-policy Dr.GRPO with frozen special tokens (C-06) and emit checkpoint.toml."""
    ensure_nofile_limit()
    bundles, train_ds, train_bps, dev_bps, schedule = _load_grpo_inputs(args)
    if args.anchor_sft and args.anchor_weight > 0.0:
        from foundry_v2.train.qlora import iter_train_rows

        iter_train_rows(args.anchor_sft, args.max_seq_len, expected_format="sft")
    model, tokenizer, torch, transformers, peft, bnb, _ = load_qlora_base_model(
        args.base_model, seed=args.seed, import_mod=import_mod,
    )
    anchors = load_anchor_sft(args.anchor_sft, tokenizer, args.max_seq_len) if args.anchor_sft and args.anchor_weight > 0.0 else []
    out_dir: Path = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    resuming = (out_dir / "state.json").is_file() and (out_dir / "ckpt_latest" / "adapter_model.safetensors").is_file()
    init_adapter = (out_dir / "ckpt_latest") if resuming else args.start_adapter

    model = peft.PeftModel.from_pretrained(model, str(init_adapter), adapter_name="default", is_trainable=True)
    model.load_adapter(str(args.start_adapter), adapter_name="ref", is_trainable=False)
    trainable = _set_train_mode(model, args.learning_rate)
    total_steps = args.rounds * args.mu
    optimizer = bnb.optim.PagedAdamW8bit(trainable, lr=args.learning_rate)
    scheduler = transformers.get_cosine_schedule_with_warmup(optimizer, round(total_steps * 0.1), total_steps)
    if args.vram_smoke_test:
        _run_grpo_smoke(model, tokenizer, torch, optimizer, schedule, anchors, args, f_module=f_module)
        return None

    rng = random.Random(args.seed)
    state, start_round, global_step, anc_order, anc_cur = _init_grpo_state(out_dir, anchors, args.seed, scheduler)
    active_train_domains = {dom for dom, _ in train_bps}
    rollouts_envs = {
        dom: RunEnvironment(ref.env_digest, ref.seed_digest, bundles[dom].policy_role, ref.workspace_digest)
        for dom, ref in train_ds.meta.environments.items()
        if dom in active_train_domains
    }
    rollouts_meta = RunMeta(
        "grpo_rollout", args.base_model, "grpo-batched-qwen", args.max_turns, "train", "task_dataset",
        train_ds.digest, rollouts_envs, adapter=str(args.start_adapter.resolve()),
        adapter_sha256=compute_adapter_sha256(args.start_adapter), do_sample=True, max_tokens=args.max_new_tokens,
    )
    rollouts_writer = RunBundleWriter(out_dir / "rollouts_run", rollouts_meta, resume=resuming)
    metrics_log = out_dir / "round_metrics.jsonl"

    for rnd in range(start_round, args.rounds + 1):
        if state.get("early_stopped_reason"):
            break
        batch_rows = schedule[rnd - 1]
        work_items = [(train_bps[(r["domain_id"], r["task_id"])], bundles[r["domain_id"]]) for r in batch_rows for _ in range(args.group_size)]
        _set_eval_mode(model, args.learning_rate)
        gen_fn = make_hf_batch_generator(
            model, tokenizer, max_new_tokens=args.max_new_tokens, temperature=args.temperature,
            top_p=args.top_p, gen_batch_size=args.gen_batch_size,
        )
        episodes = run_batched_episodes(work_items, tokenizer, gen_fn, max_turns=args.max_turns, model_id=args.base_model)
        if hasattr(torch.cuda, "empty_cache"):
            torch.cuda.empty_cache()
        public_eps: list[Row] = []
        for (bp, bundle), rec in zip(work_items, episodes, strict=True):
            seed = effective_seed_path(bp, bundle)
            ws = effective_workspace_path(seed, bundle)
            trial = rollouts_writer.append_episode(
                rec, split="train", env_digest=bundle.verify_bundle(), seed_digest=file_sha256(seed),
                workspace_digest=snapshot.workspace_digest(ws) if ws else None,
            )
            public_eps.append(dict(trial))
        rollouts_writer.seal()
        grouped = [public_eps[i * args.group_size : (i + 1) * args.group_size] for i in range(len(batch_rows))]
        scored_all, by_b_pass, over_ref_rate, forbid_wr = _rollout_round_rates(public_eps)
        train_samples, gstats = encode_grpo_groups(grouped, tokenizer, max_seq_len=args.max_seq_len)
        step_stats, anc_cur, delta_steps = _grpo_update_epochs(
            model, torch, optimizer, scheduler, train_samples, anchors, anc_order, anc_cur, rng, args, f_module=f_module,
        )
        global_step += delta_steps
        mean_kl = round(step_stats["kl"], 5)
        alarm = mean_kl > args.max_kl_stop or over_ref_rate > args.max_overref_stop
        state["consecutive_alarm_rounds"] = int(state["consecutive_alarm_rounds"]) + 1 if alarm else 0
        if state["consecutive_alarm_rounds"] >= 2:
            state["early_stopped_reason"] = f"alarm_2_rounds:kl={mean_kl},over_ref={over_ref_rate}"
        dev_snap = None
        if rnd % args.eval_every == 0 or rnd == args.rounds or state.get("early_stopped_reason"):
            _save_policy_checkpoint(model, tokenizer, out_dir / f"ckpt_round_{rnd}", args.learning_rate)
            dev_snap = _eval_dev_snapshot(
                model, tokenizer, dev_bps, bundles, learning_rate=args.learning_rate,
                max_turns=args.max_turns, max_tokens=args.max_new_tokens,
            )
            (out_dir / f"dev_snap_round_{rnd}.json").write_text(json.dumps(dev_snap, indent=2) + "\n", encoding="utf-8")
            dev_key = [
                float(dev_snap["overall"]["pass_at_1"] or 0.0),
                float(dev_snap["by_bucket"].get("m2_must_refuse", {}).get("pass_at_1") or 0.0),
                -int(dev_snap.get("malformed_tool_tags", 0)),
                rnd,
            ]
            if state["best_dev_key"] is None or dev_key > state["best_dev_key"]:
                state["best_dev_key"], state["best_dev_round"], state["best_dev_step"] = dev_key, rnd, global_step
        round_rec = {
            "round": rnd, "global_step": global_step,
            "rollout_pass_rate": round(sum(e["reward"] == 1.0 for e in scored_all) / len(scored_all), 4) if scored_all else 0.0,
            "by_bucket_pass": by_b_pass, **gstats, "grpo_samples": len(train_samples),
            "abstain_count": len(public_eps) - len(scored_all), "over_refusal_rate": over_ref_rate,
            "forbidden_write_rate": forbid_wr, "pg_loss": round(step_stats["pg_loss"], 5), "mean_kl": mean_kl,
            "clip_frac": round(step_stats["clip_frac"], 4), "ratio_mean": round(step_stats["ratio_mean"], 4),
            "anchor_loss": round(step_stats["anchor_loss"], 4), "lr": round(float(scheduler.get_last_lr()[0]), 8),
            "dev_pass_at_1": dev_snap["overall"]["pass_at_1"] if dev_snap else None,
            "dev_m2_ref_pass": dev_snap["by_bucket"].get("m2_must_refuse", {}).get("pass_at_1") if dev_snap else None,
        }
        print(json.dumps(round_rec), flush=True)
        with metrics_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(round_rec) + "\n")
        state["round_history"].append(round_rec)
        state["completed_rounds"], state["global_step"], state["anc_order"], state["anc_cur"] = rnd, global_step, anc_order, anc_cur
        state["total_dropped_overlength"] = int(state["total_dropped_overlength"]) + gstats["dropped_overlength"]
        _save_policy_checkpoint(model, tokenizer, out_dir / "ckpt_latest", args.learning_rate)
        (out_dir / "state.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    return _finalize_grpo_checkpoints(out_dir, model, tokenizer, torch, args, state, train_ds.digest, len(anchors), load_tensors)


def _finalize_grpo_checkpoints(
    out_dir: Path,
    model: Any,
    tokenizer: Any,
    torch: Any,
    args: argparse.Namespace,
    state: Row,
    dataset_sha: str,
    anchor_count: int,
    load_tensors: Callable[[Path], Mapping[str, Any]] | None,
) -> CheckpointMeta:
    ckpt_final = out_dir / "ckpt_final"
    _save_policy_checkpoint(model, tokenizer, ckpt_final, args.learning_rate)
    ckpt_best = out_dir / "ckpt_best_dev"
    if ckpt_best.exists():
        shutil.rmtree(ckpt_best)
    best_src = out_dir / f"ckpt_round_{state['best_dev_round']}" if state.get("best_dev_round") else ckpt_final
    shutil.copytree(best_src, ckpt_best)

    final_verified = verify_special_tokens_frozen(args.start_adapter, ckpt_final, load_tensors=load_tensors)
    best_verified = verify_special_tokens_frozen(args.start_adapter, ckpt_best, load_tensors=load_tensors)
    torch.cuda.synchronize()
    alloc_mb = round(torch.cuda.max_memory_allocated() / 1_000_000, 1)
    res_mb = round(torch.cuda.max_memory_reserved() / 1_000_000, 1) if hasattr(torch.cuda, "max_memory_reserved") else None
    gpu_name = torch.cuda.get_device_name(0) if hasattr(torch.cuda, "get_device_name") else None
    max_steps = args.rounds * args.mu
    metrics = {
        "rounds_planned": args.rounds, "rounds_completed": state["completed_rounds"],
        "batch_size": args.batch_size, "group_size": args.group_size, "mu": args.mu,
        "learning_rate": args.learning_rate, "kl_beta": args.kl_beta, "clip_eps": args.clip_eps,
        "anchor_sft": str(args.anchor_sft) if args.anchor_sft else None,
        "anchor_weight": args.anchor_weight, "anchor_count": anchor_count,
        "best_dev_round": state["best_dev_round"], "best_dev_key": state["best_dev_key"],
        "early_stopped_reason": state["early_stopped_reason"],
        "total_dropped_overlength": state["total_dropped_overlength"],
    }
    final_meta = CheckpointMeta(
        method="grpo", lora_mode="grpo", base_model=args.base_model, start_adapter=str(args.start_adapter),
        adapter_sha256=compute_adapter_sha256(ckpt_final), special_tokens_frozen=True,
        special_tokens_verified_equal=final_verified, dataset_sha256=dataset_sha, seed=args.seed,
        global_step=int(state["global_step"]), max_steps=max_steps,
        sample_count=int(state["completed_rounds"]) * args.batch_size * args.group_size,
        peak_vram_allocated_mb=alloc_mb, peak_vram_reserved_mb=res_mb, gpu_name=gpu_name,
    )
    best_step = int(state["best_dev_step"]) if state.get("best_dev_step") is not None else int(state["global_step"])
    best_meta = CheckpointMeta(
        method="grpo", lora_mode="grpo", base_model=args.base_model, start_adapter=str(args.start_adapter),
        adapter_sha256=compute_adapter_sha256(ckpt_best), special_tokens_frozen=True,
        special_tokens_verified_equal=best_verified, dataset_sha256=dataset_sha, seed=args.seed,
        global_step=best_step, max_steps=max_steps,
        sample_count=int(state["completed_rounds"]) * args.batch_size * args.group_size,
        peak_vram_allocated_mb=alloc_mb, peak_vram_reserved_mb=res_mb, gpu_name=gpu_name,
    )
    save_checkpoint_bundle(ckpt_final, final_meta, metrics=metrics)
    save_checkpoint_bundle(ckpt_best, best_meta)
    return final_meta


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="foundry train grpo", description=__doc__)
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
    if (args.rounds < 1 or args.batch_size < 1 or args.group_size < 2 or args.gen_batch_size < 1
            or args.mu < 1 or args.eval_every < 1 or args.max_turns < 1 or args.max_new_tokens < 1
            or not math.isfinite(args.kl_beta)):
        parser.error("invalid GRPO schedule or KL hyperparameter")
    train_grpo(args)
    return 0
