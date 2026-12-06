"""Production discovery and verifier controls on the two mounted development bundles."""

import json
import random
from collections import Counter
from contextlib import closing
from dataclasses import replace
from functools import partial
from itertools import chain, pairwise
from pathlib import Path

import pytest
from scripts.check_architecture import STMT_LIMITS, _violations, audit
from scripts.eval_local_qwen import _generated_episodes

from foundry_v2.env_gen.loader import episode_workspace, load_env_package
from foundry_v2.env_gen.mechanism_graph import (
    build_static_mechanism_graph,
    compare_static_mechanisms,
    verify_static_rename_invariance,
)
from foundry_v2.episodes import PolicyTurn, TurnCall
from foundry_v2.proxy import LedgerEntry
from foundry_v2.rsi.diagnose import DeficitSpec
from foundry_v2.runner import DriverCall, DriverDecision, ScriptedDriver, build_system_prompt
from foundry_v2.snapshot import RowChange, diff_sqlite, diff_workspace, open_readonly_sqlite
from foundry_v2.task_gen import pipeline
from foundry_v2.task_gen.admission import capture, ground_candidate, witness_driver
from foundry_v2.task_gen.boundaries import CLOCK
from foundry_v2.task_gen.diversity import (
    Selection,
    factor_pairs,
    freeze_feasible_factor_pairs,
    refill_selection,
    select_families,
    split_tasks,
)
from foundry_v2.task_gen.explore import ExploreCandidateSource, operations, provisional_family
from foundry_v2.task_gen.pool import ProvenanceEntityPool, event_time, merge_calls
from foundry_v2.task_gen.public_env import InvocationBudget, environment_identity, make_public_env_factory
from foundry_v2.task_gen.topology import (
    Execution,
    causal_links,
    compare_dynamic_topologies,
    extract_dynamic_topologies,
    verify_topology_rename_invariance,
)
from foundry_v2.task_spec import SynthesisRequest, compile_blueprint, load_task_dataset, screen_task
from foundry_v2.task_spec.contracts import CallStep, CandidateFamily, CandidateTrusted, read_artifacts
from foundry_v2.task_spec.replay import leaked_internal_ids, missing_provenance, run_witness, seed_id_values
from foundry_v2.types import canonical_json_bytes, success_observation

ROOT = Path(__file__).resolve().parents[1]
ORDER = "order_ops_v3"
WAREHOUSE = "warehouse_ops_v4"


@pytest.fixture(scope="module")
def public_pools():
    result = {}
    for name in (ORDER, WAREHOUSE):
        loaded = load_env_package(ROOT / ".artifacts/envs" / name)
        pool = ProvenanceEntityPool(loaded.spec_pack, build_static_mechanism_graph(loaded).tables)
        factory = make_public_env_factory(loaded, InvocationBudget())
        pool.bootstrap(factory)
        result[name] = loaded, pool, factory
    return result


@pytest.fixture(scope="module")
def discoveries(tmp_path_factory):
    results = {}
    for name in (ORDER, WAREHOUSE):
        loaded = load_env_package(ROOT / ".artifacts/envs" / name)
        out = tmp_path_factory.mktemp(name) / "discovery"
        budget = InvocationBudget()
        summary = pipeline.run_pipeline(loaded, out, budget=budget)
        assert summary == pipeline.verify_snapshot(out)
        assert budget.total == summary["invocations"] == sum(summary["by_phase"].values())
        assert summary["llm_calls"] == summary["llm_tokens"] == 0
        assert set(summary["by_phase"]) == {"pool", "explore", "boundaries", "replay", "verify"}
        assert budget.total <= 15_000
        results[name] = loaded, out, summary
    return results


def read_run(path):
    sampler = path / "sampler"
    families = {f.family_id: f for f in read_artifacts(sampler / "candidates.jsonl")}
    trusted = {m.member_id: m for m in read_artifacts(sampler / "candidates_trusted.jsonl")}
    tasks = {t.task_id: t for t in load_task_dataset(path).blueprints}
    assert set(trusted) == {m.member_id for f in families.values() for m in f.members}
    for f in families.values():
        assert f.schema_version == "candidate-family/1"
        assert all(trusted[m.member_id].schema_version == "candidate-trusted/1" for m in f.members)
        if f.source_kind == "boundary_twin":
            assert len(f.members) == 2
            assert sum(m.member_id in tasks for m in f.members) in (0, 2)
    return families, trusted, tasks


