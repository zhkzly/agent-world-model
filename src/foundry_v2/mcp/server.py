"""Serve a validated environment over newline-delimited JSON-RPC."""

from __future__ import annotations

import json
from typing import Any, TextIO

from foundry_v2.runner import strip_schema_examples
from foundry_v2.types import EnvironmentRuntimeError, ValidatedEnvironment, canonical_json_bytes, parse_json

_CONTROL_TOOLS = frozenset({"reset", "snapshot", "diff", "faults", "reward"})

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
             "inputSchema": strip_schema_examples(tool["input_schema"])}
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
            request = parse_json(line)
        except (ValueError, RecursionError):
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
