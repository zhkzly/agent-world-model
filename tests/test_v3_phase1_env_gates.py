"""Acceptance cases for the public and hidden two-plane environment gates."""

import hashlib
import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from foundry_v2.env_gen import FakeBackend, compile_environment, ingest_documents, write_env_manifest, write_env_toml
from foundry_v2.env_gen import backend as backends
from foundry_v2.env_gen.qualify import (
    TEST_FILE,
    BusinessFlow,
    FrozenTestError,
    QualificationError,
    qualify_hidden_sensitivity,
    qualify_public_discovery,
    qualify_stage1,
    qualify_stage2,
    qualify_stage3,
)
from foundry_v2.spec_pack import EntitySpec, SpecPack, ToolContract, save_spec_pack

DOC = Path(__file__).resolve().parents[1] / "specs/order_ops_v3.md"
SCHEMA = """
CREATE TABLE customers(customer_id TEXT PRIMARY KEY, display_name TEXT, email TEXT, office TEXT);
CREATE TABLE orders(order_id TEXT PRIMARY KEY, customer_id TEXT REFERENCES customers(customer_id),
                    placed_utc TEXT, shipping_office TEXT);
CREATE TABLE order_items(item_id TEXT PRIMARY KEY, order_id TEXT REFERENCES orders(order_id), sku TEXT, title TEXT);
CREATE TABLE refunds(refund_id TEXT PRIMARY KEY, order_id TEXT REFERENCES orders(order_id),
                     item_id TEXT REFERENCES order_items(item_id), request_key TEXT UNIQUE);
"""
SEEDER = """
import sqlite3
from contextlib import closing
from pathlib import Path

def seed_db(db_path):
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript(Path(__file__).with_name("schema.sql").read_text())
        db.execute("PRAGMA foreign_keys=ON")
        for i, office in enumerate(("North Quay", "Harbor Annex", "North Annex")):
            db.execute("INSERT INTO customers VALUES (?, 'Maya Chen', ?, ?)",
                       (f"cust_live_{i}", f"maya.chen.{office.split()[0].lower()}{i}@example.com", office))
            db.execute("INSERT INTO orders VALUES (?, ?, '2026-03-12T10:00:00Z', ?)", (f"ord_live_{i}", f"cust_live_{i}", office))
            db.execute("INSERT INTO order_items VALUES (?, ?, 'HUB-01', 'USB-C Hub')", (f"item_live_{i}", f"ord_live_{i}"))
            db.execute("INSERT INTO refunds VALUES (?, ?, ?, ?)",
                       (f"ref_live_{i}", f"ord_live_{i}", f"item_live_{i}", f"original-{i}"))

def seed_workspace(ws_dir):
    for folder, suffix in (("inbox", ".json"), ("returns", ".md")):
        directory = ws_dir / folder
        directory.mkdir(parents=True, exist_ok=True)
        for i in range(8):
            (directory / f"maya-{i}{suffix}").write_text('{"clue": "Maya Chen, USB-C Hub"}')
"""
READ = """
from foundry_v2.types import failure_observation, success_observation

def invoke(db, ws, name, args):
    if name == "search_customers":
        query = "%" + args["query"] + "%"
        return success_observation({"customers": [dict(r) for r in db.execute(
            "SELECT * FROM customers WHERE display_name LIKE ? OR email LIKE ? ORDER BY customer_id", (query, query))]})
    if name == "find_orders":
        return success_observation({"orders": [dict(r) for r in db.execute(
            "SELECT order_id FROM orders WHERE customer_id = ? ORDER BY order_id", (args["customer_id"],))]})
    if name == "get_order":
        return success_observation({"order_id": args["order_id"], "items": [dict(r) for r in db.execute(
            "SELECT item_id FROM order_items WHERE order_id = ? ORDER BY item_id", (args["order_id"],))]})
    if name == "get_refund_by_key":
        return success_observation({"refunds": [dict(r) for r in db.execute(
            "SELECT refund_id FROM refunds WHERE order_id = ? AND request_key = ?",
            (args["order_id"], args["request_key"]))]})
    if name == "list_workspace_docs":
        folder = args.get("folder", "")
        return success_observation({"docs": [
            {"path": p.relative_to(ws).as_posix()} for p in sorted((ws / folder).rglob("*")) if p.is_file()
        ]})
    path = args["path"]
    if ".." in path.split("/") or not (ws / path).is_file():
        return failure_observation("orders.not_found", "Missing document")
    return success_observation({"path": path, "content": (ws / path).read_text()})
"""
WRITE = """
from pathlib import PurePosixPath

from foundry_v2.types import failure_observation, success_observation

def invoke(db, ws, name, args):
    if name == "issue_refund":
        order, item, key = (args[k] for k in ("order_id", "item_id", "request_key"))
        prior = db.execute("SELECT order_id, item_id FROM refunds WHERE request_key = ?", (key,)).fetchone()
        if prior is not None and tuple(prior) == (order, item):
            return success_observation({"request_key": key})
        if prior is not None:
            return failure_observation("orders.refund_key_conflict", "Conflicting request")
        if db.execute("SELECT 1 FROM order_items WHERE item_id = ? AND order_id = ?", (item, order)).fetchone():
            db.execute("INSERT INTO refunds VALUES (?, ?, ?, ?)", (f"created-{key}", order, item, key))
            return success_observation({"request_key": key})
        return failure_observation("orders.refund_quantity", "Invalid item")
    path, content = args["path"], args["content"]
    if not path.startswith("returns/") or ".." in PurePosixPath(path).parts or not path.endswith(".md") or not content.strip():
        return failure_observation("orders.invalid_note", "Invalid note")
    (ws / path).write_text(content)
    return success_observation({"path": path})
"""
SERVICE = """
import sqlite3
from contextlib import closing
from pathlib import Path
from shutil import rmtree

from foundry_v2.env_gen.loader import episode_workspace
from foundry_v2.snapshot import backup_sqlite, backup_workspace
from foundry_v2.spec_pack import load_spec_pack

from .tools_read import invoke as read
from .tools_write import invoke as write

PACK = load_spec_pack(Path(__file__).resolve().parents[1] / "spec_pack.json")
WRITES = {t.name for t in PACK.tools if t.is_write}

class Service:
    def __init__(self, seed, work):
        self.seed, self.work = seed, work
        self.ws = episode_workspace(work)
        self.clock_utc = PACK.clock_utc

    def reset(self, start=None):
        backup_sqlite(self.seed, self.work)
        rmtree(self.ws, ignore_errors=True)
        backup_workspace(self.seed.with_name("seed_workspace"), self.ws)
        self.clock_utc = (start or {}).get("clock_utc", PACK.clock_utc)
        return {"clock_utc": self.clock_utc}

    def tools(self):
        return tuple({k: getattr(t, k) for k in ("name", "description", "input_schema", "output_schema")} for t in PACK.tools)

    def invoke(self, name, args):
        with closing(sqlite3.connect(self.work)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            return (write if name in WRITES else read)(db, self.ws, name, args)

    def close(self):
        pass

build_environment = Service
"""
FLOWS = """
from contextlib import closing

from foundry_v2.env_gen.qualify import BusinessFlow

def test_workspace_and_refund(tmp_path):
    with closing(BusinessFlow(tmp_path / "work.db")) as flow:
        path = flow.invoke("list_workspace_docs", {"folder": "returns"})["data"]["docs"][0]
        note = {**path, "content": "Keyboard replaced after inspection"}
        flow.assert_paired_drop("write_return_note", note, "read_workspace_doc", path)
        assert flow.invoke("write_return_note", note)["ok"]
        assert flow.invoke("read_workspace_doc", path)["data"]["content"] == note["content"]
        assert not flow.invoke("write_return_note", {"path": "inbox/rejected.json", "content": "x"})["ok"]
        customer = flow.invoke("search_customers", {"query": "Maya Chen"})["data"]["customers"][0]
        order = flow.invoke("find_orders", {"customer_id": customer["customer_id"]})["data"]["orders"][0]
        item = flow.invoke("get_order", order)["data"]["items"][0]
        args = {**order, "request_key": "paired-case"}
        flow.assert_paired_drop("issue_refund", {**args, **item}, "get_refund_by_key", args)
"""
FILES = {
    "seed/schema.sql": SCHEMA,
    "seed/seeder.py": SEEDER,
    "runtime/tools_read.py": READ,
    "runtime/tools_write.py": WRITE,
    "runtime/service.py": SERVICE,
    TEST_FILE: FLOWS,
}


