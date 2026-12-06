"""Compatibility checks for the Foundry V3 workspace and bundle contracts."""

import hashlib
import json
import os
import py_compile
import sys
from contextlib import closing
from pathlib import Path

import pytest

from foundry_v2 import snapshot
from foundry_v2.env_gen import loader
from foundry_v2.env_gen.qualify import qualify_stage1
from foundry_v2.runner import chat_tools
from foundry_v2.spec_pack import parse_spec_pack
from foundry_v2.types import ToolSpec
from test_env_ingest_and_qualify import SERVICE, example_pack, seed_sources


def test_clinic_spec_pack_digest_is_frozen() -> None:
    clinic = Path(__file__).resolve().parents[1] / "benchmarks" / "clinic_ops"
    raw = json.loads((clinic / "spec_pack.json").read_bytes())
    digest = json.loads((clinic / "FREEZE.json").read_bytes())["spec_pack_digest"]
    pack = parse_spec_pack(raw)

    assert pack.to_dict() == raw
    round_trip = parse_spec_pack(json.loads(json.dumps(pack.to_dict())))
    assert round_trip.digest == pack.digest == digest


def test_v3_spec_pack_fields_round_trip() -> None:
    raw = example_pack().to_dict()
    raw["entities"][1]["natural_keys"] = ["site_id", "free_units"]
    raw["entities"][2]["natural_keys"] = []
    raw["tools"][0]["mutates_workspace_paths"] = []
    raw["tools"][1]["mutates_workspace_paths"] = ["returns/", "inbox/processed.json"]

    pack = parse_spec_pack(raw)
    assert pack.entities[1].natural_keys == ("site_id", "free_units")
    assert pack.entities[2].natural_keys == ()
    assert pack.tools[0].mutates_workspace_paths == ()
    assert pack.tools[1].mutates_workspace_paths == ("returns/", "inbox/processed.json")
    encoded = pack.to_dict()
    assert encoded["entities"][1]["natural_keys"] == ["site_id", "free_units"]
    assert "natural_keys" not in encoded["entities"][2]
    assert encoded["tools"][1]["mutates_workspace_paths"] == ["returns/", "inbox/processed.json"]
    assert "mutates_workspace_paths" not in encoded["tools"][0]
    assert parse_spec_pack(json.loads(json.dumps(encoded))) == pack


