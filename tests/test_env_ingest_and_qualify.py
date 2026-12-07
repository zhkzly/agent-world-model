"""Offline verification of M1 contracts and qualification gates."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from foundry_v2.env_gen import CodeGenResponse, FakeBackend, GroundingError, ingest_documents, verify_grounding
from foundry_v2.env_gen.clinic_adapter import verify_clinic_freeze as verify_freeze_manifest
from foundry_v2.env_gen.loader import load_env_package, write_env_manifest, write_env_toml
from foundry_v2.env_gen.qualify import QualificationError, qualify_stage1, qualify_stage2
from foundry_v2.spec_pack import EntitySpec, PolicyClause, SpecPack, ToolContract, load_spec_pack, save_spec_pack
from foundry_v2.types import JSONObject

DOC = """Warehouse reservation acceptance examples
Sites are identified by site_id.
Slots belong to a site and track free_units.
Holds record the requested slot and current status.
POL-WH-01 Reserve a slot only when free_units is at least 10 each.
The check must happen before inserting an active hold.
"""
SCHEMA = """CREATE TABLE sites(site_id TEXT PRIMARY KEY NOT NULL);
CREATE TABLE slots(slot_id TEXT PRIMARY KEY NOT NULL, site_id TEXT NOT NULL REFERENCES sites(site_id), free_units INTEGER);
CREATE TABLE holds(hold_id TEXT PRIMARY KEY NOT NULL, slot_id TEXT NOT NULL REFERENCES slots(slot_id), status TEXT);
"""
SEEDER = """import sqlite3
from contextlib import closing
from pathlib import Path

def seed_db(db_path):
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(Path(__file__).with_name("schema.sql").read_text())
        conn.executemany("INSERT INTO sites VALUES (?)", [(f"site-{i}",) for i in range(3)])
        conn.executemany("INSERT INTO slots VALUES (?, ?, ?)",
                         [(f"slot-{i}", f"site-{i % 3}", 9 + i) for i in range(32)])
        conn.executemany("INSERT INTO holds VALUES (?, ?, 'active')",
                         [(f"hold-{i}", f"slot-{i}") for i in range(32)])
"""
SERVICE = """# SERVICE_SOURCE_SENTINEL_76308
import sqlite3
from contextlib import closing
from pathlib import Path

from foundry_v2.snapshot import backup_sqlite
from foundry_v2.spec_pack import load_spec_pack
from foundry_v2.types import failure_observation, success_observation

SPEC = load_spec_pack(Path(__file__).resolve().parents[1] / "spec_pack.json")

class Warehouse:
    def __init__(self, seed, work):
        self.seed, self.work = seed, work

    def reset(self, start=None):
        self.clock_utc = (start or {}).get("clock_utc", SPEC.clock_utc)
        backup_sqlite(self.seed, self.work)
        return {"clock_utc": self.clock_utc}

    def tools(self):
        return tuple(
            {"name": t.name, "description": t.description, "input_schema": t.input_schema, "output_schema": t.output_schema}
            for t in SPEC.tools
        )

    def invoke(self, name, args):
        with closing(sqlite3.connect(self.work)) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            hold_id = args["hold_id"]
            if name == "reserve":
                slot_id = args["slot_id"]
                row = conn.execute("SELECT free_units FROM slots WHERE slot_id=?", (slot_id,)).fetchone()
                if row is None or row[0] < 10:
                    return failure_observation("warehouse.unavailable", "Insufficient free units")
                conn.execute("INSERT INTO holds VALUES (?, ?, 'active')", (hold_id, slot_id))
                return success_observation({"hold_id": hold_id, "status": "active"})
            if name == "release":
                row = conn.execute("SELECT status FROM holds WHERE hold_id=?", (hold_id,)).fetchone()
                if row is None or row[0] != "active":
                    return failure_observation("warehouse.not_active", "No active hold")
                conn.execute("UPDATE holds SET status='released' WHERE hold_id=?", (hold_id,))
            row = conn.execute("SELECT status FROM holds WHERE hold_id=?", (hold_id,)).fetchone()
            if row is None:
                return failure_observation("warehouse.not_found", "Missing hold")
            return success_observation({"hold_id": hold_id, "status": row[0]})

    def close(self):
        pass

