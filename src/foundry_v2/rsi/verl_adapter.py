"""Zero-dependency verl-compatible RL prompt exporter and pull-mode trainer adapter."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Literal, cast

from foundry_v2.episodes import DefectOwner
from foundry_v2.rsi.session import SessionPurpose, TaskSessionPool, open_task_session_pool
from foundry_v2.run_bundle import LoadedRunBundle, atomic_write_bytes, reject_symlink
from foundry_v2.runner import DriverCall, SessionReset, StepResult
from foundry_v2.types import JSONObject, canonical_json_bytes

VERL_PROMPT_SCHEMA_VERSION: Final = "foundry-verl-prompt/1"


def export_verl_prompts(
    taskset_dir: Path,
    bundle_paths: Sequence[Path],
    out_path: Path,
    *,
    split: Literal["train", "dev_holdout"] = "train",
    max_turns: int = 12,
) -> JSONObject:
    """Export zero-leak verl-compatible RL prompts using live EpisodeSession.reset() for exact parity."""
    if split not in ("train", "dev_holdout"):
        raise ValueError(f"export_verl_prompts accepts only 'train' or 'dev_holdout', got {split!r}")
    if max_turns < 1:
        raise ValueError("max_turns must be >= 1")
    reject_symlink(out_path, "out_path")

    purpose: SessionPurpose = "train" if split == "train" else "eval"
    rows: list[JSONObject] = []
    domains: set[str] = set()
    with open_task_session_pool(taskset_dir, bundle_paths, purpose=purpose, split=split, max_turns=max_turns) as pool:
        digest = pool.taskset_digest
        for pub in pool.public_tasks:
            inst_id = f"export-{pub.domain_id}-{pub.task_id}"
            try:
                info = pool.create(inst_id, domain_id=pub.domain_id, task_id=pub.task_id)
            finally:
                pool.release(inst_id)
            if not info.ok:
                raise ValueError(f"reset defect for {pub.domain_id}/{pub.task_id}: {info.defect_owner}:{info.defect_code}")
            eval_only = pub.split != "train"
            domains.add(pub.domain_id)
            rows.append(cast(JSONObject, {
                "schema_version": VERL_PROMPT_SCHEMA_VERSION,
                "data_source": f"foundry:{pub.domain_id}",
                "prompt": info.initial_messages,
                "tools": info.chat_tools,
                "ability": "stateful_tool_use",
                "reward_model": {
                    "style": "rule",
                    "ground_truth": {
                        "domain_id": pub.domain_id,
                        "task_id": pub.task_id,
                        "split": pub.split,
                        "taskset_digest": digest,
                        "eval_only": eval_only,
                    },
                },
                "extra_info": {
                    "domain_id": pub.domain_id,
                    "task_id": pub.task_id,
                    "split": pub.split,
                    "scenario_family": pub.scenario_family,
                    "complexity": pub.complexity,
                    "taskset_digest": digest,
                    "max_turns": max_turns,
                    "eval_only": eval_only,
                },
            }))

    payload = b"".join(canonical_json_bytes(row) + b"\n" for row in rows)
    atomic_write_bytes(out_path, payload)
    return cast(JSONObject, {
        "schema_version": VERL_PROMPT_SCHEMA_VERSION,
        "out_path": str(out_path),
        "split": split,
        "eval_only": split != "train",
        "taskset_digest": digest,
        "count": len(rows),
        "domains": sorted(domains),
    })


def _coerce_call(item: DriverCall | Mapping[str, Any]) -> DriverCall:
    if isinstance(item, DriverCall):
        return item
    if not isinstance(item, Mapping):
        raise ValueError("tool call must be a DriverCall or OpenAI tool-call dict")
    if "type" in item and item["type"] != "function":
        raise ValueError(f"unsupported tool call type: {item['type']!r}")
    call_id, fn = item.get("id"), item.get("function")
    if not isinstance(call_id, str) or not call_id or not isinstance(fn, Mapping):
        raise ValueError("OpenAI tool-call dict requires non-empty 'id' and 'function' mapping")
    name, arguments = fn.get("name"), fn.get("arguments")
    if not isinstance(name, str) or not name or not isinstance(arguments, (str, dict)):
        raise ValueError("OpenAI tool-call 'function' requires non-empty 'name' and str|dict 'arguments'")
    return DriverCall(call_id, name, cast(str | JSONObject, arguments))


class FoundryVerlAdapter:
    """Thin verl-compatible multi-turn tool & reward adapter over TaskSessionPool (0 verl/ray deps)."""

    def __init__(self, pool: TaskSessionPool) -> None:
        self.pool = pool

    def __enter__(self) -> FoundryVerlAdapter:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def create(
        self,
        instance_id: str,
        *,
        ground_truth: Mapping[str, Any] | None = None,
        domain_id: str | None = None,
        task_id: str | None = None,
        expected_taskset_digest: str | None = None,
    ) -> tuple[str, SessionReset]:
        if ground_truth is not None and (domain_id is not None or task_id is not None):
            raise ValueError("provide either ground_truth or explicit (domain_id, task_id), not both")
        if ground_truth is not None:
            if not isinstance(ground_truth, Mapping):
                raise ValueError("ground_truth must be a mapping")
            dom, tid = ground_truth.get("domain_id"), ground_truth.get("task_id")
            if not isinstance(dom, str) or not dom or not isinstance(tid, str) or not tid:
                raise ValueError("ground_truth requires non-empty string domain_id and task_id")
            if "eval_only" in ground_truth and ground_truth["eval_only"] is not None:
                if not isinstance(ground_truth["eval_only"], bool):
                    raise ValueError("ground_truth.eval_only must be a bool")
                if self.pool.purpose == "train" and ground_truth["eval_only"]:
                    raise ValueError("eval_only ground_truth is forbidden in a train session pool")
            if "split" in ground_truth and ground_truth["split"] is not None:
                gt_split = ground_truth["split"]
                if gt_split not in ("train", "dev_holdout", "sealed_ood"):
                    raise ValueError(f"invalid ground_truth.split: {gt_split!r}")
                if (self.pool.purpose == "train" and gt_split != "train") or (self.pool.split != "all" and gt_split != self.pool.split):
                    raise ValueError(f"ground_truth.split={gt_split!r} incompatible with pool split={self.pool.split!r}")
            gt_digest = ground_truth.get("taskset_digest")
            if gt_digest is not None:
                if not isinstance(gt_digest, str) or not gt_digest:
                    raise ValueError("ground_truth.taskset_digest must be a non-empty string")
                if expected_taskset_digest is not None and gt_digest != expected_taskset_digest:
                    raise ValueError("ground_truth.taskset_digest disagrees with expected_taskset_digest")
                digest: str | None = gt_digest
            else:
                digest = expected_taskset_digest
        else:
            if not isinstance(domain_id, str) or not domain_id or not isinstance(task_id, str) or not task_id:
                raise ValueError("create() requires ground_truth or non-empty (domain_id, task_id)")
            dom, tid, digest = domain_id, task_id, expected_taskset_digest
        info = self.pool.create(instance_id, domain_id=dom, task_id=tid, expected_taskset_digest=digest)
        return instance_id, info

    def execute_turn(
        self,
        instance_id: str,
        calls: Sequence[DriverCall | Mapping[str, Any]],
        *,
        assistant_text: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        metered: bool = True,
    ) -> StepResult:
        """Execute all tool calls of one assistant turn together, preserving retry_same_turn semantics."""
        coerced = tuple(_coerce_call(item) for item in calls)
        return self.pool.step(
            instance_id, coerced, assistant_text=assistant_text,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, metered=metered,
        )

    def execute_tool(
        self,
        instance_id: str,
        tool_name: str,
        arguments: str | JSONObject,
        *,
        call_id: str | None = None,
        assistant_text: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        metered: bool = True,
    ) -> tuple[str, float, JSONObject]:
        """Single-call-per-turn convenience ONLY; multi-call turns MUST call execute_turn()."""
        if not isinstance(tool_name, str) or not tool_name or not isinstance(arguments, (str, dict)):
            raise ValueError("execute_tool requires non-empty tool_name and str|dict arguments")
        cid = call_id if call_id else f"call_{self.pool.instance_turn_index(instance_id) + 1}_1"
        res = self.pool.step(
            instance_id, (DriverCall(cid, tool_name, arguments),),
            assistant_text=assistant_text, prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens, metered=metered,
        )
        obs_text = (
            str(res.tool_messages[0]["content"])
            if res.tool_messages else
            canonical_json_bytes({"ok": False, "defect_owner": res.defect_owner, "defect_code": res.defect_code}).decode()
        )
        return obs_text, 0.0, cast(JSONObject, {
            "turn_index": res.turn_index,
            "done": res.done,
            "defect_owner": res.defect_owner,
            "defect_code": res.defect_code,
        })

    def calc_reward(
        self,
        instance_id: str,
        final_text: str | None = None,
        *,
        aborted_reason: str | None = None,
        defect_owner: DefectOwner = "infrastructure",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        metered: bool = True,
    ) -> JSONObject:
        if final_text is not None and aborted_reason is not None:
            raise ValueError("calc_reward cannot receive both final_text and aborted_reason")
        if aborted_reason is not None:
            if not isinstance(aborted_reason, str) or not aborted_reason.strip():
                raise ValueError("aborted_reason must be a non-empty string")
            verdict = self.pool.abstain(
                instance_id, defect_owner, aborted_reason,
                prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, metered=metered,
            )
        else:
            verdict = self.pool.finish(
                instance_id, final_text, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, metered=metered,
            )
        return cast(JSONObject, {
            "score": verdict.reward,
            "reward_valid": verdict.reward_valid,
            "disposition": verdict.disposition,
            "domain_id": verdict.domain_id,
            "task_id": verdict.task_id,
            "split": verdict.split,
            "failure_codes": list(verdict.failure_codes),
            "axes": verdict.axes,
            "defect_owner": verdict.defect_owner,
            "defect_code": verdict.defect_code,
        })

    def release(self, instance_id: str) -> None:
        self.pool.release(instance_id)

    def seal_run(self) -> LoadedRunBundle | None:
        return self.pool.seal_run()

    def close(self) -> None:
        self.pool.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="foundry export verl-prompts", description="Export verl-compatible RL prompts.")
    for flag, kw in (("--taskset", {"type": Path, "required": True}), ("--bundle", {"type": Path, "action": "append", "required": True}),
                     ("--out", {"type": Path, "required": True}), ("--split", {"choices": ("train", "dev_holdout"), "default": "train"}),
                     ("--max-turns", {"type": int, "default": 12})):
        parser.add_argument(flag, **kw)
    args = parser.parse_args(argv)
    if args.max_turns < 1:
        parser.error("--max-turns must be >= 1")
    print(json.dumps(export_verl_prompts(args.taskset, args.bundle, args.out, split=args.split, max_turns=args.max_turns), sort_keys=True))
    return 0


__all__ = [
    "VERL_PROMPT_SCHEMA_VERSION",
    "FoundryVerlAdapter",
    "export_verl_prompts",
    "main",
]
