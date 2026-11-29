# M2 Report (V2.1 Reset: 100% Domain-Agnostic Funnel + Anti-Circular Verification)

**Date**: 2026-11-29  
**Branch**: `v2-clean-foundry` (`/home/kelong/pycodes/foundry-v2-clean`)  
**Core Size**: `src/foundry_v2/task_gen/` = `1,297 LOC` (`miner.py` deleted; zero domain hardcoding, enforced by `test_task_gen_contains_no_domain_hardcoding`).

---

## 1. Architecture Shift (Empirical Course-Correction)

Our initial M2 draft used a 544-LOC 0-LLM `miner.py`. Dual independent audits (Antigravity `M2 Implementation Critic` + non-fast Codex `gpt-6.2-astra`) flagged domain-specific prose regexes and column aliases inside `miner.py`. We deleted `miner.py` completely and replaced it with a **100% domain-agnostic 4-stage funnel (`proposer.py`)** consuming ONLY `SpecPack + reset/tools/invoke + SQLite schema/sample rows`:

1. **Stage 0 (0 LLM)**: Generic SQLite `PRAGMA` + stratified sample row packer.
2. **Stage 1 (LLM)**: Batched `ScenarioRecipe` proposer (`gpt-6.2-sol-fast`) steered by `SynthesisRequest` (`mode`, `quotas_by_bucket`, `target_mechanisms`, `target_policies`, `target_write_tools`, `steering_directives`).
3. **Stage 2 (0 LLM)**: Black-box sandbox grounding (`ValidatedEnvironment` + `diff_sqlite`), generic replay-idempotency probe, entity-bound multi-reader fault/refusal compilation, `*_utc` clock validation, typed `RowMatch`/`AggregateCheck` compilation (no raw `sql_invariant`).
4. **Stage 3 (LLM)**: Independent blind **Spec-vs-Diff Auditor** (`gpt-6.2-astra`, opaque `case_N` IDs, never sees `service.py` or proposer rationale; verifies structured `policy_id` + `required_fact_tables` to prevent codifying `service.py` bugs as ground truth).
5. **Stage 4 (Mixed)**: Public-Only Teacher Witness (`gpt-6.2-astra`) + optional 1-shot clarification (ID-leak guarded) + unified 0-LLM Mutation Killer (state revert, non-PK value perturbation, ALL strict L4 prefix skipped-subgoals, sibling-row & unallowed-column collateral, zero-diff forbidden write, ledger & output mutations).

---

## 2. Live Proof on a Brand-New Unseen 4th Domain (`library_ops`) + `order_ops`

Without changing a single line of code in `src/foundry_v2/`, we wrote a brand-new unseen specification (`specs/library_ops.md`), compiled it 1-shot via M1 (`qualified=True`, 0 repairs, 5 tables / 10 tools / 67 rows / 5/5 paired-drop write tools, `62,988` tokens), and ran the domain-agnostic M2 funnel:

| Run | Domain | Mode | Admitted | Buckets / Tiers Covered | Automated Witness Replay | Adversarial Mutations Killed | Total Tokens (`proposal / audit / teacher`) | Unmetered |
|---|---|---|---:|---|---:|---:|---|---:|
| `r0_library` | **`library_ops`** (unseen 4th) | `random` | **12** | `normal_l1_l2=8` (`L1=4, L4=4`), `m1_post=2`, `m1_pre=2` | **12 / 12** | **164 / 164 (100%)** | `220,733` (`82.5k / 61.3k / 76.9k`) | `false` |
| `r0_library_m2` | **`library_ops`** (unseen 4th) | `targeted` (`m2_*`) | **6** | `m2_just_inside=3`, `m2_must_refuse=3` (`L3=6`) | **6 / 6** | **54 / 54 (100%)** | `81,768` (`19.9k / 33.2k / 28.7k`) | `false` |
| `r0_order` | `order_ops` | `random` | **5** | `normal_l1_l2=1` (`L1=1`), `m1_post=2`, `m1_pre=2` | **5 / 5** | **68 / 68 (100%)** | `206,453` (`86.9k / 90.8k / 28.8k`) | `false` |

### Honest Failure & Course-Correction Log
- **First live pilot** (`admitted=0`) immediately caught two real bugs: (1) proposals omitted unsearchable IDs (e.g., naming a branch without a branch-search tool), causing the Teacher to legitimately ask for IDs; (2) `output_check` rejected valid policy citations on `completed` tasks (`clinic_ops` allows them). Both were fixed cleanly in `PROPOSAL_PROMPT` and `blueprint.py`.
- **`relevant_seed_rows` empty-table omission** (`diversity.py:74`): during `r0_order`, the blind Spec-vs-Diff auditor legitimately rejected valid cancellation/shipment tasks as `ambiguous` because empty child tables (`shipments=[]`) were omitted from `pre_state`. Fixed in 1 line (`{table: list(relevant[table].values()) for table in keys}`), verified by tests.
- **V2.2 Remaining**: Scale the domain-agnostic funnel to 180–240 tasks across all 3 M1 training domains + full 60-task stratified blind audit (`docs/M2_AUDIT_60.md`) once V2.1's RTX 3060 RSI training proof is executed.
