"""Offline unit tests for M6 Stage 0a/0b unbinding, capability fixes, and shell self-heal."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from foundry_v2.env_gen import (
    FakeBackend,
    GroundingError,
    compile_environment,
    ingest_documents,
    verify_grounding,
)
from foundry_v2.env_gen.ingest import complete_spec_shell, shell_gaps
from foundry_v2.env_gen.loader import infer_capabilities, load_env_package
from foundry_v2.env_gen.qualify import TEST_FILE, FrozenTestError, QualificationError, qualify_stage1
from foundry_v2.spec_pack import (
    EntitySpec,
    PolicyClause,
    SpecPack,
    SpecPackError,
    ToolContract,
    load_spec_pack,
    save_spec_pack,
)
from foundry_v2.task_gen import pipeline
from foundry_v2.task_gen.admission import ground_candidate
from foundry_v2.task_gen.diversity import factor_pairs, freeze_feasible_factor_pairs
from foundry_v2.task_gen.pool import record_key
from foundry_v2.task_gen.public_env import environment_identity
from foundry_v2.task_spec import compile_blueprint, contracts
from foundry_v2.types import JSONObject

ROOT = Path(__file__).resolve().parents[1]


def _obj(props: JSONObject, required: list[str] | None = None, *, examples: list[JSONObject] | None = None) -> JSONObject:
    schema: JSONObject = {
        "type": "object",
        "properties": props,
        "required": list(required or ()),
        "additionalProperties": False,
    }
    if examples is not None:
        schema["examples"] = examples
    return schema


def _base_policy_doc() -> str:
    return (
        "# Policy\n"
        "Claims must be filed within 14 days.\n"
        "Receipt files live under receipts/ before approval.\n"
    )


def _stage0a_pack() -> SpecPack:
    return SpecPack(
        "spec-pack/1", "claims_ops", "1.0", "Claims policy summary", "2026-03-01T00:00:00Z",
        {"window": "days"}, (),
        (
            PolicyClause("POL-01", "Window", "Claims must be filed within 14 days.", "policy.md#L2", "days <= 14", ("within 14 days",)),
            PolicyClause("POL-02", "Receipt", "Receipt files live under receipts/ before approval.", "policy.md#L3", None, ("receipts/",)),
        ),
        (),
    )


def _valid_shell_pack(*, with_suffix: str = "") -> SpecPack:
    ent = EntitySpec("REQ-01", "claims", ("claim_id",), "Claims", None, ("claim_id", "title", "status"), (), ("title",))
    tools = (
        ToolContract("search_claims", "Search", _obj({"q": {"type": "string"}}, examples=[{"q": "hotel"}]), _obj({"claims": {"type": "array"}}), False),
        ToolContract("get_claim", "Get", _obj({"claim_id": {"type": "string"}}, ["claim_id"], examples=[{"claim_id": "clm_ex"}]), _obj({"claim_id": {"type": "string"}, "status": {"type": "string"}}), False),
        ToolContract("list_workspace_docs", "List docs", _obj({"folder": {"type": "string", "enum": ["receipts", "notes"]}}, examples=[{"folder": "receipts"}]), _obj({"docs": {"type": "array", "items": _obj({"path": {"type": "string"}})}}), False),
        ToolContract("read_workspace_doc", "Read doc", _obj({"path": {"type": "string"}}, ["path"], examples=[{"path": "receipts/r1.txt"}]), _obj({"path": {"type": "string"}, "content": {"type": "string"}}), False),
        ToolContract("approve_claim", "Approve", _obj({"claim_id": {"type": "string"}}, ["claim_id"], examples=[{"claim_id": "clm_ex"}]), _obj({"claim_id": {"type": "string"}, "status": {"type": "string"}}), True, ("POL-01", "POL-02"), ("claims",)),
        ToolContract("write_audit_note", "Note", _obj({"claim_id": {"type": "string"}, "path": {"type": "string"}, "content": {"type": "string"}}, ["claim_id", "path", "content"], examples=[{"claim_id": "clm_ex", "path": "notes/n1.md", "content": "ok"}]), _obj({"path": {"type": "string"}}), True, (), (), ("notes/",)),
    )
    policies = (
        PolicyClause("POL-01", "Window", "Claims must be filed within 14 days." + with_suffix, "policy.md#L2", "days <= 14", ("within 14 days",)),
        PolicyClause("POL-02", "Receipt", "Receipt files live under receipts/ before approval." + with_suffix, "policy.md#L3", None, ("receipts/",)),
    )
    return SpecPack("spec-pack/1", "claims_ops", "1.0", "Claims + Seed data", "2026-03-01T00:00:00Z", {"window": "days"}, (ent,), policies, tools, "claims.timeout", "Timed out")


def test_entity_and_policy_source_ref_invariants_and_clinic_digest_unchanged() -> None:
    derived = EntitySpec("REQ-D1", "items", ("item_id",), "Items", None, ("item_id", "name"), ())
    assert derived.source_ref is None
    with pytest.raises(SpecPackError, match="invariant"):
        SpecPack("spec-pack/1", "d", "1", "s", "2026-01-01T00:00:00Z", {}, (EntitySpec("REQ-D1", "items", ("item_id",), "Items", None, ("item_id",), ("quoted",)),), (), ())
    with pytest.raises(SpecPackError, match="invariant"):
        SpecPack("spec-pack/1", "d", "1", "s", "2026-01-01T00:00:00Z", {}, (replace(derived, source_ref="  "),), (), ())
    with pytest.raises(SpecPackError, match="ungrounded"):
        SpecPack("spec-pack/1", "d", "1", "s", "2026-01-01T00:00:00Z", {}, (), (PolicyClause("POL-1", "t", "r", ""),), ())

    pack = _valid_shell_pack()
    assert "source_ref" not in pack.to_dict()["entities"][0]
    clinic_freeze = json.loads((ROOT / "benchmarks" / "clinic_ops" / "FREEZE.json").read_text(encoding="utf-8"))
    clinic_pack = load_spec_pack(ROOT / "benchmarks" / "clinic_ops" / "spec_pack.json")
    assert clinic_pack.digest == clinic_freeze["spec_pack_digest"]


def test_verify_grounding_default_strict_and_symmetric_interval(tmp_path: Path) -> None:
    shell = _valid_shell_pack()
    docs = {"policy.md": _base_policy_doc()}
    with pytest.raises(GroundingError, match="missing source_ref"):
        verify_grounding(docs, shell)
    verify_grounding(docs, shell, allow_derived_entities=True)

    sym_doc = {"rules.md": "Check in only within 15 minutes before or after the booking start time.\n"}
    sym_pack = SpecPack(
        "spec-pack/1", "room", "1", "s", "2026-01-01T00:00:00Z", {"time": "minutes"}, (),
        (PolicyClause("POL-SYM", "Sym", "Check in window", "rules.md#L1", "minutes_from_start >= -15 and minutes_from_start <= 15", ("within 15 minutes before or after",)),),
        (),
    )
    verify_grounding(sym_doc, sym_pack)

    empty_doc = tmp_path / "empty.md"
    empty_doc.write_text("# Just chat\nNothing actionable.\n", encoding="utf-8")
    empty_raw = {"schema_version": "spec-pack/1", "domain_id": "x", "version": "1", "summary": "s", "clock_utc": "2026-01-01T00:00:00Z", "units": {}, "entities": [], "policies": [], "tools": []}
    with pytest.raises(GroundingError, match="operational policy"):
        ingest_documents([empty_doc], FakeBackend([empty_raw]), max_retries=0)


def test_shell_gaps_and_false_positive_exclusions() -> None:
    stage0a = _stage0a_pack()
    assert set(shell_gaps(stage0a)) >= {"missing entities", "missing tools"}
    valid = _valid_shell_pack()
    assert shell_gaps(valid) == []

    # Unlinked policy, unresolved $ref, missing natural_keys
    no_nk = replace(valid, entities=(replace(valid.entities[0], natural_keys=()),))
    assert "missing entity search capability / natural_keys" in shell_gaps(no_nk)
    with_ref = replace(valid, tools=(*valid.tools[:-1], replace(valid.tools[-1], output_schema={"$ref": "#/components/Note"})))
    assert "unresolved $ref in tool schemas" in shell_gaps(with_ref)
    unlinked = replace(valid, tools=tuple(replace(t, policy_ids=()) for t in valid.tools))
    assert any("unlinked policies" in g for g in shell_gaps(unlinked))

    # Non-workspace tokens (and/or, URLs, MIME, REST paths) must NOT false-trigger workspace gap
    no_ws_tools = tuple(t for t in valid.tools if not t.mutates_workspace_paths and "workspace" not in t.name)
    non_ws_policies = (
        PolicyClause("POL-01", "A", "Checked before/after via https://api.local/rooms/{id} application/json and/or HTTP/1.1.", "p.md#L1", None, ("before/after",)),
    )
    clean_non_ws = replace(valid, policies=non_ws_policies, tools=tuple(replace(t, policy_ids=("POL-01",) if t.is_write else ()) for t in no_ws_tools))
    assert shell_gaps(clean_non_ws) == []


def test_validate_shell_locks_policies_and_rejects_bad_pks_or_refs() -> None:
    base = _stage0a_pack()
    docs = {"policy.md": _base_policy_doc()}
    good = _valid_shell_pack(with_suffix=" Return claims.ineligible on violation.")
    pack, _ = complete_spec_shell(base, docs, FakeBackend([good.to_dict()]), ["missing entities"], max_retries=0)
    assert pack == good

    # Rewriting rule_text (not just suffix) must fail
    tampered = replace(good, policies=(replace(good.policies[0], rule_text="Only within 30 days."), good.policies[1]))
    with pytest.raises(GroundingError, match="locked policy clause"):
        complete_spec_shell(base, docs, FakeBackend([tampered.to_dict()]), ["missing entities"], max_retries=0)

    # Integer PK schema must fail; nullable string ["string", "null"] FK/PK schema passes
    int_pk = replace(good, tools=(replace(good.tools[1], input_schema=_obj({"claim_id": {"type": "integer"}}, ["claim_id"], examples=[{"claim_id": 1}])), *good.tools[2:], good.tools[0]))
    with pytest.raises(GroundingError, match="PK column schema must be string"):
        complete_spec_shell(base, docs, FakeBackend([int_pk.to_dict()]), ["missing entities"], max_retries=0)

    nullable_pk = replace(good, tools=(good.tools[0], replace(good.tools[1], input_schema=_obj({"claim_id": {"type": ["string", "null"]}}, ["claim_id"], examples=[{"claim_id": None}])), *good.tools[2:]))
    pack_null, _ = complete_spec_shell(base, docs, FakeBackend([nullable_pk.to_dict()]), ["missing entities"], max_retries=0)
    assert pack_null == nullable_pk

    bare_list = replace(good, tools=(*good.tools[:2], replace(good.tools[2], output_schema=_obj({"paths": {"type": "array", "items": {"type": "string"}}})), *good.tools[3:]))
    assert any("must contain objects with 'path'" in g for g in shell_gaps(bare_list))
    with pytest.raises(GroundingError, match="must contain objects with 'path'|must return objects containing 'path'"):
        complete_spec_shell(base, docs, FakeBackend([bare_list.to_dict()]), ["missing entities"], max_retries=0)


def test_infer_capabilities_q_and_workspace_list_disambiguation() -> None:
    entities = (
        EntitySpec("REQ-1", "employees", ("emp_id",), "Employees", None, ("emp_id", "full_name"), (), ("full_name",)),
        EntitySpec("REQ-2", "rooms", ("room_id",), "Rooms", None, ("room_id", "name"), (), ("name",)),
        EntitySpec("REQ-3", "claims", ("claim_id",), "Claims", None, ("claim_id", "status"), (), ()),
    )
    tools = (
        ToolContract("list_claims", "List claims", _obj({"status": {"type": "string", "enum": ["open", "paid"]}}), _obj({}), False),
        ToolContract("list_rooms", "List rooms", _obj({"building": {"type": "string"}}), _obj({}), False),
        ToolContract("search_employees", "Search", _obj({"q": {"type": "string"}, "limit": {"type": "integer"}}), _obj({}), False),
        ToolContract("list_workspace_docs", "List docs", _obj({"folder": {"type": "string", "enum": ["receipts", "notes"]}}), _obj({"docs": {"type": "array", "items": _obj({"path": {"type": "string"}})}}), False),
        ToolContract("read_workspace_doc", "Read doc", _obj({"path": {"type": "string"}}, ["path"]), _obj({"path": {"type": "string"}, "content": {"type": "string"}}), False),
        ToolContract("write_audit_note", "Write note", _obj({"claim_id": {"type": "string"}, "path": {"type": "string"}, "content": {"type": "string"}}, ["claim_id", "path", "content"]), _obj({}), True, (), (), ("notes/",)),
    )
    pack = SpecPack("spec-pack/1", "x", "1", "s", "2026-01-01T00:00:00Z", {}, entities, (), tools)
    caps = infer_capabilities(pack)
    assert len(caps.entity_searches) == 1
    assert caps.entity_searches[0].search_tool == "search_employees" and caps.entity_searches[0].query_arg == "q"
    assert caps.workspace is not None
    assert caps.workspace.list_tool == "list_workspace_docs"
    assert caps.workspace.content_arg == "content"
    assert caps.workspace.list_folder_arg == "folder"


def _simple_shell_and_code() -> tuple[SpecPack, dict[str, str], str, dict[str, str], str]:
    ent = EntitySpec("REQ-01", "sites", ("site_id",), "Sites", None, ("site_id", "name"), (), ("name",))
    pol = PolicyClause("POL-01", "Rule", "Need positive name.", "policy.md#L1", None, ("Need positive name.",))
    tools = (
        ToolContract("search_sites", "Search sites", _obj({"q": {"type": "string"}}, examples=[{"q": "north"}]), _obj({"sites": {"type": "array"}}), False),
        ToolContract("get_site", "Get site", _obj({"site_id": {"type": "string"}}, ["site_id"], examples=[{"site_id": "site_ex"}]), _obj({"site_id": {"type": "string"}, "name": {"type": "string"}}), False),
        ToolContract("create_site", "Create site", _obj({"site_id": {"type": "string"}, "name": {"type": "string"}}, ["site_id", "name"], examples=[{"site_id": "site_ex", "name": "Alpha"}]), _obj({"site_id": {"type": "string"}}), True, ("POL-01",), ("sites",)),
    )
    pack = SpecPack("spec-pack/1", "site_ops", "1", "Sites", "2026-01-01T00:00:00Z", {}, (ent,), (pol,), tools, "site.timeout", "Timed out")
    schema = "CREATE TABLE sites(site_id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL);"
    seeder = """import sqlite3