@pytest.mark.parametrize("name", [ORDER, WAREHOUSE])
def test_verified_public_families_and_exact_boundaries(discoveries, name, tmp_path):
    loaded, path, summary = discoveries[name]
    families, trusted, tasks = read_run(path)
    assert set(summary["write_tools"]) == loaded.write_tools
    assert summary["coverage"] >= .90 and summary["split_leakage"] == 0 and summary["pass_at_k"] == "unmeasured"
    seed_ids = seed_id_values(loaded.seed_db, loaded.primary_keys)
    boundaries = set()
    for fid in {bp.scenario_family for bp in tasks.values()}:
        family = families[fid]
        for member in family.members:
            bp = tasks[member.member_id]
            assert not leaked_internal_ids(bp.instruction, loaded.seed_db, loaded.primary_keys)
            assert not any(len(v) >= 4 and v.casefold() in bp.instruction.casefold() for v in seed_ids)
            episode, = _generated_episodes([bp], {name: loaded}, witness_driver(member, bp), tmp_path)
            assert episode.system_prompt == build_system_prompt(loaded.spec_pack.policy_text(member.reset_clock_utc))
            assert event_time(member.reset_clock_utc) >= event_time(member.metadata["chronology_floor_utc"])
            assert episode.disposition == "verified_success" and episode.reward == 1
            axes = episode.axes
            assert member.metadata["axes"] == [axes.state_ok, axes.collateral_ok, axes.process_ok, axes.output_ok] == [True] * 4
            assert not missing_provenance(episode, loaded.write_tools, seed_ids=seed_ids)
            assert all(ref.turn < ref.consumer_turn for ref in member.public_clue_sources)
            if member.expected_status == "refused":
                record = trusted[member.member_id]
                assert record.isolated_refusal_probe and record.isolated_refusal_probe.scoped_fact_checks
                assert not record.sql_diff and not record.workspace_diff and not record.fault_schedule
                assert all(c.tool_name not in loaded.write_tools for g in member.turn_groups for c in g.calls)
        if family.source_kind != "boundary_twin":
            continue
        inside, refusal = family.members
        assert inside.role == "just_inside" and refusal.role == "must_refuse"
        assert [g.calls for g in inside.turn_groups[:-1]] == [g.calls for g in refusal.turn_groups]
        probe = trusted[refusal.member_id].isolated_refusal_probe
        write, = inside.turn_groups[-1].calls
        assert write.tool_name == probe.tool_name
        if inside.changed_variable == CLOCK:
            assert inside.reset_clock_utc != refusal.reset_clock_utc
            assert abs(event_time(inside.reset_clock_utc) - event_time(refusal.reset_clock_utc)) == 1
            assert write.arguments == probe.arguments
        else:
            field = inside.changed_variable
            assert inside.reset_clock_utc == refusal.reset_clock_utc
            assert probe.arguments[field] == write.arguments[field] + 1
            assert inside.metadata["edge_direction"] == refusal.metadata["edge_direction"] == "upper"
            assert write.arguments | {field: probe.arguments[field]} == probe.arguments
            if name == WAREHOUSE:
                params = write.arguments.get("warehouse_id", write.arguments.get("source_warehouse_id")), write.arguments["sku_id"]
                with closing(open_readonly_sqlite(loaded.seed_db)) as db:
                    balance, = db.execute(
                        "SELECT on_hand - reserved_qty - safety_floor FROM stock WHERE warehouse_id = ? AND sku_id = ?",
                        params,
                    ).fetchone()
                assert write.arguments["qty"] == balance
            if write.tool_name == "start_transfer":
                assert "Match source stock" in tasks[inside.member_id].instruction
                assert "Match destination stock" in tasks[inside.member_id].instruction
        for member in family.members:
            bp = tasks[member.member_id]
            result = screen_task(bp, loaded, partial(witness_driver, member, bp), system_prompt=None)
            assert result.rejection is None and all(result.mutations.values()), result.rejection
        boundaries.add((write.tool_name, inside.changed_variable))
    assert boundaries >= (
        {("cancel_order", CLOCK), ("issue_refund", CLOCK), ("issue_refund", "quantity")}
        if name == ORDER else
        {("release_reservation", CLOCK), ("receive_transfer", CLOCK), ("reserve_stock", "qty"), ("start_transfer", "qty")})


def test_order_fault_recovery_replays_both_reads(discoveries):
    loaded, path, summary = discoveries[ORDER]
    assert summary["key_probes"]["pooled_replay_same:ok"] > 0
    assert summary["key_probes"]["pooled_replay_conflict:refused"] > 0
    families, _, tasks = read_run(path)
    checked = set()
    for bp in tasks.values():
        if not bp.fault_rules or bp.fault_rules[0].tool_name != "issue_refund":
            continue
        assert {"list_refunds", "get_refund_by_key"} <= set(bp.process_spec.read_tools)
        member = next(m for m in families[bp.scenario_family].members if m.member_id == bp.task_id)
        precommit = bp.process_spec.mode == "pre_commit_drop"
        slot = -2 if precommit else -1
        for name in ("list_refunds", "get_refund_by_key"):
            groups = list(member.turn_groups)
            groups[slot] = replace(groups[slot], calls=(CallStep(name, bp.process_spec.absent_match_keys[name]),))
            alternative = replace(member, turn_groups=tuple(groups))
            result = screen_task(bp, loaded, partial(witness_driver, alternative, bp), system_prompt=None)
            assert result.rejection is None and result.episode.axes.passed, result.rejection
            checked.add((bp.process_spec.mode, name))
    assert checked == {(mode, name) for mode in ("pre_commit_drop", "post_commit_drop")
                       for name in ("list_refunds", "get_refund_by_key")}


def test_quantity_upper_edge_uses_prior_receipt_for_same_item(discoveries):
    _, path, _ = discoveries[ORDER]
    families, trusted, tasks = read_run(path)
    historical = []
    for family in families.values():
        if family.source_kind != "boundary_twin" or family.members[0].changed_variable != "quantity":
            continue
        inside, outside = family.members
        write, = inside.turn_groups[-1].calls
        probe = trusted[outside.member_id].isolated_refusal_probe
        if probe.arguments["quantity"] <= write.arguments["quantity"]:
            continue
        item = probe.arguments["item_id"]
        previous = sum(line["quantity"] for step, data in probe.scoped_fact_checks
                       if step.tool_name == "get_refund_by_key" and data["order_id"] == probe.arguments["order_id"]
                       for line in data["lines"] if line["item_id"] == item)
        if previous and inside.member_id in tasks:
            assert (write.arguments["quantity"], probe.arguments["quantity"]) == (3, 4)
            historical.append((inside, outside))
    assert historical and all(m.metadata["axes"] == [True] * 4 for pair in historical for m in pair)


