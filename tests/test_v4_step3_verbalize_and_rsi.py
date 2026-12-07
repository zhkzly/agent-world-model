"""V4 family-level live refinement contracts exercised with local tapes."""

import hashlib
import json
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts.check_architecture import _violations

from foundry_v2.env_gen.backend import CodeGenResponse, FakeBackend
from foundry_v2.env_gen.loader import load_env_package
from foundry_v2.episodes import TRIAL_SCHEMA_VERSION, episode_json, episode_to_messages
from foundry_v2.rsi import episode_to_chat_messages, parse_prescription
from foundry_v2.rsi.dataset import estimate_chat_lengths, prepare_sft
from foundry_v2.rsi.orchestrator import TapeDriver, verify_disjoint
from foundry_v2.run_bundle import RunEnvironment, RunMeta, load_run_bundle, write_run_bundle
from foundry_v2.runner import build_system_prompt, chat_tools
from foundry_v2.snapshot import workspace_digest
from foundry_v2.task_gen import pipeline, verbalize
from foundry_v2.task_gen.admission import ground_candidate, rewritten_targets_are_unique
from foundry_v2.task_gen.diversity import Selection, factor_pairs, freeze_feasible_factor_pairs
from foundry_v2.task_gen.verbalize import BudgetTeacher, RefinementRejected, TokenBudget, check_gateway_roundtrip
from foundry_v2.task_spec import (
    SynthesisRequest,
    artifact_payload,
    env_ref_from_loaded,
    load_task_dataset,
    read_artifacts,
    regrade_run_bundle,
    write_task_dataset,
)
from foundry_v2.task_spec.replay import replay_driver, seed_id_values

ROOT = Path(__file__).resolve().parents[1]
PASS = {"verdict": "pass", "reason": "Public evidence and durable changes agree.", "issues": []}
PRIVATE = {"process_spec", "allowed_writes", "fault_schedule", "oracle_assertions", "isolated_refusal_probe",
           "state_assertions", "candidate-trusted/1", "candidateTrusted", "sql_diff", "workspace_diff"}


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class JsonTape(FakeBackend):
    def __init__(self, respond, model="fixture-model"):
        super().__init__(())
        self.model, self.respond = model, respond

    def complete_json(self, system, user, *, max_completion_tokens=None):
        payload = self.respond(system, json.loads(user))
        self.responses.append(CodeGenResponse(payload if isinstance(payload, str) else json.dumps(payload), 3, 2))
        return super().complete_json(system, user, max_completion_tokens=max_completion_tokens)


def copy_draft(_system, payload):
    assert not PRIVATE.intersection(k.lower() for k in payload)
    return {"viable": True, "reason": "Public clues identify the record.",
            "instructions": {m["member_id"]: m["draft"] for m in payload["members"]}}


def discover(loaded, out, request=None, **options):
    admitted = {}

    def recording(family, member, *args):
        record = ground_candidate(family, member, *args)
        admitted.setdefault(family.family_id, []).append(record)
        return record

    summary = pipeline.run_pipeline(loaded, out, request, grounder=recording, **options)
    families = {f.family_id: f for f in read_artifacts(out / "sampler" / "candidates.jsonl")}
    ids = json.loads((out / "sampler" / "selection_report.json").read_text())["selected"]
    return summary, [families[fid] for fid in ids], families, admitted


@pytest.fixture(scope="module")
def warehouse_gold(tmp_path_factory):
    loaded = load_env_package(ROOT / ".artifacts/envs/warehouse_ops_v4")
    out = tmp_path_factory.mktemp("live-gold") / "discovery"
    summary, selected, families, admitted = discover(loaded, out)
    assert summary["llm_calls"] == 0 and summary["pass_at_k"] == "unmeasured"
    return loaded, selected, families, admitted


@pytest.fixture(scope="module")
def transfer_twin(warehouse_gold):
    _, _, families, _ = warehouse_gold
    return next(f for f in families.values() if f.source_kind == "boundary_twin"
                and f.members[0].metadata["action"] == "start_transfer"
                and any(c.arguments.get("destination_warehouse_id") == "wh_harbor_04" and c.arguments.get("qty") == 18
                        for g in f.members[0].turn_groups for c in g.calls if c.tool_name == "start_transfer"))


@pytest.fixture(scope="module")
def blind_packets(warehouse_gold, transfer_twin):
    loaded, _, _, admitted = warehouse_gold
    packets = []
    for _, _, task, witness, _ in admitted[transfer_twin.family_id]:
        result = verbalize.screen_with_teacher(task, loaded, partial(replay_driver, witness.to_public_view()))
        assert result.rejection is None
        packets.append(verbalize.blind_case(task, loaded, result))
    return packets


def teacher_tapes(admitted, families):
    episodes = []
    for family in families:
        for _, _, _, episode, _ in admitted[family.family_id]:
            study = episode.to_public_view()
            for turn in study["turns"]:
                turn.update(prompt_tokens=7, completion_tokens=4)
            assert study["system_prompt"] == build_system_prompt(study["system_prompt"].split("\n\n", 1)[1])
            episodes.append(study)
    return episodes


def refine(gold, directory, families, *, reserve=(), request=None, limit=None, **options):
    loaded, _, _, admitted = gold
    selection = Selection(tuple(families), tuple(reserve), frozenset(p for f in families for p in factor_pairs(f)))
    return verbalize.refine_families(loaded, selection, admitted, freeze_feasible_factor_pairs(loaded.spec_pack),
                                     request or SynthesisRequest(), limit or len(families), {}, directory,
                                     request_sha256="test-request", **options)


