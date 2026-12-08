"""Executable contracts for the deterministic V4 task foundation."""

import json
import random
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from scripts.check_architecture import MAX_FN_STMTS, STMT_LIMITS, _violations, audit

from foundry_v2.env_gen.loader import (
    compute_bundle_digest,
    load_env_package,
    write_env_manifest,
    write_env_package,
)
from foundry_v2.env_gen.mechanism_graph import build_static_mechanism_graph
from foundry_v2.env_gen.qualify import QualificationError, qualify_stage1, qualify_stage2
from foundry_v2.episodes import restore_raw_text
from foundry_v2.proxy import FaultProxy, FaultRule, ProxyDefectError
from foundry_v2.publish.audit import automated_audit, brief_system_prompt
from foundry_v2.run_bundle import RunEnvironment, RunMeta, load_run_bundle, trial_from_episode, write_run_bundle
from foundry_v2.runner import DriverCall, DriverDecision, ScriptedDriver
from foundry_v2.snapshot import (
    WorkspaceRule,
    backup_sqlite,
    backup_workspace,
    diff_sqlite,
    open_readonly_sqlite,
    workspace_digest,
)
from foundry_v2.spec_pack import EntitySpec, ToolContract
from foundry_v2.task_gen.admission import ground_candidate
from foundry_v2.task_gen.boundaries import BoundaryCandidateSource
from foundry_v2.task_gen.grounding import bind_fault_recovery, obligations
from foundry_v2.task_gen.pipeline import _screen
from foundry_v2.task_gen.pool import ProvenanceEntityPool
from foundry_v2.task_gen.public_env import InvocationBudget, environment_identity, make_public_env_factory
from foundry_v2.task_spec import (
    TASK_BLUEPRINT_SCHEMA_VERSION,
    AggregateCheck,
    BehaviorDescriptor,
    CallStep,
    CandidateFamily,
    CandidateMember,
    CandidateTrusted,
    FaultRecovery,
    OutcomeSpec,
    OutputSpec,
    ProcessSpec,
    ProvenanceRef,
    RowMatch,
    SummaryTotal,
    SynthesisRequest,
    ToolTarget,
    TurnGroup,
    WorkspaceMatch,
    artifact_payload,
    bundle_digest,
    check_static,
    compile_blueprint,
    decode_artifact,
    effective_seed_path,
    encode_artifact,
    leaked_internal_ids,
    missing_provenance,
    prune_witness,
    read_artifacts,
    replay_driver,
    screen_task,
    seed_id_values,
    seed_override_relpath,
    sha256,
    write_artifacts,
)
from foundry_v2.task_spec.contracts import decode_blueprint, normalize_json
from foundry_v2.task_spec.replay import run_witness
from foundry_v2.types import canonical_json_bytes, failure_observation, json_fields_match, success_observation
from foundry_v2.verifier import parse_neutral_output
from test_env_ingest_and_qualify import SERVICE, example_pack, seed_sources
from test_task_blueprint_and_mutations import ARGS, answer, blueprint, call, make_bundle
from test_v3_phase3_long_horizon import DOC, _workspace_blueprint, _workspace_bundle

ROOT = Path(__file__).resolve().parents[1]
MOUNTS = ROOT / ".artifacts" / "envs"


@pytest.mark.parametrize("result", ["None", "{}", '{"clock_utc": "wrong"}',
                                    '{"clock_utc": self.clock_utc, "hidden_seed_id": "slot-1"}'])
def test_stage2_rejects_missing_or_wrong_reset_clock(tmp_path: Path, result: str) -> None:
    spec = seed_sources(tmp_path)
    qualify_stage1(tmp_path, spec)
    rt_dir = tmp_path / "runtime"
    rt_dir.mkdir(exist_ok=True)
    (rt_dir / "service.py").write_text(SERVICE.replace('return {"clock_utc": self.clock_utc}', f"return {result}"))
    with pytest.raises(QualificationError, match="clock_utc"):
        qualify_stage2(tmp_path, spec)
    (rt_dir / "service.py").write_text(SERVICE)
    assert qualify_stage2(tmp_path, spec) == {"tool_count": len(spec.tools)}


def test_strictly_requalifies_all_mounted_bundles() -> None:
    names = {"helpdesk_ops", "library_ops", "order_ops", "order_ops_v3", "warehouse_ops", "warehouse_ops_v4"}
    for name in sorted(names):
        path = MOUNTS / name
        assert (path / "spec_pack.json").is_file(), f"required mount is missing: {path}"
        bundle = load_env_package(path)
        assert qualify_stage2(path, bundle.spec_pack) == {"tool_count": len(bundle.spec_pack.tools)}
        report = path / "qualification" / "report.json"
        assert len(report.read_text().splitlines()) < 200
        assert bundle_digest(bundle) == json.loads(report.read_text())["bundle_digest"]


def test_digest_reads_artifacts_and_ignores_report_and_work_db(tmp_path: Path) -> None:
    from foundry_v2.env_gen.loader import write_env_toml

    bundle = make_bundle(tmp_path)
    extra = tmp_path / "seed" / "seed_workspace" / "docs" / "__long.hint"
    extra.parent.mkdir(parents=True)
    (tmp_path / "runtime" / "tools_read.py").write_text("DATA = 1\n")
    extra.write_text("first")
    with pytest.raises(ValueError, match="loaded bundle changed"):
        bundle.env_factory(tmp_path / "stale.db")
    write_env_toml(tmp_path, bundle.spec_pack, seed_workspace=True)
    write_env_manifest(tmp_path)
    bundle = load_env_package(tmp_path)
    actual = compute_bundle_digest(tmp_path)
    report = tmp_path / "qualification" / "report.json"
    report.parent.mkdir(exist_ok=True)
    report.write_text(json.dumps({"bundle_digest": "old"}))
    backup_sqlite(bundle.seed_db, tmp_path / "work.db")
    assert actual == bundle_digest(bundle) and actual != "old"
    for path in [*map(tmp_path.joinpath, ("env.toml", "spec_pack.json", "runtime/service.py", "seed/seed.db", "runtime/tools_read.py")), extra]:
        original = path.read_bytes()
        path.write_bytes(original + b"\n")
        assert compute_bundle_digest(tmp_path) != actual, path
        with pytest.raises(ValueError, match="loaded bundle changed"):
            bundle.env_factory(tmp_path / "stale.db")
        path.write_bytes(original)
        assert compute_bundle_digest(tmp_path) == actual


def test_versioned_codecs_reject_legacy_versionless_blueprints(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path / "bundle")
    task = blueprint(loaded)
    api = "reserve"
    member = CandidateMember(
        "member", task.reset_start["clock_utc"], (ProvenanceRef(1, "get_hold", ARGS, "$.hold_id"),),
        (TurnGroup(1, (CallStep(api, ARGS),), (success_observation({"hold_id": ARGS["hold_id"]}),)),),
        "quantity", BehaviorDescriptor(((api, 1),), ("holds.status",), "none", None, 1, "pre_commit_drop"),
        ("get_hold->reserve",), task.policy_ids,
    )
    family = CandidateFamily("family", "boundary_twin", task.bundle_digest, task.seed_digest, sha256(b""), 2, (member,))
    with closing(loaded.env_factory(tmp_path / "final.db")) as env:
        env.reset(task.reset_start)
        assert env.invoke(api, ARGS)["ok"]
    trusted = CandidateTrusted(
        family.family_id, member.member_id, task.fault_rules, diff_sqlite(loaded.seed_db, tmp_path / "final.db", loaded.primary_keys),
        (), task.state_assertions,
    )
    artifacts = [family, trusted, task]
    path = tmp_path / "rows.jsonl"
    write_artifacts(path, artifacts)
    assert list(read_artifacts(path)) == artifacts
    assert path.read_text() == "".join(encode_artifact(item) + "\n" for item in artifacts)
    assert len({sha256(encode_artifact(a).encode()) for a in artifacts}) == 3
    assert {json.loads(encode_artifact(a))["schema_version"] for a in artifacts} == {
        "candidate-family/1", "candidate-trusted/1", "task-blueprint/1",
    }
    assert {"fault_schedule", "sql_diff", "oracle_assertions"}.isdisjoint(artifact_payload(family))
    assert decode_blueprint(artifact_payload(task)) == task
    legacy = json.loads(json.dumps(normalize_json(asdict(task))))
    with pytest.raises(ValueError, match="schema_version"):
        decode_blueprint(legacy)
    with pytest.raises(ValueError, match="schema_version"):
        decode_artifact(legacy)
    with pytest.raises(ValueError, match="schema_version"):
        decode_artifact(artifact_payload(task) | {"schema_version": "task-blueprint/99"})


def test_override_paths_relocate_with_bundle_and_reject_abs_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    left = tmp_path / "left"
    left.mkdir()
    loaded = make_bundle(left / "bundle")
    override = left / "overrides" / "other.db"
    backup_sqlite(loaded.seed_db, override)
    task = replace(blueprint(loaded), seed_override_path=str(override))
    with pytest.raises(ValueError, match="portable"):
        effective_seed_path(task, loaded)
    with pytest.raises(ValueError, match="portable"):
        encode_artifact(task)
    payload = artifact_payload(task, bundle_dir=loaded.bundle_dir)
    assert payload["schema_version"] == TASK_BLUEPRINT_SCHEMA_VERSION
    assert payload["seed_override_relpath"] == seed_override_relpath(override, loaded.bundle_dir) == "../overrides/other.db"
    assert "seed_override_path" not in payload and str(tmp_path) not in json.dumps(payload)
    right = tmp_path / "right"
    shutil.copytree(left, right)
    monkeypatch.chdir(tmp_path)
    relocated = load_env_package(right / "bundle")
    assert effective_seed_path(decode_blueprint(payload), relocated) == right / "overrides" / "other.db"
    assert bundle_digest(relocated) == bundle_digest(loaded)
    with pytest.raises(ValueError, match="portable"):
        decode_blueprint(payload | {"seed_override_relpath": str(override)})


@pytest.fixture
def order_bundle():
    mount = MOUNTS / "order_ops_v3"
    assert (mount / "spec_pack.json").is_file(), f"required mount is missing: {mount}"
    return load_env_package(mount)


def _refund_args(loaded):
    with closing(open_readonly_sqlite(loaded.seed_db)) as db:
        eligible = list(db.execute("""
            SELECT i.order_id, i.item_id FROM order_items i JOIN orders o USING(order_id)
            WHERE o.status='delivered' AND julianday(?) - julianday(o.delivered_utc) BETWEEN 0 AND 30
            AND i.ordered_qty > COALESCE((SELECT SUM(r.quantity) FROM refund_items r WHERE i.item_id=r.item_id), 0)
            ORDER BY i.order_id, i.item_id
        """, (loaded.spec_pack.clock_utc,)))
    by_order = {}
    for row in eligible:
        by_order.setdefault(row["order_id"], row["item_id"])
    assert len(by_order) >= 2
    return [
        {"order_id": order, "item_id": item, "quantity": 1, "request_key": f"v4-case-{index:02}", "reason": "damaged"}
        for index, (order, item) in enumerate(by_order.items())
    ]