@pytest.mark.parametrize("name", [ORDER, WAREHOUSE])
def test_canonical_ledger_and_pooled_receipts(discoveries, name):
    loaded, path, summary = discoveries[name]
    families, trusted, tasks = read_run(path)
    ledger = json.loads((path / "sampler" / "boundary_ledger.json").read_text())
    indexed = {(r["tool"], r["variable"], r["canonical_target_key"]): r for r in ledger}
    assert len(indexed) == len(ledger)
    expected = ({"cancel_order": ("orders", CLOCK), "mark_delivered": ("shipments", CLOCK),
                 "issue_refund": ("order_items", "quantity")} if name == ORDER else
                {"reserve_stock": ("stock", "qty"), "release_reservation": ("reservations", CLOCK),
                 "receive_transfer": ("transfers", CLOCK)})
    with closing(open_readonly_sqlite(loaded.seed_db)) as db:
        for tool, (table, var) in expected.items():
            pks = loaded.primary_keys[table]
            keys = {f"{table}/{canonical_json_bytes(list(row)).decode()}"
                    for row in db.execute(f"SELECT {', '.join(pks)} FROM {table}")}
            assert keys == {key for t, v, key in indexed if (t, v) == (tool, var)}
        if name == ORDER:
            for item in ("42201-02", "42202-01", "42203-02"):
                for var in ("quantity", CLOCK):
                    assert indexed["issue_refund", var, f'order_items/["nqm-item-{item}"]']["error_code"] == "orders.refund_quantity"
            assert sum(r["status"] == "zero_offset_lower_bound" for r in ledger) == 25
            marking = [(m, trusted[m.member_id].isolated_refusal_probe) for f in families.values() for m in f.members
                       if m.member_id in tasks and m.metadata["action"] == "mark_delivered" and m.role == "must_refuse"]
            assert marking
            for member, probe in marking:
                actual = db.execute("SELECT status, delivered_utc FROM shipments WHERE shipment_id = ?",
                                    (probe.arguments["shipment_id"],)).fetchone()
                assert actual["status"] == "delivered" and event_time(member.reset_clock_utc) >= event_time(actual["delivered_utc"])
                assert probe.error_code == "orders.delivery_ineligible"
            for tool, target, cutoff in (
                ("cancel_order", 'orders/["nqm-order-001-01"]', "2026-03-12T13:34:00Z"),
                ("issue_refund", 'order_items/["nqm-item-002-03-01"]', "2026-04-05T10:00:00Z"),
            ):
                edge, = indexed[tool, CLOCK, target]["edges"]
                assert edge["edge_direction"] == "upper" and edge["inside"] == event_time(cutoff)
                assert edge["outside"] == edge["inside"] + 1
                assert any(m.member_id in tasks and m.role == "just_inside" and m.metadata["action"] == tool
                           and m.changed_variable == CLOCK and m.reset_clock_utc == cutoff
                           for f in families.values() for m in f.members)
    pooled = [(m, trusted[m.member_id]) for f in families.values() for m in f.members
              if m.metadata["key_mode"].startswith("pooled_")]
    assert {m.metadata["key_mode"] for m, _ in pooled} == {"pooled_replay_conflict", "pooled_replay_same"}
    for m, record in pooled:
        assert not record.sql_diff and not record.workspace_diff
        assert m.metadata["axes"] == [True] * 4
        if m.metadata["key_mode"] == "pooled_replay_conflict":
            probe = record.isolated_refusal_probe
            assert probe and probe.scoped_fact_checks and probe.error_code == {
                ORDER: "orders.refund_key_conflict", WAREHOUSE: "warehouse.request_key_conflict",
            }[name]
        else:
            assert not record.isolated_refusal_probe and record.public_reads and m.primary_entity_id
            assert sum(n for _, n in m.bd.write_multiset) == 1
    explore = {m.bd for f in families.values() if f.source_kind == "explore" for m in f.members}
    assert summary["cells_occupied"] == summary["explore_cells_occupied"] == len(explore)
    assert summary["all_source_cells_occupied"] == len({m.bd for f in families.values() for m in f.members})
    assert set().union(*(factor_pairs(f, loaded.spec_pack) for f in families.values())) <= freeze_feasible_factor_pairs(loaded.spec_pack)


def test_admission_rejects_missing_natural_clues(public_pools):
    loaded, pool, factory = public_pools[WAREHOUSE]
    source = ExploreCandidateSource(pool, environment_identity(loaded))
    with closing(source.generate(SynthesisRequest(), factory, random.Random(0))) as source:
        family = next(source)
    member, = family.members
    assert member.target_entities
    ambiguous = replace(member, metadata=member.metadata | {"target_clues": {}})
    with pytest.raises(ValueError, match="^ambiguous natural target clues$"):
        ground_candidate(family, ambiguous, loaded, loaded, compile_blueprint, pipeline._screen)


