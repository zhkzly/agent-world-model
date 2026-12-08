"""Self-contained command-line entry point for Foundry V2 (zero scripts/ imports, lazy GPU)."""

from __future__ import annotations

import argparse
import hashlib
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
from typing import Any

_COMMANDS = (
    "verify-freeze", "serve-mcp", "build-env", "v4-discover", "synthesize",
    "audit", "run", "dataset", "export", "train", "eval", "scorecard", "rsi", "spec-audit", "seal-ood",
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="foundry", description=__doc__)
    parser.add_argument("command", choices=_COMMANDS)
    parser.add_argument("args", nargs=argparse.REMAINDER, help="Arguments for the selected command")
    args = parser.parse_args(argv)
    cmd = args.command
    if cmd == "verify-freeze":
        return _verify_freeze(args.args)
    if cmd == "serve-mcp":
        return _serve_mcp(args.args)
    if cmd == "build-env":
        return _build_env(args.args)
    if cmd in ("v4-discover", "synthesize"):
        return _v4_discover(args.args)
    if cmd == "audit":
        from foundry_v2.rsi.audit import main as audit_main

        return audit_main(args.args)
    if cmd == "run":
        return _run(args.args)
    if cmd == "dataset":
        return _dataset(args.args)
    if cmd == "export":
        return _export(args.args)
    if cmd == "train":
        return _train(args.args)
    if cmd == "eval":
        return _eval(args.args)
    if cmd == "scorecard":
        from foundry_v2.rsi.scorecard import main as scorecard_main

        return scorecard_main(args.args)
    if cmd == "spec-audit":
        return _spec_audit(args.args)
    if cmd == "seal-ood":
        return _seal_ood(args.args)
    from foundry_v2.rsi.orchestrator import main as rsi_main
    from foundry_v2.train.qlora import load_tokenizer

    return rsi_main(args.args, token_counter_loader=load_tokenizer)


