"""Shared lazy-GPU 12GB QLoRA primitives: single masked logp kernel, C-05/C-06 guards, and loaders."""

from __future__ import annotations

import json
import os
import random
import resource
from collections.abc import Callable, Mapping
from importlib import import_module
from pathlib import Path
from typing import Any, Literal

from foundry_v2.rsi.checkpoint import CheckpointMeta, write_checkpoint_toml
from foundry_v2.rsi.dataset import encode_chat
from foundry_v2.rsi.diagnose import SEALED_OOD_DOMAINS, Row
from foundry_v2.rsi.publish import verify_derived_dataset
from foundry_v2.run_bundle import read_jsonl

MAX_VRAM_MB = 12000.0
SPECIAL_TOOL_TOKENS = ("<tool_call>", "</tool_call>")
_MASKED_TYPES = frozenset({"qwen2", "qwen3", "llama", "mistral"})
type TrainFormat = Literal["sft", "dpo"]
type LoraMode = Literal["fresh_sft", "continue_sft", "dpo", "grpo"]


class UnsupportedMaskedLogpError(ValueError):
    """Raised when a model architecture or scaling config is incompatible with masked LM-head logps."""


def ensure_nofile_limit(target: int = 65536) -> tuple[int, int]:
    """Raise soft RLIMIT_NOFILE toward target (capped at hard limit) so concurrent rollouts avoid EMFILE."""
    if target < 1:
        raise ValueError("target must be >= 1")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft >= target:
        return (soft, soft)
    new_soft = target if hard == resource.RLIM_INFINITY else min(target, hard)
    if new_soft > soft:
        resource.setrlimit(resource.RLIMIT_NOFILE, (new_soft, hard))
        return (soft, new_soft)
    return (soft, soft)


def assert_vram_budget(allocated_mb: float, reserved_mb: float, *, limit_mb: float = MAX_VRAM_MB) -> None:
    """Enforce C-05 12GB hardware budget on both allocated and reserved peak VRAM."""
    if allocated_mb > limit_mb or reserved_mb > limit_mb:
        raise RuntimeError(
            f"VRAM budget exceeded (limit {limit_mb:.1f} MB): "
            f"allocated={allocated_mb:.1f} MB, reserved={reserved_mb:.1f} MB"
        )


def to_cuda_tensors(torch: Any, ids: list[int], lbl: list[int]) -> tuple[Any, Any, Any]:
    """Build single-example LongTensor batch `(input_ids, attention_mask, labels)` on `cuda:0`."""
    return (
        torch.tensor([ids], dtype=torch.long, device="cuda:0"),
        torch.ones((1, len(ids)), dtype=torch.long, device="cuda:0"),
        torch.tensor([lbl], dtype=torch.long, device="cuda:0"),
    )


def cuda_peak_vram_mb(torch: Any) -> tuple[float | None, float | None, str | None]:
    """Synchronize CUDA and return `(peak_allocated_mb, peak_reserved_mb, gpu_name)`."""
    if hasattr(torch.cuda, "synchronize"):
        torch.cuda.synchronize()
    alloc_mb = (
        round(torch.cuda.max_memory_allocated() / 1_000_000, 1)
        if hasattr(torch.cuda, "max_memory_allocated") else None
    )
    res_mb = (
        round(torch.cuda.max_memory_reserved() / 1_000_000, 1)
        if hasattr(torch.cuda, "max_memory_reserved") else None
    )
    gpu_name = torch.cuda.get_device_name(0) if hasattr(torch.cuda, "get_device_name") else None
    return alloc_mb, res_mb, gpu_name


def load_tokenizer(model_id: str, local_files_only: bool = False) -> Any:
    """Lazily load a fast Hugging Face tokenizer."""
    transformers = import_module("transformers")
    return transformers.AutoTokenizer.from_pretrained(model_id, use_fast=True, local_files_only=local_files_only)