def test_verbalization_only_reads_public_fields_and_cache_keys_models_and_policy(warehouse_gold, tmp_path):
    loaded, selected, _, admitted = warehouse_gold
    family = selected[0]
    drafts = {task.task_id: task.instruction for _, _, task, _, _ in admitted[family.family_id]}
    texts = {m.member_id: loaded.spec_pack.policy_text(m.reset_clock_utc) for m in family.members}
    first = JsonTape(copy_draft)
    assert verbalize.verbalize_family(family, drafts, texts, first, cache_dir=tmp_path) == drafts
    assert len(first.calls) == 1
    for field in PRIVATE:
        assert field not in first.calls[0][2].lower()
    other = JsonTape(copy_draft)
    assert verbalize.verbalize_family(family, drafts, texts, other, cache_dir=tmp_path) == drafts
    assert not other.calls
    verbalize.verbalize_family(family, drafts, {k: v + "\n policy revised" for k, v in texts.items()}, other, cache_dir=tmp_path)
    assert len(other.calls) == 1
    alternate = JsonTape(copy_draft, "different-model")
    assert verbalize.verbalize_family(family, drafts, texts, alternate, cache_dir=tmp_path) == drafts
    assert len(alternate.calls) == 1
    cache = json.loads((tmp_path / "verbalize_cache.json").read_text())
    assert len(cache) == 3 and all(len(key) == 64 for key in cache)


def test_nonviable_family_refills_under_quotas_keeps_twin(warehouse_gold, tmp_path):
    _, selected, _, admitted = warehouse_gold
    twin = next(f for f in selected if f.source_kind == "boundary_twin")
    normal = next(f for f in selected if f.source_kind == "explore")
    quotas = Counter(m.bucket for m in twin.members)
    request = SynthesisRequest(quotas_by_bucket=dict.fromkeys({m.bucket for f in selected for m in f.members}, 0) | quotas)
    backend = JsonTape(lambda s, p: {"viable": False, "reason": "Unnatural request."}
                       if p["family_id"] == normal.family_id else copy_draft(s, p))
    result, rewrites, episodes, report = refine(
        warehouse_gold, tmp_path, [normal], reserve=(twin,), request=request,
        verbalizer_backend=backend, teacher_factory=partial(TapeDriver, teacher_tapes(admitted, [twin]), "fixture", 8))
    assert result.selected == (twin,) and len(backend.calls) == 2
    assert set(rewrites) == {m.member_id for m in twin.members} == {ep["task_id"] for ep in episodes}
    assert report["reserve_refills"] == [twin.family_id] and report["rejections"] == {"verbalizer:not_viable": 1}
    assert report["pass_at_k"] == {"k": 1, "trials": 2, "passed": 2, "rate": 1.0}


@pytest.mark.parametrize("bad", ["internal", "fault_schedule", "scoped_fact_checks", "literal", "substring", "ambiguous"])
def test_deterministic_rewrite_guards_reject_before_teacher(warehouse_gold, tmp_path, bad):
    loaded, selected, _, admitted = warehouse_gold
    family = next(f for f in selected if f.source_kind == "explore")
    pk = next(pk for pk in sorted(seed_id_values(loaded.seed_db, loaded.primary_keys)) if len(pk) >= 4)
    draft = admitted[family.family_id][0][2].instruction
    failures = {
        "internal": (draft + " Use the oracle state_assertions and allowed_writes.", "prompt_leak"),
        "fault_schedule": (draft + " Inspect the fault_schedule.", "prompt_leak"),
        "scoped_fact_checks": (draft + " Inspect the scoped_fact_checks.", "prompt_leak"),
        "literal": (draft + " Use " + pk, "prompt_leak"),
        "substring": (draft + " Use x" + pk.upper() + "x", "seed_pk_substring"),
        "ambiguous": ("Please reserve some stock and report the result.", "ambiguous_natural_target"),
    }
    text, code = failures[bad]
    result, _, _, report = refine(
        warehouse_gold, tmp_path, [family], verbalizer_backend=FakeBackend(
            [{"viable": True, "reason": "valid", "instructions": {family.members[0].member_id: text}}]),
        teacher_factory=lambda: (_ for _ in ()).throw(AssertionError("Teacher called before deterministic guards")),
        check_gateway=False)
    assert not result.selected and report["rejections"] == {f"verbalizer:{code}": 1}


@pytest.mark.parametrize("mode", ["filing", "label", "quoted_filing", "duplicate", "either_direction", "omitted", "swapped", "combined"])
def test_scalar_twin_rewrites_keep_action_quantity_and_direction(warehouse_gold, transfer_twin, tmp_path, mode):
    loaded, _, _, admitted = warehouse_gold
    batch = admitted[transfer_twin.family_id]
    drafts = {bp.task_id: bp.instruction for _, _, bp, *_ in batch}
    assert verbalize._contrast(transfer_twin, drafts, drafts)
    assert all(rewritten_targets_are_unique(loaded, case, drafts[case[2].task_id]) for case in batch)
    rewritten = {}
    for member, _, bp, *_ in batch:
        text = bp.instruction
        qty = 18 if member.role == "just_inside" else 19
        if mode == "filing":
            assert f"qty is {qty}. If" in text
            text = text.replace(f"qty is {qty}. If", f"qty is 1. For the filing reference use {qty}. If")
        elif mode == "label":
            text = text.replace(f"qty is {qty}. If", f"Ticket: move {qty} units. If")
        elif mode == "quoted_filing":
            text = text.replace(f"qty is {qty}. If", f'Use the filing label "March, move {qty} units". If')
        elif mode == "duplicate":
            text = text.replace(f"qty is {qty}. If", f"qty is {qty}. The requested quantity is 1. If")
        elif mode == "swapped":
            text = text.replace("Match source", "Match destination").replace("Match destination", "Match source", 1)
        elif mode == "combined":
            first, second, rest = text.split(". ", 2)
            text = f"{first} and {second.removeprefix('Match source stock by ')}. {second}. {rest}"
        else:
            text = text.replace("Match source stock", "Match stock").replace("Match destination stock", "Match stock")
            if mode == "either_direction":
                text += " Either warehouse can be the source. Choose either direction."
        assert text != bp.instruction
        rewritten[bp.task_id] = text
    code = "twin_contrast" if mode in {"filing", "label", "quoted_filing", "duplicate"} else "ambiguous_natural_target"
    if code == "twin_contrast":
        assert not verbalize._contrast(transfer_twin, drafts, rewritten)
    else:
        assert all(not rewritten_targets_are_unique(loaded, case, rewritten[case[2].task_id]) for case in batch)
    audit = JsonTape(lambda *_: pytest.fail("Blind auditor called before deterministic guards"))
    result, _, _, report = refine(
        warehouse_gold, tmp_path, [transfer_twin], auditor_backend=audit,
        verbalizer_backend=JsonTape(lambda system, payload: copy_draft(system, payload) | {"instructions": rewritten}),
        teacher_factory=lambda: pytest.fail("Teacher called before deterministic guards"), check_gateway=False)
    assert not result.selected and not audit.calls
    assert report["rejections"] == {f"verbalizer:{code}": 1}


