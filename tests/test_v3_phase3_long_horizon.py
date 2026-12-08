"""Offline checks for evidence-first task discovery."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from itertools import count
from pathlib import Path

import pytest

from foundry_v2.env_gen.loader import (
    LoadedEnvironment,
    episode_workspace,
    load_env_package,
    write_env_manifest,
    write_env_toml,
)
from foundry_v2.episodes import EpisodeRecord, PolicySpec, PolicyTurn, TurnCall
from foundry_v2.publish.audit import automated_audit, blind_case, brief_system_prompt
from foundry_v2.run_bundle import sha256_file
from foundry_v2.runner import DriverDecision, ScriptedDriver, run_episode
from foundry_v2.snapshot import (
    WorkspaceRule,
    WriteRule,
    backup_workspace,
    diff_sqlite,
    diff_workspace,
    open_readonly_sqlite,
)
from foundry_v2.spec_pack import ToolContract
from foundry_v2.task_gen.admission import observable_driver
from foundry_v2.task_gen.grounding import natural_attribute_uniqueness_ok
from foundry_v2.task_gen.pipeline import SAMPLER_FILES, SAMPLER_RESUME_SCHEMA, verify_snapshot
from foundry_v2.task_spec.blueprint import OutcomeSpec, WorkspaceMatch, compile_blueprint
from foundry_v2.task_spec.contracts import (
    BehaviorDescriptor,
    CallStep,
    CandidateFamily,
    CandidateMember,
    CandidateTrusted,
    TurnGroup,
    artifact_payload,
    decode_blueprint,
    write_artifacts,
)
from foundry_v2.task_spec.dataset import env_ref_from_loaded, solution_from_episode, write_task_dataset
from foundry_v2.task_spec.replay import prune_witness, replay_driver, run_witness
from foundry_v2.task_spec.screen import leaked_internal_ids, missing_provenance, mutation_checks, screen_task
from foundry_v2.types import failure_observation, success_observation
from foundry_v2.verifier import VerifierDefectError, parse_neutral_output, verify_reopened_episode
from test_task_blueprint_and_mutations import ARGS, FIND, answer, blueprint, call, make_bundle

DOC = {"path": "review/record.md", "body": "Inspection confirmed."}
DENIED = {"hold_id": "hold-2"}


def test_optional_outcomes_preserve_v2_output_and_validate_v3_output() -> None:
    original = {"status": "completed", "entity_id": "record-1", "policy_id": None, "summary": "Processed."}
    completed = {"status": "completed", "entity_id": "component-1", "policy_id": None}
    refused = {"item_key": "second", "status": "refused", "entity_id": None, "policy_id": "POL-01"}
    extended = original | {"outcomes": [completed, refused], "summary_facts": {"attempted": 2}}
    assert parse_neutral_output(json.dumps(original))[0] == original
    assert parse_neutral_output(json.dumps(extended))[0] is None
    assert parse_neutral_output(json.dumps(original | {"summary_facts": {"k": 1}}))[0] is None
    assert parse_neutral_output(json.dumps(extended), allow_extended=True)[0] == extended
    for outcomes in ({}, [{"status": "completed"}], [refused | {"status": "unknown"}], [completed | {"extra": True}]):
        assert parse_neutral_output(json.dumps(original | {"outcomes": outcomes}), allow_extended=True)[0] is None


def _object_schema(*keys: str) -> dict:
    return {"type": "object", "properties": dict.fromkeys(keys, {"type": "string"}),
            "required": list(keys), "additionalProperties": False}


def _tool(t: ToolContract) -> dict:
    return {name: getattr(t, name) for name in ("name", "description", "input_schema", "output_schema")}


def _workspace_bundle(path: Path) -> LoadedEnvironment:
    base = make_bundle(path)
    writer = ToolContract("write_note", "Write a reviewed record", _object_schema("path", "body"),
                          _object_schema("path"), True, mutates_workspace_paths=("review/",))
    seed_ws = path / "seed" / "seed_workspace"
    (seed_ws / "review").mkdir(parents=True)
    (seed_ws / DOC["path"]).write_text("Pending review.", encoding="utf-8")
    write_env_toml(path, base.spec_pack, seed_workspace=True)
    write_env_manifest(path)
    base = load_env_package(path)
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
    return replace(base, instruction=base.instruction + f" Update {DOC['path']} with: {DOC['body']}",
                   process_spec=process, tool_subgraph=(*base.tool_subgraph, "write_note"),
                   read_write_pattern=pattern, signature_4d=(frozenset(process.write_tools), pattern, *base.signature_4d[2:]),
                   allowed_workspace_writes=(WorkspaceRule(DOC["path"], frozenset({"update"})),),
                   workspace_assertions=(WorkspaceMatch(DOC["path"], exact=DOC["body"]),))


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
    steps = [call("list_slots", {}, 0), call("write_note", DOC, 1), call("reserve", ARGS, 2), answer()]
    prompt = brief_system_prompt(bp, loaded)
    task, final, ledger, episode = _run(bp, loaded, tmp_path, steps, system_prompt=prompt)
    assert episode.reward == 1
    assert episode.system_prompt == prompt
    replay = automated_audit([bp], {bp.task_id: episode.to_public_view()}, {bp.domain_id: loaded})
    assert replay["passed"] == 1, replay
    root = episode_workspace(final)
    checks = mutation_checks(bp, loaded, task, loaded.seed_db, final, ledger, episode.final_text,
                             seed_workspace=loaded.seed_workspace, final_workspace=root)
    assert {k for k, v in checks.items() if k.startswith("ws.") and v} == {
        "ws.revert.0", "ws.corrupt.0", "ws.extra_line.0", "ws.collateral",
    }
    kwargs = dict(task=task, seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                  ledger=ledger, final_text=episode.final_text, seed_workspace=loaded.seed_workspace)
    with pytest.raises(VerifierDefectError, match="missing final_workspace"):
        verify_reopened_episode(**kwargs)
    with pytest.raises(VerifierDefectError, match="missing seed_workspace"):
        verify_reopened_episode(task=task, seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                                ledger=ledger, final_text=episode.final_text, final_workspace=root)
    with pytest.raises(VerifierDefectError, match="missing seed_workspace"):
        verify_reopened_episode(task=task, seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                                ledger=ledger, final_text=episode.final_text, seed_workspace=tmp_path / "missing_ws",
                                final_workspace=root)
    assert "summary_facts" not in prompt
    ext_answer = DriverDecision(final_text=json.dumps(json.loads(answer().final_text) | {"summary_facts": {"note": 1}}))
    steps = [call("write_note", DOC, 1), call("reserve", ARGS, 2), ext_answer]
    assert _run(bp, loaded, tmp_path / "ws_unrequested", steps, system_prompt=prompt)[3].reward == 0.0
    requested = replace(bp, output_spec=replace(bp.output_spec, summary_facts={"note": 1}))
    assert _run(requested, loaded, tmp_path / "ws_requested", steps)[3].reward == 1.0
    appended = _run(bp, loaded, tmp_path / "ws_append",
                    [call("write_note", {"path": DOC["path"], "body": f"Pending review.\n{DOC['body']}"}, 1),
                     call("reserve", ARGS, 2), answer()], system_prompt=prompt)[3]
    assert appended.reward == 0.0 and "workspace:" in " ".join(appended.axes.reasons if appended.axes else ())
    (root / "extra.md").write_text("outside scope", encoding="utf-8")
    axes = verify_reopened_episode(**kwargs, final_workspace=root)
    assert not axes.collateral_ok and axes.state_ok
    for bad_text in (f"{DOC['body']}\nUnrequested line.\n", f"Pending review.\n{DOC['body']}", f"{DOC['body']}\nPending review."):
        (root / DOC["path"]).write_text(bad_text, encoding="utf-8")
        assert task.workspace_check is not None and not task.workspace_check(root)[0]
    (root / DOC["path"]).write_bytes(b"\xff\xfe")
    assert not task.workspace_check(root)[0]
    (root / DOC["path"]).unlink()
    (root / DOC["path"]).symlink_to(loaded.seed_workspace / DOC["path"])
    assert not task.workspace_check(root)[0]
    assert decode_blueprint(artifact_payload(bp)) == bp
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
    groups = tuple(TurnGroup(t.turn_index, tuple(CallStep(c.tool_name, c.arguments) for c in t.calls),
                             tuple(c.observation for c in t.calls)) for t in episode.turns if t.calls)
    member = CandidateMember(bp.task_id, loaded.spec_pack.clock_utc, (), groups, None,
                             BehaviorDescriptor((("reserve", 1), ("write_note", 1)), (), "update", None, len(groups), mode),
                             (), ())
    family = CandidateFamily(bp.scenario_family, "explore", loaded.verify_bundle(), sha256_file(loaded.seed_db),
                             bp.effective_workspace_digest, 0, (member,))
    record = CandidateTrusted(family.family_id, member.member_id, bp.fault_rules,
                              diff_sqlite(loaded.seed_db, final, loaded.primary_keys),
                              diff_workspace(loaded.seed_workspace, episode_workspace(final)), bp.state_assertions)
    for filename, item in zip(SAMPLER_FILES, (family, record), strict=False):
        write_artifacts(tmp_path / filename, (item,))
    public, trusted = (json.loads((tmp_path / f).read_text()) for f in SAMPLER_FILES[:2])
    private_fields = {"sql_diff", "workspace_diff", "fault_schedule", "oracle_assertions"}
    assert all(trusted[key] for key in private_fields)
    assert public["members"][0]["member_id"] == trusted["member_id"]
    assert private_fields.isdisjoint(public) and private_fields.isdisjoint(public["members"][0])
    assert not any("before" in call["observation"] or "commit_data" in call
                   for turn in episode.to_public_view()["turns"] for call in turn["calls"])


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
    assert decode_blueprint(artifact_payload(bp)) == bp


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
    assert missing_provenance(episode, writes, seed_ids=frozenset(ids)) == ids
    grounded = replace(episode, turns=(PolicyTurn(1, (reveal,), None), PolicyTurn(2, (hidden_read, good_write), None)))
    assert not missing_provenance(grounded, writes, seed_ids=frozenset(ids))
    assert leaked_internal_ids("Compare (hold-2), hold-22suffix, and slot-1.", loaded.seed_db, loaded.primary_keys) == {"hold-2", "slot-1"}
    leaked_bp = replace(blueprint(loaded), instruction="Create hold hold-NEW in slot-1. Report the hold ID.")
    assert screen_task(leaked_bp, loaded, lambda: ScriptedDriver([])).rejection == "static:leaked_internal_ids"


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
    task = compile_blueprint(blueprint(loaded, mode="normal_write"), loaded)
    task = replace(
        task, instruction="Locate Blue Grid. Reserve and release the newly created hold. Ignore unused labels.",
        allowed_writes=(WriteRule("holds", frozenset({"insert"})),),
        state_check=lambda db: (db.execute(
            "SELECT count(*) FROM holds WHERE hold_id LIKE 'created-%' AND status='released'").fetchone()[0] == 1,
            "one newly generated hold must be released"),
        process_check=lambda _: (True, ""),
    )
    found = {}

    def decisive_read(prior):
        found["id"] = prior[0].observation["data"]["hold_id"]
        return call("get_hold", DENIED, 4)

    steps = [call("discover_slot", {"label": "Blue Grid"}, 1), call("find_hold", {"slot_id": "slot-1"}, 2),
             call("reserve", {"slot_id": "slot-1"}, 3), decisive_read,
             lambda _: call("release", {"hold_id": found["id"]}, 5),
             call("discover_slot", {"label": "unused"}, 6), answer()]
    witness = run_witness(task, wrapped, ScriptedDriver(steps), loaded.seed_db, tmp_path / "recording.db")
    assert witness.reward == 1.0

    def generated_identity_erased(changes, workspace):
        return [(c.table, c.op, c.before, {k: v for k, v in c.after.items() if k != "hold_id"})
                for c in changes], workspace

    result = prune_witness(
        task, wrapped, witness,
        protected_read=lambda c: c.tool_name == "get_hold",
        make_driver=lambda trace: observable_driver(trace, frozenset({"hold_id", "slot_id"})),
        effects_key=generated_identity_erased,
    )
    calls = [c for group in result.turns for c in group.calls]
    assert [c.tool_name for c in calls] == ["discover_slot", "reserve", "get_hold", "release"]
    assert calls[-1].arguments["hold_id"] != found["id"]
    assert calls[1].observation["data"]["hold_id"] == calls[-1].arguments["hold_id"]
    assert calls[2].arguments == DENIED
    assert result.reward == 1.0 and len(calls) > 1


def test_pruning_flags_a_single_public_call_that_already_solves_the_goal(tmp_path: Path) -> None:
    loaded = _workspace_bundle(tmp_path)
    bp = _workspace_blueprint(loaded)
    task = compile_blueprint(bp, loaded)
    task = replace(task, allowed_writes=(), state_check=lambda _: (True, ""), process_check=lambda _: (True, ""))
    steps = [call("list_slots", {}, 1), call("write_note", DOC, 2), answer()]
    witness = run_witness(task, loaded, ScriptedDriver(steps), loaded.seed_db, tmp_path / "recording.db")
    result = prune_witness(task, loaded, witness)
    calls = [c for group in result.turns for c in group.calls]
    assert len(calls) == 1 and calls[0].tool_name == "write_note" and calls[0].arguments == DOC
    assert result.reward == 1.0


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
    assert not natural_attribute_uniqueness_ok("Please handle this record.", *args)
    assert natural_attribute_uniqueness_ok("Use Review Shelf in the Upper Annex.", *args)
    assert natural_attribute_uniqueness_ok("Use Review Shelf described in North Record.", *args)
    assert not natural_attribute_uniqueness_ok("Use slot-1 in Upper Annex.", *args)


def test_premature_write_and_audit_fixes_regression(tmp_path: Path) -> None:
    from benchmarks.clinic_ops.service import PRIMARY_KEYS, WRITE_TOOLS, ClinicOpsEnvironment, seed_clinic_db
    from benchmarks.clinic_ops.suite import build_clinic_suite

    from foundry_v2.eval import rollout
    from foundry_v2.publish import audit as audit_tasks

    clinic_db = tmp_path / "clinic.db"
    seed_clinic_db(clinic_db)
    clinic_task = build_clinic_suite()[0]
    clinic_run_db = tmp_path / "clinic_run.db"
    res = run_episode(env=ClinicOpsEnvironment(clinic_db, clinic_run_db),
                      write_tools=WRITE_TOOLS, task=clinic_task,
                      driver=ScriptedDriver([DriverDecision(final_text=json.dumps({
                          "status": "completed", "entity_id": "v-1", "policy_id": None,
                          "summary": "Done.", "summary_facts": {"extra": True}}))]),
                      seed_db=clinic_db, final_db=clinic_run_db, primary_keys=PRIMARY_KEYS, policy_doc="")
    assert res.axes is not None and not res.axes.format_ok and not res.axes.output_ok

    loaded = _workspace_bundle(tmp_path / "ws_bundle")
    bp = _workspace_blueprint(loaded)
    bp = replace(bp, process_spec=replace(bp.process_spec, allow_partial_order=True, read_tools=("get_hold",),
        required_fact_groups=({"get_hold": {"hold_id": "hold-1", "status": "active"}}, {"get_hold": {**DENIED, "status": "active"}})))
    bp = replace(bp, tool_subgraph=("get_hold", *sorted(bp.process_spec.expected_write_counts)))
    premature = [call("get_hold", {"hold_id": "hold-1"}, 1), call("reserve", ARGS, 2),
                 call("get_hold", DENIED, 3), call("write_note", DOC, 4), answer()]
    assert _run(bp, loaded, tmp_path / "premature", premature)[3].reward == 0.0

    mixed_bp = replace(bp, output_spec=replace(bp.output_spec, expected_outcomes=(
        OutcomeSpec("completed", "hold-NEW"), OutcomeSpec("refused", "hold-2", "POL-WH-01", "two"))))
    out = json.loads(answer().final_text) | {"outcomes": [
        {"item_key": "one", "status": "completed", "entity_id": "hold-NEW", "policy_id": None},
        {"item_key": "two", "status": "refused", "entity_id": "hold-2", "policy_id": "POL-WH-01"},
    ]}
    mixed_steps = [call("get_hold", {"hold_id": "hold-1"}, 1), call("reserve", ARGS, 2),
                   call("get_hold", DENIED, 3), call("write_note", DOC, 4), DriverDecision(final_text=json.dumps(out))]
    ep_dir = tmp_path / "eval_out"
    episode_ok = list(rollout.generated_episodes([mixed_bp], {mixed_bp.domain_id: loaded},
        ScriptedDriver(mixed_steps), ep_dir))[0]
    assert episode_ok.reward == 1.0 and episode_ok.disposition == "verified_success"

    disk = make_bundle(tmp_path / "disk_bundle")
    disk_bp = blueprint(disk, mode="normal_write")
    disk_ep = list(rollout.generated_episodes(
        [disk_bp], {disk_bp.domain_id: disk}, ScriptedDriver([call("list_slots", {}, 0), call("reserve", ARGS, 1), answer()]),
        tmp_path / "disk_eval"))[0]
    assert disk_ep.reward == 1.0
    synth_dir = tmp_path / "synth"
    write_task_dataset(
        synth_dir, [disk_bp], environments={disk.spec_pack.domain_id: env_ref_from_loaded(disk)},
        sampler_name="test", solutions=[solution_from_episode(disk_ep)],
    )
    assert audit_tasks.main(["--input", str(synth_dir), "--out", str(tmp_path / "audit_out"),
                             "--bundle", str(disk.bundle_dir), "--automated-only"]) == 0
    assert "summary_facts" not in brief_system_prompt(disk_bp, disk)
    assert replay_driver(episode_ok.to_public_view()).policy_spec.max_turns == episode_ok.policy.max_turns

    short_db = tmp_path / "short_pks.db"
    with closing(sqlite3.connect(short_db)) as conn, conn:
        conn.execute("CREATE TABLE items (item_id INTEGER PRIMARY KEY, code TEXT)")
        conn.execute("INSERT INTO items VALUES (4711, 'X7')")
    short_pks = {"items": ("item_id", "code")}
    assert leaked_internal_ids("Check order 4711 and code X7 carefully.", short_db, short_pks) == {"4711", "X7"}
    int_ep = EpisodeRecord("t", "d", "normal_l1_l2", PolicySpec("test", "test", "", 4), "x", "Inspect item.", {}, (),
                           (PolicyTurn(1, (TurnCall("1", "write", {"id": 4711}, success_observation({})),), None),),
                           None, None, "verified_failure", 0.0)
    assert missing_provenance(int_ep, frozenset({"write"}), seed_ids=frozenset({"4711", "X7"})) == {"4711"}

    strict_dir = tmp_path / "strict_resume"
    strict_dir.mkdir()
    def wrap_factory(db, seed_override=None):
        inner = loaded.env_factory(db, seed_override=seed_override)
        return type("Wrap", (), {
            "reset": lambda self, st=None: inner.reset(st) | {"public_note": "slot-1"},
            "tools": lambda self: inner.tools(),
            "invoke": lambda self, n, a: inner.invoke(n, a),
            "close": lambda self: inner.close(),
        })()

    strict_bundle = replace(loaded, env_factory=wrap_factory)
    ws_bp = replace(_workspace_blueprint(strict_bundle),
                    instruction=f"Set {DOC['path']} to the exact text {DOC['body']} Create hold-NEW for the reviewed slot.")
    ws_ep = list(rollout.generated_episodes(
        [ws_bp], {ws_bp.domain_id: strict_bundle},
        ScriptedDriver([call("write_note", DOC, 1), call("reserve", ARGS, 2), answer()]),
        tmp_path / "ws_eval"))[0]
    assert ws_ep.reward == 1.0
    supplied = ws_ep.to_public_view()
    audited = automated_audit([ws_bp], {ws_bp.task_id: supplied}, {ws_bp.domain_id: strict_bundle})
    evidence = audited["by_bucket"][ws_bp.bucket]
    assert audited["passed"] == 1, audited
    assert evidence["mutations"] > 1 and evidence["killed"] == evidence["mutations"]
    with closing(strict_bundle.env_factory(tmp_path / "witness_check.db")) as env:
        assert env.reset(ws_bp.reset_start) == supplied["reset_observation"]
        for turn in ws_ep.turns:
            for step in turn.calls:
                assert env.invoke(step.tool_name, step.arguments) == step.observation
    for bad_turns in (
        [],
        [supplied["turns"][0] | {"calls": [supplied["turns"][0]["calls"][0] |
             {"observation": success_observation({"tampered": True})}]}, *supplied["turns"][1:]],
    ):
        malformed = supplied | {"turns": bad_turns}
        audited = automated_audit([ws_bp], {ws_bp.task_id: malformed}, {ws_bp.domain_id: strict_bundle})
        assert audited["passed"] == 0 and audited["failures"]
    ext_ans = json.loads(answer().final_text) | {"summary_facts": {"note": 1}}
    ws_bp = replace(ws_bp, output_spec=replace(ws_bp.output_spec, summary_facts={"note": 1}))
    ws_ext_ep = list(rollout.generated_episodes(
        [ws_bp], {ws_bp.domain_id: strict_bundle},
        ScriptedDriver([call("write_note", DOC, 1), call("reserve", ARGS, 2), DriverDecision(final_text=json.dumps(ext_ans))]),
        tmp_path / "ws_ext_eval"))[0]
    assert ws_ext_ep.reward == 1.0
    parsed, _ = parse_neutral_output(ws_ext_ep.final_text, allow_extended=True)
    assert parsed == ext_ans
    # Step 2 resumes an atomically published, hashed TaskDataset + sampler snapshot and rejects corruption.
    snapshot = {"tasks": 1, "llm_calls": 0}
    strict_ds = write_task_dataset(
        strict_dir, [disk_bp], environments={disk.spec_pack.domain_id: env_ref_from_loaded(disk)}, sampler_name="test",
    )
    sampler_dir = strict_dir / "sampler"
    sampler_dir.mkdir()
    for name in SAMPLER_FILES:
        (sampler_dir / name).write_text(json.dumps(snapshot if name == "summary.json" else {}))
    (sampler_dir / "resume_manifest.json").write_text(json.dumps({
        "schema_version": SAMPLER_RESUME_SCHEMA, "live": False, "request_sha256": "fixture",
        "taskset_digest": strict_ds.digest,
        "sha256": {name: sha256_file(sampler_dir / name) for name in SAMPLER_FILES},
    }))
    assert verify_snapshot(strict_dir, "fixture") == snapshot
    (sampler_dir / "summary.json").write_text(json.dumps(snapshot | {"tasks": 0}))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        verify_snapshot(strict_dir, "fixture")


def test_synthesis_script_has_no_domain_literals() -> None:
    banned = ("warehouse", "helpdesk", "ticket", "shipment", "refund", "safety_floor", "unit_price_cents",
              "assignee", "handoff", "sku_id", "on_hand", "reserved_qty", "order_age", "refund_age",
              "placed_utc", "delivered_utc", "resolution_note", "tracking_code", "active customer", "for p1",
              "library_ops", "loan_ref", "accession", "customers", "orders", "sku", "maya", "invoice")
    root = Path(__file__).resolve().parents[1]
    files = [*(root / "src/foundry_v2/task_gen").glob("*.py"), root / "src/foundry_v2/env_gen/mechanism_graph.py"]
    assert not {str(path.relative_to(root)): hits for path in files
                if (hits := [word for word in banned if word in path.read_text(encoding="utf-8").casefold()])}