def fixture_pack():
    source = DOC.read_text()
    lines = source.splitlines()

    def entity(number, table, pk, natural=()):
        req = f"REQ-ORD-{number:02}"
        line, quote = next((i, s) for i, s in enumerate(lines, 1) if req in s)
        return EntitySpec(req, table, (pk,), table, f"{DOC.name}#L{line}", source_quotes=(quote,), natural_keys=natural)

    def tool(name, required, *, tables=(), paths=(), folder=False):
        properties = {key: {"type": "string"} for key in required}
        if folder:
            properties["folder"] = {"enum": ["inbox", "returns"]}
        schema = {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
        return ToolContract(name, name, schema, {"type": "object"}, bool(tables or paths), (), tables, paths)

    return SpecPack(
        "spec-pack/1", "order_fixture", "1",
        "Derived from North Quay Market Order Operations\n\n"
        + source.split("## Seed data & workspace fixture requirements", 1)[1].strip(),
        "2026-03-12T12:00:00Z", {},
        (
            entity(1, "customers", "customer_id", ("display_name", "email")),
            entity(2, "orders", "order_id", ("placed_utc", "shipping_office")),
            entity(3, "order_items", "item_id", ("sku", "title")),
            entity(5, "refunds", "refund_id", ("request_key",)),
        ),
        (),
        (
            tool("search_customers", ["query"]), tool("find_orders", ["customer_id"]), tool("get_order", ["order_id"]),
            tool("get_refund_by_key", ["order_id", "request_key"]), tool("list_workspace_docs", [], folder=True),
            tool("read_workspace_doc", ["path"]), tool("issue_refund", ["order_id", "item_id", "request_key"], tables=("refunds",)),
            tool("write_return_note", ["path", "content"], paths=("returns/",)),
        ),
    )


@pytest.fixture
def bundle(tmp_path):
    root = tmp_path / "bundle"
    root.mkdir()
    spec = fixture_pack()
    save_spec_pack(spec, root / "spec_pack.json")
    write_env_toml(root, spec, seed_workspace=False)
    for name, content in FILES.items():
        dst = root / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content)
    return root, spec


