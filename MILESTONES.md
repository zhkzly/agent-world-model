# Foundry V2 Milestones & Mainline Ledger

**Plan Epoch**: `v1`  
**Constraint Anchor**: [`CHARTER.md`](CHARTER.md)  
**Active Milestone**: Idle *(M0–M5 complete; post-M5 Inbox eval next)*  
**Active Detour**: *(none — if set, include `Return to: <milestone>`)*  
**Hardware Note**: Remote RTX 5090 (`wsl5090`) is offline; `M5` executes on `desktop` (`RTX 3060 12GB`, satisfying `C-05` `<= 12,000 MB` VRAM budget).

---

## Active Roadmap

*(none — M0–M5 complete)*

---

## Inbox (Deferred Ideas & Interruptions)
*Log any mid-milestone request or scope change here BEFORE acting on it (`NO-08`).*

| Date | Request Summary | Conflicts with `C-*` / `NO-*`? | Decision | Status |
|---|---|---|---|---|
| 2026-12-06 | Dual Plan+Delivery audits (`C-12`) and pure clean-break zero-shim refactoring (`C-10`, `NO-09`) | None | Applied to `M0` (`CHARTER.md` + `MILESTONES.md`) | Done |
| 2026-12-07 | CPU-only Pull-Mode `EpisodeSession` & thin zero-dep `verl` interop while 5090 is offline | None (`NO-06` honored) | Inserted as `M4`; GPU pilot renumbered to `M5` | Done |
| 2026-12-07 | Adopt `mainline-workflow` in `foundry-v2-clean` (`AGENTS.md`, `CLAUDE.md`, folded `MILESTONES.md`) | None | Bound existing `CHARTER.md` + `MILESTONES.md` in place | Done |
| 2026-12-07 | After M5 completes, evaluate localhost OpenAI-compatible `gpt-6.2-sol` on frozen `clinic_ops` as a reference ceiling arm in the unified `Scorecard` | None (eval-only reference ceiling; `C-02`/`C-08` honored) | Queue after M5 (via `foundry eval clinic` -> merge into `Scorecard`) | Queued |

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

### M5 — Remote GPU Verification (`desktop` RTX 3060 12GB) & End-to-End Pilot *(done)*
- `[x]` Passed all 3 `<=12,000 MB` VRAM smokes (`SFT 7000.3`, `DPO 8210.4`, `GRPO 8422.2 MB`), verified `trainable_tokens_delta` unfreeze in `sft_r0` (L2 `1.4119`) & bitwise freeze in `dpo_r1`/`grpo_r1`, emitted 4-arm `Scorecard` (`clinic_ops` OOD: `base 0%`, `sft_r0 52.5%`, `dpo_r1 12.5%`, `grpo_r1 47.5%`; `regrade` `diff=0`, `clinic_ops` untouched) (`Plan Audit Verdict: PASS` 2026-12-07; `Delivery Audit Verdict: PASS` 2026-12-07).

---

## Superseded / Cancelled (Lessons & Reasons Only)
- *(none yet)*
