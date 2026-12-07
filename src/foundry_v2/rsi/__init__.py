"""Domain-agnostic zero-GPU tools for verified datasets, scorecards, and the RSI loop."""

from foundry_v2.rsi.checkpoint import (
    CheckpointMeta,
    compute_adapter_sha256,
    load_checkpoint_meta,
    write_checkpoint_toml,
)
from foundry_v2.rsi.compile_req import compile_matched_requests
from foundry_v2.rsi.dataset import (
    GRAD_ACCUM,
    MAX_SEQUENCE,
    MICRO_BATCH,
    QWEN_MODEL,
    encode_chat,
    episode_to_chat_messages,
    estimate_chat_lengths,
    export_verified_sft,
)
from foundry_v2.rsi.diagnose import (
    SEALED_OOD_DOMAINS,
    DeficitSpec,
    FailureMode,
    classify_failure,
    diagnose_episodes,
    parse_prescription,
    wilson_lower_bound,
)
from foundry_v2.rsi.dpo import build_contrastive_dpo_pairs, encode_post_prefix_chat
from foundry_v2.rsi.metrics import check_budget_match, compare_arms, mcnemar_exact_pvalue, paired_bootstrap_ci
from foundry_v2.rsi.publish import publish_dataset, verify_derived_dataset
from foundry_v2.rsi.scorecard import ArmInput, build_scorecard, render_scorecard_markdown

__all__ = [
    "GRAD_ACCUM",
    "MAX_SEQUENCE",
    "MICRO_BATCH",
    "QWEN_MODEL",
    "SEALED_OOD_DOMAINS",
    "ArmInput",
    "CheckpointMeta",
    "DeficitSpec",
    "FailureMode",
    "build_contrastive_dpo_pairs",
    "build_scorecard",
    "check_budget_match",
    "classify_failure",
    "compare_arms",
    "compile_matched_requests",
    "compute_adapter_sha256",
    "diagnose_episodes",
    "encode_chat",
    "encode_post_prefix_chat",
    "episode_to_chat_messages",
    "estimate_chat_lengths",
    "export_verified_sft",
    "load_checkpoint_meta",
    "mcnemar_exact_pvalue",
    "paired_bootstrap_ci",
    "parse_prescription",
    "publish_dataset",
    "render_scorecard_markdown",
    "verify_derived_dataset",
    "wilson_lower_bound",
    "write_checkpoint_toml",
]