def test_scalar_twin_allows_natural_directions_and_keeps_fixed_quantity(warehouse_gold, transfer_twin, tmp_path):
    loaded, _, _, admitted = warehouse_gold
    batch = admitted[transfer_twin.family_id]
    drafts = {bp.task_id: bp.instruction for _, _, bp, *_ in batch}
    for phrase in ("Move {q} units", "Move exactly {q} units", "Transfer a total of {q} units", "Move all {q} units"):
        natural = {bp.task_id: f"{phrase.format(q=18 if m.role == 'just_inside' else 19)} of Hex Bolt M8 from River Fulfillment to Harbor Distribution."
                   for m, _, bp, *_ in batch}
        assert verbalize._contrast(transfer_twin, drafts, natural)
        assert all(rewritten_targets_are_unique(loaded, case, natural[case[2].task_id]) for case in batch)

    exact_texts = {}
    for member, _, bp, *_ in batch:
        q = 18 if member.role == "just_inside" else 19
        prefix, suffix = bp.instruction.split(f"Then start transfer with client ref is review-a4542386c3, qty is {q}. ")
        exact_texts[bp.task_id] = (f"{prefix}Use client reference review-a4542386c3. "
                                    f"Move exactly {q} units of Hex Bolt M8 from River Fulfillment to Harbor Distribution. {suffix}")
    teacher_episodes = teacher_tapes(admitted, [transfer_twin])
    for ep in teacher_episodes:
        ep["instruction"] = exact_texts[ep["task_id"]]
    selection, rewritten, _, report = refine(
        warehouse_gold, tmp_path / "exact-pair", [transfer_twin], auditor_backend=JsonTape(lambda *_: PASS),
        verbalizer_backend=JsonTape(lambda s, p: copy_draft(s, p) | {"instructions": exact_texts}),
        teacher_factory=partial(TapeDriver, teacher_episodes, "fixture", 64), check_gateway=False)
    assert selection.selected == (transfer_twin,) and not report["rejections"] and rewritten == exact_texts

    for rejected_phrase in (
        "Move up to {q} units of Hex Bolt M8 from River Fulfillment to Harbor Distribution.",
        "Move approximately {q} units of Hex Bolt M8 from River Fulfillment to Harbor Distribution.",
        "Ticket: move exactly {q} units of Hex Bolt M8 from River Fulfillment to Harbor Distribution.",
        'Use the filing label "March, move exactly {q} units" from River Fulfillment to Harbor Distribution.',
        "Move 1 unit of Hex Bolt M8 from River Fulfillment to Harbor Distribution. For the filing reference use exactly {q}.",
        "Move exactly {q} units of Hex Bolt M8 from River Fulfillment to Harbor Distribution. Move 1 unit.",
    ):
        bad = {bp.task_id: rejected_phrase.format(q=18 if m.role == "just_inside" else 19) for m, _, bp, *_ in batch}
        assert not verbalize._contrast(transfer_twin, drafts, bad)

    price_twin = replace(transfer_twin, members=tuple(replace(m, changed_variable="unit_price_cents") for m in transfer_twin.members))
    prices = {member.member_id: "Transfer a quantity of 2 at a unit price cents of " + str(18 + i) + "."
              for i, member in enumerate(price_twin.members)}
    assert verbalize._contrast(price_twin, prices, prices)
    assert not verbalize._contrast(price_twin, prices, {k: v.replace("quantity of 2", "quantity of 1") for k, v in prices.items()})


def test_pooled_transfer_reference_is_shared_across_directional_roles(warehouse_gold, tmp_path):
    loaded, _, families, admitted = warehouse_gold
    targets = [
        (fid, f, admitted[fid][0])
        for fid, f in sorted(families.items())
        if len(admitted.get(fid, ())) == 1
        and "Then start transfer with" in admitted[fid][0][2].instruction
        and not rewritten_targets_are_unique(loaded, admitted[fid][0], admitted[fid][0][2].instruction)
    ]
    assert len(targets) >= 2
    for family_id, family, case in targets:
        draft = case[2].instruction
        text = draft.replace("Then start transfer with", "Then start transfer from Lake Distribution to River Fulfillment with")
        assert text != draft and rewritten_targets_are_unique(loaded, case, text)
        backend = JsonTape(lambda system, payload, tid=case[2].task_id, txt=text: copy_draft(system, payload) | {"instructions": {tid: txt}})
        auditor = JsonTape(lambda *_: PASS)
        sub_out = tmp_path / family_id
        selection, _, _, report = refine(
            warehouse_gold, sub_out, [family], verbalizer_backend=backend, auditor_backend=auditor, check_gateway=False)
        assert selection.selected == (family,) and report["audit_verdicts"] == {family_id: PASS}


def test_teacher_rolls_back_both_twin_members_and_skips_audit(warehouse_gold, tmp_path):
    _, selected, _, admitted = warehouse_gold
    twin = next(f for f in selected if f.source_kind == "boundary_twin")
    tapes = teacher_tapes(admitted, [twin])
    tapes[1]["turns"][-1]["raw_text"] = "No result."
    audit = JsonTape(lambda *_: pytest.fail("Blind Audit must wait for the complete family."))
    result, instructions, episodes, report = refine(
        warehouse_gold, tmp_path, [twin], teacher_factory=partial(TapeDriver, tapes, "fixture", 8),
        auditor_backend=audit, verbalizer_backend=JsonTape(copy_draft), check_gateway=False)
    assert not result.selected and instructions == {} and episodes == []
    assert not audit.calls and report["pass_at_k"] == {"k": 1, "trials": 2, "passed": 1, "rate": 0.5}
    row = read_jsonl(tmp_path / "live_checkpoint.jsonl")[-1]
    assert row["rejection"].startswith("teacher:verified_failure") and "witnesses" not in row


