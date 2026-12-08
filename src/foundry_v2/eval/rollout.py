"""Single Qwen tool-call parser, local rollout driver, lazy tokenizer loader, and RunBundle eval entry points."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator, Sequence
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Literal, cast

import typer

from foundry_v2 import snapshot
from foundry_v2.env_gen.clinic_adapter import (
    clinic_taskset_digest,
    default_clinic_bench_dir,
    load_clinic_env_package,
    load_clinic_suite,
)
from foundry_v2.env_gen.loader import LoadedEnvironment, load_env_package
from foundry_v2.episodes import EpisodeRecord, PolicySpec, TurnCall
from foundry_v2.eval.checkpoint import compute_adapter_sha256
from foundry_v2.openai_driver import OpenAIChatDriver
from foundry_v2.publish.cli_util import cli_error, run_cli
from foundry_v2.publish.dataset import QWEN_MODEL, prepare_chat_messages
from foundry_v2.publish.guards import Row, check_domains
from foundry_v2.run_bundle import RunBundleWriter, RunEnvironment, RunMeta, TrialSplit, sha256_file
from foundry_v2.runner import DriverCall, DriverDecision, PolicyDriver, chat_tools, run_episode, summarize_episodes
from foundry_v2.task_spec import LoadedTaskDataset, check_static, load_task_dataset
from foundry_v2.task_spec.blueprint import TaskBlueprint, compile_blueprint, effective_seed_path
from foundry_v2.task_spec.dataset import env_ref_from_loaded
from foundry_v2.task_spec.replay import effective_workspace_path, run_witness
from foundry_v2.types import JSONValue, ToolSpec, canonical_json_bytes, is_json_object

_TOOL_START = re.compile(r"<tool_call\s*>\s*")
_TOOL_END = re.compile(r"\s*</tool_call\s*>")
_DECODER = json.JSONDecoder()


def load_tokenizer(model_id: str, local_files_only: bool = False) -> Any:
    """Lazily load a fast Hugging Face tokenizer."""
    transformers = import_module("transformers")
    return transformers.AutoTokenizer.from_pretrained(model_id, use_fast=True, local_files_only=local_files_only)


def has_malformed_tool_tag(text: str | None) -> bool:
    """Return True when a final assistant reply leaks an unparsed <tool_call> tag."""
    return bool(text and _TOOL_START.search(text))


def parse_qwen_reply(text: str, *, turn: int, prompt_tokens: int = 0, completion_tokens: int = 0) -> DriverDecision:
    """Single canonical parser for Qwen `<tool_call>{...}</tool_call>` blocks."""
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
    return DriverDecision(
        tuple(calls),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        assistant_text="".join(content).strip() or None,
    )


class LocalQwenDriver(PolicyDriver):
    """Render Qwen prompts from public turns and decode one greedy reply per turn."""

    def __init__(
        self,
        tokenizer: Any,
        model: Any,
        *,
        model_id: str = QWEN_MODEL,
        max_turns: int = 12,
        max_tokens: int = 512,
    ) -> None:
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
            output = self._model.generate(
                **inputs, do_sample=False, max_new_tokens=self._max_tokens, return_dict_in_generate=False,
            )[0, prompt_tokens:]
        return self._tokenizer.decode(output, skip_special_tokens=True), prompt_tokens, int(output.shape[-1])

    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
        self._messages.extend(
            {"role": "tool", "tool_call_id": result.call_id, "content": canonical_json_bytes(result.observation).decode()}
            for result in prior_results
        )
        self._turn += 1
        text, prompt_tokens, completion_tokens = self._generate(self.render_prompt())
        decision = parse_qwen_reply(text, turn=self._turn, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
        if decision.calls:
            self._messages.append({
                "role": "assistant",
                "content": decision.assistant_text or "",
                "tool_calls": [
                    {"id": c.call_id, "type": "function", "function": {"name": c.tool_name, "arguments": c.raw_arguments}}
                    for c in decision.calls
                ],
            })
        return decision

    def close(self) -> None:
        pass


def generated_episodes(
    tasks: Sequence[TaskBlueprint],
    bundles: dict[str, LoadedEnvironment],
    driver: PolicyDriver,
    work_dir: Path,
) -> Iterator[EpisodeRecord]:
    """Execute a sequence of TaskBlueprints against their EnvPackages using a PolicyDriver."""
    for index, task in enumerate(tasks):
        bundle = bundles[task.domain_id]
        seed = effective_seed_path(task, bundle)
        if reason := check_static(task, bundle, seed):
            raise ValueError(f"task {task.task_id}: {reason}")
        final = work_dir / f"{index}.db"
        clock = cast(str | None, (task.reset_start or {}).get("clock_utc"))
        yield run_witness(
            compile_blueprint(task, bundle, effective_seed=seed),
            bundle,
            driver,
            seed,
            final,
            policy_doc=bundle.spec_pack.policy_text(clock),
            include_outcomes=bool(task.output_spec.expected_outcomes or task.output_spec.checks_summary),
        )


def load_local_qwen_driver(
    base_model: str,
    *,
    adapter: Path | None = None,
    max_turns: int = 12,
    max_tokens: int = 512,
) -> LocalQwenDriver:
    """Lazily load local Qwen (+ optional PEFT adapter) for greedy evaluation."""
    torch = import_module("torch")
    transformers = import_module("transformers")
    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.bfloat16 if device == "cuda" and torch.cuda.is_bf16_supported() else (
        torch.float16 if device == "cuda" else torch.float32
    )
    tokenizer = transformers.AutoTokenizer.from_pretrained(base_model, use_fast=True)
    try:
        model = transformers.AutoModelForCausalLM.from_pretrained(base_model, dtype=dtype).to(device)
    except TypeError as exc:
        if "unexpected keyword argument 'dtype'" not in str(exc):
            raise
        model = transformers.AutoModelForCausalLM.from_pretrained(base_model, torch_dtype=dtype).to(device)
    if adapter is not None:
        model = import_module("peft").PeftModel.from_pretrained(model, str(adapter))
    model.eval()
    return LocalQwenDriver(tokenizer, model, model_id=base_model, max_turns=max_turns, max_tokens=max_tokens)


def _clinic_episodes(loaded: LoadedEnvironment, bench_dir: Path, driver_factory: Callable[[], PolicyDriver],
                     work_dir: Path) -> Iterator[EpisodeRecord]:
    policy = loaded.spec_pack.policy_text()
    for index, task in enumerate(load_clinic_suite(bench_dir)):
        final = work_dir / f"{index}.db"
        yield run_episode(
            env=loaded.env_factory(final),
            write_tools=loaded.write_tools,
            task=task,
            driver=driver_factory(),
            seed_db=loaded.seed_db,
            final_db=final,
            primary_keys=loaded.primary_keys,
            policy_doc=policy,
        )


def _load_eval_tasks(taskset_dir: Path, bundle_paths: Sequence[Path],
                     split: str) -> tuple[LoadedTaskDataset, list[TaskBlueprint], dict[str, LoadedEnvironment]]:
    dataset = load_task_dataset(taskset_dir)
    if ("sealed_ood" in dataset.meta.splits) != (split == "sealed_ood"):
        raise ValueError(f"{taskset_dir}: sealed_ood TaskDataset mismatch with split={split!r}")
    bundles: dict[str, LoadedEnvironment] = {}
    for path in bundle_paths:
        bundle = load_env_package(path)
        domain = bundle.spec_pack.domain_id
        check_domains((domain,), (domain,))
        if (bundle.policy_role == "sealed_ood_eval") != (split == "sealed_ood"):
            raise ValueError(f"{domain}: policy_role={bundle.policy_role!r} disallowed for split={split!r}")
        if domain in bundles:
            raise ValueError(f"duplicate bundle for domain {domain}")
        bundles[domain] = bundle
    tasks = [bp for bp in dataset.blueprints if bp.split == split]
    if not tasks:
        raise ValueError(f"{taskset_dir} has no tasks in split {split}")
    check_domains((task.domain_id for task in tasks), bundles)
    for dom in {task.domain_id for task in tasks}:
        if env_ref_from_loaded(bundles[dom]) != dataset.meta.environments[dom]:
            raise ValueError(f"{dom}: mounted EnvPackage digests disagree with TaskDataset")
    return dataset, tasks, bundles


def eval_clinic_run(
    out_dir: Path,
    *,
    model_id: str,
    driver_factory: Callable[[], PolicyDriver],
    driver_id: str = "openai-chat",
    max_turns: int = 12,
    max_tokens: int = 512,
    bench_dir: Path | None = None,
) -> Row:
    """Evaluate any PolicyDriver on frozen clinic_ops and emit a sealed RunBundle."""
    target_bench = default_clinic_bench_dir() if bench_dir is None else bench_dir
    freeze_digest = clinic_taskset_digest(target_bench)
    records: list[EpisodeRecord] = []
    with TemporaryDirectory(prefix="foundry-clinic-eval-") as tmp:
        loaded = load_clinic_env_package(target_bench, seed_db=Path(tmp) / "seed.db")
        env_digest, seed_digest = loaded.verify_bundle(), sha256_file(loaded.seed_db)
        meta = RunMeta(
            run_kind="eval", model_id=model_id, driver_id=driver_id, max_turns=max_turns,
            split="sealed_ood", taskset_kind="clinic_ops_frozen", taskset_digest=freeze_digest,
            environments={loaded.spec_pack.domain_id: RunEnvironment(env_digest, seed_digest, "sealed_ood_eval")},
            max_tokens=max_tokens,
        )
        writer = RunBundleWriter(out_dir, meta)
        for rec in _clinic_episodes(loaded, target_bench, driver_factory, Path(tmp)):
            writer.append_episode(rec, split="sealed_ood", env_digest=env_digest, seed_digest=seed_digest)
            records.append(rec)
        writer.seal()
    summary = summarize_episodes(records)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return summary


def eval_local_run(
    out_dir: Path,
    *,
    driver: PolicyDriver,
    base_model: str,
    clinic: bool,
    tasks_dir: Path | None = None,
    bundles: Sequence[Path] = (),
    split: TrialSplit = "dev_holdout",
    adapter: Path | None = None,
    max_turns: int = 12,
    max_tokens: int = 512,
    bench_dir: Path | None = None,
) -> Row:
    """Evaluate a local Qwen driver on frozen clinic_ops or a TaskDataset, emitting a sealed RunBundle."""
    adapter_sha = compute_adapter_sha256(adapter)
    adapter_str = str(adapter.resolve()) if adapter is not None else None
    records: list[EpisodeRecord] = []
    with TemporaryDirectory(prefix="foundry-local-eval-") as temp:
        tmp = Path(temp)
        if clinic:
            bench = default_clinic_bench_dir() if bench_dir is None else bench_dir
            loaded = load_clinic_env_package(bench, seed_db=tmp / "clinic_seed.db")
            env_digest, seed_digest = loaded.verify_bundle(), sha256_file(loaded.seed_db)
            meta = RunMeta(
                "eval", base_model, "local-qwen", max_turns, "sealed_ood", "clinic_ops_frozen",
                clinic_taskset_digest(bench),
                {loaded.spec_pack.domain_id: RunEnvironment(env_digest, seed_digest, "sealed_ood_eval")},
                adapter=adapter_str, adapter_sha256=adapter_sha, do_sample=False, max_tokens=max_tokens,
            )
            writer = RunBundleWriter(out_dir, meta)
            for rec in _clinic_episodes(loaded, bench, lambda: driver, tmp):
                writer.append_episode(rec, split="sealed_ood", env_digest=env_digest, seed_digest=seed_digest)
                records.append(rec)
        else:
            if tasks_dir is None or not bundles:
                raise ValueError("TaskDataset evaluation requires --tasks and at least one --bundle")
            dataset, tasks, env_map = _load_eval_tasks(tasks_dir, bundles, split)
            active_domains = {bp.domain_id for bp in tasks}
            envs = {
                dom: RunEnvironment(ref.env_digest, ref.seed_digest, env_map[dom].policy_role, ref.workspace_digest)
                for dom, ref in dataset.meta.environments.items()
                if dom in active_domains
            }
            meta = RunMeta(
                "eval", base_model, "local-qwen", max_turns, split, "task_dataset",
                dataset.digest, envs, adapter=adapter_str, adapter_sha256=adapter_sha,
                do_sample=False, max_tokens=max_tokens,
            )
            writer = RunBundleWriter(out_dir, meta)
            for bp, rec in zip(tasks, generated_episodes(tasks, env_map, driver, tmp), strict=True):
                bundle = env_map[bp.domain_id]
                seed = effective_seed_path(bp, bundle)
                ws = effective_workspace_path(seed, bundle)
                writer.append_episode(
                    rec, split=split, env_digest=bundle.verify_bundle(), seed_digest=sha256_file(seed),
                    workspace_digest=snapshot.workspace_digest(ws) if ws else None,
                )
                records.append(rec)
        writer.seal()
    summary = summarize_episodes(records)
    summary["malformed_tool_tags"] = sum(1 for r in records if has_malformed_tool_tag(r.final_text))
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def _cli_eval_clinic(
    out: Annotated[Path, typer.Option("--out", "--output-dir")],
    model: Annotated[str, typer.Option("--model")] = QWEN_MODEL,
    base_url: Annotated[str | None, typer.Option("--base-url")] = None,
    api_key: Annotated[str | None, typer.Option("--api-key")] = None,
    max_turns: Annotated[int, typer.Option("--max-turns")] = 12,
    max_tokens: Annotated[int, typer.Option("--max-tokens")] = 512,
) -> int:
    resolved_url = os.getenv("OPENAI_BASE_URL", "http://127.0.0.1:8000/v1") if base_url is None else base_url
    resolved_key = os.getenv("OPENAI_API_KEY", "EMPTY") if api_key is None else api_key
    summary = eval_clinic_run(
        out,
        model_id=model,
        driver_factory=lambda: OpenAIChatDriver(
            model_id=model, base_url=resolved_url, api_key=resolved_key,
            max_turns=max_turns, max_tokens=max_tokens,
        ),
        max_turns=max_turns,
        max_tokens=max_tokens,
    )
    print(json.dumps(summary, indent=2))
    return 0


def main_eval_clinic(argv: Sequence[str] | None = None) -> int:
    return run_cli(_cli_eval_clinic, argv, prog="foundry eval clinic",
                   help_text="Evaluate OpenAI/vLLM endpoint on frozen clinic_ops.")


def _cli_eval_local(
    out: Annotated[Path, typer.Option("--out")],
    clinic: Annotated[bool, typer.Option("--clinic")] = False,
    tasks: Annotated[Path | None, typer.Option("--tasks")] = None,
    bundle: Annotated[list[Path] | None, typer.Option("--bundle")] = None,
    split: Annotated[Literal["train", "dev_holdout", "sealed_ood"], typer.Option("--split")] = "dev_holdout",
    base_model: Annotated[str, typer.Option("--base-model", "--model")] = QWEN_MODEL,
    adapter: Annotated[Path | None, typer.Option("--adapter")] = None,
    max_turns: Annotated[int, typer.Option("--max-turns")] = 12,
    max_tokens: Annotated[int, typer.Option("--max-tokens")] = 512,
) -> int:
    if bool(clinic) == bool(tasks):
        cli_error("supply exactly one of --clinic or --tasks", code=2)
    bundles = list(bundle or ())
    if clinic and bundles:
        cli_error("--bundle requires --tasks", code=2)
    if tasks and not bundles:
        cli_error("--tasks requires at least one --bundle", code=2)
    if min(max_turns, max_tokens) < 1:
        cli_error("--max-turns and --max-tokens must be positive", code=2)
    driver = load_local_qwen_driver(base_model, adapter=adapter, max_turns=max_turns, max_tokens=max_tokens)
    summary = eval_local_run(
        out, driver=driver, base_model=base_model, clinic=clinic, tasks_dir=tasks,
        bundles=bundles, split=split, adapter=adapter, max_turns=max_turns, max_tokens=max_tokens,
    )
    print(json.dumps(summary, indent=2))
    return 0


def main_eval_local(argv: Sequence[str] | None = None) -> int:
    return run_cli(_cli_eval_local, argv, prog="foundry eval local",
                   help_text="Evaluate local Qwen (+ adapter) on clinic_ops or TaskDataset.")
