"""Pairwise evaluation statistics (McNemar exact p-value and clustered bootstrap CI)."""

from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from math import comb
from typing import Any

from foundry_v2.publish.guards import EpisodeStream, Row, TaskKey, episode_view, iter_episodes


def mcnemar_exact_pvalue(b: int, c: int) -> float:
    """Compute exact two-sided McNemar test p-value from discordant counts."""
    if min(b, c) < 0:
        raise ValueError("negative discordance count")
    n = b + c
    return min(1.0, 2 * sum(comb(n, k) for k in range(min(b, c) + 1)) / (1 << n))


def paired_bootstrap_ci(
    pairs: Sequence[tuple[str, float, float]],
    *,
    n_resamples: int = 2000,
    rng_seed: int = 0,
) -> tuple[float, float]:
    """Compute family-clustered 95% paired bootstrap confidence interval for score difference."""
    if not pairs or n_resamples < 1:
        raise ValueError("bootstrap requires at least one pair and one resample")
    families: dict[str, list[float]] = defaultdict(list)
    for family, a, b in pairs:
        families[family].append(a - b)
    groups = [(sum(families[key]), len(families[key])) for key in sorted(families)]
    rng = random.Random(rng_seed)
    estimates = []
    for _ in range(n_resamples):
        sums, counts = zip(*rng.choices(groups, k=len(groups)), strict=True)
        estimates.append(sum(sums) / sum(counts))
    estimates.sort()
    return estimates[round(0.025 * (n_resamples - 1))], estimates[round(0.975 * (n_resamples - 1))]


def compare_arms(
    arm_a_episodes: EpisodeStream,
    arm_b_episodes: EpisodeStream,
    *,
    family_by_task: Mapping[Any, str] | None = None,
    rng_seed: int = 0,
) -> Row:
    """Compare two RunBundles or episode sequences paired on `(domain_id, task_id)`."""
    def index(episodes: EpisodeStream) -> dict[TaskKey, Row]:
        rows: dict[TaskKey, Row] = {}
        for record in iter_episodes(episodes, allow_sealed_ood=True):
            episode = episode_view(record)
            key = (episode.get("domain_id", ""), episode["task_id"])
            if key in rows:
                raise ValueError(f"duplicate scheduled task: {key}")
            rows[key] = episode
        return rows

    def scores(rows: dict[TaskKey, Row]) -> dict[TaskKey, float]:
        return {key: float(ep["reward"]) for key, ep in rows.items() if ep["disposition"] != "abstain"}

    def summary(rows: dict[TaskKey, Row], values: dict[TaskKey, float]) -> Row:
        return dict(
            scheduled=len(rows),
            scored=len(values),
            abstained=len(rows) - len(values),
            pass_at_1=sum(values.values()) / len(values) if values else None,
        )

    arm_a, arm_b = index(arm_a_episodes), index(arm_b_episodes)
    a_scores, b_scores = scores(arm_a), scores(arm_b)
    common, scheduled = sorted(a_scores.keys() & b_scores.keys()), len(arm_a.keys() | arm_b.keys())
    families = family_by_task or {}
    pairs = [(str((key[0], families.get(key, families.get(key[1], key[1])))), a_scores[key], b_scores[key])
             for key in common]
    b = sum(a == 1 and b == 0 for _, a, b in pairs)
    c = sum(a == 0 and b == 1 for _, a, b in pairs)
    net = sum(a_scores.values()) - sum(b_scores.values())
    bounds = [(net - scheduled + len(b_scores)) / scheduled, (net + scheduled - len(a_scores)) / scheduled] if scheduled else [None, None]
    return dict(
        arm_a=summary(arm_a, a_scores),
        arm_b=summary(arm_b, b_scores),
        paired_scored=len(common),
        paired_delta=(b - c) / len(common) if common else None,
        abstain_bounds=bounds,
        discordant=dict(b=b, c=c),
        mcnemar_pvalue=mcnemar_exact_pvalue(b, c) if common else None,
        family_clustering="unclustered_task_id" if family_by_task is None else "scenario_family",
        bootstrap_ci=paired_bootstrap_ci(pairs, rng_seed=rng_seed) if common else None,
    )
