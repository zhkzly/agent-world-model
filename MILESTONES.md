# Foundry V2 Milestones & Anti-Drift Ledger

**Active Milestone**: `M5` *(Pending GPU & M5 Pre-Code Plan Audit)*  
**Charter**: [`CHARTER.md`](CHARTER.md)  
**Audit Rule (`C-12`)**: Every milestone requires BOTH an independent **Pre-Code Plan Audit (`PASS`)** before coding and a **Post-Code Delivery Audit (`PASS`)** before commit/closure.  
**Clean-Break Rule (`C-10`, `NO-09`)**: Delete obsolete internal code/formats/wrappers outright with zero backward-compatibility shims; ONLY frozen `benchmarks/clinic_ops/` (`7df5e8c`) remains untouched.  
**Hardware Constraint Note**: Remote RTX 5090 (`wsl5090`) is currently unavailable; `M0–M4` are 100% locally CPU-executable without GPU. `M5` activates once a GPU host returns.

---

## Inbox (Pending / Interrupted User Requests)
*Log any mid-milestone request or scope change here BEFORE acting on it (`NO-08`).*

| Date | Request Summary | Conflicts with `C-*` / `NO-*`? | Decision (`Queue M<k>` / `Interrupt & Snapshot` / `Rejected`) | Status |
|---|---|---|---|---|
| 2026-12-06 | Require independent audit on Plans as well as Deliverables; enforce pure clean-break refactoring (delete old internal code with zero compat shims) | None (tightens `C-10` & `C-12`, adds `NO-09`) | Applied directly to `M0` (`CHARTER.md` + `MILESTONES.md`) | Done |
| 2026-12-07 | Add CPU-only Pull-Mode `EpisodeSession` & thin `verl`-compatible external RL/SFT interop while RTX 5090 is unavailable | None (strengthens `C-01`/`C-07`/`C-08`; complies with `NO-06` — zero distributed RL / `verl` / `ray` runtime inside `foundry_v2`, only pull-mode env/verifier contract + thin adapter) | Insert as `M4` (CPU-only); renumber RTX 5090 GPU verification to `M5` | Done |

---

## Clean-Break Optimization Roadmap

### M0 — Governance & Structural Invariant Gates *(CPU-only, done)*
- **Goal**: Pin the project mission, 5-component rubrics, constraint ledger (`CHARTER.md`), milestone ledger (`MILESTONES.md`), and machine-enforced architecture invariant gates (`tests/test_architecture_invariants.py`, `Makefile` closing the `experiments/` escape hatch).
- **Explicitly Out of Scope**: Zero functional edits inside `src/foundry_v2/`; zero edits to `benchmarks/clinic_ops/`; zero remote GPU runs.
- **Machine-Verifiable Acceptance Criteria**:
  1. `CHARTER.md` (`<= 150` physical lines) defines `C-01..C-12` and `NO-01..NO-09`; `MILESTONES.md` defines `Inbox`, `M0..M4`, and dual Plan+Delivery audit verdicts.
  2. `Makefile` runs `ruff check` (`src benchmarks scripts experiments tests`) and `mypy` (`src benchmarks scripts experiments`).
  3. `tests/test_architecture_invariants.py` actively checks: CPU-only `import foundry_v2` loads zero GPU deps; zero module-init GPU imports (`if`/`try`/top-level) in `src/foundry_v2/`; `verify_freeze_manifest` passes (`40` tasks); shrink-only coupling debt baselines (`src->scripts` incl. dynamic strings, `scripts/experiments->scripts`, cross-module `_private` `ImportFrom` & `Attribute` accesses, and hardcoded domain literals across `src/scripts/experiments`) reject ANY newly introduced violation.
  4. All local verify commands (`ruff`, `mypy`, `pytest -v`, `foundry_v2.cli verify-freeze`, `scripts/check_architecture.py`) and `git diff --exit-code 7df5e8c -- benchmarks/clinic_ops/` exit `0`.
- **Plan Audit Verdict**: `PASS` (2026-12-06, `M0 Round-2 Plan & Delivery Auditor` — M1–M4 Roadmap)
- **Delivery Audit Verdict**: `PASS` (2026-12-06, `M0 Round-3 Delivery Auditor` — M0 Deliverables)

---

