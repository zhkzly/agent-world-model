# Foundry V2

**Spec-Driven, Verifiable, and Feedback-Steerable Agent Environment & Task Engine**

Foundry V2 compiles traceable business specifications (Markdown PRDs, policy documents, or OpenAPI 3.0 + Policy FAQ prose) into stateful SQLite tool-use environments, synthesizes complexity-tiered (`L1–L4`) tasks through a **domain-agnostic 4-stage funnel**, verifies trajectories across 4 orthogonal axes (`state_ok`, `collateral_ok`, `process_ok`, `output_ok`) with fail-closed `abstain (null)` infrastructure isolation, and closes a single-GPU (`RTX 3060 12GB`) QLoRA recursive synthesis loop (`FailureClassifier -> DeficitSpec -> Paired Targeted vs Random SFT`) evaluated on a **frozen, separately implemented OOD benchmark (`benchmarks/clinic_ops/`, 40 tasks)**.

Core source code under `src/foundry_v2/` is **`4,208 LOC`** (an **82.8% deletion** from V1's `24,527 LOC`), enforced by `make verify` (`<= 4,400 LOC`, `192 LOC` headroom; `PROJECT.md` roadmap cap `<= 5,000 LOC`, `792 LOC` headroom).

---

## Measured End-to-End Scorecard

| Stage | Target / Corpus | Real Executed Result | Verification / Audit Gate | Source |
|---|---|---|---|---|
| **M0 Frozen OOD Eval Suite** | `clinic_ops` (`40` tasks, SHA-256 frozen at `7df5e8c`) | `40/40` public-only oracle pass; `0/40` no-op pass | `9` adversarial failure trajectories + `FREEZE.json` verification | [PROJECT.md](PROJECT.md) · [M0.md](docs/retrospectives/M0.md) |
| **M1 Spec-to-Env Compiler** | `4` domains (`order_ops`, `warehouse_ops`, mixed OpenAPI+FAQ `helpdesk_ops`, unseen `library_ops`) | **4 / 4 Qualified** (`6/9/74` to `6/9/139` & `5/10/67` tables/tools/rows) | **100%** write-tool paired pre/post-commit drop readiness + `ok=False` zero-diff purity | [M1_REPORT.md](docs/M1_REPORT.md) · [M2_REPORT.md](docs/M2_REPORT.md) |
| **M2 Task Funnel + Blind Audit** | `92` tasks across all `4` compiled domains (`0` hardcoded domain rules) | **92 / 92** witness replay pass; **1,403 / 1,403 (100%)** 0-LLM mutations killed | **60 / 60** stratified blind `status+policy_id` agreement (`0` errors, 95% Clopper-Pearson `[0.00%, 5.96%]` overall) | [M2_AUDIT_60.md](docs/M2_AUDIT_60.md) |
| **M3 GPU Base → R0 QLoRA** | `Qwen2.5-Coder-3B-Instruct` on RTX 3060 12GB (`76` train tasks, `30` steps, `10,262.5 MB` PyTorch peak allocated) | OOD `clinic_ops` **`0.00% (0/40) → 45.00% (18/40)`** (task-level `McNemar p = 7.629e-06`; ID-derived family bootstrap 95% CI `[12.12%, 73.33%]`) | Overall checkpoint effect vs unadapted Base (`<tool_call>` tokens unfrozen via `trainable_token_indices` + `--token-lr 5e-3`) | [M3_GPU_RESULTS.md](docs/M3_GPU_RESULTS.md) |
| **M3 R1 Paired RSI (`3` seeds)** | `Targeted` vs `Random` from R0 (`16` train examples = `9` fresh + `7` shared replay, `6` executed steps, `9,473.8 MB` peak allocated) | OOD `clinic_ops`: Targeted **`45.83% ± 1.44%`** vs Random **`45.00% ± 0.00%`** (per-seed `p = 1.0`, null at tiny budget) | `loss_relative_gap = 0.32%` (`<= 2%`); **`matched_budget_claim_eligible: false`** (`4.91%` gen-token gap > `1.0%`) | [M3_GPU_RESULTS.md](docs/M3_GPU_RESULTS.md) |

---

## End-to-End Architecture & OOD Isolation Boundary

```mermaid
flowchart LR
    subgraph TrainDev["Training & Dev Domain World (clinic_ops excluded by SEALED_OOD_DOMAINS)"]
        Specs["Versioned Specs<br/>PRD / Policy / OpenAPI+FAQ"] --> M1["M1 Spec-to-Env Compiler<br/>ingest -> compiler -> 3-stage qualify"]
        M1 --> Funnel["M2 Domain-Agnostic Funnel<br/>SQLite PRAGMA -> LLM Proposer -> Black-Box Ground -> Blind Audit & Public Teacher + 0-LLM Mutations"]
        Funnel --> Split["Entity & Family Disjoint Split<br/>76 train / 16 dev_holdout"]
        Split --> QLoRA["RTX 3060 4-bit QLoRA<br/>trainable_token_indices + assistant-only loss"]
        QLoRA -->|"R0 Checkpoint"| DevEval["dev_holdout Eval (16 tasks)"]
        DevEval -->|"diagnose_episodes"| Deficit["DeficitSpec + ±2pp 60/20/20 Replay Mix"]
        Deficit -->|"Steerable Request"| Funnel
    end

    subgraph FrozenOOD["Frozen OOD Benchmark (SHA-256 Frozen at 7df5e8c)"]
        Clinic["benchmarks/clinic_ops/<br/>40 Paired Tasks · Independent Author/Schema"]
    end

    QLoRA -.->|"Eval Only<br/>Base -> R0 -> R1 (Targeted vs Random)"| Clinic
    Clinic -.->|"Blocked by SEALED_OOD_DOMAINS Guard"| Deficit
```

Key architectural invariants:
- **Anti-Circular Verification**: Task verification relies on reopened SQLite state checks (`RowMatch`/`AggregateCheck` compiled in `blueprint.py`), universal collateral table diffing (`snapshot.py`), and 0-LLM mutation killing (`screen.py`) — never LLM-as-a-Judge reward hacking and never free-form SQL strings. The Stage-3 LLM auditor evaluates public specs, tool contracts, and sandbox state diffs under opaque IDs (`case_N`) before the public Teacher runs, never seeing `service.py` or proposer rationale.
- **No Domain Hardcoding in Task/RSI Logic**: `test_task_gen_contains_no_domain_hardcoding` asserts the absence of `miner.py` and scans `src/foundry_v2/task_gen/` and `src/foundry_v2/rsi/` against 23 domain-specific substrings, while unseen `specs/library_ops.md` compiled 1-shot and yielded verified tasks (`18` in V2.1 pilot, `28` in V2.2 combined corpus) with zero core edits.
- **Deterministic `abstain (null)` Isolation**: Provider/gateway timeouts and infrastructure failures map to `disposition="abstain", reward=None`, excluded cleanly from `reward=0.0` policy failures and bounded via worst/best-case intervals in paired `compare_arms` comparisons.

---

## Quickstart & Reproducibility

### Prerequisites

- Python `>= 3.12` and [`uv`](https://docs.astral.sh/uv/)
- For running the `2` tokenizer boundary tests in `tests/test_rsi_loop.py` offline: cached `Qwen/Qwen2.5-Coder-3B-Instruct` tokenizer (`HF_HUB_OFFLINE=1 HF_HUB_CACHE=/path/to/cache`) + `transformers` importable (`pytest` runs `169 passed, 2 skipped` in the default locked env without `transformers`, and **`171 passed, 0 skipped`** when both are available).
- GPU training/eval (`scripts/train_qlora_3060.py`, `scripts/eval_local_qwen.py`) uses a CUDA environment with `torch`, `transformers`, `peft`, and `bitsandbytes` (not pinned in `pyproject.toml`).

### Verify Checkout, Frozen Benchmark & LOC Cap

```sh
make verify
uv run foundry --help
uv run foundry verify-freeze
git diff --exit-code 7df5e8c -- benchmarks/clinic_ops/
```

`make verify` runs:
1. `uv run --locked ruff check src benchmarks scripts tests`
2. `uv run --locked mypy src benchmarks scripts` (strict mode across 38 source files)
3. `HF_HUB_OFFLINE=1 uv run --locked pytest -v`
4. `uv run --locked foundry verify-freeze` (checks `benchmarks/clinic_ops/FREEZE.json` internal file digests/task count and prints the manifest SHA-256)
5. Core LOC guard enforcing `src/foundry_v2/**/*.py <= 4,400` LOC (currently `4,208 LOC`).

### Rebuild the GPU Scorecard

```sh
make report
uv run foundry summarize --md-out .artifacts/v22_gpu/gpu_scorecard.md
```

`make report` reads saved run artifacts under `.artifacts/v22_gpu`, `.artifacts/v22_rsi_r1`, and `.artifacts/v22_r0/combined_r0/tasks.jsonl` (gitignored via `.gitignore`), writes `gpu_scorecard.json`, and prints the rendered Markdown tables to stdout (pass `--md-out` to write a Markdown file). See [docs/M3_GPU_RESULTS.md](docs/M3_GPU_RESULTS.md) for the full saved scorecard and exact local GPU evaluation command.

The `foundry` CLI dispatches `verify-freeze`, `build-env`, `synthesize`, `audit`, `rsi`, `train`, `eval`, and `summarize`. Use `scripts/eval_local_qwen.py` for local HF + PEFT checkpoint evaluation and `scripts/summarize_gpu_results.py` to compute all `compare_arms` statistics directly from saved JSONL episodes and manifests without manual transcription.

---

## Core Codebase & LOC Map (`4,208 LOC`)

| Package / Module | LOC | Responsibility |
|---|---:|---|
| Runtime Core (`src/foundry_v2/*.py`) | **`1,264`** | `types.py` (182), `spec_pack.py` (162), `snapshot.py` (103), `proxy.py` (151), `episodes.py` (114), `verifier.py` (192), `runner.py` (290), `cli.py` (52), `__init__.py` (18) |
| Env Compiler (`src/foundry_v2/env_gen/*.py`) | **`1,086`** | `ingest.py` (206), `compiler.py` (286), `qualify.py` (396), `loader.py` (73), `backend.py` (112), `__init__.py` (13) |
| Task Funnel (`src/foundry_v2/task_gen/*.py`) | **`1,296`** | `blueprint.py` (378), `screen.py` (273), `diversity.py` (131), `proposer.py` (426), `synthesizer.py` (72), `__init__.py` (16) |
| RSI Loop (`src/foundry_v2/rsi/*.py`) | **`562`** | `diagnose.py` (203), `compile_req.py` (42), `dataset.py` (207), `metrics.py` (91), `__init__.py` (19) |
| **Total Core `src/foundry_v2/`** | **`4,208`** | **Make limit `<= 4,400` (`192` headroom); `PROJECT.md` cap `<= 5,000` (`792` headroom; `82.8%` below V1's `24,527 LOC`)** |

---

## Scope & Honest Limitations

1. **R1 Paired Comparison Is Empirically Null at Tiny Budget & `matched_budget_claim_eligible: false`**: Under R1's 1-round, `9`-fresh-example / `6`-step SFT budget, Targeted achieved `45.83% ± 1.44%` vs Random's `45.00% ± 0.00%` on `clinic_ops`, and `43.75%` vs `50.00%` on `dev_holdout` (all 6 per-seed same-seed McNemar `p = 1.0`, no formal equivalence test). Realized generation tokens differed by `4.91%` (`466,306` vs `443,412`), exceeding the `1.0%` gate so `rsi_manifest.json` sets `matched_budget_claim_eligible: false`. Note also that Targeted's selected `9` fresh tasks ended up with **`0` fresh `m2_must_refuse`** (`2` replay) vs **`1` fresh + `2` replay** in Random (`4/9` fresh IDs + `7/7` replay rows shared across arms).
2. **Online RL (`GRPO` / `RFT`), `150–300` Corpus Target & External Benchmarks Not Yet Executed**: `PROJECT.md` envisioned scaling to `150–300` tasks, Online RL (`GRPO`/`RFT`), and external public suites (`tau2-bench`, `BFCL Multi-Turn`). Realized artifacts stop at `92` tasks and QLoRA SFT (where `m2_must_refuse` dropped `16.67% → 0.00%` between R0 and R1); Online RL and external public benchmarks remain future work and are not claimed as executed.
3. **Diagnostic Attribution & Upstream Redaction Boundaries**: Local `.artifacts/v22_gpu/` records Unadapted Base (`0/40`) vs R0 (`18/40`) rather than a separate ordinary-QLoRA ablation, and `.artifacts/` is gitignored with generation manifests predating commit `9ed29ed`. Separately, gateway runs on `localhost:8317/v1` showed `"request_key"` redaction (`"[密钥]"`), causing the Stage-3 blind Spec-vs-Diff auditor to reject `warehouse_ops.reserve_stock` / `start_transfer` and `order_ops.issue_refund` as `ambiguous` (fail-closed behavior recorded in [M2_AUDIT_60.md](docs/M2_AUDIT_60.md)).

---

## Documentation Index

- [PROJECT.md](PROJECT.md) — Stable product intent & 5-milestone roadmap
- [docs/M3_GPU_RESULTS.md](docs/M3_GPU_RESULTS.md) — Full RTX 3060 12GB empirical report, `<tool_call>` token fix & reproducible tables
- [docs/V1_TO_V2_POSTMORTEM.md](docs/V1_TO_V2_POSTMORTEM.md) — V1 (`24,527 LOC`) → V2 (`4,208 LOC`) deletion ledger & bug chronology
- [docs/INTERVIEW_DEFENSE.md](docs/INTERVIEW_DEFENSE.md) — Staff-level technical Q&A and claim-boundary defense pack
- [docs/M2_AUDIT_60.md](docs/M2_AUDIT_60.md) — Stratified 60-task blind `status+policy_id` audit (`60/60`, Clopper-Pearson CIs)
- Reports: [M1_REPORT.md](docs/M1_REPORT.md) · [M2_REPORT.md](docs/M2_REPORT.md) · [M3_REPORT.md](docs/M3_REPORT.md)
- Retrospectives: [M0](docs/retrospectives/M0.md) · [M1](docs/retrospectives/M1.md) · [M2](docs/retrospectives/M2.md) · [M3_V21](docs/retrospectives/M3_V21.md) · [M4](docs/retrospectives/M4.md)
