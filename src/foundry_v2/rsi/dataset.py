"""Verified transcripts, Qwen chat rendering, and family-preserving SFT and DPO exports."""

import json
import random
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, cast

from foundry_v2.rsi.diagnose import TWIN_PAIRS, Row, TaskKey, TaskManifest, check_domains, require_task, task_index
from foundry_v2.runner import chat_tools
from foundry_v2.types import canonical_json_bytes

QWEN_MODEL = "Qwen/Qwen2.5-Coder-3B-Instruct"
type SFTGroup = list[Row]

def episode_to_chat_messages(episode: Row) -> list[Row]:
    context = canonical_json_bytes(episode["reset_observation"]).decode()
    messages = [{"role": "system", "content": episode["system_prompt"]},
                {"role": "user", "content": f"{episode['instruction']}\n\nInitial context: {context}"}]
    for index, turn in enumerate(episode["turns"], 1):
        if calls := turn["calls"]:
            messages.append({"role": "assistant", "content": turn["raw_text"] or "", "tool_calls": [
                {"id": c["call_id"], "type": "function", "function": {"name": c["tool_name"],
                 "arguments": c.get("raw_arguments") or json.dumps(c["arguments"], ensure_ascii=False)}} for c in calls]})
            if index != episode.get("policy", {}).get("max_turns"):
                messages.extend({"role": "tool", "tool_call_id": c["call_id"],
                                "content": canonical_json_bytes(c["observation"]).decode()} for c in calls)
    if episode["final_text"] is not None:
        messages.append({"role": "assistant", "content": episode["final_text"]})
    return messages

def prepare_chat_messages(messages: list[Row]) -> list[Row]:
    """Convert wire-format arguments to objects for the Qwen chat template."""
    return [msg | {"tool_calls": [
        call | {"function": call["function"] | {"arguments": json.loads(call["function"]["arguments"])}}
        for call in msg["tool_calls"]]} if "tool_calls" in msg else msg for msg in messages]

def encode_chat(messages: list[Row], tools: list[Row], tokenizer: Any) -> tuple[list[int], list[int]]:
    """Tokenize one full chat and supervise only assistant content, calls, and turn ends."""
    messages = prepare_chat_messages(messages)
    def encode(end: int, generation: bool = False) -> list[int]:
        return cast(list[int], tokenizer.apply_chat_template(messages[:end], tools=tools or None,
                                  tokenize=True, add_generation_prompt=generation, return_dict=False))
    ids = encode(len(messages))
    labels = [-100] * len(ids)
    for i, message in enumerate(messages):
        if message["role"] == "assistant":
            prefix_ids, after_ids = encode(i, True), encode(i + 1)
            # The header newline can merge with a leading newline in assistant content.
            start = next((j for j, (a, b) in enumerate(zip(prefix_ids, after_ids, strict=False)) if a != b),
                         len(prefix_ids))
            eos = tokenizer.eos_token_id
            end = len(after_ids) - (after_ids[-1:] != [eos])
            if start < len(prefix_ids) - 1 or end <= start or after_ids[end - 1] != eos or ids[:end] != after_ids[:end]:
                raise ValueError("chat template does not preserve assistant boundaries")
            labels[start:end] = ids[start:end]
    return ids, labels

