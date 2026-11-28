"""Tests for core runtime, SpecPack validation, SQLite snapshots, and collateral diff."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from benchmarks.clinic_ops.service import PRIMARY_KEYS, build_clinic_spec_pack, seed_clinic_db

from foundry_v2.snapshot import SnapshotError, WriteRule, backup_sqlite, check_collateral, diff_sqlite
from foundry_v2.spec_pack import SpecPack, SpecPackError, load_spec_pack, save_spec_pack


def test_spec_pack_roundtrip_and_cross_reference_validation(tmp_path: Path) -> None:
    pack = build_clinic_spec_pack()
    out = tmp_path / "spec_pack.json"
    save_spec_pack(pack, out)
    reloaded = load_spec_pack(out)
    assert reloaded == pack
    assert reloaded.digest == pack.digest
    assert "POL-CLN-02" in reloaded.policy_text()

    with pytest.raises(SpecPackError):
        SpecPack(
            schema_version="bad/0",
            domain_id="x",
            version="1",
            summary="s",
            clock_utc="2026-06-15T10:00:00Z",
            units={},
            entities=pack.entities,
            policies=pack.policies,
            tools=pack.tools,
        )


def test_sqlite_backup_and_composite_pk_collateral_guard(tmp_path: Path) -> None:
    seed = tmp_path / "seed.db"
    work = tmp_path / "work.db"
    seed_clinic_db(seed)
    backup_sqlite(seed, work)

    # Modify a composite-PK table (patient_allergies) and a single-PK table (slots)
    conn = sqlite3.connect(work)
    conn.execute("UPDATE slots SET status='booked' WHERE slot_id='SL-001'")
    conn.execute(
        "UPDATE patient_allergies SET severity='critical' WHERE patient_id='PAT-101' AND allergen='latex'"
    )
    conn.commit()
    conn.close()

    changes = diff_sqlite(seed, work, PRIMARY_KEYS)
    assert len(changes) == 2

    # Allow only slots.status on SL-001 -> must catch composite-PK collateral mutation!
    ok, violations = check_collateral(
        changes,
        (WriteRule("slots", frozenset({"update"}), frozenset({"status"}), frozenset({("SL-001",)})),),
    )
    assert not ok
    assert any("patient_allergies" in v and "latex" in v for v in violations)

    # Allow both exact rules -> passes cleanly
    ok2, violations2 = check_collateral(
        changes,
        (
            WriteRule("slots", frozenset({"update"}), frozenset({"status"}), frozenset({("SL-001",)})),
            WriteRule(
                "patient_allergies",
                frozenset({"update"}),
                frozenset({"severity"}),
                frozenset({("PAT-101", "latex")}),
            ),
        ),
    )
    assert ok2 and not violations2


def test_diff_rejects_missing_primary_key_table(tmp_path: Path) -> None:
    seed = tmp_path / "seed.db"
    seed_clinic_db(seed)
    with pytest.raises(SnapshotError):
        diff_sqlite(seed, seed, {"patients": ("patient_id",)})