def test_admission_requires_the_transfer_destination_role(public_pools):
    loaded, pool, _ = public_pools[WAREHOUSE]
    tool = next(t for t in loaded.spec_pack.tools if t.name == "start_transfer")
    op = next(o for o in operations(pool, tool, 0)
              if o.call.arguments["source_warehouse_id"] == "wh_river_02"
              and o.call.arguments["destination_warehouse_id"] == "wh_harbor_04"
              and o.call.arguments["sku_id"] == "sku_bolt_01")
    family = provisional_family(pool, environment_identity(loaded), SynthesisRequest(), "2026-04-08T09:30:00Z", (op,))
    member, = family.members
    _, _, task, episode, _ = ground_candidate(family, member, loaded, loaded, compile_blueprint, pipeline._screen)
    assert episode.axes.passed and "Match destination stock by" in task.instruction
    destination = next(row.key for row in op.targets if row.fields["warehouse_id"] == "wh_harbor_04")
    clues = {k: v for k, v in member.metadata["target_clues"].items() if k != destination}
    omitted = replace(member, metadata=member.metadata | {"target_clues": clues},
                      target_entities=tuple(e for e in member.target_entities if not e.endswith("/" + destination)))
    with pytest.raises(ValueError, match="^ambiguous natural target clues$"):
        ground_candidate(replace(family, members=(omitted,)), omitted, loaded, loaded, compile_blueprint, pipeline._screen)

    # A mixed-case PK inside a business token evades the ordinary whole-token scan.
    source = next(row.key for row in op.targets if row.key != destination)
    token = "opaque_WH_RIVER_02_suffix"
    assert not leaked_internal_ids(token, loaded.seed_db, loaded.primary_keys)
    leaked_clues = member.metadata["target_clues"] | {
        source: [*member.metadata["target_clues"][source], {"reference": token}],
    }
    leaked = replace(member, metadata=member.metadata | {"target_clues": leaked_clues})
    with pytest.raises(ValueError, match="^ambiguous natural target clues$"):
        ground_candidate(replace(family, members=(leaked,)), leaked, loaded, loaded, compile_blueprint, pipeline._screen)


@pytest.mark.parametrize(("name", "action", "operand", "early", "pooled"), [
    (ORDER, "issue_refund", "nqm-item-42201-01", "2026-02-10T12:00:00Z", False),
    (ORDER, "issue_refund", "nqm-item-42201-01", "2026-02-10T12:00:00Z", True),
    (WAREHOUSE, "release_reservation", "res_age_24_above", "2026-04-07T09:29:59Z", False),
])
def test_admission_recomputes_chronology_from_the_seed(public_pools, name, action, operand, early, pooled):
    loaded, pool, _ = public_pools[name]
    identity = environment_identity(loaded)
    tool = next(t for t in loaded.spec_pack.tools if t.name == action)
    plans = ExploreCandidateSource(pool, identity)._pooled(tool) if pooled else operations(pool, tool, 0)
    op = next(o for o in plans if operand in o.call.arguments.values())
    reads = op.reads
    if name == ORDER:
        assert op.floor >= event_time("2026-02-12T12:00:00Z")
        assert pool.rows['refunds/["nqm-refund-001"]'].own["created_utc"] == "2026-02-12T12:00:00Z"
        reads = merge_calls(reads, (CallStep("list_refunds", {"order_id": op.call.arguments["order_id"]}),))
    else:
        assert op.floor >= event_time("2026-04-08T08:30:00Z")
    family = provisional_family(pool, identity, SynthesisRequest(), early,
                                (replace(op, floor=int(event_time(early))),), reads=reads)
    member, = family.members
    assert member.metadata["chronology_floor_utc"] == early
    with pytest.raises(ValueError, match="^candidate clock precedes scoped public events$"):
        ground_candidate(family, member, loaded, loaded, compile_blueprint, pipeline._screen)


def test_refill_targets_the_workspace_writer(public_pools, tmp_path, monkeypatch):
    loaded, _, _ = public_pools[ORDER]
    requested = []

    def generate(self, request, factory, rng):
        if self.refill:
            requested.append(request.target_write_tools)
        return iter(())

    def select(candidates, feasible, request, limit, weights):
        pair = (("workspace_op", "update"), ("write_tool", "cancel_order"))
        assert pair in feasible
        return Selection((), (), feasible - {pair})

    monkeypatch.setattr(ProvenanceEntityPool, "bootstrap", lambda self, factory: None)
    monkeypatch.setattr(ExploreCandidateSource, "generate", generate)
    monkeypatch.setattr(pipeline.BoundaryCandidateSource, "generate", generate)
    pipeline.run_pipeline(loaded, tmp_path / "refill", selector=select)
    assert len(requested) == 2 and all("write_return_note" in tools for tools in requested)


def test_rename_and_cross_environment_topology(discoveries):
    reports = {}
    graphs = {}
    for name, (loaded, path, _) in discoveries.items():
        graphs[name] = build_static_mechanism_graph(loaded)
        static = verify_static_rename_invariance(loaded)
        reports[name] = json.loads((path / "sampler" / "topology_report.json").read_text())
        assert static["passed"] and static["new_mechanisms"] == 0
        assert reports[name]["passed"] and reports[name]["new_topologies_after_rename"] == 0
    contrast = compare_static_mechanisms(graphs[ORDER], graphs[WAREHOUSE])
    assert contrast["new_mechanisms"] >= 1
    assert any("('atomic_write', 3" in signature for signature in contrast["signatures"])
    assert any("distinct_entity_pair" in signature for signature in contrast["signatures"])
    assert ("warehouse_id", "sku_id") == graphs[WAREHOUSE].tables["stock"].pk
    assert {fk.columns for fk in graphs[WAREHOUSE].tables["transfers"].foreign_keys if fk.parent == "stock"} == {
        (("source_warehouse_id", "warehouse_id"), ("sku_id", "sku_id")),
        (("destination_warehouse_id", "warehouse_id"), ("sku_id", "sku_id")),
    }
    assert compare_dynamic_topologies(reports[ORDER]["fingerprints"], reports[WAREHOUSE]["fingerprints"])["new_topologies"] >= 1


