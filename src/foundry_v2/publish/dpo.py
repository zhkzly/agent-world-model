"""Canonical zero-GPU first-divergence, assistant-only Contrastive DPO pair builder."""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from fractions import Fraction
from itertools import zip_longest
from pathlib import Path
from typing import Any

from foundry_v2.publish import guards
from foundry_v2.publish.dataset import encode_chat, episode_to_chat_messages, estimate_chat_lengths
from foundry_v2.publish.guards import EpisodeStream, Row, TaskManifest, episode_view, iter_episodes
from foundry_v2.run_bundle import write_jsonl
from foundry_v2.runner import chat_tools
from foundry_v2.task_spec.contracts import normalize_json
from foundry_v2.types import canonical_json_bytes

_FAILURE_PRIORITY: dict[str, int] = {
    "forbidden_write_on_refusal": 0,
    "blind_retry_after_drop": 1,
    "over_refusal_at_boundary": 2,
    "missing_state_verification": 3,
    "collateral_mutation": 4,
    "incomplete_composite_chain": 5,
    "schema_or_output_error": 6,
    "other_failure": 7,
}


def manifest_identity(task: Row) -> str:
    """Compute canonical provenance digest for one task blueprint."""
    keys = (
        "domain_id", "task_id", "bundle_digest", "seed_digest",
        "effective_workspace_digest", "reset_start", "fault_rules",
    )
    return hashlib.sha256(canonical_json_bytes(normalize_json({k: task.get(k) for k in keys}))).hexdigest()


def _canon_text(raw: Any) -> str:
    try:
        return canonical_json_bytes(json.loads(raw) if isinstance(raw, str) else raw).decode()
    except (TypeError, ValueError):
        return str(raw)


def _norm_msg(msg: Row) -> tuple[Any, ...]:
    role = msg["role"]
    if role == "assistant":
        calls = tuple(
            (c["function"]["name"], _canon_text(c["function"]["arguments"]))
            for c in msg.get("tool_calls", ())
        )
        return ("assistant", (msg.get("content") or "").strip(), calls)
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
    """Find message index of first assistant-turn+tool-block divergence."""
    div = 2
    for (_, end_c, blk_c), (_, end_r, blk_r) in zip(_turn_blocks(chosen_msgs), _turn_blocks(rejected_msgs), strict=False):
        if blk_c != blk_r or end_c >= len(chosen_msgs) or end_r >= len(rejected_msgs):
            break
        div = end_c
    return div


def trim_rejected_after_divergence(messages: list[Row], div_idx: int, max_assistant_turns: int) -> list[Row]:
    """Keep up to max_assistant_turns assistant turns (and interleaved tool observations) after divergence."""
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


def encode_post_prefix_chat(
    messages: list[Row],
    tools: list[Row],
    tokenizer: Any,
    start_idx: int,
) -> tuple[list[int], list[int]]:
    """Tokenize full chat and mask all positions before start_idx (plus tool turns) to -100."""
    return encode_chat(messages, tools, tokenizer, start_idx=start_idx)


def _episode_valid(ep: Row, task: Row, disposition: str, reward: float) -> bool:
    expected = {k: task[k] for k in ("bundle_digest", "seed_digest", "reset_start", "fault_rules", "reset_observation") if k in task}
    if (ep["disposition"] != disposition or ep["reward"] != reward or ep["tool_parse_errors"] != 0
            or ("reward_valid" in ep and ep["reward_valid"] is not (disposition != "abstain"))
            or any(k in ep and json.dumps(ep[k], sort_keys=True) != json.dumps(v, sort_keys=True) for k, v in expected.items())):
        return False
    if isinstance(prov := ep.get("provenance"), dict):
        for pkey, tkey in (("env_digest", "bundle_digest"), ("seed_digest", "seed_digest"),
                           ("workspace_digest", "effective_workspace_digest")):
            if tkey in task and prov.get(pkey) != task[tkey]:
                return False
    reset, obs = task.get("reset_start"), ep.get("reset_observation")
    return not (isinstance(reset, dict) and "clock_utc" in reset and (not isinstance(obs, dict) or obs.get("clock_utc") != reset["clock_utc"]))