def test_workspace_backup_diff_and_collateral(tmp_path: Path) -> None:
    work, backup, missing = (tmp_path / name for name in ("work", "backup", "missing"))
    (work / "returns").mkdir(parents=True)
    (work / "returns_archive").mkdir()
    old_note, new_note, closed_note = b"inspect\r\n", "résolu\n".encode(), b"closed\n"
    note = work / "returns/inspection.md"
    closed = work / "returns_archive/closed.md"
    note.write_bytes(old_note)
    closed.write_bytes(closed_note)
    (work / "returns/unchanged.md").write_text("unchanged", encoding="utf-8")
    snapshot.backup_workspace(work, backup)
    assert snapshot.diff_workspace(backup, work) == ()

    note.write_bytes(new_note)
    (work / "returns/resolution.md").write_bytes(b"")
    closed.unlink()

    def sha(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    changes = snapshot.diff_workspace(backup, work)
    assert changes == (
        snapshot.WorkspaceChange("returns/inspection.md", "update", sha(old_note), sha(new_note),
                                 old_note.decode(), new_note.decode()),
        snapshot.WorkspaceChange("returns/resolution.md", "insert", None, sha(b""), None, ""),
        snapshot.WorkspaceChange("returns_archive/closed.md", "delete", sha(closed_note), None, "closed\n", None),
    )
    allowed = snapshot.WorkspaceRule("returns/", frozenset({"insert", "update", "delete"}))
    assert snapshot.check_workspace_collateral(changes, [allowed]) == (
        False, ("unauthorized delete on returns_archive/closed.md",),
    )
    archive = snapshot.WorkspaceRule("returns_archive/closed.md", frozenset({"delete"}))
    assert snapshot.check_workspace_collateral(changes, [allowed, archive]) == (True, ())
    inserts_only = snapshot.WorkspaceRule("returns/", frozenset({"insert"}))
    assert snapshot.check_workspace_collateral(changes, [inserts_only, archive]) == (
        False, ("unauthorized update on returns/inspection.md",),
    )

    assert {change.op for change in snapshot.diff_workspace(missing, work)} == {"insert"}
    assert {change.op for change in snapshot.diff_workspace(work, missing)} == {"delete"}
    empty = tmp_path / "empty"
    snapshot.backup_workspace(missing, empty)
    assert empty.is_dir() and snapshot.diff_workspace(missing, empty) == ()


@pytest.mark.parametrize("path", ["../inbox/message.json", "/inbox/message.json"])
def test_workspace_collateral_rejects_traversal(path: str) -> None:
    with pytest.raises(snapshot.SnapshotError, match="workspace path"):
        snapshot.check_workspace_collateral([], [snapshot.WorkspaceRule(path, frozenset({"insert"}))])
    with pytest.raises(snapshot.SnapshotError, match="workspace path"):
        snapshot.check_workspace_collateral([snapshot.WorkspaceChange(path, "insert", None, "hash", None, "")], [])


def test_workspace_snapshot_rejects_symlinks(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "message.json"
    outside.write_text("{}", encoding="utf-8")
    (workspace / "message.json").symlink_to(outside)
    backup = tmp_path / "backup"
    with pytest.raises(snapshot.SnapshotError, match="message.json"):
        snapshot.backup_workspace(workspace, backup)
    assert not backup.exists()
    with pytest.raises(snapshot.SnapshotError, match="message.json"):
        snapshot.diff_workspace(backup, workspace)


def test_generated_bundle_loads_fresh_relative_imports(tmp_path: Path) -> None:
    qualify_stage1(tmp_path, seed_sources(tmp_path))
    service = SERVICE.replace("SPEC = ", "from .tools_read import hold_status\n\nSPEC = ", 1).replace(
        "def close(self):", "def close(self: Warehouse):",
    )
    rt = tmp_path / "runtime"
    rt.mkdir(parents=True, exist_ok=True)
    (rt / "service.py").write_text(service.replace('"status": row[0]', '"status": hold_status(row[0])'))
    sibling = rt / "tools_read.py"
    source = 'def hold_status(status):\n    return status + "-old"\n'
    sibling.write_text(source)
    py_compile.compile(str(sibling), doraise=True)
    before = sibling.stat()
    loader.write_env_toml(tmp_path, seed_sources(tmp_path))
    loader.write_env_manifest(tmp_path)

    first = loader.load_env_package(tmp_path)
    assert first.seed_workspace is None
    work = tmp_path / "first.db"
    assert loader.episode_workspace(work) == tmp_path / "first.workspace"
    with closing(first.env_factory(work)) as env:
        package, _, entry = type(env).__module__.rpartition(".")
        assert package.startswith("_foundry_generated_") and entry == "service"
        assert sys.modules[package].__path__ == [str(rt)]
        assert sys.modules[type(env).__module__].__package__ == package
        env.reset()
        assert env.invoke("get_hold", {"hold_id": "hold-0"})["data"]["status"] == "active-old"

    sibling.write_text(source.replace("-old", "-new"))
    os.utime(sibling, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert sibling.stat().st_size == before.st_size
    seed_workspace = tmp_path / "seed" / "seed_workspace"
    seed_workspace.mkdir()
    loader.write_env_toml(tmp_path, first.spec_pack, seed_workspace=True)
    loader.write_env_manifest(tmp_path)
    second = loader.load_env_package(tmp_path)
    assert second.seed_workspace == seed_workspace
    with closing(second.env_factory(tmp_path / "second.db")) as env:
        assert type(env).__module__ != f"{package}.service"
        env.reset()
        assert env.invoke("get_hold", {"hold_id": "hold-0"})["data"]["status"] == "active-new"

    py_compile.compile(str(sibling), cfile=str(sibling.with_suffix(".pyc")), doraise=True)
    sibling.unlink()
    loader.write_env_manifest(tmp_path)
    with pytest.raises(ModuleNotFoundError, match="tools_read"):
        loader.load_env_package(tmp_path)


def test_chat_tools_strips_examples_recursively() -> None:
    contract = example_pack().tools[0]
    tool: ToolSpec = {
        "name": contract.name,
        "description": contract.description,
        "input_schema": {
            **contract.input_schema,
            "properties": {"hold_id": {"anyOf": [{"type": "string", "examples": ["hold-1"]}]}},
        },
        "output_schema": contract.output_schema,
    }
    original = json.dumps(tool["input_schema"])
    assert chat_tools([tool]) == [{
        "type": "function",
        "function": {
            "name": tool["name"],
            "description": tool["description"],
            "parameters": {
                "type": "object", "properties": {"hold_id": {"anyOf": [{"type": "string"}]}},
                "required": ["hold_id"], "additionalProperties": False,
            },
        },
    }]
    assert json.dumps(tool["input_schema"]) == original
