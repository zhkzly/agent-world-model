"""Unified verified assistant-only SFT trainer on shared lazy-GPU QLoRA primitives."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from importlib import import_module
from math import ceil
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any

import typer

from foundry_v2.rsi.checkpoint import CheckpointMeta, LoraMode, compute_adapter_sha256
from foundry_v2.rsi.cli_util import cli_error, run_cli
from foundry_v2.rsi.dataset import GRAD_ACCUM, MAX_SEQUENCE, MICRO_BATCH, QWEN_MODEL, encode_chat
from foundry_v2.run_bundle import sha256_file
from foundry_v2.train.qlora import (
    UnsupportedMaskedLogpError,
    assert_vram_budget,
    build_fresh_sft_lora_config,
    configure_lora_for_mode,
    cuda_peak_vram_mb,
    ensure_nofile_limit,
    iter_train_rows,
    load_qlora_base_model,
    masked_token_logps,
    resolve_train_jsonl,
    save_checkpoint_bundle,
    verify_special_tokens_frozen,
)


def load_sft_examples(source: Path, tokenizer: Any, *, max_seq_len: int = MAX_SEQUENCE) -> list[dict[str, list[int]]]:
    """Load, validate, and tokenize verified train-only SFT examples."""
    samples: list[dict[str, list[int]]] = []
    for idx, row in enumerate(iter_train_rows(source, max_seq_len, expected_format="sft"), 1):
        ids, labels = encode_chat(row["messages"], row.get("tools", []), tokenizer)
        if not 0 < len(ids) <= max_seq_len or all(label == -100 for label in labels):
            raise ValueError(f"{source}:{idx}: invalid sequence length or missing assistant labels")
        samples.append({"input_ids": ids, "attention_mask": [1] * len(ids), "labels": labels})
    return samples


def masked_causal_lm_loss(
    model: Any,
    inputs: dict[str, Any],
    *,
    num_items_in_batch: Any = None,
    f_module: Any = None,
) -> Any:
    """Compute shifted masked NLL loss via the single masked_token_logps kernel."""
    labels = inputs.get("labels")
    if labels is None:
        return None
    try:
        tok_logp = masked_token_logps(
            model, inputs["input_ids"], inputs.get("attention_mask"), labels,
            allow_empty=True, f_module=f_module,
        )
    except UnsupportedMaskedLogpError:
        return None
    nll = -tok_logp
    if num_items_in_batch is not None:
        return nll.sum() / num_items_in_batch
    return nll.mean()


def _make_training_args(transformers: Any, args: Any, steps: int, bf16: bool) -> Any:
    warmup_ratio = getattr(args, "warmup_ratio", 0.05)
    lr_scheduler = getattr(args, "lr_scheduler", "cosine")
    train_kwargs = dict(
        output_dir=str(args.out),
        per_device_train_batch_size=MICRO_BATCH,
        gradient_accumulation_steps=GRAD_ACCUM,
        optim="paged_adamw_8bit",
        learning_rate=args.learning_rate,
        max_steps=steps,
        bf16=bf16,
        fp16=not bf16,
        seed=args.seed,
        lr_scheduler_type=lr_scheduler,
        report_to=[],
        logging_steps=1,
        save_strategy="no",
    )
    try:
        return transformers.TrainingArguments(**train_kwargs, warmup_ratio=warmup_ratio)
    except TypeError as exc:
        if "unexpected keyword argument 'warmup_ratio'" not in str(exc):
            raise
        return transformers.TrainingArguments(**train_kwargs, warmup_steps=round(steps * warmup_ratio))


def _build_trainer(transformers: Any, bnb: Any, model: Any, options: Any, samples: list[dict[str, list[int]]],
                   param_groups: list[dict[str, Any]]) -> Any:
    trainer_cls = transformers.Trainer
    if not isinstance(trainer_cls, type):
        return trainer_cls(
            model=model, args=options, train_dataset=samples, data_collator=transformers.default_data_collator,
        )

    class FoundryTrainer(trainer_cls):  # type: ignore[misc,valid-type]
        def compute_loss(
            self,
            model: Any,
            inputs: dict[str, Any],
            return_outputs: bool = False,
            num_items_in_batch: Any = None,
        ) -> Any:
            if not return_outputs:
                loss = masked_causal_lm_loss(model, inputs, num_items_in_batch=num_items_in_batch)
                if loss is not None:
                    return loss
            kwargs: dict[str, Any] = {"return_outputs": return_outputs}
            if num_items_in_batch is not None:
                kwargs["num_items_in_batch"] = num_items_in_batch
            return super().compute_loss(model, inputs, **kwargs)

        def create_optimizer(self) -> Any:
            opt: Any = getattr(self, "optimizer", None)
            if opt is None:
                opt = bnb.optim.PagedAdamW8bit(param_groups, lr=self.args.learning_rate)
                self.optimizer = opt
            return opt

    return FoundryTrainer(
        model=model, args=options, train_dataset=samples, data_collator=transformers.default_data_collator,
    )


def train_sft(
    args: Any,
    *,
    import_mod: Callable[[str], Any] = import_module,
    load_tensors: Callable[[Path], Mapping[str, Any]] | None = None,
) -> CheckpointMeta | None:
    """Train fresh or continued verified SFT with 4-bit QLoRA and emit checkpoint.toml."""
    ensure_nofile_limit()
    max_seq_len = getattr(args, "max_seq_len", MAX_SEQUENCE)
    resolved_jsonl = resolve_train_jsonl(args.train, expected_format="sft")
    iter_train_rows(args.train, max_seq_len, expected_format="sft")
    dataset_sha = sha256_file(resolved_jsonl)
    model, tokenizer, torch, transformers, peft, bnb, bf16 = load_qlora_base_model(
        args.base_model, seed=args.seed, import_mod=import_mod,
    )
    samples = load_sft_examples(args.train, tokenizer, max_seq_len=max_seq_len)
    epochs = getattr(args, "epochs", 1)
    max_steps = getattr(args, "max_steps", None)
    steps = max_steps if max_steps is not None else epochs * ceil(len(samples) / (MICRO_BATCH * GRAD_ACCUM))
    if args.vram_smoke_test:
        samples = [max(samples, key=lambda sample: len(sample["input_ids"]))] * (MICRO_BATCH * GRAD_ACCUM)
        steps = 1

    token_lr = getattr(args, "token_lr", None)
    if args.start_adapter is not None:
        lora_mode: LoraMode = "continue_sft"
        model = peft.PeftModel.from_pretrained(model, str(args.start_adapter), is_trainable=True)
    else:
        lora_mode = "fresh_sft"
        lora_cfg = build_fresh_sft_lora_config(tokenizer, peft_mod=peft)
        model = peft.get_peft_model(model, lora_cfg)

    param_groups = configure_lora_for_mode(model, lora_mode, learning_rate=args.learning_rate, token_lr=token_lr)
    options = _make_training_args(transformers, args, steps, bf16)
    trainer = _build_trainer(transformers, bnb, model, options, samples, param_groups)
    trainer.train()
    alloc_mb, res_mb, gpu_name = cuda_peak_vram_mb(torch)
    if args.vram_smoke_test:
        assert_vram_budget(alloc_mb or 0.0, res_mb or 0.0)
        print(
            f"1 optimizer step at {len(samples[0]['input_ids'])} sequence tokens. "
            f"Peak VRAM MB allocated: {alloc_mb or 0.0:.1f}. Peak VRAM MB reserved: {res_mb or 0.0:.1f}"
        )
        return None

    args.out.mkdir(parents=True, exist_ok=True)
    trainer.save_model()
    tokenizer.save_pretrained(args.out)
    tokens_frozen = lora_mode == "continue_sft" and token_lr is not None and token_lr <= 0.0
    verified_equal = (
        verify_special_tokens_frozen(args.start_adapter, args.out, load_tensors=load_tensors)
        if tokens_frozen and args.start_adapter is not None else False
    )
    meta = CheckpointMeta(
        method="sft",
        lora_mode=lora_mode,
        base_model=args.base_model,
        start_adapter=str(args.start_adapter) if args.start_adapter is not None else None,
        adapter_sha256=compute_adapter_sha256(args.out),
        special_tokens_frozen=tokens_frozen,
        special_tokens_verified_equal=verified_equal,
        dataset_sha256=dataset_sha,
        seed=args.seed,
        global_step=getattr(trainer.state, "global_step", steps) if hasattr(trainer, "state") else steps,
        max_steps=steps,
        sample_count=len(samples),
        assistant_loss_tokens=sum(label != -100 for sample in samples for label in sample["labels"]),
        peak_vram_allocated_mb=alloc_mb,
        peak_vram_reserved_mb=res_mb,
        gpu_name=gpu_name,
    )
    save_checkpoint_bundle(args.out, meta)
    return meta


def _cli_sft(
    train: Annotated[Path, typer.Option("--train", "--train-file", help="SFT train.jsonl or DerivedDataset dir")],
    out: Annotated[Path, typer.Option("--out")],
    base_model: Annotated[str, typer.Option("--base-model")] = QWEN_MODEL,
    start_adapter: Annotated[Path | None, typer.Option("--start-adapter", help="Optional Round-0 LoRA adapter.")] = None,
    learning_rate: Annotated[float, typer.Option("--learning-rate")] = 2e-4,
    token_lr: Annotated[float | None, typer.Option("--token-lr", help="Optional LR for <tool_call> embeddings.")] = None,
    epochs: Annotated[int, typer.Option("--epochs")] = 1,
    max_steps: Annotated[int | None, typer.Option("--max-steps")] = None,
    max_seq_len: Annotated[int, typer.Option("--max-seq-len")] = MAX_SEQUENCE,
    warmup_ratio: Annotated[float, typer.Option("--warmup-ratio")] = 0.05,
    lr_scheduler: Annotated[str, typer.Option("--lr-scheduler")] = "cosine",
    seed: Annotated[int, typer.Option("--seed")] = 0,
    vram_smoke_test: Annotated[bool, typer.Option("--vram-smoke-test")] = False,
) -> int:
    if epochs < 1 or (max_steps is not None and max_steps < 1):
        cli_error("--epochs and --max-steps must be positive", code=2)
    train_sft(SimpleNamespace(
        train=train, out=out, base_model=base_model, start_adapter=start_adapter,
        learning_rate=learning_rate, token_lr=token_lr, epochs=epochs, max_steps=max_steps,
        max_seq_len=max_seq_len, warmup_ratio=warmup_ratio, lr_scheduler=lr_scheduler,
        seed=seed, vram_smoke_test=vram_smoke_test,
    ))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(_cli_sft, argv, prog="foundry train sft", help_text=__doc__)
