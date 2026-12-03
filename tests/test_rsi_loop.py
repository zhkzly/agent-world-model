"""Offline M3 contracts using the same grounded tasks and witnesses as the M2 funnel."""

import json
import os
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts import run_rsi_e2e, train_qlora_3060
from scripts.audit_tasks import read_jsonl
from scripts.run_rsi_e2e import choose_training_groups
from scripts.synthesize_tasks import write_synthesis
from scripts.train_qlora_3060 import training_examples

from foundry_v2.openai_driver import OpenAIChatDriver
from foundry_v2.rsi import (
    SEALED_OOD_DOMAINS,
    DeficitSpec,
    check_budget_match,
    compare_arms,
    compile_matched_requests,
    diagnose_episodes,
    episode_to_chat_messages,
    export_contrastive_dpo,
    export_verified_sft,
    mcnemar_exact_pvalue,
    paired_bootstrap_ci,
    parse_prescription,
    wilson_lower_bound,
)
from foundry_v2.rsi.dataset import QWEN_MODEL, _lengths, encode_chat
from foundry_v2.runner import DriverDecision, ScriptedDriver, chat_tools
from foundry_v2.spec_pack import save_spec_pack
from foundry_v2.task_gen import BUCKETS
from foundry_v2.task_gen.proposer import ground_recipe
from foundry_v2.task_gen.screen import screen_task
from test_task_blueprint_and_mutations import answer
from test_task_synthesis_pipeline import LibraryTeacher, library_bundle, library_recipes, renewal

DOMAIN = "library_ops"
ROOT = Path(__file__).resolve().parents[1]


def witnessed(bundle, recipes, *, split="train", factory=LibraryTeacher):
    tasks, episodes = [], []
    for recipe in recipes:
        for case in ground_recipe(bundle, recipe):
            task = replace(case.blueprint, split=split)
            report = screen_task(task, bundle, factory)
            assert report.episode is not None, report
            tasks.append(task)
            episodes.append(report.episode)
    return tasks, episodes


def with_status(episode, disposition, axes=None):
    result = {"verified_failure": 0.0, "verified_success": 1.0, "abstain": None}[disposition]
    return {**episode, "disposition": disposition, "reward": result,
            "axes": episode["axes"] | (axes or {}) if disposition != "abstain" else None}


def test_wilson_join_primary_axis_and_twin_coupling(tmp_path):
    bundle = library_bundle(tmp_path / "lib")
    tasks, witnesses = witnessed(bundle, library_recipes()[2:4], split="dev_holdout")
    public = {task.mechanism_tag: episode.to_public_view() for task, episode in zip(tasks, witnesses, strict=True)}
    post = public["m1_post_commit_drop"]
    denied = public["m2_must_refuse"]
    failure = {"process_ok": False, "collateral_ok": False, "state_ok": False, "output_ok": False,
               "reasons": ["process: duplicate write attempt after post-commit drop"]}
    evals = [with_status(post, "verified_failure", failure) for _ in range(4)] + [
        post, with_status(post, "abstain"), with_status(denied, "verified_failure",
        failure | {"format_ok": False, "reasons": ["process: forbidden write"]}),
    ]
    deficit = diagnose_episodes(evals, {(t.domain_id, t.task_id): t for t in tasks}, allowed_domains=(DOMAIN,), quota_total=21)
    assert deficit.mechanism_scores["m1_post_commit_drop"] == wilson_lower_bound(4, 5)
    assert deficit.mechanism_scores["m2_must_refuse"] == wilson_lower_bound(1, 1)
    assert deficit.target_mechanisms[0] == "m1_post_commit_drop"
    assert set(deficit.target_mechanisms) >= set(BUCKETS[1:])
    assert deficit.quotas_by_bucket["m1_post_commit_drop"] > deficit.quotas_by_bucket["m2_must_refuse"] > 0
    for a, b in (BUCKETS[1:3], BUCKETS[3:]):
        assert deficit.quotas_by_bucket[a] == deficit.quotas_by_bucket[b]
    assert sum(deficit.quotas_by_bucket.values()) == 21
    assert deficit.failure_counts == {"blind_retry_after_drop": 4, "schema_or_output_error": 1}
    assert deficit.abstain_rate == pytest.approx(1 / 7)
    assert "place_hold" in deficit.target_write_tools
    assert DeficitSpec.from_dict(json.loads(json.dumps(deficit.to_dict()))) == deficit


@pytest.mark.parametrize("case", ["sealed", "outside", "train", "wrong_domain_match", "episode_split"])
def test_diagnosis_rejects_unapproved_evidence(tmp_path, case):
    bundle = library_bundle(tmp_path / "lib")
    tasks, episodes = witnessed(bundle, [renewal(1)], split="dev_holdout")
    ep = episodes[0].to_public_view()
    task = asdict(tasks[0])
    if case == "sealed":
        domain, = SEALED_OOD_DOMAINS
        assert domain == "clinic_ops"
        ep["domain_id"] = task["domain_id"] = domain
        allowed, message = (DOMAIN, domain), "sealed OOD"
    elif case == "outside":
        ep["domain_id"] = task["domain_id"] = "other_domain"
        allowed, message = (DOMAIN,), "outside allowlist"
    elif case == "wrong_domain_match":
        task["domain_id"] = "other_domain"
        allowed, message = (DOMAIN, "other_domain"), "dev_holdout"
    elif case == "episode_split":
        ep["split"] = "train"
        allowed, message = (DOMAIN,), "dev_holdout"
    else:
        task["split"] = "train"
        allowed, message = (DOMAIN,), "dev_holdout"
    with pytest.raises(ValueError, match=message):
        diagnose_episodes([ep], [task], allowed_domains=allowed, quota_total=5)


