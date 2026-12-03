# Foundry V2: Spec-Driven, Verifiable & Feedback-Steerable Agent Environment & Task Engine

## 1. Background & Core Problem

Training reliable multi-turn Tool-Use / Agentic RL models hits four coupled failures in existing approaches (Agent-World, AWM, PROVE, AppWorld, tau2-bench):

1. **Input & Traceability Gap**: Starting from a one-sentence natural-language Need + web search produces thin specs, brittle one-shot toy environments, few meaningful tools, and broken rule provenance ("where did this business rule come from?").
2. **Environment Generation Gap**: Hand-writing stateful environments (AppWorld / tau2) does not scale; conversely, blind one-shot whole-repo code generation from weak specs fails frequently and yields shallow CRUD toys.
3. **Good Task & Reliable Labeling Gap**: Pure LLM-as-a-Judge leaks reward hacking and noise, while V1's static `Atom/ForEach/If` enumeration + 4–6 LLM rollouts per task crushed throughput (~20 tasks/env), killed realism, and produced zero multi-step composite workflows.
4. **Feedback / Steerability Gap (RSI)**: Existing pipelines are open-loop waterfalls. When evaluation reveals a concrete model weakness (e.g., failing to verify state after tool timeout, missing policy exceptions, weak multi-hop retrieval) — or when a user explicitly asks for targeted scenarios — the pipeline cannot turn that diagnosis into targeted environment enrichment and task synthesis.

## 2. Core Mission & Positioning

> **Given a traceable specification pack (business PRD / Policy + API/MCP schema, optionally enriched by search) and an optional capability-gap or user prescription (`DeficitSpec`), Foundry V2 automatically builds (or mounts) real stateful executable environments, synthesizes complexity-tiered & structurally diverse "Good Tasks" with reliable low-cost deterministic verifiers, collects public/trusted-isolated trajectories with strict `1.0 / 0.0 / null(abstain)` causal attribution, and closes a single-GPU (`RTX 3060 12GB`) SFT/RL + feedback-driven synthesis loop.**

- **Primary Objective**: **Job-search flagship & real engineering usability** — a clean codebase within the budgets in Section 5, transparent tradeoffs, real executed metrics on a single RTX 3060 12GB, and strong interview defensibility.
- **Secondary Objective**: Maintain clean experimental discipline (zero leakage, independent held-out evaluation, matched-budget controls) so a paper remains viable later if empirical gains warrant it.

## 3. Five Core Questions Foundry V2 Must Answer With Real Evidence

| # | Question | Foundry V2 Architecture Answer |
|---|---|---|
| **Q1** | **What is the input & how is rule traceability preserved?** | Primary input is a versioned **Spec Pack** (Business PRD + Policy Rules + Tool/API/MCP Schema; web search is strictly optional enrichment for missing edge rules). Every requirement/policy clause carries a stable ID (`REQ-xx`, `POL-xx`) traced into environment code, task metadata, and verifier assertions. |
| **Q2** | **How do we reliably generate rich stateful environments?** | Dual-compatible runtime contract supporting both **(A) Automated Spec-to-Env Generation** (incremental: SQLite schema + rich world seeder -> grouped tool implementation -> cross-tool business-flow test-driven local repair, never blind one-shot whole-repo dumps) and **(B) Mounted Real/Independent Local Services** (used for engineering reuse and **strictly independent held-out OOD evaluation**). |
| **Q3** | **What makes a "Good Task", and how do we generate & label them at scale?** | See Section 4 (6-point Good Task Rubric, L1–L4 complexity ladder, 4D structural diversity). Verification uses **reopened persistent state assertions + universal SQLite table-level Collateral Diff Guard + minimal required process/output checks**, audited cheaply via **No-op gate + bounded Teacher witness + 0-LLM State-Diff Mutation & Spec-Only Near-Miss checks + per-mechanism-bucket human spot audit (`FP <= 5%`)**. |
| **Q4** | **How does user/evaluation feedback steer synthesis (RSI loop)?** | S3/runtime evaluation preserves all valid failure trajectories and 4-axis verification diagnostics. A **Failure Classifier** (or direct user command) emits a structured `DeficitSpec` specifying target failure mechanisms, fault/policy triggers, complexity tier, and quota — driving targeted environment patching/selection, boundary-state seeding, and constrained task synthesis. |
| **Q5** | **How do we prove the method works on a single RTX 3060 12GB?** | Three-tier empirical validation: (1) **Env-Gen metrics** (build pass rate, tool depth, rule-trace coverage, repair turns); (2) **Task/Verifier metrics** (throughput, L1–L4 spread, 4D unique rate, per-bucket FP/FN/abstain); (3) **Downstream RTX 3060 12GB QLoRA SFT -> RL metrics** (`Base -> SFT -> RL` plus matched-budget `Targeted RSI vs. Random Synthesis` evaluated on **completely independent held-out services** and public benchmarks like `tau2-bench` / `BFCL Multi-Turn`). |