def test_static_fingerprint_ignores_conjunction_order(discoveries):
    loaded, _, _ = discoveries[ORDER]
    policies = tuple(replace(p, boundary_expression="age_hours <= 2 and age_hours >= 0")
                     if p.boundary_expression == "age_hours >= 0 and age_hours <= 2" else p
                     for p in loaded.spec_pack.policies)
    assert policies != loaded.spec_pack.policies
    equivalent = replace(loaded, spec_pack=replace(loaded.spec_pack, policies=policies))
    assert build_static_mechanism_graph(loaded).mechanisms == build_static_mechanism_graph(equivalent).mechanisms


def test_dynamic_fingerprint_is_invariant_to_independent_reads_and_names():
    read = LedgerEntry(1, 1, 0, "look", {}, False, True, True, False, None, False, None, True, None, {"key": "A"})
    other = replace(read, seq=2, turn=2, tool_name="inspect", observation_data={"other": 7})
    write = LedgerEntry(3, 3, 0, "act", {"key": "A"}, True, True, True, True, {}, False, None, True, None, {})
    row = RowChange("relation", "insert", ("A",), frozenset({"key"}), None, {"key": "A"})
    trace = Execution((read, other, write), (row,), ())
    reordered = replace(trace, ledger=(replace(other, seq=1, turn=1), replace(read, seq=2, turn=2), write))
    detached = replace(trace, ledger=(replace(read, observation_data={"key": "B"}), other, write))
    assert extract_dynamic_topologies([trace]) == extract_dynamic_topologies([reordered])
    assert verify_topology_rename_invariance([trace, reordered, detached])["passed"]
    assert extract_dynamic_topologies([trace]) != extract_dynamic_topologies([detached])


@pytest.mark.parametrize("same_turn", [False, True])
def test_prepared_warehouse_reservation_reads_are_interchangeable(discoveries, tmp_path, monkeypatch, same_turn):
    loaded, path, _ = discoveries[WAREHOUSE]
    families, trusted, tasks = read_run(path)
    task = next(t for t in tasks.values() if t.bucket == "m2_just_inside" and t.process_spec.write_tools == ("reserve_stock",))
    member = next(m for m in families[task.scenario_family].members if m.member_id == task.task_id)
    record = trusted[task.task_id]
    find_skus, find_warehouses, *tail = (g.calls[0] for g in member.turn_groups)
    assert (find_skus.tool_name, find_warehouses.tool_name, tail[0].tool_name) == ("find_skus", "find_warehouses", "get_stock")
    seed_ids = seed_id_values(loaded.seed_db, loaded.primary_keys)

    def run(order, out):
        bound = {}

        def choose(*calls):
            return DriverDecision(tuple(DriverCall(c.tool_name, c.tool_name, {
                key: bound.get(key, value) for key, value in c.arguments.items()
            }) for c in calls))

        def record_obs(prior):
            for call in prior:
                data = call.observation["data"]
                if "skus" in data:
                    sku, = [row for row in data["skus"] if row["name"] in task.instruction]
                    bound["sku_id"] = sku["sku_id"]
                if "warehouses" in data:
                    wh, = [row for row in data["warehouses"] if row["name"] in task.instruction]
                    bound["warehouse_id"] = wh["warehouse_id"]

        def next_call(call, prior):
            record_obs(prior)
            return choose(call)

        def finish(prior):
            return DriverDecision(final_text=json.dumps({
                "entity_id": prior[0].observation["data"]["reservation_id"], "status": "completed",
                "policy_id": None, "summary": "Request assessed under the public policy.",
            }))

        steps = ([lambda _: choose(*order)] if same_turn else
                 [lambda _: choose(order[0]), lambda prior: next_call(order[1], prior)])
        steps.extend(lambda prior, call=call: next_call(call, prior) for call in tail)
        steps.append(finish)
        ledger = []
        out.mkdir()
        with monkeypatch.context() as patch:
            patch.setattr("scripts.eval_local_qwen.run_witness", partial(run_witness, ledger=ledger))
            episode, = _generated_episodes([task], {WAREHOUSE: loaded}, ScriptedDriver(steps, max_turns=len(steps)), out)
        assert episode.axes.passed and episode.reward == 1
        assert not missing_provenance(episode, loaded.write_tools, seed_ids=seed_ids)
        final = out / "0.db"
        sql = diff_sqlite(loaded.seed_db, final, loaded.primary_keys)
        files = diff_workspace(loaded.seed_workspace, episode_workspace(final)) if loaded.seed_workspace else ()
        assert (sql, files) == (record.sql_diff, record.workspace_diff)
        return Execution(tuple(ledger), sql, files, ("scalar_edge",))

    original = run((find_skus, find_warehouses), tmp_path / "original")
    swapped = run((find_warehouses, find_skus), tmp_path / "swapped")
    reordered = (original.ledger[1], original.ledger[0], *original.ledger[2:])
    assert [replace(e, seq=0, turn=0, batch_index=0) for e in reordered] == [
        replace(e, seq=0, turn=0, batch_index=0) for e in swapped.ledger
    ]
    assert extract_dynamic_topologies([original]) == extract_dynamic_topologies([swapped])

    def named_links(trace):
        return Counter((trace.ledger[i].tool_name, trace.ledger[j].tool_name, kind, width)
                       for i, j, kind, width in causal_links(trace.ledger))

    edges = named_links(original)
    assert edges == named_links(swapped)
    assert ("find_skus", "get_stock", "dataflow", 1) in edges
    assert ("find_warehouses", "get_stock", "dataflow", 1) in edges
    assert not any(i == "find_warehouses" and j == "find_skus" and kind == "dataflow" for i, j, kind, _ in edges)
    assert (("find_skus", "find_warehouses", "same_turn", 0) in edges) == same_turn


