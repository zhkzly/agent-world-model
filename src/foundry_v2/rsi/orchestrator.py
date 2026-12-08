"""Zero-GPU RSI cycle orchestrator: dev diagnosis, paired task synthesis, and matched SFT export."""

from __future__ import annotations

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
from types import SimpleNamespace
from typing import Annotated, Any, cast, get_args

import typer

from foundry_v2 import snapshot
from foundry_v2.env_gen.backend import CodeGenResponse, FakeBackend, OpenAIJSONBackend
from foundry_v2.env_gen.loader import load_env_package, parse_env_toml
from foundry_v2.episodes import TurnCall
from foundry_v2.openai_driver import OpenAIChatDriver
from foundry_v2.rsi.cli_util import cli_error, run_cli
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
    sha256_file,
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
    args: Any,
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
                seed_digest=sha256_file(seed), workspace_digest=snapshot.workspace_digest(ws) if ws else None,
            )
    return writer.seal()


def generate(
    request: SynthesisRequest,
    args: Any,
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


def _load_rsi_inputs(args: Any) -> tuple[dict[str, str], LoadedTaskDataset, LoadedTaskDataset | None, LoadedRunBundle | None]:
    paths = [path.resolve() for path in args.bundle]
    check_domains(names := {path.name for path in [*args.bundle, *paths]}, names)
    for path in paths:
        if parse_env_toml(path / "env.toml").policy_role == "sealed_ood_eval":
            raise ValueError(f"sealed_ood environment forbidden in RSI: {path}")
    domains = {load_spec_pack(path / "spec_pack.json").domain_id: str(path) for path in paths}
    check_domains(domains, allowed := tuple(domains))
    if len(domains) != len(args.bundle):
        raise ValueError("bundle domains must be unique")
    dev_ds = load_task_dataset(args.dev_tasks)
    if "sealed_ood" in dev_ds.meta.splits:
        raise ValueError("dev_tasks cannot contain sealed_ood split")
    check_domains((bp.domain_id for bp in dev_ds.blueprints), allowed)
    replay_ds = load_task_dataset(args.train_replay_tasks) if args.train_replay_tasks else None
    if replay_ds is not None:
        check_domains((bp.domain_id for bp in replay_ds.blueprints), allowed)
        if "sealed_ood" in replay_ds.meta.splits or any(bp.split != "train" for bp in replay_ds.blueprints):
            raise ValueError("replay TaskDataset requires the train split")
        verify_disjoint([bp for bp in dev_ds.blueprints if bp.split == "dev_holdout"], replay_ds, "dev and replay")
    replay_run = load_run_bundle(args.train_replay_episodes) if args.train_replay_episodes else None
    if replay_run is not None and (replay_run.meta.split != "train" or any(
            e.policy_role == "sealed_ood_eval" for e in replay_run.meta.environments.values())):
        raise ValueError("replay_episodes RunBundle must have split='train' without sealed_ood_eval environments")
    return domains, dev_ds, replay_ds, replay_run


def _record_inputs(args: Any, dev_ds: LoadedTaskDataset, dev_run: LoadedRunBundle,
                   replay_ds: LoadedTaskDataset | None, replay_run: LoadedRunBundle | None) -> dict[str, dict[str, str]]:
    pairs = (("dev_tasks", args.dev_tasks, dev_ds.digest), ("dev_episodes", args.dev_episodes, dev_run.digest if dev_run else ""),
             ("train_replay_tasks", args.train_replay_tasks, replay_ds.digest if replay_ds else ""),
             ("train_replay_episodes", args.train_replay_episodes, replay_run.digest if replay_run else ""))
    inputs = {k: {"path": str(p.resolve()), "sha256": sha} for k, p, sha in pairs if p is not None}
    if args.offline_fixture is not None:
        inputs["offline_fixture"] = {"path": str(args.offline_fixture.resolve()), "sha256": sha256_file(args.offline_fixture)}
    return inputs


def run_rsi_cycle(args: Any, *, token_counter: Any = None) -> Row:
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


def _cli_rsi(
    ctx: typer.Context,
    bundle: Annotated[list[Path], typer.Option("--bundle")],
    dev_tasks: Annotated[Path, typer.Option("--dev-tasks", help="Canonical TaskDataset directory")],
    out: Annotated[Path, typer.Option("--out")],
    dev_episodes: Annotated[Path | None, typer.Option("--dev-episodes", help="Canonical RunBundle directory")] = None,
    student_model: Annotated[str | None, typer.Option("--student-model")] = None,
    prescribe: Annotated[str | None, typer.Option("--prescribe")] = None,
    target_policy: Annotated[list[str] | None, typer.Option("--target-policy")] = None,
    target_write_tool: Annotated[list[str] | None, typer.Option("--target-write-tool")] = None,
    seed_override: Annotated[list[str] | None, typer.Option("--seed-override")] = None,
    train_replay_tasks: Annotated[Path | None, typer.Option("--train-replay-tasks")] = None,
    train_replay_episodes: Annotated[Path | None, typer.Option("--train-replay-episodes")] = None,
    offline_fixture: Annotated[Path | None, typer.Option("--offline-fixture")] = None,
    quota: Annotated[int, typer.Option("--quota")] = 60,
    rng_seed: Annotated[int, typer.Option("--rng-seed")] = 0,
    max_llm_tokens: Annotated[int, typer.Option("--max-llm-tokens")] = 1_000_000,
    max_candidates: Annotated[int, typer.Option("--max-candidates")] = 120,
    base_checkpoint: Annotated[str, typer.Option("--base-checkpoint")] = QWEN_MODEL,
    train_seed: Annotated[list[int] | None, typer.Option("--train-seed")] = None,
    model: Annotated[str, typer.Option("--model")] = DEFAULT_MODEL,
    auditor_model: Annotated[str | None, typer.Option("--auditor-model")] = None,
    teacher_model: Annotated[str | None, typer.Option("--teacher-model")] = None,
    teacher_base_url: Annotated[str | None, typer.Option("--teacher-base-url")] = None,
    tokenizer: Annotated[str | None, typer.Option("--tokenizer")] = None,
    base_url: Annotated[str | None, typer.Option("--base-url")] = None,
    dry_run_offline: Annotated[bool, typer.Option("--dry-run-offline")] = False,
) -> int:
    if bool(dev_episodes) == bool(student_model):
        cli_error("supply exactly one of --dev-episodes or --student-model", code=2)
    if bool(train_replay_tasks) != bool(train_replay_episodes) or dry_run_offline != bool(offline_fixture):
        cli_error("supply replay pair together and --dry-run-offline with --offline-fixture", code=2)
    if quota < 1 or min(max_candidates, max_llm_tokens) < 0 or (not dry_run_offline and not os.getenv("OPENAI_API_KEY")):
        cli_error("invalid quota/synthesis limits or missing OPENAI_API_KEY for live synthesis", code=2)
    loader = ctx.obj
    if (tokenizer or not dry_run_offline) and loader is None:
        raise ValueError("HF tokenizer requested without token_counter_loader (invoke via `foundry` CLI)")
    ns = SimpleNamespace(
        bundle=bundle, dev_tasks=dev_tasks, dev_episodes=dev_episodes, student_model=student_model,
        prescribe=prescribe, target_policy=list(target_policy or ()), target_write_tool=list(target_write_tool or ()),
        seed_override=list(seed_override or ()), train_replay_tasks=train_replay_tasks,
        train_replay_episodes=train_replay_episodes, out=out, offline_fixture=offline_fixture,
        quota=quota, rng_seed=rng_seed, max_llm_tokens=max_llm_tokens, max_candidates=max_candidates,
        base_checkpoint=base_checkpoint, train_seed=train_seed, model=model, auditor_model=auditor_model,
        teacher_model=teacher_model, teacher_base_url=teacher_base_url, tokenizer=tokenizer,
        base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1") if base_url is None else base_url,
        dry_run_offline=dry_run_offline,
    )
    token_counter = loader(tokenizer or QWEN_MODEL, dry_run_offline) if (tokenizer or not dry_run_offline) and loader else None
    result = run_rsi_cycle(ns, token_counter=token_counter)
    print(json.dumps({"manifest": str(out / "rsi_manifest.json"), "budget_match": result["budget_match"]}))
    return 0 if all(arm["count"] for arm in result["sft"].values()) else 1


def main(
    argv: Sequence[str] | None = None,
    *,
    token_counter_loader: Callable[[str, bool], Any] | None = None,
) -> int:
    return run_cli(_cli_rsi, argv, prog="foundry rsi", obj=token_counter_loader, help_text=__doc__)
