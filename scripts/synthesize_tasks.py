#!/usr/bin/env python3
"""Synthesize, independently screen, and persist tasks from qualified M1 bundles."""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from itertools import batched, chain
from pathlib import Path
from threading import Lock
from time import perf_counter
from typing import Any, cast, get_args

from openai import APIError

from foundry_v2.env_gen.backend import DEFAULT_MODEL, CodeGenBackend, OpenAIJSONBackend
from foundry_v2.env_gen.loader import LoadedEnvironment, load_generated_env
from foundry_v2.episodes import EpisodeRecord, TurnCall
from foundry_v2.runner import DriverDecision, OpenAIChatDriver, PolicyDriver
from foundry_v2.snapshot import SnapshotError
from foundry_v2.task_gen.blueprint import (
    BUCKETS,
    MechanismTag,
    Signature,
    SynthesisRequest,
    TaskBlueprint,
    bundle_digest,
    digest,
)
from foundry_v2.task_gen.diversity import signature_fits, split_tasks
from foundry_v2.task_gen.proposer import (
    TWIN_KINDS,
    GroundedRecipe,
    GroundingError,
    ScenarioRecipe,
    audit_spec_compliance,
    ground_recipe,
    pack_world_context,
    propose_recipes,
)
from foundry_v2.task_gen.screen import DriverFactory, ScreenResult, check_static, screen_task
from foundry_v2.task_gen.synthesizer import SynthesisUsage, clarify_instruction
from foundry_v2.types import EnvironmentContractError, EnvironmentRuntimeError


class TeacherMeter:
    def __init__(self, remaining: Callable[[], int], usage: Counter[str]) -> None:
        self.remaining, self.usage = remaining, usage
        self.reserved = 0
        self.lock = Lock()

    def reserve(self, overhead: int, maximum: int, *, token_floor: int = 0) -> int:
        with self.lock:
            ceiling = min(maximum, self.remaining() - token_floor - self.reserved - overhead)
            if ceiling >= 1:
                self.reserved += overhead + ceiling
            return ceiling

    def release(self, reserved: int, decision: DriverDecision | None) -> None:
        with self.lock:
            self.reserved -= reserved
            if decision is not None:
                self.usage.update(prompt=decision.prompt_tokens, completion=decision.completion_tokens)


class BudgetTeacher(OpenAIChatDriver):
    def __init__(self, meter: TeacherMeter, **options: Any) -> None:
        super().__init__(max_turns=8, temperature=0.0, **options)
        self._client = self._client.with_options(max_retries=0)
        self.meter = meter
        self.token_floor = 0

    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
        pending = [asdict(call) for call in prior_results]
        overhead = len(json.dumps((self._messages, self._tools, pending), ensure_ascii=False).encode()) + 256
        previous = self._max_tokens
        ceiling = self.meter.reserve(overhead, previous, token_floor=self.token_floor)
        if ceiling < 1:
            return DriverDecision(defect_owner="provider", defect_code="teacher_token_budget")
        decision = None
        try:
            self._max_tokens = ceiling
            decision = super().next_decision(prior_results)
            return decision
        finally:
            self._max_tokens = previous
            self.meter.release(ceiling + overhead, decision)


def targeted(task: TaskBlueprint, request: SynthesisRequest, domain_policies: frozenset[str] = frozenset(),
             domain_tools: frozenset[str] = frozenset()) -> bool:
    policies = set(task.policy_ids)
    if task.mechanism_tag in ("m2_must_refuse", "m2_just_inside"):
        policies = {task.signature_4d[3]}
    req_policies = set(request.target_policies) & domain_policies if domain_policies else set(request.target_policies)
    req_tools = set(request.target_write_tools) & domain_tools if domain_tools else set(request.target_write_tools)
    return request.mode == "random" or (
        (not req_policies or bool(req_policies & policies))
        and (not req_tools or bool(req_tools & set(task.process_spec.write_tools)))
        and (not request.target_mechanisms or task.mechanism_tag in request.target_mechanisms)
    )