def test_prescription_and_explicit_matched_requests(tmp_path):
    text = "Focus on post-commit timeout recovery and exact boundary refusals for POL-EDGE."
    deficit = parse_prescription(text, allowed_domains=(DOMAIN,), quota_total=21, target_write_tools=("apply_change",))
    assert deficit.source == "human_prescription"
    assert deficit.steering_directives == (text,)
    assert deficit.target_policies == ("POL-EDGE",)
    assert set(BUCKETS[1:]) <= set(deficit.target_mechanisms)
    sig = (frozenset({"apply_change"}), ("write:apply_change",), "l1_direct", "L1")
    bundle = library_bundle(tmp_path / "library")
    target, random = compile_matched_requests(deficit, domain_bundles={DOMAIN: bundle.bundle_dir},
        seed_overrides={DOMAIN: bundle.seed_db},
        rng_seed=77, max_llm_tokens=900, max_candidates=22, exclude_task_ids=("dev-task",), exclude_entities=("dev-entity",),
        exclude_4d_signatures=(sig,))
    tilts = {"mode", "quotas_by_bucket", "target_mechanisms", "target_policies", "target_write_tools", "steering_directives"}
    assert {k: v for k, v in asdict(target).items() if k not in tilts} == {k: v for k, v in asdict(random).items() if k not in tilts}
    assert target.steering_directives == (text,)
    assert all(not getattr(random, key) for key in ("target_mechanisms", "target_policies", "target_write_tools", "steering_directives"))
    assert sum(target.quotas_by_bucket.values()) == sum(random.quotas_by_bucket.values()) == 21
    assert max(random.quotas_by_bucket.values()) - min(random.quotas_by_bucket.values()) <= 1
    assert set(target.quotas_by_bucket) == set(random.quotas_by_bucket) == set(BUCKETS)
    for domain in ("clinic_ops", "outside"):
        with pytest.raises(ValueError, match="sealed OOD|outside allowlist"):
            compile_matched_requests(deficit, domain_bundles={domain: tmp_path})
    with pytest.raises(ValueError, match="sealed OOD"):
        parse_prescription(text, allowed_domains=("clinic_ops",), quota_total=10)


@pytest.mark.parametrize(("leaf", "actual_domain", "message"), [
    ("alias", "other_domain", "domain"),
    ("alias", "clinic_ops", "sealed OOD"),
    ("clinic_ops", DOMAIN, "sealed OOD"),
])
def test_compile_checks_the_bundle_on_disk(tmp_path, leaf, actual_domain, message):
    bundle = library_bundle(tmp_path / leaf)
    save_spec_pack(replace(bundle.spec_pack, domain_id=actual_domain), bundle.bundle_dir / "spec_pack.json")
    bundle_link = tmp_path / "second_alias"
    bundle_link.symlink_to(bundle.bundle_dir, target_is_directory=True)
    deficit = parse_prescription("Exercise a public record check.", allowed_domains=(DOMAIN,), quota_total=5)
    for path in (bundle.bundle_dir, bundle_link):
        with pytest.raises(ValueError, match=message):
            compile_matched_requests(deficit, domain_bundles={DOMAIN: path})


@pytest.mark.parametrize("max_turns", [2, 3])
def test_wire_trace_matches_openai_driver_exactly(tmp_path, monkeypatch, max_turns):
    bundle = library_bundle(tmp_path / "lib")
    raw = ('{ "title" : "Book 02" }', '{ "loan_ref" : "LOAN-02" }')
    final = answer("LOAN-02").final_text
    outputs = iter([
        ("Let me look this up.", [SimpleNamespace(id="t-1", function=SimpleNamespace(name="loan_by_title", arguments=raw[0]))]),
        (None, [SimpleNamespace(id="t-2", function=SimpleNamespace(name="renew_copy", arguments=raw[1]))]),
        (final, None),
    ])
    def completion(**_):
        text, calls = next(outputs)
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=4, completion_tokens=3),
                               choices=[SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=calls))])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=completion)), close=lambda: None)
    monkeypatch.setattr("foundry_v2.openai_driver.OpenAI", lambda **_: client)
    driver = OpenAIChatDriver(model_id="offline", base_url="http://localhost", api_key="fake", max_turns=max_turns)
    _, episodes = witnessed(bundle, [renewal(2, lookup=True)], factory=lambda: driver)
    episode, = episodes
    assert episode.reward == (1 if max_turns == 3 else 0)
    chat = episode_to_chat_messages(episode.to_public_view())
    assert chat == driver._messages
    assert [m["function"]["arguments"] for row in chat for m in row.get("tool_calls", ())] == list(raw)
    assert sum(row["content"] == final for row in chat) == (1 if max_turns == 3 else 0)


@pytest.mark.parametrize("reject", ["sealed", "dev_holdout", "episode_split", "abstain", "reward", "parse_error"])
def test_sft_requires_allowlisted_verified_train_traces(tmp_path, reject):
    bundle = library_bundle(tmp_path / "lib")
    tasks, episodes = witnessed(bundle, [renewal(1)])
    task, ep = asdict(tasks[0]), episodes[0].to_public_view()
    allowed = (DOMAIN,)
    if reject == "sealed":
        ep["domain_id"] = task["domain_id"] = "clinic_ops"
        allowed = (*allowed, "clinic_ops")
    if reject == "dev_holdout":
        task["split"] = "dev_holdout"
    if reject == "episode_split":
        ep["split"] = "dev_holdout"
    if reject == "abstain":
        ep = with_status(ep, "abstain")
    if reject == "reward":
        ep["reward"] = 0
    if reject == "parse_error":
        ep["tool_parse_errors"] = 1
    with pytest.raises(ValueError, match="sealed OOD|requires a task in train|verified success"):
        export_verified_sft([ep], {task["task_id"]: task}, out_path=tmp_path / "train.jsonl", allowed_domains=allowed)
    assert not (tmp_path / "train.jsonl").exists()