def _resolve_masked_modules(model: Any) -> tuple[Any, Any]:
    base = model.get_base_model() if hasattr(model, "get_base_model") else model
    cfg = getattr(base, "config", None)
    if cfg is not None:
        mtype = getattr(cfg, "model_type", None)
        if mtype not in _MASKED_TYPES:
            raise UnsupportedMaskedLogpError(f"unsupported model_type for masked logp: {mtype!r}")
        if getattr(cfg, "final_logit_softcapping", None) is not None:
            raise UnsupportedMaskedLogpError("final_logit_softcapping is incompatible with masked logp")
        if getattr(cfg, "logit_scale", None) not in (None, 1, 1.0):
            raise UnsupportedMaskedLogpError(f"non-unit logit_scale: {getattr(cfg, 'logit_scale', None)!r}")
        if getattr(cfg, "logits_scaling", None) not in (None, 1, 1.0):
            raise UnsupportedMaskedLogpError(f"non-unit logits_scaling: {getattr(cfg, 'logits_scaling', None)!r}")
    backbone = getattr(base, "model", None)
    lm_head = base.get_output_embeddings() if hasattr(base, "get_output_embeddings") else getattr(base, "lm_head", None)
    if backbone is None or lm_head is None:
        raise UnsupportedMaskedLogpError("model must expose backbone and lm_head")
    return backbone, lm_head


def masked_token_logps(
    model: Any,
    input_ids: Any,
    attention_mask: Any,
    labels: Any,
    *,
    allow_empty: bool = False,
    f_module: Any = None,
) -> Any:
    """Single masked LM-head log-probability kernel shared by SFT, DPO, and GRPO.

    Projects only supervised assistant positions (`shift_labels != -100`) to avoid full-sequence vocab OOM.
    When `allow_empty=True` and no supervised positions exist, returns a 0D graph-connected zero scalar
    so downstream `.sum()`, `.mean()`, and `/ num_items_in_batch` all evaluate to `0.0` without NaN.
    """
    backbone, lm_head = _resolve_masked_modules(model)
    hidden = backbone(input_ids=input_ids, attention_mask=attention_mask, use_cache=False).last_hidden_state[:, :-1, :]
    shift_labels = labels[:, 1:]
    mask = shift_labels.ne(-100)
    valid = shift_labels[mask]
    if valid.numel() == 0:
        if not allow_empty:
            raise ValueError("expected at least one non-ignored label token")
        return hidden[..., :1].float().sum() * 0.0
    functional = f_module if f_module is not None else import_module("torch.nn.functional")
    return functional.log_softmax(lm_head(hidden[mask]).float(), dim=-1).gather(-1, valid.unsqueeze(-1)).squeeze(-1)


def build_fresh_sft_lora_config(
    tokenizer: Any,
    *,
    peft_mod: Any = None,
    r: int = 16,
    lora_alpha: int = 32,
) -> Any:
    """Build fresh-SFT LoraConfig explicitly unfreezing <tool_call> and </tool_call> (C-06)."""
    if not hasattr(tokenizer, "convert_tokens_to_ids"):
        raise ValueError("fresh_sft requires a tokenizer exposing convert_tokens_to_ids for <tool_call> tokens")
    unk_id = getattr(tokenizer, "unk_token_id", None)
    special: list[int] = []
    for tag in SPECIAL_TOOL_TOKENS:
        tid = tokenizer.convert_tokens_to_ids(tag)
        if not isinstance(tid, int) or tid < 0 or (unk_id is not None and tid == unk_id):
            raise ValueError(f"tokenizer is missing valid token id for special tool tag {tag!r} (got {tid!r})")
        special.append(tid)
    peft = peft_mod if peft_mod is not None else import_module("peft")
    return peft.LoraConfig(
        r=r,
        lora_alpha=lora_alpha,
        target_modules="all-linear",
        bias="none",
        task_type="CAUSAL_LM",
        trainable_token_indices=special,
    )