def _build_env(argv: Sequence[str]) -> int:
    from foundry_v2.env_gen import OpenAIJSONBackend, compile_environment
    from foundry_v2.env_gen.backend import DEFAULT_MODEL

    parser = argparse.ArgumentParser(prog="foundry build-env", description="Build a qualified stateful EnvPackage.")
    parser.add_argument("--doc", action="append", type=Path, required=True, help="Repeat --doc for mixed inputs")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--builder", choices=("api", "codex"), default="api")
    parser.add_argument("--model", help="API generation model, or Codex ingestion model")
    parser.add_argument("--ingest-model", help="Override the ingestion model for the Codex builder")
    parser.add_argument("--min-seed-rows", type=int, help="Defaults to 180 for Codex and 60 for API")
    parser.add_argument("--max-repair-rounds", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=240.0)
    args = parser.parse_args(argv)
    model = (args.ingest_model if args.builder == "codex" else None) or args.model or (
        "gpt-6.2-astra" if args.builder == "codex" else DEFAULT_MODEL
    )
    minimum = args.min_seed_rows if args.min_seed_rows is not None else (180 if args.builder == "codex" else 60)
    report = compile_environment(
        args.doc, args.out, OpenAIJSONBackend(model=model, timeout=args.timeout), max_repair_rounds=args.max_repair_rounds,
        builder=args.builder, min_seed_rows=minimum,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["qualified"] else 1


def _v4_discover(argv: Sequence[str]) -> int:
    from foundry_v2.env_gen.loader import load_env_package
    from foundry_v2.rsi.diagnose import DeficitSpec, check_domains
    from foundry_v2.task_gen.pipeline import run_pipeline
    from foundry_v2.task_gen.public_env import InvocationBudget
    from foundry_v2.task_spec import SynthesisRequest
    from foundry_v2.task_spec.screen import DriverFactory

    parser = argparse.ArgumentParser(prog="foundry v4-discover", description="Discover verified task families.")
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--max-families", type=int, default=20)
    parser.add_argument("--max-invocations", type=int, default=15000)
    parser.add_argument("--deficit", type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--model", default="gpt-6.2-sol")
    parser.add_argument("--teacher-model")
    parser.add_argument("--auditor-model")
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"))
    parser.add_argument("--max-llm-tokens", type=int)
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--timeout", type=float, default=240.0)
    args = parser.parse_args(argv)
    loaded = load_env_package(args.bundle)
    domain = loaded.spec_pack.domain_id
    deficit = DeficitSpec.from_dict(json.loads(args.deficit.read_text())) if args.deficit else None
    check_domains((domain,), deficit.allowed_domains if deficit else (domain,))
    request = SynthesisRequest(rng_seed=args.seed)
    if deficit:
        request = replace(
            request, mode="targeted", quotas_by_bucket=deficit.quotas_by_bucket,
            target_mechanisms=deficit.target_mechanisms, target_policies=deficit.target_policies,
            target_write_tools=deficit.target_write_tools,
        )
    verbalizer = auditor = None
    teacher: DriverFactory | None = None
    if args.live:
        from foundry_v2.env_gen.backend import OpenAIJSONBackend
        from foundry_v2.task_gen.verbalize import BudgetTeacher

        if not (key := os.getenv("OPENAI_API_KEY")):
            parser.error("OPENAI_API_KEY is required with --live")
        route = {"base_url": args.base_url, "api_key": key}
        verbalizer = OpenAIJSONBackend(args.model, timeout=args.timeout, **route)
        teacher = partial(BudgetTeacher, model_id=args.teacher_model or args.model, timeout=args.timeout, **route)
        auditor = OpenAIJSONBackend(args.auditor_model or args.model, timeout=args.timeout, **route)
    print(json.dumps(run_pipeline(
        loaded, args.out, request, budget=InvocationBudget(args.max_invocations), limit=args.max_families,
        resume=args.resume, weights=deficit.bd_feature_weights if deficit else None, cache_dir=args.cache_dir,
        max_llm_tokens=args.max_llm_tokens, verbalizer_backend=verbalizer, teacher_factory=teacher,
        auditor_backend=auditor,
    ), sort_keys=True))
    return 0


def _serve_mcp(argv: Sequence[str]) -> int:
    from foundry_v2.env_gen.loader import load_env_package
    from foundry_v2.mcp.server import serve_mcp_stdio
    from foundry_v2.types import ValidatedEnvironment

    parser = argparse.ArgumentParser(prog="foundry serve-mcp", description="Serve a validated environment over JSON-RPC.")
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--work-db", type=Path)
    parser.add_argument("--clock-utc")
    args = parser.parse_args(argv)
    stdout = sys.stdout
    with ExitStack() as stack:
        stack.enter_context(redirect_stdout(sys.stderr))
        work_db = args.work_db or Path(stack.enter_context(TemporaryDirectory())) / "work.db"
        loaded = load_env_package(args.bundle)
        env = stack.enter_context(closing(ValidatedEnvironment(loaded.env_factory(work_db))))
        env.reset({"clock_utc": args.clock_utc} if args.clock_utc else None)
        serve_mcp_stdio(env, sys.stdin, stdout)
    return 0


def _run(argv: Sequence[str]) -> int:
    from foundry_v2.env_gen.loader import load_env_package
    from foundry_v2.task_spec.regrade import regrade_run_bundle

    parser = argparse.ArgumentParser(prog="foundry run", description="RunBundle operations.")
    sub = parser.add_subparsers(dest="subcommand", required=True)
    rg = sub.add_parser("regrade", help="Deterministically replay and regrade a RunBundle with 0 LLM calls.")
    rg.add_argument("--run", type=Path, required=True)
    mode = rg.add_mutually_exclusive_group(required=True)
    mode.add_argument("--taskset", type=Path)
    mode.add_argument("--clinic", action="store_true")
    rg.add_argument("--bundle", type=Path, action="append", default=[])
    rg.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        with TemporaryDirectory(prefix="foundry-cli-regrade-") as tmp:
            if args.clinic:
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
                    args.run, env_packages={loaded.spec_pack.domain_id: loaded},
                    task_specs=specs, expected_taskset_digest=clinic_taskset_digest(bench), out_dir=args.out,
                )
            else:
                if not args.bundle:
                    parser.error("--taskset requires at least one --bundle")
                envs = {e.spec_pack.domain_id: e for e in (load_env_package(p) for p in args.bundle)}
                report = regrade_run_bundle(args.run, env_packages=envs, taskset_dir=args.taskset, out_dir=args.out)
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"foundry run regrade: {exc}\n")
    print(json.dumps(report.to_dict(), sort_keys=True))
    return 0


def _dataset(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="foundry dataset", description="DerivedDataset publishing and verification.")
    parser.add_argument("subcommand", choices=("publish",))
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    from foundry_v2.rsi.publish import main as publish_main
    from foundry_v2.train.qlora import load_tokenizer

    return publish_main(args.args, token_counter_loader=load_tokenizer)