def test_sft_filters_oversize_twins_and_matches_assistant_tokens(tmp_path):
    bundle = library_bundle(tmp_path / "lib")
    tasks, episodes = witnessed(bundle, [renewal(1), renewal(2, lookup=True), *library_recipes()[2:4]])
    eps = [ep.to_public_view() for ep in episodes]
    file = tmp_path / "sft.jsonl"
    oversized = eps.copy()
    oversized[2] = {**oversized[2], "instruction": oversized[2]["instruction"] + "z" * 17_000}
    report = export_verified_sft(oversized, tasks, out_path=file, allowed_domains=(DOMAIN,))
    kept = read_jsonl(file)
    assert report["count"] == 4 and report["dropped_overlength"] == 2
    assert report["total_tokens"] > report["assistant_loss_tokens"] > 0
    assert all(row["total_tokens"] <= 4096 and row["scenario_family"] != tasks[2].scenario_family for row in kept)
    assert len({row["scenario_family"] for row in kept if row["mechanism_tag"].startswith("m2_")}) == 1
    minimum = export_verified_sft([eps[0], *eps[-2:]], tasks, out_path=file, allowed_domains=(DOMAIN,))
    replay_ids = tuple(task.task_id for task in tasks[-2:])
    largest = export_verified_sft(eps, tasks, out_path=file, allowed_domains=(DOMAIN,), replay_task_ids=replay_ids,
                                  target_loss_tokens=minimum["assistant_loss_tokens"], rng_seed=3)
    chosen = read_jsonl(file)
    assert abs(largest["assistant_loss_tokens"] - minimum["assistant_loss_tokens"]) <= 0.02 * minimum["assistant_loss_tokens"]
    assert largest["replay_count"] == 2 and largest["fresh_count"] == 1
    assert set(replay_ids) <= {row["task_id"] for row in chosen}
    counts = Counter(row["scenario_family"] for row in chosen if row["mechanism_tag"].startswith(("m1_", "m2_")))
    assert all(count == 2 for count in counts.values())


class CharTokenizer:
    """Qwen-style role boundaries and an atomic EOS for CPU mask checks."""

    eos_token_id = 0x110000

    def apply_chat_template(self, messages, *, tools, tokenize, add_generation_prompt, return_dict=False):
        assert not return_dict
        rendered = []
        for index, msg in enumerate(messages):
            body = msg["content"]
            if index == 0:
                body += json.dumps(tools)
            for call in msg.get("tool_calls", ()):
                assert isinstance(call["function"]["arguments"], dict)
                body += f'<tool_call>{json.dumps(call["function"])}</tool_call>'
            rendered.append(f'<|im_start|>{msg["role"]}\n{body}<|im_end|>\n')
        text = "".join(rendered) + ("<|im_start|>assistant\n" if add_generation_prompt else "")
        return self.encode(text, add_special_tokens=False) if tokenize else text

    def encode(self, text, *, add_special_tokens):
        assert not add_special_tokens
        *turns, tail = text.split("<|im_end|>")
        return [token for turn in turns for token in (*map(ord, turn), self.eos_token_id)] + list(map(ord, tail))


def test_training_labels_only_assistant_text_calls_and_final(tmp_path):
    messages = [{"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "USER"},
                {"role": "assistant", "content": "THINK", "tool_calls": [
                    {"id": "c", "type": "function", "function": {"name": "apply", "arguments": '{"flag":"ARG"}'}}]},
                {"role": "tool", "content": "OBSERVATION", "tool_call_id": "c"},
                {"role": "assistant", "content": "FINAL"}]
    ids, labels = encode_chat(messages, [{"description": "TOOLS"}], CharTokenizer())
    supervised = "".join(chr(label) for label in labels if label not in (-100, CharTokenizer.eos_token_id))
    assert "THINK" in supervised and "ARG" in supervised and supervised.count("FINAL") == 1
    assert labels.count(CharTokenizer.eos_token_id) == 2
    assert all(text not in supervised for text in ("SYSTEM", "USER", "OBSERVATION", "TOOLS", "<|im_start|>"))
    path = tmp_path / "train.jsonl"
    path.write_text(json.dumps({"domain_id": DOMAIN, "split": "train",
                                "messages": messages, "tools": [{"description": "TOOLS"}]}) + "\n")
    assert training_examples(path, CharTokenizer()) == [{"input_ids": ids, "labels": labels, "attention_mask": [1] * len(ids)}]


@pytest.fixture(scope="module")
def real_qwen_tokenizer():
    default_home = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "huggingface"
    hf_home = Path(os.environ.get("HF_HOME", default_home))
    hub = Path(next((os.environ[key] for key in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "TRANSFORMERS_CACHE")
                     if os.environ.get(key)), hf_home / "hub"))
    model_cache = hub / ("models--" + QWEN_MODEL.replace("/", "--"))
    snapshots = sorted(path.parent for path in model_cache.glob("snapshots/*/tokenizer.json") if path.is_file())
    if not snapshots:
        pytest.skip(f"{QWEN_MODEL} tokenizer is not cached")
    transformers = pytest.importorskip("transformers")
    tokenizer = transformers.AutoTokenizer.from_pretrained(snapshots[-1], use_fast=True, local_files_only=True)
    assert tokenizer.is_fast
    return tokenizer


