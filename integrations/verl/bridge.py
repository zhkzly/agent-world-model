"""Thin pure-Python veRL interaction & reward bridge wrapping FoundryVerlAdapter."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from foundry_v2.publish.guards import ensure_nofile_limit
from foundry_v2.publish.session import open_task_session_pool
from foundry_v2.publish.verl_adapter import FoundryVerlAdapter


def score_from_verdict(verdict: Mapping[str, Any]) -> float | None:
    """Extract float reward or None when reward_valid=False (C-07 abstain)."""
    if verdict.get("reward_valid") is not True or verdict.get("score") is None:
        return None
    return float(verdict["score"])


class FoundryVerlToolBridge:
    """Stateful multi-turn veRL rollout/reward entrypoint enforcing C-07 and C-08."""

    def __init__(
        self,
        taskset_dir: Path,
        bundle_paths: Sequence[Path],
        *,
        max_turns: int = 12,
        out_run_dir: Path | None = None,
        model_id: str = "verl",
    ) -> None:
        ensure_nofile_limit()
        self._pool = open_task_session_pool(
            taskset_dir, bundle_paths, purpose="train", split="train", max_turns=max_turns,
            model_id=model_id, driver_id="verl-bridge", out_run_dir=out_run_dir,
        )
        self.adapter = FoundryVerlAdapter(self._pool)

    def __enter__(self) -> FoundryVerlToolBridge:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def start_episode(self, instance_id: str, extra_info: Mapping[str, Any]) -> dict[str, Any]:
        """Initialize an isolated train episode from verl prompt metadata."""
        if extra_info.get("eval_only") is True or extra_info.get("split") != "train":
            raise ValueError("C-08 violation: veRL train bridge rejects eval_only or non-train rows")
        _, reset = self.adapter.create(
            instance_id,
            domain_id=str(extra_info["domain_id"]),
            task_id=str(extra_info["task_id"]),
            expected_taskset_digest=self._pool.taskset_digest,
        )
        return {
            "ok": reset.ok,
            "initial_messages": reset.initial_messages,
            "tools": reset.chat_tools,
            "defect_owner": reset.defect_owner,
            "defect_code": reset.defect_code,
        }

    def step_tool_turn(
        self, instance_id: str, tool_calls: Sequence[Mapping[str, Any]], *, assistant_text: str | None = None,
    ) -> dict[str, Any]:
        """Execute all tool calls of one assistant turn atomically."""
        res = self.adapter.execute_turn(instance_id, tool_calls, assistant_text=assistant_text)
        return {
            "turn_index": res.turn_index,
            "done": res.done,
            "tool_messages": res.tool_messages,
            "defect_owner": res.defect_owner,
            "defect_code": res.defect_code,
        }

    def finish_episode(
        self, instance_id: str, *, final_text: str | None = None, aborted_reason: str | None = None,
    ) -> dict[str, Any]:
        """Finalize episode, return C-07 verdict + score (None on abstain), and release temp workspace."""
        try:
            verdict = self.adapter.calc_reward(instance_id, final_text=final_text, aborted_reason=aborted_reason)
            return {**verdict, "reward": score_from_verdict(verdict)}
        finally:
            self.adapter.release(instance_id)

    def close(self) -> None:
        self.adapter.close()