### M1 — Architecture Unblock, Artifact 1 (`EnvPackage`) Contract & De-Hardcoded Env Factory *(CPU-only, done)*
- **Goal**:
  1. **Unblock physical-line bottlenecks first**: modernize `scripts/check_architecture.py` (fixing `openai_driver.py` classification out of `entrypoints`, replacing tight physical-line caps like `2,989/3,000` and `550/550` with generous AST logical-statement budgets + per-function complexity caps while preserving downward-DAG and 0-LLM checks; update obsolete physical-cap tests in `test_v4_step1_task_spec.py`).
  2. **Standardize Artifact 1 (`EnvPackage`)**: replace implicit flat bundle loading outright with `EnvPackage` (`env.toml` + `runtime/` + `seed/` + `qualification/` + `MANIFEST.sha256`), deleting legacy `load_generated_env` flat fallback loaders (`NO-09`) and updating **all** repo callers (`src/`, `scripts/`, `experiments/`, `tests/`) + `.artifacts/envs/` fixtures cleanly.
  3. **De-hardcode env capability discovery & separate report trace**: drive `discovery.py` and `qualify.py:169-170` strictly from `env.toml` `[capabilities]` (removing hardcoded `list_workspace_docs`, `read_workspace_doc`, `search_<table>`, `query`, `email`, `office`, `display_name`, `name`); split raw `discovery_graph.json` out of `qualification/report.json`; unify `api` and 2-plane `codex` `EnvBuilder` call contracts using plain functions/protocol ONLY if `>= 2` concrete implementations exist (zero `ABC`/plugin registries, `C-11`, `NO-04`).
  4. **Mount frozen `clinic_ops` externally**: add `env_gen/clinic_adapter.py` implementing the exact `EnvPackage` contract over `benchmarks/clinic_ops/` (normalizing `ClinicOpsEnvironment.reset()`'s `clinic_clock_utc` at the adapter boundary without altering `benchmarks/clinic_ops/`), keeping `eval_clinic.py` and `test_proxy_and_verifier_gaming.py` green.
- **Artifact Contract Produced**: `EnvPackage` (`env.toml` schema `"foundry-env/1"`, `policy_role: "train_eval" | "sealed_ood_eval"`).
- **Explicitly Out of Scope**: Docker-per-trial (`NO-01`), modifying `benchmarks/clinic_ops/` (`C-02`), legacy flat-bundle compat shims (`NO-09`), speculative plugin registries (`NO-04`), GPU training (`M4`).
- **Machine-Verifiable Acceptance Criteria**:
  1. `scripts/check_architecture.py` enforces AST logical-statement budgets and downward/0-LLM invariants with >= 25% headroom so M1/M2 require zero code-golfing.
  2. `load_env_package()` accepts ONLY standardized `EnvPackage` v1 bundles; legacy flat loaders are deleted and ALL callers in `src/`, `scripts/`, `experiments/`, `tests/` pass `make verify`.
  3. Non-`email/office` synthetic 2-plane test env with custom search/workspace tool names & disambiguators passes full qualification (`qualify_stage1..3`, `public_discovery`, `hidden_sensitivity`).
  4. `clinic_adapter.py` mounts `benchmarks/clinic_ops/` via the same `EnvPackage` API while `git diff --exit-code 7df5e8c -- benchmarks/clinic_ops/` and `verify-freeze` exit `0`.
  5. `qualification/report.json` stays concise (`< 200` lines) with `discovery_graph.json` stored separately.
  6. Both M1 **Pre-Code Plan Audit** and **Post-Code Delivery Audit** issue `PASS`.
- **Plan Audit Verdict**: `PASS` (2026-12-06, `M1 Round-3 Pre-Code Plan Auditor` — Rev 3)
- **Delivery Audit Verdict**: `PASS` (2026-12-06, `M1 Post-Code Delivery Auditor`)

---

### M2 — Artifact 2 (`TaskDataset` Swappable Sampler), Artifact 3 (`RunBundle`) & Deterministic `regrade` *(CPU-only, done)*
- **Goal**:
  1. **Artifact 2 (`TaskDataset` + Swappable Sampler)**: replace legacy flat `tasks.jsonl` cleanly with `TaskDataset` (`dataset.toml`, `public/tasks.jsonl` vs `private/{setup,verifiers,solutions}.jsonl`), formalize a clean Task Sampler boundary so alternative sampling strategies plug in with zero downstream edits (`C-01`), DELETE `replay.py`'s non-strict `_looks_like_id` heuristic fallback, 3-way manifest sniffing (`audit_tasks.py`), versionless blueprint patches, and redundant packet-key stripping (`PRIVATE_FIELDS`), while **preserving** natural-language instruction anti-leak checks (`LEAK` / prompt clean verification).
  2. **Artifact 3 (`RunBundle`) & Typed `FailureCode`s**: unify all episode producers (`eval`, `teacher`, `grpo rollouts`, `rsi dev`) onto one self-describing `RunBundle` (`run.toml` + `trials.jsonl` with `reward_valid`, provenance digests, persisted `ledger`), add typed `FailureCode`s directly on `verifier.py` (while keeping `clinic_ops/suite.py`'s imported `TaskSpec` and `require_*` signatures 100% compatible with zero edits to `benchmarks/clinic_ops/`), and DELETE all 3 copies of English-reason substring matching.
  3. **Deterministic Zero-LLM `regrade` + Immediate Caller Migration**: ship `foundry run regrade` handling both `TaskDataset` `private/verifiers.jsonl` AND frozen `clinic_ops` closure verifiers, preserving `abstain` (`reward_valid=False`) trials rather than rescoring aborted runs as `0.0`, and failing closed on digest/prompt mismatch. Update/migrate ALL `scripts/` and `experiments/` callers directly onto `TaskDataset` + `RunBundle` within M2 (zero temporary compat shims, `NO-09`).
- **Artifact Contracts Produced**: `TaskDataset` (`"foundry-taskset/1"`) and `RunBundle` (`"foundry-run/1"`, `"foundry-trial/1"`).
- **Explicitly Out of Scope**: Per-task directory explosion (`NO-03`), Langfuse stack (`NO-05`), legacy `episodes.jsonl`/`tasks.jsonl` compat shims (`NO-09`).
- **Machine-Verifiable Acceptance Criteria**:
  1. Integration test proves swapping an alternate stub `TaskSampler` produces a valid `TaskDataset` consumed unchanged by `Runner`, `regrade`, `export`, and `diagnose`.
  2. `public/tasks.jsonl` physically excludes oracle/fault fields while instruction anti-leak guards still block leaked seed IDs.
  3. `verifier.py` emits typed `FailureCode`s directly; zero English-reason substring matching remains anywhere in `src/`, `scripts/`, or `experiments/`; frozen `clinic_ops` suite runs unchanged (`C-02`).
  4. `foundry run regrade` reproduces exact `reward`/`axes` on matching digests (for both `TaskDataset` and `clinic_ops`), preserves `abstain` (`reward_valid=False`), and fails closed when `env_digest` or `seed_digest` is tampered with.
  5. All callers across `src/`, `scripts/`, `experiments/`, `tests/` pass `make verify` with zero legacy `tasks.jsonl`/`episodes.jsonl` shims.
  6. Both M2 **Pre-Code Plan Audit** and **Post-Code Delivery Audit** issue `PASS`.
- **Plan Audit Verdict**: `PASS` (2026-12-06, `M2 Round-2 Pre-Code Plan Auditor` — Rev 2)
- **Delivery Audit Verdict**: `PASS` (2026-12-06, `M2 Round-3 Final Delivery Auditor`)

---

### M3 — Consumers, Unified 12GB Training Stack, Dataset Publishing, Generic `Scorecard` & Zero-Debt Closure *(CPU-only, done)*
- **Goal**:
  1. **Unified Lazy-GPU Core & Consumer Functions**: extract plain shared functions for lazy-GPU `qlora` (restoring `logit_scale/final_logit_softcapping` guards across all methods + explicit `fresh_sft` special-token unfreeze vs `dpo`/`grpo` bitwise freeze + `ensure_nofile_limit`) and `rollout` (no `BaseRLTrainer` class hierarchy, `C-11`); unify SFT, single canonical first-divergence DPO, and GRPO on shared helpers; add `foundry dataset publish` emitting clean HF/JSONL datasets with explicit split policy preventing silent OOD/dev bleed into training; replace hardcoded V2.2 paths in `summarize_gpu_results.py` with generic multi-arm `Scorecard` + structured `DeficitSpec` RSI orchestrator.
  2. **Complete Debt Deletion & Wheel Cleanup**: delete `experiments/grpo_rlvr.py` (retire `experiments/` cleanly and update `Makefile` + `tests/test_architecture_invariants.py`), delete duplicate `rsi/dataset.py` DPO exporter and obsolete cross-importing `scripts/*.py` glue, remove `"scripts"` and `"benchmarks"` from `pyproject.toml` wheel `packages`, eliminate all `order_ops`/`warehouse_ops` literals from `src/` & `scripts/` (incl. `bench_env_layer.py`), and drive ALL shrink-only coupling debt (`src->scripts`, `scripts->scripts`, cross-module `_private` `ImportFrom` + `Attribute` accesses) to **exact zero**.
- **Artifact Contracts Produced**: `DerivedDataset` (`sft`, `dpo`, `publish`), `Checkpoint` (`checkpoint.toml`), `Scorecard` + `DeficitSpec`.
- **Explicitly Out of Scope**: Live multi-hour 5090 jobs (`M4`), multi-node RL (`NO-06`), preserving deleted script/compat wrappers (`NO-09`).
- **Machine-Verifiable Acceptance Criteria**:
  1. Single `RunBundle` + `TaskDataset` fixture flows cleanly into all 5 consumers (`publish`, `sft`, `dpo`, `grpo` group encoding, `regrade`) and generic multi-arm `Scorecard`.
  2. Static AST audit across ALL code confirms: **1** masked logp fn (with `logit_scale`/`softcap` guards), **1** Qwen parser/rollout path, **1** DPO pair builder, **0** `src->scripts`, **0** `scripts->scripts`, **0** cross-module `_private` `ImportFrom` or `Attribute` accesses, **0** hardcoded training domain names across `src/` & `scripts/`, `import foundry_v2` loads zero GPU libs, and **0** `< 2`-impl `Protocol`/`ABC`.
  3. Unconditional pure-CPU fake-model unit tests (running without `torch`/`peft` skips) prove `fresh_sft` unfreezes `<tool_call>` while `dpo`/`grpo` freeze `trainable_tokens_delta`, and `sealed_ood`/`dev_holdout` fail closed in training/export/train-publish.
  4. Both M3 **Pre-Code Plan Audit** and **Post-Code Delivery Audit** issue `PASS`.
- **Plan Audit Verdict**: `PASS` (2026-12-07, `M3 Round-2 Pre-Code Plan Auditor` — Rev 2)
- **Delivery Audit Verdict**: `PASS` (2026-12-07, `M3 Round-2 Post-Code Delivery Auditor`)

---

### M4 — Pull-Mode `EpisodeSession` & External RL/SFT Trainer Interop (`verl`-Ready) *(CPU-only, done)*
- **Goal**:
  1. **Single Push/Pull Execution Kernel (`EpisodeSession`)**: Refactor `runner.py` so ONE shared `EpisodeSession` (`reset -> step -> finish | abstain`, context-managed) owns `FaultProxy`, `clock_utc` verification, JSON arg parsing & malformed write-tool poisoning, turn budget, exception-to-`DefectOwner` attribution, and `verify_reopened_episode`; turn push-mode `run_episode(...)` into a thin loop driving `EpisodeSession` (zero duplicated execution/verification logic, guaranteeing bit-for-bit push/pull parity).
  2. **Thread-Safe Pull-Mode Session Pool & `RunBundle` Recording (`rsi/session.py`)**: Provide 0-GPU `TaskSessionPool` (plus read-only `open_clinic_session_pool` over frozen `clinic_ops` via `clinic_adapter`, `C-02`) managing per-instance isolated temp SQLite+Workspace dirs, enforcing `C-08` split/policy-role isolation (`purpose="train"` fails closed on `dev_holdout`/`sealed_ood`/`sealed_ood_eval`/`SEALED_OOD_DOMAINS`), preserving `C-07` (`1.0 / 0.0 / None`, `reward_valid=False` for `abstain`), and optionally streaming finalized trials directly into a canonical `RunBundleWriter` (`seal_run()`).
  3. **Zero-Dependency `verl`-Compatible Interop (`rsi/verl_adapter.py` + CLI `foundry export verl-prompts`)**: Provide `export_verl_prompts(...)` emitting `verl`-compatible RL prompt JSONL (`data_source`, `prompt`, `tools`, `ability`, opaque `reward_model` task pointer with zero private verifier leakage, `extra_info`; failing closed on `sealed_ood`/`dev_holdout` leakage for `train` and marking `eval_only=True` for `dev_holdout`) plus thin `FoundryVerlAdapter` (`create`, `execute_turn`, `execute_tool`, `calc_reward`, `release`, `seal_run`) with ZERO `verl`/`ray`/`torch`/`pyarrow` dependencies in `src/foundry_v2/`.
- **Artifact Contracts Produced**: Pull-mode `EpisodeSession` / `SessionVerdict` runtime contract, `verl` RL prompt JSONL (`"foundry-verl-prompt/1"`), and canonical `RunBundle` emitted from external pull-mode rollouts.
- **Explicitly Out of Scope**: Importing or rewriting distributed RL (`verl`, `ray`, `deepspeed`, `vllm`, `NO-06`), modifying `benchmarks/clinic_ops/` (`C-02`), speculative multi-framework `BaseExternalTrainer` hierarchies (`C-11`, `NO-04`), GPU runs (`M5`).
- **Machine-Verifiable Acceptance Criteria**:
  1. Push/pull parity test proves `EpisodeSession` (`reset -> step -> finish | abstain`) produces bit-for-bit identical `EpisodeRecord`, `LedgerEntry`s, `VerificationAxes`, `failure_codes`, and `abstain` outcomes as push-mode `run_episode` on both a 2-plane `TaskDataset` (incl. `post_commit_drop`, `retry_same_turn`, malformed write JSON) and frozen `clinic_ops`.
  2. `TaskSessionPool` & `FoundryVerlAdapter` support concurrent isolated instances, preserve `C-07` (`abstain` -> `reward=None, reward_valid=False`), reject `sealed_ood`/`dev_holdout` when `purpose="train"` (`C-08`), and clean up temp workspaces on `release()`/`close()`.
  3. End-to-end pure-CPU simulated `verl` multi-turn rollout test consumes `foundry export verl-prompts` JSONL (verifying exact prompt parity with `EpisodeSession.reset()` and zero oracle/private field leakage), drives `FoundryVerlAdapter` (`create -> execute_turn/execute_tool -> calc_reward -> release -> seal_run`), and feeds the resulting `RunBundle` directly into `regrade_run_bundle`, `build_scorecard`, and `publish_dataset`.
  4. All existing M0–M3 invariant gates remain green (`import foundry_v2` loads zero GPU/verl/ray libs, every AST layer `<= 75%`, `FN_STMT_ALLOWLIST = {}`, zero coupling debt, `benchmarks/clinic_ops/` untouched), and both M4 **Pre-Code Plan Audit** and **Post-Code Delivery Audit** issue `PASS`.
- **Plan Audit Verdict**: `PASS` (2026-12-07, `M4 Round-3 Pre-Code Plan Auditor` — Rev 3)
- **Delivery Audit Verdict**: `PASS` (2026-12-07, `M4 Post-Code Delivery Auditor`)

---

### M5 — Remote RTX 5090 GPU Verification & End-to-End Pilot *(Blocked until GPU returns)*
- **Goal**: On the clean refactored codebase (`wsl5090` or equivalent GPU host), verify unified SFT, DPO, and GRPO `--vram-smoke-test`, run fresh clean-break SFT -> DPO -> GRPO (`p4_grpo_s0`, chunked to avoid desktop lag) + frozen `clinic_ops` / `dev_holdout` evals, and emit the unified multi-arm `Scorecard`.
- **Machine-Verifiable Acceptance Criteria**:
  1. All 3 `--vram-smoke-test`s exit `0` with BOTH `peak_vram_allocated_mb <= 12000.0` AND `peak_vram_reserved_mb <= 12000.0`; `trainable_tokens_delta` unfreezes in fresh SFT and stays bitwise frozen in DPO & GRPO.
  2. Unified multi-arm `Scorecard` renders SFT vs DPO vs GRPO on `dev_holdout` & frozen `clinic_ops` with zero `clinic_ops` modifications (`git diff 7df5e8c`).
  3. Both M5 **Pre-Code Plan Audit** and **Post-Code Delivery Audit** issue `PASS`.
- **Plan Audit Verdict**: *Not Started*
- **Delivery Audit Verdict**: *Not Started*
