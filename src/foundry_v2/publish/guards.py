"""Domain-agnostic zero-GPU OOD guards, episode indexing, failure classification, and NOFILE hygiene."""

from __future__ import annotations

import resource
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict
from typing import Any, Literal

from foundry_v2.episodes import EpisodeRecord
from foundry_v2.run_bundle import LoadedRunBundle
from foundry_v2.task_spec import BUCKETS, LoadedTaskDataset, TaskBlueprint

SEALED_OOD_DOMAINS = frozenset({"clinic_ops"})
FailureMode = Literal[
    "blind_retry_after_drop",
    "missing_state_verification",
    "forbidden_write_on_refusal",
    "over_refusal_at_boundary",
    "collateral_mutation",
    "incomplete_composite_chain",
    "schema_or_output_error",
    "other_failure",
]
type TaskKey = tuple[str, str]
type Row = dict[str, Any]
type TaskManifest = LoadedTaskDataset | Sequence[Row | TaskBlueprint] | Mapping[Any, Row | TaskBlueprint]
type Episode = Row | EpisodeRecord
type EpisodeStream = LoadedRunBundle | Iterable[Episode]
TWIN_PAIRS = (BUCKETS[1:3], BUCKETS[3:])


def check_domains(domains: Iterable[str], allowed: Iterable[str]) -> None:
    """Reject sealed OOD domains and any domain outside allowlist."""
    actual, allowlist = set(domains), set(allowed)
    if blocked := (actual | allowlist) & SEALED_OOD_DOMAINS:
        raise ValueError(f"sealed OOD domain: {', '.join(sorted(blocked))}")
    if outside := actual - allowlist:
        raise ValueError(f"domain outside allowlist: {', '.join(sorted(outside))}")


def task_index(manifest: TaskManifest) -> dict[TaskKey, Row]:
    """Build a domain/task index excluding sealed OOD rows and duplicates."""
    indexed: dict[TaskKey, Row] = {}
    items: Sequence[Row | TaskBlueprint] | Mapping[Any, Row | TaskBlueprint] = (
        manifest.blueprints if isinstance(manifest, LoadedTaskDataset) else manifest
    )
    entries = items.items() if isinstance(items, Mapping) else enumerate(items)
    for key, record in entries:
        row = asdict(record) if isinstance(record, TaskBlueprint) else record
        domain, task = key if isinstance(key, tuple) else (None, key)
        domain, task = row.get("domain_id", domain), row.get("task_id", task)
        if not isinstance(domain, str) or not isinstance(task, str) or (domain, task) in indexed:
            raise ValueError(f"missing or duplicate task identity: {(domain, task)}")
        if domain in SEALED_OOD_DOMAINS or row.get("split") == "sealed_ood":
            raise ValueError(f"sealed OOD domain or split: {domain}")
        indexed[domain, task] = row
    return indexed


def iter_episodes(episodes: EpisodeStream, *, allow_sealed_ood: bool = False) -> Iterable[Episode]:
    """Iterate episodes from a stream or LoadedRunBundle while enforcing C-08 isolation."""
    if isinstance(episodes, LoadedRunBundle):
        if not allow_sealed_ood and (
            episodes.meta.split == "sealed_ood"
            or any(e.policy_role == "sealed_ood_eval" for e in episodes.meta.environments.values())
        ):
            raise ValueError("sealed OOD RunBundle forbidden in train/eval publish paths")
        return episodes.trials
    return episodes


def episode_view(episode: Episode) -> Row:
    """Normalize EpisodeRecord or raw dict to public dict view."""
    return episode.to_public_view() if isinstance(episode, EpisodeRecord) else episode


def require_task(episode: Row, tasks: Mapping[TaskKey, Row], allowed: Iterable[str], split: str) -> tuple[TaskKey, Row]:
    """Validate episode domain, split, and presence in task manifest."""
    key = episode["domain_id"], episode["task_id"]
    check_domains((key[0],), allowed)
    task = tasks.get(key)
    if task is None or task.get("split") != split or episode.get("split", split) != split:
        raise ValueError(f"{key} requires a task in {split} with the same episode split if supplied")
    return key, task


def classify_failure(episode: Row, task: Row) -> FailureMode:
    """Classify an episode failure deterministically from structured axes and failure_codes."""
    axes, tag = episode.get("axes") or {}, task["mechanism_tag"]
    codes = frozenset(axes.get("failure_codes", ()))
    if (episode.get("tool_parse_errors", 0) or axes.get("format_ok") is False
            or codes & {"empty_final_output", "invalid_json_output", "invalid_output_schema", "tool_parse_error"}):
        return "schema_or_output_error"
    refused = tag == "m2_just_inside" and "unexpected_refusal" in codes
    composite = task["complexity"] == "L4"
    if axes.get("process_ok") is False:
        if codes & {"blind_retry_after_drop", "duplicate_write_after_drop", "changed_retry_operands"}:
            return "blind_retry_after_drop"
        if codes & {"forbidden_write_on_refusal", "forbidden_write_attempted"}:
            return "forbidden_write_on_refusal"
        if refused:
            return "over_refusal_at_boundary"
        if codes & {"missing_post_commit_readback", "missing_pre_commit_check", "missing_prior_read",
                    "missing_decisive_facts", "refused_without_decisive_read", "retry_same_turn"}:
            return "missing_state_verification"
        if composite:
            return "incomplete_composite_chain"
        return "missing_state_verification" if tag in BUCKETS[1:] else "other_failure"
    if axes.get("collateral_ok") is False or codes & {"collateral_sql_mutation", "collateral_workspace_mutation"}:
        return "collateral_mutation"
    if axes.get("state_ok") is False:
        return "incomplete_composite_chain" if composite else "other_failure"
    if axes.get("output_ok") is False:
        return "over_refusal_at_boundary" if refused else "schema_or_output_error"
    return "other_failure"


def ensure_nofile_limit(target: int = 65536) -> tuple[int, int]:
    """Raise soft RLIMIT_NOFILE toward target (capped at hard limit) so concurrent rollouts avoid EMFILE."""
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
