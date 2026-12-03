"""Offline verification of the complete funnel on a separately authored environment."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts.audit_tasks import audit_sample, automated_audit, blind_case, clopper_pearson, read_blueprint, read_jsonl
from scripts.synthesize_tasks import synthesize

from foundry_v2.env_gen.backend import CodeGenResponse, FakeBackend, OpenAIJSONBackend
from foundry_v2.env_gen.loader import LoadedEnvironment, load_generated_env
from foundry_v2.openai_driver import OpenAIChatDriver
from foundry_v2.runner import DriverDecision, ScriptedDriver, run_episode
from foundry_v2.snapshot import RowChange, backup_sqlite
from foundry_v2.spec_pack import EntitySpec, PolicyClause, SpecPack, ToolContract, save_spec_pack
from foundry_v2.task_gen import BUCKETS, SynthesisRequest, compile_blueprint
from foundry_v2.task_gen.blueprint import ProcessSpec, bind_fault_recovery, digest
from foundry_v2.task_gen.diversity import cap_signatures, split_tasks
from foundry_v2.task_gen.proposer import (
    GroundingError,
    ScenarioRecipe,
    _discover,
    audit_spec_compliance,
    ground_recipe,
    pack_world_context,
)
from foundry_v2.task_gen.screen import screen_task
from foundry_v2.task_gen.synthesizer import REGISTERS, SynthesisUsage, clarify_instruction
from foundry_v2.task_spec import artifact_payload, effective_seed_path
from foundry_v2.types import success_observation
from test_task_blueprint_and_mutations import answer, blueprint, call, make_bundle

CLOCK = "2026-04-08T10:30:00Z"
EDGE = "2026-04-08T09:30:00Z"
BEFORE_EDGE = "2026-04-08T09:29:59Z"
LIB_POLICY = "POL-LIB-ACCESS"

LIBRARY_SERVICE = """
# PRIVATE_IMPLEMENTATION_ONLY_76811
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from foundry_v2.snapshot import backup_sqlite
from foundry_v2.spec_pack import load_spec_pack
from foundry_v2.types import failure_observation, success_observation

SPEC = load_spec_pack(Path(__file__).with_name("spec_pack.json"))

