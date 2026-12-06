#!/usr/bin/env python3
"""Evaluate local Qwen with an optional LoRA adapter on frozen clinic_ops or a TaskDataset."""

# ruff: noqa: E402
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Iterator, Sequence
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

_REPO_ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(_REPO_ROOT))

from benchmarks.clinic_ops.suite import build_clinic_suite

from foundry_v2 import snapshot
from foundry_v2.env_gen.clinic_adapter import clinic_taskset_digest, load_clinic_env_package
from foundry_v2.env_gen.loader import LoadedEnvironment, file_sha256, load_env_package
from foundry_v2.episodes import EpisodeRecord, PolicySpec, TurnCall
from foundry_v2.rsi.dataset import QWEN_MODEL, prepare_chat_messages
from foundry_v2.rsi.diagnose import Row, check_domains
from foundry_v2.run_bundle import RunBundleWriter, RunEnvironment, RunMeta, TrialSplit
from foundry_v2.runner import DriverCall, DriverDecision, PolicyDriver, chat_tools, run_episode, summarize_episodes
from foundry_v2.task_spec import LoadedTaskDataset, check_static, load_task_dataset
from foundry_v2.task_spec.blueprint import TaskBlueprint, compile_blueprint, effective_seed_path
from foundry_v2.task_spec.replay import effective_workspace_path, run_witness
from foundry_v2.types import JSONValue, ToolSpec, canonical_json_bytes, is_json_object

_TOOL_START = re.compile(r"<tool_call\s*>\s*")
_TOOL_END = re.compile(r"\s*</tool_call\s*>")
_DECODER = json.JSONDecoder()


