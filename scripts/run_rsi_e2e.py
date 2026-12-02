#!/usr/bin/env python3
"""Run dev diagnosis, paired task synthesis, and assistant-token-matched SFT export."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from functools import partial, reduce
from importlib import import_module
from itertools import accumulate
from operator import mul
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast, get_args

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.audit_tasks import read_blueprint, read_jsonl, replay_decision
from scripts.synthesize_tasks import BudgetTeacher, TeacherMeter, synthesize
from scripts.train_qlora_3060 import GRAD_ACCUM, MICRO_BATCH

from foundry_v2.env_gen.backend import DEFAULT_MODEL, CodeGenBackend, CodeGenResponse, FakeBackend, OpenAIJSONBackend
from foundry_v2.env_gen.loader import episode_workspace, load_generated_env
from foundry_v2.episodes import TurnCall
from foundry_v2.rsi import check_budget_match, compile_matched_requests, diagnose_episodes, parse_prescription
from foundry_v2.rsi.dataset import QWEN_MODEL, SFTGroup, loss_tokens, prepare_sft, select_sft_groups, write_sft
from foundry_v2.rsi.diagnose import TWIN_PAIRS, Row, check_domains
from foundry_v2.runner import DriverDecision, OpenAIChatDriver, PolicyDriver, ScriptedDriver, run_episode
from foundry_v2.spec_pack import load_spec_pack
from foundry_v2.task_gen.blueprint import MechanismTag, SynthesisRequest, compile_blueprint, digest, effective_seed_path
from foundry_v2.task_gen.screen import DriverFactory, check_static
from foundry_v2.task_gen.synthesizer import SynthesisUsage
from foundry_v2.types import JSONValue, ToolSpec

MIX_TOLERANCE = 0.02
ARMS = ("targeted", "random")


class TapeDriver(ScriptedDriver):
    """Choose the next recorded turn using only the public prompt and observations so far."""

    def __init__(self, episodes: list[Row], model_id: str, max_turns: int) -> None:
        super().__init__((), model_id=model_id, max_turns=max_turns)
        self.episodes = episodes
        self.candidates: list[Row] = []

    def start(self, system_prompt: str, instruction: str, reset_obs: JSONValue, tools: tuple[ToolSpec, ...]) -> None:
        super().start(system_prompt, instruction, reset_obs, tools)
        self.candidates = [ep for ep in self.episodes if
                           (ep["system_prompt"], ep["instruction"], ep["reset_observation"], ep["tool_specs"])
                           == (system_prompt, instruction, reset_obs, list(tools))]

    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
        if self._idx:
            observed = [(c.call_id, c.tool_name, c.arguments, c.observation) for c in prior_results]
            self.candidates = [ep for ep in self.candidates if observed == [
                (c["call_id"], c["tool_name"], c["arguments"], c["observation"])
                for c in ep["turns"][self._idx - 1]["calls"]]]
        self.candidates = [ep for ep in self.candidates if self._idx < len(ep["turns"])]
        if not self.candidates:
            return DriverDecision(defect_owner="adapter", defect_code="offline_witness_missing")
        decision = replay_decision(self.candidates[0]["turns"][self._idx])
        self._idx += 1
        return decision


def tape_backend(responses: Iterable[Row]) -> FakeBackend:
    def response(row: Row) -> CodeGenResponse:
        # Envelopes record usage. Inline JSON represents an unmetered response.
        payload = row.get("content", row)
        return CodeGenResponse(json.dumps(payload, ensure_ascii=False), row.get("prompt_tokens", 0),
                               row.get("completion_tokens", 0), model_id="offline",
                               metered={"prompt_tokens", "completion_tokens"} <= row.keys())
    return FakeBackend(map(response, responses))


def evaluate_dev(tasks: list[Row], bundles: dict[str, str], args: argparse.Namespace, fixture: Row) -> list[Row]:
    loaded = {domain: load_generated_env(Path(location)) for domain, location in bundles.items()}
    episodes = []
    with TemporaryDirectory(prefix="foundry-rsi-dev-") as temp:
        for index, data in enumerate(tasks):
            task = read_blueprint(data)
            bundle = loaded[task.domain_id]
            seed = effective_seed_path(task, bundle)
            if reason := check_static(task, bundle, seed):
                raise ValueError(f"dev task {task.task_id}: {reason}")
            if args.dry_run_offline:
                driver: PolicyDriver = TapeDriver(fixture["student_episodes"], args.student_model, 12)
            else:
                driver = OpenAIChatDriver(model_id=args.student_model, base_url=args.base_url,
                                          api_key=os.environ["OPENAI_API_KEY"])
            final = Path(temp) / f"{index}.db"
            seed_ws = seed.with_name("seed_workspace") if seed.with_name("seed_workspace").is_dir() else bundle.seed_workspace
            final_ws = episode_workspace(final) if seed_ws is not None else None
            reset_clock = cast(str | None, (task.reset_start or {}).get("clock_utc"))
            episode = run_episode(env=bundle.env_factory(final, seed_override=seed), write_tools=bundle.write_tools,
                                  task=compile_blueprint(task, bundle, effective_seed=seed), driver=driver,
                                  seed_db=seed, final_db=final, primary_keys=bundle.primary_keys,
                                  policy_doc=bundle.spec_pack.policy_text(reset_clock),
                                  seed_workspace=seed_ws, final_workspace=final_ws,
                                  include_outcomes=bool(task.output_spec.expected_outcomes))
            episodes.append(episode.to_public_view())
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "dev_episodes.jsonl").write_text("".join(json.dumps(ep, ensure_ascii=False) + "\n" for ep in episodes))
    return episodes


def generate(request: SynthesisRequest, args: argparse.Namespace, fixture: Row) -> Row:
    options: dict[str, Any] = {}
    backend: CodeGenBackend
    auditor: CodeGenBackend
    teacher: DriverFactory
    if args.dry_run_offline:
        tapes = fixture[request.mode]
        backend = tape_backend(tapes["proposal"])
        auditor = tape_backend(tapes["spec_audit"])
        teacher = partial(TapeDriver, fixture["teacher_episodes"], "offline-teacher", 8)
    else:
        key = os.environ["OPENAI_API_KEY"]
        backend = OpenAIJSONBackend(args.model, base_url=args.base_url, api_key=key)
        auditor = OpenAIJSONBackend(args.auditor_model or args.model, base_url=args.base_url, api_key=key)
        stats, usage = SynthesisUsage(), Counter(prompt=0, completion=0)
        meter = TeacherMeter(lambda: request.max_llm_tokens - stats.total_tokens - sum(usage.values()), usage)
        teacher = partial(BudgetTeacher, meter, model_id=args.teacher_model,
                          base_url=args.teacher_base_url or args.base_url, api_key=key)
        options = {"stats": stats, "metered_teacher": usage}
    per_domain = 2 * math.ceil(args.quota / (2 * len(request.domain_bundles)))
    return synthesize(request, args.out / request.mode, backend=backend, auditor_backend=auditor,
                      driver_factory=teacher, quota_per_domain=per_domain, **options)


def amount(groups: Iterable[SFTGroup]) -> int:
    return loss_tokens(row for group in groups for row in group)


def reachable_tokens(groups: list[SFTGroup]) -> list[int]:
    reachable = 1
    for group in groups:
        reachable |= reachable << loss_tokens(group)
    raw = reachable.to_bytes((reachable.bit_length() + 7) // 8, "little")
    return [8 * byte + bit for byte, value in enumerate(raw) if value for bit in range(8) if value & (1 << bit)]


def closest(values: list[int], target: float) -> int:
    i = bisect_left(values, target)
    return min(values[max(0, i - 1):i + 1], key=lambda n: (abs(n - target), n))


def mix_ok(parts: Sequence[int], mix: tuple[float, float, float]) -> bool:
    total = sum(parts)
    return bool(total and all(abs(tokens / total - ratio) <= MIX_TOLERANCE + 1e-12
                              for tokens, ratio in zip(parts, mix, strict=True)))


def mix_candidates(attainable: list[list[int]], ratios: tuple[float, ...]) -> Iterator[tuple[int, ...]]:
    total = int(min((values[-1] / (ratio - MIX_TOLERANCE) for values, ratio in zip(attainable, ratios, strict=True)
                     if ratio > MIX_TOLERANCE), default=0))
    while total > 0:
        tokens = tuple(closest(values, total * ratio) for values, ratio in zip(attainable, ratios, strict=True))
        yield tokens
        # Nearest choices change only at the midpoints between consecutive reachable sums.
        switches = []
        for values, ratio, weight in zip(attainable, ratios, tokens, strict=True):
            i = bisect_left(values, weight)
            if ratio and i:
                midpoint = (values[i - 1] + weight) / 2
                switches.append(bisect_right(range(1, total), midpoint, key=partial(mul, ratio)))
        total = max(switches, default=0)


def add_group_totals(previous: dict[int, int], group: SFTGroup) -> dict[int, int]:
    """Track reachable loss-token sums as a bitset for each sample count."""
    reachable = previous.copy()
    weight = loss_tokens(group)
    for count, tokens in previous.items():
        size = count + len(group)
        reachable[size] = reachable.get(size, 0) | (tokens << weight)
    return reachable


def select_at_count(groups: list[SFTGroup], tokens: int, count: int, rng_seed: int) -> list[SFTGroup]:
    ordered = select_sft_groups(groups, amount(groups), rng_seed)
    prefixes = list(accumulate(ordered, add_group_totals, initial={0: 1}))
    selected = []
    for group, previous in reversed(list(zip(ordered, prefixes[:-1], strict=True))):
        if not previous.get(count, 0) & (1 << tokens):
            selected.append(group)
            tokens -= loss_tokens(group)
            count -= len(group)
    return selected[::-1]


def choose_training_groups(
    fresh: dict[str, list[SFTGroup]], replay: list[SFTGroup], mix: tuple[float, float, float], rng_seed: int,
) -> tuple[dict[str, list[SFTGroup]], list[SFTGroup], list[SFTGroup]]:
    normal: list[SFTGroup] = []
    boundary: list[SFTGroup] = []
    for group in replay:
        tags = {row["mechanism_tag"] for row in group}
        if tags <= {"l1_direct", "l2_chain"}:
            normal.append(group)
        elif len(group) == 2 and tags == set(TWIN_PAIRS[1]):
            boundary.append(group)
    pools = [fresh[arm] for arm in ARMS] + [normal, boundary]
    attainable = [reachable_tokens(pool) for pool in pools]
    left, right = (reduce(add_group_totals, pool, {0: 1}) for pool in pools[:2])
    shared_counts = sorted(left.keys() & right.keys(), reverse=True)
    for tokens in mix_candidates(attainable, (mix[0], *mix)):
        a, b, n, edge = tokens
        if (not mix_ok((a, n, edge), mix) or not mix_ok((b, n, edge), mix)
                or abs(a - b) > MIX_TOLERANCE * max(a + n + edge, b + n + edge)):
            continue
        a_bit, b_bit = 1 << a, 1 << b
        count = next((size for size in shared_counts if left[size] & a_bit and right[size] & b_bit), None)
        if count is None:
            continue
        first, second, keep_normal, keep_boundary = [
            select_sft_groups(pool, target, rng_seed, tolerance=0)
            for pool, target in zip(pools, tokens, strict=True)]
        # Both arms share the replay rows and accumulation. Matching fresh counts aligns partial updates.
        if sum(map(len, first)) != sum(map(len, second)):
            first = select_at_count(pools[0], a, count, rng_seed)
            second = select_at_count(pools[1], b, count, rng_seed)
        return dict(zip(ARMS, (first, second), strict=True)), keep_normal, keep_boundary

    # A small pool can make the requested mix unattainable. Export the measured shortfall.
    fresh_limit = min(amount(pool) for pool in pools[:2])
    nominal = fresh_limit / mix[0] if mix[0] else min(
        amount(pool) / ratio for pool, ratio in zip(pools[2:], mix[1:], strict=True) if ratio)
    keep_normal = select_sft_groups(normal, round(nominal * mix[1]), rng_seed)
    keep_boundary = select_sft_groups(boundary, round(nominal * mix[2]), rng_seed)
    return ({arm: select_sft_groups(fresh[arm], fresh_limit, rng_seed) for arm in ARMS}, keep_normal, keep_boundary)


def holdouts(tasks: list[Row]) -> tuple[set[str], set[tuple[str, str]]]:
    entities = {entity for task in tasks for entity in task["primary_entities"]}
    families = {(task["domain_id"], task["scenario_family"]) for task in tasks}
    return entities, families


def verify_disjoint(left: list[Row], right: list[Row], label: str) -> None:
    entities, families = holdouts(left)
    other_entities, other_families = holdouts(right)
    if entities & other_entities or families & other_families:
        raise ValueError(f"{label}: entity or scenario-family overlap")


def run(args: argparse.Namespace) -> Row:
    paths = [path.resolve() for path in args.bundle]
    names = {path.name for path in [*args.bundle, *paths]}
    check_domains(names, names)
    domains = {load_spec_pack(path / "spec_pack.json").domain_id: str(path) for path in paths}
    allowed = tuple(domains)
    check_domains(domains, allowed)
    if len(domains) != len(args.bundle):
        raise ValueError("bundle domains must be unique")
    documents = read_jsonl(args.dev_tasks)
    check_domains((task["domain_id"] for task in documents), allowed)
    if any(task["split"] not in ("dev_holdout", "train") for task in documents):
        raise ValueError("dev manifest contains an invalid split")
    dev = [task for task in documents if task["split"] == "dev_holdout"]
    replay_tasks = read_jsonl(args.train_replay_tasks) if args.train_replay_tasks else []
    check_domains((task["domain_id"] for task in replay_tasks), allowed)
    if any(task["split"] != "train" for task in replay_tasks):
        raise ValueError("replay manifest requires the train split")
    verify_disjoint(dev, replay_tasks, "dev and replay")
    fixture = json.loads(args.offline_fixture.read_text()) if args.dry_run_offline else {}
    tokenizer = None
    if args.tokenizer or not args.dry_run_offline:
        tokenizer = import_module("transformers").AutoTokenizer.from_pretrained(
            args.tokenizer or QWEN_MODEL, use_fast=True, local_files_only=args.dry_run_offline)
    if args.student_model and args.dry_run_offline and "student_episodes" not in fixture:
        raise ValueError("offline student evaluation requires student_episodes in the fixture")
    dev_episodes = read_jsonl(args.dev_episodes) if args.dev_episodes else evaluate_dev(dev, domains, args, fixture)
    diagnosis = diagnose_episodes(dev_episodes, documents, allowed_domains=allowed, quota_total=args.quota)
    deficit = parse_prescription(args.prescribe, allowed_domains=allowed, quota_total=args.quota,
                                 target_policies=tuple(args.target_policy), target_write_tools=tuple(args.target_write_tool)
                                 ) if args.prescribe else diagnosis
    replay_episodes = read_jsonl(args.train_replay_episodes) if args.train_replay_episodes else []
    replay, replay_overlength = prepare_sft(replay_episodes, replay_tasks, allowed_domains=allowed, token_counter=tokenizer)
    exclusions = dev + replay_tasks
    entities, families = holdouts(exclusions)
    excluded_ids = {task["task_id"] for task in exclusions} | {
        f"{family}-{tag}" for _, family in families for tag in get_args(MechanismTag)}
    requests = compile_matched_requests(
        deficit, domain_bundles=domains, seed_overrides=dict(v.split("=", 1) for v in args.seed_override),
        rng_seed=args.rng_seed, max_candidates=args.max_candidates, max_llm_tokens=args.max_llm_tokens,
        exclude_task_ids=sorted(excluded_ids), exclude_entities=sorted(entities),
    )
    generation: dict[str, Row] = {}
    fresh: dict[str, list[SFTGroup]] = {}
    overlength: dict[str, int] = {}
    arm: str
    for request in requests:
        arm = request.mode
        generation[arm] = generate(request, args, fixture)
        directory = args.out / arm
        tasks = read_jsonl(directory / "tasks.jsonl")
        verify_disjoint(exclusions, tasks, f"dev/replay and fresh {arm}")
        episodes = read_jsonl(directory / "teacher_episodes.jsonl")
        fresh[arm], overlength[arm] = prepare_sft(episodes, tasks, allowed_domains=allowed, token_counter=tokenizer)

    selected, normal, boundary = choose_training_groups(fresh, replay, deficit.replay_mix, args.rng_seed)
    replay_ids = {row["task_id"] for group in normal + boundary for row in group}
    sft, replay_mix = {}, {}
    for arm in ARMS:
        sft[arm] = write_sft(selected[arm] + normal + boundary, args.out / arm / "train.jsonl", replay_ids,
                             overlength[arm] + replay_overlength)
        sft[arm]["optimizer_steps"] = math.ceil(sft[arm]["count"] / (MICRO_BATCH * GRAD_ACCUM))
        parts = amount(selected[arm]), amount(normal), amount(boundary)
        replay_mix[arm] = dict(zip(("fresh", "normal_replay", "boundary_replay"), parts, strict=True))
    parity = check_budget_match(*(generation[arm] for arm in ARMS), *(sft[arm] for arm in ARMS))
    for arm in ARMS:
        if not mix_ok(tuple(replay_mix[arm].values()), deficit.replay_mix):
            parity["matched"] = False
            parity["reasons"].append(f"{arm}: replay mix outside ±2 percentage points")
    manifest = {
        "schema_version": "rsi-manifest/1", "mode": "offline_fixture" if args.dry_run_offline else "live",
        "deficit": deficit.to_dict(), "dev_diagnosis": diagnosis.to_dict(),
        "dev_counts": Counter(ep["disposition"] for ep in dev_episodes),
        "rng_seed": args.rng_seed, "tokenizer": (args.tokenizer or QWEN_MODEL) if tokenizer is not None else "offline_estimate",
        "base_checkpoint": args.base_checkpoint, "train_seeds": args.train_seed or [0],
        "models": {"student": args.student_model, "proposal": args.model,
                   "auditor": args.auditor_model or args.model, "teacher": args.teacher_model},
        "inputs": {name: {"path": str(path.resolve()), "sha256": digest(path)}
                   for name in ("dev_tasks", "dev_episodes", "train_replay_tasks", "train_replay_episodes", "offline_fixture")
                   if (path := getattr(args, name)) is not None},
        "replay_task_ids": sorted(replay_ids), "replay_mix_loss_tokens": replay_mix,
        "synthesis": generation, "sft": sft, "grad_accum": GRAD_ACCUM, "budget_match": parity,
        "matched_budget_claim_eligible": parity["matched"] and not args.dry_run_offline,
    }
    (args.out / "rsi_manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False, default=sorted) + "\n")
    return manifest


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, action="append", required=True)
    parser.add_argument("--dev-tasks", type=Path, required=True)
    dev = parser.add_mutually_exclusive_group(required=True)
    dev.add_argument("--dev-episodes", type=Path)
    dev.add_argument("--student-model")
    parser.add_argument("--prescribe")
    parser.add_argument("--target-policy", action="append", default=[])
    parser.add_argument("--target-write-tool", action="append", default=[])
    parser.add_argument("--train-replay-tasks", type=Path)
    parser.add_argument("--train-replay-episodes", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--quota", type=int, default=60)
    parser.add_argument("--rng-seed", type=int, default=0)
    parser.add_argument("--base-checkpoint", default=QWEN_MODEL, help="Shared checkpoint or Round-0 adapter identifier.")
    parser.add_argument("--train-seed", type=int, action="append", help="Paired training seed. Repeat for multiple seeds.")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--auditor-model")
    parser.add_argument("--teacher-model", default="gpt-6.2-astra")
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"))
    parser.add_argument("--teacher-base-url")
    parser.add_argument("--seed-override", action="append", default=[], metavar="DOMAIN=PATH")
    parser.add_argument("--max-llm-tokens", type=int, default=1_000_000)
    parser.add_argument("--max-candidates", type=int, default=120)
    parser.add_argument("--tokenizer", help=f"Student tokenizer path or ID (live default: {QWEN_MODEL}).")
    parser.add_argument("--dry-run-offline", action="store_true")
    parser.add_argument("--offline-fixture", type=Path,
                        help="JSON with targeted/random proposal and spec_audit response tapes plus teacher_episodes.")
    args = parser.parse_args(argv)
    if bool(args.train_replay_tasks) != bool(args.train_replay_episodes):
        parser.error("both replay files are required when supplying Round-0 replay")
    if args.dry_run_offline != bool(args.offline_fixture):
        parser.error("--dry-run-offline and --offline-fixture must be supplied together")
    if args.quota < 1 or min(args.max_candidates, args.max_llm_tokens) < 0:
        parser.error("quota must be positive and synthesis limits must be nonnegative")
    if not args.dry_run_offline and not os.getenv("OPENAI_API_KEY"):
        parser.error("OPENAI_API_KEY is required for live synthesis")
    result = run(args)
    print(json.dumps({"manifest": str(args.out / "rsi_manifest.json"), "budget_match": result["budget_match"]}))
    return 0 if all(arm["count"] for arm in result["sft"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