def build_environment(seed_db, work_db):
    return Warehouse(seed_db, work_db)
"""


def example_pack() -> SpecPack:
    def schema(*names: str) -> JSONObject:
        return {"type": "object", "properties": {n: {"type": "string"} for n in names},
                "required": list(names), "additionalProperties": False}

    output = schema("hold_id", "status")
    return SpecPack(
        "spec-pack/1", "warehouse_fixture", "1", "Small warehouse acceptance projection",
        "2026-04-08T09:30:00Z", {"quantity": "each"},
        (
            EntitySpec("REQ-WH-01", "sites", ("site_id",), "Sites", "warehouse.md#L2",
                       ("site_id",), ("Sites are identified by site_id.",)),
            EntitySpec("REQ-WH-02", "slots", ("slot_id",), "Storage slots", "warehouse.md#L3",
                       ("slot_id", "site_id", "free_units"), ("Slots belong to a site", "track free_units.")),
            EntitySpec("REQ-WH-03", "holds", ("hold_id",), "Holds", "warehouse.md#L4",
                       ("hold_id", "slot_id", "status"), ("Holds record the requested slot",)),
        ),
        (PolicyClause("POL-WH-01", "Availability", "Need ten free units", "warehouse.md#L5-L6",
                      "free_units >= 10", ("free_units is at least 10 each.", "before inserting an active hold.")),),
        (
            ToolContract("get_hold", "Read a hold", {**schema("hold_id"), "examples": [{"hold_id": "hold-0"}]},
                         output, False),
            ToolContract("reserve", "Reserve a slot", schema("hold_id", "slot_id"), output, True,
                         ("POL-WH-01",), ("holds",)),
            ToolContract("release", "Release a hold", schema("hold_id"), output, True, (), ("holds",)),
        ),
        timeout_error_code="warehouse.rpc_timeout",
        timeout_error_message="Warehouse outcome unknown",
    )


def seed_sources(path: Path, *, seeder: str = SEEDER) -> SpecPack:
    spec = example_pack()
    save_spec_pack(spec, path / "spec_pack.json")
    write_env_toml(path, spec, seed_workspace=False)
    seed_dir = path / "seed"
    seed_dir.mkdir(parents=True, exist_ok=True)
    (seed_dir / "schema.sql").write_text(SCHEMA)
    (seed_dir / "seeder.py").write_text(seeder)
    return spec


def test_clinic_freeze_and_optional_pack_fields(tmp_path: Path) -> None:
    bench = Path(__file__).resolve().parents[1] / "benchmarks" / "clinic_ops"
    manifest = verify_freeze_manifest(bench)
    old = load_spec_pack(bench / "spec_pack.json")
    assert old.digest == manifest["spec_pack_digest"]
    assert "timeout_error_code" not in old.to_dict()
    assert "timeout_error_message" not in old.to_dict()
    assert "source_quotes" not in old.to_dict()["policies"][0]
    assert "columns" not in old.to_dict()["entities"][0]
    assert "source_quotes" not in old.to_dict()["entities"][0]
    new = example_pack()
    path = tmp_path / "spec_pack.json"
    save_spec_pack(new, path)
    assert new.to_dict()["policies"][0]["source_quotes"] == [
        "free_units is at least 10 each.", "before inserting an active hold.",
    ]
    assert new.to_dict()["entities"][0]["columns"] == ["site_id"]
    assert load_spec_pack(path) == new


def test_grounding_ordered_spans_whitespace_and_raw_json_pointer() -> None:
    spec = example_pack()
    docs = {"warehouse.md": DOC, "openapi.json": (
        '{"paths":{"/slots/~draft":{"get":{"parameters":[{"description"   : "A storage slot",'
        '"name":"slot_id"}]}}}}'
    )}
    policy = replace(spec.policies[0], source_quotes=("free_units is at least 10 each.\n\tThe check",))
    pointer_entity = replace(
        spec.entities[1], source_ref="openapi.json#/paths/~1slots~1~0draft/get/parameters/0",
        source_quotes=('"description" : "A storage slot"', '"name":"slot_id"'),
    )
    spec = replace(spec, entities=(spec.entities[0], pointer_entity, spec.entities[2]), policies=(policy,))
    verify_grounding(docs, spec)
    unquoted = replace(pointer_entity, source_ref="openapi.json#/paths/~1slots~1~0draft/get/parameters/1")
    with pytest.raises(GroundingError, match="JSON Pointer component '1'"):
        verify_grounding(docs, replace(spec, entities=(spec.entities[0], unquoted, spec.entities[2])))


@pytest.mark.parametrize(
    ("replace_fields", "error"),
    [
        ({"source_quotes": ()}, "source_quotes must contain"),
        ({"source_quotes": ("at most 10 each",)}, "verbatim quote"),
        ({"source_quotes": ("before inserting", "at least 10")}, "after offset"),
        ({"boundary_expression": "free_units > 10"}, "contradicts"),
        ({"boundary_expression": "free_units > 10", "source_quotes": ("10 each.",)}, "contradicts"),
        ({"boundary_expression": "10 < free_units"}, "contradicts"),
        ({"boundary_expression": "free_units >= 11"}, "not found in quoted bounds"),
        ({"source_ref": "warehouse.md#L0-L70"}, "line span outside"),
    ],
)
def test_grounding_rejects_unsupported_evidence(replace_fields, error) -> None:
    spec = example_pack()
    with pytest.raises(GroundingError, match=error):
        verify_grounding({"warehouse.md": DOC}, replace(spec, policies=(replace(spec.policies[0], **replace_fields),)))


def test_ingest_mixed_inputs_retries_with_literal_operator_feedback(tmp_path: Path) -> None:
    md, api = tmp_path / "warehouse.md", tmp_path / "api.json"
    md.write_text(DOC.replace("is at least 10", "is >= 10"))
    api.write_text('{"description":"Slots belong to a site and track free_units."}')
    spec = example_pack()
    policy = replace(spec.policies[0], source_quotes=("free_units is >= 10 each.",))
    pointer = replace(spec.entities[1], source_ref="api.json#/description")
    good = replace(spec, entities=(spec.entities[0], pointer, spec.entities[2]), policies=(policy,))
    bad = replace(good, policies=(replace(policy, boundary_expression="free_units > 10"),))
    fenced = "\x60\x60\x60json\n" + json.dumps(good.to_dict()) + "\n\x60\x60\x60"
    backend = FakeBackend([bad.to_dict(), CodeGenResponse(fenced, 20, 30, 0.5, "fixture")])
    pack, metrics = ingest_documents([api, md], backend)
    assert pack == good
    assert metrics == {"attempts": 2, "tokens": {"prompt": 20, "completion": 30, "total": 50}, "latency_s": 0.5}
    assert 'FILE: api.json\nL1: {"description":' in backend.calls[0][2]
    assert "FILE: warehouse.md\nL1: Warehouse" in backend.calls[0][2]
    assert "POL-WH-01" in backend.calls[1][2] and "contradicts quoted" in backend.calls[1][2]
    with pytest.raises(GroundingError, match="contradicts"):
        ingest_documents([md, api], FakeBackend([bad.to_dict(), bad.to_dict()]), max_retries=1)

    # Multi-threshold mismatch, symbolic operator flip (>= clock -> > clock), and unit swap (days -> hours)
    multi_doc = "POL-M1 Quantity must be >= 1 and <= 500 chars; expires_utc >= clock_utc within 30 days."
    p_base = replace(spec.policies[0], source_ref="m.md#L1", source_quotes=(multi_doc,))
    for bad_expr, msg in (
        ("qty >= 1 and qty <= 5000", "not found in quoted bounds"),
        ("expires_utc > clock_utc", "contradicts quoted"),
        ("age <= 30 hours", "contradict quoted units"),
    ):
        with pytest.raises(GroundingError, match=msg):
            verify_grounding(
                {"m.md": multi_doc},
                replace(spec, entities=(), tools=(), policies=(replace(p_base, boundary_expression=bad_expr),)),
            )


def test_stage1_determinism_and_fk_depth(tmp_path: Path) -> None:
    spec = seed_sources(tmp_path)
    modules = set(sys.modules)
    assert qualify_stage1(tmp_path, spec) == {"table_count": 3, "seed_row_count": 67, "fk_depth": 2}
    assert not {name for name in sys.modules.keys() - modules if name.startswith("_foundry_generated_")}
    with closing(sqlite3.connect(tmp_path / "seed" / "seed.db")) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("seeder", "minimum", "error"),
    [
        (SEEDER.replace("foreign_keys=ON", "foreign_keys=OFF").replace('f"site-{i % 3}"', '"missing"'),
         60, "foreign_key_check"),
        ("import os\n" + SEEDER.replace('f"hold-{i}"', 'f"hold-{i}-{os.getpid()}"'), 60, "not deterministic"),
        (SEEDER, 68, "only 67 seed rows"),
        (SEEDER.replace("range(3)", "range(2)").replace("i % 3", "i % 2"), 20, "sites: only 2 rows"),
    ],
)
def test_stage1_rejects_bad_seeds(tmp_path: Path, seeder: str, minimum: int, error: str) -> None:
    spec = seed_sources(tmp_path, seeder=seeder)
    with pytest.raises(QualificationError, match=error):
        qualify_stage1(tmp_path, spec, min_seed_rows=minimum)
    assert not (tmp_path / "seed" / "seed.db").exists()


def test_stage2_checks_runtime_clock_and_domain_timeout(tmp_path: Path) -> None:
    spec = seed_sources(tmp_path)
    qualify_stage1(tmp_path, spec)
    rt_dir = tmp_path / "runtime"
    rt_dir.mkdir(exist_ok=True)
    (rt_dir / "service.py").write_text(SERVICE)
    assert qualify_stage2(tmp_path, spec) == {"tool_count": 3}
    write_env_manifest(tmp_path)
    loaded = load_env_package(tmp_path)
    assert (loaded.timeout_code, loaded.timeout_message) == ("warehouse.rpc_timeout", "Warehouse outcome unknown")
    with closing(loaded.env_factory(tmp_path / "work.db")) as env:
        assert env.reset({"clock_utc": "2032-02-29T00:00:00Z"}) == {"clock_utc": "2032-02-29T00:00:00Z"}
        assert env.reset() == {"clock_utc": spec.clock_utc}


@pytest.mark.parametrize(
    ("service", "error"),
    [
        (SERVICE + "\nfrom datetime import datetime as WallClock\n\ndef wall_time():\n    return WallClock.now()\n",
         "forbidden nondeterministic call WallClock.now"),
        (SERVICE.replace('hold_id = args["hold_id"]', '''hold_id = args["hold_id"]
            if name == "get_hold":
                conn.execute("UPDATE holds SET status='released' WHERE hold_id=?", (hold_id,))'''),
         "read tool get_hold mutated work_db"),
        (SERVICE.replace('(start or {}).get("clock_utc", SPEC.clock_utc)', 'SPEC.clock_utc'), "did not set clock_utc"),
    ],
)
def test_stage2_rejects_runtime_defects(tmp_path: Path, service: str, error: str) -> None:
    spec = seed_sources(tmp_path)
    qualify_stage1(tmp_path, spec)
    rt_dir = tmp_path / "runtime"
    rt_dir.mkdir(exist_ok=True)
    (rt_dir / "service.py").write_text(service)
    with pytest.raises(QualificationError, match=error):
        qualify_stage2(tmp_path, spec)
