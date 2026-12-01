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
from typing import Any

from foundry_v2.env_gen.loader import LoadedEnvironment, episode_workspace, load_generated_env
from foundry_v2.snapshot import diff_sqlite, diff_workspace
from foundry_v2.types import JSONObject, JSONValue, ToolObservation, ValidatedEnvironment, canonical_json_bytes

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


def _order_return_trace(env: ValidatedEnvironment) -> list[TraceStep]:
    trace: list[TraceStep] = []

    def call(tool: str, **arguments: JSONValue) -> dict[str, Any]:
        observation = env.invoke(tool, arguments)
        data = observation["data"]
        assert observation["ok"] and isinstance(data, dict), f"{tool} failed: {observation!r}"
        trace.append((tool, arguments, observation))
        return data

    customers = call("search_customers", query="Maya Chen")["customers"]
    assert sum(customer["display_name"] == "Maya Chen" for customer in customers) >= 2
    [inbox_doc] = call("list_workspace_docs", folder="inbox", query="Damaged Mechanical Keyboard at North Quay")["docs"]
    message = json.loads(call("read_workspace_doc", path=inbox_doc["path"])["content"])
    [customer] = [row for row in customers if row["display_name"] == message["customer_name"]
                  and row["email"] == message["email"] and row["office"] == message["office"]]
    inspections = call("list_workspace_docs", folder="returns", query="Mechanical Keyboard inspection")["docs"]
    [inspection] = [doc for doc in inspections if message["email"] in doc["preview"]]
    inspection_text = call("read_workspace_doc", path=inspection["path"])["content"]
    delivered_at = "2026-02-10T12:00:00Z"
    assert all(clue in inspection_text for clue in (message["email"], message["office"], delivered_at, "MK-104"))

    orders = call("find_orders", customer_id=customer["customer_id"], status="delivered")["orders"]
    [order] = [row for row in orders if row["delivered_utc"] == delivered_at
               and row["shipping_office"] == message["office"]]
    order_id = order["order_id"]
    items = call("get_order", order_id=order_id)["items"]
    [keyboard] = [item for item in items if item["sku"] == "MK-104"]
    shipments = call("list_shipments", order_id=order_id)["shipments"]
    assert any(row["status"] == "delivered" and row["delivered_utc"] == delivered_at for row in shipments)
    prior_refunds = call("list_refunds", order_id=order_id)["refunds"]
    request_key = "foundry-mcp-keyboard-parity"
    assert prior_refunds and all(row["request_key"] != request_key for row in prior_refunds)
    refund = call("issue_refund", order_id=order_id, item_id=keyboard["item_id"], quantity=1,
                  reason="damaged", request_key=request_key)
    readback = call("get_refund_by_key", order_id=order_id, request_key=request_key)
    assert readback["refund_id"] == refund["refund_id"] and readback["total_cents"] == keyboard["unit_price_cents"]

    note_path = "returns/maya-north-keyboard-mcp-parity.md"
    note = (f"# Keyboard refund — {message['office']}\n\n"
            f"Refund {refund['refund_id']} covers one damaged MK-104 for {message['email']}.\n")
    call("write_return_note", path=note_path, content=note)
    assert call("read_workspace_doc", path=note_path)["content"] == note
    return trace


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
        # Restore the seed between traces so every timed write changes state.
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
    parser.add_argument("--bundle", type=Path, default=Path(".artifacts/envs/order_ops_v3"))
    parser.add_argument("--clock-utc", help="UTC episode clock within the seeded keyboard refund window")
    parser.add_argument("--resets", type=int, default=50)
    parser.add_argument("--steps", type=int, default=500)
    parser.add_argument("--out", type=Path, default=Path(".artifacts/v3_slice1/mcp_bench.json"))
    args = parser.parse_args(argv)
    if args.resets < 1 or args.steps < 1:
        parser.error("--resets and --steps must be positive")

    start: JSONObject | None = {"clock_utc": args.clock_utc} if args.clock_utc else None
    with redirect_stdout(sys.stderr), TemporaryDirectory(prefix="foundry-mcp-bench-") as directory:
        loaded = load_generated_env(args.bundle)
        scratch = Path(directory)
        core_db = scratch / "core.db"
        with closing(ValidatedEnvironment(loaded.env_factory(core_db))) as env:
            env.reset(start)
            trace = _order_return_trace(env)
        sqlite_changes, workspace_changes = assert_mcp_parity(loaded, core_db, scratch / "mcp.db", args.clock_utc, trace)
        with closing(ValidatedEnvironment(loaded.env_factory(scratch / "timing.db"))) as env:
            timings = _measure_core(env, start, trace, args.resets, args.steps)

    summary = {
        "bundle": str(args.bundle),
        "clock_utc": args.clock_utc or loaded.spec_pack.clock_utc,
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
