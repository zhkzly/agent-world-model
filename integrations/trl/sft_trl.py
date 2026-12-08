"""External Hugging Face TRL SFTTrainer recipe consuming Foundry DerivedDataset (train_sft)."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from importlib import import_module
from pathlib import Path
from typing import Annotated, Any, Literal

import typer

from foundry_v2.eval.checkpoint import LoraMode
from foundry_v2.publish.cli_util import cli_error, run_cli
from foundry_v2.publish.dataset import MAX_SEQUENCE, QWEN_MODEL, encode_chat
from foundry_v2.publish.guards import ensure_nofile_limit
from foundry_v2.publish.publish import iter_train_rows, resolve_train_jsonl
from foundry_v2.run_bundle import sha256_file
from integrations.trl.common import (
    assert_vram_budget,
    build_fresh_sft_lora_config,
    build_sft_optimizer,
    cuda_peak_vram_mb,
    ensure_fused_lm_head_compatible,
    load_qlora_model_and_tokenizer,
    load_single_adapter_peft,
    save_trl_checkpoint_bundle,
)


def build_sft_encoded_rows(source: Path, tokenizer: Any, max_seq_len: int) -> tuple[list[dict[str, list[int]]], int, str]:
    """Load verified SFT train rows and tokenize with strict zero-truncation and assistant-only labels."""
    jsonl_path = resolve_train_jsonl(source, expected_format="sft")
    rows = iter_train_rows(source, max_seq_len, expected_format="sft")
    encoded: list[dict[str, list[int]]] = []
    loss_tokens = 0
    for idx, row in enumerate(rows, 1):
        ids, labels = encode_chat(row["messages"], row.get("tools", []), tokenizer)
        if not 0 < len(ids) <= max_seq_len:
            raise ValueError(f"{jsonl_path}:{idx}: sequence length {len(ids)} exceeds max_seq_len={max_seq_len}")
        if (sup := sum(lbl != -100 for lbl in labels)) == 0:
            raise ValueError(f"{jsonl_path}:{idx}: zero supervised assistant tokens after encode_chat")
        encoded.append({"input_ids": ids, "labels": labels})
        loss_tokens += sup
    return encoded, loss_tokens, sha256_file(jsonl_path)


def select_smoke_sft_rows(rows: Sequence[dict[str, list[int]]], grad_accum: int) -> list[dict[str, list[int]]]:
    """Pick the longest SFT sequence repeated grad_accum times for worst-case 1-step VRAM smoke."""
    if not rows or grad_accum < 1:
        raise ValueError("rows and positive grad_accum are required")
    longest = max(rows, key=lambda r: len(r["input_ids"]))
    return [longest] * grad_accum


def train_sft_trl(
    dataset_path: Path,
    out_dir: Path,
    *,
    base_model: str = QWEN_MODEL,
    lora_mode: LoraMode = "fresh_sft",
    start_adapter: Path | None = None,
    seed: int = 0,
    max_seq_len: int = MAX_SEQUENCE,
    grad_accum: int = 8,
    epochs: float = 5.0,
    max_steps: int | None = None,
    learning_rate: float = 2e-4,
    token_lr: float | None = 5e-3,
    vram_smoke_test: bool = False,
) -> dict[str, Any]:
    """Run TRL SFTTrainer QLoRA on Foundry train_sft data enforcing C-05 and C-06."""
    ensure_nofile_limit()
    if lora_mode == "fresh_sft" and start_adapter is not None:
        raise ValueError("fresh_sft cannot receive --start-adapter")
    if lora_mode == "continue_sft" and start_adapter is None:
        raise ValueError("continue_sft requires --start-adapter")
    if lora_mode not in ("fresh_sft", "continue_sft"):
        raise ValueError(f"invalid SFT lora_mode: {lora_mode!r}")

    datasets_mod = import_module("datasets")
    trl = import_module("trl")
    model, tokenizer, torch, peft, _bnb, bf16 = load_qlora_model_and_tokenizer(base_model, seed=seed)
    encoded, total_loss_tokens, data_sha = build_sft_encoded_rows(dataset_path, tokenizer, max_seq_len)

    if lora_mode == "fresh_sft":
        model = peft.get_peft_model(model, build_fresh_sft_lora_config(tokenizer, peft_mod=peft))
    else:
        assert start_adapter is not None
        model = load_single_adapter_peft(model, start_adapter, peft_mod=peft)
    ensure_fused_lm_head_compatible(model)

    active_rows = select_smoke_sft_rows(encoded, grad_accum) if vram_smoke_test else encoded
    resolved_steps = 1 if vram_smoke_test else (
        max_steps if max_steps is not None else max(1, math.ceil((len(active_rows) * epochs) / grad_accum))
    )
    opt = build_sft_optimizer(model, lora_mode, learning_rate, token_lr)
    freeze_tokens = lora_mode == "continue_sft" and token_lr is not None and token_lr <= 0.0

    cfg = trl.SFTConfig(
        output_dir=str(out_dir / "_trl_work"),
        max_length=max_seq_len,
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
        dataset_kwargs={"skip_prepare_dataset": True},
    )
    trainer = trl.SFTTrainer(
        model=model,
        args=cfg,
        train_dataset=datasets_mod.Dataset.from_list(active_rows),
        processing_class=tokenizer,
        optimizers=(opt, None),
    )
    result = trainer.train()
    alloc_mb, res_mb, gpu_name = cuda_peak_vram_mb(torch)
    assert_vram_budget(alloc_mb or 0.0, res_mb or 0.0)

    summary = {
        "train_loss": round(float(result.training_loss), 6),
        "global_step": int(trainer.state.global_step),
        "max_steps": resolved_steps,
        "sample_count": len(active_rows),
        "assistant_loss_tokens": sum(sum(x != -100 for x in r["labels"]) for r in active_rows),
        "peak_vram_allocated_mb": alloc_mb,
        "peak_vram_reserved_mb": res_mb,
        "vram_smoke_test": vram_smoke_test,
    }
    if not vram_smoke_test:
        save_trl_checkpoint_bundle(
            trainer,
            out_dir,
            method="sft",
            lora_mode=lora_mode,
            base_model=base_model,
            start_adapter=start_adapter,
            freeze_special_tokens=freeze_tokens,
            dataset_sha256=data_sha,
            seed=seed,
            global_step=int(trainer.state.global_step),
            max_steps=resolved_steps,
            sample_count=len(encoded),
            assistant_loss_tokens=total_loss_tokens,
            peak_vram_allocated_mb=alloc_mb,
            peak_vram_reserved_mb=res_mb,
            gpu_name=gpu_name,
            metrics=summary,
        )
    return summary


def _cli_sft_trl(
    dataset: Annotated[Path, typer.Option("--dataset")],
    out: Annotated[Path, typer.Option("--out")],
    base_model: Annotated[str, typer.Option("--base-model")] = QWEN_MODEL,
    lora_mode: Annotated[Literal["fresh_sft", "continue_sft"], typer.Option("--lora-mode")] = "fresh_sft",
    start_adapter: Annotated[Path | None, typer.Option("--start-adapter")] = None,
    seed: Annotated[int, typer.Option("--seed")] = 0,
    max_seq_len: Annotated[int, typer.Option("--max-seq-len")] = MAX_SEQUENCE,
    grad_accum: Annotated[int, typer.Option("--grad-accum")] = 8,
    epochs: Annotated[float, typer.Option("--epochs")] = 5.0,
    max_steps: Annotated[int | None, typer.Option("--max-steps")] = None,
    lr: Annotated[float, typer.Option("--lr")] = 2e-4,
    token_lr: Annotated[float | None, typer.Option("--token-lr")] = 5e-3,
    vram_smoke_test: Annotated[bool, typer.Option("--vram-smoke-test")] = False,
) -> int:
    try:
        res = train_sft_trl(
            dataset, out, base_model=base_model, lora_mode=lora_mode, start_adapter=start_adapter,
            seed=seed, max_seq_len=max_seq_len, grad_accum=grad_accum, epochs=epochs,
            max_steps=max_steps, learning_rate=lr, token_lr=token_lr, vram_smoke_test=vram_smoke_test,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        cli_error(f"integrations.trl.sft_trl: {exc}", code=1)
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(_cli_sft_trl, argv, prog="python -m integrations.trl.sft_trl", help_text=__doc__)


if __name__ == "__main__":
    raise SystemExit(main())