def _export(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="foundry export", description="External trainer dataset exporters.")
    parser.add_argument("subcommand", choices=("verl-prompts",))
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    from foundry_v2.rsi.verl_adapter import main as verl_main

    return verl_main(args.args)


def _train(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="foundry train", description="12GB QLoRA training entry points.")
    parser.add_argument("method", choices=("sft", "dpo", "grpo"))
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.method == "sft":
        from foundry_v2.train.sft import main as sft_main

        return sft_main(args.args)
    if args.method == "dpo":
        from foundry_v2.train.dpo import main as dpo_main

        return dpo_main(args.args)
    from foundry_v2.train.grpo import main as grpo_main

    return grpo_main(args.args)


def _eval(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="foundry eval", description="Evaluation RunBundle producers.")
    parser.add_argument("target", choices=("clinic", "local"))
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    from foundry_v2.train.rollout import main_eval_clinic, main_eval_local

    return main_eval_clinic(args.args) if args.target == "clinic" else main_eval_local(args.args)


def _spec_audit(argv: Sequence[str]) -> int:
    from foundry_v2.rsi.spec_audit import audit_spec_bundle, sample_niche_brief, slice_dirty_corpus

    parser = argparse.ArgumentParser(prog="foundry spec-audit", description="Deterministic spec/taskset audit & slicing.")
    sub = parser.add_subparsers(dest="subcommand", required=True)
    chk = sub.add_parser("check", help="Run 4-gate deterministic audit over an EnvPackage (+ optional TaskDataset).")
    chk.add_argument("--bundle", type=Path, required=True)
    chk.add_argument("--taskset", type=Path)
    chk.add_argument("--archive", type=Path)
    chk.add_argument("--record", action="store_true")
    chk.add_argument("--min-novelty", type=float, default=0.25)
    chk.add_argument("--require-taskset", action="store_true")
    slc = sub.add_parser("slice", help="Entry A: operational policy entropy + 1-2 hop cross-doc citation slice.")
    slc.add_argument("--input", type=Path, action="append", required=True)
    slc.add_argument("--max-docs", type=int, default=4)
    slc.add_argument("--max-hops", type=int, default=2)
    slc.add_argument("--min-score", type=float, default=1.0)
    nch = sub.add_parser("niche", help="Entry C: orthogonal domain-agnostic niche brief from flat archive.jsonl.")
    nch.add_argument("--archive", type=Path)
    nch.add_argument("--seed", type=int, default=0)
    nch.add_argument("--exclude-domain", action="append", default=[])
    nch.add_argument("--friction-count", type=int, default=3)
    args = parser.parse_args(argv)
    try:
        if args.subcommand == "check":
            res = audit_spec_bundle(
                args.bundle, taskset_dir=args.taskset, archive_path=args.archive,
                record=args.record, min_novelty=args.min_novelty, require_taskset=args.require_taskset,
            )
        elif args.subcommand == "slice":
            res = slice_dirty_corpus(args.input, max_docs=args.max_docs, max_hops=args.max_hops, min_score=args.min_score)
        else:
            res = sample_niche_brief(
                archive_path=args.archive, rng_seed=args.seed, exclude_domains=args.exclude_domain, friction_count=args.friction_count,
            )
    except (OSError, ValueError) as exc:
        parser.exit(1, f"foundry spec-audit {args.subcommand}: {exc}\n")
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0 if (args.subcommand != "check" or res["passed"]) else 1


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


def _seal_ood(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="foundry seal-ood", description="Seal an EnvPackage + TaskDataset as sealed_ood.")
    for flag in ("bundle", "taskset", "out-bundle", "out-taskset"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        res = seal_ood_benchmark(args.bundle, args.taskset, args.out_bundle, args.out_taskset)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"foundry seal-ood: {exc}\n")
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


def _verify_freeze(argv: Sequence[str]) -> int:
    from foundry_v2.env_gen.clinic_adapter import default_clinic_bench_dir, verify_clinic_freeze

    parser = argparse.ArgumentParser(prog="foundry verify-freeze", description="Verify the frozen clinic_ops benchmark.")
    parser.parse_args(argv)
    bench_dir = default_clinic_bench_dir()
    try:
        manifest = verify_clinic_freeze(bench_dir)
        digest = hashlib.sha256((bench_dir / "FREEZE.json").read_bytes()).hexdigest()
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    print(json.dumps({"status": "ok", "manifest_sha256": digest, "task_count": manifest["task_count"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
