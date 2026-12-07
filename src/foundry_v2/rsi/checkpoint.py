"""Zero-GPU Checkpoint artifact contract (`checkpoint.toml`, schema `foundry-checkpoint/1`)."""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final, Literal, cast

CHECKPOINT_SCHEMA_VERSION: Final = "foundry-checkpoint/1"
type TrainMethod = Literal["sft", "dpo", "grpo"]
type LoraMode = Literal["fresh_sft", "continue_sft", "dpo", "grpo"]
_SHA256_RE = re.compile(r"^[a-fA-F0-9]{64}$")
_ALLOWED_KEYS = frozenset({
    "schema_version", "method", "lora_mode", "base_model", "start_adapter", "adapter_sha256",
    "special_tokens_frozen", "special_tokens_verified_equal", "dataset_sha256", "seed",
    "global_step", "max_steps", "sample_count", "assistant_loss_tokens",
    "peak_vram_allocated_mb", "peak_vram_reserved_mb", "gpu_name",
})


@dataclass(frozen=True, slots=True)
class CheckpointMeta:
    """Flat, self-describing checkpoint metadata enforcing C-06 special-token invariants."""

    method: TrainMethod
    lora_mode: LoraMode
    base_model: str
    start_adapter: str | None = None
    adapter_sha256: str | None = None
    special_tokens_frozen: bool = True
    special_tokens_verified_equal: bool = False
    dataset_sha256: str | None = None
    seed: int = 0
    global_step: int = 0
    max_steps: int = 0
    sample_count: int = 0
    assistant_loss_tokens: int | None = None
    peak_vram_allocated_mb: float | None = None
    peak_vram_reserved_mb: float | None = None
    gpu_name: str | None = None
    schema_version: Literal["foundry-checkpoint/1"] = CHECKPOINT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != CHECKPOINT_SCHEMA_VERSION:
            raise ValueError(f"unsupported checkpoint schema_version: {self.schema_version!r}")
        if self.method not in ("sft", "dpo", "grpo"):
            raise ValueError(f"invalid training method: {self.method!r}")
        if self.lora_mode not in ("fresh_sft", "continue_sft", "dpo", "grpo"):
            raise ValueError(f"invalid lora_mode: {self.lora_mode!r}")
        if not self.base_model:
            raise ValueError("base_model must be non-empty")
        if self.adapter_sha256 is not None and _SHA256_RE.fullmatch(self.adapter_sha256) is None:
            raise ValueError(f"adapter_sha256 must be 64-char hex, got {self.adapter_sha256!r}")
        if self.dataset_sha256 is not None and _SHA256_RE.fullmatch(self.dataset_sha256) is None:
            raise ValueError(f"dataset_sha256 must be 64-char hex, got {self.dataset_sha256!r}")
        if min(self.global_step, self.max_steps, self.sample_count) < 0:
            raise ValueError("global_step, max_steps, and sample_count must be non-negative")
        if self.lora_mode == "fresh_sft":
            if self.method != "sft" or self.start_adapter is not None or self.special_tokens_frozen:
                raise ValueError("fresh_sft requires method='sft', start_adapter=None, and special_tokens_frozen=False")
        elif self.lora_mode == "continue_sft":
            if self.method != "sft" or not self.start_adapter or (
                self.special_tokens_frozen and not self.special_tokens_verified_equal
            ):
                raise ValueError(
                    "continue_sft requires method='sft', a non-empty start_adapter, "
                    "and special_tokens_verified_equal=True when special_tokens_frozen=True"
                )
        else:
            if (self.method != self.lora_mode or not self.start_adapter
                    or not self.special_tokens_frozen or not self.special_tokens_verified_equal):
                raise ValueError(
                    f"{self.lora_mode} requires matching method, start_adapter, "
                    "special_tokens_frozen=True, and special_tokens_verified_equal=True"
                )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_adapter_sha256(ckpt_dir: Path | None) -> str | None:
    """Compute SHA-256 of adapter_model.safetensors or adapter_model.bin when present."""
    if ckpt_dir is None:
        return None
    for name in ("adapter_model.safetensors", "adapter_model.bin"):
        candidate = ckpt_dir / name
        if candidate.is_symlink():
            raise ValueError(f"adapter weights cannot be a symlink: {candidate}")
        if candidate.is_file():
            with candidate.open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest()
    return None


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    raise TypeError(f"unsupported TOML value: {value!r}")


def write_checkpoint_toml(ckpt_dir: Path, meta: CheckpointMeta) -> Path:
    """Write canonical checkpoint.toml inside ckpt_dir."""
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        f"{key} = {_toml_value(value)}"
        for key, value in meta.to_dict().items()
        if value is not None
    ]
    out_path = ckpt_dir / "checkpoint.toml"
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def load_checkpoint_meta(ckpt_dir: Path) -> CheckpointMeta:
    """Load and validate checkpoint.toml from ckpt_dir."""
    path = ckpt_dir / "checkpoint.toml" if ckpt_dir.is_dir() else ckpt_dir
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(f"missing regular checkpoint.toml: {path}")
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    if unknown := set(raw) - _ALLOWED_KEYS:
        raise ValueError(f"{path}: unexpected checkpoint.toml keys: {sorted(unknown)}")
    return CheckpointMeta(
        schema_version=cast(Literal["foundry-checkpoint/1"], raw.get("schema_version")),
        method=cast(TrainMethod, raw.get("method")),
        lora_mode=cast(LoraMode, raw.get("lora_mode")),
        base_model=str(raw.get("base_model", "")),
        start_adapter=cast(str | None, raw.get("start_adapter")),
        adapter_sha256=cast(str | None, raw.get("adapter_sha256")),
        special_tokens_frozen=bool(raw.get("special_tokens_frozen", True)),
        special_tokens_verified_equal=bool(raw.get("special_tokens_verified_equal", False)),
        dataset_sha256=cast(str | None, raw.get("dataset_sha256")),
        seed=int(raw.get("seed", 0)),
        global_step=int(raw.get("global_step", 0)),
        max_steps=int(raw.get("max_steps", 0)),
        sample_count=int(raw.get("sample_count", 0)),
        assistant_loss_tokens=cast(int | None, raw.get("assistant_loss_tokens")),
        peak_vram_allocated_mb=cast(float | None, raw.get("peak_vram_allocated_mb")),
        peak_vram_reserved_mb=cast(float | None, raw.get("peak_vram_reserved_mb")),
        gpu_name=cast(str | None, raw.get("gpu_name")),
    )