def clarification_needed(result: ScreenResult, write_tools: frozenset[str]) -> bool:
    episode = result.episode
    return bool(episode and result.rejection and result.rejection.startswith("teacher:verified_failure:")
                and not any(call.tool_name in write_tools for turn in episode.turns for call in turn.calls)
                and re.search(r"\b(?:please clarify|could you clarify|which (?:one|record|item)|is ambiguous|multiple matches)\b",
                              episode.final_text or "", re.I))



def synthesize(
    request: SynthesisRequest, out: Path, *, backend: CodeGenBackend, driver_factory: DriverFactory,
    quota_per_domain: int, auditor_backend: CodeGenBackend | None = None,
    stats: SynthesisUsage | None = None, metered_teacher: Counter[str] | None = None,
    workers: int = 1, progress: bool = False,
) -> dict[str, Any]:
    """Run the same funnel for production providers and offline fixtures."""
    started = perf_counter()
    stats = stats if stats is not None else SynthesisUsage()
    auditor = auditor_backend if auditor_backend is not None else backend
    bundles = {domain: load_generated_env(Path(location)) for domain, location in request.domain_bundles.items()}
    seeds = {domain: Path(request.seed_overrides[domain]).resolve() if domain in request.seed_overrides else bundle.seed_db
             for domain, bundle in bundles.items()}
    for domain, bundle in bundles.items():
        if bundle.spec_pack.domain_id != domain:
            raise ValueError(f"{bundle.bundle_dir} declares domain {bundle.spec_pack.domain_id}, expected {domain}")
    bundle_hashes = {domain: bundle_digest(bundle) for domain, bundle in bundles.items()}
    seed_hashes = {domain: digest(seed) for domain, seed in seeds.items()}
    counts: Counter[Signature] = Counter()
    by_bucket: Counter[str] = Counter()
    by_domain: Counter[str] = Counter()
    grounded_buckets: Counter[str] = Counter()
    grounded_domains: Counter[str] = Counter()
    unobservable: dict[str, set[str]] = defaultdict(set)
    mismatches: dict[str, list[str]] = defaultdict(list)
    teacher_usage = metered_teacher if metered_teacher is not None else Counter(prompt=0, completion=0)
    excluded_ids, excluded_entities = set(request.exclude_task_ids), set(request.exclude_entities)
    excluded_signatures = set(request.exclude_4d_signatures)
    seen: set[str] = set()
    tasks: list[TaskBlueprint] = []
    episodes: list[EpisodeRecord] = []
    unmetered = False
    domain_token_floor = 0

    def remaining() -> int:
        return request.max_llm_tokens - stats.total_tokens - sum(teacher_usage.values())

    def remaining_in_domain() -> int:
        return max(0, remaining() - domain_token_floor) if domain_token_floor else remaining()

    def remaining_quotas_by_bucket() -> dict[str, int]:
        return {bucket: max(0, quota - by_bucket[bucket]) for bucket, quota in request.quotas_by_bucket.items()}

    def proposal_feedback(tried_scenarios: list[dict[str, object]]) -> dict[str, object]:
        admitted_entities = (entity for task in reversed(tasks) for entity in task.primary_entities)
        entities = dict.fromkeys(chain(request.exclude_entities, admitted_entities))
        return {
            "remaining_quotas_by_bucket": remaining_quotas_by_bucket(),
            "already_tried_scenarios": tried_scenarios[-40:],
            "excluded_entities": list(entities)[:80],
        }

    def budgeted_teacher() -> PolicyDriver:
        driver = driver_factory()
        if isinstance(driver, BudgetTeacher):
            driver.token_floor = domain_token_floor
        return driver

    def room(group: list[TaskBlueprint]) -> bool:
        sizes = Counter(task.bucket for task in group)
        return (by_domain[group[0].domain_id] + len(group) <= quota_per_domain
                and all(by_bucket[b] + n <= request.quotas_by_bucket.get(b, request.max_candidates)
                        for b, n in sizes.items()) and signature_fits(group, counts))

    def prepare(bundle: LoadedEnvironment, seed: Path, recipe: ScenarioRecipe) -> tuple[list[GroundedRecipe], bool]:
        """Return grounded cases and whether they pass static screening."""
        cases: list[GroundedRecipe] = []
        try:
            cases = ground_recipe(bundle, recipe, seed_override=seed)
            for case in cases:
                if reason := check_static(case.blueprint, bundle, seed):
                    raise GroundingError(f"static:{reason}")
            return cases, True
        except (EnvironmentRuntimeError, EnvironmentContractError, SnapshotError, OSError, sqlite3.Error,
                KeyError, ValueError, TypeError) as exc:
            if isinstance(exc, GroundingError) and exc.unobservable_policy:
                unobservable[bundle.spec_pack.domain_id].add(exc.unobservable_policy)
            stats.rejected[f"ground:{exc}"] += 2 if recipe["kind"] in TWIN_KINDS else 1
            return cases, False

    def review(batch: list[tuple[ScenarioRecipe, list[GroundedRecipe]]]) -> list[tuple[ScenarioRecipe, list[GroundedRecipe]]]:
        if not batch:
            return []
        verdicts = audit_spec_compliance([case for _, group in batch for case in group], auditor, stats,
                                         remaining=remaining_in_domain())
        admitted = []
        for recipe, group in batch:
            failures = 0
            for case in group:
                task = case.blueprint
                verdict, reason = verdicts[task.task_id]
                if verdict == "pass":
                    continue
                failures += 1
                if verdict == "mismatch":
                    mismatches[task.domain_id].append(f"{task.task_id}: {reason}")
                    stats.rejected["env_spec_mismatch"] += 1
                else:
                    stats.rejected[f"spec_audit_reject:{verdict}:{reason}"] += 1
            if failures:
                if failures < len(group):
                    stats.rejected["scenario_twin_failed"] += len(group) - failures
            else:
                admitted.append((recipe, group))
        return admitted

    def teach(bundle: LoadedEnvironment, group: list[TaskBlueprint]) -> list[ScreenResult]:
        nonlocal unmetered
        reports = []
        for task in group:
            if remaining_in_domain() <= 0:
                reports.append(ScreenResult("teacher:token_budget"))
                break
            report = screen_task(task, bundle, budgeted_teacher if domain_token_floor else driver_factory)
            reports.append(report)
            if report.episode is not None:
                if report.episode.unmetered:
                    unmetered = True
                if metered_teacher is None:
                    teacher_usage.update(prompt=sum(t.prompt_tokens for t in report.episode.turns),
                                         completion=sum(t.completion_tokens for t in report.episode.turns))
            if report.rejection or report.episode is None:
                break
        return reports

    def retry_clarified(bundle: LoadedEnvironment, seed: Path, recipe: ScenarioRecipe,
                        group: list[TaskBlueprint], reports: list[ScreenResult]) -> tuple[list[TaskBlueprint], list[ScreenResult]]:
        last = reports[-1]
        if not last.episode or not clarification_needed(last, bundle.write_tools):
            return group, reports
        stats.rejected["clarification:ambiguity_trigger"] += 1
        instruction = last.episode.instruction
        new = clarify_instruction(backend, stats, instruction, last.episode.final_text or "",
                                  remaining=remaining_in_domain())
        if new is None:
            return group, reports
        revised = recipe.copy()
        if revised["instruction"] == instruction:
            revised["instruction"] = new
        if revised.get("outside", {}).get("instruction") == instruction:
            revised["outside"] = {**recipe["outside"], "instruction": new}
        cases, passed_static = prepare(bundle, seed, revised)
        expected = [replace(task, instruction=new) if task.instruction == instruction else task for task in group]
        if not passed_static or [case.blueprint for case in cases] != expected:
            stats.rejected["clarification:changed_verifier"] += 1
            return group, reports
        if review([(revised, cases)]) and remaining_in_domain() > 0:
            return expected, teach(bundle, expected)
        return group, reports

    rng = random.Random(request.rng_seed)
    active = workers if metered_teacher is not None else 1
    with ThreadPoolExecutor(max_workers=active) as pool:
        for i, (domain, bundle) in enumerate(bundles.items()):
            tokens_left = remaining()
            if quota_per_domain <= 0 or stats.candidates >= request.max_candidates or tokens_left <= 0:
                break
            seed = seeds[domain]
            domains_left = len(bundles) - i
            domain_token_floor = tokens_left - tokens_left // domains_left
            limit = stats.candidates + (request.max_candidates - stats.candidates) // domains_left
            context = pack_world_context(bundle, seed)
            context["quota_per_domain"] = quota_per_domain
            tried_scenarios: list[dict[str, object]] = []
            context.update(proposal_feedback(tried_scenarios))
            proposal_batches = propose_recipes(
                context, request, backend, stats, remaining=remaining_in_domain, candidate_limit=limit,
            )
            try:
                for drafts in proposal_batches:
                    batch = []
                    summaries_by_family: dict[str, dict[str, object]] = {}
                    for recipe in drafts:
                        cases, passed_static = prepare(bundle, seed, recipe)
                        if not cases:
                            continue
                        summary: dict[str, object] = {
                            "kind": recipe["kind"],
                            "write_tools": [call["tool_name"] for call in recipe["target_calls"]],
                            "target_table": recipe["target_entity"]["table"],
                            "target_where": recipe["target_entity"]["where"],
                            "status": "rejected",
                        }
                        tried_scenarios.append(summary)
                        if not passed_static:
                            continue
                        group = [case.blueprint for case in cases]
                        grounded_buckets.update(task.bucket for task in group)
                        grounded_domains[domain] += len(group)
                        family = group[0].scenario_family
                        reason = None
                        if family in seen:
                            reason = "duplicate_family"
                        elif not any(targeted(task, request,
                                              frozenset(p.policy_id for p in bundle.spec_pack.policies),
                                              bundle.write_tools) for task in group):
                            reason = "target_filter"
                        elif any(task.task_id in excluded_ids or excluded_entities.intersection(task.primary_entities)
                                 or task.signature_4d in excluded_signatures for task in group):
                            reason = "excluded"
                        elif not room(group):
                            reason = "quota_or_signature_cap"
                        if reason:
                            stats.rejected[reason] += len(group)
                        else:
                            seen.add(family)
                            batch.append((recipe, cases))
                            summaries_by_family[family] = summary
                    batch = review(batch)
                    rng.shuffle(batch)
                    for chunk in batched(batch, active):
                        scheduled = []
                        for recipe, cases in chunk:
                            group = [case.blueprint for case in cases]
                            if not room(group) or remaining_in_domain() <= 0:
                                stats.rejected["quota_signature_or_token_budget"] += len(group)
                                continue
                            scheduled.append((recipe, group, pool.submit(teach, bundle, group)))
                        # Settle metered calls before spending the remaining budget on clarification.
                        completed = [(recipe, group, future.result()) for recipe, group, future in scheduled]
                        for recipe, group, reports in completed:
                            group, reports = retry_clarified(bundle, seed, recipe, group, reports)
                            witnesses = [r.episode for r in reports if not r.rejection and r.episode is not None]
                            if len(witnesses) != len(group):
                                stats.rejected[reports[-1].rejection or "teacher:missing_episode"] += 1
                                if len(group) > 1:
                                    stats.rejected["scenario_twin_failed"] += len(group) - 1
                            elif room(group) and remaining() >= domain_token_floor:
                                tasks.extend(group)
                                episodes.extend(witnesses)
                                by_domain.update(task.domain_id for task in group)
                                by_bucket.update(task.bucket for task in group)
                                counts.update(task.signature_4d for task in group)
                                summaries_by_family[group[0].scenario_family]["status"] = "admitted"
                            else:
                                stats.rejected["quota_signature_or_token_budget"] += len(group)
                    if progress:
                        print(f"{domain} proposed {stats.proposed}, grounded {grounded_domains[domain]}, "
                              f"admitted {by_domain[domain]}, used {request.max_llm_tokens - remaining()} tokens",
                              file=sys.stderr, flush=True)
                    context["admitted_by_bucket"] = dict(by_bucket)
                    context["admitted_in_domain"] = by_domain[domain]
                    context.update(proposal_feedback(tried_scenarios))
                    if by_domain[domain] >= quota_per_domain or remaining_in_domain() <= 0:
                        break
            except APIError as exc:
                unmetered = True
                stats.rejected[f"provider:{type(exc).__name__}"] += 1

    tasks = split_tasks(tasks, rng_seed=request.rng_seed, dev_ratio=request.dev_ratio)
    manifest = {
        "request": asdict(request), "bundle_digests": bundle_hashes, "seed_digests": seed_hashes,
        "grounded_candidates_by_bucket": grounded_buckets, "grounded_candidates_by_domain": grounded_domains,
        "realized_by_bucket": {bucket: by_bucket[bucket] for bucket in BUCKETS},
        "realized_by_domain": dict(by_domain), "realized_by_tier": Counter(task.complexity for task in tasks),
        "realized_by_split": Counter(task.split for task in tasks),
        "unique_4d_signatures": len(counts), "synthesis_candidates": stats.candidates,
        "proposal_drafts": stats.drafts, "proposed_candidates": stats.proposed,
        "shortfalls": {
            "by_bucket": remaining_quotas_by_bucket(),
            "by_domain": {d: quota_per_domain - by_domain[d] for d in bundles},
        },
        "rejection_reasons": dict(stats.rejected),
        "unobservable_policies": {domain: sorted(unobservable[domain]) for domain in bundles},
        "env_spec_mismatches": {domain: mismatches[domain] for domain in bundles},
        "unmetered": unmetered or stats.unmetered,
        "llm_tokens": {"proposal": stats.proposal.tokens(), "spec_audit": stats.audit.tokens(),
                       "clarification": stats.clarification.tokens(),
                       "teacher": {**teacher_usage, "total": sum(teacher_usage.values())},
                       "total": request.max_llm_tokens - remaining()},
        "sft_eligible": sum(episode.max_tokens_seen <= 4096 for episode in episodes),
        "latency_s": perf_counter() - started,
    }
    write_synthesis(out, tasks, episodes, manifest)
    return manifest