from contextlib import closing
from pathlib import Path

def seed_db(db_path):
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executescript(Path(__file__).with_name("schema.sql").read_text())
        names = [f"North {i}" for i in range(60)]
        names[1] = "North 0"
        conn.executemany("INSERT INTO sites VALUES (?, ?)", [(f"s-{i}", names[i]) for i in range(60)])
"""
    reads = """from foundry_v2.types import failure_observation, success_observation

def invoke(db, workspace, name, args):
    if name == "search_sites":
        rows = db.execute("SELECT site_id, name FROM sites WHERE name LIKE ? ORDER BY site_id", (f"%{args.get('q', '')}%",)).fetchall()
        return success_observation({"sites": [{"site_id": r[0], "name": r[1]} for r in rows]})
    row = db.execute("SELECT site_id, name FROM sites WHERE site_id=?", (args["site_id"],)).fetchone()
    return success_observation({"site_id": row[0], "name": row[1]}) if row else failure_observation("site.not_found", "Missing")
"""
    writes = """from foundry_v2.types import failure_observation, success_observation

def invoke(db, workspace, name, args):
    if not str(args["name"]).strip():
        return failure_observation("site.invalid", "Blank name")
    if db.execute("SELECT 1 FROM sites WHERE site_id=?", (args["site_id"],)).fetchone():
        return failure_observation("site.exists", "Duplicate")
    db.execute("INSERT INTO sites VALUES (?, ?)", (args["site_id"], args["name"]))
    return success_observation({"site_id": args["site_id"]})