def test_ingest_retains_grounded_two_plane_contract():
    spec = fixture_pack()
    missing = replace(spec, summary="Derived from North Quay Market Order Operations",
                      entities=tuple(replace(entity, natural_keys=()) for entity in spec.entities))
    fake = FakeBackend([missing.to_dict()])
    pack, _ = ingest_documents([DOC], fake)
    assert pack == spec
    prompt = fake.calls[0][1]
    assert all(term in prompt for term in ("natural_keys", "mutates_workspace_paths", "cust_example", "seeded PK/FK"))


def test_multifile_public_graph_and_frozen_business_flows(bundle):
    root, spec = bundle
    assert qualify_stage1(root, spec, min_seed_rows=12)["seed_workspace_doc_count"] == 16
    assert qualify_stage2(root, spec)["tool_count"] == 8
    graph = qualify_public_discovery(root, spec)["discovery_graph"]
    assert {"search_customers", "find_orders", "get_order", "list_workspace_docs", "read_workspace_doc"} <= {
        edge["tool"] for edge in graph["reads"]
    }
    assert set(graph["writes"]["issue_refund"]) == {"order_id", "item_id"}
    assert graph["writes"]["write_return_note"]["path"].startswith("returns/")
    assert max(edge["depth"] for edge in graph["reads"]) <= 4
    assert json.loads(json.dumps(graph)) == graph
    assert qualify_stage3(root, spec, hashlib.sha256(FLOWS.encode()).hexdigest())["write_readback_ready_tools"] == [
        "issue_refund", "write_return_note",
    ]


@pytest.mark.parametrize("defect", ["missing_lookup", "incoherent_ids", "examples", "reset", "distractors", "path_rules"])
def test_public_gate_rejects_discovery_defects(bundle, defect):
    root, spec = bundle
    error = "issue_refund"
    if defect == "missing_lookup":
        spec = replace(spec, tools=tuple(t for t in spec.tools if t.name != "get_order"))
    elif defect == "incoherent_ids":
        (root / "runtime" / "tools_read.py").write_text(READ.replace(
            '"SELECT item_id FROM order_items WHERE order_id = ? ORDER BY item_id", (args["order_id"],)',
            '"SELECT item_id FROM order_items WHERE order_id != ? ORDER BY item_id", (args["order_id"],)',
        ))
    elif defect == "examples":
        tool = spec.tools[1]
        props = {"customer_id": {"type": "string", "examples": ["cust_live_0"]}}
        spec = replace(spec, tools=(spec.tools[0], replace(tool, input_schema={**tool.input_schema, "properties": props}),
                                    *spec.tools[2:]))
        error = "examples"
    elif defect == "reset":
        (root / "runtime" / "service.py").write_text(SERVICE.replace('"clock_utc": self.clock_utc}', '"message": "Open cust_live_0 now"}'))
        error = "reset"
    elif defect == "distractors":
        (root / "runtime" / "tools_read.py").write_text(READ.replace("ORDER BY customer_id", "ORDER BY customer_id LIMIT 1"))
        error = "distractor"
    else:
        (root / "runtime" / "tools_write.py").write_text(WRITE.replace(' or not path.endswith(".md")', ""))
        error = "workspace path"
    if defect != "examples":
        save_spec_pack(spec, root / "spec_pack.json")
    qualify_stage1(root, spec, min_seed_rows=12)
    with pytest.raises(QualificationError, match=error):
        qualify_public_discovery(root, spec)


