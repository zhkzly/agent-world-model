"""Domain-agnostic tools for the verified RSI loop."""

from foundry_v2.rsi.compile_req import compile_matched_requests
from foundry_v2.rsi.dataset import episode_to_chat_messages, export_contrastive_dpo, export_verified_sft
from foundry_v2.rsi.diagnose import (
    SEALED_OOD_DOMAINS,
    DeficitSpec,
    FailureMode,
    classify_failure,
    diagnose_episodes,
    parse_prescription,
    wilson_lower_bound,
)
from foundry_v2.rsi.metrics import check_budget_match, compare_arms, mcnemar_exact_pvalue, paired_bootstrap_ci

__all__ = [
    "SEALED_OOD_DOMAINS", "DeficitSpec", "FailureMode", "check_budget_match", "classify_failure", "compare_arms",
    "compile_matched_requests", "diagnose_episodes", "episode_to_chat_messages", "export_contrastive_dpo",
    "export_verified_sft", "mcnemar_exact_pvalue", "paired_bootstrap_ci", "parse_prescription", "wilson_lower_bound",
]
