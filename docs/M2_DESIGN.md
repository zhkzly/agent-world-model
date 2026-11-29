# M2 Converged Design Spec (V2.1 Reset: 100% Domain-Agnostic Funnel + Anti-Circular Verification)

**Milestone**: M2 — Domain-Agnostic Good Task Synthesizer (L1–L4) + Tiered Non-Circular Verification Funnel  
**Hard Code Budget**: Cumulative `src/foundry_v2/` **`<= 3,500 LOC`** (deleting the hardcoded 544-LOC `miner.py` and replacing it with `~320 LOC` generic `proposer.py` reduces core LOC and leaves `>= 1,500 LOC` headroom for M3+M4 under the `5,000 LOC` cap).  
**OOD Isolation Invariant**: M2 NEVER imports, reads, or touches `benchmarks/clinic_ops/`. `OpenAIChatDriver` wire format and `NEUTRAL_OUTPUT_SCHEMA` stay strictly frozen.

---

## 1. Why We Reset M2's `miner.py` (Empirical Course-Correction)

Our first M2 implementation proved `blueprint.py`, `screen.py`, and `diversity.py`, **but** independent audits (Antigravity `M2 Implementation Critic` + non-fast Codex `gpt-6.2-astra`) exposed a structural flaw: forcing a 0-LLM Python `miner.py` to interpret free-text policies caused Codex to hardcode domain-specific phrases and column names (`"active customer"`, `"for p1"`, `"on_hand"`, `"unit_price_cents"`, `"assignee_id"`).

**Literature & 3-Way Brainstorm Consensus** *(AWM, Agent-World, SWE-Smith/R2E-Gym, PROVE, AppWorld, tau2-bench)*:
- Environments expose **only** generic interfaces (`reset / tools / invoke / close` + `SpecPack` + SQLite snapshot).
- **Discovery/Proposal** MUST be **100% domain-agnostic LLM-driven ("大海捞针")** so it works unchanged on any unseen 4th domain.
- **Label Authority** MUST remain **non-circular**: Execution Grounding + Independent Spec-vs-Diff Blind Audit + Public-Only Teacher Witness + 0-LLM Unified Mutation Killer.
- **Anti-Hardcoding CI Gate**: A dedicated static test forbids domain-specific business words (`warehouse`, `helpdesk`, `ticket`, `shipment`, `refund`, `safety_floor`, `unit_price_cents`, `assignee`, `handoff`, etc.) anywhere under `src/foundry_v2/task_gen/`, and an unseen 4th domain (`library_ops`) runs through the exact same pipeline with zero code edits.

---

## 2. The 4-Stage Domain-Agnostic Funnel ("逐级筛选 + 逐层改善")

```text
Stage 0 (0 LLM)  : Generic Context Packer
                   SpecPack (policies, tools) + SQLite PRAGMA table_info/foreign_key_list
                   + stratified sample rows per table (distinct low-card values + min/max).
                   ZERO domain strings or column-name heuristics.
        │
        ▼
Stage 1 (LLM)    : Batched Scenario Proposal ("撒网") driven by SynthesisRequest / DeficitSpec
                   Proposes structured ScenarioRecipes across requested buckets/tiers:
                   - l1_direct, l2_chain, m1_fault_twin (auto-expanded to pre+post twins),
                     m2_boundary_twin (paired just_inside + must_refuse), l4_composite (2-3 writes).
                   Each recipe specifies: reset_clock_utc, target_calls (with {{$prev.field}} chaining),
                   public read_probes, expected_outcome (succeed/refuse), expected_policy_id,
                   target_entity_id (or query), and style-diverse neutral instruction.
        │
        ▼
Stage 2 (0 LLM)  : Black-Box Sandbox Grounding & Mechanical Compilation (kills ~45% cheaply)
                   Runs purely via ValidatedEnvironment(env_factory(work_db, seed_override)) + diff_sqlite:
                   1. Strict reset_obs["clock_utc"] == reset_clock_utc; read_probes leave zero DB diff.
                   2. Executes target_calls:
                      - succeed: all ok=True, non-empty diff <= union(tool.mutates_tables),
                        every newly written *_utc == reset_clock_utc; L4 net diff != empty/undo.
                      - refuse: ok=False with business error (not invalid_arguments/timeout), diff == ().
                   3. Auto-detects idempotency by replaying identical target_call on a scratch post_db:
                      if 2nd call returns ok=True with 0 diff -> exclude from m1_post_commit_drop!
                   4. Multi-reader observability & entity-bound recovery:
                      - Fault readback MUST match target root PK or inserted PK + changed column
                        (blocks unrelated aggregate tables like stock-only readback!).
                      - not_found error absence MUST bind FULL target entity PK in read args.
                      - Refusal collects ALL public read tools exposing decisive facts (incl.
                        cross-table preconditions as conjunctive evidence groups -> zero FN & zero FP!).
                   5. Compiles typed TaskBlueprint (RowMatch + AggregateCheck + WriteRule + ProcessSpec;
                      NO raw sql_invariant) + Static Prompt-Leak & Correct-ID Anti-Triviality pre-check.
        │
        ▼
Stage 3 (LLM)    : Independent Spec-vs-Diff Blind Audit (Anti-Circularity / Anti-Env-Bug Gate)
                   Batched single-turn judge seeing ONLY (SpecPack policy_text, tool contracts,
                   pre-state seed rows, instruction, reset_clock_utc, executed calls, observed diff/error).
                   NEVER sees service.py or proposer rationale.
                   Checks: (a) SpecPack truly requires succeed vs refuse(policy_id);
                   (b) observed state/value changes match policy obligations (catches buggy service.py!);
                   (c) instruction is unambiguous & publicly solvable.
                   Disagreements quarantined as env_spec_mismatch / spec_audit_reject.
        │
        ▼
Stage 4 (Mixed)  : Public-Only Teacher Witness + Optional 1-Shot Clarification + Unified Mutation Killer
                   1. Independent Teacher (OpenAIChatDriver, max 8 turns) sees ONLY public prompt/reset/tools.
                   2. If Teacher fails ONLY due to prompt ambiguity (never verifier weakness), allow
                      at most 1 surgical instruction clarification (re-running Stage 2/3/4 cleanly).
                   3. Narrowed Argument Provenance check + sft_eligible (max_tokens_seen <= 4096).
                   4. Unified 0-LLM Mutation Killer on passing witness:
                      - State revert + non-PK value perturbation + ALL L4 prefix skipped-subgoals (1..k-1)
                      - Same-table sibling row + unallowed column + other-table + zero-diff forbidden write
                      - Ledger mutations (drop reads, duplicate write, same-turn retry, wrong-key read)
                      - Output mutations (status, entity_id, policy_id)
                   5. 4D signature cap (<= 4, twins kept together) + disjoint entity/family 80/20 split.
```

