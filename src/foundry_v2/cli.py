"""Command-line entry point for Foundry V2."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Callable, Sequence
from importlib import import_module
from pathlib import Path

COMMANDS = {
    "build-env": "build_env",
    "synthesize": "synthesize_tasks",
    "audit": "audit_tasks",
    "rsi": "run_rsi_e2e",
    "train": "train_qlora_3060",
    "eval": "eval_clinic",
    "summarize": "summarize_gpu_results",
}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="foundry", description=__doc__)
    parser.add_argument("command", choices=("verify-freeze", "serve-mcp", *COMMANDS))
    parser.add_argument("args", nargs=argparse.REMAINDER, help="Arguments for the selected command")
    args = parser.parse_args(argv)
    if args.command == "verify-freeze":
        return _verify_freeze(args.args)
    if args.command == "serve-mcp":
        from foundry_v2.mcp.server import main as serve_mcp

        return serve_mcp(args.args)

    script_main: Callable[[Sequence[str]], int | None] = import_module(f"scripts.{COMMANDS[args.command]}").main
    return script_main(args.args) or 0


def _verify_freeze(argv: Sequence[str]) -> int:
    from scripts import eval_clinic

    parser = argparse.ArgumentParser(prog="foundry verify-freeze", description="Verify the frozen clinic_ops benchmark.")
    parser.parse_args(argv)
    repo_root = Path(eval_clinic.__file__).resolve().parents[1]
    bench_dir = repo_root / "benchmarks" / "clinic_ops"
    try:
        manifest = eval_clinic.verify_freeze_manifest(bench_dir)
        digest = hashlib.sha256((bench_dir / "FREEZE.json").read_bytes()).hexdigest()
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    print(json.dumps({"status": "ok", "manifest_sha256": digest, "task_count": manifest["task_count"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