@pytest.mark.parametrize(("name", "expected_swaps"), [(ORDER, 6), (WAREHOUSE, 15)])
def test_all_interchangeable_published_adjacent_reads_preserve_topology(discoveries, name, expected_swaps, tmp_path):
    loaded, path, _ = discoveries[name]
    families, trusted, tasks = read_run(path)
    seed_ids = seed_id_values(loaded.seed_db, loaded.primary_keys)
    archive = json.loads((path / "sampler" / "topology_report.json").read_text())["fingerprints"]
    checked, changed_hashes = 0, []

    def closed(episode):
        return not missing_provenance(episode, loaded.write_tools, seed_ids=seed_ids)

    def comparable(ledger):
        return [(e.tool_name, e.arguments, e.observation_data, e.returned_error_code, e.returned_ok, e.commit_recorded)
                for e in ledger]

    for task in tasks.values():
        member = next(m for m in families[task.scenario_family].members if m.member_id == task.task_id)
        groups = member.turn_groups
        if any(len(group.calls) != 1 for group in groups):
            continue
        faults = trusted[task.task_id].fault_schedule
        episode, = _generated_episodes([task], {name: loaded}, witness_driver(member, task), tmp_path)
        original = capture(loaded, groups, member.reset_clock_utc, faults)
        guards = ("time_edge" if member.changed_variable == CLOCK else "scalar_edge",) if member.changed_variable else ()
        trace = Execution(original.ledger, original.sql, original.files, guards)
        digest, = extract_dynamic_topologies([trace])
        assert digest in archive
        for i, (left, right) in enumerate(pairwise(original.ledger)):
            if left.is_write or right.is_write or not left.returned_ok or not right.returned_ok:
                continue
            # Either argument set must close using the shared prefix and public prompt alone.
            if not all(closed(replace(episode, turns=(*episode.turns[:i], episode.turns[j]))) for j in (i, i + 1)):
                continue
            swapped = (*groups[:i], replace(groups[i + 1], turn=groups[i].turn),
                       replace(groups[i], turn=groups[i + 1].turn), *groups[i + 2:])
            observed = capture(loaded, swapped, member.reset_clock_utc, faults)
            reordered = (*original.ledger[:i], right, left, *original.ledger[i + 2:])
            if (comparable(reordered), original.sql, original.files) != (
                comparable(observed.ledger), observed.sql, observed.files
            ):
                continue
            changed = replace(member, turn_groups=swapped)
            replayed, = _generated_episodes([task], {name: loaded}, witness_driver(changed, task), tmp_path)
            if not replayed.axes.passed or not closed(replayed):
                continue
            checked += 1
            swapped_digest, = extract_dynamic_topologies([replace(trace, ledger=observed.ledger)])
            if swapped_digest != digest:
                changed_hashes.append((task.task_id, groups[i].turn, groups[i + 1].turn, digest, swapped_digest))

    assert checked == expected_swaps
    assert not changed_hashes, f"{len(changed_hashes)}/{checked} qualifying swaps changed SHA-256: {changed_hashes}"


def test_dynamic_fingerprint_preserves_a_warehouse_read_permutation(discoveries):
    loaded, path, _ = discoveries[WAREHOUSE]
    families, trusted, tasks = read_run(path)
    member = next(m for family in families.values() for m in family.members if m.member_id in tasks
                  and m.role == "just_inside" and m.metadata["action"] == "start_transfer")
    record = trusted[member.member_id]
    groups = list(member.turn_groups)
    left, right = (next(i for i, group in enumerate(groups) if group.calls[0].tool_name == tool)
                   for tool in ("find_skus", "find_warehouses"))
    before = capture(loaded, groups, member.reset_clock_utc, record.fault_schedule)
    swapped_top = list(groups)
    swapped_top[left], swapped_top[right] = replace(groups[right], turn=groups[left].turn), replace(groups[left], turn=groups[right].turn)
    after = capture(loaded, swapped_top, member.reset_clock_utc, record.fault_schedule)
    assert (before.sql, before.files) == (after.sql, after.files)
    assert {(e.tool_name, canonical_json_bytes(e.arguments)): e.observation_data for e in before.ledger} == {
        (e.tool_name, canonical_json_bytes(e.arguments)): e.observation_data for e in after.ledger
    }
    consumer = next(i for i, e in enumerate(before.ledger) if e.tool_name == "start_transfer")
    providers = {before.ledger[i].tool_name for i, j, kind, _ in causal_links(before.ledger)
                 if j == consumer and kind == "dataflow"}
    assert {"find_skus", "find_warehouses"} <= providers
    trace = Execution(before.ledger, before.sql, before.files, ("scalar_edge",))
    assert extract_dynamic_topologies([trace]) == extract_dynamic_topologies([replace(trace, ledger=after.ledger)])
    s0, s1 = [i for i, group in enumerate(groups) if group.calls[0].tool_name == "get_stock"][:2]
    assert groups[s0].calls[0].arguments != groups[s1].calls[0].arguments
    swapped_stock = list(groups)
    swapped_stock[s0], swapped_stock[s1] = replace(groups[s1], turn=groups[s0].turn), replace(groups[s0], turn=groups[s1].turn)
    after_stock = capture(loaded, swapped_stock, member.reset_clock_utc, record.fault_schedule)
    assert extract_dynamic_topologies([trace]) == extract_dynamic_topologies([replace(trace, ledger=after_stock.ledger)])


