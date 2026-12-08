"""Zero module-init GPU evaluation, Checkpoint contract, statistical metrics, and Scorecard."""

from foundry_v2.eval.checkpoint import (
    CHECKPOINT_SCHEMA_VERSION,
    CheckpointMeta,
    LoraMode,
    TrainMethod,
    compute_adapter_sha256,
    load_checkpoint_meta,
    save_checkpoint_bundle,
    write_checkpoint_toml,
)
from foundry_v2.eval.metrics import compare_arms, mcnemar_exact_pvalue, paired_bootstrap_ci
from foundry_v2.eval.rollout import (
    LocalQwenDriver,
    eval_clinic_run,
    eval_local_run,
    generated_episodes,
    has_malformed_tool_tag,
    load_local_qwen_driver,
    load_tokenizer,
    main_eval_clinic,
    main_eval_local,
    parse_qwen_reply,
)
from foundry_v2.eval.scorecard import ArmInput, build_scorecard, episode_rates, render_scorecard_markdown

__all__ = [
    "CHECKPOINT_SCHEMA_VERSION",
    "ArmInput",
    "CheckpointMeta",
    "LocalQwenDriver",
    "LoraMode",
    "TrainMethod",
    "build_scorecard",
    "compare_arms",
    "compute_adapter_sha256",
    "episode_rates",
    "eval_clinic_run",
    "eval_local_run",
    "generated_episodes",
    "has_malformed_tool_tag",
    "load_checkpoint_meta",
    "load_local_qwen_driver",
    "load_tokenizer",
    "main_eval_clinic",
    "main_eval_local",
    "mcnemar_exact_pvalue",
    "paired_bootstrap_ci",
    "parse_qwen_reply",
    "render_scorecard_markdown",
    "save_checkpoint_bundle",
    "write_checkpoint_toml",
]