def _probe_refund(loaded, tmp_path, args):
    read = [{"tool_name": name, "arguments": {key: args[key] for key in keys}} for name, keys in (
        ("get_refund_by_key", ("order_id", "request_key")), ("list_refunds", ("order_id",)),
    )]
    db = tmp_path / (args["request_key"] + ".db")
    with closing(loaded.env_factory(db)) as env:
        env.reset({"clock_utc": loaded.spec_pack.clock_utc})
        before = [(item, env.invoke(item["tool_name"], item["arguments"])) for item in read]
        receipt = env.invoke("issue_refund", args)
        assert receipt["ok"], receipt
        after = [(item, env.invoke(item["tool_name"], item["arguments"])) for item in read]
    changes = diff_sqlite(loaded.seed_db, db, loaded.primary_keys)
    assert {c.table for c in changes} == {"refunds", "refund_items"}
    return db, before, after, changes, str(receipt["data"]["refund_id"])


def _order_discovery(loaded, order_id: str, *, start_turn: int = 1):
    with closing(open_readonly_sqlite(loaded.seed_db)) as db:
        row = db.execute(
            "SELECT c.customer_id, c.email FROM customers c JOIN orders o USING(customer_id) WHERE o.order_id = ?",
            (order_id,),
        ).fetchone()
    email, cid = row["email"], row["customer_id"]
    return email, [
        call("search_customers", {"query": email}, start_turn),
        call("find_orders", {"customer_id": cid, "status": "delivered"}, start_turn + 1),
        call("get_order", {"order_id": order_id}, start_turn + 2),
    ]


def _case(loaded, process, args, changes, *, recovery=(), output=None, instruction=None):
    where = {key: args[key] for key in ("order_id", "request_key")}
    rules, state = obligations(loaded, tuple(changes))
    output = output or OutputSpec("completed", entity_id_query={"table": "refunds", "column": "refund_id", "where": where})
    pattern = (*(f"read:{tool}" for tool in process.read_tools), *(f"write:{tool}" for tool in process.write_tools))
    tag = {"pre_commit_drop": "m1_pre_commit_drop", "post_commit_drop": "m1_post_commit_drop",
           "must_refuse": "m2_must_refuse"}.get(process.mode, "l2_chain")
    email, _ = _order_discovery(loaded, args["order_id"])
    return replace(
        blueprint(loaded, mode="normal_write"), domain_id=loaded.spec_pack.domain_id, mechanism_tag=tag,
        instruction=instruction or (f"Refund 1 damaged item on the delivered order for customer {email} "
                                    f"using reference {args['request_key']}. Report the receipt."),
        policy_ids=("POL-ORD-05", "POL-ORD-06"), fault_rules=recovery, process_spec=process,
        reset_start={"clock_utc": loaded.spec_pack.clock_utc}, output_spec=output, allowed_writes=rules,
        state_assertions=state, tool_subgraph=tuple(sorted(set(process.read_tools + process.write_tools))),
        signature_4d=(frozenset(process.expected_write_counts), pattern, tag, "L2"), complexity="L2",
        read_write_pattern=pattern, primary_entities=(args["order_id"],),
    )


@pytest.mark.parametrize("mode", ["pre_commit_drop", "post_commit_drop"])
@pytest.mark.parametrize("reader", ["get_refund_by_key", "list_refunds"])
def test_natural_and_list_fault_readbacks_and_generated_ids(order_bundle, tmp_path: Path, mode: str, reader: str) -> None:
    loaded = order_bundle
    args = _refund_args(loaded)[-1]
    db, before, after, changes, receipt = _probe_refund(loaded, tmp_path, args)
    normal = ProcessSpec("normal_write", ("issue_refund",), expected_write_counts={"issue_refund": 1})
    post, pre = bind_fault_recovery(loaded, before, after, list(changes), normal, args)
    process = pre if mode == "pre_commit_drop" else post
    assert set(process.read_tools) == {"get_refund_by_key", "list_refunds"}
    assert pre.absent_error_codes == ("orders.not_found",)
    _, pre_with_list_error = bind_fault_recovery(
        loaded, [before[0], (before[1][0], failure_observation("orders.not_found", "No receipts"))],
        after, list(changes), normal, args)
    assert set(pre_with_list_error.read_tools) == set(pre.read_tools)
    rule = FaultRule("issue_refund", 1, mode, loaded.timeout_code, loaded.timeout_message)
    task = _case(loaded, process, args, changes, recovery=(rule,))
    assert all(rule.allowed_pks is None for rule in task.allowed_writes)
    assert check_static(task, loaded, loaded.seed_db) is None
    wrong_query = task.output_spec.entity_id_query | {"where": {"request_key": "no-such-receipt"}}
    unbound_query = replace(task, output_spec=replace(task.output_spec, entity_id_query=wrong_query))
    assert check_static(unbound_query, loaded, loaded.seed_db) == "entity_query"
    _, disc = _order_discovery(loaded, args["order_id"])
    read_args = next(item["arguments"] for item, _ in before if item["tool_name"] == reader)
    action_calls = [call("issue_refund", args, 4), call(reader, read_args, 5)]
    if mode == "pre_commit_drop":
        action_calls.append(call("issue_refund", args, 6))
    calls = [*disc, *action_calls]
    accepted = screen_task(task, loaded, lambda: ScriptedDriver([*calls, answer(receipt)]))
    assert accepted.rejection is None, accepted.rejection
    assert accepted.mutations["process.same_turn"] and accepted.mutations["process.wrong_key"]
    reverts = {key for key in accepted.mutations if key.startswith("state.revert.")}
    assert reverts == {"state.revert.0", "state.revert.1"}
    assert all(accepted.mutations[key] for key in reverts)
    assert accepted.mutations["state.extra_insert.0"]
    unbound = _case(loaded, replace(process, read_tools=("get_order",)), args, changes, recovery=(rule,))
    assert screen_task(unbound, loaded, lambda: ScriptedDriver(calls)).rejection is not None
    no_readback = screen_task(task, loaded, lambda: ScriptedDriver([*disc, action_calls[0], *action_calls[2:], answer(receipt)]))
    assert no_readback.episode.axes and not no_readback.episode.axes.process_ok
    compiled = compile_blueprint(task, loaded)
    if mode == "post_commit_drop" and reader == "get_refund_by_key":
        ledger = []
        run_witness(compiled, loaded, ScriptedDriver([*calls, answer(receipt)]), loaded.seed_db,
                    tmp_path / "replay.db", ledger=ledger, policy_doc="")
        altered = replace(ledger[-1], observation_data=ledger[-1].observation_data | {"lines": []})
        assert not compiled.process_check((*ledger[:-1], altered))[0]
    # The compiled state checks follow a regenerated parent key and reject mislinked details.
    with closing(sqlite3.connect(db)) as writable, writable:
        original = writable.execute("SELECT refund_id FROM refunds WHERE request_key=?", (args["request_key"],)).fetchone()[0]
        generated = 800001 if isinstance(original, int) else "freshly-generated-refund"
        writable.execute("UPDATE refunds SET refund_id=? WHERE refund_id=?", (generated, original))
        writable.execute("UPDATE refund_items SET refund_id=? WHERE refund_id=?", (generated, original))
        line_id = writable.execute("SELECT refund_item_id FROM refund_items WHERE refund_id=?", (generated,)).fetchone()[0]
        new_line = 800002 if isinstance(line_id, int) else "freshly-generated-refund-line"
        writable.execute("UPDATE refund_items SET refund_item_id=? WHERE refund_id=?", (new_line, generated))
    with closing(open_readonly_sqlite(db)) as reopened:
        assert compiled.state_check(reopened)[0]
        assert compiled.output_check(json.loads(answer(str(generated)).final_text), reopened)[0]
        assert not compiled.output_check(json.loads(answer(receipt).final_text), reopened)[0]
    with closing(sqlite3.connect(db)) as writable, writable:
        sibling = writable.execute("SELECT refund_id FROM refunds WHERE refund_id != ? LIMIT 1", (generated,)).fetchone()[0]
        writable.execute("UPDATE refund_items SET refund_id=? WHERE refund_id=?", (sibling, generated))
    with closing(open_readonly_sqlite(db)) as reopened:
        assert not compiled.state_check(reopened)[0]


def test_parent_scoped_refusal_needs_complete_line_evidence(order_bundle, tmp_path: Path) -> None:
    loaded = order_bundle
    with closing(open_readonly_sqlite(loaded.seed_db)) as db:
        selected = db.execute("""
            SELECT r.refund_id, r.order_id, r.request_key, i.item_id
            FROM refunds r JOIN refund_items i USING(refund_id) ORDER BY r.refund_id LIMIT 1
        """).fetchone()
    args = dict(selected)
    queries = [{"tool_name": "get_order", "arguments": {"order_id": args["order_id"]}},
               {"tool_name": "get_refund_by_key", "arguments": {k: args[k] for k in ("order_id", "request_key")}}]
    with closing(loaded.env_factory(tmp_path / "probe.db")) as env:
        env.reset({"clock_utc": loaded.spec_pack.clock_utc})
        reads = [(q, env.invoke(q["tool_name"], q["arguments"])) for q in queries]
    order, receipt = (observation["data"] for _, observation in reads)
    assert "refund_item_id" not in receipt["lines"][0]
    process = ProcessSpec("must_refuse", ("issue_refund",), ("get_order", "get_refund_by_key"),
                          required_fact_groups=({"get_order": {"order_id": order["order_id"]}},
                                                {"get_refund_by_key": {"refund_id": receipt["refund_id"],
                                                                       "lines": receipt["lines"]}}),
                          required_fact_keys=({"get_order": queries[0]["arguments"]}, {"get_refund_by_key": queries[1]["arguments"]}))
    email, disc = _order_discovery(loaded, args["order_id"])
    bp = _case(loaded, process, args, (), output=OutputSpec("refused", "POL-ORD-05", args["order_id"]),
               instruction=f"Check the remaining refundable quantity on the delivered order for customer {email} under reference {args['request_key']}. Report whether it is eligible.")
    decisions = [*disc, call("get_refund_by_key", queries[1]["arguments"], 4)]
    refusal = answer(args["order_id"], "refused", "POL-ORD-05")
    positive = screen_task(bp, loaded, lambda: ScriptedDriver([*decisions, refusal]))
    assert positive.rejection is None, positive.rejection
    assert positive.mutations["process.wrong_facts"] and positive.mutations["process.extra_write"]
    assert screen_task(bp, loaded, lambda: ScriptedDriver([*disc, refusal])).episode.axes.process_ok is False