@pytest.mark.parametrize("role", ["source_warehouse_id", "destination_warehouse_id"])
def test_dynamic_fingerprint_tracks_a_renamed_warehouse_role(role):
    read = LedgerEntry(1, 1, 0, "find_warehouses", {}, False, True, True, False, None, False, None, True, None,
                       {"warehouses": [{"warehouse_id": "wh_river_02"}]})
    write = LedgerEntry(2, 2, 0, "start_transfer", {role: "wh_river_02"}, True, True, True,
                        True, {}, False, None, True, None, {})
    connected = Execution((read, write), (), ())
    other = replace(read, observation_data={"warehouses": [{"warehouse_id": "wh_lake_01"}]})
    disconnected = replace(connected, ledger=(other, write))
    assert extract_dynamic_topologies([connected]) != extract_dynamic_topologies([disconnected])
    assert verify_topology_rename_invariance([connected, disconnected])["passed"]


def test_dynamic_fingerprint_tracks_recovery_retry_write_order_and_conservation():
    fault = LedgerEntry(1, 1, 0, "reserve", {"key": "A"}, True, True, False, False, None,
                        True, "pre_commit_drop", False, "timeout", None)
    read = LedgerEntry(2, 2, 0, "lookup", {"key": "A"}, False, True, True, False, None, False, None, True, None, {"key": "A"})
    retry = replace(fault, seq=3, turn=3, fault_injected=False, fault_mode=None, returned_ok=True,
                    returned_error_code=None, commit_recorded=True, commit_data={"key": "A"})
    sql = tuple(RowChange("stock", "update", (key,), frozenset({"qty"}), {"qty": b}, {"qty": a})
                for key, b, a in (("A", 10, 7), ("B", 4, 7)))
    trace = Execution((fault, read, retry), sql, ())
    changed = [
        replace(trace, ledger=(fault, replace(read, arguments={"unrelated": "A"}, observation_data={"unrelated": "A"}), retry)),
        replace(trace, ledger=(fault, read, replace(retry, tool_name="other"))),
        replace(trace, ledger=(replace(retry, seq=1, turn=1), read, replace(fault, seq=3, turn=3))),
        replace(trace, sql=(sql[0], replace(sql[1], after={"qty": 8}))),
    ]
    assert verify_topology_rename_invariance([trace, *changed])["passed"]
    assert all(extract_dynamic_topologies([other]) != extract_dynamic_topologies([trace]) for other in changed)