@pytest.mark.parametrize("defect", [None, "attribute", "workspace", "row_order", "hardcoded_ids"])
def test_hidden_gate_rekeys_and_checks_sensitivity(bundle, defect):
    root, spec = bundle
    qualify_stage1(root, spec, min_seed_rows=12)
    if defect is None:
        before = sorted(p.read_bytes() for p in (root / "seed" / "seed_workspace").rglob("*") if p.is_file())
        db = (root / "seed" / "seed.db").read_bytes()
        metrics = qualify_hidden_sensitivity(root, spec)
        assert metrics["rekeyed_deterministic"] and metrics["attribute_sensitive"] and metrics["workspace_sensitive"]
        assert db == (root / "seed" / "seed.db").read_bytes()
        assert before == sorted(p.read_bytes() for p in (root / "seed" / "seed_workspace").rglob("*") if p.is_file())
        return
    altered = READ
    if defect == "attribute":
        altered = altered.replace("SELECT * FROM customers", "SELECT customer_id, display_name FROM customers")
    elif defect == "workspace":
        altered = altered.replace("(ws / path).read_text()", '"static content"')
    elif defect == "row_order":
        altered = altered.replace(" ORDER BY customer_id", "")
    else:
        altered = altered.replace("WHERE display_name LIKE ? OR email LIKE ?", "WHERE (display_name LIKE ? OR email LIKE ?) "
                                  "AND customer_id LIKE 'cust_live_%'")
    (root / "runtime" / "tools_read.py").write_text(altered)
    with pytest.raises(QualificationError, match="attribute|workspace|deterministic|reachable|distractor"):
        qualify_hidden_sensitivity(root, spec)


@pytest.mark.parametrize("defect", ["seed", "seed_count", "reset", "clock", "read", "invalid", "reject", "paired"])
def test_two_plane_collateral_and_determinism(bundle, defect):
    root, spec = bundle
    if defect in ("seed", "seed_count"):
        code = ("import os\n" + SEEDER.replace('{"clue": "Maya Chen, USB-C Hub"}', "' + str(os.getpid()) + '")
                if defect == "seed" else SEEDER.replace("range(8)", "range(7)"))
        (root / "seed" / "seeder.py").write_text(code)
        with pytest.raises(QualificationError, match="workspace.*deterministic|only 14 docs"):
            qualify_stage1(root, spec, min_seed_rows=12)
        assert not (root / "seed" / "seed_workspace").exists()
        return
    qualify_stage1(root, spec, min_seed_rows=12)
    if defect == "reset":
        (root / "runtime" / "service.py").write_text(SERVICE.replace("        rmtree(self.ws, ignore_errors=True)\n", "").replace(
            '        backup_workspace(self.seed.with_name("seed_workspace"), self.ws)',
            '        if not self.ws.exists(): backup_workspace(self.seed.with_name("seed_workspace"), self.ws)',
        ))
    elif defect == "clock":
        (root / "runtime" / "tools_read.py").write_text("from datetime import datetime\n" + READ + "\nclock = datetime.now()\n")
    elif defect == "read":
        (root / "runtime" / "tools_read.py").write_text(READ.replace('    if name == "search_customers":',
                                                                      '    (ws / "leak").write_text("changed")\n    if name == "search_customers":'))
    elif defect == "invalid":
        # A valid-schema invalid path triggers the business rejection. Qualify it as an explicit sample.
        tool = spec.tools[-1]
        schema = {**tool.input_schema, "examples": [{"path": "inbox/example.json", "content": "x"}]}
        spec = replace(spec, tools=(*spec.tools[:-1], replace(tool, input_schema=schema)))
        save_spec_pack(spec, root / "spec_pack.json")
        (root / "runtime" / "tools_write.py").write_text(WRITE.replace('        return failure_observation("orders.invalid_note"',
                                                                       '        (ws / "leak").write_text("changed")\n'
                                                                       '        return failure_observation("orders.invalid_note"'))
    elif defect == "reject":
        (root / "runtime" / "tools_write.py").write_text(WRITE.replace('        return failure_observation("orders.invalid_note"',
                                                                       '        (ws / "leak").write_text("changed")\n'
                                                                       '        return failure_observation("orders.invalid_note"'))
        write_env_manifest(root)
        with closing(BusinessFlow(root.parent / "reject.db", bundle_dir=root)) as flow:
            with pytest.raises(QualificationError, match="workspace"):
                flow.invoke("write_return_note", {"path": "inbox/rejected.json", "content": "x"})
        return
    else:
        (root / "runtime" / "tools_write.py").write_text(WRITE.replace('    (ws / path).write_text(content)',
                                                                       '    (ws / "returns-other").mkdir()\n'
                                                                       '    (ws / "returns-other" / "leak.md").write_text(content)\n'
                                                                       '    (ws / path).write_text(content)'))
        with pytest.raises(QualificationError, match="returns-other/leak"):
            qualify_stage3(root, spec, hashlib.sha256(FLOWS.encode()).hexdigest())
        return
    with pytest.raises(QualificationError, match="workspace|datetime.now"):
        qualify_stage2(root, spec)


