# Foundry V2 Engineering Charter

> Single source of truth for mission, component quality bars, non-negotiable constraints (`C-*`), negative space (`NO-*`), and anti-drift governance. Any new request conflicting with this Charter MUST cite the exact constraint ID and obtain explicit user approval before modifying code or waiving rules.

## 1. Mission & Positioning (Option B)
Build an end-to-end **Spec-driven, verifiable, feedback-steerable Agent Environment, Task, Trajectory, Training & RSI Factory** executable locally on CPU (`SQLite + WorkspaceFS`, no Docker) and trainable/evaluable on a single `12GB` GPU.
Clean-break refactoring of internal code and demo pipelines is authorized (`C-10`) to optimize structure, EXCEPT where `benchmarks/clinic_ops/` (`C-02`) and behavioral anti-gaming invariants apply.

## 2. Core Architectural Principle (`C-01`: Artifact-Contract Swappability)
Stages communicate strictly through immutable, self-describing on-disk artifacts (`EnvPackage -> TaskDataset -> RunBundle -> DerivedDataset/Checkpoint -> Scorecard/DeficitSpec`). Replacing a stage implementation — especially **Task Sampling**, **Env Builder**, **Trainer (SFT/DPO/GRPO)**, or **Diagnoser** — MUST require zero edits to neighboring stages when the artifact contract holds.

## 3. Component Quality Bars (Good / Bad / Must Not Do)
1. **Env Generation (`EnvPackage`)**:
   - **Good**: Verbatim spec grounding (`source_ref` + quotes + bounds); 100% deterministic double-seed & `reset(clock)`; FK-coupled state + natural-key distractors + public reachability; zero-diff rejection purity (`ok=False`); 100% write-tool paired `pre/post_commit_drop` readback; counterfactual rekey/doc sensitivity.
   - **Bad**: Shallow CRUD toys; prompt-leaked IDs; dirty writes on errors; bundled verifier/oracle inside agent-facing env.
   - **Must Not Do**: Docker containers, distributed microservices, custom rule DSLs (simple envs use `api`; complex 2-plane envs use `codex` under one `EnvPackage` contract).
2. **Task Sampling & Verification (`TaskDataset`)**:
   - **Good**: Uniquely grounded in real state; strict public closure & zero internal ID leakage; anti-no-op (`oracle=1, nop=0`); path-open (`variant=1`) + 100% 0-LLM single-point mutation kills; true 4D structural diversity + paired policy twins (`just_inside`/`must_refuse`) & fault twins (`pre`/`post_commit_drop`); informative gradient without unsolvable cliffs or hidden-rule fake discrimination.
   - **Bad**: Paraphrase bloat; ID leaks; brittle single-path checks; missing collateral diff guards; gateway redactions (`[邮箱]`/`[密钥]`) or overlength truncation.
   - **Must Not Do**: LLM-authored per-task Python test scripts (`verifier_author`), LLM-as-Judge replacing state checks, or exploding tasks into 200 per-task directories (export read-only if needed).
3. **Execution, Trajectories & Detached Verification (`RunBundle` + `Verifier`)**:
   - **Good**: Facts separated from verdicts; tokenizer-neutral OpenAI `messages` + provenance digests + structured `failure_codes`; 3-way attribution (`1.0 / 0.0 / null` with `reward_valid=False` isolating infra/API faults); deterministic 0-LLM `regrade` failing closed on digest mismatch; strict version separation.
   - **Bad**: Divergent JSONLs across scripts; regex/substring guessing over English reasons; counting infra crashes as `0.0`; model-locked raw token storage.
   - **Must Not Do**: Langfuse 6-service/ClickHouse stack, distributed OTel span stitching, or mandatory per-trial `final.db` disk copies (`--save-states` optional).
4. **Consumers & 12GB Training (`Publish / SFT / DPO / GRPO`)**:
   - **Good**: Single `RunBundle` + `TaskDataset` feeds 5 consumers cleanly (`publish`, `sft`, single canonical first-divergence `dpo`, `grpo`, `regrade`); one lazy-GPU `qlora` core (`logit_scale/softcap` guards, explicit `fresh_sft` special-token unfreeze vs `dpo/grpo` bitwise freeze, `RLIMIT_NOFILE`); one shared `rollout` driver; zero top-level GPU imports in `src/`.
   - **Bad**: Duplicated trainers with bug drift; unchecked shadow directories (`experiments/`); OOD leakage into training/export.
   - **Must Not Do**: Multi-node FSDP2/DeepSpeed or speculative `BaseRLTrainer` inheritance trees (share plain functions).
5. **Evaluation, Diagnosis & RSI (`Scorecard` + `DeficitSpec`)**:
   - **Good**: Strict 3-split isolation (`train / dev_holdout / sealed_ood`); generic lineage-bound multi-arm `Scorecard` (`overall`, per-bucket, `OverRef`, `ForbidWr`, twin pairs, McNemar + clustered bootstrap CI); structured `failure_codes` driving `DeficitSpec`.
   - **Bad**: OOD leakage into diagnosis/training; hardcoded run paths; mixing scores across versions or unmatched budgets without flagging.
   - **Must Not Do**: RSIHub 7-stage/9-interface meta-evolution plugin registries.

