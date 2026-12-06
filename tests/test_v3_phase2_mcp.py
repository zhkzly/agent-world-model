"""Offline coverage for the outbound MCP protocol and two-plane state parity."""

import json
import os
import subprocess
import sys
from contextlib import closing
from io import StringIO

import pytest

from foundry_v2.cli import main
from foundry_v2.env_gen.loader import episode_workspace, load_env_package, write_env_manifest, write_env_toml
from foundry_v2.env_gen.qualify import qualify_stage1
from foundry_v2.snapshot import diff_sqlite, diff_workspace
from foundry_v2.spec_pack import save_spec_pack
from foundry_v2.types import ValidatedEnvironment, canonical_json_bytes, failure_observation, success_observation
from test_v3_phase1_env_gates import FILES, fixture_pack

CONTROL_TOOLS = ("reset", "snapshot", "diff", "faults", "reward")


class OrderLookup:
    def __init__(self):
        self.calls = []

    def reset(self, start=None):
        pass

    def tools(self):
        spec = {
            "description": "Find an order by customer",
            "input_schema": {
                "type": "object",
                "examples": [{"query": "Maya Chen"}],
                "properties": {"query": {"anyOf": [{"type": "string", "examples": ["Maya Chen"]}]}},
            },
            "output_schema": {"type": "object"},
        }
        return tuple({"name": name, **spec} for name in ("lookup", *CONTROL_TOOLS))

    def invoke(self, name, arguments):
        self.calls.append((name, arguments))
        if arguments.get("query") == "missing":
            return failure_observation("orders.not_found", "Customer was not found", {"query": "missing"})
        return success_observation({"customer": "Maya Chen", "office": "Café North Quay"})

    def close(self):
        pass


def rpc(method, **fields):
    return {"jsonrpc": "2.0", "method": method, **fields}


def exchange(inner, *requests):
    from foundry_v2.mcp.server import serve_mcp_stdio

    payload = "\n".join(request if isinstance(request, str) else json.dumps(request) for request in requests) + "\n"
    stdout = StringIO()
    with closing(ValidatedEnvironment(inner)) as env:
        env.reset()
        serve_mcp_stdio(env, StringIO(payload), stdout)
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert all(response["jsonrpc"] == "2.0" for response in responses)
    return responses


def test_stdio_handshake_catalog_and_observations():
    inner = OrderLookup()
    responses = exchange(
        inner,
        rpc("initialize", id="init", params={"protocolVersion": "2025-06-18"}),
        rpc("notifications/initialized"),
        rpc("tools/call", params={"name": "lookup"}),
        rpc("ping", id="ping"),
        rpc("tools/list", id=1),
        rpc("tools/call", id=2, params={"name": "lookup"}),
        rpc("tools/call", id=3, params={"name": "lookup", "arguments": {"query": "missing"}}),
    )
    assert [response["id"] for response in responses] == ["init", "ping", 1, 2, 3]
    assert responses[0]["result"] == {
        "protocolVersion": "2025-06-18",
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "foundry-v2", "version": "0.1.0"},
    }
    assert responses[1]["result"] == {}
    assert responses[2]["result"] == {"tools": [{
        "name": "lookup",
        "description": "Find an order by customer",
        "inputSchema": {"type": "object", "properties": {"query": {"anyOf": [{"type": "string"}]}}},
    }]}
    observations = (
        success_observation({"customer": "Maya Chen", "office": "Café North Quay"}),
        failure_observation("orders.not_found", "Customer was not found", {"query": "missing"}),
    )
    for response, observation in zip(responses[3:], observations, strict=True):
        assert response["result"] == {
            "content": [{"type": "text", "text": canonical_json_bytes(observation).decode()}],
            "structuredContent": observation,
            "isError": not observation["ok"],
        }
    assert inner.calls == [("lookup", {}), ("lookup", {"query": "missing"})]


def test_stdio_protocol_errors_and_control_plane_rejection():
    inner = OrderLookup()
    responses = exchange(
        inner,
        '{"jsonrpc":',
        '{"jsonrpc":"2.0","method":"ping","id":NaN}',
        "[1, 2]",
        rpc("unknown", id=1),
        rpc("tools/call", id=2, params=[]),
        rpc("tools/call", id=3, params={"name": 123}),
        rpc("tools/call", id=4, params={"name": "lookup", "arguments": None}),
        *(rpc("tools/call", id=i, params={"name": tool}) for i, tool in enumerate(CONTROL_TOOLS, 5)),
        rpc("ping", id=10),
    )
    assert [response["id"] for response in responses] == [None, None, None, *range(1, 11)]
    assert [response["error"]["code"] for response in responses[:-1]] == [
        -32700, -32700, -32600, -32601, *([-32602] * 8),
    ]
    assert all(response["error"]["message"] for response in responses[:-1])
    assert responses[-1]["result"] == {}
    assert inner.calls == []