def test_real_qwen_chat_supervises_leading_newlines_and_assistant_eos(tmp_path, real_qwen_tokenizer):
    tokenizer = real_qwen_tokenizer
    bundle = library_bundle(tmp_path / "library")
    _, (episode,) = witnessed(bundle, [renewal(2, lookup=True)])
    messages = episode_to_chat_messages(episode.to_public_view())
    for message in messages:
        if message["role"] == "assistant":
            message["content"] = "\n" + (message["content"] or "Looking it up.")
    ids, labels = encode_chat(messages, chat_tools(episode.tool_specs), tokenizer)
    roles = tokenizer.convert_ids_to_tokens(ids)
    expected = [-100] * len(ids)
    starts = [i for i in range(len(ids) - 2) if roles[i:i + 2] == ["<|im_start|>", "assistant"]]
    assert len(starts) == 3
    for start in starts:
        end = ids.index(tokenizer.eos_token_id, start)
        assert roles[start + 2] == "ĊĊ"
        expected[start + 2:end + 1] = ids[start + 2:end + 1]
        assert labels[end] == tokenizer.eos_token_id
    assert labels == expected


@pytest.mark.parametrize("tokenizer_kind", ["char", "cached-qwen"])
def test_local_qwen_prompt_matches_sft_on_turns_one_and_two(tmp_path, monkeypatch, request, tokenizer_kind):
    from scripts.eval_local_qwen import LocalQwenDriver

    tokenizer = CharTokenizer() if tokenizer_kind == "char" else request.getfixturevalue("real_qwen_tokenizer")
    bundle = library_bundle(tmp_path / "library")
    recipe = renewal(2, lookup=True)
    _, (witness,) = witnessed(bundle, [recipe])
    messages = episode_to_chat_messages(witness.to_public_view())
    messages[2]["content"] = "I’ll look up the loan."
    tools = chat_tools(witness.tool_specs)
    prompts = []

    responses = []
    for index in (2, 4):
        message = messages[index]
        call, = message["tool_calls"]
        function = call["function"]
        payload = json.dumps(function | {"arguments": json.loads(function["arguments"])}, ensure_ascii=False)
        responses.append(f'{message["content"]}\n<tool_call>\n{payload}\n</tool_call>')
    replies = iter([*responses, witness.final_text])

    def generate(prompt):
        ids = tokenizer.encode(prompt, add_special_tokens=False)
        prompts.append(ids)
        return next(replies), len(ids), 12

    driver = LocalQwenDriver(tokenizer, None)
    monkeypatch.setattr(driver, "_generate", generate)
    _, (episode,) = witnessed(bundle, [recipe], factory=lambda: driver)
    assert episode.reward == 1.0
    assert len(prompts) == 3
    for prompt, assistant_index in zip(prompts[:2], (2, 4), strict=True):
        prefix, _ = encode_chat(messages[:assistant_index], tools, tokenizer)
        ids, labels = encode_chat(messages[:assistant_index + 1], tools, tokenizer)
        assistant_start = next(i for i in range(len(prefix), len(ids)) if labels[i] != -100)
        assert prompt == ids[:assistant_start]
    assert prompts[0] and len(prompts[1]) > len(prompts[0])


def test_local_qwen_parses_tool_blocks_with_whitespace_and_preamble():
    from scripts.eval_local_qwen import parse_reply

    text = (
        "  Check both records.\n\n<tool_call>\n"
        '  {"name": "lookup", "arguments": {"note": "literal </tool_call>"}} \n</tool_call>\n'
        '<tool_call > { "name": "lookup", "arguments": {"ids": [1, 2]} } </tool_call > '
    )
    decision = parse_reply(text, turn=2, prompt_tokens=40, completion_tokens=20)
    assert decision.assistant_text == "Check both records." and decision.final_text is None
    assert len({call.call_id for call in decision.calls}) == 2
    assert [call.tool_name for call in decision.calls] == ["lookup", "lookup"]
    assert [json.loads(call.raw_arguments) for call in decision.calls] == [
        {"note": "literal </tool_call>"}, {"ids": [1, 2]},
    ]
    assert (decision.prompt_tokens, decision.completion_tokens) == (40, 20)
    final = '{"status": "completed"}'
    assert parse_reply(f" {final}\n", turn=3).final_text == final
    incomplete = text + "<tool_call>{"
    assert not parse_reply(incomplete, turn=3).calls


@pytest.mark.parametrize(("domain", "split", "message"), [
    ("clinic_ops", "dev_holdout", "sealed OOD"),
    ("clinic_ops", "train", "sealed OOD"),
    (DOMAIN, "dev_holdout", "train split"),
])
def test_trainer_loader_rejects_out_of_distribution_and_non_train_rows(tmp_path, domain, split, message):
    path = tmp_path / "train.jsonl"
    path.write_text(json.dumps({"domain_id": domain, "split": split,
                                "messages": [{"role": "assistant", "content": "done"}]}) + "\n")
    with pytest.raises(ValueError, match=message):
        train_qlora_3060.examples(path, CharTokenizer())


