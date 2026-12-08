"""External Hugging Face TRL GRPOTrainer (`dr_grpo` + `rollout_func` + `env_mask`) recipe on FoundryVerlAdapter."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from typing import Annotated, Any, cast

import typer

from foundry_v2.eval.checkpoint import compute_adapter_sha256
from foundry_v2.eval.rollout import parse_qwen_reply
from foundry_v2.publish.cli_util import cli_error, run_cli
from foundry_v2.publish.dataset import MAX_SEQUENCE, QWEN_MODEL, prepare_chat_messages
from foundry_v2.publish.guards import ensure_nofile_limit
from foundry_v2.publish.session import open_task_session_pool
from foundry_v2.publish.verl_adapter import FoundryVerlAdapter
from foundry_v2.task_spec.dataset import PublicTask
from integrations.trl.common import (
    assert_vram_budget,
    build_lora_only_optimizer,
    clear_special_token_grads,
    cuda_peak_vram_mb,
    freeze_special_tokens_and_ref,
    load_qlora_model_and_tokenizer,
    load_single_adapter_peft,
    save_trl_checkpoint_bundle,
    step0_parity_probe_ids,
    sync_and_verify_ref_adapter,
    unwrap_peft_model,
    verify_special_tokens_frozen,
    verify_step0_ref_parity,
)


def build_grpo_task_index(
    public_tasks: Sequence[PublicTask],
) -> tuple[list[dict[str, str]], dict[str, tuple[str, str]]]:
    """Build collision-checked bijective JSON prompt keys mapping 1-to-1 to `(domain_id, task_id)`."""
    rows: list[dict[str, str]] = []
    index: dict[str, tuple[str, str]] = {}
    for pub in public_tasks:
        key = json.dumps({"domain_id": pub.domain_id, "task_id": pub.task_id}, sort_keys=True)
        if key in index:
            raise ValueError(f"duplicate GRPO task key: {key}")
        index[key] = (pub.domain_id, pub.task_id)
        rows.append({"prompt": key})
    if not rows:
        raise ValueError("GRPO task index cannot be empty")
    return rows, index


def parse_verdict_reward(verdict: Mapping[str, Any]) -> float | None:
    """Map Foundry SessionVerdict to float or None (preserving C-07 abstain exclusion)."""
    if verdict.get("reward_valid") is not True or verdict.get("score") is None:
        return None
    return float(verdict["score"])


def aborted_rollout_placeholder(pad_token_id: int) -> tuple[list[int], list[float], list[int], None]:
    """Safe 1-token placeholder preventing IndexError when a Turn-1 rollout aborts with 0 tokens."""
    return [pad_token_id], [0.0], [0], None


def render_tool_suffix_ids(tokenizer: Any, tool_messages: Sequence[Mapping[str, Any]]) -> list[int]:
    """Encode incremental `<tool_response>...<|im_start|>assistant\\n` suffix anchored at `<|im_end|>`."""
    dummy: list[dict[str, Any]] = [
        {"role": "user", "content": "probe"},
        {"role": "assistant", "content": "ok"},
    ]
    before = cast(
        list[int],
        tokenizer.apply_chat_template(dummy, tools=None, tokenize=True, add_generation_prompt=False, return_dict=False),
    )
    eos = tokenizer.eos_token_id
    if eos is None or eos not in before:
        raise ValueError("chat template must emit tokenizer.eos_token_id at assistant turn end")
    eos_pos = len(before) - 1 - before[::-1].index(eos)
    anchor = before[: eos_pos + 1]
    after = cast(
        list[int],
        tokenizer.apply_chat_template(
            [*dummy, *tool_messages], tools=None, tokenize=True, add_generation_prompt=True, return_dict=False,
        ),
    )
    if after[: len(anchor)] != anchor or len(after) <= len(anchor):
        raise ValueError("chat template failed <|im_end|>-anchored tool response suffix check")
    return after[len(anchor) :]


def select_smoke_grpo_task(
    rows: Sequence[Mapping[str, str]],
    task_by_prompt: Mapping[str, tuple[str, str]],
    adapter: FoundryVerlAdapter,
    tokenizer: Any,
) -> list[dict[str, str]]:
    """Select the longest initial-prompt train task for worst-case 1-step GRPO VRAM smoke."""
    best_row: dict[str, str] | None = None
    best_len = -1
    for idx, row in enumerate(rows):
        dom, tid = task_by_prompt[row["prompt"]]
        inst_id = f"smoke-len-{idx}"
        try:
            _, info = adapter.create(inst_id, domain_id=dom, task_id=tid, expected_taskset_digest=adapter.pool.taskset_digest)
            ids = tokenizer.apply_chat_template(
                prepare_chat_messages(info.initial_messages), tools=info.chat_tools or None,
                tokenize=True, add_generation_prompt=True, return_dict=False,
            )
            if len(ids) > best_len:
                best_len = len(ids)
                best_row = dict(row)
        finally:
            adapter.release(inst_id)
    assert best_row is not None
    return [best_row]


def _generate_turn_tokens(
    unwrapped_model: Any,
    full_ids: list[int],
    *,
    max_new_tokens: int,
    temperature: float,
    top_p: float,
    eos_token_id: int,
    pad_token_id: int,
    torch: Any,
    f_mod: Any,
) -> tuple[list[int], list[float], bool]:
    inp = torch.tensor([full_ids], dtype=torch.long, device=unwrapped_model.device)
    attn = torch.ones_like(inp)
    with torch.no_grad():
        gen_out = unwrapped_model.generate(
            input_ids=inp,
            attention_mask=attn,
            do_sample=True,
            temperature=temperature,
            top_p=top_p,
            max_new_tokens=max_new_tokens,
            pad_token_id=pad_token_id,
            eos_token_id=eos_token_id,
            return_dict_in_generate=True,
            output_scores=True,
        )
    new_seq = gen_out.sequences[0, len(full_ids) :]
    new_ids = [int(t) for t in new_seq.tolist()]
    new_lps = [
        float(f_mod.log_softmax(score[0].float(), dim=-1)[tok_id].item())
        for score, tok_id in zip(gen_out.scores, new_ids, strict=True)
    ]
    del gen_out, inp, attn, new_seq
    ended_eos = bool(new_ids and new_ids[-1] == eos_token_id)
    return new_ids, new_lps, ended_eos


@contextmanager
def _rollout_inference_mode(unwrapped: Any, torch: Any) -> Any:
    was_training = unwrapped.training
    unwrapped.set_adapter("default")
    unwrapped.eval()
    unwrapped.config.use_cache = True
    if hasattr(unwrapped, "gradient_checkpointing_disable"):
        unwrapped.gradient_checkpointing_disable()
    try:
        yield
    finally:
        unwrapped.config.use_cache = False
        if hasattr(unwrapped, "gradient_checkpointing_enable"):
            unwrapped.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
        unwrapped.train(was_training)
        freeze_special_tokens_and_ref(unwrapped)
        if hasattr(torch, "cuda") and torch.cuda.is_available():
            torch.cuda.empty_cache()


def _run_episode_rollout(
    unwrapped: Any,
    tokenizer: Any,
    adapter: FoundryVerlAdapter,
    *,
    inst_id: str,
    domain_id: str,
    task_id: str,
    max_turns: int,
    max_tokens_per_turn: int,
    max_completion_len: int,
    max_seq_len: int,
    temperature: float,
    top_p: float,
    torch: Any,
    f_mod: Any,
) -> tuple[list[int], list[int], list[float], list[int], float | None]:
    _, info = adapter.create(
        inst_id, domain_id=domain_id, task_id=task_id, expected_taskset_digest=adapter.pool.taskset_digest,
    )
    try:
        prompt_ids = cast(list[int], tokenizer.apply_chat_template(
            prepare_chat_messages(info.initial_messages), tools=info.chat_tools or None,
            tokenize=True, add_generation_prompt=True, return_dict=False,
        ))
        if not info.ok:
            adapter.calc_reward(inst_id, aborted_reason=info.defect_code or "reset_defect", defect_owner=info.defect_owner or "environment")
            return prompt_ids[:max_seq_len], *aborted_rollout_placeholder(int(tokenizer.pad_token_id))
        if len(prompt_ids) >= max_seq_len:
            adapter.calc_reward(inst_id, aborted_reason="max_seq_len_exceeded", defect_owner="adapter")
            return prompt_ids[:max_seq_len], *aborted_rollout_placeholder(int(tokenizer.pad_token_id))

        full_ids, comp_ids, comp_lps, env_mask = list(prompt_ids), list[int](), list[float](), list[int]()
        reward: float | None = None
        for turn in range(1, max_turns + 1):
            budget = min(max_tokens_per_turn, max_completion_len - len(comp_ids), max_seq_len - len(full_ids))
            if budget < 1:
                verdict = adapter.calc_reward(inst_id, aborted_reason="max_seq_len_exceeded", defect_owner="adapter")
                reward = parse_verdict_reward(verdict)
                break
            new_ids, new_lps, ended_eos = _generate_turn_tokens(
                unwrapped, full_ids, max_new_tokens=budget, temperature=temperature, top_p=top_p,
                eos_token_id=int(tokenizer.eos_token_id), pad_token_id=int(tokenizer.pad_token_id),
                torch=torch, f_mod=f_mod,
            )
            if not new_ids:
                verdict = adapter.calc_reward(inst_id, aborted_reason="empty_generation", defect_owner="adapter")
                reward = parse_verdict_reward(verdict)
                break
            comp_ids.extend(new_ids)
            comp_lps.extend(new_lps)
            env_mask.extend([1] * len(new_ids))
            full_ids.extend(new_ids)
            reply = tokenizer.decode(new_ids, skip_special_tokens=True)
            decision = parse_qwen_reply(reply, turn=turn)
            if not decision.calls:
                verdict = adapter.calc_reward(inst_id, final_text=reply)
                reward = parse_verdict_reward(verdict)
                break
            step_res = adapter.execute_turn(inst_id, decision.calls, assistant_text=decision.assistant_text)
            if step_res.done:
                verdict = (
                    adapter.calc_reward(inst_id, aborted_reason=step_res.defect_code, defect_owner=step_res.defect_owner or "adapter")
                    if step_res.defect_code else adapter.calc_reward(inst_id, final_text=None)
                )
                reward = parse_verdict_reward(verdict)
                break
            suffix = render_tool_suffix_ids(tokenizer, step_res.tool_messages)
            if not ended_eos or len(comp_ids) + len(suffix) >= max_completion_len or len(full_ids) + len(suffix) >= max_seq_len:
                verdict = adapter.calc_reward(inst_id, aborted_reason="max_seq_len_exceeded", defect_owner="adapter")
                reward = parse_verdict_reward(verdict)
                break
            comp_ids.extend(suffix)
            comp_lps.extend([0.0] * len(suffix))
            env_mask.extend([0] * len(suffix))
            full_ids.extend(suffix)

        if not comp_ids:
            return prompt_ids, *aborted_rollout_placeholder(int(tokenizer.pad_token_id))
        return prompt_ids, comp_ids, comp_lps, env_mask, reward
    finally:
        adapter.release(inst_id)


def _make_frozen_token_grpo_trainer_cls() -> type[Any]:
    from trl import GRPOTrainer

    class FrozenTokenGRPOTrainer(GRPOTrainer):  # type: ignore[misc]
        def training_step(self, model: Any, inputs: Any, num_items_in_batch: Any = None) -> Any:
            freeze_special_tokens_and_ref(model)
            try:
                return super().training_step(model, inputs, num_items_in_batch=num_items_in_batch)
            finally:
                clear_special_token_grads(model)

    return FrozenTokenGRPOTrainer


def train_grpo_trl(
    taskset_dir: Path,
    bundle_paths: Sequence[Path],
    start_adapter: Path,
    out_dir: Path,
    *,
    base_model: str = QWEN_MODEL,
    seed: int = 0,
    max_turns: int = 8,
    max_tokens_per_turn: int = 512,
    max_completion_len: int = 1536,
    max_seq_len: int = MAX_SEQUENCE,
    num_generations: int = 4,
    max_steps: int = 8,
    learning_rate: float = 1e-5,
    beta: float = 0.04,
    temperature: float = 0.7,
    top_p: float = 0.95,
    vram_smoke_test: bool = False,
) -> dict[str, Any]:
    """Run TRL GRPOTrainer (`dr_grpo` + `rollout_func` + `env_mask`) over FoundryVerlAdapter."""
    ensure_nofile_limit()
    if max_steps < 1 or num_generations < 2:
        raise ValueError("max_steps must be >= 1 and num_generations >= 2")
    datasets_mod = import_module("datasets")
    f_mod = import_module("torch.nn.functional")
    from trl.trainer.grpo_config import GRPOConfig

    model, tokenizer, torch, peft, _bnb, bf16 = load_qlora_model_and_tokenizer(base_model, seed=seed)
    model = load_single_adapter_peft(model, start_adapter, peft_mod=peft)
    opt = build_lora_only_optimizer(model, learning_rate)
    resolved_steps = 1 if vram_smoke_test else max_steps
    counter = [0]

    with (
        open_task_session_pool(
            taskset_dir, bundle_paths, purpose="train", split="train", max_turns=max_turns,
            model_id=base_model, driver_id="trl-grpo", out_run_dir=out_dir / "rollout_run",
            adapter=str(start_adapter.resolve()), adapter_sha256=compute_adapter_sha256(start_adapter),
            do_sample=True, max_tokens=max_tokens_per_turn,
        ) as pool,
        FoundryVerlAdapter(pool) as adapter,
    ):
        task_rows, task_by_prompt = build_grpo_task_index(pool.public_tasks)
        active_rows = select_smoke_grpo_task(task_rows, task_by_prompt, adapter, tokenizer) if vram_smoke_test else task_rows

        def rollout_func(prompts: list[str], trainer: Any) -> dict[str, Any]:
            unwrapped = unwrap_peft_model(trainer)
            p_out, c_out, lp_out, em_out, rw_out = [], [], [], [], []
            with _rollout_inference_mode(unwrapped, torch):
                for key in prompts:
                    dom, tid = task_by_prompt[key]
                    counter[0] += 1
                    p_ids, c_ids, c_lps, e_mask, rew = _run_episode_rollout(
                        unwrapped, tokenizer, adapter,
                        inst_id=f"grpo-{counter[0]}-{dom}-{tid}", domain_id=dom, task_id=tid,
                        max_turns=max_turns, max_tokens_per_turn=max_tokens_per_turn,
                        max_completion_len=max_completion_len, max_seq_len=max_seq_len,
                        temperature=temperature, top_p=top_p, torch=torch, f_mod=f_mod,
                    )
                    p_out.append(p_ids)
                    c_out.append(c_ids)
                    lp_out.append(c_lps)
                    em_out.append(e_mask)
                    rw_out.append(rew)
            return {
                "prompt_ids": p_out, "completion_ids": c_out, "logprobs": lp_out,
                "env_mask": em_out, "foundry_rewards": rw_out,
            }

        def foundry_reward(**kwargs: Any) -> list[float | None]:
            return list(kwargs["foundry_rewards"])

        cfg = GRPOConfig(
            output_dir=str(out_dir / "_trl_work"),
            loss_type="dr_grpo",
            scale_rewards="none",
            beta=beta,
            temperature=temperature,
            top_p=top_p,
            mask_truncated_completions=True,
            num_generations=num_generations,
            generation_batch_size=num_generations,
            per_device_train_batch_size=1,
            gradient_accumulation_steps=num_generations,
            max_completion_length=max_completion_len,
            learning_rate=learning_rate,
            max_steps=resolved_steps,
            bf16=bf16,
            fp16=not bf16,
            gradient_checkpointing=True,
            gradient_checkpointing_kwargs={"use_reentrant": False},
            logging_steps=1,
            save_strategy="no",
            report_to="none",
            seed=seed,
        )
        trainer_cls = _make_frozen_token_grpo_trainer_cls()
        trainer = trainer_cls(
            model=model,
            reward_funcs=foundry_reward,
            args=cfg,
            train_dataset=datasets_mod.Dataset.from_list(active_rows),
            processing_class=tokenizer,
            rollout_func=rollout_func,
            optimizers=(opt, None),
        )
        sync_and_verify_ref_adapter(trainer, start_adapter)
        dom0, tid0 = task_by_prompt[active_rows[0]["prompt"]]
        _, probe_info = adapter.create(
            "probe-ref-0", domain_id=dom0, task_id=tid0, expected_taskset_digest=pool.taskset_digest,
        )
        try:
            raw_probe_ids = tokenizer.apply_chat_template(
                prepare_chat_messages(probe_info.initial_messages), tools=probe_info.chat_tools or None,
                tokenize=True, add_generation_prompt=True, return_dict=False,
            )
        finally:
            adapter.release("probe-ref-0")
        probe_ids = step0_parity_probe_ids(tokenizer, raw_probe_ids)
        parity_diff = verify_step0_ref_parity(
            trainer,
            torch.tensor([probe_ids], dtype=torch.long, device="cuda:0"),
            torch.ones((1, len(probe_ids)), dtype=torch.long, device="cuda:0"),
        )
        result = trainer.train()
        sealed = adapter.seal_run()

    alloc_mb, res_mb, gpu_name = cuda_peak_vram_mb(torch)
    assert_vram_budget(alloc_mb or 0.0, res_mb or 0.0)
    summary = {
        "train_loss": round(float(result.training_loss), 6),
        "global_step": int(trainer.state.global_step),
        "max_steps": resolved_steps,
        "episodes_rolled_out": counter[0],
        "rollout_run_digest": sealed.digest if sealed is not None else None,
        "step0_ref_max_diff": round(parity_diff, 8),
        "peak_vram_allocated_mb": alloc_mb,
        "peak_vram_reserved_mb": res_mb,
        "vram_smoke_test": vram_smoke_test,
    }
    if not vram_smoke_test:
        save_trl_checkpoint_bundle(
            trainer, out_dir, method="grpo", lora_mode="grpo", base_model=base_model,
            start_adapter=start_adapter, freeze_special_tokens=True,
            dataset_sha256=pool.taskset_digest, seed=seed,
            global_step=int(trainer.state.global_step), max_steps=resolved_steps,
            sample_count=math.ceil(counter[0] / num_generations), assistant_loss_tokens=None,
            peak_vram_allocated_mb=alloc_mb, peak_vram_reserved_mb=res_mb, gpu_name=gpu_name, metrics=summary,
        )
        verify_special_tokens_frozen(start_adapter, out_dir)
    return summary


def _cli_grpo_trl(
    taskset: Annotated[Path, typer.Option("--taskset")],
    bundle: Annotated[list[Path], typer.Option("--bundle")],
    start_adapter: Annotated[Path, typer.Option("--start-adapter")],
    out: Annotated[Path, typer.Option("--out")],
    base_model: Annotated[str, typer.Option("--base-model")] = QWEN_MODEL,
    seed: Annotated[int, typer.Option("--seed")] = 0,
    max_turns: Annotated[int, typer.Option("--max-turns")] = 8,
    max_tokens: Annotated[int, typer.Option("--max-tokens")] = 512,
    max_completion_len: Annotated[int, typer.Option("--max-completion-len")] = 1536,
    max_seq_len: Annotated[int, typer.Option("--max-seq-len")] = MAX_SEQUENCE,
    num_generations: Annotated[int, typer.Option("--num-generations")] = 4,
    max_steps: Annotated[int, typer.Option("--max-steps")] = 8,
    lr: Annotated[float, typer.Option("--lr")] = 1e-5,
    beta: Annotated[float, typer.Option("--beta")] = 0.04,
    temperature: Annotated[float, typer.Option("--temperature")] = 0.7,
    top_p: Annotated[float, typer.Option("--top-p")] = 0.95,
    vram_smoke_test: Annotated[bool, typer.Option("--vram-smoke-test")] = False,
) -> int:
    try:
        res = train_grpo_trl(
            taskset, bundle, start_adapter, out, base_model=base_model, seed=seed, max_turns=max_turns,
            max_tokens_per_turn=max_tokens, max_completion_len=max_completion_len, max_seq_len=max_seq_len,
            num_generations=num_generations, max_steps=max_steps, learning_rate=lr, beta=beta,
            temperature=temperature, top_p=top_p, vram_smoke_test=vram_smoke_test,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        cli_error(f"integrations.trl.grpo_trl: {exc}", code=1)
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(_cli_grpo_trl, argv, prog="python -m integrations.trl.grpo_trl", help_text=__doc__)


if __name__ == "__main__":
    raise SystemExit(main())
