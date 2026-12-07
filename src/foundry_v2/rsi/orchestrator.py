"""Zero-GPU RSI cycle orchestrator: dev diagnosis, paired task synthesis, and matched SFT export."""

from __future__ import annotations

import argparse
import ast
import json
import math
import os
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast, get_args

from foundry_v2 import snapshot
from foundry_v2.env_gen.backend import CodeGenResponse, FakeBackend, OpenAIJSONBackend
from foundry_v2.env_gen.loader import file_sha256, load_env_package
from foundry_v2.episodes import TurnCall
from foundry_v2.openai_driver import OpenAIChatDriver
from foundry_v2.rsi.compile_req import compile_matched_requests
from foundry_v2.rsi.dataset import GRAD_ACCUM, MICRO_BATCH, QWEN_MODEL, SFTGroup, prepare_sft, write_sft
from foundry_v2.rsi.diagnose import Row, check_domains, diagnose_episodes, parse_prescription
from foundry_v2.rsi.matching import ARMS, amount, choose_training_groups, mix_ok
from foundry_v2.rsi.metrics import check_budget_match
from foundry_v2.run_bundle import (
    LoadedRunBundle,
    RunBundleWriter,
    RunEnvironment,
    RunMeta,
    load_run_bundle,
    merge_run_bundles,
)
from foundry_v2.runner import DriverDecision, PolicyDriver, ScriptedDriver
from foundry_v2.spec_pack import load_spec_pack
from foundry_v2.task_gen.pipeline import run_pipeline
from foundry_v2.task_gen.verbalize import DEFAULT_MODEL, BudgetTeacher, JsonBackend
from foundry_v2.task_spec import LoadedTaskDataset, TaskBlueprint, load_task_dataset, merge_task_datasets
from foundry_v2.task_spec.blueprint import MechanismTag, SynthesisRequest, compile_blueprint, effective_seed_path
from foundry_v2.task_spec.replay import effective_workspace_path, replay_decision, run_witness
from foundry_v2.task_spec.screen import DriverFactory, check_static
from foundry_v2.types import JSONValue, ToolSpec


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
        payload = row.get("content", row)
        return CodeGenResponse(json.dumps(payload, ensure_ascii=False), row.get("prompt_tokens", 0),
                               row.get("completion_tokens", 0), model_id="offline",
                               metered={"prompt_tokens", "completion_tokens"} <= row.keys())
    return FakeBackend(map(response, responses))


def evaluate_dev(
    dev_dataset: LoadedTaskDataset,
    bundles: Mapping[str, str],
    args: argparse.Namespace,
    fixture: Row,
) -> LoadedRunBundle:
    loaded = {}
    envs: dict[str, RunEnvironment] = {}
    for domain, location in bundles.items():
        env_pkg = load_env_package(Path(location))
        if env_pkg.policy_role == "sealed_ood_eval":
            raise ValueError(f"sealed OOD environment forbidden in dev evaluation/RSI: {domain}")
        loaded[domain] = env_pkg
        if domain in dev_dataset.meta.environments:
            ref = dev_dataset.meta.environments[domain]
            envs[domain] = RunEnvironment(ref.env_digest, ref.seed_digest, env_pkg.policy_role, ref.workspace_digest)
    dev_tasks = [bp for bp in dev_dataset.blueprints if bp.split == "dev_holdout"]
    driver_id = "scripted" if args.dry_run_offline else "openai-chat"
    meta = RunMeta("rsi_dev", args.student_model, driver_id, 12, "dev_holdout", "task_dataset",
                   dev_dataset.digest, envs)
    writer = RunBundleWriter(args.out / "dev_run", meta)
    with TemporaryDirectory(prefix="foundry-rsi-dev-") as temp:
        for index, task in enumerate(dev_tasks):
            bundle = loaded[task.domain_id]
            seed = effective_seed_path(task, bundle)
            if reason := check_static(task, bundle, seed):
                raise ValueError(f"dev task {task.task_id}: {reason}")
            driver: PolicyDriver = (
                TapeDriver(fixture["student_episodes"], args.student_model, 12) if args.dry_run_offline
                else OpenAIChatDriver(model_id=args.student_model, base_url=args.base_url, api_key=os.environ["OPENAI_API_KEY"])
            )
            final = Path(temp) / f"{index}.db"
            reset_clock = cast(str | None, (task.reset_start or {}).get("clock_utc"))
            episode = run_witness(
                compile_blueprint(task, bundle, effective_seed=seed), bundle, driver, seed, final,
                policy_doc=bundle.spec_pack.policy_text(reset_clock),
                include_outcomes=bool(task.output_spec.expected_outcomes or task.output_spec.checks_summary),
            )
            ws = effective_workspace_path(seed, bundle)
            writer.append_episode(
                episode, split="dev_holdout", env_digest=bundle.verify_bundle(),
                seed_digest=file_sha256(seed), workspace_digest=snapshot.workspace_digest(ws) if ws else None,
            )
    return writer.seal()