def test_same_tool_two_target_faults_and_forbidden_sibling(order_bundle, tmp_path: Path) -> None:
    loaded = order_bundle
    a, b = _refund_args(loaded)[:2]
    a_db, a_before, a_after, _a_changes, receipt = _probe_refund(loaded, tmp_path, a)
    _b_db, b_before, b_after, b_changes, _ = _probe_refund(loaded, tmp_path, b)
    normal = ProcessSpec("normal_write", ("issue_refund", "issue_refund"), expected_write_counts={"issue_refund": 2})
    a_changes = diff_sqlite(loaded.seed_db, a_db, loaded.primary_keys)
    _, pre = bind_fault_recovery(loaded, a_before, a_after, list(a_changes), normal, a)
    post, _ = bind_fault_recovery(loaded, b_before, b_after, list(b_changes), normal, b)
    faults = tuple(FaultRecovery(
        p.mode, ToolTarget("issue_refund", args), p.read_tools, p.commit_match_keys, p.absent_match_keys,
        p.decisive_read_fields, p.absent_error_codes, p.commit_identity_keys,
    ) for args, p in ((a, pre), (b, post)))
    forbidden_args = b | {"request_key": "do-not-refund"}
    process = replace(normal, read_tools=pre.read_tools, allow_partial_order=True, fault_recoveries=faults,
                      forbidden_writes=(ToolTarget("issue_refund", {"request_key": forbidden_args["request_key"]}),))
    rules = tuple(FaultRule(target.target.tool_name, 1, target.mode, loaded.timeout_code, loaded.timeout_message,
                            arguments={"request_key": target.target.arguments["request_key"]}) for target in faults)
    combined = tmp_path / "combined.db"
    with closing(loaded.env_factory(combined)) as env:
        env.reset({"clock_utc": loaded.spec_pack.clock_utc})
        assert env.invoke("issue_refund", a)["ok"] and env.invoke("issue_refund", b)["ok"]
    changes = diff_sqlite(loaded.seed_db, combined, loaded.primary_keys)
    email_a, disc_a = _order_discovery(loaded, a["order_id"], start_turn=1)
    email_b, disc_b = _order_discovery(loaded, b["order_id"], start_turn=4)
    bp = _case(loaded, process, a, changes, recovery=rules,
               instruction=(f"Refund 1 damaged item on the delivered order for customer {email_a} using {a['request_key']} "
                            f"and 1 damaged item on the delivered order for customer {email_b} using {b['request_key']}. "
                            f"Do not issue {forbidden_args['request_key']}. Report the first item's receipt."))
    # The B call comes first, so a global occurrence counter would fault the wrong write.
    steps = [*disc_a, *disc_b, call("issue_refund", b, 7), call("get_refund_by_key", b_before[0][0]["arguments"], 8),
             call("issue_refund", a, 9), call("get_refund_by_key", a_before[0][0]["arguments"], 10),
             call("issue_refund", a, 11)]
    compiled = compile_blueprint(bp, loaded)
    ledger = []
    rec = run_witness(compiled, loaded, ScriptedDriver([*steps, answer(receipt)]), loaded.seed_db,
                      tmp_path / "mixed.db", ledger=ledger, policy_doc="")
    assert rec.reward == 1.0
    assert [(e.arguments["request_key"], e.fault_mode) for e in ledger if e.fault_injected] == [
        (b["request_key"], "post_commit_drop"), (a["request_key"], "pre_commit_drop"),
    ]
    verdict = screen_task(bp, loaded, lambda: ScriptedDriver([*steps, answer(receipt)]))
    assert verdict.rejection is None, verdict.rejection
    assert all(verdict.mutations[key] for key in ("process.same_turn.0", "process.same_turn.1", "process.forbidden_target.0"))
    misplaced = replace(bp, fault_rules=(replace(rules[0], arguments=rules[1].arguments), rules[1]))
    assert check_static(misplaced, loaded, loaded.seed_db) == "process_schema"
    bad = screen_task(bp, loaded, lambda: ScriptedDriver([*steps, call("issue_refund", forbidden_args, 12), answer(receipt)]))
    assert bad.episode.axes and not bad.episode.axes.process_ok
    assert "forbidden write" in bad.rejection
    assert decode_blueprint(artifact_payload(bp)) == bp


