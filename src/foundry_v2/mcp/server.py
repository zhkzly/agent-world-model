"""Serve a validated environment over newline-delimited JSON-RPC."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from contextlib import ExitStack, closing, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, TextIO

from foundry_v2.env_gen.loader import load_generated_env
from foundry_v2.runner import _strip_examples
from foundry_v2.types import EnvironmentRuntimeError, ValidatedEnvironment, canonical_json_bytes

_CONTROL_TOOLS = frozenset({"reset", "snapshot", "diff", "faults", "reward"})


def _reject_constant(token: str) -> None:
    raise ValueError(f"{token} is not a JSON number")


def _error(code: int, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _dispatch(env: ValidatedEnvironment, request: dict[str, Any]) -> dict[str, Any]:
    method, params = request["method"], request.get("params", {})
    if not isinstance(params, dict):
        return _error(-32602, "params must be an object")
    if method == "initialize":
        version = "2025-06-18" if params.get("protocolVersion") == "2025-06-18" else "2025-11-25"
        return {"result": {"protocolVersion": version, "capabilities": {"tools": {}},
                           "serverInfo": {"name": "foundry-v2", "version": "0.1.0"}}}
    if method == "ping":
        return {"result": {}}
    if method == "tools/list":
        return {"result": {"tools": [
            {"name": tool["name"], "description": tool["description"],
             "inputSchema": _strip_examples(tool["input_schema"])}
            for tool in env.tools() if tool["name"] not in _CONTROL_TOOLS
        ]}}
    if method != "tools/call":
        return _error(-32601, f"Method not found: {method}")
    name, arguments = params.get("name"), params.get("arguments", {})
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return _error(-32602, "tools/call requires a string name and object arguments")
    if name in _CONTROL_TOOLS:
        return _error(-32602, f"Unknown tool: {name}")
    try:
        obs = env.invoke(name, arguments)
        content = [{"type": "text", "text": canonical_json_bytes(obs).decode()}]
    except (EnvironmentRuntimeError, ValueError) as exc:
        return _error(-32603, str(exc))
    return {"result": {"content": content, "structuredContent": obs, "isError": not obs["ok"]}}


def serve_mcp_stdio(env: ValidatedEnvironment, stdin: TextIO, stdout: TextIO) -> None:
    for line in stdin:
        request_id = None
        try:
            request = json.loads(line, parse_constant=_reject_constant)
        except ValueError:
            response = _error(-32700, "Parse error")
        else:
            if isinstance(request, dict) and ("id" not in request or request.get("method") == "notifications/initialized"):
                continue
            if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                    or not isinstance(request.get("method"), str) or type(request["id"]) not in (int, str)):
                response = _error(-32600, "Invalid Request")
            else:
                request_id = request["id"]
                response = _dispatch(env, request)
        stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, **response}, separators=(",", ":")) + "\n")
        stdout.flush()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="foundry serve-mcp", description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--work-db", type=Path)
    parser.add_argument("--clock-utc")
    args = parser.parse_args(argv)
    stdout = sys.stdout
    with ExitStack() as stack:
        stack.enter_context(redirect_stdout(sys.stderr))
        work_db = args.work_db or Path(stack.enter_context(TemporaryDirectory())) / "work.db"
        loaded = load_generated_env(args.bundle)
        env = stack.enter_context(closing(ValidatedEnvironment(loaded.env_factory(work_db))))
        env.reset({"clock_utc": args.clock_utc} if args.clock_utc else None)
        serve_mcp_stdio(env, sys.stdin, stdout)
    return 0
