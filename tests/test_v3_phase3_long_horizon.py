"""Offline checks for evidence-first task discovery."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from dataclasses import asdict, replace
from itertools import count
from pathlib import Path

import pytest
from scripts.audit_tasks import automated_audit, blind_case, brief_system_prompt, read_blueprint
from scripts.synthesize_tasks import _json_default
from scripts.synthesize_v3_tasks import natural_attribute_uniqueness_ok, prune_witness

from foundry_v2.env_gen.loader import LoadedEnvironment, episode_workspace
from foundry_v2.episodes import EpisodeRecord, PolicySpec, PolicyTurn, TurnCall
from foundry_v2.runner import DriverDecision, ScriptedDriver, run_episode
from foundry_v2.snapshot import WorkspaceRule, backup_workspace, open_readonly_sqlite
from foundry_v2.spec_pack import ToolContract
from foundry_v2.task_gen.blueprint import OutcomeSpec, ScenarioCall, WorkspaceMatch, compile_blueprint
from foundry_v2.task_gen.screen import leaked_internal_ids, missing_provenance, mutation_checks, screen_task
from foundry_v2.types import failure_observation, success_observation
from foundry_v2.verifier import VerifierDefectError, parse_neutral_output, verify_reopened_episode
from test_task_blueprint_and_mutations import ARGS, FIND, answer, blueprint, call, make_bundle

DOC = {"path": "review/record.md", "body": "Inspection confirmed."}
DENIED = {"hold_id": "hold-2"}


def test_optional_outcomes_preserve_v2_output_and_validate_v3_output() -> None:
    original = {"status": "completed", "entity_id": "record-1", "policy_id": None, "summary": "Processed."}
    completed = {"status": "completed", "entity_id": "component-1", "policy_id": None}
    refused = {"item_key": "second", "status": "refused", "entity_id": None, "policy_id": "POL-01"}
    for payload in (original, original | {"outcomes": [completed, refused], "summary_facts": {"attempted": 2}}):
        assert parse_neutral_output(json.dumps(payload))[0] == payload
    for outcomes in ({}, [{"status": "completed"}], [refused | {"status": "unknown"}], [completed | {"extra": True}]):
        assert parse_neutral_output(json.dumps(original | {"outcomes": outcomes}))[0] is None


def _object_schema(*keys: str) -> dict:
    return {"type": "object", "properties": dict.fromkeys(keys, {"type": "string"}),
            "required": list(keys), "additionalProperties": False}


def _tool(t: ToolContract) -> dict:
    return {name: getattr(t, name) for name in ("name", "description", "input_schema", "output_schema")}


def _workspace_bundle(path: Path) -> LoadedEnvironment:
    base = make_bundle(path)
    writer = ToolContract("write_note", "Write a reviewed record", _object_schema("path", "body"),
                          _object_schema("path"), True, mutates_workspace_paths=("review/",))
    seed_ws = path / "seed_workspace"
    (seed_ws / "review").mkdir(parents=True)
    (seed_ws / DOC["path"]).write_text("Pending review.", encoding="utf-8")
    pack = replace(base.spec_pack, tools=(*base.spec_pack.tools, writer))

    def build(db, seed_override=None):
        inner = base.env_factory(db, seed_override)
        root = episode_workspace(db)

        class WorkspaceEnvironment:
            def reset(self, start=None):
                shutil.rmtree(root, ignore_errors=True)
                backup_workspace(seed_ws, root)
                return inner.reset(start)

            def tools(self):
                return (*inner.tools(), _tool(writer))

            def invoke(self, name, args):
                if name != writer.name:
                    return inner.invoke(name, args)
                (root / args["path"]).write_text(args["body"], encoding="utf-8")
                return success_observation({"path": args["path"]})

            def close(self):
                inner.close()

        return WorkspaceEnvironment()

    return replace(base, spec_pack=pack, write_tools=base.write_tools | {writer.name}, seed_workspace=seed_ws, env_factory=build)


def _workspace_blueprint(loaded, mode="normal_write"):
    base = blueprint(loaded, mode=mode)
    # The fault writer is deliberately not first in the declared set.
    process = replace(base.process_spec, write_tools=("write_note", "reserve"),
                      expected_write_counts={"reserve": 1, "write_note": 1},
                      fault_write_tool="reserve" if base.fault_rules else None,
                      allow_partial_order=bool(base.fault_rules),
                      absent_match_keys={"get_hold": FIND} if base.fault_rules else {})
    pattern = (*base.read_write_pattern, "write:write_note")
    return replace(base, process_spec=process, tool_subgraph=(*base.tool_subgraph, "write_note"),
                   read_write_pattern=pattern, signature_4d=(frozenset(process.write_tools), pattern, *base.signature_4d[2:]),
                   allowed_workspace_writes=(WorkspaceRule(DOC["path"], frozenset({"update"})),),
                   workspace_assertions=(WorkspaceMatch(DOC["path"], contains=(DOC["body"],)),))


def _run(bp, loaded, tmp, steps, *, system_prompt=None):
    final = tmp / "final.db"
    task = compile_blueprint(bp, loaded)
    ledger = []
    episode = run_episode(env=loaded.env_factory(final), write_tools=loaded.write_tools, task=task,
                          driver=ScriptedDriver(steps), seed_db=loaded.seed_db, final_db=final,
                          primary_keys=loaded.primary_keys, policy_doc=loaded.spec_pack.policy_text(), ledger_sink=ledger,
                          seed_workspace=loaded.seed_workspace, final_workspace=episode_workspace(final),
                          include_outcomes=bool(bp.output_spec.expected_outcomes), system_prompt=system_prompt)
    return task, final, tuple(ledger), episode


def test_workspace_changes_are_verified_and_mutated_after_reopen(tmp_path: Path) -> None:
    loaded = _workspace_bundle(tmp_path)
    bp = _workspace_blueprint(loaded)
    steps = [call("write_note", DOC, 1), call("reserve", ARGS, 2), answer()]
    prompt = brief_system_prompt(bp, loaded)
    task, final, ledger, episode = _run(bp, loaded, tmp_path, steps, system_prompt=prompt)
    assert episode.reward == 1
    assert episode.system_prompt == prompt
    replay = automated_audit([bp], {bp.task_id: episode.to_public_view()}, {bp.domain_id: loaded})
    assert replay["passed"] == 1, replay
    root = episode_workspace(final)
    checks = mutation_checks(bp, loaded, task, loaded.seed_db, final, ledger, episode.final_text,
                             seed_workspace=loaded.seed_workspace, final_workspace=root)
    assert {k for k, v in checks.items() if k.startswith("ws.") and v} == {"ws.revert.0", "ws.corrupt.0", "ws.collateral"}
    kwargs = dict(task=task, seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                  ledger=ledger, final_text=episode.final_text, seed_workspace=loaded.seed_workspace)
    with pytest.raises(VerifierDefectError, match="missing final_workspace"):
        verify_reopened_episode(**kwargs)
    (root / "extra.md").write_text("outside scope", encoding="utf-8")
    axes = verify_reopened_episode(**kwargs, final_workspace=root)
    assert not axes.collateral_ok and axes.state_ok
    (root / DOC["path"]).unlink()
    (root / DOC["path"]).symlink_to(loaded.seed_workspace / DOC["path"])
    assert task.workspace_check is not None and not task.workspace_check(root)[0]
    assert read_blueprint(json.loads(json.dumps(asdict(bp), default=_json_default))) == bp
    assert blind_case(bp, loaded)["seed_workspace_documents"] == {DOC["path"]: "Pending review."}


@pytest.mark.parametrize("mode", ["post_commit_drop", "pre_commit_drop"])
def test_fault_recovery_targets_explicit_writer_and_keeps_downstream_write(tmp_path: Path, mode: str) -> None:
    loaded = _workspace_bundle(tmp_path)
    bp = _workspace_blueprint(loaded, mode)
    steps = [call("reserve", ARGS, 1), call("get_hold", FIND, 2)]
    if mode == "pre_commit_drop":
        steps.append(call("reserve", ARGS, 3))
    steps.extend([call("write_note", DOC, 4), answer()])
    task, final, ledger, episode = _run(bp, loaded, tmp_path, steps)
    assert episode.reward == 1, episode.axes
    checks = mutation_checks(bp, loaded, task, loaded.seed_db, final, ledger, episode.final_text,
                             seed_workspace=loaded.seed_workspace, final_workspace=episode_workspace(final))
    assert all(checks[key] for key in ("process.drop_reads", "process.wrong_key", "process.same_turn", "process.extra_write"))
    if mode == "pre_commit_drop":
        fault, read, retry, downstream = ledger
        assert not task.process_check((fault, replace(retry, turn=2), replace(read, turn=3), downstream))[0]
    assert not task.process_check(ledger[:-1])[0]


def test_mixed_result_needs_both_decisive_facts_and_item_outcomes(tmp_path: Path) -> None:
    loaded = _workspace_bundle(tmp_path)
    bp = _workspace_blueprint(loaded)
    process = replace(bp.process_spec, allow_partial_order=True, forbidden_writes=("release",),
                      read_tools=("get_hold",), required_fact_groups=(
                          {"get_hold": {"hold_id": "hold-1", "status": "active"}},
                          {"get_hold": {**DENIED, "status": "active"}},
                      ))
    completed = {"item_key": "one", "status": "completed", "entity_id": "hold-NEW", "policy_id": None}
    refused = {"item_key": "two", "status": "refused", "entity_id": "hold-2", "policy_id": "POL-WH-01"}
    bp = replace(bp, process_spec=process, tool_subgraph=(*bp.tool_subgraph, "get_hold"),
                 output_spec=replace(bp.output_spec, expected_outcomes=(
                     OutcomeSpec("completed", "hold-NEW"), OutcomeSpec(**refused))))
    output = json.loads(answer().final_text) | {"outcomes": [refused, completed]}
    steps = [call("get_hold", {"hold_id": "hold-1"}, 1), call("reserve", ARGS, 2),
             call("get_hold", DENIED, 3), call("write_note", DOC, 4), DriverDecision(final_text=json.dumps(output))]
    task, final, ledger, episode = _run(bp, loaded, tmp_path, steps)
    assert episode.reward == 1, episode.axes
    assert not task.process_check(tuple(e for e in ledger if e.arguments != DENIED))[0]
    assert task.process_check((*ledger, replace(ledger[0], tool_name="release")))[1] == "forbidden write attempted"
    with closing(open_readonly_sqlite(final)) as conn:
        assert task.output_check(output, conn)[0]
        assert not task.output_check(output | {"outcomes": [refused | {"item_key": "other"}, completed]}, conn)[0]
    checks = mutation_checks(bp, loaded, task, loaded.seed_db, final, ledger, episode.final_text,
                             seed_workspace=loaded.seed_workspace, final_workspace=episode_workspace(final))
    assert checks["output.outcomes_drop"] and checks["output.outcomes_flip"]
    assert read_blueprint(json.loads(json.dumps(asdict(bp), default=_json_default))) == bp


def test_strict_provenance_requires_seeded_ids_from_prior_observations(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    ids = {"hold-2", "x"}
    reveal = TurnCall("1", "lookup", {}, success_observation({"record": "hold-2", "code": "x"}))
    hidden_read = TurnCall("2", "read", {"unstructured": ["hold-2", "x"]}, success_observation({}))
    good_write = TurnCall("3", "write", {"record_id": "hold-2", "opaque_key": "caller-review-42"}, success_observation({}))
    episode = EpisodeRecord("t", "d", "normal_l1_l2", PolicySpec("test", "test", "", 4),
                            "x", "Review hold-2 under caller-review-42.", {}, (),
                            (PolicyTurn(1, (reveal, hidden_read, good_write), None),), None, None,
                            "verified_failure", 0.0)
    writes = frozenset({"write"})
    assert not missing_provenance(episode, writes)
    assert missing_provenance(episode, writes, strict_public_closure=True, seed_ids=frozenset(ids)) == ids
    grounded = replace(episode, turns=(PolicyTurn(1, (reveal,), None), PolicyTurn(2, (hidden_read, good_write), None)))
    assert not missing_provenance(grounded, writes, strict_public_closure=True, seed_ids=frozenset(ids))
    assert leaked_internal_ids("Compare (hold-2), hold-22suffix, and slot-1.", loaded.seed_db, loaded.primary_keys) == {"hold-2", "slot-1"}
    assert screen_task(blueprint(loaded), loaded, lambda: ScriptedDriver([]), strict_public_closure=True).rejection == (
        "static:leaked_internal_ids")


def test_pruning_rebinds_generated_ids_with_fresh_reset_and_keeps_decisive_reads(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    generation = count()
    discover = ToolContract("discover_slot", "Resolve the public label", _object_schema("label"),
                            _object_schema("slot_id", "hold_id"), False)

    def build(db, seed_override=None):
        inner = loaded.env_factory(db, seed_override)

        class FreshEnvironment:
            def reset(self, start=None):
                self.identifier = f"created-{next(generation):04d}"
                return inner.reset(start)

            def tools(self):
                return (*tuple(t | {"input_schema": _object_schema("slot_id")} if t["name"] == "reserve" else t
                               for t in inner.tools()), _tool(discover))

            def invoke(self, name, args):
                if name == discover.name:
                    return success_observation({"slot_id": "slot-1", **DENIED}) if args["label"] == "Blue Grid" else (
                        failure_observation("lookup.not_found", "Unknown public label"))
                if name == "reserve":
                    args = args | {"hold_id": self.identifier}
                return inner.invoke(name, args)

            def close(self):
                inner.close()

        return FreshEnvironment()

    wrapped = replace(loaded, env_factory=build)
    initial: list[ScenarioCall] = []
    with closing(build(tmp_path / "recording.db")) as env:
        env.reset()
        plan = [("discover_slot", {"label": "Blue Grid"}), ("find_hold", {"slot_id": "slot-1"}),
                ("reserve", {"slot_id": "slot-1"}), ("get_hold", DENIED),
                ("release", {"hold_id": env.identifier}), ("discover_slot", {"label": "unused"})]
        original_id = env.identifier
        for name, args in plan:
            env.invoke(name, args)
            initial.append({"tool_name": name, "arguments": args})

    def goal(env, ledger, seed, final, seed_ws, final_ws):
        with closing(open_readonly_sqlite(final)) as db:
            return db.execute("SELECT count(*) FROM holds WHERE hold_id LIKE 'created-%' AND status='released'").fetchone()[0] == 1

    witness, result = prune_witness(wrapped, initial, check_goal=goal,
                                    protected_read_predicate=lambda c: c["tool_name"] == "get_hold")
    assert [c["tool_name"] for c in witness] == ["discover_slot", "reserve", "get_hold", "release"]
    actual = witness[-1]["arguments"]["hold_id"]
    assert actual != original_id
    assert result["ledger"][1].observation_data["hold_id"] == actual
    assert result["ledger"][2].arguments == DENIED
    assert not result["one_hop_shortcut"]


def test_pruning_flags_a_single_public_call_that_already_solves_the_goal(tmp_path: Path) -> None:
    loaded = _workspace_bundle(tmp_path)
    trajectory = [{"tool_name": "get_hold", "arguments": DENIED}, {"tool_name": "write_note", "arguments": DOC}]

    def goal(env, ledger, seed, final, seed_ws, final_ws):
        return (final_ws / DOC["path"]).read_text(encoding="utf-8") == DOC["body"]

    witness, result = prune_witness(loaded, trajectory, check_goal=goal)
    assert witness == trajectory[1:]
    assert result["one_hop_shortcut"]


def test_natural_attribute_uniqueness_uses_target_distractors_and_docs(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    with closing(sqlite3.connect(loaded.seed_db)) as db, db:
        db.execute("ALTER TABLE slots ADD COLUMN label TEXT")
        db.execute("ALTER TABLE slots ADD COLUMN region TEXT")
        db.executemany("UPDATE slots SET label=?, region=? WHERE slot_id=?",
                       [("Review Shelf", "Upper Annex", "slot-1"), ("Review Shelf", "Lower Annex", "slot-2")])
    pack = replace(loaded.spec_pack, entities=tuple(replace(e, natural_keys=("label",)) if e.table == "slots" else e
                                                   for e in loaded.spec_pack.entities))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "north-record.md").write_text("# North Record\nReview Shelf at Upper Annex", encoding="utf-8")
    target = {"slots": {"slot_id": "slot-1"}}
    args = (target, loaded.seed_db, loaded.primary_keys, pack, workspace)
    assert not natural_attribute_uniqueness_ok("Use Review Shelf.", *args)
    assert natural_attribute_uniqueness_ok("Use Review Shelf in the Upper Annex.", *args)
    assert natural_attribute_uniqueness_ok("Use Review Shelf described in North Record.", *args)
    assert not natural_attribute_uniqueness_ok("Use slot-1 in Upper Annex.", *args)


def test_synthesis_script_has_no_domain_literals() -> None:
    banned = ("warehouse", "helpdesk", "ticket", "shipment", "refund", "safety_floor", "unit_price_cents",
              "assignee", "handoff", "sku_id", "on_hand", "reserved_qty", "order_age", "refund_age",
              "placed_utc", "delivered_utc", "resolution_note", "tracking_code", "active customer", "for p1",
              "library_ops", "loan_ref", "accession", "customers", "orders", "sku", "maya", "invoice")
    path = Path(__file__).resolve().parents[1] / "scripts" / "synthesize_v3_tasks.py"
    text = path.read_text(encoding="utf-8").casefold()
    assert not [word for word in banned if word in text]
