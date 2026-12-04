#!/usr/bin/env python3
"""Train assistant-only verified SFT with 4-bit QLoRA on a single CUDA device."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Sequence
from importlib import import_module
from math import ceil
from pathlib import Path
from typing import Any

from foundry_v2.rsi.dataset import QWEN_MODEL, encode_chat
from foundry_v2.rsi.diagnose import SEALED_OOD_DOMAINS

MAX_SEQUENCE = 4096
MICRO_BATCH = 1
GRAD_ACCUM = 8


def examples(source: Path, tokenizer: Any, *, max_seq_len: int = MAX_SEQUENCE) -> list[dict[str, list[int]]]:
    if not 0 < max_seq_len <= 8192:
        raise ValueError("max_seq_len must be between 1 and 8192")
    samples = []
    with source.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("domain_id") in SEALED_OOD_DOMAINS:
                raise ValueError(f"{source}:{line_number}: sealed OOD domain {row['domain_id']}")
            if row.get("split", "train") != "train":
                raise ValueError(f"{source}:{line_number}: SFT requires the train split")
            ids, labels = encode_chat(row["messages"], row.get("tools", []), tokenizer)
            if not 0 < len(ids) <= max_seq_len or all(label == -100 for label in labels):
                raise ValueError(f"{source}:{line_number}: invalid sequence length or missing assistant labels")
            samples.append({"input_ids": ids, "attention_mask": [1] * len(ids), "labels": labels})
    if not samples:
        raise ValueError(f"{source}: empty SFT dataset")
    return samples


training_examples = examples


_MASKED_LM_HEAD_MODEL_TYPES = frozenset({"qwen2", "qwen3", "llama", "mistral"})


def masked_causal_lm_loss(
    model: Any,
    inputs: dict[str, Any],
    *,
    num_items_in_batch: Any = None,
    f_module: Any = None,
) -> Any:
    """Compute shifted cross-entropy only at supervised positions (`labels != -100`)."""
    labels = inputs.get("labels")
    base = model.get_base_model() if hasattr(model, "get_base_model") else model
    cfg = getattr(base, "config", None)
    if cfg is not None and (
        getattr(cfg, "model_type", None) not in _MASKED_LM_HEAD_MODEL_TYPES
        or getattr(cfg, "final_logit_softcapping", None) is not None
        or getattr(cfg, "logit_scale", None) not in (None, 1, 1.0)
        or getattr(cfg, "logits_scaling", None) not in (None, 1, 1.0)
    ):
        return None
    backbone = getattr(base, "model", None)
    lm_head = base.get_output_embeddings() if hasattr(base, "get_output_embeddings") else getattr(base, "lm_head", None)
    if labels is None or backbone is None or lm_head is None:
        return None
    outputs = backbone(input_ids=inputs["input_ids"], attention_mask=inputs.get("attention_mask"), use_cache=False)
    hidden = outputs.last_hidden_state[:, :-1, :]
    shift_labels = labels[:, 1:]
    mask = shift_labels.ne(-100)
    valid_labels = shift_labels[mask]
    if valid_labels.numel() == 0:
        return hidden[..., :1].float().sum() * 0.0
    logits = lm_head(hidden[mask]).float()
    functional = f_module if f_module is not None else import_module("torch.nn.functional")
    if num_items_in_batch is not None:
        return functional.cross_entropy(logits, valid_labels, reduction="sum") / num_items_in_batch
    return functional.cross_entropy(logits, valid_labels, reduction="mean")


def train(args: argparse.Namespace) -> None:
    os.environ["CUDA_VISIBLE_DEVICES"] = os.environ.get("CUDA_VISIBLE_DEVICES", "0").split(",", 1)[0]
    os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    torch = import_module("torch")
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for 4-bit QLoRA training")
    transformers = import_module("transformers")
    peft = import_module("peft")
    import_module("bitsandbytes")
    torch.cuda.set_device(0)
    transformers.set_seed(args.seed)
    tokenizer = transformers.AutoTokenizer.from_pretrained(args.base_model, use_fast=True)
    if tokenizer.pad_token_id is None or tokenizer.pad_token_id == tokenizer.eos_token_id:
        raise ValueError("tokenizer must have a padding token distinct from its EOS token")
    max_seq_len = getattr(args, "max_seq_len", MAX_SEQUENCE)
    samples = examples(args.train, tokenizer, max_seq_len=max_seq_len)
    epochs = getattr(args, "epochs", 1)
    max_steps = getattr(args, "max_steps", None)
    warmup_ratio = getattr(args, "warmup_ratio", 0.05)
    lr_scheduler = getattr(args, "lr_scheduler", "cosine")
    steps = max_steps if max_steps is not None else epochs * ceil(len(samples) / (MICRO_BATCH * GRAD_ACCUM))
    if args.vram_smoke_test:
        samples = [max(samples, key=lambda sample: len(sample["input_ids"]))] * (MICRO_BATCH * GRAD_ACCUM)
        steps = 1
    bf16 = torch.cuda.is_bf16_supported()
    dtype = torch.bfloat16 if bf16 else torch.float16
    quantization = transformers.BitsAndBytesConfig(
        load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=dtype,
    )
    torch.cuda.reset_peak_memory_stats()
    model_options = dict(device_map={"": 0}, quantization_config=quantization)
    try:
        model = transformers.AutoModelForCausalLM.from_pretrained(args.base_model, dtype=dtype, **model_options)
    except TypeError as exc:
        if "unexpected keyword argument 'dtype'" not in str(exc):
            raise
        model = transformers.AutoModelForCausalLM.from_pretrained(args.base_model, torch_dtype=dtype, **model_options)
    model.config.use_cache = False
    checkpointing = {"use_reentrant": False}
    model = peft.prepare_model_for_kbit_training(model, use_gradient_checkpointing=True,
                                                gradient_checkpointing_kwargs=checkpointing)
    if args.start_adapter:
        model = peft.PeftModel.from_pretrained(model, str(args.start_adapter), is_trainable=True)
    else:
        special = [tid for tag in ("<tool_call>", "</tool_call>")
                   if hasattr(tokenizer, "convert_tokens_to_ids")
                   and isinstance((tid := tokenizer.convert_tokens_to_ids(tag)), int)
                   and tid >= 0 and tid != getattr(tokenizer, "unk_token_id", None)]
        lora_kwargs: dict[str, Any] = dict(r=16, lora_alpha=32, target_modules="all-linear", bias="none",
                                           task_type="CAUSAL_LM")
        if special:
            lora_kwargs["trainable_token_indices"] = special
        try:
            lora_cfg = peft.LoraConfig(**lora_kwargs)
        except TypeError:
            lora_kwargs.pop("trainable_token_indices", None)
            lora_cfg = peft.LoraConfig(**lora_kwargs)
        model = peft.get_peft_model(model, lora_cfg)
    options = None
    train_kwargs = dict(
        output_dir=str(args.out), per_device_train_batch_size=MICRO_BATCH, gradient_accumulation_steps=GRAD_ACCUM,
        optim="paged_adamw_8bit",
        learning_rate=args.learning_rate, max_steps=steps, bf16=bf16, fp16=not bf16, seed=args.seed,
        lr_scheduler_type=lr_scheduler, report_to=[], logging_steps=1, save_strategy="no",
    )
    try:
        options = transformers.TrainingArguments(**train_kwargs, warmup_ratio=warmup_ratio)
    except TypeError as exc:
        if "unexpected keyword argument 'warmup_ratio'" not in str(exc):
            raise
        options = transformers.TrainingArguments(**train_kwargs, warmup_steps=round(steps * warmup_ratio))
    token_lr = getattr(args, "token_lr", None)
    trainer_cls = transformers.Trainer
    if isinstance(trainer_cls, type):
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
                if token_lr is None:
                    return super().create_optimizer()
                opt: Any = getattr(self, "optimizer", None)
                if opt is None:
                    bnb = import_module("bitsandbytes")
                    tok_params: list[Any] = []
                    rest: list[Any] = []
                    for name, param in self.model.named_parameters():
                        if param.requires_grad:
                            (tok_params if "trainable_tokens_delta" in name else rest).append(param)
                    groups = [{"params": rest, "lr": self.args.learning_rate}]
                    if tok_params:
                        groups.append({"params": tok_params, "lr": token_lr})
                    opt = bnb.optim.PagedAdamW8bit(groups, lr=self.args.learning_rate)
                    self.optimizer = opt
                return opt
        trainer = FoundryTrainer(model=model, args=options, train_dataset=samples,
                                 data_collator=transformers.default_data_collator)
    else:
        trainer = trainer_cls(model=model, args=options, train_dataset=samples,
                              data_collator=transformers.default_data_collator)
    trainer.train()
    torch.cuda.synchronize()
    if args.vram_smoke_test:
        reserved = torch.cuda.max_memory_reserved() / 1_000_000 if hasattr(torch.cuda, "max_memory_reserved") else 0.0
        print(
            f"1 optimizer step at {len(samples[0]['input_ids'])} sequence tokens. "
            f"Peak VRAM MB allocated: {torch.cuda.max_memory_allocated() / 1_000_000:.1f}. "
            f"Peak VRAM MB reserved: {reserved:.1f}"
        )
    else:
        trainer.save_model()
        tokenizer.save_pretrained(args.out)
        metadata = {
            "base_model": args.base_model,
            "start_adapter": str(args.start_adapter) if args.start_adapter is not None else None,
            "seed": args.seed,
            "epochs": epochs,
            "learning_rate": args.learning_rate,
            "token_lr": token_lr,
            "max_seq_len": max_seq_len,
            "gpu_name": (torch.cuda.get_device_name(0) if hasattr(torch.cuda, "get_device_name") else None),
            "max_steps": steps,
            "global_step": getattr(trainer.state, "global_step", steps) if hasattr(trainer, "state") else steps,
            "sample_count": len(samples),
            "assistant_loss_tokens": sum(label != -100 for sample in samples for label in sample["labels"]),
            "peak_vram_mb": (round(torch.cuda.max_memory_allocated() / 1_000_000, 1)
                             if hasattr(torch.cuda, "max_memory_allocated") else None),
        }
        (args.out / "train_metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", "--train-file", type=Path, required=True, help="RSI arm train.jsonl")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--base-model", default=QWEN_MODEL)
    parser.add_argument("--start-adapter", type=Path, help="Optional common Round-0 LoRA adapter.")
    parser.add_argument("--learning-rate", type=float, default=2e-4)
    parser.add_argument("--token-lr", type=float, default=None,
                        help="Optional higher LR for unfrozen <tool_call> token embeddings.")
    parser.add_argument("--epochs", type=int, default=1)
    parser.add_argument("--max-steps", type=int, default=None, help="Override the epoch-derived optimizer steps.")
    parser.add_argument("--max-seq-len", type=int, default=MAX_SEQUENCE)
    parser.add_argument("--warmup-ratio", type=float, default=0.05)
    parser.add_argument("--lr-scheduler", default="cosine")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--vram-smoke-test", action="store_true", help="Run one optimizer step on the longest sequence.")
    train(parser.parse_args(argv))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