"""
    service = """import sqlite3
from contextlib import closing
from pathlib import Path
from foundry_v2.snapshot import backup_sqlite
from foundry_v2.spec_pack import load_spec_pack
from . import tools_read, tools_write

SPEC = load_spec_pack(Path(__file__).resolve().parents[1] / "spec_pack.json")

class Env:
    def __init__(self, seed, work):
        self.seed, self.work = seed, work
    def reset(self, start=None):
        backup_sqlite(self.seed, self.work)
        return {"clock_utc": (start or {}).get("clock_utc", SPEC.clock_utc)}
    def tools(self):
        return tuple({"name": t.name, "description": t.description, "input_schema": t.input_schema, "output_schema": t.output_schema} for t in SPEC.tools)
    def invoke(self, name, args):
        with closing(sqlite3.connect(self.work)) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            return (tools_write if name == "create_site" else tools_read).invoke(conn, None, name, args)
    def close(self):
        pass

def build_environment(seed_db, work_db):
    return Env(seed_db, work_db)
"""
    flows = """from contextlib import closing
from foundry_v2.env_gen.qualify import BusinessFlow

def test_pol_01_positive(tmp_path):
    with closing(BusinessFlow(tmp_path / "work.db")) as flow:
        flow.assert_paired_drop("create_site", {"site_id": "new-1", "name": "Beta"}, "get_site", {"site_id": "new-1"})
        assert flow.invoke("create_site", {"site_id": "new-1", "name": "Beta"})["ok"]