@pytest.mark.parametrize("field", sorted(PRIVATE | {
    "bucket", "mechanism_tag", "fault_rules", "scoped_fact_checks", "required_fact_groups", "workspace_assertions",
}))
def test_blind_rejects_extra_top_level_fields_before_dispatch(blind_packets, field):
    packets = deepcopy(blind_packets)
    packets[-1][field] = "synthetic private field"
    auditor = FakeBackend([PASS])
    with pytest.raises(RefinementRejected, match="audit_failed:invalid_packet"):
        verbalize.blind_audit_family(packets, auditor)
    assert not auditor.calls


@pytest.mark.parametrize("document", [
    "Read from [REDACTED].",
    r'{"text":"\u005bREDACTED\u005d"}',
])
def test_blind_rejects_redacted_workspace_text(blind_packets, document):
    packets = deepcopy(blind_packets)
    packets[-1]["seed_workspace_documents"]["prestate.md"] = document
    auditor = FakeBackend([PASS])
    with pytest.raises(RefinementRejected, match="audit_failed:gateway_redacted"):
        verbalize.blind_audit_family(packets, auditor)
    assert not auditor.calls


def test_blind_rejects_empty_family_before_dispatch():
    auditor = FakeBackend([PASS])
    with pytest.raises(RefinementRejected, match="audit_failed:empty_family"):
        verbalize.blind_audit_family([], auditor)
    assert not auditor.calls


@pytest.mark.parametrize("issues", [[{}], ["issue", 1], "issue"])
def test_blind_requires_string_issues(blind_packets, issues):
    auditor = FakeBackend([PASS | {"issues": issues}])
    with pytest.raises(RefinementRejected, match="audit_failed:invalid_verdict"):
        verbalize.blind_audit_family(blind_packets, auditor)
    assert len(auditor.calls) == 1


@pytest.mark.parametrize("decision", ["pass", "fail"])
def test_committed_blind_verdict_is_public_and_replayed(warehouse_gold, tmp_path, decision):
    _, selected, _, _ = warehouse_gold
    verdict = PASS | {"verdict": decision, "issues": ["Checked the durable result."]}
    family = selected[0]
    auditor = JsonTape(lambda *_: verdict)
    args = dict(auditor_backend=auditor, check_gateway=False)
    result, _, _, report = refine(warehouse_gold, tmp_path, [family], **args)
    checkpoint = tmp_path / "live_checkpoint.jsonl"
    row = read_jsonl(checkpoint)[-1]
    assert len(auditor.calls) == 1 and bool(result.selected) == (decision == "pass")
    assert row["audit_verdict"] == verdict
    assert report["audit_verdicts"] == {family.family_id: verdict}
    assert not any(field in checkpoint.read_text() for field in ("sql_diff", "workspace_diff", "oracle_assertions"))
    assert refine(warehouse_gold, tmp_path, [family], resume=True, **args)[3] == report
    assert len(auditor.calls) == 1


@pytest.mark.parametrize("reply", [PASS, '{"verdict":"pass"', {"verdict": "pass", "reason": "[邮箱]", "issues": []},
                                   {"verdict": "pass", "reason": 10, "issues": []}])
def test_blind_auditor_uses_observed_public_witness_and_fails_closed(warehouse_gold, tmp_path, reply):
    loaded, selected, _, admitted = warehouse_gold
    family = next(f for f in selected if f.source_kind == "explore")

    def verdict(_system, prompt):
        packet, = prompt["cases"]
        assert set(packet) == verbalize.BLIND_FIELDS
        assert all(field.lower() not in json.dumps(packet).lower() for field in PRIVATE)
        assert packet["policy_text"] == loaded.spec_pack.policy_text(packet["reset_observation"]["clock_utc"])
        assert packet["seed_db_rows"] and packet["turns"] and packet["observed_diff"]["sql"]
        return reply

    auditor = JsonTape(verdict)
    result, _, episodes, report = refine(
        warehouse_gold, tmp_path, [family], auditor_backend=auditor, verbalizer_backend=JsonTape(copy_draft),
        teacher_factory=partial(TapeDriver, teacher_tapes(admitted, [family]), "fixture", 8),
        max_llm_tokens=100_000, check_gateway=False)
    ok = reply == PASS
    assert bool(result.selected) == bool(episodes) == ok
    if not ok:
        assert len(report["rejections"]) == 1
    usage = report["usage"]
    for role in ("verbalizer", "blind_auditor"):
        assert usage[role]["calls"] == 1 and usage[role]["completion_tokens"] == 2
    assert usage["teacher"]["calls"] >= 2 and usage["teacher"]["prompt_tokens"] == 7 * usage["teacher"]["calls"]


def test_gateway_rejects_substituted_field():
    backend = FakeBackend([{"request_key": "[REDACTED]", "ordinary_value": "control"}])
    result = check_gateway_roundtrip(backend, {"request_key": "sample-reference"}, budget=TokenBudget(4096))
    assert not result.ok
    assert "request_key" in result.redacted_tokens


def test_gateway_open_and_redacted_keep_discovery_metrics_separate(warehouse_gold, tmp_path):
    loaded, selected, _, admitted = warehouse_gold
    family = next(f for f in selected if any(t == "reserve_stock" for m in f.members for t, _ in m.bd.write_multiset)
                  and f.source_kind == "explore")
    for redact in (False, True):
        audit = JsonTape(lambda system, prompt, redact=redact: ((prompt | {"client_ref": "altered"}) if redact else prompt)
                        if system == verbalize.GATEWAY else PASS)
        selected_source, ground = reuse_gold([family], admitted)
        out = tmp_path / f"run-{redact}"
        summary = pipeline.run_pipeline(
            loaded, out, sources=selected_source, grounder=ground, limit=1, auditor_backend=audit,
            verbalizer_backend=JsonTape(copy_draft),
            teacher_factory=partial(TapeDriver, teacher_tapes(admitted, [family]), "fixture", 8))
        report = json.loads((out / "sampler" / "live_report.json").read_text())
        assert report["gateway"]["blind_auditor"]["ok"] is not redact
        assert report["discovery"]["llm_calls"] == 0 and report["discovery"]["pass_at_k"] == "unmeasured"
        assert report["discovery"]["tasks"] == 1 and summary["tasks"] == (0 if redact else 1)
        assert summary["llm_calls"] == 1 if redact else summary["llm_calls"] > 1
        if redact:
            assert report["rejections"] == {"audit_failed:gateway_redacted": 1}
            assert report["usage"]["teacher"]["calls"] == report["usage"]["verbalizer"]["calls"] == 0