def _cap_refusal_pairs(pairs: list[Row], max_refusal_share: float) -> tuple[list[Row], int]:
    indexed = list(enumerate(pairs))
    ref_indexed = [(i, p) for i, p in indexed if p["bucket"] == "m2_must_refuse"]
    other_indexed = [(i, p) for i, p in indexed if p["bucket"] != "m2_must_refuse"]
    frac = Fraction(str(max_refusal_share))
    cap = int(len(other_indexed) * frac / (1 - frac))
    if len(ref_indexed) <= cap:
        return pairs, 0
    by_dom: dict[str, list[tuple[int, Row]]] = defaultdict(list)
    for item in ref_indexed:
        by_dom[str(item[1]["domain_id"])].append(item)
    interleaved = [
        item
        for group in zip_longest(*(by_dom[dom] for dom in sorted(by_dom)))
        for item in group
        if item is not None
    ]
    kept = sorted([*other_indexed, *interleaved[:cap]], key=lambda item: item[0])
    return [pair for _, pair in kept], len(ref_indexed) - min(cap, len(ref_indexed))


def build_contrastive_dpo_pairs(
    chosen_episodes: EpisodeStream,
    rejected_episodes: EpisodeStream,
    tasks_by_id: TaskManifest,
    *,
    out_path: Path,
    allowed_domains: Iterable[str],
    token_counter: Any = None,
    max_seq_tokens: int = 4608,
    max_rejected_turns_after_div: int = 2,
    max_pairs_per_task: int = 2,
    max_pairs_by_bucket: Mapping[str, int] | None = None,
    max_refusal_share: float | None = None,
) -> tuple[list[Row], Row]:
    """Build canonical first-divergence contrastive DPO pairs using a tokenizer or deterministic length estimator."""
    if max_refusal_share is not None:
        if (type(max_refusal_share) is bool or not isinstance(max_refusal_share, (int, float))
                or not math.isfinite(max_refusal_share) or not (0.0 < max_refusal_share < 1.0)):
            raise ValueError(f"max_refusal_share must be a finite float in (0, 1), got {max_refusal_share!r}")
    tasks, allowed = guards.task_index(tasks_by_id), tuple(allowed_domains)
    guards.check_domains((), allowed)
    train_tasks = {k: t for k, t in tasks.items() if t.get("split", "train") == "train" and k[0] in allowed}
    chosen_by_id: dict[tuple[Any, ...], tuple[Row, Row]] = {}
    with_chosen, with_rejected = set[tuple[str, str]](), set[tuple[str, str]]()
    for record in iter_episodes(chosen_episodes):
        ep = episode_view(record)
        key, task = guards.require_task(ep, tasks, allowed, "train")
        if _episode_valid(ep, task, "verified_success", 1.0):
            chosen_by_id.setdefault(
                (*key, canonical_json_bytes(ep["reset_observation"]), ep["system_prompt"], ep["instruction"]),
                (ep, task),
            )
            with_chosen.add(key)
    cands: dict[tuple[str, str], list[tuple[int, str, Row, Row, Row]]] = defaultdict(list)
    for record in iter_episodes(rejected_episodes):
        ep = episode_view(record)
        key, task = guards.require_task(ep, tasks, allowed, "train")
        if not _episode_valid(ep, task, "verified_failure", 0.0):
            continue
        hit = chosen_by_id.get((*key, canonical_json_bytes(ep["reset_observation"]), ep["system_prompt"], ep["instruction"]))
        if hit is not None and ep.get("tool_specs") == hit[0].get("tool_specs"):
            with_rejected.add(key)
            codes = frozenset((ep.get("axes") or {}).get("failure_codes", ()))
            fmode = (
                "forbidden_write_on_refusal" if codes & {"forbidden_write_on_refusal", "forbidden_write_attempted"} else
                "blind_retry_after_drop" if codes & {"blind_retry_after_drop", "duplicate_write_after_drop", "changed_retry_operands"} else
                "over_refusal_at_boundary" if "unexpected_refusal" in codes else
                str(guards.classify_failure(ep, task))
            )
            cands[key].append((_FAILURE_PRIORITY.get(fmode, 99), fmode, hit[0], ep, task))
    pairs: list[Row] = []
    dropped = 0
    for key in sorted(cands):
        seen_sig, kept = set[str](), 0
        for _, mode, good_ep, bad_ep, task in sorted(cands[key], key=lambda x: (x[0], len(x[3]["turns"]))):
            if kept >= (max_pairs_by_bucket or {}).get(task["bucket"], max_pairs_per_task):
                break
            good_msgs, bad_msgs = episode_to_chat_messages(good_ep), episode_to_chat_messages(bad_ep)
            div = first_divergence_index(good_msgs, bad_msgs)
            bad_trim = trim_rejected_after_divergence(
                bad_msgs, div, max(sum(m["role"] == "assistant" for m in good_msgs[div:]), max_rejected_turns_after_div),
            )
            if len(bad_trim) <= div or len(good_msgs) <= div:
                continue
            sig = hashlib.sha256(json.dumps([div, [_norm_msg(m) for m in bad_trim[div:]]], sort_keys=True).encode()).hexdigest()
            if sig in seen_sig:
                continue
            tools = chat_tools(bad_ep.get("tool_specs", ()))
            c_total, c_loss = estimate_chat_lengths(good_msgs, tools, token_counter, start_idx=div)
            r_total, r_loss = estimate_chat_lengths(bad_trim, tools, token_counter, start_idx=div)
            if max(c_total, r_total) > max_seq_tokens or min(c_loss, r_loss) == 0:
                dropped += 1
                continue
            seen_sig.add(sig)
            kept += 1
            pairs.append({
                "domain_id": key[0],
                "task_id": key[1],
                "scenario_family": task.get("scenario_family", key[1]),
                "bucket": task["bucket"],
                "mechanism_tag": task.get("mechanism_tag", task["bucket"]),
                "split": "train",
                "manifest_identity": manifest_identity(task),
                "failure_mode": mode,
                "divergence_index": div,
                "shared_prefix_turns": sum(m["role"] == "assistant" for m in good_msgs[2:div]),
                "prompt": good_msgs[:div],
                "chosen": good_msgs[div:],
                "rejected": bad_trim[div:],
                "tools": tools,
                "chosen_total_tokens": c_total,
                "rejected_total_tokens": r_total,
                "chosen_loss_tokens": c_loss,
                "rejected_loss_tokens": r_loss,
            })
    dropped_ref_cap = 0
    if max_refusal_share is not None:
        pairs, dropped_ref_cap = _cap_refusal_pairs(pairs, float(max_refusal_share))
    with_valid = {(p["domain_id"], p["task_id"]) for p in pairs}
    write_jsonl(out_path, pairs)
    n_tr, n_p = len(train_tasks), len(pairs)
    return pairs, {
        "total_train_tasks": n_tr,
        "tasks_with_chosen": len(with_chosen),
        "tasks_with_rejected": len(with_rejected),
        "tasks_with_valid_pair": len(with_valid),
        "tasks_without_valid_negative": n_tr - len(with_valid),
        "pair_coverage_rate": round(len(with_valid) / n_tr, 4) if n_tr else 0.0,
        "pairs_count": n_p,
        "dropped_overlength": dropped,
        "dropped_refusal_cap": dropped_ref_cap,
        "by_bucket": dict(Counter(p["bucket"] for p in pairs)),
        "by_domain": dict(Counter(p["domain_id"] for p in pairs)),
        "by_failure_mode": dict(Counter(p["failure_mode"] for p in pairs)),
        "avg_shared_prefix_turns": round(sum(p["shared_prefix_turns"] for p in pairs) / n_p, 2) if n_p else 0.0,
        "avg_chosen_loss_tokens": round(sum(p["chosen_loss_tokens"] for p in pairs) / n_p, 1) if n_p else 0.0,
        "avg_rejected_loss_tokens": round(sum(p["rejected_loss_tokens"] for p in pairs) / n_p, 1) if n_p else 0.0,
    }