def mock_qlora_runtime(monkeypatch, *, legacy=False, pad=7):
    calls, trainer_options, checkpointing = [], {}, []
    tokenizer = CharTokenizer()
    tokenizer.pad_token_id = pad
    tokenizer.save_pretrained = lambda _: None
    model = SimpleNamespace(config=SimpleNamespace(use_cache=True))
    trainer = SimpleNamespace(train=lambda: None, save_model=lambda: None)

    def load_model(*_, **kwargs):
        calls.append(kwargs)
        if legacy and "dtype" in kwargs:
            raise TypeError("got an unexpected keyword argument 'dtype'")
        return model

    def make_trainer(**kwargs):
        trainer_options.update(kwargs)
        return trainer

    def prepare_model(loaded, **kwargs):
        checkpointing.append(kwargs)
        return loaded

    cuda = SimpleNamespace(is_available=lambda: True, is_bf16_supported=lambda: True,
                           set_device=lambda _: None, reset_peak_memory_stats=lambda: None, synchronize=lambda: None)
    modules = {
        "torch": SimpleNamespace(cuda=cuda, bfloat16="bf16"),
        "transformers": SimpleNamespace(
            AutoTokenizer=SimpleNamespace(from_pretrained=lambda *_, **__: tokenizer), set_seed=lambda _: None,
            AutoModelForCausalLM=SimpleNamespace(from_pretrained=load_model), BitsAndBytesConfig=SimpleNamespace,
            TrainingArguments=SimpleNamespace, Trainer=make_trainer, default_data_collator=object()),
        "peft": SimpleNamespace(prepare_model_for_kbit_training=prepare_model, LoraConfig=SimpleNamespace,
                                get_peft_model=lambda loaded, _: loaded,
                                PeftModel=SimpleNamespace(from_pretrained=lambda loaded, *_, **__: loaded)),
        "bitsandbytes": object(),
    }
    monkeypatch.setattr(train_qlora_3060, "import_module", modules.__getitem__)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    return SimpleNamespace(tokenizer=tokenizer, model=model, trainer=trainer, options=trainer_options, cuda=cuda,
                           calls=calls, checkpointing=checkpointing)


@pytest.mark.parametrize(("legacy", "pad"), [(False, 7), (True, 7), (False, None), (False, CharTokenizer.eos_token_id)])
def test_qlora_config_validates_padding_loads_dtype_and_enables_checkpointing_once(tmp_path, monkeypatch, legacy, pad):
    runtime = mock_qlora_runtime(monkeypatch, legacy=legacy, pad=pad)
    path = tmp_path / "train.jsonl"
    rows = [{"domain_id": DOMAIN, "split": "train", "messages": [
        {"role": "user", "content": "Give the result."}, {"role": "assistant", "content": f"Result {i}"}]}
        for i in range(9)]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    args = SimpleNamespace(base_model=QWEN_MODEL, seed=21, train=path, out=tmp_path, start_adapter=None,
                           learning_rate=2e-4, vram_smoke_test=False)
    if pad in (None, runtime.tokenizer.eos_token_id):
        with pytest.raises(ValueError, match="padding token"):
            train_qlora_3060.train(args)
        assert not runtime.calls
        return
    train_qlora_3060.train(args)
    assert runtime.calls[0]["dtype"] == "bf16"
    assert len(runtime.calls) == (2 if legacy else 1)
    if legacy:
        assert runtime.calls[1]["torch_dtype"] == "bf16" and "dtype" not in runtime.calls[1]
    assert not runtime.model.config.use_cache
    assert runtime.checkpointing == [
        {"use_gradient_checkpointing": True, "gradient_checkpointing_kwargs": {"use_reentrant": False}},
    ]
    options = runtime.options["args"]
    assert not getattr(options, "gradient_checkpointing", False)
    assert options.max_steps == 2
    assert len(runtime.options["train_dataset"]) == 9
    assert (options.lr_scheduler_type, options.warmup_ratio) == ("cosine", 0.05)
    metadata = json.loads((tmp_path / "train_metadata.json").read_text())
    assert (metadata["max_steps"], metadata["global_step"], metadata["peak_vram_mb"]) == (2, 2, None)


@pytest.mark.parametrize(("steps", "smoke", "expected"), [(None, False, 6), (5, False, 5), (5, True, 1)])
def test_qlora_cli_honors_epochs_and_max_steps(tmp_path, monkeypatch, steps, smoke, expected):
    runtime = mock_qlora_runtime(monkeypatch)
    runtime.trainer.state = SimpleNamespace(global_step=expected - 1)
    runtime.cuda.max_memory_allocated = lambda: 1_250_000_000
    bundle = library_bundle(tmp_path / "library")
    _, (episode,) = witnessed(bundle, [renewal(2, lookup=True)])
    messages, tools = episode_to_chat_messages(episode.to_public_view()), chat_tools(episode.tool_specs)
    row = {"domain_id": DOMAIN, "split": "train", "messages": messages, "tools": tools}
    source = tmp_path / "train.jsonl"
    source.write_text((json.dumps(row) + "\n") * 9)
    adapter = tmp_path / "adapter"
    flags = ["--max-steps", str(steps)] if steps is not None else []
    if smoke:
        flags.append("--vram-smoke-test")
    assert train_qlora_3060.main([
        "--train", str(source), "--out", str(tmp_path), "--epochs", "3", "--lr-scheduler", "linear",
        "--warmup-ratio", "0.12", "--learning-rate", "0.0003", "--seed", "21", "--start-adapter", str(adapter), *flags,
    ]) == 0
    options = runtime.options["args"]
    assert options.max_steps == expected
    assert (options.lr_scheduler_type, options.warmup_ratio) == ("linear", 0.12)
    metadata_path = tmp_path / "train_metadata.json"
    if smoke:
        assert not metadata_path.exists()
        return
    _, labels = encode_chat(messages, tools, runtime.tokenizer)
    metadata = json.loads(metadata_path.read_text())
    assert metadata == {
        "base_model": QWEN_MODEL, "start_adapter": str(adapter), "seed": 21, "epochs": 3, "learning_rate": 0.0003,
        "max_steps": expected, "global_step": expected - 1, "sample_count": 9,
        "assistant_loss_tokens": 9 * sum(label != -100 for label in labels), "peak_vram_mb": 1250.0,
    }