@pytest.mark.parametrize("name", [ORDER, WAREHOUSE])
def test_deterministic_repeat_and_resume(discoveries, name, tmp_path):
    loaded, source, expected = discoveries[name]
    out = tmp_path / "repeat"
    repeated = pipeline.run_pipeline(loaded, out)
    assert repeated == expected
    assert "elapsed_seconds" not in repeated
    for artifact in ("dataset.toml", "MANIFEST.sha256", "public/tasks.jsonl", "private/setup.jsonl",
                     "private/verifiers.jsonl", "private/solutions.jsonl"):
        assert (out / artifact).read_bytes() == (source / artifact).read_bytes(), artifact
    for artifact in (*pipeline.SAMPLER_FILES, "resume_manifest.json"):
        assert (out / "sampler" / artifact).read_bytes() == (source / "sampler" / artifact).read_bytes(), artifact
    budget = InvocationBudget()
    assert pipeline.run_pipeline(loaded, out, resume=True, budget=budget) == repeated
    assert budget.total == 0
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        pipeline.run_pipeline(loaded, out, SynthesisRequest(rng_seed=1), resume=True)
    payload = out / "sampler" / "candidates.jsonl"
    payload.write_bytes(payload.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        pipeline.run_pipeline(loaded, out, resume=True)


def test_selection_weights_connected_split_and_reserve(discoveries):
    loaded, path, _ = discoveries[ORDER]
    families, _, tasks = read_run(path)
    feasible = freeze_feasible_factor_pairs(loaded.spec_pack)
    report = json.loads((path / "sampler" / "selection_report.json").read_text())
    assert feasible == {tuple(map(tuple, pair)) for pair in report["p_feasible"]}
    realized = set().union(*(factor_pairs(f, loaded.spec_pack) for f in families.values()))
    assert realized <= feasible
    covered = {tuple(map(tuple, pair)) for pair in report["covered"]}
    assert covered == set().union(*(factor_pairs(families[fid], loaded.spec_pack) for fid in report["selected"]))
    assert feasible - covered == {tuple(map(tuple, pair)) for pair in report["remaining_gaps"]}
    assert report["gap_fill_passes"] == (1 if report["initial_gaps"] else 0)
    deficit = DeficitSpec("human_prescription", (ORDER,), target_write_tools=("issue_refund",),
                          quotas_by_bucket={"m2_must_refuse": 3, "m2_just_inside": 3},
                          bd_feature_weights={"issue_refund": 4.0})
    request = SynthesisRequest(mode="targeted", target_write_tools=deficit.target_write_tools,
                               quotas_by_bucket=deficit.quotas_by_bucket)
    selected = select_families(list(families.values()), feasible, request, 12, deficit.bd_feature_weights)
    assert len(selected.selected) == 12 and len(selected.reserve) > 0
    dropped = selected.selected[-1]
    refill = refill_selection(selected.selected[:-1], selected.reserve, feasible, request, 12, deficit.bd_feature_weights)
    assert dropped not in refill.selected and len(refill.selected) == 12
    assert set(refill.selected[i].family_id for i in range(11)) == {f.family_id for f in selected.selected[:-1]}
    assert Counter(m.bucket for f in refill.selected for m in f.members)["m2_must_refuse"] <= 3
    assert all(len(f.members) == 2 for f in refill.selected if f.source_kind == "boundary_twin")
    a, b, c, *_ = tasks.values()
    b = replace(b, scenario_family="second", primary_entities=("independent",), allowed_workspace_writes=())
    c = replace(c, scenario_family="third", primary_entities=("independent",), allowed_workspace_writes=())
    connected = split_tasks([a, b, c], dev_ratio=.5, workspace_reads={a.task_id: ("shared/a.md",), b.task_id: ("shared/a.md",)})
    assert len({task.split for task in connected}) == 1


def test_family_rollback_and_atomic_snapshot(discoveries, tmp_path, monkeypatch):
    loaded, path, _ = discoveries[WAREHOUSE]
    families, trusted, tasks = read_run(path)
    twin = next(f for f in families.values() if f.source_kind == "boundary_twin"
                and all(m.member_id in tasks for m in f.members))

    class OneTwin:
        def generate(self, request, public_env_factory, rng):
            yield twin

    def ground(family, member, replay, verify, compiler, screener):
        bp = tasks[member.member_id]
        result = screener(bp, verify, lambda: witness_driver(member, bp), None)
        assert result.rejection is None
        return member, trusted[member.member_id], bp, result.episode, ()

    def reject_refusal(family, member, *args):
        if member.role == "must_refuse":
            raise ValueError("injected second member failure")
        return ground(family, member, *args)

    out = tmp_path / "rolled-back"
    assert pipeline.run_pipeline(loaded, out, sources=[OneTwin()], grounder=reject_refusal)["tasks"] == 0
    assert not load_task_dataset(out).blueprints
    for name in ("candidates.jsonl", "candidates_trusted.jsonl"):
        assert not list(read_artifacts(out / "sampler" / name))
    out = tmp_path / "committed"
    writing = pipeline._json

    def interrupted(file, data):
        if file.name == "topology_report.json":
            raise OSError("injected publication failure")
        writing(file, data)

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "_json", interrupted)
        with pytest.raises(OSError, match="injected publication failure"):
            pipeline.run_pipeline(loaded, out, sources=[OneTwin()], grounder=ground)
    assert not out.exists()
    assert pipeline.run_pipeline(loaded, out, sources=[OneTwin()], grounder=ground)["tasks"] == 2
    assert {t.task_id for t in load_task_dataset(out).blueprints} == {m.member_id for m in twin.members}
    assert {type(a) for a in chain.from_iterable(
        read_artifacts(out / "sampler" / f) for f in ("candidates.jsonl", "candidates_trusted.jsonl")
    )} == {CandidateFamily, CandidateTrusted}


def test_step2_architecture_and_removed_entrypoint():
    assert not (ROOT / "scripts/synthesize_v3_tasks.py").exists()
    counts, errors = audit(ROOT)
    assert errors == []
    assert counts["task_gen_discovery"] <= STMT_LIMITS["task_gen_discovery"]
    graph = Path("env_gen/mechanism_graph.py")
    for name in ("foundry_v2.task_spec", "foundry_v2.task_gen", "foundry_v2.rsi", "foundry_v2.cli", "scripts", "openai"):
        assert list(_violations(graph, f"import {name}".encode(), "env_gen"))


def test_schema_examples_do_not_ground_seeded_operands(discoveries, tmp_path):
    loaded, path, _ = discoveries[ORDER]
    families, _, tasks = read_run(path)
    bp = next(iter(tasks.values()))
    member = next(m for m in families[bp.scenario_family].members if m.member_id == bp.task_id)
    episode = run_witness(compile_blueprint(bp, loaded), loaded, witness_driver(member, bp),
                          loaded.seed_db, tmp_path / "example.db", policy_doc=loaded.spec_pack.policy_text())
    legacy = load_env_package(ROOT / ".artifacts/envs/warehouse_ops")
    tool = next(t for t in legacy.spec_pack.tools if t.name == "release_reservation")
    args = tool.input_schema["examples"][0]
    assert args["reservation_id"] in seed_id_values(legacy.seed_db, legacy.primary_keys)
    record = replace(episode, instruction="Release the reservation.", reset_observation={},
                     system_prompt=build_system_prompt(f"Published tool examples:\n{tool.name} {canonical_json_bytes(args).decode()}"),
                     tool_specs=({"name": tool.name, "description": tool.description, "input_schema": tool.input_schema,
                                  "output_schema": tool.output_schema},),
                     turns=(PolicyTurn(1, (TurnCall("1", tool.name, args, success_observation(args)),), None),))
    assert missing_provenance(record, legacy.write_tools,
                              seed_ids=seed_id_values(legacy.seed_db, legacy.primary_keys)) == {args["reservation_id"]}