def reuse_gold(families, admitted):
    class RecordedSource:
        def generate(self, request, public_env_factory, rng):
            yield from families

    def by_id(family, member, *_args):
        return next(a for a in admitted[family.family_id] if a[0].member_id == member.member_id)

    return [RecordedSource()], by_id


def test_budget_admits_before_dispatch_and_serializes_billing(monkeypatch):
    budget = TokenBudget(370)

    def run(role):
        try:
            return budget.call(role, [], lambda _: CodeGenResponse("{}", 10, 20), maximum=40)
        except RefinementRejected:
            return None

    roles = ["teacher", "verbalizer", "blind_auditor"] * 4
    with ThreadPoolExecutor(max_workers=4) as pool:
        outputs = list(pool.map(run, roles))
    report = budget.report()
    calls = sum(v["calls"] for v in report.values())
    assert calls == sum(out is not None for out in outputs) == 4
    assert sum(v["completion_tokens"] + v["prompt_tokens"] for v in report.values()) == 120 <= budget.limit

    caps = []
    def complete(**kwargs):
        caps.append(kwargs["max_tokens"])
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=15, completion_tokens=20),
                               choices=[SimpleNamespace(message=SimpleNamespace(content="{}", tool_calls=[]))])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=complete)))
    monkeypatch.setattr("foundry_v2.openai_driver.OpenAI", lambda **_: client)
    teacher = BudgetTeacher(TokenBudget(420), model_id="fixture", base_url="https://local.test", api_key="fixture")
    teacher.start("Policy", "Proceed", {}, ())
    assert teacher.next_decision(()).final_text == "{}"
    assert caps == [min(512, 420 - 256 - len(json.dumps([
        [{"role": "system", "content": "Policy"}, {"role": "user", "content": "Proceed\n\nInitial context: {}"}],
        [], []]).encode()))]
    assert teacher.next_decision(()).defect_code == "token_budget_exhausted" and len(caps) == 1


@pytest.mark.parametrize(("prompt", "completion"), [(-50, 3), (3, -50)])
@pytest.mark.parametrize("limit", [None, 4096])
def test_negative_usage_is_rejected_before_it_can_reduce_spend(prompt, completion, limit):
    budget = TokenBudget(limit)
    budget.call("blind_auditor", {}, lambda _: CodeGenResponse("{}", 11, 2))
    with pytest.raises(RefinementRejected, match="blind_auditor:provider_budget_or_usage"):
        budget.call("blind_auditor", {}, lambda _: CodeGenResponse("{}", prompt, completion))
    usage = budget.report()["blind_auditor"]
    assert (usage["calls"], usage["prompt_tokens"], usage["completion_tokens"], usage["unmetered"]) == (2, 11, 2, True)
    if limit is not None:
        with pytest.raises(RefinementRejected, match="token_budget_exhausted"):
            budget.call("teacher", {}, lambda _: pytest.fail("Uncertain usage allowed a bounded request"))


def test_resume_skips_committed_families_and_rejects_tampering(warehouse_gold, tmp_path, monkeypatch):
    loaded, selected, _, admitted = warehouse_gold
    families = [f for f in selected if f.source_kind == "explore"][:2]
    source, ground = reuse_gold(families, admitted)
    provider = JsonTape(copy_draft)
    auditor = JsonTape(lambda *_: PASS)
    args = dict(sources=source, grounder=ground, limit=2, check_gateway=False, verbalizer_backend=provider, auditor_backend=auditor,
                teacher_factory=partial(TapeDriver, teacher_tapes(admitted, families), "fixture", 8))
    original, calls = verbalize._run_family, []
    def interrupt(family, *args):
        calls.append(family.family_id)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return original(family, *args)
    with monkeypatch.context() as patch:
        patch.setattr(verbalize, "_run_family", interrupt)
        with pytest.raises(KeyboardInterrupt):
            pipeline.run_pipeline(loaded, tmp_path / "run", **args)
    checkpoint = tmp_path / ".run.live" / "live_checkpoint.jsonl"
    raw = checkpoint.read_bytes()
    rows = read_jsonl(checkpoint)
    assert rows[1]["family_id"] == calls[0] and rows[2]["interrupted_family"] == calls[1]
    checkpoint.write_bytes(raw.replace(b'"trials":[true]', b'"trials":[false]'))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        pipeline.run_pipeline(loaded, tmp_path / "run", resume=True, **args)
    checkpoint.write_bytes(raw)
    resumed = pipeline.run_pipeline(loaded, tmp_path / "run", resume=True, **args)
    assert resumed["tasks"] == 2 and len(provider.calls) == 2
    assert pipeline.run_pipeline(loaded, tmp_path / "run", resume=True, **args) == resumed and len(provider.calls) == 2
    assert len(auditor.calls) == 2
    snapshot = tmp_path / "run"
    assert (snapshot / "sampler" / "live_checkpoint.head.json").read_bytes() == checkpoint.with_suffix(".head.json").read_bytes()
    assert set(json.loads((snapshot / "sampler" / "live_report.json").read_text())["audit_verdicts"]) == set(calls)
    manifest = json.loads((snapshot / "sampler" / "resume_manifest.json").read_text())
    assert "live_checkpoint.head.json" in manifest["sha256"]
    complete = tmp_path / "uninterrupted"
    pipeline.run_pipeline(loaded, complete, **args)
    assert len(provider.calls) == 2  # The same family inputs hit the content-addressed cache.
    for file in ("dataset.toml", "MANIFEST.sha256", "public/tasks.jsonl", "private/setup.jsonl",
                 "private/verifiers.jsonl", "private/solutions.jsonl",
                 "teacher_run/run.toml", "teacher_run/trials.jsonl", "teacher_run/MANIFEST.sha256"):
        assert (tmp_path / "run" / file).read_bytes() == (complete / file).read_bytes(), file