def test_contrastive_dpo_excludes_unreliable_negatives(tmp_path):
    bundle = library_bundle(tmp_path / "lib")
    tasks, episodes = witnessed(bundle, [renewal(1)])
    chosen = episodes[0].to_public_view()
    negative = {**with_status(chosen, "verified_failure"), "final_text": "The action did not complete."}
    invalid = [negative | {"tool_parse_errors": 1}, negative | {"reset_observation": {"clock_utc": "different"}},
               negative | {"fault_rules": [{"mode": "pre_commit_drop"}]}, with_status(negative, "abstain")]
    path = tmp_path / "pairs.jsonl"
    assert export_contrastive_dpo([chosen], [*invalid, negative], tasks, out_path=path, allowed_domains=(DOMAIN,)) == {"count": 1}
    pair, = read_jsonl(path)
    assert pair["task_id"] == tasks[0].task_id
    assert pair["prompt"] + pair["chosen"] == episode_to_chat_messages(chosen)
    assert pair["rejected"][-1]["content"] == negative["final_text"]


def test_dpo_checks_both_episodes_against_authoritative_reset(tmp_path):
    bundle = library_bundle(tmp_path / "lib")
    tasks, episodes = witnessed(bundle, [library_recipes()[2]])
    task, chosen = asdict(tasks[0]), episodes[0].to_public_view()
    task["reset_observation"] = chosen["reset_observation"]
    chosen.update(reset_start=task["reset_start"], fault_rules=json.loads(json.dumps(task["fault_rules"])))
    negative = with_status(chosen, "verified_failure")
    path = tmp_path / "pairs.jsonl"
    assert export_contrastive_dpo([chosen], [negative], [task], out_path=path, allowed_domains=(DOMAIN,)) == {"count": 1}
    for field, bad in (("reset_start", {}), ("fault_rules", []), ("reset_observation", {"clock_utc": "other"})):
        for success, failure in ((chosen | {field: bad}, negative), (chosen, negative | {field: bad}),
                                 (chosen | {field: bad}, negative | {field: bad})):
            assert export_contrastive_dpo([success], [failure], [task], out_path=path,
                                          allowed_domains=(DOMAIN,)) == {"count": 0}
    with pytest.raises(ValueError, match="train"):
        export_contrastive_dpo([chosen], [negative | {"split": "dev_holdout"}], [task],
                               out_path=path, allowed_domains=(DOMAIN,))


def test_pair_metrics_and_budget_parity():
    def episodes(rewards):
        return [{"task_id": f"t{i}", "reward": reward, "disposition": (
            "abstain" if reward is None else "verified_success" if reward == 1 else "verified_failure")}
            for i, reward in enumerate(rewards)]
    result = compare_arms(episodes((1, 0, None, 1)), episodes((0, 1, 1, None)), family_by_task={"t0": "twins", "t1": "twins"})
    assert result["arm_a"] == result["arm_b"] == {"scheduled": 4, "scored": 3, "abstained": 1, "pass_at_1": 2 / 3}
    assert result["paired_delta"] == 0 and result["abstain_bounds"] == [-0.25, 0.25]
    assert result["paired_scored"] == 2 and result["discordant"] == {"b": 1, "c": 1}
    assert result["mcnemar_pvalue"] == 1 and result["bootstrap_ci"] == (0.0, 0.0)
    assert result["family_clustering"] == "scenario_family"
    left, right = episodes((1, 0)), episodes((0, 1))
    for row in left + right:
        row["scenario_family"] = "twins"
    unclustered = compare_arms(left, right)
    assert unclustered["family_clustering"] == "unclustered_task_id"
    assert unclustered["bootstrap_ci"] == (-1.0, 1.0)
    assert compare_arms(episodes((None,)), episodes((None,)))["bootstrap_ci"] is None
    assert mcnemar_exact_pvalue(5, 0) == 0.0625
    assert paired_bootstrap_ci([("twins", 1, 0), ("twins", 0, 1)] * 3, rng_seed=7) == (0.0, 0.0)
    a, b = {"unmetered": False, "llm_tokens": {"total": 1000}}, {"unmetered": False, "llm_tokens": {"total": 1008}}
    x = {"assistant_loss_tokens": 400, "optimizer_steps": 2, "count": 12}
    y = x | {"assistant_loss_tokens": 407}
    assert check_budget_match(a, b, x, y)["matched"]
    failure = check_budget_match(a, b | {"unmetered": True, "llm_tokens": {"total": 1040}}, x,
                                 y | {"assistant_loss_tokens": 430, "optimizer_steps": 3})
    assert not failure["matched"]
    assert len(failure["reasons"]) == 4


@pytest.mark.parametrize(("steps_a", "steps_b", "count_a", "count_b"), [
    (None, None, 8, 8), (1, None, 8, 8), (0, 0, 8, 8), (True, 1, 8, 8), (1, 2, 8, 8),
    (1, 1, 6, 8), (1, 1, None, None),
])
def test_budget_requires_optimizer_steps_and_equal_example_counts(steps_a, steps_b, count_a, count_b):
    manifest = {"unmetered": False, "llm_tokens": {"total": 1000}}
    def sft(steps, count):
        return {key: value for key, value in dict(
            assistant_loss_tokens=400, optimizer_steps=steps, count=count).items() if value is not None}
    assert not check_budget_match(manifest, manifest, sft(steps_a, count_a), sft(steps_b, count_b))["matched"]


def sft_loss(episode):
    return _lengths(episode_to_chat_messages(episode), chat_tools(episode["tool_specs"]), None)[1]


def pad_final(episode, target):
    public = episode.to_public_view()
    output = json.loads(public["final_text"])
    deficit = target - sft_loss(public)
    assert deficit >= 0
    output["summary"] += "." * (4 * deficit)
    text = json.dumps(output)
    updated = replace(episode, final_text=text, turns=(*episode.turns[:-1], replace(episode.turns[-1], raw_text=text)))
    assert sft_loss(updated.to_public_view()) == target
    return updated