def _estimate(text: str) -> int:
    return max(len(text.split()), (len(text.encode()) + 3) // 4)

def _lengths(messages: list[Row], tools: list[Row], counter: Any) -> tuple[int, int]:
    if hasattr(counter, "apply_chat_template"):
        ids, labels = encode_chat(messages, tools, counter)
        return len(ids), sum(label != -100 for label in labels)
    count: Callable[[str], int] = counter or _estimate
    blocks = []
    for msg in messages:
        body = msg["content"] + (json.dumps(msg["tool_calls"], ensure_ascii=False) if "tool_calls" in msg else "")
        blocks.append((f"<|im_start|>{msg['role']}\n", body + "<|im_end|>\n"))
    rendered = "".join(header + body for header, body in blocks) + json.dumps(tools, ensure_ascii=False)
    return count(rendered), sum(count(body) for msg, (_, body) in zip(messages, blocks, strict=True)
                                if msg["role"] == "assistant")

def prepare_sft(episodes: Iterable[Row], tasks_by_id: TaskManifest, *, allowed_domains: Iterable[str],
                allowed_split: str = "train", max_seq_tokens: int = 4096,
                token_counter: Any = None) -> tuple[list[SFTGroup], int]:
    allowed, tasks = tuple(allowed_domains), task_index(tasks_by_id)
    check_domains((), allowed)
    if allowed_split != "train" or not 0 < max_seq_tokens <= 8192:
        raise ValueError("SFT requires the train split and a positive context limit of at most 8192")
    families: dict[TaskKey, SFTGroup] = defaultdict(list)
    seen: set[TaskKey] = set()
    for episode in episodes:
        key, task = require_task(episode, tasks, allowed, allowed_split)
        if (episode["disposition"] != "verified_success" or episode["reward"] != 1.0
                or episode["tool_parse_errors"] != 0 or key in seen):
            raise ValueError(f"{key} requires a unique, verified success with no tool parse errors for SFT")
        seen.add(key)
        messages, tools = episode_to_chat_messages(episode), chat_tools(episode.get("tool_specs", ()))
        total, loss = _lengths(messages, tools, token_counter)
        family = task.get("scenario_family", key[1])
        families[key[0], family].append(dict(domain_id=key[0], task_id=key[1], scenario_family=family, split=allowed_split,
            bucket=task["bucket"], mechanism_tag=task.get("mechanism_tag", task["bucket"]),
            messages=messages, tools=tools, total_tokens=total, assistant_loss_tokens=loss))
    # V4 publishes complete families, including singleton recovery and refusal scenarios.
    v4_sizes = Counter((domain, task.get("scenario_family", task_id)) for (domain, task_id), task in tasks.items()
                       if task.get("style_register") == "v4-discovery")
    eligible, dropped = [], 0
    for key, group in families.items():
        if any(row["total_tokens"] > max_seq_tokens for row in group):
            dropped += len(group)
            continue
        tags = {row["mechanism_tag"] for row in group}
        if (len(group) == v4_sizes[key] if key in v4_sizes else
                all(len(tags.intersection(twin)) != 1 for twin in TWIN_PAIRS)):
            eligible.append(group)
    return eligible, dropped

def loss_tokens(rows: Iterable[Row]) -> int:
    return sum(row["assistant_loss_tokens"] for row in rows)

def _nearest(groups: list[SFTGroup], target: int) -> list[SFTGroup]:
    """Use a bitset of reachable token sums to keep each family atomic."""
    weights = [loss_tokens(group) for group in groups]
    if target <= 0:
        return []
    if target >= sum(weights):
        return groups
    reachable = [1]
    for weight in weights:
        reachable.append(reachable[-1] | (reachable[-1] << weight))
    lo = (reachable[-1] & ((1 << (target + 1)) - 1)).bit_length() - 1
    above = reachable[-1] >> target
    hi = target + (above & -above).bit_length() - 1
    left = min((lo, hi), key=lambda n: (abs(target - n), n))
    selected = []
    for i in reversed(range(len(groups))):
        if not (reachable[i] >> left) & 1:
            selected.append(groups[i])
            left -= weights[i]
    return selected[::-1]

def select_sft_groups(groups: list[SFTGroup], target: int, rng_seed: int, *, tolerance: float = 0.02) -> list[SFTGroup]:
    strata: dict[tuple[str, str], list[SFTGroup]] = defaultdict(list)
    ordered = sorted(groups, key=lambda g: (g[0]["domain_id"], g[0]["scenario_family"]))
    random.Random(rng_seed).shuffle(ordered)
    for group in ordered:
        strata[group[0]["domain_id"], group[0]["bucket"]].append(group)
    total = loss_tokens(row for group in groups for row in group)
    if not total or target >= total:
        return ordered
    chosen = [group for stratum in strata.values()
              for group in _nearest(stratum, round(target * loss_tokens(r for g in stratum for r in g) / total))]
    if abs(loss_tokens(r for g in chosen for r in g) - target) > tolerance * target:
        return _nearest(ordered, target)
    return chosen

def _write_jsonl(out_path: Path, rows: Iterable[Row]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")

def write_sft(groups: list[SFTGroup], out_path: Path, replay: set[str], dropped: int) -> Row:
    rows = [row for group in groups for row in group]
    replay_count = sum(row["task_id"] in replay for row in rows)
    _write_jsonl(out_path, rows)
    return dict(count=len(rows), total_tokens=sum(r["total_tokens"] for r in rows), assistant_loss_tokens=loss_tokens(rows),
                dropped_overlength=dropped, dropped_abstain=0, replay_count=replay_count, fresh_count=len(rows) - replay_count)

def export_verified_sft(
    episodes: Iterable[Row], tasks_by_id: TaskManifest, *, out_path: Path, allowed_domains: Iterable[str],
    allowed_split: str = "train", max_seq_tokens: int = 4096, token_counter: Any = None,
    replay_task_ids: Iterable[str] = (), target_loss_tokens: int | None = None, rng_seed: int = 0,
) -> Row:
    """Export wire chats using a Hugging Face tokenizer or a callable that counts text tokens."""
    groups, dropped = prepare_sft(episodes, tasks_by_id, allowed_domains=allowed_domains,
                                  allowed_split=allowed_split, max_seq_tokens=max_seq_tokens, token_counter=token_counter)
    replay = set(replay_task_ids)
    if target_loss_tokens is not None:
        fixed: list[SFTGroup] = []
        fresh: list[SFTGroup] = []
        for group in groups:
            (fixed if any(row["task_id"] in replay for row in group) else fresh).append(group)
        replay.update(row["task_id"] for group in fixed for row in group)
        budget = target_loss_tokens - loss_tokens(row for group in fixed for row in group)
        groups = fixed + select_sft_groups(fresh, budget, rng_seed)
    return write_sft(groups, out_path, replay, dropped)

def export_contrastive_dpo(success_episodes: Iterable[Row], failure_episodes: Iterable[Row], tasks_by_id: TaskManifest,
                           *, out_path: Path, allowed_domains: Iterable[str]) -> Row:
    tasks, allowed = task_index(tasks_by_id), tuple(allowed_domains)
    check_domains((), allowed)
    def eligible(episodes: Iterable[Row], disposition: str, reward: float) -> Iterable[tuple[tuple[Any, ...], Row]]:
        for ep in episodes:
            key, task = require_task(ep, tasks, allowed, "train")
            if ep["disposition"] != disposition or ep["reward"] != reward or ep["tool_parse_errors"] != 0:
                continue
            reset, observation = task["reset_start"], ep["reset_observation"]
            expected = dict(reset_start=reset, fault_rules=task["fault_rules"])
            if "reset_observation" in task:
                expected["reset_observation"] = task["reset_observation"]
            if any(name in ep and json.dumps(ep[name], sort_keys=True) != json.dumps(value, sort_keys=True)
                   for name, value in expected.items()):
                continue
            if reset and "clock_utc" in reset and (not isinstance(observation, dict)
                    or observation.get("clock_utc") != reset["clock_utc"]):
                continue
            yield (*key, canonical_json_bytes(observation), ep["system_prompt"], ep["instruction"]), ep
    chosen = dict(eligible(success_episodes, "verified_success", 1.0))
    pairs = []
    for identity, ep in eligible(failure_episodes, "verified_failure", 0.0):
        if (success := chosen.get(identity)) is None or ep.get("tool_specs") != success.get("tool_specs"):
            continue
        good, bad = episode_to_chat_messages(success), episode_to_chat_messages(ep)
        pairs.append(dict(domain_id=identity[0], task_id=identity[1], prompt=good[:2],
                          chosen=good[2:], rejected=bad[2:], tools=chat_tools(ep.get("tool_specs", ()))))
    _write_jsonl(out_path, pairs)
    return {"count": len(pairs)}
