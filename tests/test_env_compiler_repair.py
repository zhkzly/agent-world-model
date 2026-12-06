"""Offline compiler integration, scoped repairs and independent flow replay."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from foundry_v2.env_gen import CodeGenResponse, FakeBackend, compile_environment, load_env_package
from foundry_v2.env_gen.qualify import TEST_FILE, FrozenTestError, QualificationError, qualify_stage3
from foundry_v2.proxy import FaultProxy, FaultRule
from foundry_v2.snapshot import backup_sqlite, diff_sqlite
from test_env_ingest_and_qualify import DOC, SCHEMA, SEEDER, SERVICE, example_pack

FLOWS = """from contextlib import closing

import pytest

from foundry_v2.env_gen.qualify import BusinessFlow
from foundry_v2.snapshot import open_readonly_sqlite

def fixture_slot(flow, available):
    with closing(open_readonly_sqlite(flow.seed_db)) as conn:
        row = conn.execute("SELECT slot_id FROM slots WHERE free_units = ?", (available,)).fetchone()
    if row is None:
        pytest.fail(f"SEED_GAP: slots.free_units = {available}")
    return row["slot_id"]

def test_pol_wh_01_positive(tmp_path):
    with closing(BusinessFlow(tmp_path / "work.db")) as flow:
        args = {"slot_id": fixture_slot(flow, 10), "hold_id": "new-acceptance-hold"}
        result = flow.invoke("reserve", args)
        assert result["ok"], result
        assert flow.invoke("get_hold", {"hold_id": args["hold_id"]})["data"]["status"] == "active"
        assert flow.invoke("release", {"hold_id": args["hold_id"]})["ok"]
        assert flow.invoke("get_hold", {"hold_id": args["hold_id"]})["data"]["status"] == "released"

def test_pol_wh_01_negative(tmp_path):
    with closing(BusinessFlow(tmp_path / "work.db")) as flow:
        args = {"slot_id": fixture_slot(flow, 9), "hold_id": "denied-acceptance-hold"}
        result = flow.invoke("reserve", args)
        assert result["error"]["code"] == "warehouse.unavailable"

def test_paired_drop(tmp_path):
    with closing(BusinessFlow(tmp_path / "work.db")) as flow:
        args = {"slot_id": fixture_slot(flow, 15), "hold_id": "paired-acceptance-hold"}
        flow.assert_paired_drop("reserve", args, "get_hold", {"hold_id": args["hold_id"]})
        assert flow.invoke("reserve", args)["ok"]
        flow.assert_paired_drop("release", {"hold_id": args["hold_id"]}, "get_hold", {"hold_id": args["hold_id"]})
