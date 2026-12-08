"""Publish (SFT/DPO/split guards), Qwen rollout/prompt parity, and eval metrics contracts."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from integrations.trl.sft_trl import build_sft_encoded_rows

from foundry_v2.eval import rollout
from foundry_v2.eval.metrics import compare_arms, mcnemar_exact_pvalue, paired_bootstrap_ci
from foundry_v2.openai_driver import OpenAIChatDriver
from foundry_v2.publish.dataset import (
    QWEN_MODEL,
    encode_chat,
    episode_to_chat_messages,
    export_verified_sft,
)
from foundry_v2.publish.dpo import build_contrastive_dpo_pairs
from foundry_v2.runner import chat_tools
from foundry_v2.task_spec import screen_task
from test_task_blueprint_and_mutations import answer
from test_task_synthesis_pipeline import LibraryTeacher, library_bundle, library_plans, library_tasks, renewal


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


DOMAIN = "library_ops"


def witnessed(bundle, plans, *, split="train", factory=LibraryTeacher):
    tasks, episodes = [], []
    for plan in plans:
        for task in library_tasks(bundle, plan):
            task = replace(task, split=split)
            report = screen_task(task, bundle, factory)
            assert report.episode is not None, report
            tasks.append(task)
            episodes.append(report.episode)
    return tasks, episodes


def with_status(episode, disposition, axes=None):
    result = {"verified_failure": 0.0, "verified_success": 1.0, "abstain": None}[disposition]
    return {
        **episode,
        "disposition": disposition,
        "reward": result,
        "axes": episode["axes"] | (axes or {}) if disposition != "abstain" else None,
    }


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
        return SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=4, completion_tokens=3),
            choices=[SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=calls))],
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=completion)), close=lambda: None)
    monkeypatch.setattr("foundry_v2.openai_driver.OpenAI", lambda **_: client)
    driver = OpenAIChatDriver(model_id="offline", base_url="http://localhost", api_key="fake", max_turns=max_turns)
    _, episodes = witnessed(bundle, [renewal(2, lookup=True)], factory=lambda: driver)
    (episode,) = episodes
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


def test_sft_filters_oversize_twins(tmp_path):
    bundle = library_bundle(tmp_path / "lib")
    tasks, episodes = witnessed(bundle, [renewal(1), renewal(2, lookup=True), *library_plans()[2:4]])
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


class CharTokenizer:
    """Qwen-style role boundaries, atomic EOS, and special tool-tag IDs for CPU mask checks."""

    eos_token_id = 0x110000
    unk_token_id = 0
    _SPECIAL = {"<tool_call>": 0x110001, "</tool_call>": 0x110002}

    def convert_tokens_to_ids(self, token: str) -> int:
        return self._SPECIAL.get(token, self.unk_token_id)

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
    messages = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "USER"},
        {
            "role": "assistant",
            "content": "THINK",
            "tool_calls": [
                {"id": "c", "type": "function", "function": {"name": "apply", "arguments": '{"flag":"ARG"}'}},
            ],
        },
        {"role": "tool", "content": "OBSERVATION", "tool_call_id": "c"},
        {"role": "assistant", "content": "FINAL"},
    ]
    ids, labels = encode_chat(messages, [{"description": "TOOLS"}], CharTokenizer())
    supervised = "".join(chr(label) for label in labels if label not in (-100, CharTokenizer.eos_token_id))
    assert "THINK" in supervised and "ARG" in supervised and supervised.count("FINAL") == 1
    assert labels.count(CharTokenizer.eos_token_id) == 2
    assert all(text not in supervised for text in ("SYSTEM", "USER", "OBSERVATION", "TOOLS", "<|im_start|>"))
    path = tmp_path / "train.jsonl"
    path.write_text(json.dumps({
        "domain_id": DOMAIN,
        "split": "train",
        "messages": messages,
        "tools": [{"description": "TOOLS"}],
    }) + "\n", encoding="utf-8")
    encoded, sup_count, _ = build_sft_encoded_rows(path, CharTokenizer(), max_seq_len=8192)
    assert encoded == [{"input_ids": ids, "labels": labels}]
    assert sup_count == sum(lbl != -100 for lbl in labels)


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
    starts = [i for i in range(len(ids) - 2) if roles[i : i + 2] == ["<|im_start|>", "assistant"]]
    assert len(starts) == 3
    for start in starts:
        end = ids.index(tokenizer.eos_token_id, start)
        assert roles[start + 2] == "ĊĊ"
        expected[start + 2 : end + 1] = ids[start + 2 : end + 1]
        assert labels[end] == tokenizer.eos_token_id
    assert labels == expected


@pytest.mark.parametrize("tokenizer_kind", ["char", "cached-qwen"])
def test_local_qwen_prompt_matches_sft_on_turns_one_and_two(tmp_path, monkeypatch, request, tokenizer_kind):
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
        (call,) = message["tool_calls"]
        function = call["function"]
        payload = json.dumps(function | {"arguments": json.loads(function["arguments"])}, ensure_ascii=False)
        responses.append(f'{message["content"]}\n<tool_call>\n{payload}\n</tool_call>')
    replies = iter([*responses, witness.final_text])

    def generate(prompt):
        ids = tokenizer.encode(prompt, add_special_tokens=False)
        prompts.append(ids)
        return next(replies), len(ids), 12

    driver = rollout.LocalQwenDriver(tokenizer, None)
    monkeypatch.setattr(driver, "_generate", generate)
    _, (episode,) = witnessed(bundle, [recipe], factory=lambda: driver)
    assert episode.reward == 1.0
    assert len(prompts) == 3
    for prompt, assistant_index in zip(prompts[:2], (2, 4), strict=True):
        prefix, _ = encode_chat(messages[:assistant_index], tools, tokenizer)
        ids, labels = encode_chat(messages[: assistant_index + 1], tools, tokenizer)
        assistant_start = next(i for i in range(len(prefix), len(ids)) if labels[i] != -100)
        assert prompt == ids[:assistant_start]
    assert prompts[0] and len(prompts[1]) > len(prompts[0])


def test_local_qwen_parses_tool_blocks_with_whitespace_and_preamble():
    text = (
        "  Check both records.\n\n<tool_call>\n"
        '  {"name": "lookup", "arguments": {"note": "literal </tool_call>"}} \n</tool_call>\n'
        '<tool_call > { "name": "lookup", "arguments": {"ids": [1, 2]} } </tool_call > '
    )
    decision = rollout.parse_qwen_reply(text, turn=2, prompt_tokens=40, completion_tokens=20)
    assert decision.assistant_text == "Check both records." and decision.final_text is None
    assert len({call.call_id for call in decision.calls}) == 2
    assert [call.tool_name for call in decision.calls] == ["lookup", "lookup"]
    assert [json.loads(call.raw_arguments) for call in decision.calls] == [
        {"note": "literal </tool_call>"}, {"ids": [1, 2]},
    ]
    assert (decision.prompt_tokens, decision.completion_tokens) == (40, 20)
    final = '{"status": "completed"}'
    assert rollout.parse_qwen_reply(f" {final}\n", turn=3).final_text == final
    incomplete = text + "<tool_call>{"
    assert not rollout.parse_qwen_reply(incomplete, turn=3).calls


@pytest.mark.parametrize(("domain", "split", "message"), [
    ("clinic_ops", "dev_holdout", "sealed OOD"),
    ("clinic_ops", "train", "sealed OOD"),
    (DOMAIN, "dev_holdout", "split='train'"),
])
def test_trainer_loader_rejects_out_of_distribution_and_non_train_rows(tmp_path, domain, split, message):
    path = tmp_path / "train.jsonl"
    path.write_text(json.dumps({
        "domain_id": domain,
        "split": split,
        "messages": [{"role": "assistant", "content": "done"}],
    }) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        build_sft_encoded_rows(path, CharTokenizer(), max_seq_len=4096)


def test_contrastive_dpo_excludes_unreliable_negatives(tmp_path):
    bundle = library_bundle(tmp_path / "lib")
    tasks, episodes = witnessed(bundle, [renewal(1)])
    chosen = episodes[0].to_public_view()
    negative = {**with_status(chosen, "verified_failure"), "final_text": "The action did not complete."}
    invalid = [
        negative | {"tool_parse_errors": 1},
        negative | {"reset_observation": {"clock_utc": "different"}},
        negative | {"fault_rules": [{"mode": "pre_commit_drop"}]},
        with_status(negative, "abstain"),
    ]
    path = tmp_path / "pairs.jsonl"
    pairs, stats = build_contrastive_dpo_pairs(
        [chosen], [*invalid, negative], tasks, out_path=path, allowed_domains=(DOMAIN,), token_counter=CharTokenizer(),
    )
    assert len(pairs) == 1 and stats["pairs_count"] == 1
    (pair,) = read_jsonl(path)
    assert pair["task_id"] == tasks[0].task_id
    assert pair["prompt"] + pair["chosen"] == episode_to_chat_messages(chosen)
    assert pair["rejected"][-1]["content"] == negative["final_text"]


def test_dpo_checks_both_episodes_against_authoritative_reset(tmp_path):
    bundle = library_bundle(tmp_path / "lib")
    tasks, episodes = witnessed(bundle, [library_plans()[2]])
    task, chosen = asdict(tasks[0]), episodes[0].to_public_view()
    task["reset_observation"] = chosen["reset_observation"]
    chosen.update(reset_start=task["reset_start"], fault_rules=json.loads(json.dumps(task["fault_rules"])))
    negative = {**with_status(chosen, "verified_failure"), "final_text": "Different failure outcome."}
    path = tmp_path / "pairs.jsonl"
    pairs, stats = build_contrastive_dpo_pairs(
        [chosen], [negative], [task], out_path=path, allowed_domains=(DOMAIN,), token_counter=None,
    )
    assert len(pairs) == 1 and stats["pairs_count"] == 1
    for field, bad in (("reset_start", {}), ("fault_rules", []), ("reset_observation", {"clock_utc": "other"})):
        for success, failure in (
            (chosen | {field: bad}, negative),
            (chosen, negative | {field: bad}),
            (chosen | {field: bad}, negative | {field: bad}),
        ):
            bad_pairs, _ = build_contrastive_dpo_pairs(
                [success], [failure], [task], out_path=path, allowed_domains=(DOMAIN,), token_counter=None,
            )
            assert bad_pairs == []
    with pytest.raises(ValueError, match="train"):
        build_contrastive_dpo_pairs(
            [chosen], [negative | {"split": "dev_holdout"}], [task],
            out_path=path, allowed_domains=(DOMAIN,), token_counter=None,
        )


def test_pair_metrics_clustering_and_mcnemar_bootstrap():
    def episodes(rewards):
        return [
            {
                "task_id": f"t{i}",
                "reward": reward,
                "disposition": (
                    "abstain" if reward is None else "verified_success" if reward == 1 else "verified_failure"
                ),
            }
            for i, reward in enumerate(rewards)
        ]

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
