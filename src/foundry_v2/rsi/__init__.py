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
from foundry_v2.rsi.scorecard import ArmInput, build_scorecard, episode_rates, render_scorecard_markdown
from foundry_v2.rsi.session import (
    SessionPurpose,
    SessionVerdict,
    TaskSessionPool,
    open_clinic_session_pool,
    open_task_session_pool,
)
from foundry_v2.rsi.verl_adapter import VERL_PROMPT_SCHEMA_VERSION, FoundryVerlAdapter, export_verl_prompts

__all__ = [
    "GRAD_ACCUM",
    "MAX_SEQUENCE",
    "MICRO_BATCH",
    "QWEN_MODEL",
    "SEALED_OOD_DOMAINS",
    "VERL_PROMPT_SCHEMA_VERSION",
    "ArmInput",
    "CheckpointMeta",
    "DeficitSpec",
    "FailureMode",
    "FoundryVerlAdapter",
    "SessionPurpose",
    "SessionVerdict",
    "TaskSessionPool",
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
    "episode_rates",
    "episode_to_chat_messages",
    "estimate_chat_lengths",
    "export_verified_sft",
    "export_verl_prompts",
    "load_checkpoint_meta",
    "mcnemar_exact_pvalue",
    "open_clinic_session_pool",
    "open_task_session_pool",
    "paired_bootstrap_ci",
    "parse_prescription",
    "publish_dataset",
    "render_scorecard_markdown",
    "verify_derived_dataset",
    "wilson_lower_bound",
    "write_checkpoint_toml",
]
