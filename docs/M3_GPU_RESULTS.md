# M3 Empirical GPU Results: Single RTX 3060 12GB QLoRA & Paired RSI Evaluation

**Target Hardware**: Single NVIDIA GeForce RTX 3060 (`12 GB` VRAM, remote host `desktop`)  
**Student Base Model**: `Qwen/Qwen2.5-Coder-3B-Instruct` (4-bit NF4 double-quant QLoRA, `r=16, alpha=32`, `target_modules="all-linear"`, gradient checkpointing, `PagedAdamW8bit`, `micro_batch=1`, `grad_accum=8`, `max_seq_len=4096`)  
**Frozen OOD Evaluation Suite**: `benchmarks/clinic_ops/` (`40` paired tasks across 5 buckets; `FREEZE.json` SHA-256 `62f43f3f810c43d227fab460e882466c2bf3b2de64cf7b323cf5f19fffd45502`, identical to M0 commit `7df5e8c`)  
**Scorecard Generator**: `scripts/summarize_gpu_results.py` -> `.artifacts/v22_gpu/gpu_scorecard.json` (plus per-run `eval_*/summary.json` sub-axes and `.artifacts/v22_rsi_r1/rsi_manifest.json`)

---

## 1. Execution & Driver Parity Architecture

All inference evaluations — **Unadapted Base (`adapter=null`)**, **Round-0 (`ckpt_r0_ep3_tlr`)**, and all **6 paired Round-1 checkpoints (`{targeted, random} x {s0, s1, s2}`)** — were executed with the identical deterministic local driver (`scripts/eval_local_qwen.py`, `do_sample=False`, `max_turns=12`, `max_tokens=512`, `LocalQwenDriver` calling `tokenizer.apply_chat_template(..., tools=...)`).  
All 8 `clinic_ops` evaluations record the frozen `FREEZE.json` verification metadata, and all adapted runs (7 `clinic_ops` + 7 `dev_holdout`) record matching 64-hex `adapter_sha256` digests inside `eval_metadata.json`. Note that `scripts/train_qlora_3060.py` logs `peak_vram_mb` via PyTorch `max_memory_allocated()` (decimal MB, excluding reserved/untracked device memory) and does not persist `token_lr` or `gpu_name` inside `train_metadata.json`.

| Stage / Run | Start Adapter | Executed Steps (`Epochs`) | Base LR (Diag `--token-lr`) | Peak PyTorch Allocated (`MB`) | Train Samples (`Assistant Loss Tokens`) | Recorded `adapter_sha256` Prefix |
|---|---|---:|---|---:|---:|---|
| Diagnostic VRAM smoke run (`--vram-smoke-test`, unlogged pilot) | `null` | `1` (repeated `2,513`-tok seq) | `2e-4` (—) | `8,897.1` (`33.1s/step`) | `8` (`1` seq × `8`) | — |
| **Base 3B** | `null` | `0` | — | Eval only | `0` | `null` |
| **R0 (`r0`)** | `null` | `30` (`3` ep) | `2e-4` (`5e-3` invoked) | **`10,262.5`** | `76` (`11,779`) | `4addc5a0...` |
| **R1 `targeted_s{0,1,2}`** | `ckpt_r0_ep3_tlr` | `6` (`3` ep) | `5e-5` (`5e-4` invoked) | **`9,473.8`** | `16` = `9` fresh + `7` replay (`2,191`) | `c0970c2c...` / `a18ab8b8...` / `346d5cd7...` |
| **R1 `random_s{0,1,2}`** | `ckpt_r0_ep3_tlr` | `6` (`3` ep) | `5e-5` (`5e-4` invoked) | **`9,473.8`** | `16` = `9` fresh + `7` replay (`2,198`) | `0d5742e3...` / `4b080a43...` / `94988a05...` |

> Notes on Corpus & Smoke Measurement:
> - `.artifacts/v22_r0/combined_r0/tasks.jsonl` holds **92** M2-verified tasks (`order_ops=27, warehouse_ops=14, helpdesk_ops=23, library_ops=28`; `60/60` blind audit agreement in [M2_AUDIT_60.md](M2_AUDIT_60.md)), split entity- and family-disjointly into **`76` `train`** (`197,401` total tokens / `11,779` assistant-loss tokens, `0` overlength) and **`16` `dev_holdout`** (`0` `helpdesk_ops` tasks in `dev_holdout`).
> - The diagnostic `--vram-smoke-test` (`8,897.1 MB` at `2,513` max tokens from the earlier V2.1 pilot) was run remotely before R0 (`max 3,138` tokens) and does not have a standalone saved log in `.artifacts/v22_gpu/`.

---