def generate(
    request: SynthesisRequest,
    args: argparse.Namespace,
    fixture: Row,
    *,
    weights: Mapping[str, float] | None = None,
) -> tuple[Row, LoadedTaskDataset, LoadedRunBundle]:
    backend: JsonBackend
    auditor: JsonBackend
    teacher: DriverFactory
    if args.dry_run_offline:
        tapes = fixture[request.mode]
        backend, auditor = tape_backend(tapes["verbalizer"]), tape_backend(tapes["blind_auditor"])
        teacher = partial(TapeDriver, fixture["teacher_episodes"], "offline-teacher", 8)
    else:
        key = os.environ["OPENAI_API_KEY"]
        backend = OpenAIJSONBackend(args.model, base_url=args.base_url, api_key=key)
        auditor = OpenAIJSONBackend(args.auditor_model or args.model, base_url=args.base_url, api_key=key)
        teacher = partial(BudgetTeacher, model_id=args.teacher_model or args.model,
                          base_url=args.teacher_base_url or args.base_url, api_key=key)
    directory = args.out / request.mode
    directory.mkdir(parents=True, exist_ok=True)
    remaining = Counter(request.quotas_by_bucket)
    usage: dict[str, Counter[str]] = {}
    reports: dict[str, Row] = {}
    domain_tasksets: list[Path] = []
    domain_runs: list[Path] = []
    unmetered, tokens = False, 0
    domains = sorted(request.domain_bundles.items())
    candidates, remainder = divmod(request.max_candidates, len(domains))
    for i, (domain, bundle) in enumerate(domains):
        if (maximum := candidates + int(i < remainder)) == 0 or unmetered:
            break
        loaded = load_env_package(Path(bundle))
        if loaded.policy_role == "sealed_ood_eval":
            raise ValueError(f"sealed OOD environment forbidden in RSI generation: {domain}")
        check_domains((loaded.spec_pack.domain_id,), (domain,))
        quotas = {b: math.ceil(n / (len(domains) - i)) for b, n in remaining.items()}
        if not sum(quotas.values()):
            break
        excluded = {e.removeprefix(f"{domain}/") for e in request.exclude_entities if e.startswith(f"{domain}/")}
        aliases = request.exclude_entities + tuple(sorted(excluded | {f"{loaded.bundle_digest}/{e}" for e in excluded}))
        local = replace(request, quotas_by_bucket=quotas, max_candidates=maximum, exclude_entities=aliases)
        out = directory / f"domain-{i}"
        summary = run_pipeline(loaded, out, local, limit=sum(quotas.values()), weights=weights,
                               verbalizer_backend=backend, teacher_factory=teacher, auditor_backend=auditor,
                               max_llm_tokens=request.max_llm_tokens - tokens)
        report = json.loads((out / "sampler" / "live_report.json").read_text(encoding="utf-8"))
        reports[domain] = report
        for role, stats in report["usage"].items():
            usage.setdefault(role, Counter()).update({k: stats[k] for k in ("prompt_tokens", "completion_tokens")})
        tokens += int(cast(int, summary["llm_tokens"]))
        unmetered |= bool(summary["unmetered"])
        ds = load_task_dataset(out)
        remaining.subtract(bp.bucket for bp in ds.blueprints)
        domain_tasksets.append(out)
        domain_runs.append(out / "teacher_run")
    merged_ds = merge_task_datasets(domain_tasksets, directory / "taskset", sampler_name=f"rsi-{request.mode}")
    merged_run = merge_run_bundles(domain_runs, directory / "teacher_run",
                                   taskset_digest=merged_ds.digest, split="train", run_kind="teacher")
    return (
        {"domains": reports, "usage": usage, "unmetered": unmetered, "llm_tokens": {"total": tokens},
         "realized_by_split": Counter(bp.split for bp in merged_ds.blueprints),
         "taskset_digest": merged_ds.digest, "teacher_run_digest": merged_run.digest},
        merged_ds,
        merged_run,
    )


