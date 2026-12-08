"""Build a synthesis deficit from allowlisted evaluation evidence or a prescription."""

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from math import isclose, sqrt
from typing import Any, Literal, cast, get_args

from foundry_v2.episodes import EpisodeRecord
from foundry_v2.run_bundle import LoadedRunBundle
from foundry_v2.task_spec import BUCKETS, LoadedTaskDataset, MechanismTag, TaskBlueprint

SEALED_OOD_DOMAINS = frozenset({"clinic_ops"})
FailureMode = Literal["blind_retry_after_drop", "missing_state_verification", "forbidden_write_on_refusal",
    "over_refusal_at_boundary", "collateral_mutation", "incomplete_composite_chain", "schema_or_output_error", "other_failure"]
type TaskKey = tuple[str, str]
type Row = dict[str, Any]
type TaskManifest = LoadedTaskDataset | Sequence[Row | TaskBlueprint] | Mapping[Any, Row | TaskBlueprint]
type Episode = Row | EpisodeRecord
type EpisodeStream = LoadedRunBundle | Iterable[Episode]
TWIN_PAIRS = (BUCKETS[1:3], BUCKETS[3:])
NORMAL_TAGS = ("l1_direct", "l2_chain", "l4_composite")
REPLAY_MIX = (0.6, 0.2, 0.2)

@dataclass(frozen=True, slots=True)
class DeficitSpec:
    source: Literal["auto_eval", "human_prescription"]
    allowed_domains: tuple[str, ...]
    failure_counts: dict[FailureMode, int] = field(default_factory=dict)
    mechanism_scores: dict[str, float] = field(default_factory=dict)
    target_mechanisms: tuple[MechanismTag, ...] = ()
    target_policies: tuple[str, ...] = ()
    target_write_tools: tuple[str, ...] = ()
    quotas_by_bucket: dict[str, int] = field(default_factory=dict)
    steering_directives: tuple[str, ...] = ()
    replay_mix: tuple[float, float, float] = REPLAY_MIX
    quota_total: int = 0
    abstain_rate: float = 0.0
    notes: tuple[str, ...] = ()
    schema_version: Literal["deficit-spec/1"] = "deficit-spec/1"
    bd_feature_weights: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        check_domains(self.allowed_domains, self.allowed_domains)
        if self.schema_version != "deficit-spec/1" or self.source not in ("auto_eval", "human_prescription"):
            raise ValueError("invalid deficit schema or source")
        if self.quota_total < 0 or len(self.replay_mix) != 3 or min(self.replay_mix) < 0 or not isclose(sum(self.replay_mix), 1):
            raise ValueError("invalid quota or replay mix")

    def to_dict(self) -> Row:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Row) -> "DeficitSpec":
        names = ("allowed_domains", "target_mechanisms", "target_policies", "target_write_tools",
                 "steering_directives", "replay_mix", "notes")
        return cls(**(raw | {name: tuple(raw[name]) for name in names if name in raw}))

def check_domains(domains: Iterable[str], allowed: Iterable[str]) -> None:
    actual, allowlist = set(domains), set(allowed)
    if blocked := (actual | allowlist) & SEALED_OOD_DOMAINS:
        raise ValueError(f"sealed OOD domain: {', '.join(sorted(blocked))}")
    if outside := actual - allowlist:
        raise ValueError(f"domain outside allowlist: {', '.join(sorted(outside))}")

def task_index(manifest: TaskManifest) -> dict[TaskKey, Row]:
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
    if isinstance(episodes, LoadedRunBundle):
        if not allow_sealed_ood and (
            episodes.meta.split == "sealed_ood"
            or any(e.policy_role == "sealed_ood_eval" for e in episodes.meta.environments.values())
        ):
            raise ValueError("sealed OOD RunBundle forbidden in RSI diagnosis/export")
        return episodes.trials
    return episodes

def episode_view(episode: Episode) -> Row:
    return episode.to_public_view() if isinstance(episode, EpisodeRecord) else episode

def require_task(episode: Row, tasks: Mapping[TaskKey, Row], allowed: Iterable[str], split: str) -> tuple[TaskKey, Row]:
    key = episode["domain_id"], episode["task_id"]
    check_domains((key[0],), allowed)
    task = tasks.get(key)
    if task is None or task.get("split") != split or episode.get("split", split) != split:
        raise ValueError(f"{key} requires a task in {split} with the same episode split if supplied")
    return key, task

def wilson_lower_bound(failures: int, trials: int, z: float = 1.96) -> float:
    if not 0 <= failures <= trials or z < 0:
        raise ValueError("invalid Wilson inputs")
    if not failures:
        return 0.0
    rate, scale = failures / trials, z * z / trials
    return (rate + scale / 2 - z * sqrt((rate * (1 - rate) + scale / 4) / trials)) / (1 + scale)