def _json_default(value: Any) -> list[Any]:
    if not isinstance(value, (set, frozenset)):
        raise TypeError(f"unsupported JSON field: {type(value).__name__}")
    return sorted(value, key=repr)

def write_synthesis(out: Path, tasks: list[TaskBlueprint], episodes: list[EpisodeRecord], manifest: dict[str, Any]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for filename, records in (("tasks.jsonl", (asdict(task) for task in tasks)),
                              ("teacher_episodes.jsonl", ({**ep.to_public_view(), "sft_eligible": ep.max_tokens_seen <= 4096}
                                                         for ep in episodes))):
        with (out / filename).open("w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False, default=_json_default) + "\n")
    (out / "synthesis_manifest.json").write_text(json.dumps(manifest, indent=2, default=_json_default) + "\n")


def _pairs(values: Sequence[str], cast_value: Callable[[str], Any] = str) -> dict[str, Any]:
    return {key: cast_value(value) for key, value in (pair.split("=", 1) for pair in values)}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", action="append", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--auditor-model")
    parser.add_argument("--teacher-model", default="gpt-6.2-astra")
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"))
    parser.add_argument("--teacher-base-url")
    parser.add_argument("--mode", choices=("targeted", "random"), default="random")
    parser.add_argument("--rng-seed", type=int, default=0)
    parser.add_argument("--quota-per-domain", type=int, default=60)
    parser.add_argument("--quota", action="append", default=[], metavar="BUCKET=N")
    parser.add_argument("--seed-override", action="append", default=[], metavar="DOMAIN=PATH")
    parser.add_argument("--target-policy", action="append", default=[])
    parser.add_argument("--target-write-tool", action="append", default=[])
    parser.add_argument("--target-mechanism", action="append", choices=get_args(MechanismTag), default=[])
    parser.add_argument("--steering-directive", action="append", default=[])
    parser.add_argument("--exclude-task-id", action="append", default=[])
    parser.add_argument("--exclude-entity", action="append", default=[])
    parser.add_argument("--max-llm-tokens", type=int, default=8_000_000)
    parser.add_argument("--max-candidates", type=int, default=450)
    parser.add_argument("--dev-ratio", type=float, default=0.2)
    parser.add_argument("--teacher-workers", type=int, default=1)
    parser.add_argument("--progress", action="store_true")
    args = parser.parse_args(argv)
    domains = {load_generated_env(path).spec_pack.domain_id: str(path.resolve()) for path in args.bundle}
    if args.teacher_workers < 1 or len(domains) != len(args.bundle) or min(args.quota_per_domain, args.max_candidates, args.max_llm_tokens) < 0:
        parser.error("domains must be unique and limits must be nonnegative")
    quotas = _pairs(args.quota, int)
    if not quotas and args.mode == "random":
        total = args.quota_per_domain * len(domains)
        fault = round(total * 0.09)
        boundary = round(total * 0.09)
        quotas = dict(zip(BUCKETS, (total - 2 * (fault + boundary), fault, fault, boundary, boundary), strict=True))
    overrides = _pairs(args.seed_override, lambda item: str(Path(item).resolve()))
    if set(quotas) - set(BUCKETS) or min(quotas.values(), default=0) < 0 or set(overrides) - domains.keys() or not 0 <= args.dev_ratio <= 1:
        parser.error("invalid bucket quota, seed override domain, or dev ratio")
    request = SynthesisRequest(mode=args.mode, rng_seed=args.rng_seed, domain_bundles=domains, seed_overrides=overrides,
        quotas_by_bucket=quotas, target_policies=tuple(args.target_policy), target_write_tools=tuple(args.target_write_tool),
        target_mechanisms=tuple(args.target_mechanism), max_llm_tokens=args.max_llm_tokens, max_candidates=args.max_candidates,
        steering_directives=tuple(args.steering_directive),
        exclude_task_ids=tuple(args.exclude_task_id), exclude_entities=tuple(args.exclude_entity), dev_ratio=args.dev_ratio)
    stats, usage = SynthesisUsage(), Counter(prompt=0, completion=0)
    key = os.getenv("OPENAI_API_KEY")
    backend = OpenAIJSONBackend(args.model, base_url=args.base_url, api_key=key)
    auditor = OpenAIJSONBackend(args.auditor_model, base_url=args.base_url, api_key=key) if args.auditor_model else backend
    meter = TeacherMeter(lambda: request.max_llm_tokens - stats.total_tokens - sum(usage.values()), usage)
    def driver_factory() -> BudgetTeacher:
        return BudgetTeacher(meter, model_id=args.teacher_model, base_url=args.teacher_base_url or args.base_url, api_key=key)
    manifest = synthesize(request, args.out, backend=backend, auditor_backend=auditor, driver_factory=driver_factory,
                          quota_per_domain=args.quota_per_domain, stats=stats, metered_teacher=usage,
                          workers=args.teacher_workers, progress=args.progress)
    print(json.dumps({k: manifest[k] for k in ("grounded_candidates_by_bucket", "realized_by_bucket", "llm_tokens")}))
    return 0 if sum(cast(dict[str, int], manifest["realized_by_bucket"]).values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
