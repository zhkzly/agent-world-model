"""Milestone M1 acceptance tests: EnvPackage v1, de-hardcoded 2-plane gates, clinic_adapter, and builders."""

from __future__ import annotations

import hashlib
import shutil
from contextlib import closing
from pathlib import Path

import pytest
from scripts.check_architecture import STMT_LIMITS, audit

from foundry_v2.env_gen import (
    EntitySearchCapability,
    EnvCapabilities,
    FakeBackend,
    WorkspaceCapability,
    compile_environment,
    load_clinic_env_package,
    load_env_package,
    verify_clinic_freeze,
    write_env_manifest,
    write_env_package,
    write_env_toml,
)
from foundry_v2.env_gen.compiler import BuildSession
from foundry_v2.env_gen.loader import parse_env_toml
from foundry_v2.env_gen.qualify import (
    TEST_FILE,
    qualify_hidden_sensitivity,
    qualify_public_discovery,
    qualify_stage1,
    qualify_stage2,
    qualify_stage3,
)
from foundry_v2.rsi.compile_req import compile_matched_requests
from foundry_v2.rsi.diagnose import parse_prescription
from foundry_v2.spec_pack import EntitySpec, PolicyClause, SpecPack, ToolContract, save_spec_pack
from foundry_v2.task_gen.pipeline import run_pipeline
from test_env_ingest_and_qualify import DOC, SCHEMA, SEEDER, SERVICE, example_pack

ROOT = Path(__file__).resolve().parents[1]


def _make_club_spec() -> SpecPack:
    def obj(props: dict[str, dict[str, object]], req: list[str]) -> dict[str, object]:
        return {"type": "object", "properties": props, "required": req, "additionalProperties": False}

    entities = (
        EntitySpec("REQ-CLB-01", "passes", ("pass_id",), "Unique member passes", "club.md#L1",
                   ("pass_id", "serial", "tier"), ("Pass serial is unique.",), natural_keys=("serial", "tier")),
        EntitySpec("REQ-CLB-02", "members", ("member_id",), "Club members", "club.md#L2",
                   ("member_id", "alias", "badge_code", "wing", "status"), ("Members belong to a wing.",),
                   natural_keys=("alias", "wing")),
        EntitySpec("REQ-CLB-03", "notes", ("note_id",), "Activity notes", "club.md#L3",
                   ("note_id", "member_id", "status"), ("Notes track member activity.",)),
    )
    policies = (
        PolicyClause("POL-CLB-01", "Active status", "Only active members may record notes.",
                     "club.md#L4", None, ("Only active members may record notes.",)),
    )
    tools = (
        ToolContract("lookup_passes", "Lookup pass by serial",
                     obj({"code": {"type": "string"}}, ["code"]), {"type": "object"}, False),
        ToolContract("lookup_members", "Search members by alias",
                     obj({"term": {"type": "string"}}, ["term"]), {"type": "object"}, False),
        ToolContract("list_member_notes", "List notes for a member",
                     obj({"member_id": {"type": "string"}}, ["member_id"]), {"type": "object"}, False),
        ToolContract("browse_files", "List documents by section",
                     obj({"section": {"type": "string", "enum": ["bulletins", "memos"]}}, ["section"]),
                     {"type": "object"}, False),
        ToolContract("open_file", "Open document",
                     obj({"target_path": {"type": "string"}}, ["target_path"]),
                     obj({"doc_path": {"type": "string"}, "text": {"type": "string"}}, ["doc_path", "text"]), False),
        ToolContract("record_note", "Record a member note",
                     obj({"member_id": {"type": "string"}, "note_id": {"type": "string"}, "status": {"type": "string"}},
                         ["member_id", "note_id", "status"]),
                     {"type": "object"}, True, ("POL-CLB-01",), ("notes",)),
        ToolContract("save_memo", "Save a workspace memo",
                     obj({"target_path": {"type": "string"}, "body": {"type": "string"}}, ["target_path", "body"]),
                     obj({"doc_path": {"type": "string"}}, ["doc_path"]), True, (), (), ("memos/",)),
    )
    return SpecPack("spec-pack/1", "club_ops", "1", "Custom two-plane club domain", "2026-05-01T10:00:00Z", {},
                    entities, policies, tools, "club.timeout", "Club request timed out")