@pytest.mark.parametrize("corruption", ["truncated", "missing_head", "missing_both", "head_count", "head_hash", "witness", "ledger"])
def test_resume_binds_checkpoint_head_and_full_proof(warehouse_gold, tmp_path, corruption):
    loaded, selected, families, admitted = warehouse_gold
    first, second = [f for f in selected if f.source_kind == "explore"][:2]
    auditor = JsonTape(lambda *_: PASS)
    provider = JsonTape(copy_draft)
    args = dict(auditor_backend=auditor, verbalizer_backend=provider, check_gateway=False)
    refine(warehouse_gold, tmp_path, [first, second], **args)
    assert len(auditor.calls) == len(provider.calls) == 2
    checkpoint = tmp_path / "live_checkpoint.jsonl"
    head = checkpoint.with_suffix(".head.json")
    rows = read_jsonl(checkpoint)
    expected = {"schema_version": "live-checkpoint-head/1", "request_sha256": "test-request", "count": len(rows),
                "head_sha256": rows[-1]["sha256"]}
    assert json.loads(head.read_text()) == expected
    code = "live checkpoint head mismatch"
    if corruption == "truncated":
        checkpoint.write_bytes(b"".join(checkpoint.read_bytes().splitlines(keepends=True)[:-1]))
    elif corruption in {"missing_head", "missing_both"}:
        head.unlink()
        if corruption == "missing_both":
            checkpoint.unlink()
    elif corruption == "head_count":
        head.write_text(json.dumps(expected | {"count": len(rows) - 1}))
    elif corruption == "head_hash":
        head.write_text(json.dumps(expected | {"head_sha256": rows[-2]["sha256"]}))
    else:
        code = "live checkpoint family or evidence mismatch"
        member, trusted, bp, witness, ledger = admitted[first.family_id][0]
        if corruption == "witness":
            witness = replace(witness, instruction=witness.instruction + " Review this again.")
        else:
            ledger = (replace(ledger[0], seq=ledger[0].seq + 1), *ledger[1:])
        admitted = admitted | {first.family_id: [(member, trusted, bp, witness, ledger)]}
    with pytest.raises(ValueError, match=code):
        refine((loaded, selected, families, admitted), tmp_path, [first, second], resume=True, **args)
    assert len(auditor.calls) == len(provider.calls) == 2


def test_custom_source_resume_compares_materialized_candidates(warehouse_gold, tmp_path):
    loaded, selected, _, admitted = warehouse_gold
    first, second = [f for f in selected if f.source_kind == "explore"][:2]
    out = tmp_path / "discovery"
    sources, grounder = reuse_gold([first], admitted)
    summary = pipeline.run_pipeline(loaded, out, sources=sources, grounder=grounder, limit=1)
    before = {p.relative_to(out): p.read_bytes() for p in sorted(out.rglob("*")) if p.is_file()}
    assert pipeline.run_pipeline(loaded, out, sources=sources, grounder=grounder, limit=1, resume=True) == summary
    for changed in (second, replace(first, rng_seed=first.rng_seed + 1)):
        changed_sources, changed_grounder = reuse_gold([changed], admitted)
        assert type(changed_sources[0]).__qualname__ == type(sources[0]).__qualname__
        with pytest.raises(ValueError, match="resume snapshot candidate mismatch"):
            pipeline.run_pipeline(loaded, out, sources=changed_sources, grounder=changed_grounder, limit=1, resume=True)
    assert {p.relative_to(out): p.read_bytes() for p in sorted(out.rglob("*")) if p.is_file()} == before


def test_custom_source_resume_rejects_extra_losing_or_rejected_candidates(warehouse_gold, tmp_path):
    import random

    from foundry_v2.env_gen.mechanism_graph import build_static_mechanism_graph
    from foundry_v2.task_gen.explore import ExploreCandidateSource
    from foundry_v2.task_gen.pool import ProvenanceEntityPool
    from foundry_v2.task_gen.public_env import (
        InvocationBudget,
        environment_identity,
        make_public_env_factory,
        metered_mount,
    )
    from foundry_v2.task_spec import compile_blueprint
    from foundry_v2.task_spec.screen import screen_task

    loaded = warehouse_gold[0]
    identity = environment_identity(loaded)
    pool = ProvenanceEntityPool(loaded.spec_pack, build_static_mechanism_graph(loaded).tables)
    meter = InvocationBudget()
    pool.bootstrap(make_public_env_factory(loaded, meter, phase="pool"))
    replay, verify = metered_mount(loaded, meter, "replay"), metered_mount(loaded, meter, "verify")
    by_cell = {}
    pair = None
    for fam in ExploreCandidateSource(pool, identity).generate(
        SynthesisRequest(), make_public_env_factory(loaded, meter, phase="explore"), random.Random(0)
    ):
        try:
            acc = ground_candidate(
                fam, fam.members[0], replay, verify, compile_blueprint,
                lambda bp, env, drv, prm: screen_task(bp, env, drv, system_prompt=prm),
            )
        except ValueError:
            continue
        m = acc[0]
        cell = (m.bd, m.metadata.get("key_mode"), m.metadata.get("action"))
        if cell in by_cell:
            pair = sorted(
                (by_cell[cell], (fam, m)),
                key=lambda item: (sum(len(g.calls) for g in item[1].turn_groups), item[0].family_id),
            )
            break
        by_cell[cell] = (fam, m)
    assert pair is not None
    (winner, _), (loser, _) = pair
    rejected = replace(winner, family_id="ee" + winner.family_id[2:],
                       members=(replace(winner.members[0], member_id=winner.members[0].member_id + "-bad", turn_groups=()),))

    class ListSource:
        def __init__(self, families):
            self.families = list(families)

        def generate(self, request, public_env_factory, rng):
            yield from self.families

    auditor = JsonTape(lambda *_: PASS)
    def run(target, items, resume=False):
        return pipeline.run_pipeline(loaded, target, sources=[ListSource(items)], limit=1, resume=resume,
                                     check_gateway=False, auditor_backend=auditor)

    d = tmp_path / "live"
    before = run(d, [winner])
    assert before == run(d, [winner], resume=True) and len(auditor.calls) == 1
    snap = {p.relative_to(d): p.read_bytes() for p in sorted(d.rglob("*")) if p.is_file()}
    for changed in ([winner, loser], [winner, rejected]):
        with pytest.raises(ValueError, match="resume snapshot candidate mismatch"):
            run(d, changed, resume=True)
    assert len(auditor.calls) == 1 and {p.relative_to(d): p.read_bytes() for p in sorted(d.rglob("*")) if p.is_file()} == snap
    fresh_dir = tmp_path / "fresh"
    fresh = run(fresh_dir, [winner, loser])
    assert len(auditor.calls) == 2 and fresh["invocations"] > before["invocations"]
    for rel in (Path("sampler/candidates.jsonl"), Path("public/tasks.jsonl"), Path("private/verifiers.jsonl")):
        assert (fresh_dir / rel).read_bytes() == snap[rel], rel