## 4. The "Good Task" Standard (Interviewer & Production Rubric)

Every admitted task is measured against 6 concrete, non-handwavy criteria:

1. **Grounded in Real Persistent State**: Runs on real SQLite/filesystem state with rich seeded records (50–300 rows, realistic foreign keys, distractors, boundary values); target entities are verified to exist uniquely before task freeze.
2. **Publicly Solvable & Zero-Leak**: Natural business-language user instruction (never dumping raw internal JSON descriptors); operands must come from prompt, policy doc, reset context, or prior tool outputs (lightweight argument provenance check).
3. **Non-Trivial (Anti-No-op)**: Initial snapshot (no-op) and ungrounded refusal MUST fail verification (`False`).
4. **Tiered Complexity (L1–L4)**:
   - **L1 (<=10%)**: Single-tool read/write baseline.
   - **L2 (~35%)**: Multi-tool state chain (`Search -> Filter/Aggregate -> Multi-Write`) with dynamic ID discovery.
   - **L3 (~35%)**: Fault recovery & policy compliance (e.g., post-commit response drop idempotent state check, partial stock/resource failure recovery, policy-boundary refusal vs. just-inside-boundary execution).
   - **L4 (~20%)**: Coupled multi-subgoal workflows with global invariants (budget cap, rollback, zero collateral mutation).
5. **True Structural Diversity**: Measured via 4D signature `(tool_subgraph, read_write_pattern, mechanism_tag, model_pass_at_k_band)` — paraphrases and entity swaps collapse into the same bucket.
6. **Path-Open High-Fidelity Labeling**: Verifier evaluates 4 orthogonal axes after real connection close/reopen: `state_ok`, `collateral_ok` (universal diff outside declared write scope), `process_ok` (minimal required public evidence, e.g. inspecting state before refusing or after timeout), and `output_ok` (required factual/refusal fields). Multiple valid tool paths pass; `abstain (null)` strictly isolates infrastructure/provider/env/verifier defects from `reward = 0.0`.

## 5. Non-Negotiable Engineering Guardrails

- **Hard Code Budget.** The architecture check enforces these physical Python line limits and downward dependencies. The 5,000-line cumulative target below describes the V2 milestones.

  | Scope | Physical line limit |
  | --- | ---: |
  | `trust_core` (`runtime` and `task_spec` together) | 3,000 |
  | `env_gen` | 2,000 |
  | `task_gen_discovery` (all zero-LLM `task_gen/` modules excluding `verbalize.py`) | 2,000 |
  | `task_gen_live` (`task_gen/verbalize.py`) | 550 |
  | `rsi` | 1,000 |
  | `entrypoints` (`cli.py`, `__init__.py`, and the other package entry modules) | 300 |
  | `scripts` (all Python scripts, including GPU QLoRA training, evaluation, and benchmarks) | 2,000 |

  Scripts used 2,463 physical lines in Step 2 and 3,803 in V3.

- **No Premature Abstraction**: No universal DSL, no plugin registry, no multi-repo blind auditor theater, no unconsumed contracts.
- **Zero Self-Grading Illusion**: Environments generated by M1 are for **training/dev**; final evaluation MUST include at least one **completely independent held-out service** (independent author/schema/error taxonomy) plus external public benchmarks (`tau2-bench` / `BFCL Multi-Turn`).
- **12GB VRAM Honesty (`RTX 3060 12GB`)**: All training/eval scripts are engineered for single 12GB VRAM (`Qwen2.5-Coder-3B-Instruct` or `Qwen3-1.7B/4B` with 4-bit QLoRA + gradient checkpointing + sequential rollout/update).