def coupled(tags: Iterable[str]) -> tuple[MechanismTag, ...]:
    ordered = dict.fromkeys(tags)
    if unknown := ordered.keys() - set(get_args(MechanismTag)):
        raise ValueError(f"unknown mechanisms: {sorted(unknown)}")
    for left, right in TWIN_PAIRS:
        if left in ordered or right in ordered:
            ordered.update(dict.fromkeys((left, right)))
    return cast(tuple[MechanismTag, ...], tuple(ordered))

def bucket_quotas(total: int, weights: Mapping[str, float] | None = None) -> dict[str, int]:
    groups = ((BUCKETS[0],), *TWIN_PAIRS)
    scores = [max((weights or {}).get(bucket, 0) for bucket in group) for group in groups]
    if not any(scores):
        scores = [1.0] * len(groups)
    sizes = list(map(len, groups))
    ideal = [total * score / sum(n * s for n, s in zip(sizes, scores, strict=True)) for score in scores]
    counts = list(map(int, ideal))
    remaining = total - sum(n * c for n, c in zip(sizes, counts, strict=True))
    while remaining > 0:
        i = max((i for i, n in enumerate(sizes) if n <= remaining), key=lambda i: (ideal[i] - counts[i], sizes[i]))
        counts[i] += 1
        remaining -= sizes[i]
    return {b: n for group, n in zip(groups, counts, strict=True) for b in group}

def classify_failure(episode: Row, task: Row) -> FailureMode:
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

def diagnose_episodes(episodes: EpisodeStream, task_manifest: TaskManifest, *, allowed_domains: Iterable[str],
                      quota_total: int, replay_mix: tuple[float, float, float] = REPLAY_MIX) -> DeficitSpec:
    allowed = tuple(dict.fromkeys(allowed_domains))
    tasks = task_index(task_manifest)
    scored, failed, counts = Counter[str](), Counter[str](), Counter[FailureMode]()
    buckets, policies, tools = {}, set[str](), set[str]()
    abstained = 0
    for record in iter_episodes(episodes):
        ep = episode_view(record)
        _, task = require_task(ep, tasks, allowed, "dev_holdout")
        tag = task["mechanism_tag"]
        buckets[tag] = task["bucket"]
        if ep["disposition"] == "abstain":
            abstained += 1
            continue
        scored[tag] += 1
        if ep["disposition"] == "verified_failure":
            failed[tag] += 1
            counts[classify_failure(ep, task)] += 1
            policies.update(task["policy_ids"])
            tools.update(task.get("process_spec", {}).get("write_tools", ()))
    scores = {tag: wilson_lower_bound(failed[tag], n) for tag, n in sorted(scored.items())}
    rates = {tag: n / scored[tag] for tag, n in failed.items()}
    basis = rates if not any(scores.values()) or max((scored[tag] for tag in failed), default=0) < 3 else scores
    ranked = sorted(failed, key=lambda tag: (-basis[tag], -rates[tag], tag))
    weights: dict[str, float] = {}
    for tag in ranked:
        bucket = buckets[tag]
        weights[bucket] = max(weights.get(bucket, 0), basis[tag])
    quotas = bucket_quotas(quota_total, weights)
    targets = coupled([*ranked, *(NORMAL_TAGS if ranked and not weights.get(BUCKETS[0]) and quotas[BUCKETS[0]] else ())])
    return DeficitSpec("auto_eval", allowed, dict(counts), scores, targets, tuple(sorted(policies)), tuple(sorted(tools)),
                       quotas, tuple(f"Exercise {mode.replace('_', ' ')}." for mode in sorted(counts)),
                       replay_mix, quota_total, abstained / max(1, abstained + scored.total()))

def parse_prescription(text: str, *, allowed_domains: tuple[str, ...], quota_total: int,
                       target_policies: tuple[str, ...] = (), target_write_tools: tuple[str, ...] = ()) -> DeficitSpec:
    if not (directive := text.strip()):
        raise ValueError("empty prescription")
    normalized = re.sub(r"[-_]+", " ", directive.casefold())
    aliases = {"l1_direct": r"l1|direct", "l2_chain": r"l2|lookup chain", "l4_composite": r"l4|composite",
               "m1_post_commit_drop": r"post commit|blind retry", "m1_pre_commit_drop": r"pre commit",
               "m2_must_refuse": r"boundary|must refuse", "m2_just_inside": r"just inside"}
    tags = coupled(tag for tag, alias in aliases.items()
                   if re.search(rf"\b(?:{alias}|{tag.replace('_', ' ')})\b", normalized))
    quotas = bucket_quotas(quota_total, {t if t in BUCKETS else BUCKETS[0]: 1.0 for t in tags})
    if tags and quotas[BUCKETS[0]] and not set(tags).intersection(NORMAL_TAGS):
        tags = coupled((*tags, *NORMAL_TAGS))
    return DeficitSpec("human_prescription", allowed_domains, target_mechanisms=tags,
                       target_policies=tuple(dict.fromkeys((*target_policies, *re.findall(r"\bPOL-[\w-]+", directive)))),
                       target_write_tools=target_write_tools, quotas_by_bucket=quotas,
                       steering_directives=(directive,), quota_total=quota_total)