def parse_reply(text: str, *, turn: int, prompt_tokens: int = 0, completion_tokens: int = 0) -> DriverDecision:
    final = DriverDecision(final_text=text.strip(), prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    calls: list[DriverCall] = []
    content = []
    offset = 0
    while opening := _TOOL_START.search(text, offset):
        try:
            payload, end = _DECODER.raw_decode(text, opening.end())
        except json.JSONDecodeError:
            return final
        closing = _TOOL_END.match(text, end)
        if closing is None or not isinstance(payload, dict):
            return final
        name, arguments = payload.get("name"), payload.get("arguments")
        if not isinstance(name, str) or not name or not is_json_object(arguments):
            return final
        calls.append(DriverCall(f"call_{turn}_{len(calls) + 1}", name, json.dumps(arguments, ensure_ascii=False)))
        content.append(text[offset:opening.start()])
        offset = closing.end()
    if not calls:
        return final
    content.append(text[offset:])
    return DriverDecision(tuple(calls), prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                          assistant_text="".join(content).strip() or None)


class LocalQwenDriver(PolicyDriver):
    """Render Qwen prompts from public turns and decode one greedy reply per turn."""

    def __init__(self, tokenizer: Any, model: Any, *, model_id: str = QWEN_MODEL,
                 max_turns: int = 12, max_tokens: int = 512) -> None:
        self._tokenizer, self._model = tokenizer, model
        self._spec = PolicySpec(model_id, "local-qwen", "", max_turns)
        self._max_tokens = max_tokens
        self._messages: list[Row] = []
        self._tools: list[Row] = []
        self._turn = 0

    @property
    def policy_spec(self) -> PolicySpec:
        return self._spec

    def start(self, system_prompt: str, instruction: str, reset_obs: JSONValue, tools: tuple[ToolSpec, ...]) -> None:
        user_message = f"{instruction}\n\nInitial context: {canonical_json_bytes(reset_obs).decode()}"
        self._messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_message}]
        self._tools = chat_tools(tools)
        self._turn = 0

    def render_prompt(self) -> str:
        return cast(str, self._tokenizer.apply_chat_template(
            prepare_chat_messages(self._messages), tools=self._tools or None, tokenize=False, add_generation_prompt=True,
        ))

    def _generate(self, prompt: str) -> tuple[str, int, int]:
        torch = import_module("torch")
        inputs = self._tokenizer(prompt, add_special_tokens=False, return_tensors="pt").to(self._model.device)
        prompt_tokens = int(inputs.input_ids.shape[-1])
        with torch.inference_mode():
            output = self._model.generate(**inputs, do_sample=False, max_new_tokens=self._max_tokens,
                                          return_dict_in_generate=False)[0, prompt_tokens:]
        return self._tokenizer.decode(output, skip_special_tokens=True), prompt_tokens, int(output.shape[-1])

    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
        self._messages.extend({"role": "tool", "tool_call_id": result.call_id,
                               "content": canonical_json_bytes(result.observation).decode()} for result in prior_results)
        self._turn += 1
        text, prompt_tokens, completion_tokens = self._generate(self.render_prompt())
        decision = parse_reply(text, turn=self._turn, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
        if decision.calls:
            self._messages.append({
                "role": "assistant", "content": decision.assistant_text or "",
                "tool_calls": [{"id": call.call_id, "type": "function", "function": {
                    "name": call.tool_name, "arguments": call.raw_arguments,
                }} for call in decision.calls],
            })
        return decision

    def close(self) -> None:
        pass


def _clinic_episodes(loaded: LoadedEnvironment, driver: PolicyDriver, work_dir: Path) -> Iterator[EpisodeRecord]:
    policy = loaded.spec_pack.policy_text()
    for index, task in enumerate(build_clinic_suite()):
        final = work_dir / f"{index}.db"
        yield run_episode(env=loaded.env_factory(final), write_tools=loaded.write_tools, task=task, driver=driver,
                          seed_db=loaded.seed_db, final_db=final, primary_keys=loaded.primary_keys, policy_doc=policy)


def _load_tasks(taskset_dir: Path, bundle_paths: Sequence[Path],
                split: str) -> tuple[LoadedTaskDataset, list[TaskBlueprint], dict[str, LoadedEnvironment]]:
    dataset = load_task_dataset(taskset_dir)
    bundles: dict[str, LoadedEnvironment] = {}
    for path in bundle_paths:
        bundle = load_env_package(path)
        domain = bundle.spec_pack.domain_id
        check_domains((domain,), (domain,))
        if domain in bundles:
            raise ValueError(f"duplicate bundle for domain {domain}")
        bundles[domain] = bundle
    tasks = [bp for bp in dataset.blueprints if bp.split == split]
    if not tasks:
        raise ValueError(f"{taskset_dir} has no tasks in split {split}")
    check_domains((task.domain_id for task in tasks), bundles)
    return dataset, tasks, bundles


def _generated_episodes(tasks: Sequence[TaskBlueprint], bundles: dict[str, LoadedEnvironment],
                        driver: PolicyDriver, work_dir: Path) -> Iterator[EpisodeRecord]:
    for index, task in enumerate(tasks):
        bundle = bundles[task.domain_id]
        seed = effective_seed_path(task, bundle)
        if reason := check_static(task, bundle, seed):
            raise ValueError(f"task {task.task_id}: {reason}")
        final = work_dir / f"{index}.db"
        clock = cast(str | None, (task.reset_start or {}).get("clock_utc"))
        yield run_witness(
            compile_blueprint(task, bundle, effective_seed=seed), bundle, driver, seed, final,
            policy_doc=bundle.spec_pack.policy_text(clock),
            include_outcomes=bool(task.output_spec.expected_outcomes or task.output_spec.checks_summary),
        )


def _load_driver(args: argparse.Namespace) -> LocalQwenDriver:
    torch = import_module("torch")
    transformers = import_module("transformers")
    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.bfloat16 if device == "cuda" and torch.cuda.is_bf16_supported() else (
        torch.float16 if device == "cuda" else torch.float32)
    tokenizer = transformers.AutoTokenizer.from_pretrained(args.base_model, use_fast=True)
    try:
        model = transformers.AutoModelForCausalLM.from_pretrained(args.base_model, dtype=dtype).to(device)
    except TypeError as exc:
        if "unexpected keyword argument 'dtype'" not in str(exc):
            raise
        model = transformers.AutoModelForCausalLM.from_pretrained(args.base_model, torch_dtype=dtype).to(device)
    if args.adapter is not None:
        model = import_module("peft").PeftModel.from_pretrained(model, str(args.adapter))
    model.eval()
    return LocalQwenDriver(tokenizer, model, model_id=args.base_model, max_turns=args.max_turns, max_tokens=args.max_tokens)


def _adapter_digest(adapter: Path | None) -> str | None:
    if adapter is None:
        return None
    weights = adapter / "adapter_model.safetensors"
    if not weights.is_file():
        weights = adapter / "adapter_model.bin"
    with weights.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--clinic", action="store_true", help="Evaluate the frozen clinic_ops suite.")
    mode.add_argument("--tasks", type=Path, help="Evaluate tasks from a canonical TaskDataset directory.")
    parser.add_argument("--bundle", type=Path, action="append", default=[], help="EnvPackage for a task domain.")
    parser.add_argument("--split", choices=("train", "dev_holdout"), help="TaskDataset split. Defaults to dev_holdout.")
    parser.add_argument("--base-model", "--model", default=QWEN_MODEL)
    parser.add_argument("--adapter", type=Path, help="PEFT adapter directory.")
    parser.add_argument("--max-turns", type=int, default=12)
    parser.add_argument("--max-tokens", type=int, default=512)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.clinic and (args.bundle or args.split):
        parser.error("--bundle and --split require --tasks")
    if args.tasks and not args.bundle:
        parser.error("--tasks requires at least one --bundle")
    if min(args.max_turns, args.max_tokens) < 1:
        parser.error("--max-turns and --max-tokens must be positive")

    adapter_sha = _adapter_digest(args.adapter)
    adapter_str = str(args.adapter.resolve()) if args.adapter is not None else None
    driver = _load_driver(args)
    records: list[EpisodeRecord] = []
    with TemporaryDirectory(prefix="foundry-local-qwen-") as temp:
        tmp = Path(temp)
        if args.clinic:
            bench = _REPO_ROOT / "benchmarks" / "clinic_ops"
            loaded = load_clinic_env_package(bench, seed_db=tmp / "clinic_seed.db")
            env_digest, seed_digest = loaded.verify_bundle(), file_sha256(loaded.seed_db)
            meta = RunMeta("eval", args.base_model, "local-qwen", args.max_turns, "sealed_ood", "clinic_ops_frozen",
                           clinic_taskset_digest(bench),
                           {loaded.spec_pack.domain_id: RunEnvironment(env_digest, seed_digest, "sealed_ood_eval")},
                           adapter=adapter_str, adapter_sha256=adapter_sha, do_sample=False, max_tokens=args.max_tokens)
            writer = RunBundleWriter(args.out, meta)
            for rec in _clinic_episodes(loaded, driver, tmp):
                writer.append_episode(rec, split="sealed_ood", env_digest=env_digest, seed_digest=seed_digest)
                records.append(rec)
        else:
            split: TrialSplit = cast(TrialSplit, args.split or "dev_holdout")
            dataset, tasks, bundles = _load_tasks(args.tasks, args.bundle, split)
            envs = {
                dom: RunEnvironment(ref.env_digest, ref.seed_digest, bundles[dom].policy_role, ref.workspace_digest)
                for dom, ref in dataset.meta.environments.items()
            }
            meta = RunMeta("eval", args.base_model, "local-qwen", args.max_turns, split, "task_dataset",
                           dataset.digest, envs, adapter=adapter_str, adapter_sha256=adapter_sha,
                           do_sample=False, max_tokens=args.max_tokens)
            writer = RunBundleWriter(args.out, meta)
            for bp, rec in zip(tasks, _generated_episodes(tasks, bundles, driver, tmp), strict=True):
                bundle = bundles[bp.domain_id]
                seed = effective_seed_path(bp, bundle)
                ws = effective_workspace_path(seed, bundle)
                writer.append_episode(rec, split=split, env_digest=bundle.verify_bundle(),
                                      seed_digest=file_sha256(seed),
                                      workspace_digest=snapshot.workspace_digest(ws) if ws else None)
                records.append(rec)
        writer.seal()

    summary = summarize_episodes(records)
    summary["malformed_tool_tags"] = sum(1 for r in records if r.final_text and _TOOL_START.search(r.final_text))
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