def test_serve_mcp_help(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["serve-mcp", "--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "foundry serve-mcp" in help_text
    assert all(flag in help_text for flag in ("--bundle", "--work-db", "--clock-utc"))


@pytest.fixture(scope="module")
def mcp_bundle(tmp_path_factory):
    root = tmp_path_factory.mktemp("mcp_bundle")
    spec = fixture_pack()
    save_spec_pack(spec, root / "spec_pack.json")
    write_env_toml(root, spec, seed_workspace=False)
    for name, source in FILES.items():
        dst = root / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(source, encoding="utf-8")
    service = root / "runtime" / "service.py"
    service.write_text(service.read_text(encoding="utf-8") + """
class MCPFixtureService(Service):
    def reset(self, start=None):
        print("Resetting the fixture")
        return super().reset(start)

    def invoke(self, name, args):
        obs = super().invoke(name, args)
        if name == "search_customers":
            obs["data"]["clock_utc"] = self.clock_utc
        return obs

build_environment = MCPFixtureService
""", encoding="utf-8")
    qualify_stage1(root, spec, min_seed_rows=12)
    write_env_manifest(root)
    return load_env_package(root)


def test_subprocess_observations_and_reopened_two_plane_state(tmp_path, mcp_bundle):
    from scripts.bench_env_layer import assert_mcp_parity

    core_db, mcp_db = tmp_path / "core.db", tmp_path / "mcp.db"
    clock = "2026-03-12T12:15:00Z"
    trace = []
    with closing(ValidatedEnvironment(mcp_bundle.env_factory(core_db))) as env:
        env.reset({"clock_utc": clock})

        def call(name, **arguments):
            observation = env.invoke(name, arguments)
            assert observation["ok"], observation
            trace.append((name, arguments, observation))
            return observation["data"]

        matches = call("search_customers", query="Maya Chen")
        assert matches["clock_utc"] == clock
        [customer] = [row for row in matches["customers"] if row["office"] == "North Quay"]
        docs = call("list_workspace_docs", folder="returns")["docs"]
        note_path = docs[0]["path"]
        assert "Maya Chen, USB-C Hub" in call("read_workspace_doc", path=note_path)["content"]
        [order] = call("find_orders", customer_id=customer["customer_id"])["orders"]
        [item] = call("get_order", **order)["items"]
        refund_args = {**order, "request_key": "test-mcp-parity"}
        assert call("get_refund_by_key", **refund_args)["refunds"] == []
        assert call("issue_refund", **refund_args, **item)["request_key"] == refund_args["request_key"]
        assert call("get_refund_by_key", **refund_args)["refunds"]
        note = "Maya Chen — USB-C Hub refund recorded.\n"
        call("write_return_note", path=note_path, content=note)
        assert call("read_workspace_doc", path=note_path)["content"] == note

    assert len(trace) == 10
    assert_mcp_parity(mcp_bundle, core_db, mcp_db, clock, trace)
    rows = diff_sqlite(mcp_bundle.seed_db, mcp_db, mcp_bundle.primary_keys)
    assert [(row.table, row.op) for row in rows] == [("refunds", "insert")]
    files = diff_workspace(mcp_bundle.seed_workspace, episode_workspace(mcp_db))
    assert [(file.path, file.op, file.after_text) for file in files] == [(note_path, "update", note)]


def test_subprocess_removes_default_work_dir_on_eof(tmp_path, mcp_bundle):
    command = [sys.executable, "-m", "foundry_v2.cli", "serve-mcp", "--bundle", str(mcp_bundle.bundle_dir)]
    requests = (
        rpc("initialize", id=0, params={"protocolVersion": "unsupported"}),
        rpc("notifications/initialized"),
        rpc("tools/call", id=1, params={"name": "search_customers", "arguments": {"query": "Maya Chen"}}),
    )
    result = subprocess.run(
        command, input="".join(json.dumps(request) + "\n" for request in requests), encoding="utf-8",
        cwd=tmp_path, env={**os.environ, "TMPDIR": str(tmp_path)}, capture_output=True, timeout=30, check=True,
    )
    initialize, search = (json.loads(line) for line in result.stdout.splitlines())
    assert initialize["result"]["protocolVersion"] == "2025-11-25"
    assert search["result"]["structuredContent"]["ok"] is True
    assert "Resetting the fixture" in result.stderr
    assert not list(tmp_path.iterdir())