_CLUB_SCHEMA = """
CREATE TABLE passes(pass_id TEXT PRIMARY KEY, serial TEXT NOT NULL UNIQUE, tier TEXT NOT NULL);
CREATE TABLE members(member_id TEXT PRIMARY KEY, alias TEXT NOT NULL, badge_code TEXT NOT NULL UNIQUE,
                     wing TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('active', 'paused')));
CREATE TABLE notes(note_id TEXT PRIMARY KEY, member_id TEXT NOT NULL REFERENCES members(member_id), status TEXT NOT NULL);
"""

_CLUB_SEEDER = """
import sqlite3
from contextlib import closing
from pathlib import Path

def seed_db(db_path):
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript(Path(__file__).with_name("schema.sql").read_text())
        db.execute("PRAGMA foreign_keys=ON")
        wings = ("East Wing", "West Hall", "Atrium")
        for i in range(4):
            status = "paused" if i == 3 else "active"
            wing = wings[i % 3]
            db.execute("INSERT INTO passes VALUES (?, ?, ?)", (f"pas_{i}", f"SER-{i:03}", "gold"))
            db.execute("INSERT INTO members VALUES (?, 'Robin Vale', ?, ?, ?)",
                       (f"mem_{i}", f"BDG-{i:03}", wing, status))
            db.execute("INSERT INTO notes VALUES (?, ?, 'open')", (f"not_{i}", f"mem_{i}"))

def seed_workspace(ws_dir):
    for section, ext in (("bulletins", ".txt"), ("memos", ".md")):
        d = ws_dir / section
        d.mkdir(parents=True, exist_ok=True)
        for i in range(8):
            (d / f"robin-{i}{ext}").write_text(f"Robin Vale wing={i} mem_clue_{i}")
"""

_CLUB_SERVICE = """
import sqlite3
from contextlib import closing
from pathlib import Path, PurePosixPath
from shutil import rmtree

from foundry_v2.env_gen.loader import episode_workspace
from foundry_v2.snapshot import backup_sqlite, backup_workspace
from foundry_v2.spec_pack import load_spec_pack
from foundry_v2.types import failure_observation, success_observation

PACK = load_spec_pack(Path(__file__).resolve().parents[1] / "spec_pack.json")

class ClubEnv:
    def __init__(self, seed_db, work_db):
        self.seed, self.work = seed_db, work_db
        self.ws = episode_workspace(work_db)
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
            if name == "lookup_passes":
                rows = [dict(r) for r in db.execute("SELECT * FROM passes WHERE serial LIKE ? ORDER BY pass_id",
                                                    ("%" + args["code"] + "%",))]
                return success_observation({"passes": rows})
            if name == "lookup_members":
                q = "%" + args["term"] + "%"
                rows = [dict(r) for r in db.execute(
                    "SELECT * FROM members WHERE alias LIKE ? OR wing LIKE ? ORDER BY member_id", (q, q))]
                return success_observation({"members": rows})
            if name == "list_member_notes":
                rows = [dict(r) for r in db.execute(
                    "SELECT note_id, member_id, status FROM notes WHERE member_id=? ORDER BY note_id", (args["member_id"],))]
                return success_observation({"notes": rows})
            if name == "browse_files":
                sec = args["section"]
                return success_observation({"items": [
                    {"doc_path": p.relative_to(self.ws).as_posix()}
                    for p in sorted((self.ws / sec).rglob("*")) if p.is_file()
                ]})
            if name == "open_file":
                tp = args["target_path"]
                if ".." in tp.split("/") or not (self.ws / tp).is_file():
                    return failure_observation("club.missing_file", "Missing doc")
                return success_observation({"doc_path": tp, "text": (self.ws / tp).read_text()})
            if name == "record_note":
                row = db.execute("SELECT status FROM members WHERE member_id=?", (args["member_id"],)).fetchone()
                if row is None or row["status"] != "active":
                    return failure_observation("club.member_paused", "Paused")
                db.execute("INSERT OR REPLACE INTO notes VALUES (?, ?, ?)", (args["note_id"], args["member_id"], args["status"]))
                return success_observation({"note_id": args["note_id"]})
            tp, body = args["target_path"], args["body"]
            if not tp.startswith("memos/") or ".." in PurePosixPath(tp).parts or not tp.endswith(".md") or not body.strip():
                return failure_observation("club.bad_memo", "Bad memo")
            (self.ws / tp).write_text(body)
            return success_observation({"doc_path": tp})

    def close(self):
        pass

build_environment = ClubEnv
"""