def configure_lora_for_mode(
    model: Any,
    mode: LoraMode,
    *,
    learning_rate: float,
    token_lr: float | None = None,
) -> list[dict[str, Any]]:
    """Enforce C-06 special-token trainability and return optimizer parameter groups."""
    if mode in ("dpo", "grpo"):
        if token_lr is not None and token_lr > 0.0:
            raise ValueError(f"{mode} forbids positive token_lr ({token_lr}); special tokens must stay frozen")
        rest: list[Any] = []
        for name, param in model.named_parameters():
            if "trainable_tokens_delta" in name or ".ref." in name or name.endswith(".ref"):
                param.requires_grad = False
            elif param.requires_grad:
                rest.append(param)
        if not rest:
            raise RuntimeError(f"no trainable LoRA parameters found for {mode}")
        return [{"params": rest, "lr": learning_rate}]

    if mode == "fresh_sft" and token_lr is not None and token_lr <= 0.0:
        raise ValueError("fresh_sft requires special tool tokens to stay unfrozen (token_lr must be > 0 or None)")

    freeze_tokens = mode == "continue_sft" and token_lr is not None and token_lr <= 0.0
    tok_params: list[Any] = []
    lora_params: list[Any] = []
    for name, param in model.named_parameters():
        if ".ref." in name or name.endswith(".ref"):
            param.requires_grad = False
        elif "trainable_tokens_delta" in name:
            param.requires_grad = not freeze_tokens
            if not freeze_tokens:
                tok_params.append(param)
        elif param.requires_grad:
            lora_params.append(param)
    if mode == "fresh_sft" and not tok_params:
        raise RuntimeError("fresh_sft model has no trainable_tokens_delta parameters (<tool_call> unfreeze failed)")
    if not lora_params:
        raise RuntimeError(f"no trainable LoRA parameters found for {mode}")
    if tok_params and token_lr is not None and token_lr > 0.0:
        return [{"params": lora_params, "lr": learning_rate}, {"params": tok_params, "lr": token_lr}]
    return [{"params": [*lora_params, *tok_params], "lr": learning_rate}]


def _default_load_adapter_tensors(adapter_dir: Path) -> Mapping[str, Any]:
    st_path = adapter_dir / "adapter_model.safetensors"
    if st_path.is_file():
        return dict(import_module("safetensors.torch").load_file(str(st_path)))
    bin_path = adapter_dir / "adapter_model.bin"
    if bin_path.is_file():
        return dict(import_module("torch").load(str(bin_path), map_location="cpu", weights_only=True))
    raise FileNotFoundError(f"no adapter_model.safetensors or adapter_model.bin in {adapter_dir}")


def _tensors_equal(a: Any, b: Any) -> bool:
    if hasattr(a, "detach") and hasattr(b, "detach"):
        torch = import_module("torch")
        return bool(torch.equal(a.detach(), b.detach()))
    return bool(a == b)


def verify_special_tokens_frozen(
    start_adapter: Path,
    saved_adapter: Path,
    *,
    load_tensors: Callable[[Path], Mapping[str, Any]] | None = None,
) -> bool:
    """Verify trainable_tokens_delta key-set and bitwise values are unchanged from start_adapter (C-06)."""
    loader = load_tensors if load_tensors is not None else _default_load_adapter_tensors
    start_sd = loader(start_adapter)
    saved_sd = loader(saved_adapter)
    start_keys = {k for k in start_sd if "trainable_tokens_delta" in k}
    saved_keys = {k for k in saved_sd if "trainable_tokens_delta" in k}
    if start_keys != saved_keys:
        raise RuntimeError(
            f"trainable_tokens_delta key-set drifted: start={sorted(start_keys)} vs saved={sorted(saved_keys)}"
        )
    for key in sorted(start_keys):
        if not _tensors_equal(start_sd[key], saved_sd[key]):
            raise RuntimeError(f"trainable_tokens_delta mutated in saved adapter: {key}")
    return True


def load_qlora_base_model(
    base_model: str,
    *,
    seed: int,
    import_mod: Callable[[str], Any] = import_module,
) -> tuple[Any, Any, Any, Any, Any, Any, bool]:
    """Initialize single-GPU 4-bit NF4 QLoRA base model and validated tokenizer."""
    os.environ["CUDA_VISIBLE_DEVICES"] = os.environ.get("CUDA_VISIBLE_DEVICES", "0").split(",", 1)[0]
    os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    torch = import_mod("torch")
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for 4-bit QLoRA training")
    transformers = import_mod("transformers")
    peft = import_mod("peft")
    bnb = import_mod("bitsandbytes")
    torch.cuda.set_device(0)
    transformers.set_seed(seed)
    tokenizer = transformers.AutoTokenizer.from_pretrained(base_model, use_fast=True)
    if tokenizer.pad_token_id is None or tokenizer.pad_token_id == tokenizer.eos_token_id:
        raise ValueError("tokenizer must have a padding token distinct from its EOS token")
    bf16 = bool(torch.cuda.is_bf16_supported())
    dtype = torch.bfloat16 if bf16 else torch.float16
    qcfg = transformers.BitsAndBytesConfig(
        load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=dtype,
    )
    torch.cuda.reset_peak_memory_stats()
    model_opts: dict[str, Any] = {"device_map": {"": 0}, "quantization_config": qcfg}
    try:
        model = transformers.AutoModelForCausalLM.from_pretrained(base_model, dtype=dtype, **model_opts)
    except TypeError as exc:
        if "unexpected keyword argument 'dtype'" not in str(exc):
            raise
        model = transformers.AutoModelForCausalLM.from_pretrained(base_model, torch_dtype=dtype, **model_opts)
    model.config.use_cache = False
    model = peft.prepare_model_for_kbit_training(
        model, use_gradient_checkpointing=True, gradient_checkpointing_kwargs={"use_reentrant": False},
    )
    return model, tokenizer, torch, transformers, peft, bnb, bf16