## 6. Five-Milestone Empirical RSI Development Loop

Every milestone follows the exact same loop:
`Align Goal -> Multi-Agent Design Review (Codex gpt-6.2-astra + Independent Critic) -> Minimal Vertical Slice -> Real Executed Metrics + Multi-Agent Audit -> 10-min Meta-Retrospective (docs/retrospectives/M*.md)`.

- **M0 — Runtime Core, SpecPack Contract & Independent Held-Out Eval Benchmark (`<= 1,500 LOC`)**
  - Clean runtime (`types`, `snapshot` + universal SQLite Collateral Diff Guard, `proxy` for Fault/Policy injection, `episodes` with `1.0 / 0.0 / null` attribution, `verifier` 4-axis close/reopen harness + 0-LLM State-Diff Mutation helper, `runner` public/trusted loop + OpenAI-compatible & scripted drivers).
  - Clean **Spec Pack contract** (`spec_pack.py`: versioned PRD + Policy Clauses `POL-*` + Tool Specs + Schema hints + traceability anchors) that M1 will consume.
  - One **strictly independent, frozen Held-Out OOD Evaluation Service** (`clinic_ops` — Outpatient Clinic & Billing SQLite service + 24 paired Normal / M1-Post-Commit-Drop / M2-Policy-Boundary tasks) + baseline runner harness for RTX 3060 (`Qwen2.5-Coder-3B-Instruct`).
- **M1 — Spec Pack -> Automated Stateful Environment Generator (`Cumulative <= 2,700 LOC`)**
  - Given real business Spec Packs (e.g., E-Commerce `order_ops`, Warehouse/Inventory `warehouse_ops`, IT Helpdesk `ticket_ops`, optionally enriched by search), incrementally generate SQLite schema + rich World Seeder -> grouped tool implementations -> cross-tool business-flow smoke & invariant tests -> targeted local repair.
  - Real metrics: build pass rate across 3+ diverse Spec Packs, tool count/depth, rule-traceability coverage (`REQ-*`/`POL-*`), repair turns & API cost.
- **M2 — Good Task Synthesizer (L1–L4) + Tiered Low-Cost Verifier & Per-Bucket Audit (`Cumulative <= 3,700 LOC`)**
  - Execution-grounded skeleton-first task synthesis on M1-generated environments + Per-Task 4-axis verifier generation + No-op / Teacher / 0-LLM State-Diff Mutation / Spec-Only Near-Miss filtering + 4D diversity tracking.
  - Real metrics: 150–300 admitted tasks, throughput/cost vs. V1, L1–L4 spread, and **per-mechanism-bucket audit of 50 tasks (`FP <= 5%` per bucket)**.
- **M3 — RTX 3060 12GB Training + `DeficitSpec` RSI Feedback Loop & Matched-Budget OOD Proof (`Cumulative <= 4,500 LOC`)**
  - Implement `Failure Classifier` + steerable `DeficitSpec` CLI (both auto-diagnosed from failures and user-directed) feeding back into M1/M2.
  - Run single-GPU RTX 3060 QLoRA Verified SFT -> Online RL (GRPO/RFT with `abstain` fail-closed guard):
    - Vertical proof: `Base -> SFT -> RL` on M1 held-out tasks + external public benchmark (`tau2-bench` / `BFCL Multi-Turn` subset).
    - Controlled RSI proof: matched-budget `Targeted DeficitSpec Synthesis` vs. `Random Synthesis` (same generation & training token budget, multi-seed), evaluated on **frozen independent `clinic_ops`** + public benchmark.
- **M4 — Engineering Polish, Reproducibility CLI & Interview Defense Pack (`Cumulative <= 5,000 LOC`)**
  - End-to-end CLI, clean README/architecture diagrams, V1-to-V2 deletion postmortem, reproducible metric tables, and interview Q&A pack.