@pytest.mark.parametrize("tamper", [None, "spec_pack.json", TEST_FILE])
def test_codex_builder_isolates_and_freezes_inputs(tmp_path, monkeypatch, tamper):
    calls = []
    out = tmp_path / "out"

    def mock_run(argv, *, cwd, input, **kwargs):
        assert argv[:4] == ["codex", "exec", "-m", "gpt-6.2-sol"]
        assert any(arg.startswith("permissions.workspace-write.filesystem=") and '="deny"' in arg for arg in argv)
        assert all(arg in argv for arg in ('model_reasoning_effort="max"', 'service_tier="fast"', 'default_permissions="workspace-write"'))
        assert not cwd.is_relative_to(tmp_path) and cwd != Path.cwd()
        if not calls:
            assert sorted(p.name for p in cwd.iterdir()) == ["env.toml", "spec_pack.json"]
            assert "BusinessFlow" in input and "seed_workspace" in input
            for name, content in FILES.items():
                dst = cwd / name
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(content)
            (cwd / "runtime" / "tools_read.py").write_text(READ + "\nfrom time import time\nclock = time()\n")
        else:
            feedback = json.loads(input)
            assert "time()" in feedback["error"]
            assert "traceback" not in input.lower()
            assert not (cwd / "seed" / "seed.db").exists()
            if tamper:
                (cwd / tamper).write_text("changed")
            (cwd / "runtime" / "tools_read.py").write_text(READ)
        calls.append(cwd)
        return CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(backends, "run", mock_run)
    spec = fixture_pack()

    def compile_fixture():
        return compile_environment([DOC], out, FakeBackend([spec.to_dict()]), builder="codex", min_seed_rows=12)

    if tamper:
        with pytest.raises(FrozenTestError, match="SHA-256"):
            compile_fixture()
        assert not json.loads((out / "qualification" / "report.json").read_text())["qualified"]
    else:
        report = compile_fixture()
        assert report["qualified"], report
        assert report["repair_rounds"] == 1
        assert report["discovery_graph_path"] == "qualification/discovery_graph.json"
        assert json.loads((out / "qualification" / "discovery_graph.json").read_text())["writes"]
    assert (out / TEST_FILE).read_text() == FLOWS
    assert json.loads((out / "spec_pack.json").read_text()) == spec.to_dict()
    assert len(calls) == 2 and not calls[0].exists()


def test_staged_api_compiles_the_same_modular_bundle(tmp_path):
    spec = fixture_pack()
    seed = {name: FILES[name] for name in ("seed/schema.sql", "seed/seeder.py")}
    runtime = {name: FILES[name] for name in ("runtime/tools_write.py", "runtime/service.py")}
    backend = FakeBackend([spec.to_dict(), seed, READ, runtime, FLOWS])
    report = compile_environment([DOC], tmp_path, backend, min_seed_rows=12)
    assert report["qualified"], report
    assert len(report["gate_results"]) == 4 and all(report["gate_results"].values())
    assert report["public_write_tool_count"] == 2
    assert report["seed_workspace_doc_count"] == 16
    assert [kind for kind, _, _ in backend.calls] == ["json", "json", "code", "json", "code"]