_CLUB_FLOWS = """
from contextlib import closing
from foundry_v2.env_gen.qualify import BusinessFlow
from foundry_v2.snapshot import open_readonly_sqlite

def test_pol_clb_01_positive(tmp_path):
    with closing(BusinessFlow(tmp_path / "work.db")) as flow:
        with closing(open_readonly_sqlite(flow.seed_db)) as conn:
            active_id = conn.execute("SELECT member_id FROM members WHERE status='active' ORDER BY member_id LIMIT 1").fetchone()[0]
        args = {"member_id": active_id, "note_id": "new-note-1", "status": "closed"}
        flow.assert_paired_drop("record_note", args, "list_member_notes", {"member_id": active_id})
        assert flow.invoke("record_note", args)["ok"]
        doc_path = flow.invoke("browse_files", {"section": "memos"})["data"]["items"][0]["doc_path"]
        memo = {"target_path": doc_path, "body": "Verified club memo body"}
        flow.assert_paired_drop("save_memo", memo, "open_file", {"target_path": doc_path})
        assert flow.invoke("save_memo", memo)["ok"]

def test_pol_clb_01_negative(tmp_path):
    with closing(BusinessFlow(tmp_path / "work.db")) as flow:
        with closing(open_readonly_sqlite(flow.seed_db)) as conn:
            paused_id = conn.execute("SELECT member_id FROM members WHERE status='paused' ORDER BY member_id LIMIT 1").fetchone()[0]
        res = flow.invoke("record_note", {"member_id": paused_id, "note_id": "new-note-2", "status": "open"})
        assert res["error"]["code"] == "club.member_paused"
"""


def _build_valid_warehouse_v1(root: Path) -> Path:
    pack = example_pack()
    write_env_package(
        root, pack,
        runtime_files={"service.py": SERVICE},
        seed_files={"schema.sql": SCHEMA, "seeder.py": SEEDER},
        seal=False,
    )
    qualify_stage1(root, pack)
    write_env_manifest(root)
    return root