"""
STRICT_SERVICE = SERVICE.replace("row[0] < 10", "row[0] <= 10")
STAGE2_BUG = STRICT_SERVICE + "\nfrom datetime import datetime\n\ndef real_time():\n    return datetime.now()\n"
OUT_OF_SCOPE = SERVICE.replace(
    'return success_observation({"hold_id": hold_id, "status": "active"})',
    '''conn.execute("UPDATE slots SET free_units=0 WHERE slot_id=?", (slot_id,))
                return success_observation({"hold_id": hold_id, "status": "active"})''',
)


def _documents(tmp_path: Path) -> list[Path]:
    doc = tmp_path / "warehouse.md"
    doc.write_text(DOC)
    return [doc]


class ObservingBackend(FakeBackend):
    def __init__(self, bundle: Path, *, tamper: bool = False) -> None:
        self.bundle, self.tamper, self.frozen_at_repair = bundle, tamper, b""
        seed_files = CodeGenResponse(json.dumps({"seed/schema.sql": SCHEMA, "seed/seeder.py": SEEDER}), 17, 38, 0.125, "fake")
        super().__init__([example_pack().to_dict(), seed_files, SERVICE, STAGE2_BUG, STRICT_SERVICE, FLOWS, SERVICE])

    def complete_code(self, system: str, user: str) -> CodeGenResponse:
        if system.startswith("stage3: repair"):
            path = self.bundle / TEST_FILE
            self.frozen_at_repair = path.read_bytes()
            if self.tamper:
                path.write_bytes(self.frozen_at_repair + b"\n# attempted tamper\n")
        return super().complete_code(system, user)


def test_full_compiler_repairs_with_frozen_blind_tests_and_overlay(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    backend = ObservingBackend(bundle)
    report = compile_environment(_documents(tmp_path), bundle, backend, parent_bundle_digest="parent-generation")
    assert report["qualified"], report
    assert report == json.loads((bundle / "qualification" / "report.json").read_text())
    assert len((bundle / "qualification" / "report.json").read_text().splitlines()) < 200
    assert report["parent_bundle_digest"] == "parent-generation"
    assert len(report["bundle_digest"]) == 64
    assert not report["one_shot_passed"] and report["repair_rounds"] == 2
    assert report["tokens"] == {"prompt": 17, "completion": 38, "total": 55}
    assert report["latency_s"] == 0.125
    assert (report["tool_count"], report["table_count"], report["seed_row_count"], report["fk_depth"]) == (3, 3, 67, 2)
    assert report["policy_count"] == 1 and report["policy_index_path"] == "qualification/policy_index.json"
    assert json.loads((bundle / "qualification" / "policy_index.json").read_text()) == {
        "POL-WH-01": {"tools": ["reserve"], "tables": ["holds"]},
    }
    assert report["write_readback_ready_tools"] == ["release", "reserve"]
    stages = report["stage_results"]
    assert stages["stage1"]["attempts"] == 1
    assert stages["stage2"]["attempts"] == stages["stage3"]["attempts"] == 2
    assert "datetime.now" in stages["stage2"]["errors"][0]
    assert "test_pol_wh_01_positive" in stages["stage3"]["errors"][0]
    assert (bundle / "runtime" / "service.py").read_text() == SERVICE
    assert (bundle / "seed" / "seeder.py").read_text() == SEEDER
    frozen = (bundle / TEST_FILE).read_bytes()
    assert frozen == backend.frozen_at_repair == FLOWS.encode()
    assert hashlib.sha256(frozen).hexdigest() == stages["stage3"]["test_sha256"]
    (blind,) = [user for _, system, user in backend.calls if system.startswith("Stage 3: Write")]
    assert all(name in blind for name in ("spec_pack.json", "seed/schema.sql", "seed.db summary", '"min_max"'))
    assert all(leak not in blind for leak in ("service.py", "SERVICE_SOURCE_SENTINEL", "def build_environment", "seeder.py"))
    (_, _, repair) = backend.calls[-1]
    assert "runtime/service.py" in repair and "seed/schema.sql" in repair and "warehouse.unavailable" in repair

    loaded = load_env_package(bundle)
    overlay = tmp_path / "overlay.db"
    backup_sqlite(loaded.seed_db, overlay)
    with closing(sqlite3.connect(overlay)) as conn, conn:
        conn.execute("INSERT INTO holds VALUES ('overlay-hold', 'slot-1', 'active')")
    for mode, expected_status, delta in (("pre_commit_drop", "active", ()), ("post_commit_drop", "released", ("holds",))):
        work = tmp_path / f"{mode}.db"
        rule = FaultRule("release", 1, mode, loaded.timeout_code, loaded.timeout_message)
        with closing(FaultProxy(loaded.env_factory(work, seed_override=overlay),
                                write_tools=loaded.write_tools, rules=(rule,))) as proxy:
            proxy.reset()
            failed = proxy.invoke("release", {"hold_id": "overlay-hold"})
            assert failed["error"] == {"code": "warehouse.rpc_timeout", "message": "Warehouse outcome unknown"}
            status = proxy.invoke("get_hold", {"hold_id": "overlay-hold"})
            assert status["data"]["status"] == expected_status
        assert tuple(c.table for c in diff_sqlite(overlay, work, loaded.primary_keys)) == delta
    with closing(loaded.env_factory(tmp_path / "base.db")) as env:
        env.reset()
        assert not env.invoke("get_hold", {"hold_id": "overlay-hold"})["ok"]


def test_stage3_rejects_test_hash_tamper_before_running_pytest(tmp_path: Path) -> None:
    test = tmp_path / TEST_FILE
    test.parent.mkdir(parents=True, exist_ok=True)
    test.write_text("raise RuntimeError('should never execute')\n")
    with pytest.raises(FrozenTestError, match="SHA-256 differs"):
        qualify_stage3(tmp_path, example_pack(), hashlib.sha256(FLOWS.encode()).hexdigest())


def test_stage3_repair_cannot_overwrite_frozen_tests(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    backend = ObservingBackend(bundle, tamper=True)
    with pytest.raises(FrozenTestError, match="SHA-256 differs"):
        compile_environment(_documents(tmp_path), bundle, backend)
    report = json.loads((bundle / "qualification" / "report.json").read_text())
    assert not report["qualified"]
    assert (bundle / "runtime" / "service.py").read_text() == STRICT_SERVICE


def test_stage3_independent_replay_rejects_undeclared_table_writes(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    backend = FakeBackend([example_pack().to_dict(), {"seed/schema.sql": SCHEMA, "seed/seeder.py": SEEDER}, SERVICE, SERVICE, FLOWS])
    report = compile_environment(_documents(tmp_path), bundle, backend, max_repair_rounds=0)
    assert report["qualified"], report
    # Replay still catches a collateral write when pytest-side invocation has been replaced
    # by a dummy that only declares successful calls and emits otherwise valid witnesses.
    boot = FLOWS.replace("def fixture_slot", """from unittest.mock import patch
