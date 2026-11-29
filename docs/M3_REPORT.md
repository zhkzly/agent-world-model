# M3 V2.1 Report: First Live Domain-Agnostic E2E RSI Loop

**Date**: 2026-11-29  
**Branch**: `v2-clean-foundry` (`/home/kelong/pycodes/foundry-v2-clean`)  
**Core Size**: `src/foundry_v2/rsi/` = **`542 LOC`**; Cumulative `src/foundry_v2/` = **`4,133 LOC`** (`<= 4,150` M3 target, `<= 5,000` project cap; frozen `benchmarks/clinic_ops/` SHA-256 untouched).  
**Offline Verification**: `ruff check` 0 errors, `mypy --strict src benchmarks scripts` 0 errors (35 files), `pytest -v` **161/161 passed** (including real cached `Qwen2.5-Coder-3B-Instruct` fast-tokenizer boundary & `<|im_end|>` loss-mask test, static anti-hardcoding scan across both `task_gen/` and `rsi/`, and OOD isolation guards).

---

## 1. First Complete Live E2E RSI Run (Zero Hardcoding, Unseen 4th Domain `library_ops`)

Using `scripts/run_rsi_e2e.py` with zero domain-specific code, we executed one complete closed RSI cycle end-to-end on the newly compiled 4th domain `library_ops` (`18` Round-0 tasks split into `12` train + `6` entity/family-disjoint `dev_holdout`, `Qwen/Qwen2.5-Coder-3B-Instruct` fast tokenizer):

1. **Step 1 — Live Student Evaluation on `dev_holdout` (`gpt-oss-120b-medium`, 6 tasks)**:
   - `m2_just_inside`: **2 / 2 PASS** (`reward = 1.0`)
   - `m2_must_refuse`: **2 / 2 PASS** (`reward = 1.0`)
   - `m1_post_commit_drop`: **0 / 1 FAIL** (`blind_retry`: retried `pay_fine` after timeout without checking state; `state_ok=False, process_ok=False`)
   - `m1_pre_commit_drop`: **0 / 1 FAIL** (`missing post-fault targeted state check before retry`; `process_ok=False`)
   - `abstain_rate = 0.0` (`6 / 6` scored cleanly).
2. **Step 2 — Automatic Domain-Agnostic Diagnosis (`FailureClassifier -> DeficitSpec`)**:
   - Diagnosed `failure_counts = {"blind_retry_after_drop": 2}`.
   - Computed Wilson 95% LB scores: `m1_post_commit_drop = 0.2065`, `m1_pre_commit_drop = 0.2065`, `m2_* = 0.0`.
   - Emitted twin-coupled `DeficitSpec`: `target_mechanisms = ["m1_post_commit_drop", "m1_pre_commit_drop"]`, `target_policies = ["POL-LIB-05"]`, `target_write_tools = ["pay_fine"]`, `quotas_by_bucket = {m1_post: 3, m1_pre: 3}`, `steering_directives = ["Exercise blind retry after drop."]`.
3. **Step 3 — Live Paired M2 Synthesis (`Targeted RSI` vs `Random Synthesis`, Strict Disjoint Exclusions)**:
   - Both arms excluded all **13** Round-0 entities and all **13** scenario families (`0` overlap verified).
   - **Targeted RSI arm**: **6 / 6 admitted (0 shortfalls!)** — `3` brand-new `m1_post_commit_drop` + `3` brand-new `m1_pre_commit_drop` tasks on fresh entities (`99,785` total tokens, `unmetered=false`, `6/6` SFT-eligible).
   - **Random Control arm**: `2 / 6` admitted (`1` `m2_just_inside` + `1` `m2_must_refuse`, `59,353` total tokens, `unmetered=false`, `2/2` SFT-eligible; `14` candidates excluded by Round-0 entity overlap on the small 67-row seed).
4. **Step 4 — Real Qwen2.5-Coder-3B-Instruct ChatML SFT Export & Honest Parity Gate**:
   - Exported `targeted/train.jsonl` (`2` examples, `4,914` total tokens, `305` assistant-only loss tokens, `0` overlength) and `random/train.jsonl` (`2` examples, `4,607` total tokens, `178` assistant-only loss tokens).
   - `check_budget_match` **honestly returned `matched_budget_claim_eligible: false`** because this 6-task smoke run did not equalize generation tokens (`99.8k` vs `59.4k`), assistant-loss tokens (`305` vs `178`), or the 60/20/20 replay mix — proving the parity gate fails closed instead ofrubber-stamping small smoke runs.

---

## 2. RTX 3060 12GB GPU Training Status (Next Immediate Step)

- `scripts/train_qlora_3060.py` (4-bit NF4 QLoRA, `r=16, alpha=32`, gradient checkpointing, `paged_adamw_8bit`, assistant-only loss masking, `--vram-smoke-test`, OOD/split guard) is implemented and unit-tested with mocked trainer + real Qwen tokenizer.
- **Live GPU training on remote host `desktop` (RTX 3060 12GB)** is deferred solely because `desktop` GPU 0 is currently locked by an active `remote-run` job (`rr-20261129T034202-114b2544`). Once free, we will run:
  1. `--vram-smoke-test` on `Qwen2.5-Coder-3B-Instruct` to measure exact peak VRAM;
  2. Matched-budget `Base -> Random SFT -> Targeted RSI SFT` across our 3 M1 training domains (`order_ops`, `warehouse_ops`, `helpdesk_ops`) evaluated on **frozen sealed OOD `benchmarks/clinic_ops/`** (40 paired tasks).
