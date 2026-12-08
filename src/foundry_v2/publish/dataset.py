"""Verified transcripts, Qwen chat rendering, and family-preserving SFT export."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, cast

from foundry_v2.episodes import episode_to_messages
from foundry_v2.publish.guards import (
    TWIN_PAIRS,
    EpisodeStream,
    Row,
    TaskKey,
    TaskManifest,
    check_domains,
    episode_view,
    iter_episodes,
    require_task,
    task_index,
)
from foundry_v2.run_bundle import write_jsonl
from foundry_v2.runner import chat_tools

QWEN_MODEL = "Qwen/Qwen2.5-Coder-3B-Instruct"
MAX_SEQUENCE = 4096
type SFTGroup = list[Row]


def episode_to_chat_messages(episode: Row) -> list[Row]:
    """Convert an EpisodeRecord public dict into OpenAI wire messages."""
    return episode_to_messages(episode)


def prepare_chat_messages(messages: list[Row]) -> list[Row]:
    """Convert wire-format arguments to objects for the Qwen chat template."""
    return [msg | {"tool_calls": [
        call | {"function": call["function"] | {"arguments": json.loads(call["function"]["arguments"])}}
        for call in msg["tool_calls"]]} if "tool_calls" in msg else msg for msg in messages]


def encode_chat(
    messages: list[Row],
    tools: list[Row],
    tokenizer: Any,
    *,
    start_idx: int = 0,
) -> tuple[list[int], list[int]]:
    """Tokenize one full chat and supervise only assistant turns at index >= start_idx."""
    prepared = prepare_chat_messages(messages)

    def encode(end: int, generation: bool = False) -> list[int]:
        return cast(list[int], tokenizer.apply_chat_template(
            prepared[:end], tools=tools or None, tokenize=True,
            add_generation_prompt=generation, return_dict=False,
        ))

    ids = encode(len(prepared))
    labels = [-100] * len(ids)
    eos = tokenizer.eos_token_id
    for i, message in enumerate(prepared):
        if i >= start_idx and message["role"] == "assistant":
            prefix_ids, after_ids = encode(i, True), encode(i + 1)
            # The header newline can merge with a leading newline in assistant content.
            start = next((j for j, (a, b) in enumerate(zip(prefix_ids, after_ids, strict=False)) if a != b),
                         len(prefix_ids))
            end = len(after_ids) - (after_ids[-1:] != [eos])
            if start < len(prefix_ids) - 1 or end <= start or after_ids[end - 1] != eos or ids[:end] != after_ids[:end]:
                raise ValueError("chat template does not preserve assistant boundaries")
            labels[start:end] = ids[start:end]
    return ids, labels


def _estimate(text: str) -> int:
    return max(len(text.split()), (len(text.encode()) + 3) // 4)


def estimate_chat_lengths(
    messages: list[Row],
    tools: list[Row],
    counter: Any = None,
    *,
    start_idx: int = 0,
) -> tuple[int, int]:
    """Return (total_tokens, supervised_assistant_tokens) starting at message index start_idx."""
    if hasattr(counter, "apply_chat_template"):
        ids, labels = encode_chat(messages, tools, counter, start_idx=start_idx)
        return len(ids), sum(label != -100 for label in labels)
    count: Callable[[str], int] = counter or _estimate
    blocks = []
    for msg in messages:
        body = (msg.get("content") or "") + (
            json.dumps(msg["tool_calls"], ensure_ascii=False) if "tool_calls" in msg else ""
        )
        blocks.append((f"<|im_start|>{msg['role']}\n", body + "<|im_end|>\n"))
    rendered = "".join(header + body for header, body in blocks) + json.dumps(tools, ensure_ascii=False)
    loss = sum(
        count(body)
        for idx, (msg, (_, body)) in enumerate(zip(messages, blocks, strict=True))
        if idx >= start_idx and msg["role"] == "assistant"
    )
    return count(rendered), loss


def prepare_sft(
    episodes: EpisodeStream,
    tasks_by_id: TaskManifest,
    *,
    allowed_domains: Iterable[str],
    allowed_split: str = "train",
    max_seq_tokens: int = MAX_SEQUENCE,
    token_counter: Any = None,
) -> tuple[list[SFTGroup], int]:
    """Validate verified train trajectories and preserve complete scenario families."""
    allowed, tasks = tuple(allowed_domains), task_index(tasks_by_id)
    check_domains((), allowed)
    if allowed_split != "train" or not 0 < max_seq_tokens <= 8192:
        raise ValueError("SFT requires the train split and a positive context limit of at most 8192")
    families: dict[TaskKey, SFTGroup] = defaultdict(list)
    seen: set[TaskKey] = set()
    for record in iter_episodes(episodes):
        episode = episode_view(record)
        key, task = require_task(episode, tasks, allowed, allowed_split)
        if (episode["disposition"] != "verified_success" or episode["reward"] != 1.0
                or episode["tool_parse_errors"] != 0 or key in seen):
            raise ValueError(f"{key} requires a unique, verified success with no tool parse errors for SFT")
        seen.add(key)
        messages, tools = episode_to_chat_messages(episode), chat_tools(episode.get("tool_specs", ()))
        total, loss = estimate_chat_lengths(messages, tools, token_counter)
        family = task.get("scenario_family", key[1])
        families[key[0], family].append(dict(
            domain_id=key[0], task_id=key[1], scenario_family=family, split=allowed_split,
            bucket=task["bucket"], mechanism_tag=task.get("mechanism_tag", task["bucket"]),
            messages=messages, tools=tools, total_tokens=total, assistant_loss_tokens=loss,
        ))
    # V4 publishes complete families, including singleton recovery and refusal scenarios.
    v4_sizes = Counter(
        (domain, task.get("scenario_family", task_id))
        for (domain, task_id), task in tasks.items()
        if task.get("style_register") == "v4-discovery"
    )
    eligible, dropped = [], 0
    for key in sorted(families):
        group = sorted(families[key], key=lambda row: row["task_id"])
        if any(row["total_tokens"] > max_seq_tokens for row in group):
            dropped += len(group)
            continue
        tags = {row["mechanism_tag"] for row in group}
        if (len(group) == v4_sizes[key] if key in v4_sizes else
                all(len(tags.intersection(twin)) != 1 for twin in TWIN_PAIRS)):
            eligible.append(group)
    return eligible, dropped


def write_sft(groups: list[SFTGroup], out_path: Path, dropped: int) -> Row:
    """Write flat SFT rows JSONL and return aggregate token statistics."""
    rows = [row for group in groups for row in group]
    write_jsonl(out_path, rows)
    return dict(
        count=len(rows),
        total_tokens=sum(r["total_tokens"] for r in rows),
        assistant_loss_tokens=sum(r["assistant_loss_tokens"] for r in rows),
        dropped_overlength=dropped,
        dropped_abstain=0,
    )


def export_verified_sft(
    episodes: EpisodeStream,
    tasks_by_id: TaskManifest,
    *,
    out_path: Path,
    allowed_domains: Iterable[str],
    allowed_split: str = "train",
    max_seq_tokens: int = MAX_SEQUENCE,
    token_counter: Any = None,
) -> Row:
    """Export wire chats using a Hugging Face tokenizer or deterministic length estimator."""
    groups, dropped = prepare_sft(
        episodes, tasks_by_id, allowed_domains=allowed_domains,
        allowed_split=allowed_split, max_seq_tokens=max_seq_tokens, token_counter=token_counter,
    )
    return write_sft(groups, out_path, dropped)
