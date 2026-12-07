"""Measure Foundry Core throughput and compare its observations and state with stdio MCP."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from contextlib import closing, redirect_stdout
from itertools import cycle, islice
from math import ceil
from pathlib import Path
from statistics import mean, median
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import cast

from foundry_v2.env_gen.loader import LoadedEnvironment, episode_workspace, load_env_package
from foundry_v2.snapshot import diff_sqlite, diff_workspace
from foundry_v2.task_spec import load_task_dataset
from foundry_v2.types import JSONObject, ToolObservation, ValidatedEnvironment, canonical_json_bytes

type TraceStep = tuple[str, JSONObject, ToolObservation]
CALLS_PER_EPISODE = 8


def assert_mcp_parity(
    bundle: LoadedEnvironment,
    core_db: Path,
    mcp_db: Path,
    clock_utc: str | None,
    trace: Sequence[TraceStep],
) -> tuple[int, int]:
    """Replay a Core trace via the installed CLI, then reopen and compare both state planes."""
    assert len(trace) >= 7 and bundle.seed_workspace is not None
    command = [sys.executable, "-m", "foundry_v2.cli", "serve-mcp",
               "--bundle", str(bundle.bundle_dir), "--work-db", str(mcp_db.resolve())]
    if clock_utc:
        command.extend(["--clock-utc", clock_utc])
    requests = [
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "foundry-env-bench", "version": "0.1.0"},
        }},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        *({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
          for i, (tool, args, _) in enumerate(trace, 1)),
    ]
    data = "".join(json.dumps(request) + "\n" for request in requests)
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          cwd=mcp_db.parent, encoding="utf-8") as server:
        try:
            stdout, stderr = server.communicate(data, timeout=30)
        except subprocess.TimeoutExpired:
            server.kill()
            server.communicate()
            raise
        assert server.returncode == 0, f"MCP server exited with {server.returncode}\n{stderr}"

    responses = [json.loads(line) for line in stdout.splitlines()]
    assert len(responses) == len(trace) + 1, f"Unexpected MCP response count: {len(responses)}"
    assert responses[0] == {"jsonrpc": "2.0", "id": 0, "result": {
        "protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
        "serverInfo": {"name": "foundry-v2", "version": "0.1.0"},
    }}
    for i, ((tool, _, obs), response) in enumerate(zip(trace, responses[1:], strict=True), 1):
        expected = canonical_json_bytes(obs)
        assert response == {
            "jsonrpc": "2.0", "id": i, "result": {
                "content": [{"type": "text", "text": expected.decode()}],
                "structuredContent": obs,
                "isError": not obs["ok"],
            },
        }, f"MCP observation mismatch at step {i} ({tool}): {response!r}"
        assert canonical_json_bytes(response["result"]["structuredContent"]) == expected, f"Step {i} ({tool})"

    rows = diff_sqlite(bundle.seed_db, core_db, bundle.primary_keys)
    assert rows and diff_sqlite(bundle.seed_db, mcp_db, bundle.primary_keys) == rows, "SQLite diff mismatch or empty"
    files = diff_workspace(bundle.seed_workspace, episode_workspace(core_db))
    assert files and diff_workspace(bundle.seed_workspace, episode_workspace(mcp_db)) == files, (
        "Workspace diff mismatch or empty"
    )
    return len(rows), len(files)


def _select_solution_trace(
    loaded: LoadedEnvironment,
    taskset_dir: Path,
    core_db: Path,
    *,
    task_id: str | None = None,
    clock_override: str | None = None,
) -> tuple[str | None, list[TraceStep]]:
    if loaded.seed_workspace is None:
        raise ValueError(f"{loaded.bundle_dir}: two-plane MCP parity benchmark requires a seed workspace")
    dataset = load_task_dataset(taskset_dir)
    domain = loaded.spec_pack.domain_id
    candidates = [
        bp for bp in dataset.blueprints
        if bp.domain_id == domain and (task_id is None or bp.task_id == task_id)
        and (bp.domain_id, bp.task_id) in dataset.solutions
    ]
    for bp in candidates:
        solution = dataset.solutions[(bp.domain_id, bp.task_id)]
        raw_turns = solution.get("turns")
        turns = raw_turns if isinstance(raw_turns, list) else []
        calls: list[JSONObject] = []
        for turn in turns:
            if isinstance(turn, dict):
                raw_calls = turn.get("calls")
                if isinstance(raw_calls, list):
                    calls.extend(c for c in raw_calls if isinstance(c, dict))
        if len(calls) < 7:
            continue
        clock = clock_override or cast(str | None, (bp.reset_start or {}).get("clock_utc"))
        start: JSONObject | None = {"clock_utc": clock} if clock else None
        trace: list[TraceStep] = []
        with closing(ValidatedEnvironment(loaded.env_factory(core_db))) as env:
            env.reset(start)
            for call in calls:
                name = str(call["tool_name"])
                arguments = cast(JSONObject, call["arguments"])
                obs = env.invoke(name, arguments)
                trace.append((name, arguments, obs))
        if diff_sqlite(loaded.seed_db, core_db, loaded.primary_keys) and diff_workspace(
            loaded.seed_workspace, episode_workspace(core_db),
        ):
            return clock, trace
    raise ValueError(
        f"no qualifying solution in {taskset_dir} for domain {domain!r} "
        "(need >= 7 tool calls mutating both SQLite and workspace)"
    )


def _measure_core(
    env: ValidatedEnvironment,
    start: JSONObject | None,
    trace: Sequence[TraceStep],
    resets: int,
    steps: int,
) -> dict[str, float]:
    reset_times = []
    for _ in range(resets):
        before = perf_counter()
        env.reset(start)
        reset_times.append(perf_counter() - before)

    elapsed = 0.0
    for index, (tool, arguments, expected) in enumerate(islice(cycle(trace), steps)):
        if index % len(trace) == 0:
            env.reset(start)
        before = perf_counter()
        observed = env.invoke(tool, arguments)
        elapsed += perf_counter() - before
        assert observed == expected, f"Core workload diverged at step {index + 1} ({tool})"

    reset_mean, step_mean = mean(reset_times), elapsed / steps
    episode_seconds = CALLS_PER_EPISODE * step_mean
    return {
        "warm_reset_p50_ms": median(reset_times) * 1000,
        "warm_reset_p95_ms": sorted(reset_times)[ceil(0.95 * resets) - 1] * 1000,
        "warm_reset_mean_ms": reset_mean * 1000,
        "env_steps_per_sec": steps / elapsed,
        "avg_step_ms": step_mean * 1000,
        "estimated_episodes_per_hr": 3600 / episode_seconds,
        "estimated_episodes_per_hr_with_reset": 3600 / (reset_mean + episode_seconds),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True, help="Two-plane EnvPackage directory")
    parser.add_argument("--taskset", type=Path, required=True, help="Canonical TaskDataset with verified solutions")
    parser.add_argument("--task-id", help="Optional specific task_id to replay")
    parser.add_argument("--clock-utc", help="Optional UTC clock override")
    parser.add_argument("--resets", type=int, default=50)
    parser.add_argument("--steps", type=int, default=500)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.resets < 1 or args.steps < 1:
        parser.error("--resets and --steps must be positive")

    with redirect_stdout(sys.stderr), TemporaryDirectory(prefix="foundry-mcp-bench-") as directory:
        loaded = load_env_package(args.bundle)
        scratch = Path(directory)
        core_db = scratch / "core.db"
        clock_utc, trace = _select_solution_trace(
            loaded, args.taskset, core_db, task_id=args.task_id, clock_override=args.clock_utc,
        )
        start: JSONObject | None = {"clock_utc": clock_utc} if clock_utc else None
        sqlite_changes, workspace_changes = assert_mcp_parity(loaded, core_db, scratch / "mcp.db", clock_utc, trace)
        with closing(ValidatedEnvironment(loaded.env_factory(scratch / "timing.db"))) as env:
            timings = _measure_core(env, start, trace, args.resets, args.steps)

    summary = {
        "bundle": str(args.bundle),
        "taskset": str(args.taskset),
        "clock_utc": clock_utc or loaded.spec_pack.clock_utc,
        "resets": args.resets,
        "steps": args.steps,
        "calls_per_episode": CALLS_PER_EPISODE,
        **timings,
        "parity_passed": True,
        "parity_steps": len(trace),
        "parity_tool_calls": [tool for tool, _, _ in trace],
        "parity_sqlite_changes": sqlite_changes,
        "parity_workspace_changes": workspace_changes,
    }
    output = json.dumps(summary, indent=2) + "\n"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(output, encoding="utf-8")
    print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