def test_env_package_rejects_flat_symlinks_tampering_and_bad_toml(tmp_path: Path) -> None:
    flat = tmp_path / "flat"
    flat.mkdir()
    save_spec_pack(example_pack(), flat / "spec_pack.json")
    (flat / "service.py").write_text(SERVICE)
    (flat / "seed.db").write_bytes(b"sqlite")
    with pytest.raises(FileNotFoundError, match="env.toml"):
        load_env_package(flat)

    valid = _build_valid_warehouse_v1(tmp_path / "valid")
    loaded = load_env_package(valid)
    assert loaded.policy_role == "train_eval"

    # Root symlink must be rejected BEFORE .resolve()
    root_link = tmp_path / "root_link"
    root_link.symlink_to(valid, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        load_env_package(root_link)

    # Extra unmanifested .py file fails closed, whereas qualification/ is ignored
    qual_note = valid / "qualification" / "extra_note.json"
    qual_note.parent.mkdir(parents=True, exist_ok=True)
    qual_note.write_text("{}")
    assert loaded.verify_bundle() == loaded.bundle_digest
    extra_py = valid / "runtime" / "rogue.py"
    extra_py.write_text("X = 1\n")
    with pytest.raises(ValueError, match="loaded bundle changed"):
        loaded.env_factory(tmp_path / "w1.db")
    extra_py.unlink()

    # Symlinked directory inside seed_workspace rejected even when no files inside
    ws_dir = valid / "seed" / "seed_workspace"
    ws_dir.mkdir()
    write_env_toml(valid, example_pack(), seed_workspace=True)
    write_env_manifest(valid)
    outside = tmp_path / "outside"
    outside.mkdir()
    (ws_dir / "linked_sub").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        write_env_manifest(valid)

    # Unknown nested TOML key, unpinned entrypoint, bad policy_role, duplicate search
    bad_toml = tmp_path / "bad.toml"
    base_toml = (valid / "env.toml").read_text()
    bad_toml.write_text(base_toml.replace('builder = "manual"', 'builder = "manual"\nextra_key = "nope"'))
    with pytest.raises(ValueError, match="unknown key"):
        parse_env_toml(bad_toml)
    bad_toml.write_text(base_toml.replace('entrypoint = "runtime/service.py"', 'entrypoint = "qualification/evil.py"'))
    with pytest.raises(ValueError, match="entrypoint"):
        parse_env_toml(bad_toml)
    bad_toml.write_text(base_toml.replace('policy_role = "train_eval"', 'policy_role = "eval"'))
    with pytest.raises(ValueError, match="policy_role"):
        parse_env_toml(bad_toml)
    bad_toml.write_text(base_toml.replace('schema_version = "foundry-env/1"', 'schema_version = "foundry-env/2"'))
    with pytest.raises(ValueError, match="schema_version"):
        parse_env_toml(bad_toml)
    dup_search = (
        base_toml
        + '\n[[capabilities.entity_searches]]\ntable = "holds"\nsearch_tool = "get_hold"\n'
          'query_arg = "hold_id"\nlabel_column = "status"\n\n'
          '[[capabilities.entity_searches]]\ntable = "holds"\nsearch_tool = "other"\n'
          'query_arg = "hold_id"\nlabel_column = "status"\n'
    )
    bad_toml.write_text(dup_search)
    with pytest.raises(ValueError, match="repeat"):
        parse_env_toml(bad_toml)


def test_custom_non_email_office_two_plane_env_passes_all_gates(tmp_path: Path) -> None:
    spec = _make_club_spec()
    caps = EnvCapabilities(
        workspace=WorkspaceCapability(
            list_tool="browse_files", read_tool="open_file",
            path_arg="target_path", path_field="doc_path",
            content_arg="body", content_field="text",
            list_folder_arg="section",
        ),
        entity_searches=(
            EntitySearchCapability("passes", "lookup_passes", "code", "serial", ("tier",)),
            EntitySearchCapability("members", "lookup_members", "term", "alias", ("wing",)),
        ),
    )
    bundle = tmp_path / "club_ops"
    write_env_package(
        bundle, spec,
        runtime_files={"service.py": _CLUB_SERVICE},
        seed_files={"schema.sql": _CLUB_SCHEMA, "seeder.py": _CLUB_SEEDER},
        capabilities=caps, seal=False,
    )
    flows_path = bundle / TEST_FILE
    flows_path.parent.mkdir(parents=True, exist_ok=True)
    flows_path.write_text(_CLUB_FLOWS)

    s1 = qualify_stage1(bundle, spec, min_seed_rows=12)
    assert s1["seed_workspace_doc_count"] == 16
    assert qualify_stage2(bundle, spec)["tool_count"] == len(spec.tools)
    pd = qualify_public_discovery(bundle, spec)
    assert pd["public_write_tool_count"] == 2
    hs = qualify_hidden_sensitivity(bundle, spec)
    assert hs == {"rekeyed_deterministic": True, "attribute_sensitive": True, "workspace_sensitive": True}
    s3 = qualify_stage3(bundle, spec, hashlib.sha256(_CLUB_FLOWS.encode()).hexdigest())
    assert s3["write_readback_ready_tools"] == ["record_note", "save_memo"]
    write_env_manifest(bundle)
    loaded = load_env_package(bundle)
    assert loaded.capabilities == caps


def test_clinic_adapter_and_fail_closed_ood_isolation(tmp_path: Path) -> None:
    clinic_dir = ROOT / "benchmarks" / "clinic_ops"
    manifest = verify_clinic_freeze(clinic_dir)
    assert manifest["task_count"] == 40
    seed_db = tmp_path / "ext" / "clinic_seed.db"
    loaded = load_clinic_env_package(clinic_dir, seed_db=seed_db)
    assert loaded.policy_role == "sealed_ood_eval"
    assert (loaded.timeout_code, loaded.seed_workspace) == ("rpc_deadline_exceeded", None)
    assert len(loaded.bundle_digest) == 64

    with pytest.raises(ValueError, match="outside benchmarks/clinic_ops"):
        load_clinic_env_package(clinic_dir, seed_db=clinic_dir / "leak.db")
    with pytest.raises(ValueError, match="outside benchmarks/clinic_ops"):
        loaded.env_factory(clinic_dir / "work_leak.db")

    work_db = tmp_path / "work.db"
    with closing(loaded.env_factory(work_db)) as env:
        obs = env.reset()
        assert isinstance(obs, dict)
        assert obs["clock_utc"] == obs["clinic_clock_utc"] == "2026-06-15T10:00:00Z"
        assert obs["service"] == "clinic_ops"
        with pytest.raises(ValueError, match="clock_utc"):
            env.reset({"clock_utc": "2026-06-15T11:00:00Z"})

    with pytest.raises(ValueError, match="sealed OOD"):
        run_pipeline(loaded, tmp_path / "ood_synth_out", limit=5)

    deficit = parse_prescription("Exercise l1_direct checks.", allowed_domains=("library_ops",), quota_total=5)
    flat_dir = tmp_path / "library_ops"
    flat_dir.mkdir()
    save_spec_pack(example_pack(), flat_dir / "spec_pack.json")
    with pytest.raises(FileNotFoundError, match="env.toml"):
        compile_matched_requests(deficit, domain_bundles={"library_ops": flat_dir})

    ood_dir = tmp_path / "warehouse_fixture"
    ood_dir.mkdir()
    save_spec_pack(example_pack(), ood_dir / "spec_pack.json")
    write_env_toml(ood_dir, example_pack(), policy_role="sealed_ood_eval", seed_workspace=False)
    wh_def = parse_prescription("Exercise l1_direct checks.", allowed_domains=("warehouse_fixture",), quota_total=5)
    with pytest.raises(ValueError, match="sealed OOD"):
        compile_matched_requests(wh_def, domain_bundles={"warehouse_fixture": ood_dir})

    # Tamper detection on copied freeze directory (benchmarks/clinic_ops itself untouched)
    copied_clinic = tmp_path / "copied_clinic"
    shutil.copytree(clinic_dir, copied_clinic)
    verify_clinic_freeze(copied_clinic)
    copied_loaded = load_clinic_env_package(copied_clinic, seed_db=tmp_path / "c_seed.db")
    (copied_clinic / "spec_pack.json").write_text("{}")
    with pytest.raises(ValueError, match="drift"):
        verify_clinic_freeze(copied_clinic)
    with pytest.raises(ValueError, match="changed on disk"):
        copied_loaded.verify_bundle()


def test_compile_environment_with_custom_builder_and_concise_report(tmp_path: Path) -> None:
    from test_env_compiler_repair import FLOWS

    doc = tmp_path / "warehouse.md"
    doc.write_text(DOC)
    pack = example_pack()

    def custom_fixture_builder(session: BuildSession, spec: SpecPack) -> None:
        session.write("seed/schema.sql", SCHEMA)
        session.write("seed/seeder.py", SEEDER)
        session.stage = "stage1"
        session.gate(lambda: qualify_stage1(session.bundle, spec, min_seed_rows=60), lambda _: None)
        session.write("runtime/service.py", SERVICE)
        session.stage = "stage2"
        session.gate(lambda: qualify_stage2(session.bundle, spec), lambda _: None)
        session.write(TEST_FILE, FLOWS)
        session.stage = "stage3"
        h = session.lock_tests()
        session.stage_result()["test_sha256"] = h
        session.gate(lambda: qualify_stage3(session.bundle, spec, h), lambda _: None)

    out = tmp_path / "custom_out"
    report = compile_environment([doc], out, FakeBackend([pack.to_dict()]), builder=custom_fixture_builder)
    assert report["qualified"] and report["builder"] == "custom_fixture_builder"
    report_lines = (out / "qualification" / "report.json").read_text().splitlines()
    assert len(report_lines) < 200
    assert (out / "qualification" / "policy_index.json").is_file()
    loaded = load_env_package(out)
    assert loaded.verify_bundle() == report["bundle_digest"]


def test_architecture_headroom_and_mounted_reports_under_200_lines() -> None:
    counts, errors = audit(ROOT)
    assert errors == []
    for layer, limit in STMT_LIMITS.items():
        assert counts[layer] <= 0.75 * limit, f"{layer}: {counts[layer]} > 75% of {limit}"
    envs = ROOT / ".artifacts" / "envs"
    for bundle in sorted(envs.iterdir()):
        if not bundle.is_dir():
            continue
        report_lines = (bundle / "qualification" / "report.json").read_text().splitlines()
        assert len(report_lines) < 200, f"{bundle.name}: {len(report_lines)} lines"
