"""Milestone M7 tests: 4-gate spec-audit, flat archive, Entry A/C, generic sealed_ood C-08, and M6 follow-ups."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from foundry_v2.cli import seal_ood_benchmark
from foundry_v2.env_gen import (
    CodeGenResponse,
    EntitySearchCapability,
    EnvCapabilities,
    FakeBackend,
    load_env_package,
    write_env_package,
)
from foundry_v2.env_gen.compiler import BuildSession, _heal_shell_pre_stage3
from foundry_v2.env_gen.discovery import _rekey
from foundry_v2.env_gen.loader import infer_capabilities
from foundry_v2.env_gen.mechanism_graph import build_static_mechanism_graph
from foundry_v2.rsi.dataset import prepare_sft
from foundry_v2.rsi.diagnose import diagnose_episodes, task_index
from foundry_v2.rsi.dpo import build_contrastive_dpo_pairs
from foundry_v2.rsi.orchestrator import _load_rsi_inputs
from foundry_v2.rsi.publish import publish_dataset, verify_derived_dataset
from foundry_v2.rsi.scorecard import ArmInput, build_scorecard
from foundry_v2.rsi.session import open_task_session_pool
from foundry_v2.rsi.spec_audit import (
    ALL_MECHANISMS,
    append_spec_archive,
    audit_spec_bundle,
    load_spec_archive,
    sample_niche_brief,
    slice_dirty_corpus,
)
from foundry_v2.rsi.verl_adapter import export_verl_prompts
from foundry_v2.run_bundle import RunEnvironment, RunMeta, load_run_bundle, write_run_bundle
from foundry_v2.runner import ScriptedDriver
from foundry_v2.spec_pack import EntitySpec, PolicyClause, SpecPack, ToolContract
from foundry_v2.task_gen.boundaries import BoundaryCandidateSource
from foundry_v2.task_gen.explore import chronology_floor, operations
from foundry_v2.task_gen.pipeline import run_pipeline
from foundry_v2.task_gen.pool import ProvenanceEntityPool
from foundry_v2.task_gen.public_env import InvocationBudget, make_public_env_factory
from foundry_v2.task_spec import (
    OutputSpec,
    ProcessSpec,
    RowMatch,
    SynthesisRequest,
    TaskBlueprint,
    env_ref_from_loaded,
    load_task_dataset,
    regrade_run_bundle,
    run_task_dataset,
    write_task_dataset,
)
from foundry_v2.task_spec.contracts import CallStep
from foundry_v2.task_spec.dataset import TaskDatasetMeta
from foundry_v2.train import grpo as train_grpo
from foundry_v2.train import qlora as train_qlora
from foundry_v2.train.rollout import eval_local_run

ROOT = Path(__file__).resolve().parents[1]

_DOC = "\n".join([
    "# Ledger Grant Service",
    "Only active sponsors may approve grants up to 500 USD.",
    "Confirmed grants can only be released at least 1 hour before expiry.",
    "Every grant requires an itemized memo under `memos/` and distinct sponsor and grantee roles.",
])

_SCHEMA = """
CREATE TABLE members(member_id TEXT PRIMARY KEY, handle TEXT NOT NULL, is_active INTEGER NOT NULL, tier TEXT NOT NULL);
CREATE TABLE grants(grant_id TEXT PRIMARY KEY, grantee_id TEXT NOT NULL REFERENCES members(member_id),
                    approver_id TEXT REFERENCES members(member_id), amount_cents INTEGER NOT NULL,
                    status TEXT NOT NULL, created_utc TEXT NOT NULL, expires_utc TEXT NOT NULL, memo_path TEXT);
"""

_SEEDER = """
import sqlite3
from contextlib import closing
from pathlib import Path

def seed_db(db_path):
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript(Path(__file__).with_name("schema.sql").read_text())
        for i in range(10):
            db.execute("INSERT INTO members VALUES (?, ?, ?, ?)", (f"m_{i:02}", f"User {i}", int(i < 8), "lead" if i < 5 else "staff"))
        for i in range(12):
            db.execute(
                "INSERT INTO grants VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"g_{i:02}", f"m_{i % 10:02}", None if i < 8 else "m_01", 10000 + i * 1000,
                 "pending" if i < 8 else "approved", "2026-04-01T00:00:00Z", "2026-06-02T12:00:00Z", f"memos/m_{i:02}.md"),
            )

def seed_workspace(ws_dir):
    (ws_dir / "memos").mkdir(parents=True, exist_ok=True)
    for i in range(6):
        (ws_dir / "memos" / f"m_{i:02}.md").write_text(f"Grant memo for User {i}\\nDate: 2026-04-02T00:00:00Z\\n", encoding="utf-8")
"""

_SERVICE = """
import json, sqlite3
from pathlib import Path
from shutil import copyfile

def _err(code, msg):
    return {"ok": False, "data": None, "error": {"code": code, "message": msg}}

