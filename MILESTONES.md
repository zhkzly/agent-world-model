# Foundry V2 Milestones & Mainline Ledger

**Plan Epoch**: `v1`  
**Constraint Anchor**: [`CHARTER.md`](CHARTER.md)  
**Active Milestone**: `M5` *(Pending GPU & M5 Pre-Code Plan Audit)*  
**Active Detour**: *(none — if set, include `Return to: <milestone>`)*  
**Hardware Note**: Remote RTX 5090 (`wsl5090`) is currently unavailable; `M0–M4` are 100% locally CPU-verified (`M5` activates once a GPU host returns).

---

## Active Roadmap

### M5 — Remote RTX 5090 GPU Verification & End-to-End Pilot *(Blocked until GPU returns)*
- **Goal**: On `wsl5090` (or equivalent 12GB+ GPU host), verify unified SFT, DPO, and GRPO `--vram-smoke-test`, run fresh clean-break SFT -> DPO -> GRPO (`p4_grpo_s0`, chunked to avoid desktop lag) + frozen `clinic_ops` / `dev_holdout` evals, and emit the unified multi-arm `Scorecard`.
- **Machine-Verifiable Acceptance Criteria**:
  1. All 3 `--vram-smoke-test`s exit `0` with BOTH `peak_vram_allocated_mb <= 12000.0` AND `peak_vram_reserved_mb <= 12000.0`; `trainable_tokens_delta` unfreezes in fresh SFT and stays bitwise frozen in DPO & GRPO.
  2. Unified multi-arm `Scorecard` renders SFT vs DPO vs GRPO on `dev_holdout` & frozen `clinic_ops` with zero `clinic_ops` modifications (`git diff 7df5e8c`).
  3. Both M5 **Pre-Code Plan Audit** and **Post-Code Delivery Audit** issue `PASS`.
- **Plan Audit Verdict**: *Not Started*
- **Delivery Audit Verdict**: *Not Started*

---

## Inbox (Deferred Ideas & Interruptions)
*Log any mid-milestone request or scope change here BEFORE acting on it (`NO-08`).*

| Date | Request Summary | Conflicts with `C-*` / `NO-*`? | Decision | Status |
|---|---|---|---|---|
| 2026-12-06 | Dual Plan+Delivery audits (`C-12`) and pure clean-break zero-shim refactoring (`C-10`, `NO-09`) | None | Applied to `M0` (`CHARTER.md` + `MILESTONES.md`) | Done |
| 2026-12-07 | CPU-only Pull-Mode `EpisodeSession` & thin zero-dep `verl` interop while 5090 is offline | None (`NO-06` honored) | Inserted as `M4`; GPU pilot renumbered to `M5` | Done |
| 2026-12-07 | Adopt `mainline-workflow` in `foundry-v2-clean` (`AGENTS.md`, `CLAUDE.md`, folded `MILESTONES.md`) | None | Bound existing `CHARTER.md` + `MILESTONES.md` in place | Done |

---

## Completed (Folded — Dual-Audited `PASS`)

### M0 — Governance & Structural Invariant Gates *(CPU-only, done — `f1cfdb0`)*
- `[x]` Pinned `CHARTER.md`, `MILESTONES.md`, `Makefile` lint/type gates, and `tests/test_architecture_invariants.py` (`Plan Audit Verdict: PASS` 2026-12-06; `Delivery Audit Verdict: PASS` 2026-12-06).

### M1 — Architecture Unblock, `EnvPackage` v1 & External `clinic_adapter` *(CPU-only, done — `c54b3ed`)*
- `[x]` Replaced physical-line caps with AST budgets, enforced `foundry-env/1` (`EnvPackage`), de-hardcoded env discovery, and mounted frozen `clinic_ops` externally (`Plan Audit Verdict: PASS` 2026-12-06; `Delivery Audit Verdict: PASS` 2026-12-06).

### M2 — `TaskDataset` (Swappable Sampler), `RunBundle` & Deterministic `regrade` *(CPU-only, done — `384ef82`)*
- `[x]` Shipped `foundry-taskset/1` (swappable `TaskSampler`), `foundry-run/1` (`RunBundle`), typed `FailureCode`s, and 0-LLM `foundry run regrade` across all callers (`Plan Audit Verdict: PASS` 2026-12-06; `Delivery Audit Verdict: PASS` 2026-12-06).

### M3 — Consumers, Unified 12GB Training Stack, `Scorecard` & Zero-Debt Closure *(CPU-only, done — `f408d13`)*
- `[x]` Unified lazy-GPU `train/` (`qlora`, `rollout`, `sft`, `dpo`, `grpo`), `foundry dataset publish`, generic `Scorecard`, retired `experiments/` & obsolete scripts, and drove all 5 coupling debt baselines to zero (`Plan Audit Verdict: PASS` 2026-12-07; `Delivery Audit Verdict: PASS` 2026-12-07).

### M4 — Pull-Mode `EpisodeSession` & `verl`-Ready Interop *(CPU-only, done — `870798e`)*
- `[x]` Unified push/pull `EpisodeSession`, added thread-affine `clinic_adapter`, thread-safe `TaskSessionPool` (`C-07`/`C-08`), zero-dep `FoundryVerlAdapter`, and `foundry export verl-prompts` (`Plan Audit Verdict: PASS` 2026-12-07; `Delivery Audit Verdict: PASS` 2026-12-07).

---

## Superseded / Cancelled (Lessons & Reasons Only)
- *(none yet)*
