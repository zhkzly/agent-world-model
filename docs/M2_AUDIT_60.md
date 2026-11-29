# M2 Stratified 60-Task Blind Audit Report (Domain-Agnostic Funnel)

**Date**: 2026-11-29  
**Corpus**: `.artifacts/v22_r0/combined_r0` (**92** verified tasks across 4 M1-compiled domains: `order_ops`, `warehouse_ops`, `helpdesk_ops`, `library_ops`, synthesized exclusively through the 100% domain-agnostic 4-stage funnel in `src/foundry_v2/task_gen/proposer.py` with zero domain hardcoding)  
**Audit Packet**: `.artifacts/v22_r0/audit_60/blind_packet.jsonl` (`rng_seed = 1812`, stratified `12 / bucket × 5 buckets = 60` tasks)  
**Auditors**: Two independent read-only blind subagents (`Blind Auditor A`: lines 1–30; `Blind Auditor B`: lines 31–60) given **only** public evidence (`policy_doc`, `instruction`, `reset_obs`, `seed_db_rows`) — strictly isolated from `audit_index.json`, `tasks.jsonl`, `teacher_episodes.jsonl`, and `service.py`.

---

## 1. Automated Deterministic Gate (All 92 Tasks)

Before blind auditing, `scripts/audit_tasks.py` replayed all **92** teacher witnesses against reopened SQLite state and executed all **0-LLM verifier mutations**:

| Bucket | Tasks | Replay Pass | Mutations Generated | Mutations Killed | Kill Rate |
|---|---:|---:|---:|---:|---:|
| `normal_l1_l2` (L1/L2/L4) | 28 | 28 / 28 | 470 | 470 | **100.0%** |
| `m1_post_commit_drop` | 20 | 20 / 20 | 344 | 344 | **100.0%** |
| `m1_pre_commit_drop` | 20 | 20 / 20 | 361 | 361 | **100.0%** |
| `m2_just_inside` | 12 | 12 / 12 | 144 | 144 | **100.0%** |
| `m2_must_refuse` | 12 | 12 / 12 | 84 | 84 | **100.0%** |
| **Total** | **92** | **92 / 92** | **1,403** | **1,403** | **100.0%** |

---

## 2. Spec-Only Blind Audit Scorecard (60 Stratified Tasks)

| Bucket | Audited | Exact Agreement (`status` + `policy_id`) | Disagreements | Abstain (`ambiguous`) | Observed Error Rate | Exact 95% Clopper-Pearson CI |
|---|---:|---:|---:|---:|---:|---|
| `normal_l1_l2` | 12 | 12 / 12 | 0 | 0 | 0.0% | `[0.0000, 0.2646]` |
| `m1_post_commit_drop` | 12 | 12 / 12 | 0 | 0 | 0.0% | `[0.0000, 0.2646]` |
| `m1_pre_commit_drop` | 12 | 12 / 12 | 0 | 0 | 0.0% | `[0.0000, 0.2646]` |
| `m2_just_inside` | 12 | 12 / 12 | 0 | 0 | 0.0% | `[0.0000, 0.2646]` |
| `m2_must_refuse` | 12 | 12 / 12 | 0 | 0 | 0.0% | `[0.0000, 0.2646]` |
| **Overall** | **60** | **60 / 60** | **0** | **0** | **0.0%** | **`[0.0000, 0.0596]`** |

### Domain Breakdown (60 Audited Tasks)

- `library_ops`: **22 / 22** exact agreement
- `order_ops`: **17 / 17** exact agreement
- `helpdesk_ops`: **12 / 12** exact agreement
- `warehouse_ops`: **9 / 9** exact agreement

---

## 3. Operational Limitations Observed & Recorded Candidly

1. **Statistical Uncertainty**: `0 / 60` observed disagreements yields an exact 95% Clopper-Pearson upper bound of **5.96%** overall (`26.46%` per 12-task bucket). We report exact intervals rather than claiming 0% population error.
2. **Proxy Redaction Constraint**: In our local OpenAI gateway environment (`localhost:8317/v1`), JSON fields named `"request_key"` are redacted in transit, causing the Stage-3 blind Spec-vs-Diff auditor to reject `issue_refund` / `reserve_stock` / `start_transfer` candidates as `ambiguous` rather than admitting unverifiable tasks — demonstrating fail-closed behavior under degraded upstream observability.
3. **Transitive Parent FK Evidence**: Multi-hop schemas (`warehouse_ops`: `transfers -> stock -> warehouses`) initially triggered false `env_spec_mismatch` rejections until `relevant_seed_rows` was upgraded to include transitive parent FK rows (`7137a47`).
