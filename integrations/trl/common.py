"""Shared TRL QLoRA helpers, C-05 VRAM guards, C-06 special-token lock, and CheckpointMeta emission."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from importlib import import_module
from pathlib import Path
from typing import Any

from foundry_v2.eval.checkpoint import (
    CheckpointMeta,
    LoraMode,
    TrainMethod,
    compute_adapter_sha256,
    save_checkpoint_bundle,
)

MAX_VRAM_MB = 12000.0
SPECIAL_TOOL_TOKENS = ("<tool_call>", "</tool_call>")


def assert_vram_budget(allocated_mb: float, reserved_mb: float, *, limit_mb: float = MAX_VRAM_MB) -> None:
    """Enforce C-05 12GB hardware budget on both allocated and reserved peak VRAM."""
    if allocated_mb > limit_mb or reserved_mb > limit_mb:
        raise RuntimeError(
            f"VRAM budget exceeded (limit {limit_mb:.1f} MB): "
            f"allocated={allocated_mb:.1f} MB, reserved={reserved_mb:.1f} MB"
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


def _is_special_or_ref(name: str) -> bool:
    return "trainable_tokens_delta" in name or ".ref." in name or name.endswith(".ref")


def freeze_special_tokens_and_ref(model: Any) -> None:
    """Force requires_grad=False on trainable_tokens_delta and all .ref parameters."""
    for name, param in model.named_parameters():
        if _is_special_or_ref(name):
            param.requires_grad = False


def clear_special_token_grads(model: Any) -> None:
    """Zero/clear gradients and re-freeze special tokens and ref parameters after backward (C-06)."""
    for name, param in model.named_parameters():
        if _is_special_or_ref(name):
            param.grad = None
            param.requires_grad = False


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
    start_sd, saved_sd = loader(start_adapter), loader(saved_adapter)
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


def load_qlora_model_and_tokenizer(
    base_model: str,
    *,
    seed: int,
    import_mod: Callable[[str], Any] = import_module,
) -> tuple[Any, Any, Any, Any, Any, bool]:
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
    torch.cuda.reset_peak_memory_stats()
    transformers.set_seed(seed)
    tokenizer = transformers.AutoTokenizer.from_pretrained(base_model, use_fast=True)
    if tokenizer.pad_token_id is None or tokenizer.pad_token_id == tokenizer.eos_token_id:
        raise ValueError("tokenizer must have a padding token distinct from its EOS token")
    bf16 = bool(torch.cuda.is_bf16_supported())
    dtype = torch.bfloat16 if bf16 else torch.float16
    qcfg = transformers.BitsAndBytesConfig(
        load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=dtype,
    )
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
    return model, tokenizer, torch, peft, bnb, bf16


def load_single_adapter_peft(base_model_obj: Any, start_adapter: Path, *, peft_mod: Any = None) -> Any:
    """Load only the trainable 'default' adapter and immediately freeze trainable_tokens_delta."""
    peft = peft_mod if peft_mod is not None else import_module("peft")
    model = peft.PeftModel.from_pretrained(base_model_obj, str(start_adapter), adapter_name="default", is_trainable=True)
    freeze_special_tokens_and_ref(model)
    ensure_fused_lm_head_compatible(model)
    return model


def ensure_fused_lm_head_compatible(model: Any) -> None:
    """Expose `lm_head.bias = None` on bias-free PEFT TrainableTokensWrapper for TRL fused_lm_head."""
    unwrapped = unwrap_peft_model(model)
    get_out = getattr(unwrapped, "get_output_embeddings", None)
    lm_head = get_out() if callable(get_out) else None
    if lm_head is None or not hasattr(lm_head, "token_adapter"):
        return
    base_layer = getattr(lm_head.token_adapter, "base_layer", None)
    if getattr(base_layer, "bias", None) is not None:
        raise RuntimeError("TrainableTokensWrapper wraps an lm_head with non-None bias; unsupported by fused_lm_head")
    object.__setattr__(lm_head, "bias", None)


def unwrap_peft_model(trainer_or_model: Any) -> Any:
    """Unwrap an accelerator-wrapped or trainer-hosted PEFT model."""
    model = getattr(trainer_or_model, "model", trainer_or_model)
    if hasattr(trainer_or_model, "accelerator") and trainer_or_model.accelerator is not None:
        return trainer_or_model.accelerator.unwrap_model(model)
    return model


def sync_and_verify_ref_adapter(trainer_or_model: Any, start_adapter: Path) -> None:
    """Ensure frozen 'ref' adapter exists and matches 'default' (including .default endswith trainable_tokens_delta)."""
    if getattr(trainer_or_model, "ref_model", None) is not None:
        raise RuntimeError("duplicate ref_model detected; single-GPU 12GB mode forbids a separate ref_model")
    unwrapped = unwrap_peft_model(trainer_or_model)
    if "ref" not in unwrapped.peft_config:
        unwrapped.load_adapter(str(start_adapter), adapter_name="ref", is_trainable=False)
        unwrapped.set_adapter("default")
    params = dict(unwrapped.named_parameters())
    copied = 0
    for name, param in params.items():
        if ".default." in name:
            ref_name = name.replace(".default.", ".ref.")
        elif name.endswith(".default"):
            ref_name = name.removesuffix(".default") + ".ref"
        else:
            continue
        if ref_name not in params:
            raise RuntimeError(f"missing matching reference parameter {ref_name!r} for {name!r}")
        ref_param = params[ref_name]
        ref_param.requires_grad = False
        if hasattr(param.data, "detach"):
            ref_param.data = param.data.detach().clone().to(device=ref_param.data.device)
        else:
            ref_param.data.copy_(param.data.to(dtype=ref_param.data.dtype, device=ref_param.data.device))
        if not _tensors_equal(ref_param, param):
            raise RuntimeError(f"reference parameter copy mismatch for {name!r} -> {ref_name!r}")
        copied += 1
    if copied == 0:
        raise RuntimeError("sync_and_verify_ref_adapter found zero .default parameters to synchronize")
    unwrapped.set_adapter("default")
    freeze_special_tokens_and_ref(unwrapped)
    ensure_fused_lm_head_compatible(unwrapped)


def verify_step0_ref_parity(model: Any, input_ids: Any, attention_mask: Any, *, atol: float = 1e-4) -> float:
    """Verify 'default' and 'ref' forward logits agree within atol before training step 0."""
    torch = import_module("torch")
    unwrapped = unwrap_peft_model(model)
    with torch.no_grad():
        unwrapped.set_adapter("default")
        logits_pol = unwrapped(input_ids=input_ids, attention_mask=attention_mask, use_cache=False).logits
        unwrapped.set_adapter("ref")
        logits_ref = unwrapped(input_ids=input_ids, attention_mask=attention_mask, use_cache=False).logits
        unwrapped.set_adapter("default")
    freeze_special_tokens_and_ref(unwrapped)
    max_diff = float((logits_pol.float() - logits_ref.float()).abs().max().item())
    if max_diff >= atol:
        raise RuntimeError(f"step-0 policy vs ref forward logit parity failed: max_diff={max_diff:.6g} >= {atol}")
    return max_diff


def step0_parity_probe_ids(tokenizer: Any, seed_ids: list[int], *, prefix_len: int = 64) -> list[int]:
    """Build a bounded-length probe sequence including special <tool_call> token IDs when present."""
    probe = list(seed_ids[:prefix_len])
    for tok in SPECIAL_TOOL_TOKENS:
        if hasattr(tokenizer, "convert_tokens_to_ids"):
            tid = tokenizer.convert_tokens_to_ids(tok)
            if isinstance(tid, int) and tid >= 0:
                probe.append(tid)
    return probe or [0]


def _build_optimizer_instance(groups: list[dict[str, Any]], *, optim_cls: Any = None) -> Any:
    cls = optim_cls if optim_cls is not None else import_module("bitsandbytes").optim.PagedAdamW8bit
    return cls(groups)


def build_lora_only_optimizer(model: Any, learning_rate: float, *, optim_cls: Any = None) -> Any:
    """Build PagedAdamW8bit over non-special-token, non-ref LoRA parameters only (C-06)."""
    freeze_special_tokens_and_ref(model)
    lora_params = [p for n, p in model.named_parameters() if p.requires_grad and not _is_special_or_ref(n)]
    if not lora_params:
        raise RuntimeError("no trainable LoRA parameters found for frozen-token optimizer")
    return _build_optimizer_instance([{"params": lora_params, "lr": learning_rate}], optim_cls=optim_cls)


def build_sft_optimizer(
    model: Any,
    lora_mode: LoraMode,
    learning_rate: float,
    token_lr: float | None = None,
    *,
    optim_cls: Any = None,
) -> Any:
    """Build SFT optimizer enforcing C-06 fresh_sft unfreeze vs continue_sft optional token freeze."""
    if lora_mode not in ("fresh_sft", "continue_sft"):
        raise ValueError(f"build_sft_optimizer only supports SFT modes, got {lora_mode!r}")
    if lora_mode == "fresh_sft" and token_lr is not None and token_lr <= 0.0:
        raise ValueError("fresh_sft requires special tool tokens to stay unfrozen (token_lr must be > 0 or None)")
    freeze_tokens = lora_mode == "continue_sft" and token_lr is not None and token_lr <= 0.0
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
    if lora_mode == "fresh_sft" and not tok_params:
        raise RuntimeError("fresh_sft model has no trainable_tokens_delta parameters (<tool_call> unfreeze failed)")
    if not lora_params:
        raise RuntimeError(f"no trainable LoRA parameters found for {lora_mode}")
    groups = (
        [{"params": lora_params, "lr": learning_rate}, {"params": tok_params, "lr": token_lr}]
        if tok_params and token_lr is not None and token_lr > 0.0
        else [{"params": [*lora_params, *tok_params], "lr": learning_rate}]
    )
    return _build_optimizer_instance(groups, optim_cls=optim_cls)


def save_trl_checkpoint_bundle(
    trainer_or_model: Any,
    out_dir: Path,
    *,
    method: TrainMethod,
    lora_mode: LoraMode,
    base_model: str,
    start_adapter: Path | None,
    freeze_special_tokens: bool,
    dataset_sha256: str | None,
    seed: int,
    global_step: int,
    max_steps: int,
    sample_count: int,
    assistant_loss_tokens: int | None,
    peak_vram_allocated_mb: float | None,
    peak_vram_reserved_mb: float | None,
    gpu_name: str | None,
    metrics: dict[str, Any] | None = None,
) -> CheckpointMeta:
    """Remove any temporary 'ref' adapter, save PEFT adapter, verify C-06 freeze, and write checkpoint.toml."""
    unwrapped = unwrap_peft_model(trainer_or_model)
    if hasattr(unwrapped, "peft_config") and "ref" in unwrapped.peft_config:
        unwrapped.delete_adapter("ref")
    out_dir.mkdir(parents=True, exist_ok=True)
    unwrapped.save_pretrained(str(out_dir))
    verified = False
    if freeze_special_tokens:
        if start_adapter is None:
            raise ValueError("freeze_special_tokens=True requires start_adapter")
        verified = verify_special_tokens_frozen(start_adapter, out_dir)
    meta = CheckpointMeta(
        method=method,
        lora_mode=lora_mode,
        base_model=base_model,
        framework="trl",
        start_adapter=str(start_adapter.resolve()) if start_adapter is not None else None,
        adapter_sha256=compute_adapter_sha256(out_dir),
        special_tokens_frozen=freeze_special_tokens,
        special_tokens_verified_equal=verified,
        dataset_sha256=dataset_sha256,
        seed=seed,
        global_step=global_step,
        max_steps=max_steps,
        sample_count=sample_count,
        assistant_loss_tokens=assistant_loss_tokens,
        peak_vram_allocated_mb=peak_vram_allocated_mb,
        peak_vram_reserved_mb=peak_vram_reserved_mb,
        gpu_name=gpu_name,
    )
    save_checkpoint_bundle(out_dir, meta, metrics=metrics)
    return meta