def test_architecture_provider_imports_are_limited_to_verbalize():
    deferred = b"def __getattr__(name):\n    from .openai_driver import OpenAIChatDriver\n    return OpenAIChatDriver"
    assert list(_violations(Path("runner.py"), deferred, "runtime"))
    for path in (ROOT / "src/foundry_v2/task_gen").glob("*.py"):
        relative = Path("task_gen") / path.name
        if path.stem == "verbalize":
            assert list(_violations(relative, b"import openai", "task_gen")) == []
            continue
        assert list(_violations(relative, path.read_bytes(), "task_gen")) == []
        for statement in (b"import openai", b"from ..openai_driver import OpenAIChatDriver",
                          b"from ..env_gen import OpenAIJSONBackend", b"from .verbalize import BudgetTeacher"):
            assert list(_violations(relative, statement, "task_gen"))


def test_migrated_rsi_preserves_standalone_v4_recovery_and_complete_boundary_families(warehouse_gold):
    loaded, selected, _, admitted = warehouse_gold
    boundary = next(f for f in selected if f.source_kind == "boundary_twin")
    recovery = next(f for f in selected if len(f.members) == 1 and f.members[0].bd.fault_mode == "pre_commit_drop")
    episodes = teacher_tapes(admitted, [boundary, recovery])
    tasks = [a[2] for f in (boundary, recovery) for a in admitted[f.family_id]]
    full, _ = prepare_sft(episodes, tasks, allowed_domains=(loaded.spec_pack.domain_id,))
    partial_group, _ = prepare_sft(episodes[1:], tasks, allowed_domains=(loaded.spec_pack.domain_id,))
    assert sorted(map(len, full)) == [1, 2] and len(partial_group) == len(partial_group[0]) == 1


def test_rsi_disjointness_recognizes_legacy_and_current_entity_encodings(warehouse_gold):
    loaded, selected, _, admitted = warehouse_gold
    current = artifact_payload(admitted[selected[0].family_id][0][2])
    _, table, pk = current["primary_entities"][0].split("/", 2)
    legacy = current | {"scenario_family": "different-family",
                        "primary_entities": [f"{loaded.spec_pack.domain_id}/{table}/{json.loads(pk)!r}"]}
    with pytest.raises(ValueError, match="entity or scenario-family overlap"):
        verify_disjoint([legacy], [current], "archive and fresh")


def loss(episodes):
    return sum(estimate_chat_lengths(episode_to_chat_messages(ep), chat_tools(ep["tool_specs"]), None)[1] for ep in episodes)


def pad_group(records, target):
    episodes = deepcopy(records)
    end = episodes[-1]
    output = json.loads(end["final_text"])
    output["summary"] += "." * (4 * (target - loss(episodes)))
    end["final_text"] = end["turns"][-1]["raw_text"] = json.dumps(output, ensure_ascii=False, separators=(",", ":"))
    assert loss(episodes) == target
    return episodes


def terse_summaries(records):
    episodes = deepcopy(records)
    for ep in episodes:
        output = json.loads(ep["final_text"])
        output["summary"] = "Done."
        ep["final_text"] = ep["turns"][-1]["raw_text"] = json.dumps(output, separators=(",", ":"))
    return episodes