def test_pol_01_negative(tmp_path):
    with closing(BusinessFlow(tmp_path / "work.db")) as flow:
        assert not flow.invoke("create_site", {"site_id": "bad-1", "name": " "})["ok"]
"""
    return pack, {"seed/schema.sql": schema, "seed/seeder.py": seeder}, reads, {"runtime/tools_write.py": writes, "runtime/service.py": service}, flows


def test_compile_shell_heal_bad_repair_json_and_zero_heal_budget(tmp_path: Path) -> None:
    doc = tmp_path / "policy.md"
    doc.write_text("Need positive name.\n", encoding="utf-8")
    pack, seed_files, reads, write_bundle, flows = _simple_shell_and_code()
    stage0a = SpecPack("spec-pack/1", "site_ops", "1", "Sites", "2026-01-01T00:00:00Z", {}, (), pack.policies, ())

    # Case A: Stage 0b + Pre-Stage-3 shell_heal + bad JSON in repair() consumes retry without crashing
    bad_schema_seed = {"seed/schema.sql": "CREATE TABLE wrong(id TEXT PRIMARY KEY);", "seed/seeder.py": seed_files["seed/seeder.py"]}
    out = tmp_path / "healed_bundle"
    backend = FakeBackend([
        stage0a.to_dict(),          # Stage 0a
        pack.to_dict(),             # Stage 0b initial
        bad_schema_seed,            # Stage 1 bad schema
        "not-valid-json",           # Stage 1 repair -> bad JSON -> triggers shell_heal!
        pack.to_dict(),             # shell_heal re-synthesis
        seed_files,                 # healed Stage 1 seed
        reads, write_bundle,        # Stage 2 reads + split writes/service
        flows,                      # Stage 3 frozen tests
    ])
    report = compile_environment([doc], out, backend, max_repair_rounds=1, min_seed_rows=60)
    assert report["qualified"], report
    assert report["stage_results"]["ingest"]["passed"] and report["stage_results"]["shell_synthesize"]["passed"]
    assert "shell_heal" in report["stage_results"] and report["stage_results"]["shell_heal"]["passed"]
    assert not report["one_shot_passed"]
    disk_text = (out / "qualification" / "report.json").read_text(encoding="utf-8")
    assert len(disk_text.splitlines()) < 200
    assert report == json.loads(disk_text)

    # Case B: max_repair_rounds=0 skips shell_heal cleanly
    out_no_heal = tmp_path / "no_heal_bundle"
    backend0 = FakeBackend([stage0a.to_dict(), pack.to_dict(), bad_schema_seed])
    report0 = compile_environment([doc], out_no_heal, backend0, max_repair_rounds=0, min_seed_rows=60)
    assert not report0["qualified"] and "shell_heal" not in report0["stage_results"]

    # Case C: Stage 3 repair tampering frozen tests still raises FrozenTestError
    class TamperBackend(FakeBackend):
        def complete_json(self, system: str, user: str, *, max_completion_tokens=None):  # type: ignore[override]
            if "Stage 2" in system or "runtime/tools_write.py" in user:
                pass
            if "Return JSON with changed files" in system:
                (out_tamper / TEST_FILE).write_text("# tampered\n", encoding="utf-8")
            return super().complete_json(system, user, max_completion_tokens=max_completion_tokens)

    out_tamper = tmp_path / "tamper_bundle"
    bad_flows = flows.replace('"Beta"', '" "')
    tamper_be = TamperBackend([stage0a.to_dict(), pack.to_dict(), seed_files, reads, write_bundle, bad_flows, write_bundle])
    with pytest.raises(FrozenTestError, match="SHA-256"):
        compile_environment([doc], out_tamper, tamper_be, max_repair_rounds=1, min_seed_rows=60)


def test_stage1_rejects_pk_prefix_check_constraint(tmp_path: Path) -> None:
    pack, seed_files, _, _, _ = _simple_shell_and_code()
    bundle = tmp_path / "pk_check_bundle"
    (bundle / "seed").mkdir(parents=True)
    save_spec_pack(pack, bundle / "spec_pack.json")
    bad_schema = "CREATE TABLE sites(site_id TEXT PRIMARY KEY NOT NULL CHECK (substr(site_id, 1, 2) = 's-'), name TEXT NOT NULL);"
    (bundle / "seed" / "schema.sql").write_text(bad_schema, encoding="utf-8")
    (bundle / "seed" / "seeder.py").write_text(seed_files["seed/seeder.py"], encoding="utf-8")
    with pytest.raises(QualificationError, match="CHECK constraint failed"):
        qualify_stage1(bundle, pack, min_seed_rows=60)
    (bundle / "seed" / "schema.sql").write_text(seed_files["seed/schema.sql"], encoding="utf-8")
    assert qualify_stage1(bundle, pack, min_seed_rows=60)["seed_row_count"] == 60


def test_must_refuse_single_read_turn_counts_linked_hop_and_fits_feasible(tmp_path: Path) -> None:
    ent = EntitySpec("REQ-01", "sites", ("site_id",), "Sites", "p.md#L1", ("site_id", "name"), ("Capacity >= 1",), ("name",))
    pol = PolicyClause("POL-01", "Cap", "Capacity >= 1", "p.md#L1", "capacity >= 1", ("Capacity >= 1",))
    tools = (
        ToolContract("search_sites", "Search", _obj({"q": {"type": "string"}}, examples=[{"q": "north"}]), _obj({"sites": {"type": "array"}}), False),
        ToolContract("get_site", "Get", _obj({"site_id": {"type": "string"}}, ["site_id"], examples=[{"site_id": "site_ex"}]), _obj({"site_id": {"type": "string"}, "name": {"type": "string"}}), False),
        ToolContract("create_site", "Create", _obj({"site_id": {"type": "string"}, "name": {"type": "string"}, "capacity": {"type": "integer"}}, ["site_id", "name", "capacity"], examples=[{"site_id": "site_ex", "name": "Alpha", "capacity": 2}]), _obj({"site_id": {"type": "string"}}), True, ("POL-01",), ("sites",)),
    )
    pack = SpecPack("spec-pack/1", "site_ops", "1", "Sites", "2026-01-01T00:00:00Z", {"capacity": "count"}, (ent,), (pol,), tools, "site.timeout", "Timed out")
    _, seed_files, reads, write_bundle, _ = _simple_shell_and_code()
    writes = """from foundry_v2.types import failure_observation, success_observation