## 2. Qwen2.5-Coder-3B `<tool_call>` Token Adaptation (Code Change & Caveat)

Before R0 succeeded, an initial standard 4-bit QLoRA pilot (`embed_tokens` and `lm_head` frozen) failed at inference despite dropping training loss, and weight/logit inspection pointed to untrained special tool tokens:

1. **Diagnostic Findings (Session Inspection — Weights/Logits Not Persisted in `.artifacts/`)**:
   - In the cached `Qwen/Qwen2.5-Coder-3B-Instruct` tokenizer (`vocab_size=151936`, `hidden_size=2048`), `<tool_call>` (`151657`) and `</tool_call>` (`151658`) are non-special added tokens distinct from `<|im_end|>` (`151645`).
   - During live weight inspection on `desktop`, those two `lm_head` rows showed identical untrained vectors (`L2 norm = 0.401`) with cosine similarity `0.9101` to `<|im_end|>`, moving by only `L2 = 0.10` (`logit 16.0` vs `17.0`) at `lr = 2e-4` over `30` steps and collapsing to `<|im_end|>` emissions.
2. **Code Change (`fa679ce`, `6a21298` in [scripts/train_qlora_3060.py](../scripts/train_qlora_3060.py))**:
   - Requests unfreezing ONLY token IDs `[151657, 151658]` via PEFT `trainable_token_indices` (2 × 2,048 = 4,096 parameters) and adds `TokenLRTrainer` to assign `--token-lr` to `trainable_tokens_delta`. (Note: in code, a `TypeError` in `LoraConfig` falls back without `trainable_token_indices`, an empty `tok_params` list falls back to base LR, and `train_metadata.json` does not log active token indices.)
3. **What the Saved Evaluation Establishes**:
   - Because `.artifacts/v22_gpu/` preserves **Unadapted Base (`0/40`)** vs **R0 (`18/40`)** rather than a separate ordinary-QLoRA ablation checkpoint, the measured `0.00% → 45.00%` delta establishes the effect of the full trained R0 QLoRA checkpoint (trained with `--token-lr 5e-3`) rather than isolating `--token-lr` in a controlled ablation.

---

## 3. Sealed OOD Benchmark Results (`benchmarks/clinic_ops/`, 40 Paired Tasks)

Pass@1, abstain counts, parse errors, mean ± SD, and paired statistics below come from `.artifacts/v22_gpu/gpu_scorecard.json` (`scripts/summarize_gpu_results.py`); `Avg Turns` and sub-axis metrics come directly from each run's `summary.json` (`abstain=0`, `tool_parse_errors=0` across all 8 runs).

### 3.1 Base vs Round-0 vs Round-1 (Per-Seed & Bucket Pass@1)

| Run | Overall (40) | `normal` (12) | `m1_post_commit_drop` (12) | `m1_pre_commit_drop` (4) | `m2_just_inside` (6) | `m2_must_refuse` (6) | Avg Turns |
|---|---:|---:|---:|---:|---:|---:|---:|
| **`base`** (`adapter=null`) | **0.00%** (0/40) | 0.00% | 0.00% | 0.00% | 0.00% | 0.00% | `1.00` |
| **`r0`** (`ckpt_r0_ep3_tlr`) | **45.00%** (18/40) | 66.67% | 25.00% | 50.00% | 66.67% | **16.67%** | `6.38` |
| `targeted_s0` | **47.50%** (19/40) | 66.67% | 33.33% | 50.00% | **83.33%** | 0.00% | `7.53` |
| `targeted_s1` | **45.00%** (18/40) | 66.67% | 33.33% | 50.00% | 66.67% | 0.00% | `7.35` |
| `targeted_s2` | **45.00%** (18/40) | 66.67% | 33.33% | 50.00% | 66.67% | 0.00% | `7.15` |
| **`Targeted Mean ± SD (3 seeds)`** | **`45.83% ± 1.44%`** | `66.67% ± 0.00%` | `33.33% ± 0.00%` | `50.00% ± 0.00%` | `72.22% ± 9.62%` | `0.00% ± 0.00%` | — |
| `random_s0` | **45.00%** (18/40) | 66.67% | 33.33% | 50.00% | 66.67% | 0.00% | `7.55` |
| `random_s1` | **45.00%** (18/40) | 66.67% | 33.33% | 50.00% | 66.67% | 0.00% | `7.53` |
| `random_s2` | **45.00%** (18/40) | 66.67% | 33.33% | 50.00% | 66.67% | 0.00% | `7.60` |
| **`Random Mean ± SD (3 seeds)`** | **`45.00% ± 0.00%`** | `66.67% ± 0.00%` | `33.33% ± 0.00%` | `50.00% ± 0.00%` | `66.67% ± 0.00%` | `0.00% ± 0.00%` | — |