def holdouts(tasks: Sequence[TaskBlueprint | Row] | LoadedTaskDataset) -> tuple[set[str], set[tuple[str, str]]]:
    items = tasks.blueprints if isinstance(tasks, LoadedTaskDataset) else tasks
    entities: set[str] = set()
    families: set[tuple[str, str]] = set()
    for item in items:
        task: Row = asdict(item) if isinstance(item, TaskBlueprint) else item
        domain = task["domain_id"]
        for resource in task["primary_entities"]:
            namespace, _, suffix = resource.partition("/")
            if namespace in (domain, task.get("bundle_digest")) and "/" in suffix:
                table, _, key = suffix.partition("/")
                try:
                    primary_key = json.loads(key)
                except ValueError:
                    primary_key = ast.literal_eval(key)
                resource = table + "/" + json.dumps(primary_key, ensure_ascii=False, separators=(",", ":"))
            entities.add(f"{domain}/{resource}")
        entities.update(f'{domain}/{rule["path_prefix"]}' for rule in task.get("allowed_workspace_writes", ()))
        families.add((domain, task["scenario_family"]))
    return entities, families


def verify_disjoint(
    left: Sequence[TaskBlueprint | Row] | LoadedTaskDataset,
    right: Sequence[TaskBlueprint | Row] | LoadedTaskDataset,
    label: str,
) -> None:
    entities, families = holdouts(left)
    other_entities, other_families = holdouts(right)
    if entities & other_entities or families & other_families:
        raise ValueError(f"{label}: entity or scenario-family overlap")


def _load_rsi_inputs(args: argparse.Namespace) -> tuple[dict[str, str], LoadedTaskDataset, LoadedTaskDataset | None, LoadedRunBundle | None]:
    paths = [path.resolve() for path in args.bundle]
    names = {path.name for path in [*args.bundle, *paths]}
    check_domains(names, names)
    domains = {load_spec_pack(path / "spec_pack.json").domain_id: str(path) for path in paths}
    allowed = tuple(domains)
    check_domains(domains, allowed)
    if len(domains) != len(args.bundle):
        raise ValueError("bundle domains must be unique")
    dev_ds = load_task_dataset(args.dev_tasks)
    check_domains((bp.domain_id for bp in dev_ds.blueprints), allowed)
    replay_ds = load_task_dataset(args.train_replay_tasks) if args.train_replay_tasks else None
    if replay_ds is not None:
        check_domains((bp.domain_id for bp in replay_ds.blueprints), allowed)
        if any(bp.split != "train" for bp in replay_ds.blueprints):
            raise ValueError("replay TaskDataset requires the train split")
        verify_disjoint([bp for bp in dev_ds.blueprints if bp.split == "dev_holdout"], replay_ds, "dev and replay")
    replay_run = load_run_bundle(args.train_replay_episodes) if args.train_replay_episodes else None
    return domains, dev_ds, replay_ds, replay_run


def _record_inputs(args: argparse.Namespace, dev_ds: LoadedTaskDataset, dev_run: LoadedRunBundle,
                   replay_ds: LoadedTaskDataset | None, replay_run: LoadedRunBundle | None) -> dict[str, dict[str, str]]:
    inputs: dict[str, dict[str, str]] = {"dev_tasks": {"path": str(args.dev_tasks.resolve()), "sha256": dev_ds.digest}}
    if args.dev_episodes is not None:
        inputs["dev_episodes"] = {"path": str(args.dev_episodes.resolve()), "sha256": dev_run.digest}
    if replay_ds is not None and args.train_replay_tasks is not None:
        inputs["train_replay_tasks"] = {"path": str(args.train_replay_tasks.resolve()), "sha256": replay_ds.digest}
    if replay_run is not None and args.train_replay_episodes is not None:
        inputs["train_replay_episodes"] = {"path": str(args.train_replay_episodes.resolve()), "sha256": replay_run.digest}
    if args.offline_fixture is not None:
        inputs["offline_fixture"] = {"path": str(args.offline_fixture.resolve()), "sha256": file_sha256(args.offline_fixture)}
    return inputs