def invoke(db, workspace, name, args):
    if args["capacity"] < 1:
        return failure_observation("site.invalid_capacity", "Capacity must be at least 1")
    if db.execute("SELECT 1 FROM sites WHERE site_id=?", (args["site_id"],)).fetchone():
        return failure_observation("site.exists", "Duplicate")
    db.execute("INSERT INTO sites VALUES (?, ?)", (args["site_id"], args["name"]))
    return success_observation({"site_id": args["site_id"]})
"""
    flows = """from contextlib import closing
from foundry_v2.env_gen.qualify import BusinessFlow

def test_pol_01_positive(tmp_path):
    with closing(BusinessFlow(tmp_path / "work.db")) as flow:
        flow.assert_paired_drop("create_site", {"site_id": "new-1", "name": "Beta", "capacity": 1}, "get_site", {"site_id": "new-1"})
        assert flow.invoke("create_site", {"site_id": "new-1", "name": "Beta", "capacity": 1})["ok"]

def test_pol_01_negative(tmp_path):
    with closing(BusinessFlow(tmp_path / "work.db")) as flow:
        assert not flow.invoke("create_site", {"site_id": "bad-1", "name": "Beta", "capacity": 0})["ok"]
"""
    doc = tmp_path / "p.md"
    doc.write_text("Capacity >= 1\n", encoding="utf-8")
    out = tmp_path / "bundle"
    built = compile_environment([doc], out, FakeBackend([pack.to_dict(), seed_files, reads, {"runtime/tools_write.py": writes, "runtime/service.py": write_bundle["runtime/service.py"]}, flows]), max_repair_rounds=0, min_seed_rows=60)
    assert built["qualified"], built
    loaded = load_env_package(out)
    bid, sdig, wdig = environment_identity(loaded)
    ws_dig = wdig or ""
    read_step = contracts.CallStep("search_sites", {"q": "North 2"})
    probe = {"tool_name": "create_site", "arguments": {"site_id": "s-2", "name": "North 2", "capacity": 0}}
    rkey = record_key("sites", ("s-2",))
    meta: JSONObject = {"isolated_probe": probe, "error_code": "site.invalid_capacity", "key_mode": "fresh_key",
                        "target_clues": {rkey: [{"site_id": "s-2", "name": "North 2"}]}}
    bd = contracts.BehaviorDescriptor((), (), "none", "site.invalid_capacity", 1, "must_refuse")
    member = contracts.CandidateMember(
        member_id="m1", reset_clock_utc="2026-01-01T00:00:00Z", public_clue_sources=(),
        turn_groups=(contracts.TurnGroup(1, (read_step,)),), changed_variable=None,
        bd_canonical=bd, causal_edges=(), policy_ids=("POL-01",), role="must_refuse",
        complexity="L3", expected_status="refused", mechanism_tag="m2_must_refuse",
        bucket="m2_must_refuse", target_entities=(f"{bid}/{rkey}",), expected_policy_id="POL-01", metadata=meta,
    )
    family = contracts.CandidateFamily("fam1", "explore", bid, sdig, ws_dig, 0, (member,))
    grounded, *_ = ground_candidate(family, member, loaded, loaded, compile_blueprint, pipeline._screen)
    assert len(grounded.turn_groups) == 1 and grounded.bd.hop_depth == 2
    assert factor_pairs(replace(family, members=(grounded,)), loaded.spec_pack) <= freeze_feasible_factor_pairs(loaded.spec_pack)