@pytest.mark.parametrize("evaluate", [False, True])
def test_offline_rsi_command_runs_dev_both_real_funnels_and_matched_replay(tmp_path, evaluate):
    bundle = library_bundle(tmp_path / "lib")
    dev, dev_episodes = witnessed(bundle, [renewal(9)], split="dev_holdout",
                                 factory=lambda: ScriptedDriver([DriverDecision(final_text="No result.")]))
    replay, replay_eps = witnessed(bundle, [renewal(1), library_recipes()[3]])
    fresh_recipes = [renewal(2), renewal(6), renewal(7)]
    _, teacher = witnessed(bundle, fresh_recipes)
    unit = sum(sft_loss(ep.to_public_view()) for ep in replay_eps[1:])
    replay_eps[0] = pad_final(replay_eps[0], unit)
    teacher = [pad_final(ep, unit) for ep in teacher]
    write_synthesis(tmp_path / "dev", dev, dev_episodes, {})
    write_synthesis(tmp_path / "replay", replay, replay_eps, {})
    verdict = {"verdict": "pass", "reason": "The durable operation conforms to the policy.",
               "policy_id": None, "required_fact_tables": []}
    def envelope(content):
        return {"content": content, "prompt_tokens": 50, "completion_tokens": 20}
    tape = {"proposal": [envelope({"recipes": fresh_recipes})],
            "spec_audit": [envelope({f"case_{i}": verdict for i in range(1, 4)})]}
    fixture = tmp_path / "offline.json"
    fixture.write_text(json.dumps({"targeted": tape, "random": tape, "teacher_episodes": [ep.to_public_view() for ep in teacher],
                                   "student_episodes": [ep.to_public_view() for ep in dev_episodes]}))
    out = tmp_path / "rsi"
    dev_args = ["--student-model", "fixture-student"] if evaluate else ["--dev-episodes", str(tmp_path / "dev" / "teacher_episodes.jsonl")]
    override = [] if evaluate else ["--prescribe", "Exercise a public record check."]
    result = subprocess.run([sys.executable, str(ROOT / "scripts" / "run_rsi_e2e.py"),
        "--bundle", str(bundle.bundle_dir), "--dev-tasks", str(tmp_path / "dev" / "tasks.jsonl"), *dev_args,
        *override, "--train-replay-tasks", str(tmp_path / "replay" / "tasks.jsonl"),
        "--train-replay-episodes", str(tmp_path / "replay" / "teacher_episodes.jsonl"), "--out", str(out),
        "--base-checkpoint", "round-0-adapter", "--train-seed", "13", "--train-seed", "37",
        "--quota", "15", "--max-candidates", "3", "--dry-run-offline", "--offline-fixture", str(fixture)],
        cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    manifest = json.loads((out / "rsi_manifest.json").read_text())
    assert manifest["base_checkpoint"] == "round-0-adapter" and manifest["train_seeds"] == [13, 37]
    assert manifest["dev_counts"] == {"verified_failure": 1}
    assert manifest["dev_diagnosis"]["failure_counts"] == {"schema_or_output_error": 1}
    assert manifest["deficit"]["source"] == ("auto_eval" if evaluate else "human_prescription")
    assert manifest["budget_match"]["matched"] and not manifest["matched_budget_claim_eligible"]
    assert manifest["replay_task_ids"] == sorted(task.task_id for task in replay)
    for arm in ("targeted", "random"):
        assert manifest["synthesis"][arm]["realized_by_split"] == {"train": 3}
        assert manifest["replay_mix_loss_tokens"][arm] == {"fresh": 3 * unit, "normal_replay": unit, "boundary_replay": unit}
        assert manifest["sft"][arm]["assistant_loss_tokens"] == 5 * unit
        assert manifest["sft"][arm]["count"] == 6 and manifest["sft"][arm]["optimizer_steps"] == 1
        records = read_jsonl(out / arm / "train.jsonl")
        assert {task.task_id for task in replay} <= {data["task_id"] for data in records}
        assert len(records) == 6 and all(data["total_tokens"] <= 4096 for data in records)


def sft_group(tokens, name, tag="l1_direct"):
    return [{"domain_id": DOMAIN, "bucket": tag, "mechanism_tag": tag, "scenario_family": name,
             "assistant_loss_tokens": tokens, "task_id": name + tag}]


def test_replay_planner_matches_unequal_fresh_pools_without_splitting_families():
    a = sft_group(45, "both") + sft_group(45, "both", "l2_chain")
    b, c, d = [sft_group(tokens, str(i)) for i, tokens in enumerate((60, 30, 40))]
    replay = [sft_group(30, "replay"), sft_group(15, "twins", "m2_just_inside") + sft_group(15, "twins", "m2_must_refuse")]
    selected, normal, boundary = choose_training_groups({"targeted": [a, d], "random": [b, c]}, replay, (0.6, 0.2, 0.2), 5)
    assert selected["targeted"] == [a]
    assert set(g[0]["task_id"] for g in selected["random"]) == {b[0]["task_id"], c[0]["task_id"]}
    assert normal == replay[:1] and boundary == replay[1:]


def test_replay_planner_searches_equal_count_subsets_with_the_same_token_total():
    many = [sft_group(10, str(i)) for i in range(6)]
    one, control = sft_group(60, "6"), sft_group(60, "control")
    chosen, normal, boundary = choose_training_groups(
        {"targeted": [*many, one], "random": [control]}, [], (1.0, 0.0, 0.0), 0)
    assert chosen == {"targeted": [one], "random": [control]}
    assert normal == boundary == []


def test_replay_planner_skips_nominal_totals_with_the_same_reachable_targets(monkeypatch):
    closest = run_rsi_e2e.closest
    calls = 0
    def counted(values, target):
        nonlocal calls
        calls += 1
        assert calls <= 32
        return closest(values, target)
    monkeypatch.setattr(run_rsi_e2e, "closest", counted)
    fresh = {"targeted": [sft_group(100_000, "one")], "random": [sft_group(100_000, "two")]}
    replay = [sft_group(40_000, "normal"), sft_group(20_000, "twins", "m2_just_inside")
              + sft_group(20_000, "twins", "m2_must_refuse")]
    choose_training_groups(fresh, replay, (0.6, 0.2, 0.2), 0)


def test_masked_causal_lm_loss_selects_only_supervised_positions():
    class FakeArray:
        def __init__(self, data):
            self.data = data

        def __getitem__(self, item):
            if isinstance(item, tuple):
                if item[0] is Ellipsis:
                    return FakeArray([[row[:1][0]] for row in self.data])
                rows, cols = item[0], item[1]
                assert rows == slice(None) and (len(item) == 2 or item[2] == slice(None))
                return FakeArray([row[cols] for row in self.data])
            if isinstance(item, FakeArray):
                return FakeArray([v for row, mask_row in zip(self.data, item.data, strict=True)
                                  for v, keep in zip(row, mask_row, strict=True) if keep])
            raise TypeError(type(item))

        def ne(self, value):
            return FakeArray([[cell != value for cell in row] for row in self.data])

        def numel(self):
            return len(self.data)

        def float(self):
            self.data = [(float(v) if not isinstance(v, list) else v) for v in self.data]
            return self

        def sum(self):
            return FakeScalar(0.0)

    class FakeScalar:
        def __init__(self, value):
            self.value = float(value)

        def __mul__(self, other):
            return FakeScalar(self.value * float(other))

        def __truediv__(self, other):
            return FakeScalar(self.value / float(other))

    seen_hidden, calls = [], []

    def lm_head(masked_hidden):
        seen_hidden.append(masked_hidden.data)
        return FakeArray([[float(v) for v in row] for row in masked_hidden.data])

    def backbone(*, input_ids, attention_mask=None, use_cache=False):
        assert not use_cache and attention_mask == [[1, 1, 1, 1]]
        return SimpleNamespace(last_hidden_state=FakeArray([[[10, 11], [20, 21], [30, 31], [40, 41]]]))

    class FakeFunctional:
        def cross_entropy(self, logits, labels, *, reduction):
            calls.append((logits.data, labels.data, reduction))
            return FakeScalar(sum(labels.data))

    base = SimpleNamespace(model=backbone, get_output_embeddings=lambda: lm_head)
    peft_model = SimpleNamespace(get_base_model=lambda: base)
    inputs = {"input_ids": [[1, 2, 3, 4]], "attention_mask": [[1, 1, 1, 1]], "labels": [[-100, -100, 5, 8]]}
    wrapped_inputs = {**inputs, "labels": FakeArray(inputs["labels"])}
    mean_loss = train_qlora_3060.masked_causal_lm_loss(peft_model, wrapped_inputs, f_module=FakeFunctional())
    scaled_loss = train_qlora_3060.masked_causal_lm_loss(
        peft_model, wrapped_inputs, num_items_in_batch=4, f_module=FakeFunctional(),
    )
    assert seen_hidden == [[[20, 21], [30, 31]], [[20, 21], [30, 31]]]
    assert calls == [
        ([[20.0, 21.0], [30.0, 31.0]], [5, 8], "mean"),
        ([[20.0, 21.0], [30.0, 31.0]], [5, 8], "sum"),
    ]
    assert mean_loss.value == pytest.approx(13.0)
    assert scaled_loss.value == pytest.approx(13.0 / 4)
    empty = {**inputs, "labels": FakeArray([[-100, -100, -100, -100]])}
    assert train_qlora_3060.masked_causal_lm_loss(peft_model, empty, f_module=FakeFunctional()).value == 0.0
    qwen_cfg = SimpleNamespace(get_base_model=lambda: SimpleNamespace(
        model=backbone, get_output_embeddings=lambda: lm_head, config=SimpleNamespace(model_type="qwen2")))
    assert train_qlora_3060.masked_causal_lm_loss(qwen_cfg, wrapped_inputs, f_module=FakeFunctional()).value == pytest.approx(13.0)
    softcap = SimpleNamespace(get_base_model=lambda: SimpleNamespace(
        model=backbone, get_output_embeddings=lambda: lm_head, config=SimpleNamespace(model_type="qwen2", final_logit_softcapping=30.0)))
    assert train_qlora_3060.masked_causal_lm_loss(softcap, wrapped_inputs, f_module=FakeFunctional()) is None
    scaled_cfg = SimpleNamespace(get_base_model=lambda: SimpleNamespace(
        model=backbone, get_output_embeddings=lambda: lm_head, config=SimpleNamespace(model_type="qwen2", logit_scale=2.0)))
    assert train_qlora_3060.masked_causal_lm_loss(scaled_cfg, wrapped_inputs, f_module=FakeFunctional()) is None
    granite_cfg = SimpleNamespace(get_base_model=lambda: SimpleNamespace(
        model=backbone, get_output_embeddings=lambda: lm_head, config=SimpleNamespace(model_type="granite", logits_scaling=2.0)))
    assert train_qlora_3060.masked_causal_lm_loss(granite_cfg, wrapped_inputs, f_module=FakeFunctional()) is None
    unknown_cfg = SimpleNamespace(get_base_model=lambda: SimpleNamespace(
        model=backbone, get_output_embeddings=lambda: lm_head, config=SimpleNamespace(model_type="unknown_arch")))
    assert train_qlora_3060.masked_causal_lm_loss(unknown_cfg, wrapped_inputs, f_module=FakeFunctional()) is None