## 4. Constraint Ledger (`C-01..C-12`) & Negative Space (`NO-01..NO-09`)
- `C-01` **Contract Swappability**: Stages decouple strictly via on-disk artifact contracts (Task Sampling swappable without editing consumers/env).
- `C-02` **Frozen OOD Benchmark**: Never modify `benchmarks/clinic_ops/` (`7df5e8c`, `FREEZE.json`, `spec_pack_digest`); verify with `foundry verify-freeze`.
- `C-03` **0-LLM Trust Core**: `runtime`, `task_spec`, `env_gen/mechanism_graph.py`, and 0-LLM `task_gen/*` never import LLM/GPU providers.
- `C-04` **CPU Isolation**: `import foundry_v2` loads zero GPU libs (`torch`, `transformers`, `peft`, `bitsandbytes`, `safetensors`, `vllm`); zero top-level GPU imports in `src/`.
- `C-05` **12GB Hardware Hygiene**: GPU paths enforce `<= 12,000 MB` VRAM budget and `RLIMIT_NOFILE >= 16384`.
- `C-06` **`<tool_call>` Dual Mode**: `fresh_sft` explicitly unfreezes `<tool_call>` tokens; `dpo` and `grpo` keep `trainable_tokens_delta` bitwise frozen.
- `C-07` **Strict Causal Attribution**: Maintain `1.0 / 0.0 / null` (`reward_valid=False` for `abstain`), excluding infra faults from `0.0` failure stats/RL.
- `C-08` **Split Isolation**: `sealed_ood` (`clinic_ops`) and `dev_holdout` NEVER enter SFT/DPO/GRPO training; `sealed_ood` NEVER enters `DeficitSpec`.
- `C-09` **No Unchecked Shadow Code**: Every active tree is statically gated (`ruff` across `src/benchmarks/scripts/experiments/tests`; `mypy --strict` across `src/benchmarks/scripts/experiments`; AST architecture & invariant gates closing shadow escape hatches).
- `C-10` **Pure Clean-Break Refactor (Zero Legacy Shims)**: Delete obsolete internal code, flat-layout fallbacks, version sniffers, duplicate exporters, and legacy script wrappers outright — keep zero compatibility layers for retired internal code/formats; ONLY frozen `benchmarks/clinic_ops/` (`C-02`) stays untouched.
- `C-11` **Anti-V1 Minimalism**: Prefer plain functions and flat data contracts; reject `< 2`-impl `Protocol`/`ABC` abstractions and unconsumed config fields.
- `C-12` **Dual Independent Subagent Audit (Plan + Delivery)**: Every milestone MUST pass BOTH a clean-context read-only **Pre-Code Plan Audit (`PASS`)** before coding starts AND a **Post-Code Delivery Audit (`PASS`)** against `CHARTER.md` and `MILESTONES.md` before closing/committing.

- `NO-01` No Docker-per-trial containers.
- `NO-02` No LLM-written per-task verifier Python scripts or LLM-as-Judge state grading.
- `NO-03` No 200-directory internal task explosion.
- `NO-04` No generic plugin registries / multi-interface DAG / meta-evolution frameworks (V1 bloat).
- `NO-05` No Langfuse 6-service / ClickHouse / distributed OTel stack.
- `NO-06` No multi-node distributed RL rewrites.
- `NO-07` No hardcoded training domain names in core/task/train layers (`SEALED_OOD_DOMAINS` in `diagnose` / policy-role guard only).
- `NO-08` No silent constraint waivers when interrupted by new requests.
- `NO-09` No backward-compatibility shims or multi-version fallback sniffers for retired internal code/formats.

## 5. Anti-Drift Interruption & Amendment Protocol
- Mid-milestone discussions do not mutate active scope; new feature/change requests are logged to `MILESTONES.md` `Inbox` first with explicit schedule choice (`interrupt & snapshot` vs `queue next milestone`).
- Waiving any `C-*` or `NO-*` rule requires recording the reason and date in an Amendment block below after explicit user approval.

## 6. Amendments
- **2026-12-08 (M6 — Compiler-Derived Entities on Schema-Free Docs, approved by user)**: Clarifies §3.1 verbatim spec grounding. Every `PolicyClause` remains 100% strictly verbatim-grounded (`source_ref` + `source_quotes` + numeric/symbolic/unit bounds). Only when raw source documents omit SQL table declarations may Stage 0b synthesize `EntitySpec` with `source_ref=None` and `source_quotes=()` explicitly marking compiler-derived schema (never fabricating fake source quotes); `PolicyClause` grounding and `C-02` frozen `clinic_ops` `spec_pack_digest` remain strictly unchanged.