def test_facts_are_typed_nested_exact_and_aggregate_checked(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    case = blueprint(loaded, mode="normal_write")
    case = replace(case, instruction=case.instruction + " Include the quantities 1 and 2 in your report.")
    report = {"credit": {"lines": [{"detail": {"quantity": 1}}, {"detail": {"quantity": 2}}],
                         "total": 3, "scopes": {"hold": ARGS["hold_id"]}}}
    nonempty = (("credit", "lines"), ("credit", "scopes"))
    totals = (SummaryTotal(("credit", "total"), ("credit", "lines"), ("detail", "quantity")),)
    output = replace(case.output_spec, summary_facts=report, summary_nonempty=nonempty, summary_totals=totals)
    bp = replace(case, output_spec=output)
    steps = [call("list_slots", {}, 0), call("reserve", ARGS, 1)]
    raw = json.loads(answer().final_text)
    correct = raw | {"summary_facts": report}
    def screen(bp, obj):
        return screen_task(bp, loaded, lambda: ScriptedDriver([*steps, DriverDecision(final_text=json.dumps(obj))]))
    verdict = screen(bp, correct)
    assert verdict.rejection is None, verdict.rejection
    for key in ("missing", "type", "value", "extra", "nonempty.0", "nonempty.1", "total.0"):
        assert verdict.mutations[f"output.summary_facts.{key}"]
    assert decode_blueprint(artifact_payload(bp)) == bp
    for bad in (raw, correct | {"summary_facts": []},
                correct | {"summary_facts": {"credit": report["credit"] | {"scopes": {}}}},
                correct | {"summary_facts": {"credit": report["credit"] | {"lines": [{"detail": {"quantity": True}},
                                                                                  {"detail": {"quantity": 2}}]}}}):
        result = screen(bp, bad)
        assert result.rejection and not result.episode.axes.output_ok
    general = replace(bp, output_spec=replace(output, summary_facts=None))
    assert screen(general, correct).rejection == "static:output_schema"
    wrong_total = correct | {"summary_facts": {"credit": report["credit"] | {"total": 4}}}
    wrong_empty = correct | {"summary_facts": {"credit": {"lines": [], "scopes": {"hold": "X"}, "total": 0}}}
    wrong_leaf = correct | {"summary_facts": {"credit": report["credit"] | {"lines": [{}, {}]}}}
    for bad in (wrong_total, wrong_empty, wrong_leaf):
        assert screen(bp, bad).episode.axes.output_ok is False
    unsolicited = correct | {"outcomes": [{"status": "refused", "entity_id": None, "policy_id": "POL-WH-01"}]}
    assert screen(bp, unsolicited).episode.axes.output_ok is False
    invalid = replace(bp, output_spec=replace(output, summary_facts=wrong_total["summary_facts"]))
    assert screen(invalid, correct).rejection == "static:output_schema"
    cyclic_facts = {"lines": [900000]}
    cyclic = replace(output, summary_facts=cyclic_facts, summary_nonempty=(),
                     summary_totals=(SummaryTotal(("lines", 0), ("lines",)),))
    assert screen(replace(bp, output_spec=cyclic), raw | {"summary_facts": cyclic_facts}).rejection == "teacher:summary_provenance"


@pytest.mark.parametrize(("expected", "reported"), [
    (8950, 8950), (8950, 900000), (900000, 900000), (900000, 8950), (3195, 3195),
])
def test_summary_amounts_need_evidence_from_the_refund(order_bundle, tmp_path: Path, expected: int, reported: int) -> None:
    loaded = order_bundle
    args = _refund_args(loaded)[-1]
    _, _, after, changes, receipt = _probe_refund(loaded, tmp_path, args)
    assert after[0][1]["data"]["total_cents"] == 8950
    assert next(c.after["amount_cents"] for c in changes if c.table == "refund_items") == 8950
    base = _case(loaded, ProcessSpec("normal_write", ("issue_refund",), expected_write_counts={"issue_refund": 1}), args, changes)

    def facts(cents):
        return {"total_cents": cents, "lines": [{"item_id": args["item_id"], "amount_cents": cents}]}

    spec = replace(base.output_spec, summary_facts=facts(expected),
                   summary_totals=(SummaryTotal(("total_cents",), ("lines",), ("amount_cents",)),))
    bp = replace(base, output_spec=spec, instruction=base.instruction + " Report the total and line amounts in cents.")
    _, disc = _order_discovery(loaded, args["order_id"])
    answer_text = json.dumps(json.loads(answer(receipt).final_text) | {"summary_facts": facts(reported)})
    verdict = screen_task(bp, loaded, lambda: ScriptedDriver([*disc, call("issue_refund", args, 4), DriverDecision(final_text=answer_text)]))
    if expected == reported == 8950:
        assert verdict.rejection is None and verdict.episode.reward == 1.0
    elif expected == reported:
        assert verdict.rejection == "teacher:summary_provenance"
    else:
        assert verdict.rejection and not verdict.episode.axes.output_ok


@pytest.mark.parametrize("layout", ["flat", "nested", "object"])
def test_summary_line_fields_must_cooccur_in_a_single_scoped_record(order_bundle, tmp_path: Path, layout: str) -> None:
    loaded = order_bundle
    args = _refund_args(loaded)[0]
    _, _, _, changes, receipt = _probe_refund(loaded, tmp_path, args)
    process = ProcessSpec("normal_write", ("issue_refund",), expected_write_counts={"issue_refund": 1})
    base = _case(loaded, process, args, changes)
    with closing(open_readonly_sqlite(loaded.seed_db)) as db:
        previous = dict(db.execute("SELECT item_id, amount_cents FROM refund_items WHERE refund_id = 'nqm-refund-003'").fetchone())
    scalar = {"amount_cents": previous["amount_cents"]}
    bp = replace(base, output_spec=replace(base.output_spec, summary_facts=scalar))
    _, disc = _order_discovery(loaded, args["order_id"])
    final = DriverDecision(final_text=json.dumps(json.loads(answer(receipt).final_text) | {"summary_facts": scalar}))
    unscoped = screen_task(bp, loaded, lambda final=final: ScriptedDriver([*disc, call("issue_refund", args, 4), final]))
    assert unscoped.rejection == "teacher:summary_provenance"
    assertion = RowMatch("refund_items", {}, {"refund_item_id": ("==", "nqm-refund-line-003")})
    for item, rejection in ((previous["item_id"], None), (args["item_id"], "teacher:summary_provenance")):
        line = previous | {"item_id": item} if layout == "flat" else {"item_id": item, "detail": scalar}
        facts, totals = line, ()
        if layout != "object":
            facts = {"total": previous["amount_cents"], "lines": [line]}
            value_path = ("amount_cents",) if layout == "flat" else ("detail", "amount_cents")
            totals = (SummaryTotal(("total",), ("lines",), value_path),)
        spec = replace(base.output_spec, summary_facts=facts, summary_totals=totals)
        bp = replace(base, output_spec=spec, state_assertions=(*base.state_assertions, assertion),
                     instruction=base.instruction + " Also report the previous hub refund's line and total.")
        final = DriverDecision(final_text=json.dumps(json.loads(answer(receipt).final_text) | {"summary_facts": facts}))
        result = screen_task(bp, loaded, lambda final=final: ScriptedDriver([*disc, call("issue_refund", args, 4), final]))
        assert result.rejection == rejection


def test_replay_preserves_batches_faults_and_prunes_only_redundancy(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path / "bundle")
    bp = blueprint(loaded)
    task = compile_blueprint(bp, loaded)
    read = call("get_hold", {"hold_id": ARGS["hold_id"]}, 1).calls[0]
    extra = call("find_hold", {"slot_id": "slot-0"}, 2).calls[0]
    steps = [call("list_slots", {}, 0), call("reserve", ARGS, 1), DriverDecision(calls=(extra, read), assistant_text="Let me verify."),
             call("reserve", ARGS, 3), answer()]

    def run(driver, name):
        ledger = []
        ep = run_witness(task, loaded, driver, loaded.seed_db, tmp_path / name, ledger=ledger, policy_doc="")
        return ep, ledger

    original, ledger = run(ScriptedDriver(steps), "original.db")
    replay, replay_ledger = run(replay_driver(original.to_public_view()), "replay.db")
    assert original.reward == replay.reward == 1 and replay.turns == original.turns
    assert ledger == replay_ledger
    assert [(e.turn, e.batch_index) for e in ledger] == [(1, 0), (2, 0), (3, 0), (3, 1), (4, 0)]
    assert ledger[1].fault_injected and ledger[-1].commit_recorded
    pruned = prune_witness(task, loaded, original)
    assert [tuple(c.tool_name for c in turn.calls) for turn in pruned.turns] == [
        ("list_slots",), ("reserve",), ("get_hold",), ("reserve",), (),
    ]
    assert prune_witness(task, loaded, original, protected_read=lambda c: c.tool_name == "find_hold").turns == original.turns
    with pytest.raises(ValueError, match="before pruning"):
        prune_witness(task, loaded, replace(original, turns=(original.turns[0], original.turns[1], *original.turns[3:])))


def test_workspace_contains_accepts_appended_text_but_exact_rejects_it(tmp_path: Path) -> None:
    loaded = _workspace_bundle(tmp_path)
    base = _workspace_blueprint(loaded)
    doc = DOC | {"body": DOC["body"] + "\nAdditional public details."}
    bp = replace(base, instruction=base.instruction.replace(DOC["body"], doc["body"]))
    steps = [call("list_slots", {}, 0), call("write_note", doc, 1), call("reserve", ARGS, 2), answer()]
    substring = replace(bp, workspace_assertions=(WorkspaceMatch(DOC["path"], contains=(DOC["body"],)),))
    result = screen_task(substring, loaded, lambda: ScriptedDriver(steps))
    assert result.rejection is None, result.rejection
    assert result.mutations["ws.corrupt.0"] and "ws.extra_line.0" not in result.mutations
    exact = screen_task(bp, loaded, lambda: ScriptedDriver(steps))
    assert exact.episode.axes and not exact.episode.axes.state_ok
    wrong = replace(substring, workspace_assertions=(WorkspaceMatch(DOC["path"], contains=("wrong body",)),))
    assert screen_task(wrong, loaded, lambda: ScriptedDriver(steps)).episode.axes.state_ok is False


@pytest.mark.parametrize(("path", "layer", "source"), [
    ("runner.py", "runtime", b"from . import env_gen"),
    ("mcp/server.py", "runtime", b"from ..task_spec import TaskBlueprint"),
    ("env_gen/compiler.py", "env_gen", b"import foundry_v2.task_spec"),
    ("task_spec/contracts.py", "task_spec", b"from foundry_v2 import publish"),
    ("task_spec/contracts.py", "task_spec", b"from openai import OpenAI"),
    ("task_spec/replay.py", "task_spec", b"from google import genai"),
    ("publish/dpo.py", "publish", b"from importlib import import_module as load\nload('scripts.audit_tasks')"),
    ("publish/dpo.py", "publish", b"import integrations.trl.sft_trl"),
    ("cli.py", "entrypoints", b"def other():\n    import scripts.audit_tasks"),
    ("cli.py", "entrypoints", b"def main():\n    import scripts.check_architecture"),
    ("cli.py", "entrypoints", b"import integrations.trl.sft_trl"),
    ("publish/publish.py", "publish", b"from foundry_v2.eval import checkpoint"),
    ("eval/scorecard.py", "eval", b"import foundry_v2.cli"),
    ("task_spec/replay.py", "task_spec", b"from foundry_v2.runner import OpenAIChatDriver"),
    ("task_spec/replay.py", "task_spec", b"from foundry_v2 import OpenAIChatDriver"),
    ("task_spec/replay.py", "task_spec", b"from .. import OpenAIChatDriver"),
    ("runner.py", "runtime", b"from . import OpenAIChatDriver"),
    ("runner.py", "runtime", b"import foundry_v2 as fv\nfv.OpenAIChatDriver"),
    ("task_spec/replay.py", "task_spec", b"from foundry_v2 import *"),
    ("runner.py", "runtime", b"import foundry_v2.openai_driver as adapter"),
    ("runner.py", "runtime", b"from foundry_v2 import runner\nrunner.OpenAIChatDriver"),
    ("task_spec/replay.py", "task_spec", b"import importlib as il\nil.import_module(name='openai')"),
    ("task_spec/replay.py", "task_spec", b"import importlib\nimportlib.import_module(name)"),
    ("task_spec/replay.py", "task_spec", b"import importlib\nimportlib.import_module('.task_gen', 'foundry_v2')"),
    ("task_spec/replay.py", "task_spec", b"import importlib\nimportlib.import_module('..task_gen', package=__package__)"),
    ("task_spec/replay.py", "task_spec", b"from foundry_v2.env_gen import OpenAIJSONBackend"),
    ("task_gen/pool.py", "task_gen", b"from ..publish import guards"),
    ("task_gen/pool.py", "task_gen", b"import scripts.audit_tasks"),
    ("task_gen/pool.py", "task_gen", b"from . import verbalize"),
    ("task_gen/pool.py", "task_gen", b"from .verbalize import blind_case"),
    ("task_gen/explore.py", "task_gen", b"from .verbalize import JsonBackend"),
    ("task_gen/pipeline.py", "task_gen", b"from .verbalize import refine_families"),
    ("task_gen/pipeline.py", "task_gen", b"if True:\n    from .verbalize import refine_families"),
    ("task_gen/pipeline.py", "task_gen",
     b"from typing import TYPE_CHECKING\nTYPE_CHECKING = True\nif TYPE_CHECKING:\n    from .verbalize import JsonBackend"),
    ("task_gen/pipeline.py", "task_gen", b"def run_pipeline():\n    from .verbalize import refine_families"),
    ("task_gen/pipeline.py", "task_gen",
     b"def run_pipeline():\n    if any((verbalizer_backend, teacher_factory, auditor_backend)):\n        pass\n"
     b"    else:\n        from .verbalize import refine_families"),
    ("eval/rollout.py", "eval", b"import foundry_v2.cli"),
])
def test_ast_guard_rejects_absolute_relative_and_dynamic_imports(path: str, layer: str, source: bytes) -> None:
    assert "forbidden dependency" in next(_violations(Path(path), source, layer))


@pytest.mark.parametrize("source", [
    b"import foundry_v2.env_gen.qualify",
    b"from foundry_v2.env_gen.discovery import discover",
    b"import foundry_v2.env_gen",
    b"from foundry_v2 import env_gen",
    b"from ..env_gen import loader",
    b"from foundry_v2.env_gen.loader import *",
    b"import foundry_v2.env_gen.loader.extra",
    b"from importlib import import_module\nimport_module('foundry_v2.env_gen.qualify')",
])
def test_ast_guard_rejects_other_environment_imports(source: bytes) -> None:
    violations = list(_violations(Path("task_spec/read.py"), source, "task_spec"))
    assert len(violations) == 1 and "forbidden dependency foundry_v2.env_gen" in violations[0]


def test_ast_guard_allows_explicit_loader_imports() -> None:
    source = (b"import foundry_v2.env_gen.loader as loader\n"
              b"from foundry_v2.env_gen.loader import LoadedEnvironment\n"
              b"from ..env_gen.loader import episode_workspace")
    assert not list(_violations(Path("task_spec/read.py"), source, "task_spec"))


def test_ast_guard_allows_unrelated_object_methods_and_safe_resolved_imports() -> None:
    src = b"import importlib as il\nobj.import_module('openai')\nil.import_module(name='sqlite3')"
    assert not list(_violations(Path("task_spec/read.py"), src, "task_spec"))


@pytest.mark.parametrize(("path", "layer"), [("types.py", "runtime"), ("task_spec/demo.py", "task_spec")])
@pytest.mark.parametrize("source", [
    b"def actual():\n    import foundry_v2 as api\n    return api.OpenAIChatDriver\n"
    b"def unrelated():\n    import sqlite3 as api\n    return api.connect\n",
    b"import foundry_v2 as api\nasync def actual():\n    return api.OpenAIChatDriver\n"
    b"class Unrelated:\n    import sqlite3 as api\n    connect = api.connect\n",
    b"def parent():\n    import foundry_v2 as api\n    class Actual:\n        driver = api.OpenAIChatDriver\n"
    b"    def unrelated():\n        import sqlite3 as api\n        return api.connect\n",
])
def test_ast_guard_keeps_import_aliases_in_their_lexical_scope(path: str, layer: str, source: bytes) -> None:
    violations = list(_violations(Path(path), source, layer))
    assert len(violations) == 1 and violations[0].endswith("foundry_v2.OpenAIChatDriver")


def test_layer_governance_counts_ast_statements_and_limits(tmp_path: Path) -> None:
    core = tmp_path / "src" / "foundry_v2"
    files = {
        "runner.py": 2000, "task_spec/blueprint.py": 2001, "env_gen/loader.py": 2801, "openai_driver.py": 201,
        "task_gen/verbalize.py": 651, "task_gen/pipeline.py": 2201, "publish/dpo.py": 2401,
        "eval/rollout.py": 1201, "cli.py": 451,
    }
    for name, count in files.items():
        path = core / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n" * count)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "train.py").write_text("\n" * 400 + "x = 1\n" * 400)
    (scripts / "eval.py").write_text("y = 2\n" * 201)
    integrations = tmp_path / "integrations"
    integrations.mkdir()
    (integrations / "sft.py").write_text("z = 3\n" * 1501)
    counts, errors = audit(tmp_path)
    assert counts["trust_core"] == 4001 and counts["core"] == sum(files.values())
    assert counts["task_gen_discovery"] == 2201 and counts["task_gen_live"] == 651 and counts["scripts"] == 601
    assert {problem.split(":")[0] for problem in errors} == {
        "trust_core", "env_gen", "drivers", "task_gen_discovery", "task_gen_live",
        "publish", "eval", "entrypoints", "scripts", "integrations",
    }
    (scripts / "big.py").write_text("def bloated():\n" + "    x = 1\n" * (MAX_FN_STMTS + 1))
    _, fn_errors = audit(tmp_path)
    assert any("bloated" in err for err in fn_errors)

    command = subprocess.run([sys.executable, "scripts/check_architecture.py"], cwd=ROOT, capture_output=True, text=True, check=False)
    assert command.returncode == 0, command.stdout + command.stderr
    counts, errors = audit(ROOT)
    assert errors == []
    for layer, limit in STMT_LIMITS.items():
        assert counts[layer] <= 0.75 * limit, f"{layer}: {counts[layer]} exceeds 75% of {limit}"


def test_cold_trust_core_and_loader_import_do_not_load_generators_or_openai() -> None:
    command = subprocess.run(
        [sys.executable, "-c", """
import sys
import foundry_v2.task_spec
from foundry_v2.env_gen.loader import load_env_package
blocked = {'openai', 'benchmarks', 'foundry_v2.env_gen.clinic_adapter',
           *(f'foundry_v2.env_gen.{name}' for name in ('backend', 'compiler', 'ingest', 'qualify'))}
assert not (loaded := blocked & sys.modules.keys()), loaded
from foundry_v2.env_gen import load_env_package as package_loader
assert package_loader is load_env_package
assert not blocked & sys.modules.keys()
from foundry_v2 import OpenAIChatDriver
from foundry_v2.openai_driver import OpenAIChatDriver as driver
assert OpenAIChatDriver is driver
"""],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert command.returncode == 0, command.stdout + command.stderr


def test_json_targets_match_exact_numbers_and_reject_fault_collisions(order_bundle, tmp_path: Path) -> None:
    assert json_fields_match({"x": [1.0, -0.0, False]}, {"x": [1, 0.0, False]})
    assert not json_fields_match({"x": [True]}, {"x": [1]})
    assert not json_fields_match({"x": 2**53 + 1}, {"x": float(2**53 + 1)})
    assert not json_fields_match({"x": float("inf")}, {"x": float("inf")})
    args = _refund_args(order_bundle)[-1] | {"quantity": 1.0}
    rule = FaultRule("issue_refund", 1, "pre_commit_drop", "first", "first", arguments={"quantity": 1})
    for bad in ({"mode": "typo"}, {"arguments": []}, {"arguments": {"a": [{"bad": float("nan")}]}},
                {"arguments": {"a": {"bad": "\ud800"}}}, {"occurrence": True}):
        with pytest.raises(ValueError, match="FaultRule"):
            replace(rule, **bad)
    with closing(FaultProxy(order_bundle.env_factory(tmp_path / "safe.db"),
                            write_tools=order_bundle.write_tools, rules=(rule, replace(rule, occurrence=2, error_code="second")))) as env:
        for _ in range(2):
            env.reset()
            assert [env.invoke("issue_refund", args)["error"]["code"] for _ in range(2)] == ["first", "second"]
    for mode in ("pre_commit_drop", "post_commit_drop"):
        same_call = replace(rule, mode=mode, arguments={"request_key": args["request_key"]})
        with closing(FaultProxy(order_bundle.env_factory(tmp_path / "collision.db"), write_tools=order_bundle.write_tools,
                                rules=(same_call, replace(same_call, error_code="second")))) as env:
            env.reset()
            with pytest.raises(ProxyDefectError, match=f"multiple {mode} rules"):
                env.invoke("issue_refund", args | {"quantity": 1})


def test_wire_rejects_malformed_records_and_accepts_poc_aliases(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    bp = blueprint(loaded)
    descriptor = BehaviorDescriptor((("reserve", 1),), ("holds.slot_id",), "none", None, 1, "pre_commit_drop")
    clue = ProvenanceRef(1, "get_hold", {"hold_id": "hold-1"}, "$.data.hold_id", parent_key="slot-1")
    member = CandidateMember("member", bp.reset_start["clock_utc"], (clue,), (TurnGroup(1, (CallStep("reserve", ARGS),)),),
                             None, descriptor, (), bp.policy_ids, bucket=bp.bucket, target_entities=("hold-1",),
                             metadata={"public": True})
    family = CandidateFamily("family", "baseline", bp.bundle_digest, bp.seed_digest, sha256(b""), 7, (member,))
    trusted = CandidateTrusted(family.family_id, member.member_id, bp.fault_rules, (), ())
    public, private, task = map(artifact_payload, (family, trusted, bp))
    public_member = public["members"][0]
    public_member["bd"] = public_member.pop("bd_canonical")
    public_clue = public_member["public_clue_sources"][0]
    public_clue["parent_key"] = public_clue.pop("parent_entity_key")
    assert decode_artifact(public) == family and clue.parent_entity_key == "slot-1"
    assert decode_artifact(dict(private, fault_rules=private["fault_schedule"])) == trusted
    assert decode_artifact(task) == bp
    group = public_member["turn_groups"][0]
    observation = failure_observation("contract.invalid_arguments", "wrong input", {"tool": "reserve"})
    group["observations"] = [observation]
    assert decode_artifact(public).members[0].turn_groups[0].observations == (observation,)
    group["observations"] = [observation | {"ok": True}]
    with pytest.raises(ValueError, match=r"observations\[0\].*ok=True"):
        decode_artifact(public)
    group["observations"] = []
    with pytest.raises(ValueError, match="bucket"):
        decode_artifact(dict(task, bucket="nonexistent-bucket"))
    for value in (dict(public, family_id=42), dict(public, bundle_digest=False), dict(public, effective_seed_digest="A" * 64),
                  dict(public, rng_seed=True), dict(public, rng_seed="7"), dict(public, members=[]),
                  dict(public, source_kind="bogus"), dict(public, members=[public_member | {"turn_groups": [{}]}]),
                  dict(private, fault_schedule=[private["fault_schedule"][0] | {"mode": "typo"}]),
                  dict(private, fault_schedule=[private["fault_schedule"][0] | {"arguments": []}]),
                  dict(task, task_id=7), dict(task, complexity="other"), dict(task, seed_digest="short"),
                  dict(task, effective_workspace_digest="broken"), dict(task, fault_rules=[{"tool_name": "reserve"}]),
                  dict(task, output_spec=task["output_spec"] | {"expected_status": "unknown"}),
                  dict(task, output_spec=task["output_spec"] | {"existing_output_entity": 1}),
                  {key: value for key, value in task.items() if key != "seed_override_relpath"}):
        with pytest.raises(ValueError):
            decode_artifact(value)


def test_blueprint_policy_id_explicit_and_versionless_rejected(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    base = blueprint(loaded, mode="normal_write")
    outcome = OutcomeSpec("refused", "hold-1", "POL-WH-01")
    bp = replace(base, output_spec=replace(base.output_spec, expected_outcomes=(outcome,)))
    legacy = json.loads(json.dumps(normalize_json(asdict(bp))))
    legacy.pop("policy_id")
    with pytest.raises(ValueError, match="schema_version"):
        decode_blueprint(legacy)
    explicit = replace(base, mechanism_tag="m2_must_refuse", policy_id="POL-WH-01",
                       signature_4d=(*base.signature_4d[:3], "L3"))
    assert decode_blueprint(artifact_payload(explicit)).policy_id == "POL-WH-01"
    assert decode_blueprint(artifact_payload(bp)).policy_id is None


def test_replay_preserves_original_malformed_arguments(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path / "bundle")
    task = compile_blueprint(blueprint(loaded, mode="normal_write"), loaded)
    first = DriverDecision(calls=(DriverCall("malformed", "reserve", "{"),))
    original = run_witness(task, loaded, ScriptedDriver([first, answer()]), loaded.seed_db,
                           tmp_path / "original.db", policy_doc="")
    replay = run_witness(task, loaded, replay_driver(original.to_public_view()), loaded.seed_db,
                         tmp_path / "replayed.db", policy_doc="")
    assert original.tool_parse_errors == replay.tool_parse_errors == 1
    assert original.turns == replay.turns and replay.turns[0].calls[0].raw_arguments == "{"
    assert replay.turns[0].calls[0].observation["error"]["message"] == "malformed JSON arguments"


HIGH, LOW = chr(0xD83D), chr(0xDE00)


@pytest.mark.parametrize("summary", ["Café ✓", "😀", HIGH, LOW, "\\" + HIGH, LOW + HIGH,
                                     HIGH + " " + LOW, HIGH + LOW, "😀" + HIGH + LOW + HIGH + LOW])
def test_archived_model_text_survives_run_bundle_and_replay(tmp_path: Path, summary: str) -> None:
    loaded = make_bundle(tmp_path / "bundle")
    bp = blueprint(loaded, mode="normal_write")
    task = compile_blueprint(bp, loaded)
    raw = answer().final_text.replace("Done", summary)
    invalid = any(0xD800 <= ord(char) <= 0xDFFF for char in summary)
    steps = [call("list_slots", {}, 0), call("reserve", ARGS, 1), DriverDecision(final_text=raw)]
    if invalid:
        arguments = json.dumps({"hold_id": "placeholder"}).replace("placeholder", summary)
        steps.insert(1, DriverDecision(calls=(DriverCall("malformed", "get_hold", arguments),), assistant_text=summary))
    original = run_witness(task, loaded, ScriptedDriver(steps), loaded.seed_db, tmp_path / "original.db", policy_doc="")
    env_ref = RunEnvironment(bp.bundle_digest, bp.seed_digest, loaded.policy_role)
    trial = trial_from_episode(original, trial_index=0, split="train", env_digest=bp.bundle_digest, seed_digest=bp.seed_digest)
    run_dir = tmp_path / "run_bundle"
    meta = RunMeta(
        run_kind="eval", model_id=original.policy.model_id, driver_id=original.policy.driver_id,
        max_turns=original.policy.max_turns, split="train", taskset_kind="task_dataset",
        taskset_digest=sha256(b"surrogate-test"), environments={bp.domain_id: env_ref},
        trial_count=1, scored_count=1, abstain_count=0,
    )
    write_run_bundle(run_dir, meta, [trial])
    archived = load_run_bundle(run_dir).trials[0]
    result = run_witness(task, loaded, replay_driver(archived), loaded.seed_db, tmp_path / "replay.db", policy_doc="")
    assert restore_raw_text(archived, "final_text") == original.final_text == result.final_text == raw
    assert result.turns == original.turns
    assert original.axes.format_ok is result.axes.format_ok is (not invalid)
    assert original.reward == archived["reward"] == result.reward == float(not invalid)
    assert original.episode_id == result.episode_id
    if not invalid:
        assert archived["final_text"] == raw
        assert original.episode_id == sha256(canonical_json_bytes(original.to_public_view()))


def test_unused_recovery_reader_scopes_preserved_in_audit(order_bundle, tmp_path: Path) -> None:
    loaded = order_bundle
    args = _refund_args(loaded)[-1]
    _, before, after, changes, receipt = _probe_refund(loaded, tmp_path, args)
    normal = ProcessSpec("normal_write", ("issue_refund",), expected_write_counts={"issue_refund": 1})
    post_proc, pre_proc = bind_fault_recovery(loaded, before, after, list(changes), normal, args)
    post_proc = replace(post_proc, absent_match_keys={})
    _, disc = _order_discovery(loaded, args["order_id"])
    read_args = before[0][0]["arguments"]
    tasks, witnesses = [], {}
    for mode, proc in (("post_commit_drop", post_proc), ("pre_commit_drop", pre_proc)):
        rule = FaultRule("issue_refund", 1, mode, loaded.timeout_code, loaded.timeout_message)
        bp = replace(_case(loaded, proc, args, changes, recovery=(rule,)), task_id=f"unused-scope-{mode}")
        steps = [*disc, call("issue_refund", args, 4), call("get_refund_by_key", read_args, 5)]
        if mode == "pre_commit_drop":
            steps.append(call("issue_refund", args, 6))
        ep = run_witness(compile_blueprint(bp, loaded), loaded, ScriptedDriver([*steps, answer(receipt)]),
                         loaded.seed_db, tmp_path / f"{mode}.db", policy_doc=loaded.spec_pack.policy_text())
        assert ep.reward == 1.0
        tasks.append(bp)
        witnesses[bp.task_id] = ep.to_public_view()
    assert not tasks[0].process_spec.absent_match_keys
    assert "list_refunds" in tasks[1].process_spec.absent_match_keys
    result = automated_audit(tasks, witnesses, {loaded.spec_pack.domain_id: loaded})
    assert result["passed"] == result["count"] == 2, result["failures"]


def test_composite_insert_retains_supplied_pk_and_rejects_sibling(tmp_path: Path) -> None:
    root = tmp_path / "bundle"
    (root / "seed").mkdir(parents=True)
    with closing(sqlite3.connect(root / "seed" / "seed.db")) as db, db:
        db.executescript("""
            CREATE TABLE parents(id TEXT PRIMARY KEY);
            INSERT INTO parents VALUES ('A'), ('B');
            CREATE TABLE lines(parent_id TEXT REFERENCES parents, seq INTEGER, qty INTEGER,
                               PRIMARY KEY(parent_id, seq));
        """)
    entities = (EntitySpec("REQ-A", "parents", ("id",), "Parents", "test"),
                EntitySpec("REQ-B", "lines", ("parent_id", "seq"), "Lines", "test"))
    append = {"parent_id": {"type": "string"}, "qty": {"type": "integer"}}
    properties = {"append_line": append, "edit_line": append | {"seq": {"type": "integer"}}}
    tools = (
        ToolContract("list_parents", "list_parents", {"type": "object", "properties": {}, "required": []},
                     {"type": "object"}, False, (), ()),
        *(ToolContract(name, name, {"type": "object", "properties": props, "required": list(props)},
                       {"type": "object"}, True, (), ("lines",)) for name, props in properties.items()),
    )
    service_src = """
from contextlib import closing
from pathlib import Path
import sqlite3
from foundry_v2.snapshot import backup_sqlite
from foundry_v2.spec_pack import load_spec_pack
from foundry_v2.types import success_observation

class Service:
    def __init__(self, seed, work):
        self.seed, self.work = seed, work
        self.pack = load_spec_pack(Path(__file__).resolve().parents[1] / "spec_pack.json")
    def reset(self, start):
        backup_sqlite(self.seed, self.work)
        return start or {"clock_utc": self.pack.clock_utc}
    def tools(self):
        return tuple({key: getattr(tool, key) for key in ("name", "description", "input_schema", "output_schema")}
                     for tool in self.pack.tools)
    def invoke(self, name, args):
        with closing(sqlite3.connect(self.work)) as db, db:
            if name == "list_parents":
                rows = [{"id": row[0]} for row in db.execute("SELECT id FROM parents ORDER BY id")]
                return success_observation({"parents": rows})
            if name == "append_line":
                db.execute("INSERT INTO lines SELECT :parent_id, COALESCE(MAX(seq), 0) + 1, :qty "
                           "FROM lines WHERE parent_id = :parent_id", args)
            else:
                db.execute("UPDATE lines SET qty = :qty WHERE parent_id = :parent_id AND seq = :seq", args)
        return success_observation({"ok": True})
    def close(self):
        pass
build_environment = Service
"""
    write_env_package(root, replace(example_pack(), entities=entities, tools=tools), runtime_files={"service.py": service_src})
    loaded = load_env_package(root)
    args = {"parent_id": "A", "qty": 2}
    final = tmp_path / "probe.db"
    with closing(loaded.env_factory(final)) as env:
        env.reset(None)
        assert env.invoke("append_line", args)["ok"]
    changes = diff_sqlite(loaded.seed_db, final, loaded.primary_keys)
    rules, state = obligations(loaded, changes, creation_args={("lines", ("A", 1)): args})
    assert rules[0].allowed_pks is None
    assert state[0] == RowMatch("lines", args, {}, new=True)
    pattern = ("write:append_line",)
    bp = replace(blueprint(loaded, mode="normal_write"), instruction="Append 2 units to the first parent and report the request.",
                 primary_entities=("warehouse_fixture/parents/A",), allowed_writes=rules, state_assertions=state,
                 tool_subgraph=("append_line",), policy_ids=(), read_write_pattern=pattern,
                 signature_4d=(frozenset({"append_line"}), pattern, "l1_direct", "L1"),
                 process_spec=ProcessSpec("normal_write", ("append_line",), expected_write_counts={"append_line": 1}),
                 output_spec=OutputSpec("completed", entity_id_literal="request"))

    def admit(case, parent):
        return screen_task(case, loaded, lambda: ScriptedDriver([call("list_parents", {}, 0),
                                                               call("append_line", args | {"parent_id": parent}, 1),
                                                               answer("request")]))

    good = admit(bp, "A")
    assert good.rejection is None
    assert good.mutations["state.wrong_parent.0"] and good.mutations["state.extra_insert.0"]
    wrong_parent = admit(bp, "B")
    assert wrong_parent.episode.reward == 0 and not wrong_parent.episode.axes.state_ok
    weak = replace(bp, state_assertions=(replace(state[0], where={"qty": 2}), state[1]))
    assert admit(weak, "A").rejection == "teacher:open_insert_scope"


@pytest.mark.parametrize("domain,writer,expected", [
    ("warehouse_ops", "reserve_stock", {"movements", "reservations"}),
    ("warehouse_ops", "start_transfer", {"movements", "transfers"}),
    ("order_ops", "create_shipment", {"shipments"}),
    ("order_ops_v3", "create_shipment", {"shipments"}),
    ("library_ops", "checkout_copy", {"loans"}),
    ("library_ops", "place_hold", {"holds"}),
])
def test_open_insert_tables_follow_the_creating_mount_call(tmp_path: Path, domain, writer, expected) -> None:
    loaded = load_env_package(MOUNTS / domain)
    with closing(open_readonly_sqlite(loaded.seed_db)) as db:
        if domain == "warehouse_ops":
            eligible = list(db.execute("""
                SELECT s.warehouse_id, s.sku_id FROM stock s JOIN warehouses w USING(warehouse_id)
                JOIN skus k USING(sku_id) WHERE w.status='active' AND k.status='active'
                AND on_hand-reserved_qty-safety_floor >= 1 ORDER BY s.warehouse_id, s.sku_id
            """))
            if writer == "reserve_stock":
                args = dict(eligible[0])
            else:
                source, target = next((a, b) for a in eligible for b in eligible
                                      if a["sku_id"] == b["sku_id"] and a["warehouse_id"] != b["warehouse_id"])
                args = {"sku_id": source["sku_id"], "source_warehouse_id": source["warehouse_id"],
                        "destination_warehouse_id": target["warehouse_id"]}
            args |= {"qty": 1, "request_key": f"round-two-{writer}"}
        elif domain == "library_ops":
            args = dict(db.execute("""
                SELECT m.member_id, c.copy_id FROM members m CROSS JOIN copies c
                JOIN branches b ON b.branch_id=c.branch_id WHERE c.status='available' AND c."condition"='good'
                AND b.status='active' AND m.status='active' AND m.unpaid_fines_cents <= 1000
                AND m.max_active_loans > (SELECT count(*) FROM loans WHERE member_id=m.member_id AND status='active')
                ORDER BY m.member_id, c.copy_id LIMIT 1
            """).fetchone())
            if writer == "checkout_copy":
                args["loan_days"] = 14
        else:
            args = dict(db.execute("""
                SELECT o.order_id FROM orders o JOIN customers c USING(customer_id)
                WHERE o.status='paid' AND c.account_status='active'
                AND NOT EXISTS (SELECT 1 FROM shipments s WHERE s.order_id=o.order_id)
                ORDER BY o.order_id LIMIT 1
            """).fetchone()) | {"carrier": "Parcel Service", "tracking_code": "ROUND-TWO-TRACKING"}
    final = tmp_path / "result.db"
    with closing(loaded.env_factory(final)) as env:
        env.reset(None)
        result = env.invoke(writer, args)
        assert result["ok"], result
    changes = diff_sqlite(loaded.seed_db, final, loaded.primary_keys)
    creators = {(c.table, c.pk): args for c in changes if c.op == "insert"}
    rules, _ = obligations(loaded, changes, creation_args=creators)
    assert {rule.table for rule in rules if rule.allowed_pks is None} == expected


@pytest.mark.parametrize("mode", ["pre_commit_drop", "post_commit_drop"])
def test_refund_admission_requires_discriminating_readback(order_bundle, tmp_path: Path, mode) -> None:
    loaded = order_bundle
    args = _refund_args(loaded)[-1]
    _, _, _, changes, receipt = _probe_refund(loaded, tmp_path, args)
    lookup = {"order_id": args["order_id"]}
    with closing(loaded.env_factory(tmp_path / "order.db")) as env:
        env.reset(None)
        old = env.invoke("get_order", lookup)["data"]
    projected = {"status": old["status"] if mode == "post_commit_drop" else "impossible-status"}
    process = ProcessSpec(mode, ("issue_refund",), ("get_order",), {"issue_refund": 1},
                          {"get_order": projected}, {"get_order": lookup}, expected_retry_args=args)
    fault = FaultRule("issue_refund", 1, mode, loaded.timeout_code, loaded.timeout_message)
    case = _case(loaded, process, args, changes, recovery=(fault,))
    _, disc = _order_discovery(loaded, args["order_id"])
    steps = [*disc, call("issue_refund", args, 4), call("get_order", lookup, 5)]
    if mode == "pre_commit_drop":
        steps.append(call("issue_refund", args, 6))
    assert check_static(case, loaded, loaded.seed_db) is None
    result = screen_task(case, loaded, lambda: ScriptedDriver([*steps, answer(receipt)]))
    assert result.rejection == "teacher:unverified_recovery"


def test_refund_open_scope_and_receipt_query_must_be_bound(order_bundle, tmp_path: Path) -> None:
    loaded = order_bundle
    args = _refund_args(loaded)[-1]
    final, before, after, changes, _ = _probe_refund(loaded, tmp_path, args)
    base = ProcessSpec("normal_write", ("issue_refund",), expected_write_counts={"issue_refund": 1})
    bp = _case(loaded, base, args, changes)
    assert check_static(bp, loaded, loaded.seed_db) is None
    for assertions in (tuple(a for a in bp.state_assertions if not isinstance(a, AggregateCheck)),
                       tuple(replace(a, where={}, expected={}, references=()) if isinstance(a, RowMatch) else a
                             for a in bp.state_assertions)):
        bad = replace(bp, state_assertions=assertions)
        assert check_static(bad, loaded, loaded.seed_db) == "open_insert_scope"
    for query in ({"table": "refunds", "column": "reason", "where": {}},
                  bp.output_spec.entity_id_query | {"column": "reason"}):
        bad = replace(bp, output_spec=replace(bp.output_spec, entity_id_query=query))
        assert check_static(bad, loaded, loaded.seed_db) == "entity_query"

    # A real response can omit the request key when the lookup arguments already establish it.
    read, observation = after[0]
    redacted = {k: v for k, v in observation["data"].items() if k != "request_key"}
    post, pre = bind_fault_recovery(loaded, before[:1], [(read, success_observation(redacted))], list(changes), base, args)
    for mode in (pre, post):
        assert mode.absent_match_keys["get_refund_by_key"]["request_key"] == args["request_key"]
    assert pre.commit_identity_keys["get_refund_by_key"]["request_key"] == args["request_key"]

    compiled = compile_blueprint(bp, loaded)
    with closing(sqlite3.connect(final)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        line = next(c.after for c in changes if c.table == "refund_items")
        other = db.execute("SELECT item_id FROM order_items WHERE order_id = ? AND item_id <> ?",
                           (args["order_id"], args["item_id"])).fetchone()[0]
        db.execute("INSERT INTO refund_items VALUES (?, ?, ?, ?, ?)",
                   ("extra-line-r2", line["refund_id"], other, 1, line["amount_cents"]))
    with closing(open_readonly_sqlite(final)) as db:
        assert not compiled.state_check(db)[0]


def test_open_insert_receipt_cannot_bind_to_a_seeded_refund(order_bundle, tmp_path: Path) -> None:
    loaded = order_bundle
    args = _refund_args(loaded)[-1]
    final, _, _, changes, receipt = _probe_refund(loaded, tmp_path, args)
    base = ProcessSpec("normal_write", ("issue_refund",), expected_write_counts={"issue_refund": 1})
    bp = _case(loaded, base, args, changes)
    archived_id = "nqm-refund-001"
    with closing(open_readonly_sqlite(loaded.seed_db)) as db:
        archived = dict(db.execute("SELECT order_id, request_key FROM refunds WHERE refund_id = ?", (archived_id,)).fetchone())

    _, disc = _order_discovery(loaded, args["order_id"])
    def screen(task, entity):
        return screen_task(task, loaded, lambda: ScriptedDriver([*disc, call("issue_refund", args, 4), answer(entity)]))

    assert screen(bp, receipt).rejection is None
    assert not screen(bp, archived_id).episode.axes.output_ok
    with closing(open_readonly_sqlite(final)) as db:
        assert not compile_blueprint(bp, loaded).output_check(json.loads(answer(archived_id).final_text), db)[0]
    altered = replace(bp.output_spec, entity_id_query=bp.output_spec.entity_id_query | {"where": archived})
    wrong = replace(bp, output_spec=altered)
    assert screen(wrong, archived_id).rejection == "static:entity_query"
    with pytest.raises(ValueError, match="output"):
        compile_blueprint(wrong, loaded)
    # Even a selector attached to one new RowMatch must match no seed rows.
    seeded_assertion = replace(wrong, state_assertions=tuple(
        replace(a, where=archived) if isinstance(a, RowMatch) and a.new and a.table == "refunds" else a
        for a in bp.state_assertions))
    assert check_static(seeded_assertion, loaded, loaded.seed_db) == "entity_query"

    explicit = replace(wrong, instruction=bp.instruction.replace("Report the receipt.", "Report the prior keyboard switch receipt."),
                       output_spec=replace(altered, existing_output_entity=True))
    assert decode_artifact(encode_artifact(explicit)) == explicit
    assert screen(explicit, archived_id).rejection is None
    assert not screen(explicit, receipt).episode.axes.output_ok


@pytest.mark.parametrize("literal", ["nqm-refund-001", "nqm-refund-line-003", "previous-receipt-alias"])
def test_open_insert_seeded_literal_requires_existing_entity_opt_in(order_bundle, tmp_path: Path, literal: str) -> None:
    mount = tmp_path / "mount"
    shutil.copytree(order_bundle.bundle_dir, mount)
    with closing(sqlite3.connect(mount / "seed" / "seed.db")) as db, db:
        db.executescript("""
            ALTER TABLE refunds ADD COLUMN receipt_alias TEXT;
            CREATE UNIQUE INDEX receipt_alias ON refunds(receipt_alias);
            UPDATE refunds SET receipt_alias='previous-receipt-alias' WHERE refund_id='nqm-refund-001';
        """)
    write_env_manifest(mount)
    loaded = load_env_package(mount)
    args = _refund_args(loaded)[-1]
    _, _, _, changes, _ = _probe_refund(loaded, tmp_path, args)
    process = ProcessSpec("normal_write", ("issue_refund",), expected_write_counts={"issue_refund": 1})
    base = _case(loaded, process, args, changes)
    bp = replace(base, output_spec=OutputSpec("completed", entity_id_literal=literal),
                 instruction=base.instruction.replace("Report the receipt.", "Report the requested reference."))
    bp = decode_artifact(encode_artifact(bp))

    _, disc = _order_discovery(loaded, args["order_id"])
    def screen(case):
        return screen_task(case, loaded, lambda: ScriptedDriver([
            *disc, call("issue_refund", args, 4), answer(case.output_spec.entity_id_literal),
        ]))

    assert screen(bp).rejection == "static:entity_query"
    with pytest.raises(ValueError, match="output"):
        compile_blueprint(bp, loaded)
    assert screen(replace(bp, output_spec=replace(bp.output_spec, existing_output_entity=True))).rejection is None
    unrelated = replace(bp, output_spec=OutputSpec("completed", entity_id_literal=args["order_id"]))
    assert screen(unrelated).rejection is None


def test_existing_output_query_keeps_seed_identity_when_selector_moves(order_bundle, tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    shutil.copytree(order_bundle.bundle_dir, mount)
    with closing(sqlite3.connect(mount / "seed" / "seed.db")) as db, db:
        db.executescript("""
            CREATE TRIGGER rotate_source BEFORE INSERT ON refunds
            WHEN NEW.request_key = 'keyboard-switch-check'
            BEGIN
                UPDATE refunds SET request_key = 'archived-keyboard-switch-check'
                WHERE refund_id = 'nqm-refund-001' AND request_key = NEW.request_key;
            END;
        """)
    write_env_manifest(mount)
    loaded = load_env_package(mount)
    args = _refund_args(loaded)[-1] | {"request_key": "keyboard-switch-check"}
    final, _, _, changes, receipt = _probe_refund(loaded, tmp_path, args)
    process = ProcessSpec("normal_write", ("issue_refund",), expected_write_counts={"issue_refund": 1})
    query = {"table": "refunds", "column": "refund_id", "where": {"request_key": args["request_key"]}}
    output = OutputSpec("completed", entity_id_query=query, existing_output_entity=True)
    base = _case(loaded, process, args, changes, output=output)
    bp = replace(base, instruction=base.instruction.replace(
        "Report the receipt.", "Report the refund ID that held the keyboard switch reference before the operation."))
    with closing(open_readonly_sqlite(final)) as db:
        assert db.execute("SELECT refund_id FROM refunds WHERE request_key = ?", (args["request_key"],)).fetchone()[0] == receipt
    _, disc = _order_discovery(loaded, args["order_id"])
    for entity, passes in (("nqm-refund-001", True), (receipt, False)):
        result = screen_task(bp, loaded, lambda entity=entity: ScriptedDriver([*disc, call("issue_refund", args, 4), answer(entity)]))
        assert (result.rejection is None) is passes
        assert result.episode.axes.output_ok is passes
    ambiguous = replace(bp, output_spec=replace(output, entity_id_query=query | {"where": {"reason": "damaged"}}))
    assert check_static(ambiguous, loaded, loaded.seed_db) == "missing_output_entity"
    with pytest.raises(ValueError, match="one non-null ID"):
        compile_blueprint(ambiguous, loaded)


def test_strict_policy_provenance_uses_the_delivered_prompt(order_bundle) -> None:
    loaded = order_bundle
    target, writer = "returns/clause-copy.md", "write_return_note"
    policy = loaded.spec_pack.policies[0]
    pattern = (f"write:{writer}",)
    bp = replace(blueprint(loaded, mode="normal_write"),
                 instruction=f"Copy the exact title of policy {policy.policy_id} to {target}.",
                 primary_entities=(target,), policy_ids=(), tool_subgraph=(writer,), read_write_pattern=pattern,
                 signature_4d=(frozenset({writer}), pattern, "l1_direct", "L1"), allowed_writes=(), state_assertions=(),
                 process_spec=ProcessSpec("normal_write", (writer,), expected_write_counts={writer: 1}),
                 output_spec=OutputSpec("completed", entity_id_literal="copy"), reset_start=None,
                 allowed_workspace_writes=(WorkspaceRule(target, frozenset({"insert"})),),
                 workspace_assertions=(WorkspaceMatch(target, exact=policy.title),))
    steps = [call(writer, {"path": target, "content": policy.title}, 1), answer("copy")]
    default = screen_task(bp, loaded, lambda: ScriptedDriver(steps))
    assert default.rejection is None and policy.title in default.episode.system_prompt
    task = compile_blueprint(bp, loaded)
    assert prune_witness(task, loaded, default.episode).reward == 1.0
    brief = brief_system_prompt(bp, loaded)
    omitted = screen_task(bp, loaded, lambda: ScriptedDriver(steps), system_prompt=brief)
    assert omitted.episode.system_prompt == brief and policy.title not in brief
    assert omitted.rejection == "teacher:argument_provenance"
    with pytest.raises(ValueError, match="public operand provenance"):
        prune_witness(task, loaded, omitted.episode)


def test_document_pruning_preserves_public_typed_operands(order_bundle, tmp_path: Path) -> None:
    loaded = order_bundle
    source = "returns/maya-north-hub-resolution.md"
    target = "returns/round-three-copy.md"
    title = "USB-C Hub resolution"
    with closing(loaded.env_factory(tmp_path / "read.db")) as env:
        env.reset(None)
        body = env.invoke("read_workspace_doc", {"path": source})["data"]["content"]
        listing = env.invoke("list_workspace_docs", {"query": title})["data"]
    assert [row["path"] for row in listing["docs"]] == [source]
    assert len(body) == 229 and body not in listing["docs"][0].values()
    writer = "write_return_note"
    pattern = (f"write:{writer}",)
    bp = replace(blueprint(loaded, mode="normal_write"),
                 instruction=f'Find the document titled "{title}", copy its exact contents to {target}, and report the copy.',
                 primary_entities=(target,), policy_ids=(), tool_subgraph=(writer,), read_write_pattern=pattern,
                 signature_4d=(frozenset({writer}), pattern, "l1_direct", "L1"), allowed_writes=(), state_assertions=(),
                 process_spec=ProcessSpec("normal_write", (writer,), expected_write_counts={writer: 1}),
                 output_spec=OutputSpec("completed", entity_id_literal="copy"), reset_start=None,
                 allowed_workspace_writes=(WorkspaceRule(target, frozenset({"insert"})),),
                 workspace_assertions=(WorkspaceMatch(target, exact=body),))
    steps = [call("list_workspace_docs", {"query": title}, 1), call("read_workspace_doc", {"path": source}, 2),
             call(writer, {"path": target, "content": body}, 3),
             answer("copy")]
    task = compile_blueprint(bp, loaded)
    original = run_witness(task, loaded, ScriptedDriver(steps), loaded.seed_db, tmp_path / "orig.db", policy_doc="")
    pruned = prune_witness(task, loaded, original)
    assert pruned.reward == 1 and pruned.turns == original.turns
    assert screen_task(bp, loaded, lambda: replay_driver(pruned)).rejection is None
    for deleted in (steps[1:], [steps[0], *steps[2:]]):
        without_source = screen_task(bp, loaded, lambda deleted=deleted: ScriptedDriver(deleted))
        assert without_source.rejection == "teacher:argument_provenance"

    discover, read, write, done = original.turns
    sourced = replace(read.calls[0], observation=success_observation({"content": body, "count": 7, "checked": True}))
    nested = replace(write.calls[0], arguments={"path": target, "operands": [body, {"count": 7.0, "checked": True}]})
    typed = replace(original, turns=(discover, replace(read, calls=(sourced,)), replace(write, calls=(nested,)), done))
    assert missing_provenance(typed, loaded.write_tools) == set()
    same_turn = replace(typed, turns=(discover, replace(read, calls=(sourced, nested)), done))
    assert missing_provenance(same_turn, loaded.write_tools) == {body, "7.0", "true"}
    wrong_type = replace(sourced, observation=success_observation({"content": body, "count": 7, "checked": 1}))
    changed = replace(typed, turns=(discover, replace(read, calls=(wrong_type,)), *typed.turns[2:]))
    assert missing_provenance(changed, loaded.write_tools) == {"true"}

    clock = "2026-03-19T12:00:00Z"
    policy = loaded.spec_pack.policy_text(clock)
    fixed = replace(bp, instruction=f"Copy the full policy into {target} and report the copy.", reset_start={"clock_utc": clock},
                    workspace_assertions=(WorkspaceMatch(target, exact=policy),))
    verdict = screen_task(fixed, loaded, lambda: ScriptedDriver([call(writer, {"path": target, "content": policy}, 1), answer("copy")]))
    assert verdict.rejection is None and policy in verdict.episode.system_prompt
    assert prune_witness(compile_blueprint(fixed, loaded), loaded, verdict.episode).reward == 1


def test_short_numeric_seed_ids_have_whole_token_boundaries(tmp_path: Path) -> None:
    path = tmp_path / "seed.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("CREATE TABLE sample(id INTEGER PRIMARY KEY); INSERT INTO sample VALUES (7), (17);")
    keys = {"sample": ("id",)}
    assert seed_id_values(path, keys) == {"7", "17"}
    assert leaked_internal_ids("Use ID 7.", path, keys) == {"7"}
    assert leaked_internal_ids("Use ID 17.", path, keys) == {"17"}
    assert not leaked_internal_ids("Use SKU-7 or quantity 17.5.", path, keys)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e400", '"\\ud800"', '"\udfff"'])
def test_invalid_json_model_output_is_a_serializable_format_failure(tmp_path: Path, literal) -> None:
    loaded = make_bundle(tmp_path / "env")
    bp = blueprint(loaded, mode="normal_write")
    bp = replace(bp, output_spec=replace(bp.output_spec, summary_facts={"nested": {"value": "valid"}}))
    task = compile_blueprint(bp, loaded)
    base = answer().final_text
    bad = base[:-1] + ',"summary_facts":{"nested":{"value":' + literal + "}}}"
    assert parse_neutral_output(bad, allow_extended=True)[0] is None
    driver = ScriptedDriver([call("reserve", ARGS, 1), DriverDecision(final_text=bad)])
    record = run_witness(task, loaded, driver, loaded.seed_db, tmp_path / "result.db", policy_doc="")
    assert record.reward == 0 and record.disposition == "verified_failure"
    assert record.axes and record.axes.state_ok and not record.axes.format_ok
    assert len(record.episode_id) == 64
    assert parse_neutral_output(base[:-1] + ',"summary_facts":{"nested":{"value":"valid"}}}',
                                allow_extended=True)[0] is not None


def test_parent_keyed_refusal_uses_observed_lines(order_bundle) -> None:
    loaded = order_bundle
    pool = ProvenanceEntityPool(loaded.spec_pack, build_static_mechanism_graph(loaded).tables)
    factory = make_public_env_factory(loaded, InvocationBudget())
    pool.bootstrap(factory)
    source = BoundaryCandidateSource(pool, environment_identity(loaded))
    family = next(f for f in source.generate(SynthesisRequest(), factory, random.Random(0))
                  if f.members[0].changed_variable == "quantity"
                  and "get_refund_by_key" in {call.tool_name for g in f.members[1].turn_groups for call in g.calls})
    _, trusted, refused, episode, _ = ground_candidate(family, family.members[1], loaded, loaded, compile_blueprint, _screen)
    assert episode.reward == 1.0 and refused.output_spec.expected_status == "refused"
    assert trusted.isolated_refusal_probe is not None
    assert trusted.isolated_refusal_probe.error_code == "orders.refund_quantity"
    process = replace(refused.process_spec, required_fact_groups=({"get_refund_by_key": []},), required_fact_keys=())
    assert check_static(replace(refused, process_spec=process), loaded, loaded.seed_db) == "process_schema"


@pytest.mark.parametrize("mode", ["pre_commit_drop", "post_commit_drop"])
def test_recovered_writes_follow_commit_order_and_preserve_retry_operands(order_bundle, tmp_path: Path, mode) -> None:
    loaded = order_bundle
    args = _refund_args(loaded)[-1]
    _, before, after, changes, receipt = _probe_refund(loaded, tmp_path, args)
    refund, note = "issue_refund", "update_customer_note"
    with closing(open_readonly_sqlite(loaded.seed_db)) as db:
        customer = db.execute("SELECT customer_id FROM orders WHERE order_id=?", (args["order_id"],)).fetchone()[0]
    note_args = {"customer_id": customer, "note": "Refund reviewed by the desk."}
    normal = ProcessSpec("normal_write", (refund, note), expected_write_counts={refund: 1, note: 1})
    post, pre = bind_fault_recovery(loaded, before, after, list(changes), normal, args)
    proof = post if mode == "post_commit_drop" else pre
    target = ToolTarget(refund, {"request_key": args["request_key"]})
    rule = FaultRule(refund, 1, mode, loaded.timeout_code, loaded.timeout_message, arguments=target.arguments)
    recover = FaultRecovery(mode, target, proof.read_tools, proof.commit_match_keys, proof.absent_match_keys,
                            proof.decisive_read_fields, proof.absent_error_codes, proof.commit_identity_keys)
    process = replace(normal, read_tools=proof.read_tools, fault_recoveries=(recover,))
    final = tmp_path / "ordered.db"
    with closing(loaded.env_factory(final)) as env:
        env.reset(None)
        assert env.invoke(refund, args)["ok"] and env.invoke(note, note_args)["ok"]
    changes = diff_sqlite(loaded.seed_db, final, loaded.primary_keys)
    email, disc = _order_discovery(loaded, args["order_id"])
    bp = _case(loaded, process, args, changes, recovery=(rule,),
               instruction=f"Refund 1 damaged item on the delivered order for customer {email} under {args['request_key']}. "
                           f"Then update that customer with the note {note_args['note']} Report the receipt.")
    r = call(refund, args, 4)
    read = call("get_refund_by_key", before[0][0]["arguments"], 5)
    update = call(note, note_args, 7)
    recovered = [*disc, r, read, r] if mode == "pre_commit_drop" else [*disc, r, read]
    acceptable = screen_task(bp, loaded, lambda: ScriptedDriver([*recovered, update, answer(receipt)]))
    assert acceptable.rejection is None, acceptable
    reverse = [*disc, r, read, update, r] if mode == "pre_commit_drop" else [*disc, update, r, read]
    rejected = screen_task(bp, loaded, lambda: ScriptedDriver([*reverse, answer(receipt)]))
    assert rejected.episode.axes and not rejected.episode.axes.process_ok
    assert "write order" in rejected.rejection
    wildcard = replace(recover, target=replace(target, arguments={}))
    assert check_static(replace(bp, process_spec=replace(process, fault_recoveries=(wildcard,))),
                        loaded, loaded.seed_db) == "process_schema"
    if mode == "pre_commit_drop":
        retry = call(refund, args | {"reason": "changed_mind"}, 6)
        rejected = screen_task(bp, loaded, lambda: ScriptedDriver([*disc, r, read, retry, update, answer(receipt)]))
        assert "changed the write operands" in rejected.rejection


def test_override_workspace_is_bound_in_static_check_and_replay(order_bundle, tmp_path: Path) -> None:
    loaded = order_bundle
    args = _refund_args(loaded)[-1]
    _, _, _, changes, receipt = _probe_refund(loaded, tmp_path, args)
    base = ProcessSpec("normal_write", ("issue_refund",), expected_write_counts={"issue_refund": 1})
    bp = _case(loaded, base, args, changes)
    override, workspace = tmp_path / "other.db", tmp_path / "seed_workspace"
    backup_sqlite(loaded.seed_db, override)
    backup_workspace(loaded.seed_workspace, workspace)
    bp = replace(bp, seed_digest=sha256(override.read_bytes()),
                 seed_override_path=seed_override_relpath(override, loaded.bundle_dir),
                 effective_workspace_digest=workspace_digest(workspace))
    assert decode_artifact(encode_artifact(bp)) == bp
    assert check_static(replace(bp, effective_workspace_digest=None), loaded, override) == "blueprint_schema"
    assert check_static(bp, loaded, override) is None
    task = compile_blueprint(bp, loaded)
    steps = [call("issue_refund", args, 1), answer(receipt)]
    alias_dir = tmp_path / "aliases"
    alias_dir.mkdir()
    alias = alias_dir / override.name
    alias.symlink_to(override)
    episode = run_witness(task, loaded, ScriptedDriver(steps), alias, tmp_path / "valid.db", policy_doc="")
    assert episode.reward == 1.0
    doc = next(workspace.rglob("*.md"))
    doc.write_text(doc.read_text() + "\nChanged after compilation.", encoding="utf-8")
    assert check_static(bp, loaded, override) == "blueprint_schema"
    with pytest.raises(ValueError, match="effective seed or workspace"):
        run_witness(task, loaded, replay_driver(episode), alias, tmp_path / "stale.db", policy_doc="")
