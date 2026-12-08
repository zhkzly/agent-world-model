"""Self-contained command-line entry point for Foundry V2 (zero scripts/ imports, lazy GPU)."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Sequence
from contextlib import ExitStack, closing, redirect_stdout
from dataclasses import replace
from functools import partial
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Literal

import typer

from foundry_v2.rsi.cli_util import FORWARD_CTX, cli_error, make_typer, run_cli

_APP = make_typer(__doc__, group=True)
_RUN_APP = make_typer("RunBundle operations.", group=True)
_DATASET_APP = make_typer("DerivedDataset publishing and verification.", group=True)
_EXPORT_APP = make_typer("External trainer dataset exporters.", group=True)
_TRAIN_APP = make_typer("12GB QLoRA training entry points.", group=True)
_EVAL_APP = make_typer("Evaluation RunBundle producers.", group=True)
_SPEC_AUDIT_APP = make_typer("Deterministic spec/taskset audit & slicing.", group=True)
for _name, _sub in (
    ("run", _RUN_APP),
    ("dataset", _DATASET_APP),
    ("export", _EXPORT_APP),
    ("train", _TRAIN_APP),
    ("eval", _EVAL_APP),
    ("spec-audit", _SPEC_AUDIT_APP),
):
    _APP.add_typer(_sub, name=_name)


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(_APP, argv, prog="foundry")


@_APP.command("build-env", help="Build a qualified stateful EnvPackage.")
def _build_env(
    doc: Annotated[list[Path], typer.Option("--doc", help="Repeat --doc for mixed inputs")],
    out: Annotated[Path, typer.Option("--out")],
    builder: Annotated[Literal["api", "codex"], typer.Option("--builder")] = "api",
    model: Annotated[str | None, typer.Option("--model", help="API generation model, or Codex ingestion model")] = None,
    ingest_model: Annotated[str | None, typer.Option("--ingest-model", help="Override the ingestion model for the Codex builder")] = None,
    min_seed_rows: Annotated[int | None, typer.Option("--min-seed-rows", help="Defaults to 180 for Codex and 60 for API")] = None,
    max_repair_rounds: Annotated[int, typer.Option("--max-repair-rounds")] = 3,
    timeout: Annotated[float, typer.Option("--timeout")] = 240.0,
) -> int:
    from foundry_v2.env_gen import OpenAIJSONBackend, compile_environment
    from foundry_v2.env_gen.backend import DEFAULT_MODEL

    chosen_model = (ingest_model if builder == "codex" else None) or model or (
        "gpt-6.2-astra" if builder == "codex" else DEFAULT_MODEL
    )
    minimum = min_seed_rows if min_seed_rows is not None else (180 if builder == "codex" else 60)
    report = compile_environment(
        doc, out, OpenAIJSONBackend(model=chosen_model, timeout=timeout),
        max_repair_rounds=max_repair_rounds, builder=builder, min_seed_rows=minimum,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["qualified"] else 1


@_APP.command("synthesize", help="Discover verified task families.")
@_APP.command("v4-discover", help="Discover verified task families.")
def _v4_discover(
    bundle: Annotated[Path, typer.Option("--bundle")],
    out: Annotated[Path, typer.Option("--out")],
    seed: Annotated[int, typer.Option("--seed")] = 0,
    max_families: Annotated[int, typer.Option("--max-families")] = 20,
    max_invocations: Annotated[int, typer.Option("--max-invocations")] = 15000,
    deficit: Annotated[Path | None, typer.Option("--deficit")] = None,
    resume: Annotated[bool, typer.Option("--resume")] = False,
    live: Annotated[bool, typer.Option("--live")] = False,
    model: Annotated[str, typer.Option("--model")] = "gpt-6.2-sol",
    teacher_model: Annotated[str | None, typer.Option("--teacher-model")] = None,
    auditor_model: Annotated[str | None, typer.Option("--auditor-model")] = None,
    base_url: Annotated[str | None, typer.Option("--base-url")] = None,
    max_llm_tokens: Annotated[int | None, typer.Option("--max-llm-tokens")] = None,
    cache_dir: Annotated[Path | None, typer.Option("--cache-dir")] = None,
    timeout: Annotated[float, typer.Option("--timeout")] = 240.0,
) -> int:
    from foundry_v2.env_gen.loader import load_env_package
    from foundry_v2.rsi.diagnose import DeficitSpec, check_domains
    from foundry_v2.task_gen.pipeline import run_pipeline
    from foundry_v2.task_gen.public_env import InvocationBudget
    from foundry_v2.task_spec import SynthesisRequest
    from foundry_v2.task_spec.screen import DriverFactory

    loaded = load_env_package(bundle)
    domain = loaded.spec_pack.domain_id
    parsed_deficit = DeficitSpec.from_dict(json.loads(deficit.read_text())) if deficit else None
    check_domains((domain,), parsed_deficit.allowed_domains if parsed_deficit else (domain,))
    request = SynthesisRequest(rng_seed=seed)
    if parsed_deficit:
        request = replace(
            request, mode="targeted", quotas_by_bucket=parsed_deficit.quotas_by_bucket,
            target_mechanisms=parsed_deficit.target_mechanisms, target_policies=parsed_deficit.target_policies,
            target_write_tools=parsed_deficit.target_write_tools,
        )
    verbalizer = auditor = None
    teacher: DriverFactory | None = None
    resolved_url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1") if base_url is None else base_url
    if live:
        from foundry_v2.env_gen.backend import OpenAIJSONBackend
        from foundry_v2.task_gen.verbalize import BudgetTeacher

        if not (key := os.getenv("OPENAI_API_KEY")):
            cli_error("OPENAI_API_KEY is required with --live", code=2)
        verbalizer = OpenAIJSONBackend(model, base_url=resolved_url, api_key=key, timeout=timeout)
        teacher = partial(BudgetTeacher, model_id=teacher_model or model, base_url=resolved_url, api_key=key, timeout=timeout)
        auditor = OpenAIJSONBackend(auditor_model or model, base_url=resolved_url, api_key=key, timeout=timeout)
    print(json.dumps(run_pipeline(
        loaded, out, request, budget=InvocationBudget(max_invocations), limit=max_families,
        resume=resume, weights=parsed_deficit.bd_feature_weights if parsed_deficit else None, cache_dir=cache_dir,
        max_llm_tokens=max_llm_tokens, verbalizer_backend=verbalizer, teacher_factory=teacher,
        auditor_backend=auditor,
    ), sort_keys=True))
    return 0


@_APP.command("serve-mcp", help="Serve a validated environment over JSON-RPC.")
def _serve_mcp(
    bundle: Annotated[Path, typer.Option("--bundle")],
    work_db: Annotated[Path | None, typer.Option("--work-db")] = None,
    clock_utc: Annotated[str | None, typer.Option("--clock-utc")] = None,
) -> int:
    from foundry_v2.env_gen.loader import load_env_package
    from foundry_v2.mcp.server import serve_mcp_stdio
    from foundry_v2.types import ValidatedEnvironment

    stdout = sys.stdout
    with ExitStack() as stack:
        stack.enter_context(redirect_stdout(sys.stderr))
        resolved_db = work_db or Path(stack.enter_context(TemporaryDirectory())) / "work.db"
        loaded = load_env_package(bundle)
        env = stack.enter_context(closing(ValidatedEnvironment(loaded.env_factory(resolved_db))))
        env.reset({"clock_utc": clock_utc} if clock_utc else None)
        serve_mcp_stdio(env, sys.stdin, stdout)
    return 0


@_RUN_APP.command("regrade", help="Deterministically replay and regrade a RunBundle with 0 LLM calls.")
def _run_regrade(
    run: Annotated[Path, typer.Option("--run")],
    taskset: Annotated[Path | None, typer.Option("--taskset")] = None,
    clinic: Annotated[bool, typer.Option("--clinic")] = False,
    bundle: Annotated[list[Path] | None, typer.Option("--bundle")] = None,
    out: Annotated[Path | None, typer.Option("--out")] = None,
) -> int:
    from foundry_v2.env_gen.loader import load_env_package
    from foundry_v2.task_spec.regrade import regrade_run_bundle

    if bool(taskset) == bool(clinic):
        cli_error("supply exactly one of --taskset or --clinic", code=2)
    bundles = list(bundle or ())
    if taskset is not None and not bundles:
        cli_error("--taskset requires at least one --bundle", code=2)
    try:
        with TemporaryDirectory(prefix="foundry-cli-regrade-") as tmp:
            if clinic:
                from foundry_v2.env_gen.clinic_adapter import (
                    clinic_taskset_digest,
                    default_clinic_bench_dir,
                    load_clinic_env_package,
                    load_clinic_suite,
                )

                bench = default_clinic_bench_dir()
                loaded = load_clinic_env_package(bench, seed_db=Path(tmp) / "clinic_seed.db")
                specs = {(t.domain_id, t.task_id): t for t in load_clinic_suite(bench)}
                report = regrade_run_bundle(
                    run, env_packages={loaded.spec_pack.domain_id: loaded},
                    task_specs=specs, expected_taskset_digest=clinic_taskset_digest(bench), out_dir=out,
                )
            else:
                assert taskset is not None
                envs = {e.spec_pack.domain_id: e for e in (load_env_package(p) for p in bundles)}
                report = regrade_run_bundle(run, env_packages=envs, taskset_dir=taskset, out_dir=out)
    except (OSError, ValueError, KeyError) as exc:
        cli_error(f"foundry run regrade: {exc}", code=1)
    print(json.dumps(report.to_dict(), sort_keys=True))
    return 0


@_APP.command("audit", context_settings=FORWARD_CTX, help="Replay witnesses and export a blind audit packet.")
def _audit_fwd(ctx: typer.Context) -> int:
    from foundry_v2.rsi.audit import main as audit_main

    return audit_main(ctx.args)


@_APP.command("scorecard", context_settings=FORWARD_CTX, help="Build a generic multi-arm Scorecard.")
def _scorecard_fwd(ctx: typer.Context) -> int:
    from foundry_v2.rsi.scorecard import main as scorecard_main

    return scorecard_main(ctx.args)


@_APP.command("rsi", context_settings=FORWARD_CTX, help="Run an RSI synthesis/export cycle.")
def _rsi_fwd(ctx: typer.Context) -> int:
    from foundry_v2.rsi.orchestrator import main as rsi_main
    from foundry_v2.train.qlora import load_tokenizer

    return rsi_main(ctx.args, token_counter_loader=load_tokenizer)


@_DATASET_APP.command("publish", context_settings=FORWARD_CTX, help="Publish and seal a DerivedDataset.")
def _dataset_publish_fwd(ctx: typer.Context) -> int:
    from foundry_v2.rsi.publish import main as publish_main
    from foundry_v2.train.qlora import load_tokenizer

    return publish_main(ctx.args, token_counter_loader=load_tokenizer)


@_EXPORT_APP.command("verl-prompts", context_settings=FORWARD_CTX, help="Export verl-compatible RL prompts.")
def _export_verl_fwd(ctx: typer.Context) -> int:
    from foundry_v2.rsi.verl_adapter import main as verl_main

    return verl_main(ctx.args)


@_TRAIN_APP.command("sft", context_settings=FORWARD_CTX, help="Train verified assistant-only SFT.")
def _train_sft_fwd(ctx: typer.Context) -> int:
    from foundry_v2.train.sft import main as sft_main

    return sft_main(ctx.args)


@_TRAIN_APP.command("dpo", context_settings=FORWARD_CTX, help="Train contrastive DPO.")
def _train_dpo_fwd(ctx: typer.Context) -> int:
    from foundry_v2.train.dpo import main as dpo_main

    return dpo_main(ctx.args)


@_TRAIN_APP.command("grpo", context_settings=FORWARD_CTX, help="Train on-policy Dr.GRPO / RLVR.")
def _train_grpo_fwd(ctx: typer.Context) -> int:
    from foundry_v2.train.grpo import main as grpo_main

    return grpo_main(ctx.args)


@_EVAL_APP.command("clinic", context_settings=FORWARD_CTX, help="Evaluate OpenAI/vLLM endpoint on frozen clinic_ops.")
def _eval_clinic_fwd(ctx: typer.Context) -> int:
    from foundry_v2.train.rollout import main_eval_clinic

    return main_eval_clinic(ctx.args)


@_EVAL_APP.command("local", context_settings=FORWARD_CTX, help="Evaluate local Qwen (+ adapter) on clinic_ops or TaskDataset.")
def _eval_local_fwd(ctx: typer.Context) -> int:
    from foundry_v2.train.rollout import main_eval_local

    return main_eval_local(ctx.args)


@_SPEC_AUDIT_APP.command("check", help="Run 4-gate deterministic audit over an EnvPackage (+ optional TaskDataset).")
def _spec_audit_check(
    bundle: Annotated[Path, typer.Option("--bundle")],
    taskset: Annotated[Path | None, typer.Option("--taskset")] = None,
    archive: Annotated[Path | None, typer.Option("--archive")] = None,
    record: Annotated[bool, typer.Option("--record")] = False,
    min_novelty: Annotated[float, typer.Option("--min-novelty")] = 0.25,
    require_taskset: Annotated[bool, typer.Option("--require-taskset")] = False,
) -> int:
    from foundry_v2.rsi.spec_audit import audit_spec_bundle

    try:
        res = audit_spec_bundle(
            bundle, taskset_dir=taskset, archive_path=archive,
            record=record, min_novelty=min_novelty, require_taskset=require_taskset,
        )
    except (OSError, ValueError) as exc:
        cli_error(f"foundry spec-audit check: {exc}", code=1)
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0 if res["passed"] else 1


@_SPEC_AUDIT_APP.command("slice", help="Entry A: operational policy entropy + 1-2 hop cross-doc citation slice.")
def _spec_audit_slice(
    input_paths: Annotated[list[Path], typer.Option("--input")],
    max_docs: Annotated[int, typer.Option("--max-docs")] = 4,
    max_hops: Annotated[int, typer.Option("--max-hops")] = 2,
    min_score: Annotated[float, typer.Option("--min-score")] = 1.0,
) -> int:
    from foundry_v2.rsi.spec_audit import slice_dirty_corpus

    try:
        res = slice_dirty_corpus(input_paths, max_docs=max_docs, max_hops=max_hops, min_score=min_score)
    except (OSError, ValueError) as exc:
        cli_error(f"foundry spec-audit slice: {exc}", code=1)
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


@_SPEC_AUDIT_APP.command("niche", help="Entry C: orthogonal domain-agnostic niche brief from flat archive.jsonl.")
def _spec_audit_niche(
    archive: Annotated[Path | None, typer.Option("--archive")] = None,
    seed: Annotated[int, typer.Option("--seed")] = 0,
    exclude_domain: Annotated[list[str] | None, typer.Option("--exclude-domain")] = None,
    friction_count: Annotated[int, typer.Option("--friction-count")] = 3,
) -> int:
    from foundry_v2.rsi.spec_audit import sample_niche_brief

    try:
        res = sample_niche_brief(
            archive_path=archive, rng_seed=seed, exclude_domains=list(exclude_domain or ()), friction_count=friction_count,
        )
    except (OSError, ValueError) as exc:
        cli_error(f"foundry spec-audit niche: {exc}", code=1)
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


def _copy_tree_no_symlinks(src: Path, dst: Path) -> None:
    from foundry_v2.run_bundle import reject_symlink

    reject_symlink(src, str(src))
    dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.iterdir()):
        reject_symlink(item, str(item))
        if item.name == "__pycache__":
            continue
        if item.is_dir():
            _copy_tree_no_symlinks(item, dst / item.name)
        elif item.is_file():
            copyfile(item, dst / item.name)
        else:
            raise ValueError(f"unsupported filesystem entry in bundle: {item}")


def seal_ood_benchmark(
    bundle_dir: Path, taskset_dir: Path, out_bundle_dir: Path, out_taskset_dir: Path,
) -> dict[str, Any]:
    """Atomically clone and re-seal an EnvPackage + TaskDataset into an isolated sealed_ood benchmark."""
    from foundry_v2.env_gen.loader import load_env_package, parse_env_toml, render_env_toml, write_env_manifest
    from foundry_v2.rsi.diagnose import SEALED_OOD_DOMAINS
    from foundry_v2.run_bundle import reject_symlink
    from foundry_v2.task_spec.dataset import env_ref_from_loaded, load_task_dataset, write_task_dataset

    for p, lbl in ((bundle_dir, "bundle_dir"), (taskset_dir, "taskset_dir"),
                   (out_bundle_dir, "out_bundle_dir"), (out_taskset_dir, "out_taskset_dir")):
        reject_symlink(p, lbl)
    if out_bundle_dir.exists() or out_taskset_dir.exists():
        raise FileExistsError("seal-ood outputs must not already exist")
    resolved = [p.resolve() for p in (bundle_dir, taskset_dir, out_bundle_dir, out_taskset_dir)]
    for i, p1 in enumerate(resolved):
        for p2 in resolved[i + 1:]:
            if p1 == p2 or p1.is_relative_to(p2) or p2.is_relative_to(p1):
                raise ValueError(f"seal-ood paths cannot overlap or nest: {p1} vs {p2}")
    loaded, dataset = load_env_package(bundle_dir), load_task_dataset(taskset_dir)
    domain = loaded.spec_pack.domain_id
    if domain in SEALED_OOD_DOMAINS:
        raise ValueError(f"cannot re-seal frozen OOD domain: {domain}")
    if set(dataset.meta.environments) != {domain} or dataset.meta.task_count < 1:
        raise ValueError("seal-ood requires a non-empty single-domain TaskDataset")
    if env_ref_from_loaded(loaded) != dataset.meta.environments[domain]:
        raise ValueError("mounted EnvPackage digests disagree with TaskDataset")
    if any(bp.seed_override_path is not None for bp in dataset.blueprints):
        raise ValueError("seal-ood does not allow tasks with seed_override_path")
    old_digest = loaded.verify_bundle()
    out_bundle_dir.parent.mkdir(parents=True, exist_ok=True)
    out_taskset_dir.parent.mkdir(parents=True, exist_ok=True)
    with (TemporaryDirectory(dir=out_bundle_dir.parent, prefix=".seal-env-") as tb,
          TemporaryDirectory(dir=out_taskset_dir.parent, prefix=".seal-ts-") as tt):
        sb, st = Path(tb) / "bundle", Path(tt) / "taskset"
        sb.mkdir()
        reject_symlink(sp := bundle_dir / "spec_pack.json", "spec_pack.json")
        copyfile(sp, sb / "spec_pack.json")
        for sub in ("runtime", "seed", "sources", "resources"):
            if (src_sub := bundle_dir / sub).exists() or src_sub.is_symlink():
                _copy_tree_no_symlinks(src_sub, sb / sub)
        (sb / "env.toml").write_text(
            render_env_toml(replace(parse_env_toml(bundle_dir / "env.toml"), policy_role="sealed_ood_eval")),
            encoding="utf-8",
        )
        write_env_manifest(sb)
        sealed_env = load_env_package(sb)
        new_digest = sealed_env.verify_bundle()
        old_p, new_p = f"{old_digest}/", f"{new_digest}/"
        bps = [
            replace(bp, split="sealed_ood", bundle_digest=new_digest, primary_entities=tuple(
                f"{new_p}{e[len(old_p):]}" if e.startswith(old_p) else e for e in bp.primary_entities))
            for bp in dataset.blueprints
        ]
        sealed_ds = write_task_dataset(
            st, bps, environments={domain: env_ref_from_loaded(sealed_env)},
            sampler_name=f"{dataset.meta.sampler_name}+sealed_ood", solutions=(),
        )
        load_task_dataset(st)
        os.rename(sb, out_bundle_dir)
        os.rename(st, out_taskset_dir)
    return {
        "domain_id": domain, "policy_role": "sealed_ood_eval", "split": "sealed_ood",
        "env_digest": new_digest, "taskset_digest": sealed_ds.digest, "task_count": sealed_ds.meta.task_count,
        "out_bundle": str(out_bundle_dir), "out_taskset": str(out_taskset_dir),
    }


@_APP.command("seal-ood", help="Seal an EnvPackage + TaskDataset as sealed_ood.")
def _seal_ood(
    bundle: Annotated[Path, typer.Option("--bundle")],
    taskset: Annotated[Path, typer.Option("--taskset")],
    out_bundle: Annotated[Path, typer.Option("--out-bundle")],
    out_taskset: Annotated[Path, typer.Option("--out-taskset")],
) -> int:
    try:
        res = seal_ood_benchmark(bundle, taskset, out_bundle, out_taskset)
    except (OSError, ValueError) as exc:
        cli_error(f"foundry seal-ood: {exc}", code=1)
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


@_APP.command("verify-freeze", help="Verify the frozen clinic_ops benchmark.")
def _verify_freeze() -> int:
    from foundry_v2.env_gen.clinic_adapter import default_clinic_bench_dir, verify_clinic_freeze
    from foundry_v2.run_bundle import sha256_file

    bench_dir = default_clinic_bench_dir()
    try:
        manifest = verify_clinic_freeze(bench_dir)
        digest = sha256_file(bench_dir / "FREEZE.json")
    except (OSError, ValueError) as exc:
        cli_error(f"foundry verify-freeze: {exc}", code=1)
    print(json.dumps({"status": "ok", "manifest_sha256": digest, "task_count": manifest["task_count"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
