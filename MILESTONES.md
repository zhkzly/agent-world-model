# Foundry V2 Milestones & Mainline Ledger

**Plan Epoch**: `v2`  
**Constraint Anchor**: [`CHARTER.md`](CHARTER.md)  
**Active Milestone**: `M8b` *(Queued)*  
**Active Detour**: *(none — if set, include `Return to: <milestone>`)*  
**Hardware Note**: Remote RTX 5090 (`wsl5090`) is offline; `M5`/`M8a` execute on `desktop` (`RTX 3060 12GB`, satisfying `C-05` `<= 12,000 MB` VRAM budget).

---

## Active Roadmap

### M8b — Multi-Domain Full Training Loop (`--live` Teacher SFT + External TRL/veRL + Dual OOD Scorecard) *(Queued)*
- Scale to 6–8 non-isomorphic domains (250–400 tasks), `--live` Teacher SFT -> `integrations/trl` (or `integrations/verl`) DPO/GRPO, evaluated on frozen `clinic_ops` + M7 frozen OOD domain with `regrade diff=0`.

---

## Inbox (Deferred Ideas & Interruptions)
*Log any mid-milestone request or scope change here BEFORE acting on it (`NO-08`).*

| Date | Request Summary | Conflicts with `C-*` / `NO-*`? | Decision | Status |
|---|---|---|---|---|
| 2026-12-06 | Dual Plan+Delivery audits (`C-12`) and pure clean-break zero-shim refactoring (`C-10`, `NO-09`) | None | Applied to `M0` (`CHARTER.md` + `MILESTONES.md`) | Done |
| 2026-12-07 | CPU-only Pull-Mode `EpisodeSession` & thin zero-dep `verl` interop while 5090 is offline | None (`NO-06` honored) | Inserted as `M4`; GPU pilot renumbered to `M5` | Done |
| 2026-12-07 | Adopt `mainline-workflow` in `foundry-v2-clean` (`AGENTS.md`, `CLAUDE.md`, folded `MILESTONES.md`) | None | Bound existing `CHARTER.md` + `MILESTONES.md` in place | Done |
| 2026-12-07 | After M5 completes, evaluate localhost OpenAI-compatible `gpt-6.2-sol` on frozen `clinic_ops` as a reference ceiling arm in the unified `Scorecard` | None (eval-only reference ceiling; `C-02`/`C-08` honored) | Completed: 40/40 (100.00% Pass@1, regrade diff=0) merged into 5-arm Scorecard | Done |
| 2026-12-08 | Full-repo de-handrolling & deduplication before GPU experiments (approved by user) | None (`C-02`/`C-03`/`C-04`/`C-10` intact) | Inserted as `M7.5` (Packages 1, 2, 4); Package 3 (`trl`/`transformers`) folded into `M8a` | Done |
| 2026-12-08 | Route A decoupling, retire premature RSI loop & aggressive clean-break constraint (approved by user) | Updates §1/§2/§3.4-3.5/`C-04`/`C-06`/`C-08`/`C-09`/`C-10`/`NO-07` | Recorded `CHARTER.md` §6 Amendment + folded into `M8a` | Done |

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

### M6 — Low-Barrier `EnvGen` (Stage 0a/0b), Capability Fixes & End-to-End Timeouts *(done)*
- `[x]` Unbound Stage 0a verbatim `PolicyClause` grounding from Stage 0b compiler-derived shell lowering (`EntitySpec.source_ref=None`, `CHARTER.md` §6 Amendment), added pre-Stage-3 1-round `shell_heal`, Stage 1 PK/FK rekeyability & workspace list-object validation, `loader.py` capability disambiguation, `admission.py` isolated-refusal `hop_depth`, and end-to-end `--timeout` (`240s`); both unmodified rough probes (`p1`, `p2`) passed `foundry build-env` one-shot (`qualified=true`, `report.json` `127`/`125` lines) + 0-LLM `foundry v4-discover` (`6`/`5` tasks, `split_leakage=0`), with all 448 offline tests + 75% AST caps + `C-02` `clinic_ops` freeze green (`Plan Audit Verdict: PASS` 2026-12-08; `Delivery Audit Verdict: PASS` 2026-12-08).