Sub-axis breakdown from `summary.json` (`Base → R0 → Targeted s0` on `clinic_ops`):
- `state_ok`: `15.0% → 70.0% → 72.5%`
- `collateral_ok`: `100.0% → 100.0% → 100.0%`
- `process_ok`: `0.0% → 57.5% → 62.5%`
- `output_ok`: `27.5% → 55.0% → 57.5%`
- `format_ok`: `100.0% → 85.0% → 72.5%` (note: in `scripts/eval_local_qwen.py`, unparsed `<tool_call>` syntax returns cleanly as `final_text`, so `tool_parse_errors=0` does not by itself rule out tag errors; `format_ok` checks final JSON parsing, while R0 failures include turn-cap limits, missing/wrong commits, wrong entity IDs, and refusal process/output omissions).

### 3.2 Paired Hypothesis Tests (`compare_arms`, Task-Level McNemar & Family-Clustered Bootstrap 95% CI)

Notice unit of inference: `mcnemar_pvalue` tests **40 paired tasks** (treating task pairs as the test unit), whereas `bootstrap_ci` resamples the **`10` ID-derived `clinic_ops` groups** (`summarize_gpu_results.py`, sizes `10, 9, 9, 2, 2, 2, 2, 2, 1, 1`). As a family-level sensitivity check, swapping arm labels jointly within each non-zero family gives exact two-sided `p = 0.0625` (5 nonzero family totals).

| Arm A | Arm B | Paired Scored | Discordant `(b, c)` | Paired Δ (`A - B`) | Exact McNemar `p` (Two-Sided) | Family-Clustered Bootstrap 95% CI |
|---|---|---:|---:|---:|---:|---|
| **`r0`** | **`base`** | `40` | `(18, 0)` | **`+45.00%`** | **`7.629e-06`** | **`[12.12%, 73.33%]`** |
| `targeted_s0` | `r0` | `40` | `(2, 1)` | `+2.50%` | `1.0` | `[-8.00%, 11.76%]` |
| `random_s0` | `r0` | `40` | `(1, 1)` | `0.00%` | `1.0` | `[-11.11%, 6.25%]` |
| `targeted_s0` | `random_s0` | `40` | `(1, 0)` | `+2.50%` | `1.0` | `[0.00%, 11.11%]` |
| `targeted_s1` | `r0` | `40` | `(1, 1)` | `0.00%` | `1.0` | `[-11.11%, 6.25%]` |
| `random_s1` | `r0` | `40` | `(1, 1)` | `0.00%` | `1.0` | `[-11.11%, 6.25%]` |
| `targeted_s1` | `random_s1` | `40` | `(0, 0)` | `0.00%` | `1.0` | `[0.00%, 0.00%]` |
| `targeted_s2` | `r0` | `40` | `(1, 1)` | `0.00%` | `1.0` | `[-11.11%, 6.25%]` |
| `random_s2` | `r0` | `40` | `(1, 1)` | `0.00%` | `1.0` | `[-11.11%, 6.25%]` |
| `targeted_s2` | `random_s2` | `40` | `(0, 0)` | `0.00%` | `1.0` | `[0.00%, 0.00%]` |

---

## 4. In-Domain `dev_holdout` Results (16 Disjoint Tasks)

`eval_r0_dev` diagnosed **6/16 (37.50%)** (`m1_post=25% (1/4), m1_pre=50% (2/4), m2_just_inside=100% (3/3), m2_must_refuse=0% (0/3), normal_l1_l2=0% (0/2)`), emitting `DeficitSpec` (`m2_must_refuse`, `l1_direct`, `m1_post_commit_drop`, `m1_pre_commit_drop`, `m2_just_inside` ordered by Wilson 95% LB).

| Arm / Run | Overall (`16`) | `m1_post` (`4`) | `m1_pre` (`4`) | `m2_just_inside` (`3`) | `m2_must_refuse` (`3`) | `normal_l1_l2` (`2`) | Pairwise vs R0 (`b, c`, `p`, 95% CI) |
|---|---:|---:|---:|---:|---:|---:|---|
| **`r0`** | **37.50%** (`6/16`) | 25.00% | 50.00% | 100.00% | 0.00% | 0.00% | — |
| **`Targeted Mean ± SD`** (`s0,s1,s2`) | **`43.75% ± 0.00%`** (`7/16`) | 50.00% | 50.00% | 100.00% | 0.00% | 0.00% | `(1, 0)`, `p = 1.0`, `[0.00%, 18.75%]` |
| **`Random Mean ± SD`** (`s0,s1,s2`) | **`50.00% ± 0.00%`** (`8/16`) | 50.00% | 75.00% | 100.00% | 0.00% | 0.00% | `(2, 0)`, `p = 0.5`, `[0.00%, 37.50%]` |