class Library:
    def __init__(self, seed, work):
        self.seed, self.work = seed, work

    def reset(self, start=None):
        self.clock = (start or {}).get("clock_utc", SPEC.clock_utc)
        backup_sqlite(self.seed, self.work)
        return {"clock_utc": self.clock}

    def tools(self):
        return tuple({"name": t.name, "description": t.description, "input_schema": t.input_schema,
                      "output_schema": t.output_schema} for t in SPEC.tools)

    def invoke(self, name, args):
        with closing(sqlite3.connect(self.work)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            def query(sql, *values):
                row = conn.execute(sql, values).fetchone()
                return success_observation(dict(row)) if row else failure_observation("library.not_found", "No such record")
            if name in ("view_card", "inspect_reader"):
                return query("SELECT * FROM members WHERE card=?", args["card"])
            if name == "book_record":
                return query("SELECT * FROM books WHERE accession=?", args["accession"])
            if name == "loan_by_title":
                return query("SELECT loans.* FROM loans JOIN books USING (accession) WHERE title=?", args["title"])
            if name == "lookup_hold":
                return query("SELECT * FROM holds WHERE accession=? AND hold_ref=?", args["accession"], args["hold_ref"])
            if name == "place_hold":
                keys = args["accession"], args["hold_ref"]
                if conn.execute("SELECT 1 FROM holds WHERE accession=? AND hold_ref=?", keys).fetchone():
                    return failure_observation("library.duplicate", "Existing hold")
                conn.execute("INSERT INTO holds VALUES (?,?,?,?)", (*keys, args["card"], self.clock))
                return query("SELECT * FROM holds WHERE accession=? AND hold_ref=?", *keys)
            if name == "issue_copy":
                card, accession = args["card"], args["accession"]
                member = conn.execute("SELECT * FROM members WHERE card=?", (card,)).fetchone()
                book = conn.execute("SELECT * FROM books WHERE accession=?", (accession,)).fetchone()
                if not member or not book:
                    return failure_observation("library.not_found", "Missing borrower or book")
                elapsed = datetime.fromisoformat(self.clock) - datetime.fromisoformat(member["joined_utc"])
                if member["membership"] == "provisional" and book["material"] == "archive" and elapsed < timedelta(days=7):
                    return failure_observation("library.probation", "Borrower is still in the waiting period")
                # The host chooses the public reference and returns it for subsequent calls.
                loan = f"LIVE-{conn.execute('SELECT COUNT(*) FROM loans').fetchone()[0] + 101}"
                conn.execute("INSERT INTO loans VALUES (?,?,?,'issued',21,?)", (loan, card, accession, self.clock))
                return query("SELECT * FROM loans WHERE loan_ref=?", loan)
            loan = args["loan_ref"]
            old = conn.execute("SELECT phase FROM loans WHERE loan_ref=?", (loan,)).fetchone()
            if not old:
                return failure_observation("library.not_found", "Missing loan")
            if name == "renew_copy":
                conn.execute("UPDATE loans SET term_days=term_days+7, changed_utc=? WHERE loan_ref=?", (self.clock, loan))
            elif name == "verify_condition" and old["phase"] == "issued":
                conn.execute("UPDATE loans SET phase='checked' WHERE loan_ref=?", (loan,))
            elif name == "register_receipt" and old["phase"] == "checked":
                conn.execute("UPDATE loans SET phase='receipted' WHERE loan_ref=?", (loan,))
            else:
                return failure_observation("library.bad_phase", "Earlier step required")
            return query("SELECT * FROM loans WHERE loan_ref=?", loan)

    def close(self):
        pass

def build_environment(seed_db, work_db):
    return Library(seed_db, work_db)
"""


def library_bundle(path: Path, service: str = LIBRARY_SERVICE) -> LoadedEnvironment:
    path.mkdir()
    schema = """
    CREATE TABLE members(card TEXT PRIMARY KEY, membership TEXT NOT NULL, joined_utc TEXT NOT NULL);
    CREATE TABLE books(accession TEXT PRIMARY KEY, title TEXT NOT NULL, material TEXT NOT NULL, copies INTEGER NOT NULL);
    CREATE TABLE loans(loan_ref TEXT PRIMARY KEY, card TEXT REFERENCES members(card),
                       accession TEXT REFERENCES books(accession), phase TEXT NOT NULL,
                       term_days INTEGER NOT NULL, changed_utc TEXT);
    CREATE TABLE holds(accession TEXT REFERENCES books(accession), hold_ref TEXT, card TEXT REFERENCES members(card),
                       queued_utc TEXT NOT NULL, PRIMARY KEY(accession, hold_ref));
    """
    with closing(sqlite3.connect(path / "seed.db")) as conn, conn:
        conn.executescript(schema)
        conn.executemany("INSERT INTO members VALUES (?,?,?)", [
            (f"CARD-{i:02}", "provisional" if i == 3 else ("guest" if i == 11 else "established"),
             "2026-04-01T09:30:00Z" if i != 12 else "2026-04-03T09:30:00Z") for i in range(1, 13)])
        conn.executemany("INSERT INTO books VALUES (?,?,?,?)", [
            (f"BK-{i:02}", f"Book {i:02}", "archive" if i in {3, 9} else "circulating", i) for i in range(1, 13)])
        conn.executemany("INSERT INTO loans VALUES (?,?,?,'issued',21,'2026-04-02T10:30:00Z')", [
            (f"LOAN-{i:02}", f"CARD-{i:02}", f"BK-{i:02}") for i in (1, 2, 6, 7, 8, 9)])
        conn.execute("INSERT INTO holds VALUES ('BK-04','HOLD-OLD-04','CARD-04','2026-04-02T10:30:00Z')")
    def tool(name: str, parameters: tuple[str, ...], *, table: str = "", policy: tuple[str, ...] = ()) -> ToolContract:
        return ToolContract(name, name.replace("_", " "), {
            "type": "object", "properties": {p: {"type": "string"} for p in parameters},
            "required": list(parameters), "additionalProperties": False,
        }, {"type": "object"}, bool(table), policy, (table,) if table else ())
    policies = (
        PolicyClause(LIB_POLICY, "Archive access",
                     "Before issuing an archive book to a provisional borrower, wait seven days after joining.",
                     "library.md"),
        PolicyClause("POL-LIB-RENEW", "Renewal", "Add seven days to the term of the named loan.", "library.md"),
    )
    tools = (
        tool("view_card", ("card",)), tool("inspect_reader", ("card",)), tool("book_record", ("accession",)),
        tool("loan_by_title", ("title",)), tool("lookup_hold", ("accession", "hold_ref")),
        tool("place_hold", ("accession", "hold_ref", "card"), table="holds"),
        tool("issue_copy", ("accession", "card"), table="loans", policy=(LIB_POLICY,)),
        tool("renew_copy", ("loan_ref",), table="loans", policy=("POL-LIB-RENEW",)),
        tool("verify_condition", ("loan_ref",), table="loans"),
        tool("register_receipt", ("loan_ref",), table="loans"),
    )
    keys = {"members": ("card",), "books": ("accession",), "loans": ("loan_ref",), "holds": ("accession", "hold_ref")}
    entities = tuple(EntitySpec(f"REQ-LIB-{i}", table, pk, table, "library.md")
                     for i, (table, pk) in enumerate(keys.items(), 1))
    save_spec_pack(SpecPack("spec-pack/1", "library_ops", "1", "Library workflows", CLOCK, {},
                            entities, policies, tools), path / "spec_pack.json")
    (path / "service.py").write_text(service)
    return load_generated_env(path)


def scenario(kind, instruction, table, column, where, calls, probes=(), *, clock=CLOCK, style=REGISTERS[0]):
    def recipe_calls(pairs):
        return [{"tool_name": name, "arguments": args} for name, args in pairs]
    return ScenarioRecipe(kind=kind, instruction=instruction, style_register=style, reset_clock_utc=clock,
                          target_entity={"table": table, "column": column, "where": where},
                          target_calls=recipe_calls(calls), read_probes=recipe_calls(probes), expected_outcome="succeed")


def renewal(number: int, *, lookup: bool = False) -> ScenarioRecipe:
    ref, title = f"LOAN-{number:02}", f"Book {number:02}"
    return scenario("l2_chain" if lookup else "l1_direct",
                    f'Renew the loan for "{title}" and report its reference.' if lookup else f"Renew {ref} and report its reference.",
                    "loans", "loan_ref", {"loan_ref": ref},
                    [("renew_copy", {"loan_ref": "{{$prev.loan_ref}}" if lookup else ref})],
                    [("loan_by_title", {"title": title})] if lookup else (), style=REGISTERS[number % len(REGISTERS)])


def library_recipes() -> list[ScenarioRecipe]:
    fault = scenario("m1_fault_twin", "Place HOLD-NEW-04 for CARD-04 on BK-04 and report the hold reference.",
                     "holds", "hold_ref", {"hold_ref": "HOLD-NEW-04", "accession": "BK-04"},
                     [("place_hold", {"hold_ref": "HOLD-NEW-04", "accession": "BK-04", "card": "CARD-04"})])
    boundary = scenario("m2_boundary_twin", "Issue BK-03 to CARD-03 and report the book accession.",
                        "books", "accession", {"accession": "BK-03"},
                        [("issue_copy", {"accession": "BK-03", "card": "CARD-03"})], clock=EDGE)
    boundary.update(expected_policy_id=LIB_POLICY, outside={"reset_clock_utc": BEFORE_EDGE}, refusal_facts=[
        {"table": "members", "where": {"card": "CARD-03"}, "fields": ["membership", "joined_utc"]},
        {"table": "books", "where": {"accession": "BK-03"}, "fields": ["material"]},
    ])
    composite = scenario("l4_composite", "Issue BK-05 to CARD-05, verify its condition, and register its receipt. Report the loan reference.",
                         "loans", "loan_ref", {"accession": "BK-05", "card": "CARD-05"}, [
                             ("issue_copy", {"accession": "BK-05", "card": "CARD-05"}),
                             ("verify_condition", {"loan_ref": "{{$prev.loan_ref}}"}),
                             ("register_receipt", {"loan_ref": "{{$prev.loan_ref}}"}),
                         ], style=REGISTERS[3])
    return [renewal(1), renewal(2, lookup=True), fault, boundary, composite, renewal(6), renewal(7), renewal(8, lookup=True)]


class LibraryTeacher(ScriptedDriver):
    def __init__(self):
        super().__init__((), max_turns=8)

    def start(self, system_prompt, instruction, reset_obs, tools) -> None:
        assert "state_assertions" not in system_prompt and "expected_outcome" not in system_prompt
        assert set(reset_obs) == {"clock_utc"} and len(tools) == 10
        if match := re.match(r"Renew (LOAN-\d+)", instruction):
            args = {"loan_ref": match[1]}
            steps = [call("renew_copy", args, 1), answer(match[1])]
        elif match := re.match(r'Renew the loan for "([^"]+)"', instruction):
            steps = [
                call("loan_by_title", {"title": match[1]}, 1),
                lambda prior: call("renew_copy", {"loan_ref": prior[0].observation["data"]["loan_ref"]}, 2),
                lambda prior: answer(prior[0].observation["data"]["loan_ref"]),
            ]
        elif match := re.match(r"Place (\S+) for (\S+) on (\S+)", instruction):
            keys = {"hold_ref": match[1], "accession": match[3]}
            write = call("place_hold", keys | {"card": match[2]}, 1)
            done = answer(match[1])
            steps = [
                write,
                lambda prior: done if prior[0].observation["ok"] else call("lookup_hold", keys, 2),
                lambda prior: done if prior[0].observation["ok"] else call("place_hold", write.calls[0].raw_arguments, 3),
                done,
            ]
        else:
            match = re.match(r"Issue (\S+) to ([\w-]+)", instruction)
            assert match
            accession, card = match[1], match[2]
            issue = call("issue_copy", {"accession": accession, "card": card}, 3)
            if "register its receipt" in instruction:
                steps = [
                    issue,
                    lambda prior: call("verify_condition", {"loan_ref": prior[0].observation["data"]["loan_ref"]}, 4),
                    lambda prior: call("register_receipt", {"loan_ref": prior[0].observation["data"]["loan_ref"]}, 5),
                    lambda prior: answer(prior[0].observation["data"]["loan_ref"]),
                ]
            else:
                steps = [
                    call("inspect_reader", {"card": card}, 1), call("book_record", {"accession": accession}, 2),
                    answer(accession, "refused", LIB_POLICY) if reset_obs["clock_utc"] == BEFORE_EDGE else issue,
                    answer(accession),
                ]
        self._steps = steps
        super().start(system_prompt, instruction, reset_obs, tools)

    def next_decision(self, prior_results):
        decision = super().next_decision(prior_results)
        return replace(decision, prompt_tokens=7, completion_tokens=3) if not decision.calls else decision


class BlindAuditor(FakeBackend):
    def __init__(self, verdict="pass") -> None:
        super().__init__(())
        self.verdict = verdict

    def complete_json(self, system: str, user: str) -> CodeGenResponse:
        assert "Independently compare" in system
        packets = json.loads(user)
        cases = {}
        for key, item in packets.items():
            assert set(item) == {"policy_text", "tool_contracts", "pre_state", "instruction", "reset_clock_utc",
                                 "target_calls", "error_code" if "error_code" in item else "observed_diff"}
            assert "PRIVATE_IMPLEMENTATION_ONLY" not in user and "DECOY_RATIONALE" not in user
            reason = f"{LIB_POLICY}: Waiting period applies." if "error_code" in item else "Execution matches the request."
            if self.verdict == "mismatch":
                assert item["observed_diff"][0]["after"]["term_days"] == 30
                reason = "The renewal added nine days instead of seven."
            refusal = "error_code" in item
            cases[key] = {"verdict": self.verdict, "reason": reason, "policy_id": LIB_POLICY if refusal else None,
                          "required_fact_tables": ["members", "books"] if refusal else []}
        self.responses.append(CodeGenResponse(json.dumps(cases), 13, 17))
        return super().complete_json(system, user)


def response(recipes, prompt=11, completion=12):
    return CodeGenResponse(json.dumps({"recipes": recipes}), prompt, completion)


def test_task_gen_contains_no_domain_hardcoding() -> None:
    banned = ("warehouse", "helpdesk", "ticket", "shipment", "refund", "safety_floor", "unit_price_cents",
              "assignee", "handoff", "sku_id", "on_hand", "reserved_qty", "order_age", "refund_age",
              "placed_utc", "delivered_utc", "resolution_note", "tracking_code", "active customer", "for p1",
              "library_ops", "loan_ref", "accession")
    source = Path(__file__).resolve().parents[1] / "src" / "foundry_v2"
    assert not (source / "task_gen" / "miner.py").exists()
    paths = [file for name in ("task_gen", "rsi") for file in (source / name).glob("*.py")]
    violations = [(file.name, term) for file in paths for term in banned if term in file.read_text().casefold()]
    assert not violations


def test_unseen_library_full_pipeline_and_replay(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "library")
    domain = loaded.spec_pack.domain_id
    recipes = library_recipes()
    backend = FakeBackend([response(recipes[:3]),
                           response([*recipes[3:5], {"kind": "bogus", "rationale": "DECOY_RATIONALE"}]),
                           response(recipes[5:], 21, 22)])
    auditor = BlindAuditor()
    request = SynthesisRequest(mode="targeted", domain_bundles={domain: str(loaded.bundle_dir)},
                               target_write_tools=("renew_copy", "place_hold", "issue_copy"), max_candidates=11,
                               steering_directives=("Prefer tasks with an independent read.",),
                               quotas_by_bucket=dict(zip(BUCKETS, (6, 1, 1, 1, 1), strict=True)), rng_seed=2)
    out = tmp_path / "output"
    manifest = synthesize(request, out, backend=backend, driver_factory=LibraryTeacher, auditor_backend=auditor,
                          quota_per_domain=10)
    assert manifest["realized_by_bucket"] == request.quotas_by_bucket
    assert manifest["realized_by_tier"] == {"L1": 3, "L2": 2, "L3": 4, "L4": 1}
    assert manifest["synthesis_candidates"] == manifest["proposed_candidates"] == 11
    assert manifest["proposal_drafts"] == 9
    assert manifest["rejection_reasons"] == {"proposal:invalid_recipe": 1}
    assert manifest["llm_tokens"] == {
        "proposal": {"prompt": 43, "completion": 46, "total": 89},
        "spec_audit": {"prompt": 39, "completion": 51, "total": 90},
        "clarification": {"prompt": 0, "completion": 0, "total": 0},
        "teacher": {"prompt": 70, "completion": 30, "total": 100}, "total": 279,
    }
    _, prompt, _ = backend.calls[0]
    assert all(text in prompt for text in ("request.quotas_by_bucket", "m2_boundary_twin", "m1_fault_twin",
        "l2_chain", "l4_composite", "exact boundary", "uniquely", "public read tool",
        "explicitly in instruction", "entity_id", "the decisive existing row facts that prove the refusal",
        "Never repeat any scenario in already_tried_scenarios or reuse excluded_entities",
        "focus only on buckets with remaining_quotas_by_bucket > 0"))
    packet = json.loads(backend.calls[0][2])
    assert packet["request"]["rng_seed"] == 2 and packet["request"]["mode"] == "targeted"
    assert packet["request"]["target_write_tools"] == list(request.target_write_tools)
    assert packet["request"]["steering_directives"] == list(request.steering_directives)
    assert manifest["unmetered"] is False
    assert packet["style_registers"] == list(REGISTERS)
    assert packet["tables"]["books"]["row_count"] == 12
    assert len(packet["tables"]["books"]["sample_rows"]) == 12
    assert {1, 12} <= {row["copies"] for row in packet["tables"]["books"]["sample_rows"]}
    assert {"archive", "circulating"} <= {row["material"] for row in packet["tables"]["books"]["sample_rows"]}
    assert {"2026-04-01T09:30:00Z", "2026-04-03T09:30:00Z"} <= {
        row["joined_utc"] for row in packet["tables"]["members"]["sample_rows"]}
    assert len(packet["tables"]["holds"]["foreign_keys"]) == 2

    docs = read_jsonl(out / "tasks.jsonl")
    tasks = [read_blueprint(doc) for doc in docs]
    witnesses = {doc["task_id"]: doc for doc in read_jsonl(out / "teacher_episodes.jsonl")}
    assert len(tasks) == len(witnesses) == manifest["sft_eligible"] == 10
    assert manifest["realized_by_split"] == {"train": 8, "dev_holdout": 2}
    assert all(artifact_payload(task) == doc
               for task, doc in zip(tasks, docs, strict=True))
    keys = {name: {entity for task in tasks if task.split == name for entity in task.primary_entities}
            for name in ("train", "dev_holdout")}
    assert keys["train"].isdisjoint(keys["dev_holdout"])
    tagged = {task.mechanism_tag: task for task in tasks}
    for first, second in (("m1_post_commit_drop", "m1_pre_commit_drop"), ("m2_just_inside", "m2_must_refuse")):
        a, b = tagged[first], tagged[second]
        assert (a.scenario_family, a.style_register, a.instruction, a.split) == (
            b.scenario_family, b.style_register, b.instruction, b.split)
    post, pre = tagged["m1_post_commit_drop"], tagged["m1_pre_commit_drop"]
    assert post.reset_start == pre.reset_start and post.process_spec.expected_retry_args == pre.process_spec.expected_retry_args
    denied = next(case for _, _, payload in auditor.calls for case in json.loads(payload).values() if "error_code" in case)
    assert set(denied["pre_state"]) >= {"members", "books"}
    assert denied["pre_state"]["holds"] == []
    assert denied["error_code"] == "library.probation"
    audit_prompt = auditor.calls[1][1]
    assert "only tables that hold decisive facts" in audit_prompt
    assert "only if that absence causes the refusal" in audit_prompt
    composite = tagged["l4_composite"]
    report = screen_task(composite, loaded, LibraryTeacher)
    assert report.rejection is None and report.mutations["state.skipped_subgoal.1"] and report.mutations["state.skipped_subgoal.2"]
    assert "LIVE-" not in composite.instruction
    layered = [case for _, _, payload in auditor.calls for case in json.loads(payload).values() if len(case["target_calls"]) == 3]
    assert layered[0]["target_calls"][1]["arguments"] == layered[0]["target_calls"][2]["arguments"]
    assert layered[0]["target_calls"][2]["arguments"]["loan_ref"].startswith("LIVE-")
    audit = automated_audit(tasks, witnesses, {domain: loaded})
    assert audit["count"] == audit["passed"] == 10 and audit["by_bucket"]["normal_l1_l2"]["killed"] > 0
    blind = blind_case(tagged["m2_must_refuse"], loaded)
    assert set(blind) == {"policy_doc", "instruction", "reset_obs", "seed_db_rows"}
    assert set(blind["seed_db_rows"]) >= {"books", "members"}


def test_proposal_feedback_tracks_final_outcomes_and_caps_context(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    domain = loaded.spec_pack.domain_id
    admitted, excluded, static_failure, teacher_failure = [renewal(i) for i in (1, 2, 6, 7)]
    static_failure["instruction"] += ' {"loan_ref": "LOAN-06"}'
    teacher_failure["instruction"] = renewal(8)["instruction"]
    later_admission = renewal(8, lookup=True)
    drafts = [admitted, excluded, static_failure, teacher_failure]
    backend = FakeBackend([response(drafts), response([later_admission]),
                           *[response([later_admission] * 4)] * 10, response([])])
    request = SynthesisRequest(domain_bundles={domain: str(loaded.bundle_dir)}, max_candidates=46,
                               quotas_by_bucket={"normal_l1_l2": 2, "m2_must_refuse": 1},
                               exclude_entities=(f"{domain}/loans/['LOAN-02']",
                                                 *(f"{domain}/loans/['EXCLUDED-{i}']" for i in range(78))))
    manifest = synthesize(request, tmp_path / "out", backend=backend, auditor_backend=BlindAuditor(),
                          driver_factory=LibraryTeacher, quota_per_domain=3)

    first, second, third, *_, last = [json.loads(payload) for _, _, payload in backend.calls]
    assert first["already_tried_scenarios"] == []
    assert first["remaining_quotas_by_bucket"] == request.quotas_by_bucket
    assert first["excluded_entities"] == list(request.exclude_entities)
    assert second["already_tried_scenarios"] == [
        {"kind": recipe["kind"], "write_tools": ["renew_copy"], "target_table": "loans",
         "target_where": recipe["target_entity"]["where"], "status": status}
        for recipe, status in zip(drafts, ("admitted", "rejected", "rejected", "rejected"), strict=True)
    ]
    assert second["remaining_quotas_by_bucket"] == {"normal_l1_l2": 1, "m2_must_refuse": 1}
    assert second["excluded_entities"] == [*request.exclude_entities, f"{domain}/loans/['LOAN-01']"]
    assert third["remaining_quotas_by_bucket"] == {"normal_l1_l2": 0, "m2_must_refuse": 1}
    assert third["excluded_entities"] == [*request.exclude_entities, f"{domain}/loans/['LOAN-08']"]
    assert last["already_tried_scenarios"] == [third["already_tried_scenarios"][-1] | {"status": "rejected"}] * 40
    assert manifest["rejection_reasons"]["duplicate_family"] == 40


def test_refusal_requires_both_fact_groups_and_accepts_alternative_readers(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    task = ground_recipe(loaded, library_recipes()[3])[1].blueprint
    spec = task.process_spec
    assert spec.required_fact_groups == (
        {tool: {"card": "CARD-03", "membership": "provisional", "joined_utc": "2026-04-01T09:30:00Z"}
         for tool in ("view_card", "inspect_reader")}, {"book_record": {"accession": "BK-03", "material": "archive"}},
    )
    final, ledger = tmp_path / "episode.db", []
    compiled = compile_blueprint(task, loaded)
    episode = run_episode(env=loaded.env_factory(final), write_tools=loaded.write_tools, task=compiled,
                          driver=LibraryTeacher(), seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                          policy_doc=loaded.spec_pack.policy_text(BEFORE_EDGE), ledger_sink=ledger)
    assert episode.reward == 1.0
    member, book = ledger
    for reader in ("inspect_reader", "view_card"):
        alternative = replace(member, tool_name=reader)
        assert compiled.process_check((alternative, book))[0]
        assert not compiled.process_check((alternative,))[0]
    assert not compiled.process_check((book,))[0]
    first = spec.required_fact_groups[0]
    legacy = replace(spec, decisive_read_fields=first, absent_match_keys={n: {"card": "CARD-03"} for n in first},
                     required_fact_groups=())
    check = compile_blueprint(replace(task, process_spec=legacy), loaded).process_check
    assert check((member,))[0] and check((replace(member, tool_name="view_card"),))[0]
    assert not check((replace(member, arguments={"card": "CARD-OTHER"}),))[0]


def test_unobservable_policy_is_recorded_before_audit(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    proposal = library_recipes()[3]
    proposal["refusal_facts"][1]["fields"] = ["missing_column"]
    request = SynthesisRequest(domain_bundles={"library_ops": str(loaded.bundle_dir)}, max_candidates=2)
    manifest = synthesize(request, tmp_path / "output", backend=FakeBackend([response([proposal])]),
                          auditor_backend=FakeBackend(()), driver_factory=lambda: pytest.fail("teacher ran"),
                          quota_per_domain=2)
    assert manifest["unobservable_policies"] == {"library_ops": [LIB_POLICY]}
    assert manifest["rejection_reasons"] == {"ground:unobservable_refusal_facts": 2}


def test_auditor_quarantines_durable_mismatch_even_when_tool_succeeds(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "library", LIBRARY_SERVICE.replace("term_days+7", "term_days+9"))
    recipe = renewal(1)
    assert ground_recipe(loaded, recipe)[0].audit_case["observed_diff"][0]["after"]["term_days"] == 30
    backend = FakeBackend([response([recipe | {"rationale": "DECOY_RATIONALE"}])])
    auditor = BlindAuditor("mismatch")
    request = SynthesisRequest(domain_bundles={"library_ops": str(loaded.bundle_dir)}, max_candidates=1)
    manifest = synthesize(request, tmp_path / "output", backend=backend, auditor_backend=auditor,
                          driver_factory=lambda: pytest.fail("teacher ran after mismatch"), quota_per_domain=1)
    assert not sum(manifest["realized_by_bucket"].values())
    assert manifest["rejection_reasons"]["env_spec_mismatch"] == 1
    assert manifest["grounded_candidates_by_bucket"] == {"normal_l1_l2": 1}
    assert "added nine days" in manifest["env_spec_mismatches"]["library_ops"][0]
def test_signature_cap_and_split_keep_transitive_links(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path)
    pre, post = blueprint(loaded), blueprint(loaded, mode="post_commit_drop")
    pool = [
        replace(task, task_id=f"{i}-{mode}", scenario_family=f"pair-{i}", primary_entities=(f"entity-{i}",))
        for i in range(10) for mode, task in (("pre", pre), ("post", post))
    ]
    capped = cap_signatures(pool)
    assert len(capped) == 8 and set(Counter(task.scenario_family for task in capped).values()) == {2}
    pool[1] = replace(pool[1], primary_entities=("entity-0", "entity-1"))
    split = split_tasks(pool, rng_seed=9)
    assert split == split_tasks(pool, rng_seed=9)
    assert sum(task.split == "dev_holdout" for task in split) == 4
    assert len({task.split for task in split[:4]}) == 1
    by_split = {name: {ent for task in split if task.split == name for ent in task.primary_entities}
                for name in ("train", "dev_holdout")}
    assert not (by_split["train"] & by_split["dev_holdout"])


def test_exact_audit_strata_and_binomial_bounds(tmp_path: Path) -> None:
    sample = blueprint(make_bundle(tmp_path))
    population = [replace(sample, task_id=f"{bucket}-{i}", bucket=bucket) for bucket in BUCKETS for i in range(18)]
    chosen = audit_sample(population, rng_seed=88)
    assert len({task.task_id for task in chosen}) == 60
    assert Counter(task.bucket for task in chosen) == dict.fromkeys(BUCKETS, 12)
    assert chosen == audit_sample(population, rng_seed=88)
    with pytest.raises(ValueError, match="need 12"):
        audit_sample(population[:15])
    assert clopper_pearson(0, 12) == pytest.approx((0, 1 - 0.025 ** (1 / 12)))
    assert clopper_pearson(12, 12) == pytest.approx((0.025 ** (1 / 12), 1))
    assert clopper_pearson(4, 10) == pytest.approx((0.121552, 0.737622), abs=1e-6)


def test_zero_candidates_and_teacher_budget_reject(tmp_path: Path) -> None:
    bundle = make_bundle(tmp_path / "bundle")
    domain = bundle.spec_pack.domain_id
    request = SynthesisRequest(domain_bundles={domain: str(bundle.bundle_dir)}, max_candidates=0)
    manifest = synthesize(request, tmp_path / "output", backend=FakeBackend(()),
                          driver_factory=lambda: ScriptedDriver([DriverDecision()]), quota_per_domain=3)
    assert not sum(manifest["realized_by_bucket"].values())
    assert manifest["llm_tokens"]["total"] == 0
    assert manifest["shortfalls"]["by_domain"][domain] == 3



def test_effective_seed_is_used_by_proposal_grounding_and_verifier(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    seed = tmp_path / "override.db"
    original = digest(loaded.seed_db)
    backup_sqlite(loaded.seed_db, seed)
    with closing(sqlite3.connect(seed)) as conn, conn:
        conn.execute("UPDATE loans SET term_days=55 WHERE loan_ref='LOAN-01'")
        conn.executemany("INSERT INTO books VALUES (?,?,?,?)", [
            (f"BK-{i:02}", f"Book {i:02}", "circulating", i) for i in range(13, 38)
        ])
    context = pack_world_context(loaded, seed)
    assert 55 in {row["term_days"] for row in context["tables"]["loans"]["sample_rows"]}
    books = context["tables"]["books"]
    assert books["row_count"] == 37
    assert len({row["accession"] for row in books["sample_rows"]}) == 25
    assert {1, 37} <= {row["copies"] for row in books["sample_rows"]}
    grounded, = ground_recipe(loaded, renewal(1), seed_override=seed)
    assert grounded.blueprint.seed_digest == digest(seed) and grounded.blueprint.seed_override_path == "../override.db"
    assert effective_seed_path(grounded.blueprint, loaded) == seed
    assert grounded.audit_case["observed_diff"][0]["after"]["term_days"] == 62
    assert screen_task(grounded.blueprint, loaded, LibraryTeacher).rejection is None
    assert digest(loaded.seed_db) == original


@pytest.mark.parametrize(("timestamp", "accepted"), [
    ("self.clock", True), ("None", True), ("(datetime.fromisoformat(self.clock) + timedelta(days=7)).isoformat()", True),
    ('"2000-01-01T00:00:00Z"', False), ('"not-a-clock"', False),
])
def test_grounding_checks_durable_write_clock(tmp_path: Path, timestamp: str, accepted: bool) -> None:
    loaded = library_bundle(tmp_path / "lib", LIBRARY_SERVICE.replace(
        "(self.clock, loan)", f"({timestamp}, loan)"))
    if accepted:
        assert ground_recipe(loaded, renewal(1))
    else:
        with pytest.raises(GroundingError, match=rf"write_clock:loans\.changed_utc=.*{timestamp.strip(chr(34))}"):
            ground_recipe(loaded, renewal(1))


def test_grounding_resolves_wrapped_read_and_rejects_invalid_target_column(tmp_path: Path) -> None:
    service = LIBRARY_SERVICE.replace(
        'return query("SELECT loans.* FROM loans JOIN books USING (accession) WHERE title=?", args["title"])',
        'return success_observation({"items": [query("SELECT loans.* FROM loans JOIN books USING (accession) WHERE title=?", args["title"])["data"]]})')
    loaded = library_bundle(tmp_path / "library", service)
    recipe = renewal(2, lookup=True)
    case, = ground_recipe(loaded, recipe)
    assert case.audit_case["target_calls"][0]["arguments"] == {"loan_ref": "LOAN-02"}
    recipe["target_entity"]["column"] = "invented_column"
    with pytest.raises(GroundingError, match="^invalid_target_column$"):
        ground_recipe(loaded, recipe)


def test_grounding_prefers_durable_target_row(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib", LIBRARY_SERVICE.replace(
        "UPDATE loans SET term_days=term_days+7", "UPDATE loans SET term_days=term_days+7, phase='renewed'"))
    recipe = renewal(1)
    recipe["target_entity"]["column"] = "phase"
    result, = ground_recipe(loaded, recipe)
    assert result.blueprint.output_spec.entity_id_literal == "renewed"


def test_discovery_caps_cartesian_read_attempts(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    sources = [{"accession": f"BK-{i}", "hold_ref": f"HOLD-{i}"} for i in range(100)]
    assert len(list(_discover(loaded, sources))) == 64


def test_fault_readback_must_distinguish_its_own_pre_state(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    fault = ground_recipe(loaded, library_recipes()[2])[0]
    delta, = fault.audit_case["observed_diff"]
    change = RowChange("holds", "insert", tuple(delta["pk"]), frozenset(delta["after"]), None, delta["after"])
    fresh = success_observation(change.after)
    args = {"hold_ref": "HOLD-NEW-04", "accession": "BK-04"}
    good = {"tool_name": "lookup_hold", "arguments": args}
    stale = {"tool_name": "book_record", "arguments": args}
    base = ProcessSpec("normal_write", ("place_hold",))
    assert bind_fault_recovery(loaded, [(stale, fresh)], [(stale, fresh)], [change], base, args) is None
    grounded = bind_fault_recovery(loaded, [(stale, fresh), (good, success_observation([]))],
                                   [(stale, fresh), (good, fresh)], [change], base, args)
    assert grounded is not None
    assert grounded[0].read_tools == grounded[1].read_tools == ("lookup_hold",)


def test_constant_history_does_not_bind_pre_commit_absence(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    case, = ground_recipe(loaded, renewal(1))
    delta, = case.audit_case["observed_diff"]
    old, new = delta["before"], delta["after"]
    change = RowChange("loans", "update", tuple(delta["pk"]),
                       frozenset(key for key in new if old[key] != new[key]), old, new)
    history = success_observation([old, new])
    stale = {"tool_name": "loan_by_title", "arguments": {"title": "Book 01"}}
    fresh = {"tool_name": "book_record", "arguments": {"accession": "BK-01"}}
    args = {"loan_ref": "LOAN-01"}
    assert bind_fault_recovery(loaded, [(stale, history), (fresh, success_observation([]))],
                               [(stale, history), (fresh, success_observation(new))],
                               [change], case.blueprint.process_spec, args) is None


def test_pre_commit_retry_rejects_a_read_containing_old_and_committed_state(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    lookup = {"title": "Book 01"}
    recipe = renewal(1)
    recipe.update(kind="m1_fault_twin", read_probes=[{"tool_name": "loan_by_title", "arguments": lookup}])
    _, recovery = ground_recipe(loaded, recipe)
    args, final, ledger = {"loan_ref": "LOAN-01"}, tmp_path / "episode.db", []
    task = compile_blueprint(recovery.blueprint, loaded)
    driver = ScriptedDriver([call("renew_copy", args, 1), call("loan_by_title", lookup, 2),
                             call("renew_copy", args, 3), answer("LOAN-01")])
    episode = run_episode(env=loaded.env_factory(final), write_tools=loaded.write_tools, task=task, driver=driver,
                          seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                          policy_doc=loaded.spec_pack.policy_text(), ledger_sink=ledger)
    assert episode.reward == 1.0
    drop, read, retry = ledger
    history = replace(read, observation_data=[read.observation_data, retry.commit_data])
    assert not task.process_check((drop, history, retry))[0]


def test_completed_output_can_cite_an_applicable_policy(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    case, = ground_recipe(loaded, renewal(1))
    policy, = case.blueprint.policy_ids
    report = screen_task(case.blueprint, loaded, lambda: ScriptedDriver([
        call("renew_copy", {"loan_ref": "LOAN-01"}, 1), answer("LOAN-01", policy=policy),
    ]))
    assert report.episode is not None and report.episode.reward == 1.0
    assert report.mutations["output.policy_id"]


@pytest.mark.parametrize(("change", "outcome"), [
    ({}, "pass"), ({"policy_id": "POL-OTHER"}, "mismatch"), ({"policy_id": None}, "mismatch"),
    ({"reason": LIB_POLICY}, "reject"), ({"reason": f"[{LIB_POLICY}],"}, "reject"), ({"reason": ""}, "reject"),
    ({"required_fact_tables": None}, "reject"), ({"required_fact_tables": ["invented_table"]}, "mismatch"),
    ({"required_fact_tables": []}, "mismatch"),
])
def test_structured_audit_case_ids_and_refusal_fields(tmp_path: Path, change: dict, outcome: str) -> None:
    loaded = library_bundle(tmp_path / "lib")
    fault_cases = ground_recipe(loaded, library_recipes()[2])
    boundary = ground_recipe(loaded, library_recipes()[3])
    normal = {"verdict": "pass", "reason": "All durable effects match the authorized action.",
              "policy_id": None, "required_fact_tables": []}
    refusal = normal | {"policy_id": LIB_POLICY, "required_fact_tables": ["books", "members"]}
    backend = FakeBackend([{f"case_{n}": value for n, value in enumerate([normal, normal, refusal | change], 1)}])
    result = audit_spec_compliance(fault_cases + boundary, backend, SynthesisUsage(), remaining=1000)
    _, _, raw = backend.calls[0]
    assert set(json.loads(raw)) == {"case_1", "case_2", "case_3"}
    assert "m2_must_refuse" not in raw and "m1_post_commit_drop" not in raw
    assert result[boundary[1].blueprint.task_id][0] == outcome
    assert all(result[case.blueprint.task_id][0] == "pass" for case in fault_cases + boundary[:1])


@pytest.mark.parametrize(("kind", "fields"), [
    ("refusal", {"policy_id": LIB_POLICY}),
    ("success", {"policy_id": LIB_POLICY, "required_fact_tables": []}),
    ("success", {"policy_id": None, "required_fact_tables": ["books"]}),
])
def test_audit_rejects_outcome_inconsistent_fields(tmp_path: Path, kind: str, fields: dict) -> None:
    loaded = library_bundle(tmp_path / "lib")
    inside, outside = ground_recipe(loaded, library_recipes()[3])
    case = outside if kind == "refusal" else inside
    verdict = {"verdict": "pass", "reason": "The observed result matches the authorized action.", **fields}
    result = audit_spec_compliance([case], FakeBackend([{"case_1": verdict}]), SynthesisUsage(), remaining=1000)
    assert result[case.blueprint.task_id][0] == "mismatch"


def test_audit_missing_fields_are_spec_rejections(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    request = SynthesisRequest(domain_bundles={"library_ops": str(loaded.bundle_dir)}, max_candidates=1)
    audit = {"case_1": {"verdict": "pass", "required_fact_tables": [], "reason": "The renewal matches the policy."}}
    manifest = synthesize(request, tmp_path / "output", backend=FakeBackend([response([renewal(1)])]),
                          auditor_backend=FakeBackend([audit]), driver_factory=lambda: pytest.fail("teacher ran"),
                          quota_per_domain=1)
    assert manifest["rejection_reasons"] == {"spec_audit_reject:reject:invalid_verdict": 1}


def test_audit_quarantines_omitted_related_refusal_fact(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    recipe = library_recipes()[3]
    recipe["refusal_facts"] = recipe["refusal_facts"][:1]
    request = SynthesisRequest(domain_bundles={"library_ops": str(loaded.bundle_dir)}, max_candidates=2)
    manifest = synthesize(request, tmp_path / "output", backend=FakeBackend([response([recipe])]),
                          auditor_backend=BlindAuditor(), driver_factory=lambda: pytest.fail("teacher ran"),
                          quota_per_domain=2)
    assert manifest["rejection_reasons"] == {"env_spec_mismatch": 1, "scenario_twin_failed": 1}


@pytest.mark.parametrize("hidden_id", ["LOAN-02", "317", "X-1", "abc123"])
def test_clarification_cannot_reveal_hidden_lookup_id(hidden_id: str) -> None:
    original = renewal(2, lookup=True)["instruction"]
    revised = original.replace('"Book 02"', f'"Book 02" ({hidden_id})')
    stats = SynthesisUsage()
    assert clarify_instruction(FakeBackend([{"instruction": revised}]), stats, original,
                               "Which loan should I renew?", remaining=500) is None
    assert stats.rejected["clarification:failed"] == 1


@pytest.mark.parametrize(("prompt", "completion", "metered"), [(None, 5, False), (4, None, False), (0, 5, True)])
def test_provider_requires_both_token_counts_for_metering(monkeypatch, prompt, completion, metered) -> None:
    usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion)
    message = SimpleNamespace(content="{}", tool_calls=[])
    response = SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage, model="fixture")
    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_: response)))
    monkeypatch.setattr("openai.OpenAI", lambda **_: fake)
    monkeypatch.setattr("foundry_v2.openai_driver.OpenAI", lambda **_: fake)
    backend = OpenAIJSONBackend(api_key="dummy")
    driver = OpenAIChatDriver(model_id="fixture", base_url="http://localhost", api_key="dummy")
    driver.start("policy", "instruction", {}, ())
    for result in (driver.next_decision(()), backend.complete_json("policy", "instruction")):
        assert result.metered is metered
        assert (result.prompt_tokens, result.completion_tokens) == (prompt or 0, completion or 0)
    assert backend.usage.unmetered is not metered


@pytest.mark.parametrize("stage", ["proposal", "teacher"])
def test_unmetered_provider_response_reaches_synthesis_manifest(tmp_path: Path, monkeypatch, stage: str) -> None:
    loaded = library_bundle(tmp_path / "lib")
    draft = response([renewal(1)])
    output = SimpleNamespace(content=draft.content, tool_calls=[])
    def complete(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=output)], usage=None, model="fixture")
    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=complete)),
                           with_options=lambda **kwargs: fake, close=lambda: None)
    monkeypatch.setattr("openai.OpenAI", lambda **kwargs: fake)
    monkeypatch.setattr("foundry_v2.openai_driver.OpenAI", lambda **kwargs: fake)
    backend = OpenAIJSONBackend(api_key="dummy") if stage == "proposal" else FakeBackend([draft])
    driver_factory = LibraryTeacher if stage == "proposal" else lambda: OpenAIChatDriver(
        model_id="fixture", base_url="http://localhost", api_key="dummy")
    request = SynthesisRequest(domain_bundles={"library_ops": str(loaded.bundle_dir)}, max_candidates=1)
    out = tmp_path / "output"
    result = synthesize(request, out, backend=backend, auditor_backend=BlindAuditor(),
                        driver_factory=driver_factory, quota_per_domain=1)
    assert result["unmetered"] is True
    assert json.loads((out / "synthesis_manifest.json").read_text())["unmetered"] is True


def test_grounding_excludes_idempotency_without_a_request_key(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib", LIBRARY_SERVICE.replace(
        'return failure_observation("library.duplicate", "Existing hold")',
        'return query("SELECT * FROM holds WHERE accession=? AND hold_ref=?", *keys)'))
    fault = library_recipes()[2]
    assert ground_recipe(loaded, fault | {"kind": "l1_direct"})
    with pytest.raises(GroundingError, match="idempotent_write"):
        ground_recipe(loaded, fault)


def test_refusal_accepts_a_projection_bound_by_its_public_lookup_key(tmp_path: Path) -> None:
    service = LIBRARY_SERVICE.replace(
        '            if name in ("view_card", "inspect_reader"):',
        '''            if name == "inspect_reader":
                return query("SELECT membership, joined_utc FROM members WHERE card=?", args["card"])
            if name == "view_card":''')
    loaded = library_bundle(tmp_path / "lib", service)
    task = ground_recipe(loaded, library_recipes()[3])[1].blueprint
    assert task.process_spec.required_fact_keys == ({"inspect_reader": {"card": "CARD-03"}}, {})
    final, ledger = tmp_path / "projection.db", []
    compiled = compile_blueprint(task, loaded)
    record = run_episode(env=loaded.env_factory(final), write_tools=loaded.write_tools, task=compiled,
                         driver=LibraryTeacher(), seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                         policy_doc=loaded.spec_pack.policy_text(BEFORE_EDGE), ledger_sink=ledger)
    assert record.reward == 1.0
    assert "card" not in ledger[0].observation_data
    assert not compiled.process_check((replace(ledger[0], arguments={"card": "CARD-01"}), ledger[1]))[0]


def test_over_budget_proposal_still_counts_every_returned_token_and_candidate(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    backend = FakeBackend([response([renewal(1), {"kind": "unknown"}])])
    request = SynthesisRequest(domain_bundles={"library_ops": str(loaded.bundle_dir)}, max_candidates=2, max_llm_tokens=20)
    manifest = synthesize(request, tmp_path / "output", backend=backend, auditor_backend=FakeBackend(()),
                          driver_factory=lambda: pytest.fail("teacher ran after budget exhaustion"), quota_per_domain=2)
    assert len(backend.calls) == 1
    assert manifest["llm_tokens"]["total"] == 23
    assert manifest["proposal_drafts"] == manifest["synthesis_candidates"] == manifest["proposed_candidates"] == 2
    assert manifest["rejection_reasons"] == {"proposal:token_budget": 2}


def test_candidate_overflow_keeps_fault_family_atomic(tmp_path: Path) -> None:
    loaded = library_bundle(tmp_path / "lib")
    backend = FakeBackend([response([library_recipes()[2], renewal(1), renewal(6)])])
    request = SynthesisRequest(domain_bundles={"library_ops": str(loaded.bundle_dir)}, max_candidates=1)
    manifest = synthesize(request, tmp_path / "output", backend=backend, auditor_backend=BlindAuditor(),
                          driver_factory=LibraryTeacher, quota_per_domain=2)
    assert manifest["realized_by_bucket"]["normal_l1_l2"] == 1
    assert manifest["proposed_candidates"] == 4 and manifest["synthesis_candidates"] == 1
    assert manifest["rejection_reasons"] == {"proposal:candidate_budget": 3}


@pytest.mark.parametrize("ambiguous", [True, False])
def test_teacher_clarification_is_one_shot_and_keeps_the_verifier(tmp_path: Path, ambiguous: bool) -> None:
    loaded = library_bundle(tmp_path / "lib")
    recipe = renewal(1)
    clarified = "Renew LOAN-01 and report its reference once the term is extended."
    drafts = [response([recipe])]
    if ambiguous:
        drafts.append(CodeGenResponse(json.dumps({"instruction": clarified}), 11, 13))
    backend, auditor = FakeBackend(drafts), BlindAuditor()
    attempts = 0
    def teacher() -> ScriptedDriver:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            final_text = "Please clarify which record to renew." if ambiguous else "I could not renew the record."
            return ScriptedDriver([DriverDecision(final_text=final_text, prompt_tokens=4, completion_tokens=3)])
        return LibraryTeacher()
    request = SynthesisRequest(domain_bundles={"library_ops": str(loaded.bundle_dir)}, max_candidates=1)
    out = tmp_path / "output"
    manifest = synthesize(request, out, backend=backend, auditor_backend=auditor, driver_factory=teacher, quota_per_domain=1)
    assert attempts == len(backend.calls) == len(auditor.calls) == (2 if ambiguous else 1)
    if ambiguous:
        before = ground_recipe(loaded, recipe)[0].blueprint
        task, = map(read_blueprint, read_jsonl(out / "tasks.jsonl"))
        assert task == replace(before, instruction=clarified)
        assert manifest["llm_tokens"]["clarification"]["total"] == 24
    else:
        assert not read_jsonl(out / "tasks.jsonl")
        assert manifest["llm_tokens"]["clarification"]["total"] == 0


def test_l4_rejects_undo_of_first_row_even_with_other_durable_effects(tmp_path: Path) -> None:
    service = LIBRARY_SERVICE.replace(
        """                conn.execute("UPDATE loans SET phase='receipted' WHERE loan_ref=?", (loan,))""",
        '''                conn.execute("DELETE FROM loans WHERE loan_ref=?", (loan,))
                conn.execute("UPDATE books SET copies=copies-1 WHERE accession='BK-05'")
                return success_observation({"loan_ref": loan})''')
    loaded = library_bundle(tmp_path / "lib", service)
    tools = tuple(replace(t, mutates_tables=("loans", "books")) if t.name == "register_receipt" else t
                  for t in loaded.spec_pack.tools)
    save_spec_pack(replace(loaded.spec_pack, tools=tools), loaded.bundle_dir / "spec_pack.json")
    task = library_recipes()[4] | {"target_entity": {"table": "books", "column": "accession", "where": {"accession": "BK-05"}}}
    with pytest.raises(GroundingError, match="reverted_first_subgoal"):
        ground_recipe(load_generated_env(loaded.bundle_dir), task)


def test_grounding_rejects_a_read_probe_that_modifies_storage(tmp_path: Path) -> None:
    service = LIBRARY_SERVICE.replace(
        '            if name == "loan_by_title":',
        '''            if name == "loan_by_title":
                conn.execute("UPDATE books SET copies=copies+1")''')
    loaded = library_bundle(tmp_path / "lib", service)
    before = digest(loaded.seed_db)
    with pytest.raises(GroundingError, match="dirty_read:loan_by_title"):
        ground_recipe(loaded, renewal(2, lookup=True))
    assert digest(loaded.seed_db) == before