def resolve_train_jsonl(source: Path, *, expected_format: TrainFormat) -> Path:
    """Resolve either a JSONL file or a verified DerivedDataset directory for training (fail-closed)."""
    if source.is_symlink():
        raise ValueError(f"training dataset path cannot be a symlink: {source}")
    if source.is_dir():
        card = verify_derived_dataset(source)
        if "train" not in card.get("trainable_splits", ()):
            raise ValueError(f"{source}: DerivedDataset purpose={card.get('purpose')!r} has no trainable 'train' split")
        if card.get("train_format") != expected_format:
            raise ValueError(f"{source}: expected train_format={expected_format!r}, got {card.get('train_format')!r}")
        return source / "splits" / "train.jsonl"
    if not source.is_file():
        raise FileNotFoundError(source)
    return source


def iter_train_rows(source: Path, max_seq_len: int, *, expected_format: TrainFormat) -> list[Row]:
    """Load and validate train-only rows, rejecting sealed OOD, dev_holdout, eval_only, and format mismatches."""
    if not 0 < max_seq_len <= 8192:
        raise ValueError("max_seq_len must be between 1 and 8192")
    jsonl_path = resolve_train_jsonl(source, expected_format=expected_format)
    rows: list[Row] = []
    for line_no, row in enumerate(read_jsonl(jsonl_path), 1):
        if row.get("domain_id") in SEALED_OOD_DOMAINS:
            raise ValueError(f"{jsonl_path}:{line_no}: sealed OOD domain {row.get('domain_id')!r}")
        if row.get("split") != "train":
            raise ValueError(f"{jsonl_path}:{line_no}: training requires explicit split='train', got {row.get('split')!r}")
        if row.get("eval_only") is True:
            raise ValueError(f"{jsonl_path}:{line_no}: eval_only row forbidden in training")
        if expected_format == "sft" and "messages" not in row:
            raise ValueError(f"{jsonl_path}:{line_no}: SFT row missing 'messages'")
        if expected_format == "dpo" and not {"prompt", "chosen", "rejected"} <= row.keys():
            raise ValueError(f"{jsonl_path}:{line_no}: DPO row missing prompt/chosen/rejected")
        rows.append(row)
    if not rows:
        raise ValueError(f"{jsonl_path}: empty {expected_format} training dataset")
    return rows


def load_anchor_sft(source: Path, tokenizer: Any, max_seq_len: int) -> list[dict[str, list[int]]]:
    """Encode full-trajectory SFT replay anchor rows after validating domain/split and length."""
    rows = [
        {"ids": ids, "lbl": lbl}
        for r in iter_train_rows(source, max_seq_len, expected_format="sft")
        for ids, lbl in [encode_chat(r["messages"], r.get("tools", []), tokenizer)]
    ]
    if any(not 0 < len(r["ids"]) <= max_seq_len or all(x == -100 for x in r["lbl"]) for r in rows):
        raise ValueError(f"{source}: overlength or empty assistant labels")
    return rows


def next_idx(order: list[int], cursor: int, rng: random.Random) -> tuple[int, int]:
    """Return next shuffled index and updated cursor."""
    if cursor >= len(order):
        rng.shuffle(order)
        cursor = 0
    return order[cursor], cursor + 1


def save_checkpoint_bundle(out_dir: Path, meta: CheckpointMeta, *, metrics: Row | None = None) -> Path:
    """Persist canonical checkpoint.toml plus optional non-overlapping train_metrics.json."""
    toml_path = write_checkpoint_toml(out_dir, meta)
    if metrics is not None:
        (out_dir / "train_metrics.json").write_text(json.dumps(metrics, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return toml_path