---

## 3. Runtime & Verifier Hardening (Fixes All Astra & Critic Blockers)

1. **`src/foundry_v2/proxy.py`**: Record schema-invalid write attempts (`CONTRACT_INVALID_ARGUMENTS`) in `LedgerEntry` WITHOUT incrementing `_valid_counts` or `_commit_counts` -> blocks schema-invalid forbidden-write bypass on `must_refuse` tasks while preserving 100% of M0 `clinic_ops` tests.
2. **`src/foundry_v2/runner.py`**: Require exact `isinstance(reset_obs, dict) and reset_obs.get("clock_utc") == task.reset_start["clock_utc"]` when `clock_utc` is requested (reject missing/`None` clock).
3. **`src/foundry_v2/task_gen/blueprint.py`**:
   - Support multi-reader `must_refuse` (`decisive_read_fields` mapping `tool -> fields`, plus optional conjunctive precondition groups `required_fact_groups` so cross-table refusals require BOTH root precondition AND related-table decisive fact, while accepting any valid public read tool!).
   - Require FULL target entity key binding on `not_found` error absence in `pre_commit_drop`.
4. **`src/foundry_v2/task_gen/screen.py`**:
   - Test EVERY strict prefix `k in range(1, len(committed))` for L4 `state.skipped_subgoal.{k}`.
5. **`scripts/audit_tasks.py`**: Fix strict mypy errors (`uv run mypy src benchmarks scripts` -> 0 errors).

---

## 4. Exact File Layout (`src/foundry_v2/` Target `<= 3,500 LOC`)

```text
src/foundry_v2/
  proxy.py               # (+5 LOC) log schema-invalid write attempts in ledger without consuming fault counters
  runner.py              # (edit 1 line) strict reset_obs["clock_utc"] check
  task_gen/
    __init__.py          # public exports
    blueprint.py         # (~265 LOC) typed TaskBlueprint, conjunctive multi-reader refusal, key-bound absence
    proposer.py          # (~340 LOC) replaces 544-LOC miner.py: Stage 0 generic packer + Stage 1 batched LLM
                         #            proposer + Stage 2 generic sandbox grounder/compiler + Stage 3 Spec-vs-Diff auditor
    synthesizer.py       # (~95 LOC) optional neutral style rewrite / 1-shot instruction clarification + Prompt-Leak Guard
    screen.py            # (~275 LOC) Gate 1-4 + ALL-prefix L4 skipped-subgoal + unified mutation killer
    diversity.py         # (~125 LOC) 4D signature cap, family/entity-disjoint train/dev split, Clopper-Pearson, audit sampler
scripts/
  synthesize_tasks.py    # unified CLI supporting targeted/random SynthesisRequest & exact token accounting
  audit_tasks.py         # automated witness/mutation audit + spec-only blind packet export (mypy --strict clean)
tests/
  test_task_blueprint_and_mutations.py  # anti-gaming, key-bound not_found, schema-invalid refusal, L4 all-prefix, clock check
  test_task_synthesis_pipeline.py       # static anti-hardcoding check + unseen 4th domain (library_ops) E2E offline funnel test
```

---

## 5. V2.1 E2E-First Exit Gate (Before Moving Immediately to M3 RSI Loop)
1. `ruff check src benchmarks scripts tests` = 0 errors; `mypy src benchmarks scripts` = 0 errors; `pytest -v` = 100% pass; `git diff HEAD -- benchmarks/clinic_ops/` = empty.
2. Cumulative `src/foundry_v2/` **`<= 3,500 LOC`**.
3. **Static Anti-Hardcoding Test PASS** (zero domain-specific business words in `src/foundry_v2/task_gen/`) AND **Unseen 4th Domain (`library_ops`) Offline Test PASS** across all 5 buckets + L4.
4. **Live Pilot Verification**: Run `synthesize_tasks.py` on M1 bundles (`order_ops`, `warehouse_ops`, `helpdesk_ops`) producing verified, audited tasks across L1–L4 & all 5 buckets with zero domain hardcoding, then immediately launch M3 E2E RSI design & implementation!