### M7 — `foundry spec-audit` (`rsi/`), Entry A/C, Generic `sealed_ood` & M6 Follow-Ups *(done)*
- `[x]` Added offline 0-LLM/0-GPU 4-gate `spec-audit` (`spec_audit.py`), flat `archive.jsonl`, Entry A (`slice`) & Entry C (`niche`), `foundry seal-ood` + generic fail-closed `sealed_ood`/`sealed_ood_eval` `C-08` isolation across `run_bundle`/`task_spec`/`rsi`/`train`, and M6 follow-ups (`discovery.py`, `loader.py`, `compiler.py`, `explore.py`, `boundaries.py`, `audit.py`); real rough probes `p1`/`p2` lifted to `3/3` write tools (`13`/`17` tasks, `1`/`3` boundary twins, `coverage 0.9145`/`0.8482`), `spec-audit` 4/4 PASS (`p2` novelty `0.789`), `seal-ood` + `regrade diff=0`, `452 passed, 4 skipped`, all 9 AST layers `<= 75%` caps, `C-02` `clinic_ops` untouched (`Plan Audit Verdict: PASS` 2026-12-08 Round-3; `Delivery Audit Verdict: PASS` 2026-12-08 Round-2).

### M7.5 — Full-Repo De-Handrolling, Deduplication & Typed CLI (`pydantic` + `tomli-w` + `typer`) *(CPU-only, done)*
- `[x]` Replaced hand-rolled dataclass wire codecs/TOML renderers across `types`/`run_bundle`/`spec_pack`/`proxy`/`snapshot`/`task_spec`/`env_gen/loader`/`rsi/{checkpoint,diagnose}` with `@with_config(WIRE_CONFIG)` + `validate_wire` + `dump_toml` (`pydantic==2.13.4`, `tomli-w==1.2.0`), completed 5 clean-break deduplications (`sha256_file`/`reject_symlink`/`parse_sha256_manifest`/`{read,write}_jsonl`, `episode_rates`, `complete_chat_json`, `to_cuda_tensors`/`cuda_peak_vram_mb`), and migrated all 10 `argparse` CLI modules to `typer==0.27.2` via `rsi/cli_util.py`; `production` AST `11180->11020` (`entrypoints 325->242`, `train 1335->1261`, `trust_core 2990`, all 9 layers `<= 75%` caps), `ruff`/`mypy` 69 files clean, `456 passed, 4 skipped`, `C-02` `clinic_ops` untouched (`Plan Audit Verdict: PASS` 2026-12-08 Round-4; `Delivery Audit Verdict: PASS` 2026-12-08).

### M8a — Route A Decoupling, `integrations/` & RTX 3060 TRL Verification *(done)*
- `[x]` Deleted `src/foundry_v2/{train,rsi}/` (`0` shims), decoupled 5 core components + statically gated `integrations/{trl,verl,llamafactory}/`, shipped Bugfix #1 (`Fraction` `max_refusal_share=0.4`: `dpo_derived` `11` rows `4/11=0.3636`, `sft_derived` `37` rows) & Bugfix #2 (`scorecard.py` cross-stage `max_steps` + `CheckpointMeta.framework`, all `lineage_matched=true`), and fixed TRL 1.19/PEFT `.bias` + `.ref` dtype interop; verified `desktop` RTX 3060 `sft_trl_r0` (`24/24`, VRAM `6802.0/6912.2 MB`, `loss=0.179575`) -> `dpo_trl_r1` (`12/12`, `step0_ref_max_diff=0.0`, VRAM `7914.7/8476.7 MB`, tokens frozen) -> `grpo_trl_r1` (`8/8`, `32` eps, `step0_ref_max_diff=0.0`, VRAM `6727.1/6952.1 MB`, tokens frozen), dual `eval` (`dev` `base 0%->sft 30%->dpo 20%->grpo 30%`; `clinic_ops` `base 0%->sft 45%->dpo 45%->grpo 40%` w/ `m2_must_refuse 50%`), `regrade diff=0` (`6/6`), and exports (`verl` `37`, LLaMA-Factory SFT `37`/`DPO 1`); `make verify` clean (`ruff`/`mypy` 72 files, `429 passed, 2 skipped` local + `159 passed, 0 skipped` on `desktop`, `production` AST `9507`, `integrations` `733/1500`, `C-02` `clinic_ops` untouched; `Plan Audit Verdict: PASS` 2026-12-08 Round-3; `Delivery Audit Verdict: PASS` 2026-12-09).

---

## Superseded / Cancelled (Lessons & Reasons Only)
- *(none yet)*