class GrantEnv:
    def __init__(self, work_db):
        self.work_db = Path(work_db)
        self.ws = self.work_db.with_suffix(".workspace")
        self.clock = "2026-05-01T12:00:00Z"
    def reset(self, start=None):
        self.clock = (start or {}).get("clock_utc", "2026-05-01T12:00:00Z")
        return {"clock_utc": self.clock, "service": "grant_ledger"}
    def tools(self):
        spec = json.loads((Path(__file__).resolve().parents[1] / "spec_pack.json").read_text())
        return tuple({k: t[k] for k in ("name", "description", "input_schema", "output_schema")} for t in spec["tools"])
    def invoke(self, name, args):
        with sqlite3.connect(self.work_db) as db:
            db.row_factory = sqlite3.Row
            if name == "search_members":
                q = f"%{args.get('q', '')}%"
                rows = [dict(r) for r in db.execute("SELECT * FROM members WHERE handle LIKE ? ORDER BY member_id", (q,))]
                return {"ok": True, "data": {"members": rows}, "error": None}
            if name == "get_grant":
                row = db.execute("SELECT * FROM grants WHERE grant_id=?", (args["grant_id"],)).fetchone()
                return {"ok": True, "data": dict(row), "error": None} if row else _err("grant.not_found", "Missing grant")
            if name == "list_memos":
                d = self.ws / "memos"
                items = [{"path": f"memos/{p.name}"} for p in sorted(d.iterdir())] if d.is_dir() else []
                return {"ok": True, "data": {"items": items}, "error": None}
            if name == "read_memo":
                p = self.ws / args["path"]
                return {"ok": True, "data": {"path": args["path"], "content": p.read_text()}, "error": None} if p.is_file() else _err("memo.not_found", "No memo")
            if name == "approve_grant":
                g = db.execute("SELECT * FROM grants WHERE grant_id=?", (args["grant_id"],)).fetchone()
                m = db.execute("SELECT * FROM members WHERE member_id=?", (args["approver_id"],)).fetchone()
                if not g or not m:
                    return _err("grant.not_found", "Missing record")
                if not m["is_active"]:
                    return _err("grant.inactive", "Inactive sponsor")
                if args["approver_id"] == g["grantee_id"]:
                    return _err("grant.self_approve", "Cannot approve own grant")
                if args["amount_cents"] > 50000:
                    return _err("grant.amount_cap", "Exceeds 500 USD cap")
                db.execute("UPDATE grants SET approver_id=?, amount_cents=?, status='approved' WHERE grant_id=?", (args["approver_id"], args["amount_cents"], args["grant_id"]))
                return {"ok": True, "data": {"grant_id": args["grant_id"], "status": "approved"}, "error": None}
            if name == "release_grant":
                g = db.execute("SELECT * FROM grants WHERE grant_id=?", (args["grant_id"],)).fetchone()
                if not g:
                    return _err("grant.not_found", "Missing grant")
                if self.clock >= "2026-06-02T11:00:00Z":
                    return _err("grant.too_late", "Inside 1h release lock")
                db.execute("UPDATE grants SET status='released' WHERE grant_id=?", (args["grant_id"],))
                return {"ok": True, "data": {"grant_id": args["grant_id"], "status": "released"}, "error": None}
            if name == "write_memo":
                target = self.ws / args["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(args["content"], encoding="utf-8")
                return {"ok": True, "data": {"path": args["path"]}, "error": None}
        return _err("unknown_tool", name)
    def close(self):
        pass

def build_environment(seed_db, work_db):
    w = Path(work_db)
    w.parent.mkdir(parents=True, exist_ok=True)
    copyfile(seed_db, w)
    src_ws = Path(__file__).resolve().parents[1] / "seed" / "seed_workspace"
    dst_ws = w.with_suffix(".workspace")
    if src_ws.is_dir():
        for p in src_ws.rglob("*"):
            if p.is_file():
                t = dst_ws / p.relative_to(src_ws)
                t.parent.mkdir(parents=True, exist_ok=True)
                copyfile(p, t)
    return GrantEnv(w)
"""


def _grant_spec(domain_id: str = "grant_ops") -> SpecPack:
    def obj(props: dict[str, object], req: list[str], *, examples: list[dict[str, object]] | None = None) -> dict[str, object]:
        out: dict[str, object] = {"type": "object", "properties": props, "required": req, "additionalProperties": False}
        if examples is not None:
            out["examples"] = examples
        return out

    entities = (
        EntitySpec("REQ-1", "members", ("member_id",), "Members", "grant.md#L2",
                   ("member_id", "handle", "is_active", "tier"), ("Only active sponsors may approve grants up to 500 USD.",),
                   natural_keys=("handle", "tier")),
        EntitySpec("REQ-2", "grants", ("grant_id",), "Grants", "grant.md#L4",
                   ("grant_id", "grantee_id", "approver_id", "amount_cents", "status", "created_utc", "expires_utc", "memo_path"),
                   ("Every grant requires an itemized memo under `memos/` and distinct sponsor and grantee roles.",)),
    )
    policies = (
        PolicyClause("POL-1", "Cap", "Only active sponsors may approve grants up to 500 USD.",
                     "grant.md#L2", "amount_usd <= 500", ("Only active sponsors may approve grants up to 500 USD.",)),
        PolicyClause("POL-2", "Release", "Confirmed grants can only be released at least 1 hour before expiry. grant.too_late",
                     "grant.md#L3", "hours_until_expiry >= 1", ("Confirmed grants can only be released at least 1 hour before expiry.",)),
    )
    tools = (
        ToolContract("search_members", "Search members", obj({"q": {"type": "string"}}, [], examples=[{"q": "alice"}]), {"type": "object"}, False),
        ToolContract("get_grant", "Get grant", obj({"grant_id": {"type": "string"}}, ["grant_id"], examples=[{"grant_id": "g_00"}]), {"type": "object"}, False),
        ToolContract("list_memos", "List memos", obj({}, [], examples=[{}]), obj({"items": {"type": "array", "items": obj({"path": {"type": "string"}}, ["path"])}}, ["items"]), False),
        ToolContract("read_memo", "Read memo", obj({"path": {"type": "string"}}, ["path"], examples=[{"path": "memos/g_00.md"}]),
                     obj({"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]), False),
        ToolContract("approve_grant", "Approve grant",
                     obj({"grant_id": {"type": "string"}, "approver_id": {"type": "string"}, "amount_cents": {"type": "integer", "minimum": 100}},
                         ["grant_id", "approver_id", "amount_cents"],
                         examples=[{"grant_id": "g_00", "approver_id": "m_01", "amount_cents": 10000}]),
                     {"type": "object"}, True, ("POL-1",), ("grants",)),
        ToolContract("release_grant", "Release grant",
                     obj({"grant_id": {"type": "string"}}, ["grant_id"], examples=[{"grant_id": "g_00"}]),
                     {"type": "object"}, True, ("POL-2",), ("grants",)),
        ToolContract("write_memo", "Write memo",
                     obj({"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"],
                         examples=[{"path": "memos/g_00.md", "content": "note"}]),
                     {"type": "object"}, True, (), (), ("memos/",)),
    )
    return SpecPack("spec-pack/1", domain_id, "1", "Grant service", "2026-05-01T12:00:00Z", {},
                    entities, policies, tools, f"{domain_id}.timeout", "Timed out")


def _materialize_grant_bundle(out_dir: Path, tmp_work: Path, *, domain_id: str = "grant_ops", policy_role: str = "train_eval") -> Path:
    tmp_work.mkdir(parents=True, exist_ok=True)
    db_file = tmp_work / "seed.db"
    ns: dict[str, object] = {}
    exec(_SEEDER, ns)
    schema_p = tmp_work / "schema.sql"
    schema_p.write_text(_SCHEMA, encoding="utf-8")
    ns["__file__"] = str(schema_p)
    ns["seed_db"](str(db_file))
    ws_dir = tmp_work / "ws"
    ns["seed_workspace"](ws_dir)
    spec = _grant_spec(domain_id)
    write_env_package(
        out_dir, spec, runtime_files={"service.py": _SERVICE},
        seed_files={"schema.sql": _SCHEMA, "seeder.py": _SEEDER},
        seed_db=db_file, seed_workspace=ws_dir, policy_role=policy_role,  # type: ignore[arg-type]
    )
    (out_dir / "sources").mkdir(exist_ok=True)
    (out_dir / "sources" / "grant.md").write_text(_DOC, encoding="utf-8")
    (out_dir / "resources").mkdir(exist_ok=True)
    (out_dir / "resources" / "ref.txt").write_text("static-resource", encoding="utf-8")
    from foundry_v2.env_gen.loader import write_env_manifest

    digest = write_env_manifest(out_dir)
    (out_dir / "qualification").mkdir(exist_ok=True)
    (out_dir / "qualification" / "report.json").write_text(
        json.dumps({"qualified": True, "bundle_digest": digest}, indent=2) + "\n", encoding="utf-8",
    )
    return out_dir


def _sample_blueprints(loaded, *, split: str = "train", buckets: tuple[str, ...] = ("normal_l1_l2", "m1_post_commit_drop")) -> list[TaskBlueprint]:
    digest = loaded.verify_bundle()
    seed_sha = env_ref_from_loaded(loaded).seed_digest
    ws_sha = env_ref_from_loaded(loaded).workspace_digest
    domain = loaded.spec_pack.domain_id
    bps = []
    tools = [t.name for t in loaded.spec_pack.tools if t.is_write]
    for i, b in enumerate(buckets):
        w = tools[i % len(tools)]
        bps.append(TaskBlueprint(
            f"t-{i}", f"fam-{i}", domain, b, "L2",
            "m1_post_commit_drop" if b == "m1_post_commit_drop" else "l2_chain",  # type: ignore[arg-type]
            ("POL-1",), digest, seed_sha, None, {"clock_utc": "2026-05-01T12:00:00Z"},
            f"Execute {w} for grant case {i}.", "v4-discovery", (), (),
            (RowMatch("grants", {"grant_id": "g_00"}, {"status": ("==", "approved")}, 1),),
            ProcessSpec("normal_write", (w,), ("get_grant",), {w: 1}),
            OutputSpec("completed", "POL-1", "g_00", existing_output_entity=True),
            (f"{digest}/grants/[\"g_00\"]",), (w, "get_grant"), (f"write:{w}",),
            (frozenset({w}), (f"write:{w}",), "m1_post_commit_drop" if b == "m1_post_commit_drop" else "l2_chain", "L2"),
            split=split, effective_workspace_digest=ws_sha,  # type: ignore[arg-type]
        ))
    return bps


def test_m7_spec_audit_four_gates_and_flat_archive(tmp_path: Path) -> None:
    bundle = _materialize_grant_bundle(tmp_path / "grant_env", tmp_path / "w1")
    loaded = load_env_package(bundle)
    ts_dir = tmp_path / "grant_ts"
    write_task_dataset(ts_dir, _sample_blueprints(loaded), environments={"grant_ops": env_ref_from_loaded(loaded)}, sampler_name="t")
    archive = tmp_path / "archive.jsonl"

    rep = audit_spec_bundle(bundle, taskset_dir=ts_dir, archive_path=archive, record=True)
    assert rep["passed"] is True
    assert all(g["passed"] for g in rep["gates"].values())
    assert len(load_spec_archive(archive)) == 1
    # Duplicate record dedups instead of exploding directory or rows
    audit_spec_bundle(bundle, taskset_dir=ts_dir, archive_path=archive, record=True)
    assert len(archive.read_text().splitlines()) == 1

    # Gate 1 negative: wrong qualification bundle_digest + malformed JSON
    (bundle / "qualification" / "report.json").write_text("{bad-json", encoding="utf-8")
    bad_g1 = audit_spec_bundle(bundle, taskset_dir=ts_dir, archive_path=archive, record=True)
    assert bad_g1["passed"] is False and bad_g1["gates"]["grounding_and_contract"]["passed"] is False
    assert len(load_spec_archive(archive)) == 1  # Failed audits NEVER pollute archive

    # Gate 1 negative: forged verbatim quote
    (bundle / "qualification" / "report.json").write_text(
        json.dumps({"qualified": True, "bundle_digest": loaded.verify_bundle()}) + "\n", encoding="utf-8",
    )
    (bundle / "sources" / "grant.md").write_text("# Unrelated text\nNothing matches here.\n", encoding="utf-8")
    from foundry_v2.env_gen.loader import write_env_manifest

    write_env_manifest(bundle)
    assert audit_spec_bundle(bundle)["gates"]["grounding_and_contract"]["passed"] is False

    # Gate 2 negative: shallow 1-table CRUD toy (no FK, no workspace files, <20 rows)
    toy = tmp_path / "toy_env"
    toy_spec = replace(
        _grant_spec("toy_ops"),
        entities=(EntitySpec("REQ-1", "items", ("item_id",), "Items", "toy.md#L1", ("item_id", "name"), ("Items exist.",)),),
        tools=(
            ToolContract("get_item", "Get", {"type": "object", "properties": {"item_id": {"type": "string"}}, "required": ["item_id"]}, {"type": "object"}, False),
            ToolContract("put_item", "Put", {"type": "object", "properties": {"item_id": {"type": "string"}}, "required": ["item_id"]}, {"type": "object"}, True, ("POL-1",), ("items",)),
        ),
    )
    tdb = tmp_path / "toy.db"
    with closing(sqlite3.connect(tdb)) as db, db:
        db.execute("CREATE TABLE items(item_id TEXT PRIMARY KEY, name TEXT)")
        db.execute("INSERT INTO items VALUES ('i1', 'n1')")
    write_env_package(toy, toy_spec, runtime_files={"service.py": _SERVICE}, seed_db=tdb)
    assert audit_spec_bundle(toy)["gates"]["state_and_mechanism_depth"]["passed"] is False

    # Gate 3 negative: normal_l1_l2-only zero-adversarial/recovery taskset
    bundle_ok = _materialize_grant_bundle(tmp_path / "grant_ok", tmp_path / "w2")
    loaded_ok = load_env_package(bundle_ok)
    normal_ts = tmp_path / "normal_ts"
    write_task_dataset(normal_ts, _sample_blueprints(loaded_ok, buckets=("normal_l1_l2", "normal_l1_l2")),
                       environments={"grant_ops": env_ref_from_loaded(loaded_ok)}, sampler_name="t")
    assert audit_spec_bundle(bundle_ok, taskset_dir=normal_ts)["gates"]["taskset_coverage_and_isolation"]["passed"] is False

    # Gate 4 negative: near-clone under DIFFERENT domain_id rejected against archive
    clone = _materialize_grant_bundle(tmp_path / "clone_env", tmp_path / "w3", domain_id="grant_ops_clone")
    g4_rep = audit_spec_bundle(clone, archive_path=archive, min_novelty=0.25)
    assert g4_rep["gates"]["structural_novelty"]["passed"] is False and g4_rep["passed"] is False


def test_m7_entry_a_slice_and_entry_c_niche(tmp_path: Path) -> None:
    p1_dir = ROOT / ".artifacts" / "rough_probe" / "inputs"
    noise = tmp_path / "coffee_memo.md"
    noise.write_text("# Office Kitchen Etiquette\nPlease rinse mugs and turn off the toaster before leaving.\n", encoding="utf-8")
    p1_a, p1_b = tmp_path / "p1_expense_policy.md", tmp_path / "p1_finance_amendment.md"
    p1_a.write_text(
        "# Northstar Labs — Employee Travel & Meal Expense Policy (2025)\n"
        "- Claims must be filed within 30 days under `receipts/` up to at most 500 USD.\n",
        encoding="utf-8",
    )
    p1_b.write_text(
        "# Finance Operations Notice — Q1 Tightening\n"
        "Updates the 2025 Expense Policy: window drops to 14 days and cap to 300 USD unless signed under `waivers/`.\n",
        encoding="utf-8",
    )
    p2_a = tmp_path / "p2_room_rules.md"
    p2_a.write_text(
        "# Meeting Room Usage Guidelines\n"
        "- Only active employees can book meeting room slots for 30 minutes to 180 minutes.\n",
        encoding="utf-8",
    )
    if (p1_dir / "p2_room_openapi.json").is_file():
        (tmp_path / "p2_room_openapi.json").write_text((p1_dir / "p2_room_openapi.json").read_text(), encoding="utf-8")

    # Single-cluster isolation: selects p2 or p1 cluster cleanly without pulling coffee_memo noise
    sliced = slice_dirty_corpus([tmp_path], max_docs=4, max_hops=2)
    assert sliced["schema_version"] == "foundry-entry-a-slice/1"
    assert str(noise.resolve()) not in sliced["selected_docs"]
    p1_only = slice_dirty_corpus([p1_a, p1_b, noise], max_docs=4, max_hops=2)
    assert set(p1_only["selected_docs"]) == {str(p1_a.resolve()), str(p1_b.resolve())}

    # Symlink rejection
    sym = tmp_path / "bad_link.md"
    sym.symlink_to(p1_a)
    with pytest.raises(ValueError, match="symlink"):
        slice_dirty_corpus([sym])

    # Entry C: archive saturation threshold (>= 3 passed domains, ignores failed rows)
    archive = tmp_path / "arch.jsonl"
    for i, dom in enumerate(("dom_a", "dom_b", "dom_c")):
        append_spec_archive(archive, {"domain_id": dom, "bundle_digest": f"{i}" * 64, "passed": True,
                                      "mechanism_vector": ["fk_relational", "clock_window_guard", "workspace_two_plane"]})
    append_spec_archive(archive, {"domain_id": "bad_dom", "bundle_digest": "f" * 64, "passed": False,
                                  "mechanism_vector": list(ALL_MECHANISMS)})
    brief = sample_niche_brief(archive_path=archive, rng_seed=7, exclude_domains=["extra_dom"], friction_count=3)
    assert brief["schema_version"] == "foundry-spec-brief/1"
    assert "bad_dom" not in brief["exclude_domains"] and {"dom_a", "dom_b", "dom_c", "extra_dom"} <= set(brief["exclude_domains"])
    assert set(brief["exclude_mechanisms"]) == {"fk_relational", "clock_window_guard", "workspace_two_plane"}
    assert len(brief["friction_ops"]) == 3 and not (set(brief["friction_ops"]) & set(brief["exclude_mechanisms"]))
    # Archive revision deduplication: multiple passed digests for same domain_id must not inflate mechanism frequencies
    for rev in range(5):
        append_spec_archive(archive, {"domain_id": "dom_a", "bundle_digest": f"d{rev}" + "0" * 62, "passed": True,
                                      "mechanism_vector": ["fk_relational", "idempotency_key"]})
    brief_dedup = sample_niche_brief(archive_path=archive, rng_seed=7, friction_count=3)
    assert "idempotency_key" not in brief_dedup["exclude_mechanisms"]
    with pytest.raises(ValueError, match="friction_count"):
        sample_niche_brief(archive_path=archive, friction_count=len(ALL_MECHANISMS) + 1)


def test_m7_seal_ood_and_generic_c08_isolation_matrix(tmp_path: Path) -> None:
    bundle = _materialize_grant_bundle(tmp_path / "grant_env", tmp_path / "w_ood")
    loaded = load_env_package(bundle)
    ts_dir = tmp_path / "grant_ts"
    ds = write_task_dataset(ts_dir, _sample_blueprints(loaded), environments={"grant_ops": env_ref_from_loaded(loaded)}, sampler_name="t")

    out_b, out_t = tmp_path / "sealed_env", tmp_path / "sealed_ts"
    info = seal_ood_benchmark(bundle, ts_dir, out_b, out_t)
    assert info["policy_role"] == "sealed_ood_eval" and info["split"] == "sealed_ood"
    assert (out_b / "resources" / "ref.txt").is_file() and not (out_b / "qualification").exists()

    sealed_loaded = load_env_package(out_b)
    sealed_ds = load_task_dataset(out_t)
    assert sealed_loaded.policy_role == "sealed_ood_eval"
    assert sealed_ds.meta.splits == {"sealed_ood": 2} and not sealed_ds.solutions
    assert all(bp.bundle_digest == sealed_loaded.verify_bundle() for bp in sealed_ds.blueprints)
    assert all(any(e.startswith(f"{sealed_loaded.verify_bundle()}/") for e in bp.primary_entities) for bp in sealed_ds.blueprints)

    # Rejects mixed train + sealed_ood TaskDatasetMeta, RunMeta bad run_kind, overlap/exists, and seed_override
    with pytest.raises(ValueError):
        TaskDatasetMeta("s", 2, {"train": 1, "sealed_ood": 1}, {"normal_l1_l2": 2}, ds.meta.environments)
    with pytest.raises(ValueError, match="run_kind"):
        RunMeta("teacher", "m", "d", 4, "sealed_ood", "task_dataset", sealed_ds.digest,
                {"grant_ops": RunEnvironment(info["env_digest"], env_ref_from_loaded(sealed_loaded).seed_digest, "sealed_ood_eval",
                                             env_ref_from_loaded(sealed_loaded).workspace_digest)})
    with pytest.raises(FileExistsError):
        seal_ood_benchmark(bundle, ts_dir, out_b, tmp_path / "fresh_ts")
    with pytest.raises(ValueError, match="overlap"):
        seal_ood_benchmark(bundle, ts_dir, bundle / "sub_env", tmp_path / "fresh_ts2")

    # Gate 4 on sealed copy against archive with original domain passes (no self-collision!)
    archive = tmp_path / "arch.jsonl"
    assert audit_spec_bundle(bundle, taskset_dir=ts_dir, archive_path=archive, record=True)["passed"] is True
    assert audit_spec_bundle(out_b, taskset_dir=out_t, archive_path=archive)["passed"] is True

    # Pull-mode sealed_ood eval RunBundle works end-to-end and regrades/scorecards/publishes cleanly
    sealed_run_dir = tmp_path / "sealed_run"
    with open_task_session_pool(out_t, [out_b], purpose="eval", split="sealed_ood", out_run_dir=sealed_run_dir) as pool:
        for pub in pool.public_tasks:
            pool.create(pub.task_id, domain_id=pub.domain_id, task_id=pub.task_id)
            pool.finish(pub.task_id, json.dumps({"status": "completed", "entity_id": "g_00", "policy_id": "POL-1", "summary": "done"}))
        sealed_run = pool.seal_run()
    assert sealed_run is not None
    sealed_run = load_run_bundle(sealed_run_dir)
    assert regrade_run_bundle(sealed_run_dir, env_packages={"grant_ops": sealed_loaded}, taskset_dir=out_t).diffs == ()
    assert build_scorecard([ArmInput("ood", "arm", sealed_run_dir)], tasksets={"ood": out_t})["datasets"]["ood"]["runs"]["arm"]["status"] == "ok"

    pub_eval = tmp_path / "pub_eval"
    card = publish_dataset(pub_eval, purpose="eval_benchmark", taskset_dir=out_t, sealed_run=sealed_run)
    assert verify_derived_dataset(pub_eval)["splits"] == ["sealed_ood"] and card["sealed_ood_included"] is True

    # C-08 Fail-Closed Matrix across ALL training/RSI paths
    for fn in (
        lambda: run_pipeline(sealed_loaded, tmp_path / "bad_p"),
        lambda: task_index(sealed_ds),
        lambda: diagnose_episodes(sealed_run, sealed_ds, allowed_domains=["grant_ops"], quota_total=1),
        lambda: prepare_sft(sealed_run, sealed_ds, allowed_domains=["grant_ops"]),
        lambda: build_contrastive_dpo_pairs(sealed_run, sealed_run, sealed_ds, out_path=tmp_path / "bad.jsonl", allowed_domains=["grant_ops"]),
        lambda: publish_dataset(tmp_path / "bad_sft", purpose="train_sft", taskset_dir=out_t, train_run=sealed_run),
        lambda: train_grpo.load_training_bundles([out_b]),
        lambda: train_grpo.load_prior_rollouts(sealed_run_dir),
        lambda: train_grpo.encode_grpo_run_bundle(sealed_run_dir, MagicMock()),
        lambda: train_grpo.build_round_schedule([{"domain_id": "grant_ops", "task_id": "t-0", "split": "sealed_ood", "bucket": "normal_l1_l2"}],
                                                num_rounds=1, batch_size=1, seed=0),
        lambda: open_task_session_pool(out_t, [out_b], purpose="train", split="train"),
        lambda: open_task_session_pool(out_t, [out_b], purpose="eval", split="dev_holdout"),
        lambda: open_task_session_pool(out_t, [out_b], purpose="eval", split="all"),
        lambda: open_task_session_pool(out_t, [out_b], purpose="eval", split="sealed_ood", run_kind="teacher"),
        lambda: export_verl_prompts(out_t, [out_b], tmp_path / "verl.jsonl", split="dev_holdout"),
        lambda: _load_rsi_inputs(SimpleNamespace(bundle=[out_b], dev_tasks=out_t, train_replay_tasks=None, train_replay_episodes=None)),
        lambda: eval_local_run(tmp_path / "bad_eval", driver=MagicMock(), base_model="m", clinic=False, tasks_dir=out_t, bundles=[out_b], split="dev_holdout"),
    ):
        with pytest.raises(ValueError):
            fn()
    bad_ql = tmp_path / "bad_ql.jsonl"
    bad_ql.write_text(json.dumps({"domain_id": "grant_ops", "split": "sealed_ood", "messages": [{"role": "assistant", "content": "x"}]}) + "\n")
    with pytest.raises(ValueError):
        train_qlora.iter_train_rows(bad_ql, 1024, expected_format="sft")

    # Gate 3 negative: mixed clinic_ops_frozen sealed_run rejected against generic sealed_ood TaskDataset
    clinic_meta_run = tmp_path / "clinic_sealed_run"
    fake_clinic_run = RunMeta(
        "eval", "m", "d", 4, "sealed_ood", "clinic_ops_frozen", "e" * 64,
        {"clinic_ops": RunEnvironment("a" * 64, "b" * 64, "sealed_ood_eval")},
    )
    ep0 = sealed_run.trials[0] | {"domain_id": "clinic_ops"}
    write_run_bundle(clinic_meta_run, fake_clinic_run, [ep0])
    with pytest.raises(ValueError, match="taskset mismatch"):
        publish_dataset(tmp_path / "bad_pub_mix", purpose="eval_benchmark", taskset_dir=out_t, sealed_run=clinic_meta_run)

    # Verified run_task_dataset works when split="sealed_ood" and RunBundle seals cleanly
    rt_dir = tmp_path / "rt_sealed"
    loaded_rt = run_task_dataset(out_t, {"grant_ops": sealed_loaded}, lambda: ScriptedDriver((), max_turns=1), rt_dir, split="sealed_ood")
    assert loaded_rt.meta.split == "sealed_ood"

    # seed_override_path rejection in seal_ood_benchmark
    (bundle / "seed" / "alt.db").write_bytes((bundle / "seed" / "seed.db").read_bytes())
    from foundry_v2.env_gen.loader import write_env_manifest

    write_env_manifest(bundle)
    re_loaded = load_env_package(bundle)
    override_ts = tmp_path / "override_ts"
    override_bps = [replace(_sample_blueprints(re_loaded)[0], seed_override_path="seed/alt.db")]
    write_task_dataset(override_ts, override_bps, environments={"grant_ops": env_ref_from_loaded(re_loaded)}, sampler_name="t")
    with pytest.raises(ValueError, match="seed_override_path"):
        seal_ood_benchmark(bundle, override_ts, tmp_path / "ov_b", tmp_path / "ov_t")

    # Symlink rejection in archive.jsonl
    sym_arch = tmp_path / "sym_arch.jsonl"
    sym_arch.symlink_to(archive)
    with pytest.raises(ValueError, match="symlink"):
        load_spec_archive(sym_arch)


def test_m7_m6_audit_followups_discovery_loader_compiler_and_explore(tmp_path: Path) -> None:
    # 1. loader.py:378 non-PK/FK preference + PK-only zero IndexError
    base_spec = _grant_spec()
    fk_nk_entity = replace(base_spec.entities[1], natural_keys=("grantee_member_id", "memo_path", "tier"))
    search_tool = ToolContract("search_grants", "Search", {"type": "object", "properties": {"q": {"type": "string"}}, "required": []}, {"type": "object"}, False)
    caps = infer_capabilities(replace(base_spec, entities=(base_spec.entities[0], fk_nk_entity), tools=(*base_spec.tools, search_tool)))
    assert caps.search_for_table("grants") == EntitySearchCapability("grants", "search_grants", "q", "memo_path", ("tier",))
    pk_only = replace(base_spec.entities[0], natural_keys=("member_id",))
    no_nk_grant = replace(base_spec.entities[1], natural_keys=())
    assert infer_capabilities(replace(base_spec, entities=(pk_only, no_nk_grant))).entity_searches == ()

    # 2. discovery.py:263 label_column in id_cols guard (using isolated seed clone)
    bdir = _materialize_grant_bundle(tmp_path / "fk_lbl", tmp_path / "w_fk")
    loaded = load_env_package(bdir)
    rekey_db = tmp_path / "rekey_test.db"
    rekey_db.write_bytes(loaded.seed_db.read_bytes())
    loaded_fk_cap = replace(
        loaded.with_seed(rekey_db, loaded.seed_workspace),
        capabilities=EnvCapabilities(entity_searches=(EntitySearchCapability("grants", "get_grant", "grant_id", "approver_id", ("status",)),)),
    )
    assert _rekey(loaded_fk_cap, reverse=False) is None
    with closing(sqlite3.connect(rekey_db)) as db:
        assert all(str(r[0]).startswith("_foundry_rekeyed_") for r in db.execute("SELECT approver_id FROM grants WHERE approver_id IS NOT NULL"))

    # 3. compiler.py:384-388 stale cleanup (use dedicated bundle copy since pre-stage3 heal clears seed/ & runtime/)
    heal_b = _materialize_grant_bundle(tmp_path / "heal_b", tmp_path / "w_heal")
    (heal_b / "qualification" / "policy_index.json").write_text("{}", encoding="utf-8")
    sess = BuildSession(heal_b, FakeBackend([CodeGenResponse((heal_b / "spec_pack.json").read_text(encoding="utf-8"))]), 1, 10, None, "api")
    sess.report.update(seed_row_count=5, fk_depth=2, policy_count=3, policy_index_path="x", attribute_sensitive=False)
    _heal_shell_pre_stage3(sess, loaded.spec_pack, loaded.spec_pack, {"grant.md": _DOC}, "api", "boom")
    assert not (heal_b / "qualification" / "policy_index.json").exists()
    assert sess.report["seed_row_count"] is None and sess.report["policy_count"] == 0 and "attribute_sensitive" not in sess.report

    # 4. explore.py schedule floor, semantic date-time order, multi-parent join, and pattern doc matching
    static = build_static_mechanism_graph(loaded)
    pool = ProvenanceEntityPool(loaded.spec_pack, static.tables, loaded.capabilities)
    with closing(loaded.env_factory(tmp_path / "boot.db")) as env:
        env.reset()
        for r in sqlite3.connect(loaded.seed_db).execute("SELECT * FROM members"):
            pool._ingest(CallStep("search_members", {}), {"member_id": r[0], "handle": r[1], "is_active": r[2], "tier": r[3]}, ())
        for g in sqlite3.connect(loaded.seed_db).execute("SELECT * FROM grants"):
            pool._ingest(CallStep("get_grant", {"grant_id": g[0]}), {
                "grant_id": g[0], "grantee_id": g[1], "approver_id": g[2], "amount_cents": g[3],
                "status": g[4], "created_utc": g[5], "expires_utc": g[6], "memo_path": g[7],
            }, ())
    # Future scheduled expires_utc filtered so chronology_floor <= clock_utc
    g_rec = next(r for r in pool.rows.values() if r.table == "grants")
    assert chronology_floor(pool, (g_rec,), g_rec.fields) <= 1777636800.0
    # approve_grant produces paired (pending grant, active/inactive member) ops without self-joining
    ops = list(operations(pool, next(t for t in loaded.spec_pack.tools if t.name == "approve_grant"), 0))
    assert any(len(op.targets) == 2 and {r.table for r in op.targets} == {"grants", "members"} for op in ops)
    # Semantic date-time fallback orders start < end even when end comes alphabetically before start
    dt_tool = ToolContract("sched", "Sched", {"type": "object", "properties": {"end_utc": {"type": "string", "format": "date-time"}, "start_utc": {"type": "string", "format": "date-time"}}, "required": ["end_utc", "start_utc"]}, {"type": "object"}, True, (), ("grants",))
    dt_op = next(operations(pool, dt_tool, 0))
    assert str(dt_op.call.arguments["start_utc"]) < str(dt_op.call.arguments["end_utc"])
    # Hybrid SQL+workspace write tool must NOT clobber ws_arg with SQLite grant_id
    for m_idx in range(6):
        pool._ingest(CallStep("list_memos", {}), {"path": f"memos/m_{m_idx:02}.md", "content": "Date: 2026-04-02T00:00:00Z"}, ())
    hyb_props = {"grant_id": {"type": "string"}, "path": {"type": "string"}, "content": {"type": "string"}}
    hyb_no_pat = ToolContract("approve_with_memo", "Hybrid", {"type": "object", "properties": hyb_props, "required": ["grant_id", "path", "content"]}, {"type": "object"}, True, (), ("grants",), ("memos/",))
    hyb_pat = ToolContract("approve_with_memo_pat", "HybridPat", {"type": "object", "properties": {**hyb_props, "path": {"type": "string", "pattern": r"^memos/.*\.md$"}}, "required": ["grant_id", "path", "content"]}, {"type": "object"}, True, (), ("grants",), ("memos/",))
    for hyb in (hyb_no_pat, hyb_pat):
        hyb_ops = list(operations(pool, hyb, 0))
        assert hyb_ops and all(str(op.call.arguments["path"]).startswith("memos/") and str(op.call.arguments["path"]) != str(op.call.arguments["grant_id"]) for op in hyb_ops)
    # Countdown boundary check on BoundaryCandidateSource for release_grant (hours_until_expiry >= 1)
    src = BoundaryCandidateSource(pool, (loaded.verify_bundle(), "0" * 64, ""))
    fams = [f for f in src.generate(SynthesisRequest(), make_public_env_factory(loaded, InvocationBudget()), __import__("random").Random(0))
            if f.members[0].metadata.get("edge_direction") == "upper" and f.members[0].turn_groups[-1].calls[-1].tool_name == "release_grant"]
    assert fams and fams[0].members[0].expected_status in ("completed", "refused")

    # 5. Subprocess CLI smoke: spec-audit check + slice + niche + seal-ood
    ts_cli = tmp_path / "ts_cli"
    write_task_dataset(ts_cli, _sample_blueprints(loaded), environments={"grant_ops": env_ref_from_loaded(loaded)}, sampler_name="t")
    (bdir / "qualification" / "report.json").write_text(json.dumps({"qualified": True, "bundle_digest": loaded.verify_bundle()}) + "\n")
    arch_cli = tmp_path / "arch_cli.jsonl"
    chk = subprocess.run([sys.executable, "-m", "foundry_v2.cli", "spec-audit", "check", "--bundle", str(bdir), "--taskset", str(ts_cli), "--archive", str(arch_cli), "--record"], capture_output=True, text=True)
    assert chk.returncode == 0 and json.loads(chk.stdout)["passed"] is True
    nch = subprocess.run([sys.executable, "-m", "foundry_v2.cli", "spec-audit", "niche", "--archive", str(arch_cli), "--seed", "1"], capture_output=True, text=True)
    assert nch.returncode == 0 and "grant_ops" in json.loads(nch.stdout)["exclude_domains"]
    cli_b, cli_t = tmp_path / "cli_sealed_b", tmp_path / "cli_sealed_t"
    sealed_proc = subprocess.run([sys.executable, "-m", "foundry_v2.cli", "seal-ood", "--bundle", str(bdir), "--taskset", str(ts_cli), "--out-bundle", str(cli_b), "--out-taskset", str(cli_t)], capture_output=True, text=True)
    assert sealed_proc.returncode == 0 and json.loads(sealed_proc.stdout)["split"] == "sealed_ood"
