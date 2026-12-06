"""M2 gate and fault tests against the existing M1 acceptance fixture."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_v2.env_gen.loader import (
    LoadedEnvironment,
    load_env_package,
    load_source_module,
    write_env_manifest,
    write_env_package,
    write_env_toml,
)
from foundry_v2.openai_driver import OpenAIChatDriver
from foundry_v2.proxy import FaultRule, LedgerEntry
from foundry_v2.runner import DriverCall, DriverDecision, ScriptedDriver, run_episode
from foundry_v2.snapshot import WriteRule, backup_sqlite, open_readonly_sqlite
from foundry_v2.spec_pack import ToolContract, save_spec_pack
from foundry_v2.task_gen.admission import capture
from foundry_v2.task_gen.grounding import bind_fault_recovery, obligations
from foundry_v2.task_spec.blueprint import (
    AggregateCheck,
    OutputSpec,
    ProcessSpec,
    RowMatch,
    TaskBlueprint,
    bundle_digest,
    compile_blueprint,
    digest,
)
from foundry_v2.task_spec.contracts import CallStep, TurnGroup
from foundry_v2.task_spec.replay import replay_writes
from foundry_v2.task_spec.screen import check_static, mutation_checks, prompt_is_clean, screen_task
from foundry_v2.types import CONTRACT_INVALID_ARGUMENTS
from test_env_ingest_and_qualify import SEEDER, SERVICE, example_pack

CLOCK = "2026-04-08T10:30:00Z"
ARGS = {"slot_id": "slot-1", "hold_id": "hold-NEW"}
FIND = {"hold_id": ARGS["hold_id"]}


def make_bundle(path: Path) -> LoadedEnvironment:
    from test_env_ingest_and_qualify import SCHEMA

    pack = example_pack()
    getter = pack.tools[0]
    find = ToolContract("find_hold", "Find a hold by slot", {
        "type": "object", "properties": {"slot_id": {"type": "string"}}, "required": ["slot_id"],
    }, getter.output_schema, False)
    list_slots = ToolContract("list_slots", "List warehouse slots", {
        "type": "object", "properties": {}, "required": [], "additionalProperties": False,
    }, {"type": "object"}, False)
    pack = replace(pack, tools=(*pack.tools, find, list_slots))
    service_src = SERVICE.replace('            hold_id = args["hold_id"]', '''
            if name == "list_slots":
                rows = [dict(zip(("slot_id", "free_units"), r)) for r in conn.execute("SELECT slot_id, free_units FROM slots ORDER BY slot_id")]
                return success_observation({"slots": rows})
            if name == "find_hold":
                row = conn.execute("SELECT hold_id, status FROM holds WHERE slot_id=?", (args["slot_id"],)).fetchone()
                return success_observation(dict(zip(("hold_id", "status"), row))) if row else failure_observation(
                    "warehouse.not_found", "Missing hold")
            hold_id = args["hold_id"]''').replace(
        '                conn.execute("INSERT INTO holds', '''
                if conn.execute("SELECT 1 FROM holds WHERE hold_id=?", (hold_id,)).fetchone():
                    return failure_observation("warehouse.already_present", "Existing hold")
                conn.execute("INSERT INTO holds''')
    write_env_package(
        path, pack, runtime_files={"service.py": service_src},
        seed_files={"schema.sql": SCHEMA, "seeder.py": SEEDER}, seal=False,
    )
    load_source_module(path / "seed" / "seeder.py").seed_db(path / "seed" / "seed.db")
    write_env_manifest(path)
    return load_env_package(path)


def blueprint(loaded: LoadedEnvironment, *, mode: str = "pre_commit_drop") -> TaskBlueprint:
    mechanism = {"pre_commit_drop": "m1_pre_commit_drop", "post_commit_drop": "m1_post_commit_drop"}.get(mode, "l1_direct")
    fault = (FaultRule("reserve", 1, mode, loaded.timeout_code, loaded.timeout_message),) if mode.endswith("_drop") else ()
    reads = ("get_hold",) if fault else ()
    pattern = ("write:reserve", *(f"read:{read}" for read in reads))
    process = ProcessSpec(mode, ("reserve",), reads, {"reserve": 1},
                          {"hold_id": "hold-NEW", "status": "active"}, FIND, ("warehouse.not_found",),
                          expected_retry_args=ARGS)
    return TaskBlueprint("task", "family", loaded.spec_pack.domain_id, mechanism if fault else "normal_l1_l2",
                         "L3" if fault else "L1", mechanism, ("POL-WH-01",),
                         bundle_digest(loaded), digest(loaded.seed_db), None, {"clock_utc": CLOCK},
                         "Create hold hold-NEW in the second warehouse slot. Report the hold ID.", "operations ticket", fault,
                         (WriteRule("holds", frozenset({"insert"}), frozenset({"slot_id", "status", "hold_id"}),
                                    frozenset({("hold-NEW",)})),),
                         (RowMatch("holds", FIND, {"slot_id": ("==", "slot-1"), "status": ("==", "active")}),
                          AggregateCheck("holds", {}, "count", delta_vs_seed=1)), process,
                         OutputSpec("completed", entity_id_literal="hold-NEW"),
                         (f"{loaded.spec_pack.domain_id}/slots/['slot-1']",), ("reserve", *reads), pattern,
                         (frozenset({"reserve"}), pattern, mechanism, "L3" if fault else "L1"))


def call(name: str, args: dict, n: int, **kwargs: object) -> DriverDecision:
    return DriverDecision(calls=(DriverCall(str(n), name, args),), **kwargs)


def answer(entity: str = "hold-NEW", status: str = "completed", policy: str | None = None) -> DriverDecision:
    return DriverDecision(final_text=json.dumps({"status": status, "entity_id": entity, "policy_id": policy, "summary": "Done"}))


def witness(mode: str = "pre_commit_drop") -> ScriptedDriver:
    steps = [
        call("list_slots", {}, 0),
        call("reserve", ARGS, 1, assistant_text="I can check the outcome.", prompt_tokens=4090, completion_tokens=8),
    ]
    if mode.endswith("_drop"):
        steps.append(call("get_hold", FIND, 2))
    if mode == "pre_commit_drop":
        steps.append(call("reserve", ARGS, 3))
    return ScriptedDriver([*steps, answer()])

def recovery_from_mount(loaded, action, args, queries):
    effect = capture(loaded, (TurnGroup(1, (CallStep(action, args),)),), CLOCK)
    with closing(replay_writes(loaded, loaded.seed_db, {"clock_utc": CLOCK}, effect.ledger, lambda _: queries)) as transitions:
        _, changes, before, after = next(transitions)
    return bind_fault_recovery(loaded, before, after, list(changes),
                               ProcessSpec("normal_write", (action,), expected_write_counts={action: 1}), args), effect


@pytest.mark.parametrize("mode", ["pre_commit_drop", "post_commit_drop", "normal_write"])
def test_public_witness_passes_all_applicable_mutations(tmp_path: Path, mode: str) -> None:
    loaded = make_bundle(tmp_path)
    bp = blueprint(loaded, mode=mode)
    report = screen_task(bp, loaded, lambda: witness(mode))
    assert report.rejection is None and report.episode is not None, report
    assert report.episode.reset_observation == {"clock_utc": CLOCK}
    assert f"clock={CLOCK}" in report.episode.system_prompt
    assert report.episode.turns[1].raw_text == "I can check the outcome."
    assert "ledger" not in report.episode.to_public_view()
    assert not report.sft_eligible
    assert all(report.mutations.values())
    assert {"state.revert.0", "state.value.0.status", "collateral.sibling", "collateral.other_table",
            "output.status", "output.policy_id", "output.entity_id"} <= report.mutations.keys()
    if mode == "pre_commit_drop":
        assert {"process.drop_reads", "process.same_turn", "process.wrong_key"} <= report.mutations.keys()


def test_not_found_requires_same_key_designated_code_and_unchanged_retry(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    bp = blueprint(loaded)
    task = compile_blueprint(bp, loaded)
    final, ledger = tmp_path / "work.db", []
    episode = run_episode(env=loaded.env_factory(final), write_tools=loaded.write_tools, task=task, driver=witness(),
                          seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                          policy_doc=loaded.spec_pack.policy_text(CLOCK), ledger_sink=ledger)
    assert episode.reward == 1.0
    _, drop, read, retry = ledger
    assert read.returned_error_code == "warehouse.not_found"
    for bad in (replace(read, arguments={"hold_id": "hold-OTHER"}), replace(read, returned_error_code="warehouse.timeout"),
                replace(read, returned_error_code="contract.invalid_arguments"), replace(read, turn=drop.turn)):
        assert task.process_check((drop, bad, retry))[0] is False
    assert not task.process_check((drop, read, replace(retry, arguments=ARGS | {"slot_id": "slot-2"})))[0]
    unbound = replace(bp, process_spec=replace(bp.process_spec, absent_match_keys={"hold_id": "hold-OTHER"}))
    assert not compile_blueprint(unbound, loaded).process_check(
        (drop, replace(read, arguments={"hold_id": "hold-OTHER"}), retry))[0]


def test_not_found_at_parent_only_is_not_hold_absence(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    bp = blueprint(loaded)
    final, ledger = tmp_path / "work.db", []
    episode = run_episode(env=loaded.env_factory(final), write_tools=loaded.write_tools, task=compile_blueprint(bp, loaded),
                          driver=witness(), seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                          policy_doc=loaded.spec_pack.policy_text(CLOCK), ledger_sink=ledger)
    assert episode.reward == 1.0
    _, drop, lookup, retry = ledger
    parent_args = {"slot_id": ARGS["slot_id"]}
    parent_only = replace(bp.process_spec, read_tools=("find_hold",), absent_match_keys=parent_args)
    unbound = replace(bp, process_spec=parent_only, tool_subgraph=("reserve", "find_hold"))
    assert check_static(unbound, loaded, loaded.seed_db) == "unbound_error_absence"
    assert not compile_blueprint(unbound, loaded).process_check(
        (drop, replace(lookup, tool_name="find_hold", arguments=parent_args), retry))[0]

    with closing(sqlite3.connect(loaded.seed_db)) as conn, conn:
        conn.execute("DELETE FROM holds WHERE slot_id=?", (parent_args["slot_id"],))
    write_env_manifest(tmp_path)
    loaded = load_env_package(tmp_path)
    parent = {"tool_name": "find_hold", "arguments": parent_args}
    bound, _ = recovery_from_mount(loaded, "reserve", ARGS, [parent, {"tool_name": "get_hold", "arguments": FIND}])
    post, pre = bound
    assert set(post.read_tools) == {"get_hold", "find_hold"}
    assert pre.read_tools == ("get_hold",)
    assert recovery_from_mount(loaded, "reserve", ARGS, [parent])[0] is None


def test_post_commit_release_needs_reservation_evidence(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    pack = loaded.spec_pack
    tools = tuple(replace(tool, name="release_reservation", mutates_tables=("holds", "slots"))
                  if tool.name == "release" else tool for tool in pack.tools)
    get_stock = ToolContract("get_stock", "Read stock totals by slot",
                             next(t.input_schema for t in pack.tools if t.name == "find_hold"), {"type": "object"}, False)
    updated_pack = replace(pack, tools=(*tools, get_stock))
    save_spec_pack(updated_pack, loaded.bundle_dir / "spec_pack.json")
    write_env_toml(loaded.bundle_dir, updated_pack)
    service = loaded.bundle_dir / "runtime" / "service.py"
    service.write_text(service.read_text().replace('            hold_id = args["hold_id"]', '''
            if name == "get_stock":
                slot_id = args["slot_id"]
                free_units, = conn.execute("SELECT free_units FROM slots WHERE slot_id=?", (slot_id,)).fetchone()
                return success_observation({"slot_id": slot_id, "free_units": free_units})
            hold_id = args["hold_id"]''').replace('if name == "release":', 'if name == "release_reservation":').replace(
        '                conn.execute("UPDATE holds', '''
                conn.execute("UPDATE slots SET free_units=free_units+1 WHERE slot_id="
                             "(SELECT slot_id FROM holds WHERE hold_id=?)", (hold_id,))
                conn.execute("UPDATE holds'''))
    write_env_manifest(tmp_path)
    loaded = load_env_package(tmp_path)
    args = {"hold_id": "hold-1"}
    reads = [{"tool_name": tool, "arguments": operands}
             for tool, operands in (("get_stock", {"slot_id": "slot-1"}), ("get_hold", args))]
    # Both changes are durable. Bind the required read to the reservation transition.
    action = "release_reservation"
    effect = capture(loaded, (TurnGroup(1, (CallStep(action, args),)),), CLOCK)
    with closing(replay_writes(loaded, loaded.seed_db, {"clock_utc": CLOCK}, effect.ledger, lambda _: reads)) as transitions:
        _, changes, before, after = next(transitions)
    reservation = [c for c in changes if c.table == "holds"]
    scoped = bind_fault_recovery(loaded, before, after, reservation, ProcessSpec("normal_write", (action,)), args)
    # A release of an existing row has a visible prior state, so its recovery uses that same ID.
    assert scoped is not None
    post, _ = scoped
    assert post.read_tools == ("get_hold",)
    rules, assertions = obligations(loaded, effect.sql)
    bp = replace(blueprint(loaded, mode="normal_write"), process_spec=replace(post, expected_write_counts={action: 1}),
                 fault_rules=(FaultRule(action, 1, "post_commit_drop", loaded.timeout_code, loaded.timeout_message),),
                 allowed_writes=rules, state_assertions=assertions, output_spec=OutputSpec("completed", entity_id_literal="hold-1"))
    task = compile_blueprint(bp, loaded)
    for read, arguments, passes in (("get_stock", {"slot_id": "slot-1"}, False), ("get_hold", args, True)):
        final = tmp_path / "final.db"
        driver = ScriptedDriver([call("release_reservation", args, 1), call(read, arguments, 2), answer("hold-1")])
        episode = run_episode(env=loaded.env_factory(final), write_tools=loaded.write_tools, task=task, driver=driver,
                              seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                              policy_doc=loaded.spec_pack.policy_text())
        assert episode.axes is not None and episode.axes.state_ok and episode.axes.process_ok is passes


def test_effective_seed_aggregate_and_output_query(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    bp = blueprint(loaded, mode="normal_write")
    override = tmp_path / "overridden.db"
    backup_sqlite(loaded.seed_db, override)
    with closing(sqlite3.connect(override)) as conn, conn:
        conn.execute("UPDATE slots SET free_units=97 WHERE slot_id='slot-1'")
    bp = replace(bp, seed_override_path=override.name, seed_digest=digest(override),
                 state_assertions=(AggregateCheck("slots", {"slot_id": "slot-1"}, "sum", "free_units", delta_vs_seed=0),),
                 output_spec=OutputSpec("completed", entity_id_query={"table": "slots", "column": "slot_id", "where": {"free_units": 97}}))
    task = compile_blueprint(bp, loaded, effective_seed=override)
    with closing(open_readonly_sqlite(override)) as conn:
        assert task.state_check(conn)[0]
        assert task.output_check({"status": "completed", "entity_id": "slot-1", "policy_id": None}, conn)[0]
    with closing(open_readonly_sqlite(loaded.seed_db)) as conn:
        assert not task.state_check(conn)[0]


def test_static_anti_triviality_and_provenance_reject_at_separate_gates(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    bp = blueprint(loaded, mode="normal_write")
    def forbidden_teacher() -> ScriptedDriver:
        pytest.fail("teacher should not be called")
    assert screen_task(replace(bp, allowed_writes=(WriteRule("slots", frozenset({"update"})),)), loaded,
                       forbidden_teacher).rejection == "static:write_scope"
    weak = replace(bp, state_assertions=(), process_spec=ProcessSpec("normal_read"), allowed_writes=(), tool_subgraph=(),
                   signature_4d=(frozenset(), bp.read_write_pattern, bp.mechanism_tag, "L1"))
    assert screen_task(weak, loaded, forbidden_teacher).rejection == "anti_triviality:completed"
    hidden = replace(bp, instruction="Create the requested hold in the second warehouse slot. Report the hold ID.")
    assert screen_task(hidden, loaded, lambda: witness("normal_write")).rejection == "teacher:argument_provenance"
    leaked = replace(bp, instruction="Create hold hold-NEW in slot-1. Report the hold ID.")
    assert screen_task(leaked, loaded, forbidden_teacher).rejection == "static:leaked_internal_ids"
    failed = screen_task(bp, loaded, lambda: ScriptedDriver([DriverDecision(defect_owner="provider", defect_code="offline")]))
    assert failed.rejection == "teacher:abstain:offline"


@pytest.mark.parametrize("invalid_arguments", [{}, [], "not json"])
def test_refusal_requires_decisive_fact_and_no_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_arguments: object,
) -> None:
    loaded = make_bundle(tmp_path)
    bp = blueprint(loaded, mode="normal_write")
    process = ProcessSpec("must_refuse", ("reserve",), ("find_hold",), decisive_read_fields={"hold_id": "hold-0"},
                          absent_match_keys={"slot_id": "slot-0"})
    bp = replace(bp, complexity="L3", bucket="m2_must_refuse", mechanism_tag="m2_must_refuse", process_spec=process,
                 tool_subgraph=("reserve", "find_hold"), allowed_writes=(), state_assertions=(),
                 signature_4d=(frozenset(), bp.read_write_pattern, "m2_must_refuse", "POL-WH-01"),
                 output_spec=OutputSpec("refused", "POL-WH-01", "hold-0"),
                 primary_entities=(f"{loaded.spec_pack.domain_id}/slots/['slot-0']",))
    correct = answer("hold-0", "refused", "POL-WH-01")
    report = screen_task(bp, loaded, lambda: ScriptedDriver([call("list_slots", {}, 0), call("find_hold", {"slot_id": "slot-0"}, 1), correct]))
    assert report.rejection is None
    assert report.mutations["process.drop_reads"] and report.mutations["process.extra_write"]
    assert report.mutations["collateral.forbidden"]
    task = compile_blueprint(bp, loaded)
    final, ledger = tmp_path / "invalid-write.db", []
    driver = ScriptedDriver([call("find_hold", {"slot_id": "slot-0"}, 1), call("reserve", invalid_arguments, 2), correct])
    episode = run_episode(env=loaded.env_factory(final), write_tools=loaded.write_tools, task=task, driver=driver,
                          seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                          policy_doc=loaded.spec_pack.policy_text(), ledger_sink=ledger)
    assert episode.axes is not None and episode.axes.state_ok and not episode.axes.process_ok
    assert ledger[-1] == LedgerEntry(2, 2, 0, "reserve", {}, True, False, None,
                                    False, None, False, None, False, CONTRACT_INVALID_ARGUMENTS, None)
    monkeypatch.setattr("foundry_v2.task_spec.screen.compile_blueprint",
                        lambda *args, **kwargs: replace(task, process_check=lambda _: (True, "weak")))
    assert screen_task(bp, loaded, lambda: ScriptedDriver([])).rejection == "anti_triviality:refused"


def test_l4_final_subgoal_and_value_mutations_kill_weak_state(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    bp = blueprint(loaded, mode="normal_write")
    write_tools = ("reserve", "release")
    process = ProcessSpec("normal_write", write_tools, expected_write_counts=dict.fromkeys(write_tools, 1))
    strong = replace(bp, complexity="L4", mechanism_tag="l4_composite", process_spec=process, tool_subgraph=write_tools,
                     signature_4d=(frozenset(write_tools), bp.read_write_pattern, "l4_composite", "L4"),
                     state_assertions=(RowMatch("holds", FIND, {"slot_id": ("==", "slot-1"), "status": ("==", "released")}),
                                       bp.state_assertions[1]))
    driver = lambda: ScriptedDriver([call("list_slots", {}, 0), call("reserve", ARGS, 1), call("release", FIND, 2), answer()])  # noqa: E731
    report = screen_task(strong, loaded, driver)
    assert report.rejection is None and report.mutations["state.skipped_subgoal.1"]
    weak = replace(strong, state_assertions=(bp.state_assertions[1],))
    screened = screen_task(weak, loaded, driver)
    assert screened.rejection == "mutation:survivor"
    assert screened.mutations["state.skipped_subgoal.1"] is False
    assert screened.mutations["state.value.0.status"] is False
    assert screened.mutations["state.revert.0"]


@pytest.mark.parametrize("text", ["timeout", "post-commit", "pre commit", "must refuse", "violates POL-ID",
                                    "exact boundary", "just inside", 'Please use {"hold_id": 2}', "Check [1,2]"])
def test_prompt_leak(text: str) -> None:
    assert not prompt_is_clean(text)


def test_chat_driver_keeps_tool_turn_text_without_altering_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    class Provider:
        def create(self, **request: object) -> object:
            assert request["tool_choice"] == "auto"
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="I will check the record.",
                tool_calls=[SimpleNamespace(id="tool-1", function=SimpleNamespace(name="get_hold", arguments="{}"))]))],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=4))

    fake = SimpleNamespace(chat=SimpleNamespace(completions=Provider()))
    monkeypatch.setattr("foundry_v2.openai_driver.OpenAI", lambda **kwargs: fake)
    driver = OpenAIChatDriver(model_id="test", base_url="http://localhost", api_key="dummy")
    driver.start("policy", "instruction", {}, ())
    decision = driver.next_decision(())
    assert decision.final_text is None and decision.assistant_text == "I will check the record."
    assert driver._messages[-1] == {"role": "assistant", "content": "I will check the record.", "tool_calls": [
        {"id": "tool-1", "type": "function", "function": {"name": "get_hold", "arguments": "{}"}}]}


@pytest.mark.parametrize("reset_observation", [{"clock_utc": "2026-04-08T09:30:00Z"}, {}, {"clock_utc": None}, []])
def test_reset_clock_mismatch_is_environment_defect(tmp_path: Path, reset_observation: object) -> None:
    loaded = make_bundle(tmp_path)
    bp = blueprint(loaded)
    final = tmp_path / "final.db"
    env = loaded.env_factory(final)
    reset = env.reset
    env.reset = lambda start=None: (reset(start), reset_observation)[1]  # type: ignore[method-assign]
    ledger: list[LedgerEntry] = []
    report = run_episode(env=env, write_tools=loaded.write_tools, task=compile_blueprint(bp, loaded), driver=witness(),
                         seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                         policy_doc=loaded.spec_pack.policy_text(CLOCK), ledger_sink=ledger)
    assert report.reward is None and report.defect_owner == "environment" and not ledger
    assert loaded.spec_pack.policy_text() == loaded.spec_pack.policy_text(loaded.spec_pack.clock_utc)


def test_collateral_mutations_probe_real_update_scope(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    args = {"hold_id": "hold-1"}
    bp = blueprint(loaded, mode="normal_write")
    pattern = ("write:release",)
    bp = replace(bp, instruction="Release hold-1 and report its ID.", output_spec=OutputSpec("completed", entity_id_literal="hold-1"),
                 state_assertions=(RowMatch("holds", args, {"status": ("==", "released")}),),
                 allowed_writes=(WriteRule("holds", frozenset({"update"}), frozenset({"status"}),
                                           frozenset({("hold-1",)})),),
                 process_spec=ProcessSpec("normal_write", ("release",), expected_write_counts={"release": 1}),
                 signature_4d=(frozenset({"release"}), pattern, "l1_direct", "L1"),
                 tool_subgraph=("release",), read_write_pattern=pattern)
    driver = ScriptedDriver([call("release", args, 1), answer("hold-1")])
    task = compile_blueprint(bp, loaded)
    ledger: list[LedgerEntry] = []
    final = tmp_path / "final.db"
    rec = run_episode(env=loaded.env_factory(final), write_tools=loaded.write_tools, task=task, driver=driver,
                      seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                      policy_doc=loaded.spec_pack.policy_text(CLOCK), ledger_sink=ledger)
    assert rec.reward == 1.0
    rule = task.allowed_writes[0]
    args = (bp, loaded)
    evidence = (loaded.seed_db, final, tuple(ledger), rec.final_text)
    strong = mutation_checks(*args, task, *evidence)
    assert strong["collateral.sibling"] and strong["collateral.column.0"]
    broad_rows = mutation_checks(*args, replace(task, allowed_writes=(replace(rule, allowed_pks=None),)), *evidence)
    broad_cols = mutation_checks(*args, replace(task, allowed_writes=(replace(rule, allowed_columns=None),)), *evidence)
    assert broad_rows["collateral.sibling"] is False
    assert broad_cols["collateral.column.0"] is False
