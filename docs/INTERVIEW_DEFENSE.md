# Staff-Level Interview & Technical Defense Pack

This document compiles direct, evidence-grounded answers to tough technical, statistical, and architectural attacks against **Foundry V2**. Every file path, commit hash, metric, and failure stems directly from verified artifacts or explicit failure disclosures in this repository.

---

### Q1: Why wasn't Base `Qwen2.5-Coder-3B-Instruct` just a broken prompt format? And does `0/40 → 18/40` isolate your `--token-lr` fix?

- **Driver Parity Answer**: Both **Unadapted Base (`adapter=null`)** and **R0/R1 checkpoints** ran under the exact same deterministic driver [`LocalQwenDriver`](../scripts/eval_local_qwen.py#L76-L128), calling `tokenizer.apply_chat_template(prepare_chat_messages(...), tools=...)` with greedy decoding (`do_sample=False`). On Base, `format_ok=1.00` and `avg_turns=1.00` — Base immediately emitted syntactically valid final JSON instead of calling any tool (`process_ok=0.00`).
- **Diagnostic Boundary Answer**: In our initial QLoRA pilot, freezing `lm_head` caused `<|im_end|>` collapse; session weight inspection pointed to untrained `lm_head` rows for `<tool_call>` (`151657`) and `</tool_call>` (`151658`), so commits `fa679ce` + `6a21298` added PEFT `trainable_token_indices` + `--token-lr` in [`scripts/train_qlora_3060.py`](../scripts/train_qlora_3060.py#L88-L139). Because `.artifacts/v22_gpu/` compares **Unadapted Base (`0/40`)** vs **R0 (`18/40`)** without a parallel ordinary-QLoRA ablation checkpoint on disk, the empirical contrast proves the **overall R0 QLoRA checkpoint gain** (`+45.00pp`) rather than isolating `--token-lr` cleanly by itself. Also note `train_metadata.json` records `learning_rate` and `peak_vram_mb` (PyTorch allocated), not effective `token_lr`.

---

### Q2: Targeted RSI (`45.83% ± 1.44%`) basically tied Random SFT (`45.00% ± 0.00%`) on `clinic_ops` and trailed on `dev_holdout` (`43.75%` vs `50.00%`). Doesn't that mean your RSI feedback loop failed?

- **Answer**: It means the data-selection effect is **null** under a tiny 1-round SFT budget, and our pipeline refuses to let that be over-claimed. Inspecting [`.artifacts/v22_rsi_r1/rsi_manifest.json`](M3_GPU_RESULTS.md#L102-L113) (budget parity table in `docs/M3_GPU_RESULTS.md`):
  1. Both arms trained on only **16 examples** (`9` fresh + `7` shared replay = **`2,191` vs `2,198` assistant-loss tokens**, `loss_relative_gap = 0.32%` within `2.0%` tolerance) with replay mixes **`60.66% / 20.45% / 18.90%`** vs **`60.78% / 20.38% / 18.84%`** (within `±2 pp` `MIX_TOLERANCE`), for **`6` executed gradient steps** (`3` epochs × `2` nominal export steps, `grad_accum=8`) at `lr=5e-5`. Across arms, both the `7` replay rows and `4` of the `9` fresh task IDs overlapped, and all 6 per-seed same-seed McNemar tests returned **`p = 1.0`** (with no pooled multi-seed or equivalence test claimed).
  2. Moreover, realized generation tokens differed by **`4.91%`** (`466,306` vs `443,412`), failing [`check_budget_match`](../src/foundry_v2/rsi/metrics.py)'s `1.0%` generation-token gate — so `rsi_manifest.json` explicitly set **`matched_budget_claim_eligible: false`**.
  3. **What WAS proven**: The entire closed loop — **`diagnose_episodes` -> entity/family-disjoint `DeficitSpec` -> matched-quota M2 synthesis -> `±2 pp` replay mixing & fail-closed budget audit -> 3-seed QLoRA + frozen OOD evaluation** — executes end-to-end without `clinic_ops` leakage.

---

### Q3: Why did `m2_must_refuse` drop from `16.67% (1/6)` at R0 to `0.00% (0/6)` in R1? And what would you run next?

- **Answer**: Although both R1 synthesis pools *admitted* `1` fresh `m2_must_refuse` task (`synthesis.*.realized_by_bucket`), downselecting `11 -> 9` fresh tasks for token-budget parity left Targeted's actual `train.jsonl` with **`0` fresh + `2` replay `m2_must_refuse`**, while Random retained **`1` fresh + `2` replay**. Dropping from `1/6` to `0/6` on a 6-task bucket is not statistically conclusive and does not prove an SFT ceiling; however, pure positive-trajectory SFT lacks any trajectory-level negative reward penalty when a sampled rollout commits a forbidden write — directly motivating **Online RL (`GRPO` / `RFT`)** against Foundry V2's 4-axis verifier + `abstain (null)` masking as unexecuted future work.

---

### Q4: How do you prevent circular grading when M1 generates environments AND M2 generates tasks? What stops LLM-written verifiers from grading hallucinations?

- **Answer**: Three architectural separations:
  1. **Typed Declarative Verifier Only (No LLM-Written Code)**: Tasks compile in [`blueprint.py`](../src/foundry_v2/task_gen/blueprint.py) strictly into typed `RowMatch` and `AggregateCheck` assertions backed by `backup_sqlite` snapshots and universal table-level Collateral Diff Guards — never free-form Python assertions or raw `sql_invariant` strings.
  2. **Stage-3 Blind Spec-vs-Diff Auditor (Pre-Teacher)**: Before the public Teacher even runs, a blind auditor (`gpt-6.2-astra`) inspects tool contracts, reset clock, executed target calls, pre/post DB diffs, and refusal/change outcomes under opaque IDs (`case_N`) — never `service.py` or proposer rationale. Under local proxy `"request_key"` redaction (`"[密钥]"`), it consistently failed closed as `ambiguous`.
  3. **0-LLM Mutation Killer + Stratified Blind Audit**: `screen.py` checks every admitted task against teacher replay (`92/92`) and kills **`1,403 / 1,403 (100%)`** automated mutations. Two separate blind subagents audited **60 stratified tasks** (`12/bucket × 5`, one subagent per half) with **`60/60`** `status+policy_id` agreement (exact 95% Clopper-Pearson upper bound **`5.96%`** overall, `26.46%` per bucket, [M2_AUDIT_60.md](M2_AUDIT_60.md)).

---

### Q5: How is `clinic_ops` isolation enforced in code?

- **Answer**:
  1. **M0 Baseline Check**: `benchmarks/clinic_ops/` matches commit `7df5e8c` (`git diff --exit-code 7df5e8c -- benchmarks/clinic_ops/` exits `0`, `FREEZE.json` SHA-256 `62f43f3f...`, `task_count=40`) verified by [`verify_freeze_manifest`](../scripts/eval_clinic.py) and `foundry verify-freeze`.
  2. **Runtime OOD Guard**: `SEALED_OOD_DOMAINS = frozenset({"clinic_ops"})` in [`src/foundry_v2/rsi/diagnose.py`](../src/foundry_v2/rsi/diagnose.py) raises `ValueError` inside `diagnose_episodes` and `prepare_sft` if any `clinic_ops` record enters RSI diagnosis or SFT export; `scripts/train_qlora_3060.py` also rejects explicit `domain_id == "clinic_ops"` and non-`train` explicit splits.
  3. **Dev-Only Diagnosis**: R1 `DeficitSpec` was diagnosed exclusively from the 16-task `dev_holdout` split. (We do not claim historical blind model selection, because clinic scores informed the R0 QLoRA token-LR fix.)

---

### Q6: If your task generator is domain-agnostic, what backs up the "no domain hardcoding" claim?

- **Answer**:
  1. **Scrapped Draft Discipline**: When an uncommitted M2 draft (`miner.py`, ~544 LOC) tried 0-LLM policy regexes, dual audits flagged domain aliases; we discarded it before `e94a91c` in favor of the 4-stage generic funnel (`proposer.py` + `screen.py`).
  2. **Static Regression Guard**: `test_task_gen_contains_no_domain_hardcoding` (`tests/test_task_synthesis_pipeline.py`) checks `src/foundry_v2/task_gen/` and `src/foundry_v2/rsi/` against **23 domain-specific case-folded substrings** and asserts `miner.py` stays absent.
  3. **Unseen 4th Domain (`library_ops`)**: Adding [`specs/library_ops.md`](../specs/library_ops.md) without touching `src/foundry_v2/` compiled 1-shot (`5 tables / 10 tools / 67 rows`) and produced `18` verified tasks in the V2.1 pilot and `28` in V2.2 (`100%` mutation kill rate, `22/22` in the blind audit).

---

### Q7: Explain your `clinic_ops` clustering and why `p = 7.629e-06` differs from a family-level permutation test (`p = 0.0625`).

- **Answer**: Paired fault/normal variants on `clinic_ops` share underlying operations and workflow patterns (`cln-norm-book-*`, `cln-m1post-book-*`, `cln-m1pre-book-*` on distinct fixture rows like `SL-001` / `SL-002` / `SL-005`), so treating 40 tasks as i.i.d. understates variance in bootstrap CIs. [`compare_arms`](../src/foundry_v2/rsi/metrics.py) computes two complementary statistics: exact two-sided McNemar on the **40 paired tasks** (`b=18, c=0 -> p = 7.629e-06`) and a **10-group ID-derived `scenario_family` clustered bootstrap 95% CI** (`[12.12%, 73.33%]`). Swapping arm labels jointly across those 5 non-zero family clusters gives a family-exchangeable two-sided `p = 0.0625` — we present the task-level McNemar and clustered CI transparently rather than conflating their units of inference.

---

### Q8: Why delete V1 (`24,527 LOC`) instead of refactoring it incrementally, and how did you stay under `5,000 LOC`?

- **Answer**: V1's `src/agent_env_foundry/` was dominated by heavy static/ceremonial abstractions (`task_foundry` + `foreach_foundry` + `if_foundry` + `batch_foundry` = `4,709 LOC`; `qualification_*` + `assessment` = `3,533 LOC`; `semantics_*` + `verifier_author` + `builder` = `2,087 LOC`; `provenance` & remaining modules = `10,743 LOC`) with no executed GPU RL loop. Rewriting on an orphan branch (`v2-clean-foundry`) under progressive caps (`1,500 -> 2,700 -> 4,500 -> 4,400 Make guard / 5,000 roadmap`, ending at **`4,208 LOC`**) with adversarial dual-agent audits (`gpt-6.2-astra` non-fast + Antigravity critic) kept complexity bounded. See the full exact ledger in [V1_TO_V2_POSTMORTEM.md](V1_TO_V2_POSTMORTEM.md).