Each seed's separate paired `Targeted vs Random` test on `dev_holdout` gives: `b=1, c=2`, `Δ = -6.25%`, exact McNemar `p = 1.0`, family-clustered 95% CI `[-35.29%, 17.65%]` (no pooled multi-seed test or equivalence test computed; both arms also share the same `7` replay items plus `4` of `9` fresh task IDs).

---

## 5. Realized Budget Parity Audit (`.artifacts/v22_rsi_r1/rsi_manifest.json`)

| Manifest Check | Targeted Arm | Random Arm | Relative Gap / Status |
|---|---:|---:|---|
| Requested Total Quota / Admitted Fresh Tasks | `32` (`11` admitted) | `32` (`15` admitted) | Same `32` cap (`6/5/5/8/8` vs `6/7/7/6/6` requested vectors) |
| Synthesis LLM Tokens (`proposal + spec_audit + teacher`) | `466,306` | `443,412` | **`4.91%`** (> `1.0%` gate) |
| SFT Selected Examples (`fresh + replay`) | `16` (`9 + 7`) | `16` (`9 + 7`) | `0` difference |
| SFT Assistant-Loss Tokens | **`2,191`** (`1,329 / 448 / 414`) | **`2,198`** (`1,336 / 448 / 414`) | **`0.32%`** (`<= 2.0%` loss tol) |
| Realized Mix Shares (`fresh / normal / boundary`) | `60.66% / 20.45% / 18.90%` | `60.78% / 20.38% / 18.84%` | Within `±2 pp` (`MIX_TOLERANCE = 0.02`) |
| SFT Export Nominal Steps / GPU Executed Steps | `2` / ep (`6` executed) | `2` / ep (`6` executed) | `3` epochs (`grad_accum=8`) |
| `budget_match.matched` | — | — | **`false`** (`generation tokens exceeds 1.0% tolerance`) |
| **`matched_budget_claim_eligible`** | — | — | **`false`** |

---

## 6. Candid Scientific Interpretation & Next Frontier

1. **R0 Spec-Driven QLoRA Gain vs Unadapted Base Is Large and Reproducible**: Training on M1/M2 synthetic domain corpora (`order_ops`, `warehouse_ops`, `helpdesk_ops`, `library_ops`) transfers **+45.00 percentage points** (`0/40 → 18/40`, task-level `McNemar p = 7.629e-06`) onto `clinic_ops`.
2. **R1 Paired SFT at Tiny Budget (`9` Fresh Examples, `6` Steps) Shows No Detectable Arm Separation**: Both arms nudged fault recovery upward (`m1_post_commit_drop` `25.00% → 33.33%` on `clinic_ops`; `25% → 50%` on `dev_holdout`), and `targeted_s0` reached `47.50%` (`+2.50%`), while all 6 per-seed Targeted vs Random tests gave `p = 1.0` and `matched_budget_claim_eligible` remained `false` (`4.91%` generation-token gap; note also the `v22_rsi_r1` generation predates multi-domain filter commit `9ed29ed`, while an earlier `v22_rsi_r1_strict` run had `7.11%` gap with no GPU matrix).
3. **Observed `m2_must_refuse` Regression (`16.67% → 0.00%`) Motivates Future Online RL**: Although both R1 synthesis pools *admitted* `1` fresh `m2_must_refuse` task, budget-matching downselection left Targeted's actual `train.jsonl` with **`0` fresh `m2_must_refuse`** (`+ 2` replay), and Random with **`1` fresh `m2_must_refuse`** (`+ 2` replay). The `1/6 → 0/6` drop on `clinic_ops` does not establish a causal proof of an SFT ceiling, though pure positive-trajectory SFT lacks an explicit trajectory-level penalty when a sampled rollout triggers a forbidden write — directly motivating **Online RL (`GRPO` / `RFT`)** as unexecuted future work.

---

## 7. Exact Verification & Scorecard Rebuild Commands

```sh
# 1. Verify frozen clinic_ops integrity, M0 git diff, lint, typecheck, and LOC cap
make verify
git diff --exit-code 7df5e8c -- benchmarks/clinic_ops/

# 2. Rebuild GPU scorecard JSON + Markdown from saved gitignored artifacts in .artifacts/
make report
uv run foundry summarize --md-out .artifacts/v22_gpu/gpu_scorecard.md

# 3. Re-run local evaluation on an existing saved checkpoint
HF_HUB_OFFLINE=1 PYTHONPATH=src python scripts/eval_local_qwen.py \
  --clinic --adapter /path/to/ckpt --out .artifacts/eval_repro
```