from foundry_v2.env_gen.qualify import BusinessFlow as OriginalFlow

def record_only(self, name, args):
    self._calls.append((name, args))
    if name in ("reserve", "release"):
        self._record()
    if args["hold_id"].startswith("denied"):
        return {"error": {"code": "warehouse.unavailable"}}
    return {"ok": True, "data": {"status": "released" if any(n == "release" for n, _ in self._calls) else "active"}}

patch.object(OriginalFlow, "invoke", record_only).start()

def fixture_slot""")
    boot = boot.replace('flow.assert_paired_drop("reserve", args, "get_hold", {"hold_id": args["hold_id"]})',
                        'flow._record(pair=["reserve", args, "get_hold", {"hold_id": args["hold_id"]}])')
    boot = boot.replace('flow.assert_paired_drop("release", {"hold_id": args["hold_id"]}, "get_hold", {"hold_id": args["hold_id"]})',
                        'flow._record(pair=["release", {"hold_id": args["hold_id"]}, "get_hold", {"hold_id": args["hold_id"]}])')
    (bundle / TEST_FILE).write_text(boot)
    (bundle / "runtime" / "service.py").write_text(OUT_OF_SCOPE)
    with pytest.raises(QualificationError, match="mutated tables outside declared scope: \\['slots'\\]"):
        qualify_stage3(bundle, example_pack(), hashlib.sha256(boot.encode()).hexdigest())


def test_seed_gap_allows_one_additive_supplement_with_same_tests(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    frozen = FLOWS.replace("fixture_slot(flow, 10)", "fixture_slot(flow, 70)")
    seed_extra = SEEDER + '''        conn.execute("INSERT INTO slots VALUES ('slot-gap', 'site-0', 70)")
'''
    backend = FakeBackend([
        example_pack().to_dict(), {"seed/schema.sql": SCHEMA, "seed/seeder.py": SEEDER}, SERVICE, SERVICE, frozen, seed_extra,
    ])
    report = compile_environment(_documents(tmp_path), bundle, backend)
    assert report["qualified"], report
    assert report["repair_rounds"] == 1 and report["seed_row_count"] == 68
    stage3 = report["stage_results"]["stage3"]
    assert stage3["seed_supplement_used"] and stage3["attempts"] == 2
    assert "SEED_GAP: slots.free_units = 70" in stage3["errors"][0]
    assert (bundle / TEST_FILE).read_text() == frozen
    assert (bundle / "runtime" / "service.py").read_text() == SERVICE
    assert stage3["test_sha256"] == hashlib.sha256(frozen.encode()).hexdigest()


def test_stage3_rejects_dirty_write_on_business_rejection(tmp_path: Path) -> None:
    dirty_reject = SERVICE.replace(
        'return failure_observation("warehouse.unavailable", "Insufficient free units")',
        '''conn.execute("INSERT INTO holds VALUES (?, ?, 'active')", (hold_id, slot_id))
                conn.commit()
                return failure_observation("warehouse.unavailable", "Insufficient free units")''',
    )
    assert dirty_reject != SERVICE
    bundle = tmp_path / "bundle"
    backend = FakeBackend([example_pack().to_dict(), {"seed/schema.sql": SCHEMA, "seed/seeder.py": SEEDER}, dirty_reject, dirty_reject, FLOWS])
    report = compile_environment(_documents(tmp_path), bundle, backend, max_repair_rounds=0)
    assert not report["qualified"]
    assert "mutated tables outside declared scope: ['holds']" in report["stage_results"]["stage3"]["errors"][0]


def test_stage3_repair_rechecks_stage2_invariants(tmp_path: Path) -> None:
    broken_clock = SERVICE.replace(
        'self.clock_utc = (start or {}).get("clock_utc", SPEC.clock_utc)',
        'self.clock_utc = SPEC.clock_utc',
    )
    assert broken_clock != SERVICE
    bundle = tmp_path / "bundle"
    backend = FakeBackend([
        example_pack().to_dict(), {"seed/schema.sql": SCHEMA, "seed/seeder.py": SEEDER},
        SERVICE, STRICT_SERVICE, FLOWS, broken_clock,
    ])
    report = compile_environment(_documents(tmp_path), bundle, backend, max_repair_rounds=1)
    assert not report["qualified"]
    assert "did not set clock_utc" in report["stage_results"]["stage3"]["errors"][-1]
