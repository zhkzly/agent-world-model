"""External Hugging Face TRL DPOTrainer (sigmoid_norm + sft) recipe consuming Foundry DerivedDataset (train_dpo)."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from importlib import import_module
from pathlib import Path
from typing import Annotated, Any

import typer

from foundry_v2.publish.cli_util import cli_error, run_cli
from foundry_v2.publish.dataset import QWEN_MODEL
from foundry_v2.publish.dpo import encode_post_prefix_chat
from foundry_v2.publish.guards import Row, ensure_nofile_limit
from foundry_v2.publish.publish import iter_train_rows, resolve_train_jsonl
from foundry_v2.run_bundle import sha256_file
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
    verify_special_tokens_frozen,
    verify_step0_ref_parity,
)


def build_dpo_masked_example(row: Row, tokenizer: Any, max_seq_len: int) -> dict[str, list[int]]:
    """Tokenize one contrastive DPO pair with BPE prefix alignment and assistant-only completion masks."""
    tools = row.get("tools", [])
    prompt = row["prompt"]
    c_ids, c_lbl = encode_post_prefix_chat([*prompt, *row["chosen"]], tools, tokenizer, len(prompt))
    r_ids, r_lbl = encode_post_prefix_chat([*prompt, *row["rejected"]], tools, tokenizer, len(prompt))
    if max(len(c_ids), len(r_ids)) > max_seq_len:
        raise ValueError(f"DPO sequence length ({max(len(c_ids), len(r_ids))}) exceeds max_seq_len={max_seq_len}")
    c_first = next((i for i, v in enumerate(c_lbl) if v != -100), len(c_lbl))
    r_first = next((i for i, v in enumerate(r_lbl) if v != -100), len(r_lbl))
    common = next((i for i, (a, b) in enumerate(zip(c_ids, r_ids, strict=False)) if a != b), min(len(c_ids), len(r_ids)))
    prompt_len = min(c_first, r_first, common)
    if prompt_len <= 0 or c_ids[:prompt_len] != r_ids[:prompt_len]:
        raise ValueError("DPO pair failed BPE common prompt prefix invariant")
    if any(v != -100 for v in c_lbl[:prompt_len]) or any(v != -100 for v in r_lbl[:prompt_len]):
        raise ValueError("DPO prompt prefix cannot contain supervised tokens")
    c_mask = [1 if v != -100 else 0 for v in c_lbl[prompt_len:]]
    r_mask = [1 if v != -100 else 0 for v in r_lbl[prompt_len:]]
    if not sum(c_mask) or not sum(r_mask):
        raise ValueError("DPO pair must have >= 1 supervised assistant token in both chosen and rejected")
    return {
        "prompt_ids": c_ids[:prompt_len],
        "chosen_ids": c_ids[prompt_len:],
        "rejected_ids": r_ids[prompt_len:],
        "chosen_assistant_mask": c_mask,
        "rejected_assistant_mask": r_mask,
    }


def load_dpo_masked_examples(
    source: Path, tokenizer: Any, max_seq_len: int,
) -> tuple[list[dict[str, list[int]]], str]:
    """Load verified train_dpo rows and convert into pre-tokenized assistant-masked examples."""
    jsonl_path = resolve_train_jsonl(source, expected_format="dpo")
    rows = iter_train_rows(source, max_seq_len, expected_format="dpo")
    return [build_dpo_masked_example(r, tokenizer, max_seq_len) for r in rows], sha256_file(jsonl_path)


def select_smoke_dpo_rows(examples: Sequence[dict[str, list[int]]], grad_accum: int) -> list[dict[str, list[int]]]:
    """Pick the longest preference pair repeated grad_accum times for worst-case 1-step VRAM smoke."""
    if not examples or grad_accum < 1:
        raise ValueError("examples and positive grad_accum are required")
    longest = max(examples, key=lambda ex: len(ex["prompt_ids"]) + max(len(ex["chosen_ids"]), len(ex["rejected_ids"])))
    return [longest] * grad_accum


class AssistantOnlyPreferenceCollator:
    """Wrap TRL DataCollatorForPreference to mask intermediate tool/observation tokens out of DPO/SFT losses."""

    def __init__(self, base_collator: Any, *, torch_mod: Any = None) -> None:
        self._base = base_collator
        self._torch = torch_mod

    def __call__(self, examples: list[dict[str, Any]]) -> dict[str, Any]:
        torch = self._torch if self._torch is not None else import_module("torch")
        stripped = [
            {k: v for k, v in ex.items() if k not in ("chosen_assistant_mask", "rejected_assistant_mask")}
            for ex in examples
        ]
        batch = self._base(stripped)
        seq_len = int(batch["completion_mask"].shape[1])
        full_masks = [
            [0] * len(ex["prompt_ids"]) + list(ex["chosen_assistant_mask"]) for ex in examples
        ] + [
            [0] * len(ex["prompt_ids"]) + list(ex["rejected_assistant_mask"]) for ex in examples
        ]
        if any(len(m) > seq_len for m in full_masks):
            raise ValueError("preference batch was truncated after collator padding; assistant mask misaligned")
        padded = torch.tensor(
            [m + [0] * (seq_len - len(m)) for m in full_masks],
            dtype=batch["completion_mask"].dtype,
            device=batch["completion_mask"].device,
        )
        batch["completion_mask"] = batch["completion_mask"] * padded
        return dict(batch)


_PRETOKENIZED_DPO_COLS = frozenset({
    "prompt_ids", "chosen_ids", "rejected_ids", "chosen_assistant_mask", "rejected_assistant_mask",
})


def _make_pretokenized_dpo_trainer_cls() -> type[Any]:
    from trl import DPOTrainer

    class PreTokenizedDPOTrainer(DPOTrainer):  # type: ignore[misc]
        def _prepare_dataset(
            self, dataset: Any, processing_class: Any, args: Any, dataset_name: str,
        ) -> Any:
            cols = set(dataset.column_names)
            if not _PRETOKENIZED_DPO_COLS <= cols:
                raise ValueError(f"{dataset_name} dataset missing required pre-tokenized columns: {sorted(_PRETOKENIZED_DPO_COLS - cols)}")
            return dataset

        def training_step(self, model: Any, inputs: Any, num_items_in_batch: Any = None) -> Any:
            freeze_special_tokens_and_ref(model)
            try:
                return super().training_step(model, inputs, num_items_in_batch=num_items_in_batch)
            finally:
                clear_special_token_grads(model)

    return PreTokenizedDPOTrainer


def train_dpo_trl(
    dataset_path: Path,
    start_adapter: Path,
    out_dir: Path,
    *,
    base_model: str = QWEN_MODEL,
    seed: int = 0,
    max_seq_len: int = 4608,
    grad_accum: int = 8,
    epochs: float = 1.0,
    max_steps: int | None = None,
    learning_rate: float = 1e-5,
    beta: float = 0.1,
    sft_anchor_coef: float = 0.2,
    vram_smoke_test: bool = False,
) -> dict[str, Any]:
    """Run TRL DPOTrainer (`sigmoid_norm` + `sft`) enforcing C-05, C-06, and step-0 ref parity."""
    ensure_nofile_limit()
    datasets_mod = import_module("datasets")
    from trl.trainer.dpo_config import DPOConfig
    from trl.trainer.dpo_trainer import DataCollatorForPreference

    model, tokenizer, torch, peft, _bnb, bf16 = load_qlora_model_and_tokenizer(base_model, seed=seed)
    examples, data_sha = load_dpo_masked_examples(dataset_path, tokenizer, max_seq_len)
    model = load_single_adapter_peft(model, start_adapter, peft_mod=peft)

    active_rows = select_smoke_dpo_rows(examples, grad_accum) if vram_smoke_test else examples
    resolved_steps = 1 if vram_smoke_test else (
        max_steps if max_steps is not None else max(1, math.ceil((len(active_rows) * epochs) / grad_accum))
    )
    opt = build_lora_only_optimizer(model, learning_rate)
    cfg = DPOConfig(
        output_dir=str(out_dir / "_trl_work"),
        loss_type=["sigmoid_norm", "sft"],
        loss_weights=[1.0, sft_anchor_coef],
        beta=beta,
        max_length=max_seq_len,
        truncation_mode="keep_start",
        precompute_ref_log_probs=False,
        remove_unused_columns=False,
        per_device_train_batch_size=1,
        gradient_accumulation_steps=grad_accum,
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
    collator = AssistantOnlyPreferenceCollator(
        DataCollatorForPreference(pad_token_id=tokenizer.pad_token_id, max_length=max_seq_len, pad_to_multiple_of=None)
    )
    trainer_cls = _make_pretokenized_dpo_trainer_cls()
    trainer = trainer_cls(
        model=model,
        ref_model=None,
        args=cfg,
        data_collator=collator,
        train_dataset=datasets_mod.Dataset.from_list(active_rows),
        processing_class=tokenizer,
        optimizers=(opt, None),
    )
    sync_and_verify_ref_adapter(trainer, start_adapter)
    probe_ids = step0_parity_probe_ids(tokenizer, active_rows[0]["prompt_ids"] + active_rows[0]["chosen_ids"])
    parity_diff = verify_step0_ref_parity(
        trainer,
        torch.tensor([probe_ids], dtype=torch.long, device="cuda:0"),
        torch.ones((1, len(probe_ids)), dtype=torch.long, device="cuda:0"),
    )

    result = trainer.train()
    alloc_mb, res_mb, gpu_name = cuda_peak_vram_mb(torch)
    assert_vram_budget(alloc_mb or 0.0, res_mb or 0.0)

    summary = {
        "train_loss": round(float(result.training_loss), 6),
        "global_step": int(trainer.state.global_step),
        "max_steps": resolved_steps,
        "sample_count": len(active_rows),
        "step0_ref_max_diff": round(parity_diff, 8),
        "peak_vram_allocated_mb": alloc_mb,
        "peak_vram_reserved_mb": res_mb,
        "vram_smoke_test": vram_smoke_test,
    }
    if not vram_smoke_test:
        save_trl_checkpoint_bundle(
            trainer,
            out_dir,
            method="dpo",
            lora_mode="dpo",
            base_model=base_model,
            start_adapter=start_adapter,
            freeze_special_tokens=True,
            dataset_sha256=data_sha,
            seed=seed,
            global_step=int(trainer.state.global_step),
            max_steps=resolved_steps,
            sample_count=len(examples),
            assistant_loss_tokens=None,
            peak_vram_allocated_mb=alloc_mb,
            peak_vram_reserved_mb=res_mb,
            gpu_name=gpu_name,
            metrics=summary,
        )
        verify_special_tokens_frozen(start_adapter, out_dir)
    return summary


def _cli_dpo_trl(
    dataset: Annotated[Path, typer.Option("--dataset")],
    start_adapter: Annotated[Path, typer.Option("--start-adapter")],
    out: Annotated[Path, typer.Option("--out")],
    base_model: Annotated[str, typer.Option("--base-model")] = QWEN_MODEL,
    seed: Annotated[int, typer.Option("--seed")] = 0,
    max_seq_len: Annotated[int, typer.Option("--max-seq-len")] = 4608,
    grad_accum: Annotated[int, typer.Option("--grad-accum")] = 8,
    epochs: Annotated[float, typer.Option("--epochs")] = 1.0,
    max_steps: Annotated[int | None, typer.Option("--max-steps")] = None,
    lr: Annotated[float, typer.Option("--lr")] = 1e-5,
    beta: Annotated[float, typer.Option("--beta")] = 0.1,
    sft_anchor_coef: Annotated[float, typer.Option("--sft-anchor-coef")] = 0.2,
    vram_smoke_test: Annotated[bool, typer.Option("--vram-smoke-test")] = False,
) -> int:
    try:
        res = train_dpo_trl(
            dataset, start_adapter, out, base_model=base_model, seed=seed, max_seq_len=max_seq_len,
            grad_accum=grad_accum, epochs=epochs, max_steps=max_steps, learning_rate=lr,
            beta=beta, sft_anchor_coef=sft_anchor_coef, vram_smoke_test=vram_smoke_test,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        cli_error(f"integrations.trl.dpo_trl: {exc}", code=1)
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(_cli_dpo_trl, argv, prog="python -m integrations.trl.dpo_trl", help_text=__doc__)


if __name__ == "__main__":
    raise SystemExit(main())