def offline_rsi_fixture(gold, directory):
    loaded, selected, _, admitted = gold
    domain = loaded.spec_pack.domain_id
    boundary = next(f for f in selected if f.source_kind == "boundary_twin")
    normals = [f for f in selected if len(f.members) == 1 and f.members[0].mechanism_tag in ("l1_direct", "l2_chain")]
    def entities(family):
        return {entity for record in admitted[family.family_id] for entity in record[2].primary_entities}
    ordinary = next(f for f in normals if entities(f).isdisjoint(entities(boundary)))
    dev = next(f for f in normals if f != ordinary and entities(f).isdisjoint(entities(boundary) | entities(ordinary)))
    replay = [ordinary, boundary]
    dev_tasks = [replace(a[2], split="dev_holdout") for a in admitted[dev.family_id]]
    replay_tasks = [a[2] for f in replay for a in admitted[f.family_id]]
    excluded = tuple(sorted({e for bp in [*dev_tasks, *replay_tasks] for e in bp.primary_entities}))
    prescribed = "Exercise a public record check."
    deficit = parse_prescription(prescribed, allowed_domains=(domain,), quota_total=1)
    request = SynthesisRequest(quotas_by_bucket=deficit.quotas_by_bucket, max_candidates=24, dev_ratio=0.0,
                               exclude_entities=excluded)
    _, fresh, _, fresh_records = discover(loaded, directory / "fixture-discovery", request, limit=1)
    assert len(fresh) == len(fresh[0].members) == 1
    normal_tape, boundary_tape = (terse_summaries(teacher_tapes(admitted, [family])) for family in replay)
    fresh_tape = terse_summaries(teacher_tapes(fresh_records, fresh))
    unit = max(loss(normal_tape), loss(boundary_tape), (loss(fresh_tape) + 2) // 3)
    replay_tapes = pad_group(normal_tape, unit) + pad_group(boundary_tape, unit)
    fresh_tape = pad_group(fresh_tape, 3 * unit)
    student, = teacher_tapes(admitted, [dev])
    student["final_text"] = student["turns"][-1]["raw_text"] = "No result."
    student.update(
        reward=0.0, reward_valid=True, disposition="verified_failure",
        axes=student["axes"] | {"format_ok": False, "passed": False, "failure_codes": ["invalid_json_output"]},
    )

    env_ref = env_ref_from_loaded(loaded)
    env_digest, seed_digest = env_ref.env_digest, env_ref.seed_digest
    ws_digest = workspace_digest(loaded.seed_workspace) if loaded.seed_workspace else None
    run_env = RunEnvironment(env_digest, seed_digest, loaded.policy_role, ws_digest)

    def _to_trial(ep: dict, idx: int, split: str) -> dict:
        ep_id = hashlib.sha256(episode_json(ep, canonical=True)).hexdigest()
        return {
            **ep,
            "schema_version": TRIAL_SCHEMA_VERSION,
            "trial_index": idx,
            "trial_id": f"t{idx:06d}-{ep_id[:16]}",
            "episode_id": ep_id,
            "split": split,
            "messages": episode_to_messages(ep),
            "ledger": [],
            "provenance": {
                "env_digest": env_digest,
                "seed_digest": seed_digest,
                "workspace_digest": ws_digest,
                "system_prompt_digest": hashlib.sha256(ep["system_prompt"].encode()).hexdigest(),
            },
        }

    dev_ds = write_task_dataset(directory / "dev_tasks", blueprints=dev_tasks, environments={domain: env_ref}, sampler_name="fixture")
    replay_ds = write_task_dataset(directory / "replay_tasks", blueprints=replay_tasks, environments={domain: env_ref}, sampler_name="fixture")
    replay_run = write_run_bundle(
        directory / "replay_run",
        RunMeta("teacher", "fixture", "scripted", 8, "train", "task_dataset", replay_ds.digest, {domain: run_env}),
        [_to_trial(ep, idx, "train") for idx, ep in enumerate(replay_tapes)],
    )
    dev_run = write_run_bundle(
        directory / "dev_run_input",
        RunMeta("eval", "fixture-student", "scripted", 12, "dev_holdout", "task_dataset", dev_ds.digest, {domain: run_env}),
        [_to_trial(student, 0, "dev_holdout")],
    )

    def envelope(content):
        return {"content": content, "prompt_tokens": 50, "completion_tokens": 20}
    one, = fresh_tape
    tape = {"verbalizer": [envelope({"viable": True, "reason": "Grounded.",
                                    "instructions": {one["task_id"]: one["instruction"]}})],
            "blind_auditor": [envelope(verbalize.gateway_samples(loaded.spec_pack) | {"ordinary_value": "control"}), envelope(PASS)]}
    fixture = directory / "offline.json"
    fixture.write_text(json.dumps({"targeted": tape, "random": tape, "teacher_episodes": fresh_tape,
                                   "student_episodes": [student]}))
    common = ["--bundle", str(loaded.bundle_dir), "--dev-tasks", str(dev_ds.dataset_dir),
              "--train-replay-tasks", str(replay_ds.dataset_dir),
              "--train-replay-episodes", str(replay_run.run_dir), "--prescribe", prescribed,
              "--quota", "1", "--max-candidates", "24", "--dry-run-offline", "--offline-fixture", str(fixture)]
    return common, str(dev_run.run_dir), dev_tasks, replay_tasks, unit


@pytest.mark.parametrize("evaluate", [False, True])
def test_offline_rsi_cli_writes_disjoint_token_matched_sft(warehouse_gold, tmp_path, evaluate):
    loaded = warehouse_gold[0]
    common, dev_episodes, dev_tasks, replay, unit = offline_rsi_fixture(warehouse_gold, tmp_path)
    out = tmp_path / "rsi"
    dev_options = ["--student-model", "fixture-student"] if evaluate else ["--dev-episodes", dev_episodes]
    run = subprocess.run([sys.executable, "-m", "foundry_v2.cli", "rsi", *common, *dev_options,
                          "--out", str(out)], cwd=ROOT, capture_output=True, text=True, timeout=90)
    assert run.returncode == 0, run.stdout + run.stderr
    report = json.loads((out / "rsi_manifest.json").read_text())
    assert report["dev_counts"] == {"verified_failure": 1}
    assert report["dev_diagnosis"]["failure_counts"] == {"schema_or_output_error": 1}
    assert report["budget_match"]["matched"] and not report["matched_budget_claim_eligible"]
    assert report["replay_task_ids"] == sorted(task.task_id for task in replay)
    for arm in ("targeted", "random"):
        fresh_ds = load_task_dataset(out / arm / "taskset")
        arm_run = load_run_bundle(out / arm / "teacher_run")
        verify_disjoint([*dev_tasks, *replay], fresh_ds, arm)
        regrade = regrade_run_bundle(arm_run.run_dir, env_packages={loaded.spec_pack.domain_id: loaded}, taskset_dir=fresh_ds.dataset_dir)
        assert not regrade.diffs and regrade.matched_original == arm_run.meta.trial_count == 1
        assert report["synthesis"][arm]["realized_by_split"] == {"train": 1}
        assert report["replay_mix_loss_tokens"][arm] == {"fresh": 3 * unit, "normal_replay": unit, "boundary_replay": unit}
        assert report["sft"][arm]["assistant_loss_tokens"] == 5 * unit
        assert report["sft"][arm]["count"] == 4
        records = read_jsonl(out / arm / "train.jsonl")
        assert {task.task_id for task in replay} <= {data["task_id"] for data in records}
        assert len(records) == 4 and all(row["total_tokens"] <= 4096 for row in records)
