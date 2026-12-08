"""Task-spec and public screening contracts on an unrelated library service."""

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_v2.env_gen.backend import OpenAIJSONBackend
from foundry_v2.env_gen.loader import LoadedEnvironment, load_env_package, write_env_package
from foundry_v2.openai_driver import OpenAIChatDriver
from foundry_v2.proxy import FaultRule
from foundry_v2.publish.audit import audit_sample, clopper_pearson
from foundry_v2.runner import DriverCall, DriverDecision, ScriptedDriver, run_episode
from foundry_v2.spec_pack import EntitySpec, PolicyClause, SpecPack, ToolContract
from foundry_v2.task_gen.admission import capture
from foundry_v2.task_gen.grounding import bind_fault_recovery, obligations
from foundry_v2.task_spec.blueprint import (
    BUCKETS,
    OutputSpec,
    ProcessSpec,
    TaskBlueprint,
    bundle_digest,
    compile_blueprint,
    digest,
)
from foundry_v2.task_spec.contracts import CallStep, TurnGroup
from foundry_v2.task_spec.screen import screen_task
from foundry_v2.types import failure_observation, success_observation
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

SPEC = load_spec_pack(Path(__file__).resolve().parents[1] / "spec_pack.json")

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
            if name == "lookup_catalog":
                table = "members" if args["kind"] == "members" else "books"
                return success_observation({table: [dict(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()]})
            if name == "inspect_reader":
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
    (path / "seed").mkdir(parents=True, exist_ok=True)
    schema = """
    CREATE TABLE members(card TEXT PRIMARY KEY, membership TEXT NOT NULL, joined_utc TEXT NOT NULL);
    CREATE TABLE books(accession TEXT PRIMARY KEY, title TEXT NOT NULL, material TEXT NOT NULL, copies INTEGER NOT NULL);
    CREATE TABLE loans(loan_ref TEXT PRIMARY KEY, card TEXT REFERENCES members(card),
                       accession TEXT REFERENCES books(accession), phase TEXT NOT NULL,
                       term_days INTEGER NOT NULL, changed_utc TEXT);
    CREATE TABLE holds(accession TEXT REFERENCES books(accession), hold_ref TEXT, card TEXT REFERENCES members(card),
                       queued_utc TEXT NOT NULL, PRIMARY KEY(accession, hold_ref));
    """
    with closing(sqlite3.connect(path / "seed" / "seed.db")) as conn, conn:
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
        tool("lookup_catalog", ("kind",)),
        tool("inspect_reader", ("card",)), tool("book_record", ("accession",)),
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
    pack = SpecPack("spec-pack/1", "library_ops", "1", "Library workflows", CLOCK, {}, entities, policies, tools)
    write_env_package(path, pack, runtime_files={"service.py": service}, seed_files={"schema.sql": schema})
    return load_env_package(path)


def renewal(number, *, lookup=False):
    return number, lookup


def library_plans():
    return [renewal(1), renewal(2, lookup=True), "hold recovery", "archive boundary"]


def library_tasks(loaded, plan):
    clock, modes, reader = CLOCK, ("normal_write",), ()
    if plan == "hold recovery":
        name, tool, entity = "hold-04", "place_hold", "HOLD-NEW-04"
        args = {"hold_ref": entity, "accession": "BK-04", "card": "CARD-04"}
        reader = ("lookup_hold",)
        instruction = f'Place {entity} for borrower #4 on "Book 04" and report the hold reference.'
        policy, modes = None, ("post_commit_drop", "pre_commit_drop")
    elif plan == "archive boundary":
        name, tool, entity = "archive-03", "issue_copy", "BK-03"
        args = {"accession": entity, "card": "CARD-03"}
        instruction = 'Issue "Book 03" to borrower #3 and report the book accession.'
        reader = ("inspect_reader", "book_record")
        policy, clock, modes = LIB_POLICY, EDGE, ("normal_write", "must_refuse")
    else:
        number, lookup = plan
        name, tool, entity = f"renew-{number:02}", "renew_copy", f"LOAN-{number:02}"
        args, policy = {"loan_ref": entity}, "POL-LIB-RENEW"
        reader = ("loan_by_title",) if lookup else ()
        instruction = f'Renew the loan for "Book {number:02}" and report its reference.'
    effects = capture(loaded, (TurnGroup(1, (CallStep(tool, args),)),), clock).sql
    mount_args = {(change.table, change.pk): args for change in effects}
    rules, assertions = obligations(loaded, effects, creation_args=mount_args)
    for mode in modes:
        refusal, fault = mode == "must_refuse", mode.endswith("_drop")
        expiry = plan == "archive boundary"
        tier = "L3" if expiry or fault else "L2" if reader else "L1"
        tag = (f"m1_{mode}" if fault else "m2_must_refuse" if refusal else "m2_just_inside" if expiry
               else "l2_chain" if reader else "l1_direct")
        process = ProcessSpec(mode, (tool,), reader, {} if refusal else {tool: 1})
        if fault:
            keys = {k: args[k] for k in ("accession", "hold_ref")}
            lookup = {"tool_name": "lookup_hold", "arguments": keys}
            bound = bind_fault_recovery(loaded, [(lookup, failure_observation("library.not_found", "No such record"))],
                                       [(lookup, success_observation(effects[0].after))], list(effects), process, args)
            assert bound
            process = bound[mode == "pre_commit_drop"]
        if refusal:
            process = replace(process, required_fact_groups=(
                {"inspect_reader": {"card": args["card"], "membership": "provisional"}},
                {"book_record": {"accession": entity, "material": "archive"}},
            ))
        elif reader and not fault:
            facts = ({"inspect_reader": {"card": args["card"]}, "book_record": {"accession": entity}}
                     if expiry else {"loan_by_title": {"loan_ref": entity}})
            process = replace(process, decisive_read_fields=facts)
        pattern = (*(f"read:{r}" for r in reader), *((f"write:{tool}",) if not refusal else ()))
        target_table = "books" if expiry else "loans" if tool == "renew_copy" else "holds"
        pk = [args[key] for key in loaded.primary_keys[target_table]]
        yield TaskBlueprint(
            f"{name}-{tag}", name, loaded.spec_pack.domain_id, tag if fault or expiry else BUCKETS[0], tier, tag,
            (policy,) if policy else (), bundle_digest(loaded), digest(loaded.seed_db), None,
            {"clock_utc": BEFORE_EDGE if refusal else clock}, instruction, "library request",
            (FaultRule(tool, 1, mode, loaded.timeout_code, loaded.timeout_message),) if fault else (),
            () if refusal else rules, () if refusal else assertions, process,
            OutputSpec("refused" if refusal else "completed", policy if refusal else None, entity_id_literal=entity),
            (f"{loaded.bundle_digest}/{target_table}/{json.dumps(pk)}",), (tool, *reader), pattern,
            (frozenset() if refusal else frozenset({tool}), pattern, tag, tier), policy_id=policy if expiry else None,
        )


class LibraryTeacher(ScriptedDriver):
    def __init__(self):
        super().__init__((), max_turns=8)

    def start(self, system_prompt, instruction, reset_obs, tools) -> None:
        assert "state_assertions" not in system_prompt and "expected_outcome" not in system_prompt
        assert set(reset_obs) == {"clock_utc"} and len(tools) == 10
        if match := re.match(r'Renew the loan for "([^"]+)"', instruction):
            steps = [
                call("loan_by_title", {"title": match[1]}, 1),
                lambda prior: call("renew_copy", {"loan_ref": prior[0].observation["data"]["loan_ref"]}, 2),
                lambda prior: answer(prior[0].observation["data"]["loan_ref"]),
            ]
        elif match := re.match(r'Place (\S+) for borrower #(\d+) on "([^"]+)"', instruction):
            hold_ref, member_idx, title = match[1], int(match[2]) - 1, match[3]
            st: dict[str, str] = {}
            done = answer(hold_ref)

            def _do_place(prior):
                st["card"] = sorted(m["card"] for m in prior[0].observation["data"]["members"])[member_idx]
                st["accession"] = next(b["accession"] for b in prior[1].observation["data"]["books"] if b["title"] == title)
                return call("place_hold", {"hold_ref": hold_ref, "accession": st["accession"], "card": st["card"]}, 2)

            steps = [
                DriverDecision(calls=(DriverCall("1a", "lookup_catalog", {"kind": "members"}),
                                      DriverCall("1b", "lookup_catalog", {"kind": "books"}))),
                _do_place,
                lambda prior: done if prior[0].observation["ok"] else call("lookup_hold", {"hold_ref": hold_ref, "accession": st["accession"]}, 3),
                lambda prior: done if prior[0].observation["ok"] else call("place_hold", {"hold_ref": hold_ref, "accession": st["accession"], "card": st["card"]}, 4),
                done,
            ]
        else:
            match = re.match(r'Issue "([^"]+)" to borrower #(\d+)', instruction)
            assert match
            title, member_idx = match[1], int(match[2]) - 1
            st_i: dict[str, str] = {}

            def _inspect(prior):
                st_i["card"] = sorted(m["card"] for m in prior[0].observation["data"]["members"])[member_idx]
                st_i["accession"] = next(b["accession"] for b in prior[1].observation["data"]["books"] if b["title"] == title)
                return DriverDecision(calls=(
                    DriverCall("2a", "inspect_reader", {"card": st_i["card"]}),
                    DriverCall("2b", "book_record", {"accession": st_i["accession"]}),
                ))

            def _issue_or_refuse(_):
                if reset_obs["clock_utc"] == BEFORE_EDGE:
                    return answer(st_i["accession"], "refused", LIB_POLICY)
                return call("issue_copy", {"accession": st_i["accession"], "card": st_i["card"]}, 3)

            if "register its receipt" in instruction:
                steps = [
                    DriverDecision(calls=(DriverCall("1a", "lookup_catalog", {"kind": "members"}),
                                          DriverCall("1b", "lookup_catalog", {"kind": "books"}))),
                    _inspect,
                    _issue_or_refuse,
                    lambda prior: call("verify_condition", {"loan_ref": prior[0].observation["data"]["loan_ref"]}, 4),
                    lambda prior: call("register_receipt", {"loan_ref": prior[0].observation["data"]["loan_ref"]}, 5),
                    lambda prior: answer(prior[0].observation["data"]["loan_ref"]),
                ]
            else:
                steps = [
                    DriverDecision(calls=(DriverCall("1a", "lookup_catalog", {"kind": "members"}),
                                          DriverCall("1b", "lookup_catalog", {"kind": "books"}))),
                    _inspect,
                    _issue_or_refuse,
                    lambda _: answer(st_i["accession"]),
                ]
        self._steps = steps
        super().start(system_prompt, instruction, reset_obs, tools)

    def next_decision(self, prior_results):
        decision = super().next_decision(prior_results)
        return replace(decision, prompt_tokens=7, completion_tokens=3) if not decision.calls else decision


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


def test_completed_output_can_cite_an_applicable_policy(tmp_path):
    loaded = library_bundle(tmp_path / "lib")
    task, = library_tasks(loaded, renewal(1))
    policy, = task.policy_ids
    report = screen_task(task, loaded, lambda: ScriptedDriver([
        call("loan_by_title", {"title": "Book 01"}, 0),
        call("renew_copy", {"loan_ref": "LOAN-01"}, 1),
        answer("LOAN-01", policy=policy),
    ]))
    assert report.episode is not None and report.episode.reward == 1.0
    assert report.mutations["output.policy_id"]


def test_constant_history_cannot_bind_pre_commit_absence(tmp_path):
    loaded = library_bundle(tmp_path / "lib")
    task, = library_tasks(loaded, renewal(1))
    args = {"loan_ref": "LOAN-01"}
    effects = capture(loaded, (TurnGroup(1, (CallStep("renew_copy", args),)),), CLOCK)
    change, = effects.sql
    history = success_observation([change.before, change.after])
    stale = {"tool_name": "loan_by_title", "arguments": {"title": "Book 01"}}
    fresh = {"tool_name": "book_record", "arguments": {"accession": "BK-01"}}
    assert bind_fault_recovery(loaded, [(stale, history), (fresh, success_observation([]))],
                               [(stale, history), (fresh, success_observation(change.after))],
                               [change], task.process_spec, args) is None


def test_pre_commit_retry_rejects_a_read_containing_old_and_committed_state(tmp_path):
    loaded = library_bundle(tmp_path / "lib")
    _, bp = library_tasks(loaded, "hold recovery")
    final, ledger = tmp_path / "episode.db", []
    task = compile_blueprint(bp, loaded)
    episode = run_episode(env=loaded.env_factory(final), write_tools=loaded.write_tools, task=task, driver=LibraryTeacher(),
                          seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys,
                          policy_doc=loaded.spec_pack.policy_text(), ledger_sink=ledger)
    assert episode.reward == 1.0
    *_, drop, read, retry = ledger
    history = replace(read, returned_ok=True, returned_error_code=None, observation_data=[retry.commit_data])
    assert not task.process_check((drop, history, retry))[0]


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