def run_rsi_cycle(args: argparse.Namespace, *, token_counter: Any = None) -> Row:
    domains, dev_ds, replay_ds, replay_run = _load_rsi_inputs(args)
    allowed = tuple(domains)
    dev_bps = [bp for bp in dev_ds.blueprints if bp.split == "dev_holdout"]
    replay_bps = list(replay_ds.blueprints) if replay_ds is not None else []
    fixture = json.loads(args.offline_fixture.read_text(encoding="utf-8")) if args.dry_run_offline else {}
    if args.student_model and args.dry_run_offline and "student_episodes" not in fixture:
        raise ValueError("offline student evaluation requires student_episodes in the fixture")
    dev_run = load_run_bundle(args.dev_episodes) if args.dev_episodes else evaluate_dev(dev_ds, domains, args, fixture)
    diagnosis = diagnose_episodes(dev_run, dev_ds, allowed_domains=allowed, quota_total=args.quota)
    deficit = parse_prescription(
        args.prescribe, allowed_domains=allowed, quota_total=args.quota,
        target_policies=tuple(args.target_policy), target_write_tools=tuple(args.target_write_tool),
    ) if args.prescribe else diagnosis
    replay, replay_overlength = (
        prepare_sft(replay_run, replay_ds, allowed_domains=allowed, token_counter=token_counter)
        if replay_run is not None and replay_ds is not None else ([], 0)
    )
    exclusions = [*dev_bps, *replay_bps]
    entities, families = holdouts(exclusions)
    excluded_ids = {bp.task_id for bp in exclusions} | {
        f"{family}-{tag}" for _, family in families for tag in get_args(MechanismTag)}
    requests = compile_matched_requests(
        deficit, domain_bundles=domains, seed_overrides=dict(v.split("=", 1) for v in args.seed_override),
        rng_seed=args.rng_seed, max_candidates=args.max_candidates, max_llm_tokens=args.max_llm_tokens,
        exclude_task_ids=sorted(excluded_ids), exclude_entities=sorted(entities),
    )
    generation: dict[str, Row] = {}
    fresh: dict[str, list[SFTGroup]] = {}
    overlength: dict[str, int] = {}
    for request in requests:
        arm = request.mode
        gen_report, arm_ds, arm_run = generate(
            request, args, fixture, weights=deficit.bd_feature_weights if arm == "targeted" else None,
        )
        generation[arm] = gen_report
        verify_disjoint(exclusions, arm_ds, f"dev/replay and fresh {arm}")
        fresh[arm], overlength[arm] = prepare_sft(arm_run, arm_ds, allowed_domains=allowed, token_counter=token_counter)

    selected, normal, boundary = choose_training_groups(fresh, replay, deficit.replay_mix, args.rng_seed)
    replay_ids = {row["task_id"] for group in normal + boundary for row in group}
    sft: dict[str, Row] = {}
    replay_mix: dict[str, dict[str, int]] = {}
    for arm_name in ARMS:
        sft[arm_name] = write_sft(selected[arm_name] + normal + boundary, args.out / arm_name / "train.jsonl", replay_ids,
                                  overlength[arm_name] + replay_overlength)
        sft[arm_name]["optimizer_steps"] = math.ceil(sft[arm_name]["count"] / (MICRO_BATCH * GRAD_ACCUM))
        parts = amount(selected[arm_name]), amount(normal), amount(boundary)
        replay_mix[arm_name] = dict(zip(("fresh", "normal_replay", "boundary_replay"), parts, strict=True))
    parity = check_budget_match(*(generation[arm_name] for arm_name in ARMS), *(sft[arm_name] for arm_name in ARMS))
    for arm_name in ARMS:
        if not mix_ok(tuple(replay_mix[arm_name].values()), deficit.replay_mix):
            parity["matched"] = False
            parity["reasons"].append(f"{arm_name}: replay mix outside ±2 percentage points")
    manifest = {
        "schema_version": "rsi-manifest/1", "mode": "offline_fixture" if args.dry_run_offline else "live",
        "deficit": deficit.to_dict(), "dev_diagnosis": diagnosis.to_dict(),
        "dev_counts": Counter(ep["disposition"] for ep in dev_run.trials),
        "rng_seed": args.rng_seed, "tokenizer": (args.tokenizer or QWEN_MODEL) if token_counter is not None else "offline_estimate",
        "base_checkpoint": args.base_checkpoint, "train_seeds": args.train_seed or [0],
        "models": {"student": args.student_model, "verbalizer": args.model,
                   "auditor": args.auditor_model or args.model, "teacher": args.teacher_model or args.model},
        "inputs": _record_inputs(args, dev_ds, dev_run, replay_ds, replay_run),
        "replay_task_ids": sorted(replay_ids), "replay_mix_loss_tokens": replay_mix,
        "synthesis": generation, "sft": sft, "grad_accum": GRAD_ACCUM, "budget_match": parity,
        "matched_budget_claim_eligible": parity["matched"] and not args.dry_run_offline,
    }
    (args.out / "rsi_manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False, default=sorted) + "\n", encoding="utf-8")
    return manifest


def main(
    argv: Sequence[str] | None = None,
    *,
    token_counter_loader: Callable[[str, bool], Any] | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="foundry rsi", description=__doc__)
    parser.add_argument("--bundle", type=Path, action="append", required=True)
    parser.add_argument("--dev-tasks", type=Path, required=True, help="Canonical TaskDataset directory")
    dev = parser.add_mutually_exclusive_group(required=True)
    dev.add_argument("--dev-episodes", type=Path, help="Canonical RunBundle directory")
    dev.add_argument("--student-model")
    parser.add_argument("--prescribe")
    parser.add_argument("--target-policy", action="append", default=[])
    parser.add_argument("--target-write-tool", action="append", default=[])
    parser.add_argument("--train-replay-tasks", type=Path, help="Canonical TaskDataset directory")
    parser.add_argument("--train-replay-episodes", type=Path, help="Canonical RunBundle directory")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--quota", type=int, default=60)
    parser.add_argument("--rng-seed", type=int, default=0)
    parser.add_argument("--base-checkpoint", default=QWEN_MODEL, help="Shared checkpoint or Round-0 adapter identifier.")
    parser.add_argument("--train-seed", type=int, action="append", help="Paired training seed. Repeat for multiple seeds.")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--auditor-model")
    parser.add_argument("--teacher-model")
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"))
    parser.add_argument("--teacher-base-url")
    parser.add_argument("--seed-override", action="append", default=[], metavar="DOMAIN=PATH")
    parser.add_argument("--max-llm-tokens", type=int, default=1_000_000)
    parser.add_argument("--max-candidates", type=int, default=120)
    parser.add_argument("--tokenizer", help=f"Student tokenizer path or ID (live default: {QWEN_MODEL}).")
    parser.add_argument("--dry-run-offline", action="store_true")
    parser.add_argument("--offline-fixture", type=Path,
                        help="JSON with targeted/random verbalizer and blind_auditor response tapes plus teacher_episodes.")
    args = parser.parse_args(argv)
    if bool(args.train_replay_tasks) != bool(args.train_replay_episodes):
        parser.error("both replay TaskDataset and RunBundle are required when supplying Round-0 replay")
    if args.dry_run_offline != bool(args.offline_fixture):
        parser.error("--dry-run-offline and --offline-fixture must be supplied together")
    if args.quota < 1 or min(args.max_candidates, args.max_llm_tokens) < 0:
        parser.error("quota must be positive and synthesis limits must be nonnegative")
    if not args.dry_run_offline and not os.getenv("OPENAI_API_KEY"):
        parser.error("OPENAI_API_KEY is required for live synthesis")
    token_counter = None
    if args.tokenizer or not args.dry_run_offline:
        if token_counter_loader is None:
            raise ValueError("HF tokenizer requested without token_counter_loader (invoke via `foundry` CLI)")
        token_counter = token_counter_loader(args.tokenizer or QWEN_MODEL, args.dry_run_offline)
    result = run_rsi_cycle(args, token_counter=token_counter)
    print(json.dumps({"manifest": str(args.out / "rsi_manifest.json"), "budget_match": result["budget_match"]}))
    return 0 if all(arm["count"] for arm in result["sft"].values()) else 1
