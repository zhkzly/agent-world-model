"""Command-line entry point for Foundry V2."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Callable, Sequence
from contextlib import ExitStack, closing, redirect_stdout
from dataclasses import replace
from functools import partial
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory

COMMANDS = {
    "build-env": "build_env",
    "synthesize": "v4-discover",
    "audit": "audit_tasks",
    "rsi": "run_rsi_e2e",
    "train": "train_qlora_3060",
    "eval": "eval_clinic",
    "summarize": "summarize_gpu_results",
}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="foundry", description=__doc__)
    parser.add_argument("command", choices=("verify-freeze", "serve-mcp", "v4-discover", "run", *COMMANDS))
    parser.add_argument("args", nargs=argparse.REMAINDER, help="Arguments for the selected command")
    args = parser.parse_args(argv)
    if args.command == "verify-freeze":
        return _verify_freeze(args.args)
    if args.command == "serve-mcp":
        return _serve_mcp(args.args)
    if args.command == "run":
        return _run(args.args)
    if args.command == "v4-discover" or COMMANDS.get(args.command) == "v4-discover":
        return _v4_discover(args.args)

    script_main: Callable[[Sequence[str]], int | None] = import_module(f"scripts.{COMMANDS[args.command]}").main
    return script_main(args.args) or 0


def _v4_discover(argv: Sequence[str]) -> int:
    from foundry_v2.env_gen.loader import load_env_package
    from foundry_v2.rsi.diagnose import DeficitSpec, check_domains
    from foundry_v2.task_gen.pipeline import run_pipeline
    from foundry_v2.task_gen.public_env import InvocationBudget
    from foundry_v2.task_spec import SynthesisRequest
    from foundry_v2.task_spec.screen import DriverFactory

    parser = argparse.ArgumentParser(prog="foundry v4-discover", description="Discover verified task families, with optional live refinement.")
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
    args = parser.parse_args(argv)
    loaded = load_env_package(args.bundle)
    domain = loaded.spec_pack.domain_id
    deficit = DeficitSpec.from_dict(json.loads(args.deficit.read_text())) if args.deficit else None
    check_domains((domain,), deficit.allowed_domains if deficit else (domain,))
    request = SynthesisRequest(rng_seed=args.seed)
    if deficit:
        request = replace(request, mode="targeted", quotas_by_bucket=deficit.quotas_by_bucket,
                          target_mechanisms=deficit.target_mechanisms, target_policies=deficit.target_policies,
                          target_write_tools=deficit.target_write_tools)
    verbalizer = auditor = None
    teacher: DriverFactory | None = None
    if args.live:
        from foundry_v2.env_gen.backend import OpenAIJSONBackend
        from foundry_v2.task_gen.verbalize import BudgetTeacher

        if not (key := os.getenv("OPENAI_API_KEY")):
            parser.error("OPENAI_API_KEY is required with --live")
        route = {"base_url": args.base_url, "api_key": key}
        verbalizer = OpenAIJSONBackend(args.model, **route)
        teacher = partial(BudgetTeacher, model_id=args.teacher_model or args.model, **route)
        auditor = OpenAIJSONBackend(args.auditor_model or args.model, **route)
    print(json.dumps(run_pipeline(loaded, args.out, request, budget=InvocationBudget(args.max_invocations),
                                  limit=args.max_families, resume=args.resume,
                                  weights=deficit.bd_feature_weights if deficit else None, cache_dir=args.cache_dir,
                                  max_llm_tokens=args.max_llm_tokens, verbalizer_backend=verbalizer,
                                  teacher_factory=teacher, auditor_backend=auditor), sort_keys=True))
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


def _clinic_bench_dir() -> Path:
    here = Path(__file__).resolve()
    return next(
        (cand / "benchmarks" / "clinic_ops" for cand in (here.parents[2], here.parents[1])
         if (cand / "benchmarks" / "clinic_ops").is_dir()),
        here.parents[2] / "benchmarks" / "clinic_ops",
    )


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
                from benchmarks.clinic_ops.suite import build_clinic_suite

                from foundry_v2.env_gen.clinic_adapter import clinic_taskset_digest, load_clinic_env_package

                bench = _clinic_bench_dir()
                loaded = load_clinic_env_package(bench, seed_db=Path(tmp) / "clinic_seed.db")
                specs = {(t.domain_id, t.task_id): t for t in build_clinic_suite()}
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


def _verify_freeze(argv: Sequence[str]) -> int:
    from foundry_v2.env_gen.clinic_adapter import verify_clinic_freeze

    parser = argparse.ArgumentParser(prog="foundry verify-freeze", description="Verify the frozen clinic_ops benchmark.")
    parser.parse_args(argv)
    bench_dir = _clinic_bench_dir()
    try:
        manifest = verify_clinic_freeze(bench_dir)
        digest = hashlib.sha256((bench_dir / "FREEZE.json").read_bytes()).hexdigest()
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    print(json.dumps({"status": "ok", "manifest_sha256": digest, "task_count": manifest["task_count"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
