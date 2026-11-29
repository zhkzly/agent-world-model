# Foundry V1 → V2 Deletion & Engineering Postmortem

**V1 baseline**: `/home/kelong/pycodes/foundry-s4-verified-agent-learning` (`24,527 LOC` across `src/agent_env_foundry/`, `15,825 LOC` in tests)  
**V2 clean rewrite**: `/home/kelong/pycodes/foundry-v2-clean` (`4,208 LOC` core across `src/foundry_v2/`, **82.8% reduction**, within the `<= 4,400 LOC` Make guard and `<= 5,000 LOC` `PROJECT.md` budget)

---

## 1. Why V1 Needed a Clean Rewrite

V1 accumulated four compounding architectural problems:

1. **Premature abstraction outran the end-to-end learning loop**: `task_foundry`, `foreach_foundry`, `if_foundry`, `batch_foundry`, `qualification_v2` (+ contracts/runner), and `semantics_wire` (+ `semantics_authoring`) reached `~8,442 LOC` (`5,943 LOC` for the 6 named files alone) while archived V1 logs show only small 20-candidate / ~3-admitted-task pools and zero executed GPU RL loops.
2. **Process theater instead of direct artifact checks**: Three-repo mutually-blind auditor choreography, web-crawl byte-hashing (`provenance.py`, `tree_manifest.py`), and nested qualification state machines (`qualification_v2.py` + `qualification_contracts.py` + `qualification_runner.py` = `2,694 LOC`) added ceremony without preventing domain-level verifier loopholes.
3. **Rigid static enumeration hurt scalability and diversity**: Enumerating Atom/ForEach/If combinatorics with repeated rollouts restricted throughput and made cross-domain policy contrast pairs expensive.
4. **Open-loop waterfall with no diagnostic feedback**: Held-out failures could not steer targeted synthesis requests or controlled paired baselines.

---

## 2. Explicit Deletion Ledger (V1 → V2, Plus Mid-V2 Course Correction)

| Deleted Subsystem | Origin | Exact V1 LOC | Why Deleted | What Replaced It in V2 (`LOC`) |
|---|---|---:|---|---|
| `task_foundry.py` (`1,575`) + `foreach_foundry.py` (`1,565`) + `if_foundry.py` (`640`) + `batch_foundry.py` (`929`) | **V1** | `4,709` | Brittle static Atom/ForEach/If combinatorics; small pools and high engineering overhead | Domain-agnostic 4-stage LLM+Sandbox funnel (`src/foundry_v2/task_gen/`: **`1,296 LOC`**) |
| `qualification_v2.py` (`872`) + `qualification_contracts.py` (`698`) + `qualification_runner.py` (`1,124`) + `assessment.py` (`839`) | **V1** | `3,533` | Over-engineered qualification state machine & contract sprawl | Single 3-stage fail-closed compiler gate (`src/foundry_v2/env_gen/qualify.py`: **`396 LOC`**) |
| `semantics_authoring.py` (`677`) + `semantics_wire.py` (`362`) + `verifier_author.py` (`581`) + `builder.py` (`467`) | **V1** | `2,087` | Custom semantic DSL + LLM-authored verifier code (circular grading risk) | Versioned `SpecPack` + incremental SQLite compiler (`spec_pack.py` + `compiler.py` + `ingest.py`: **`654 LOC`**) + declarative `RowMatch`/`AggregateCheck` verifier |
| `public_agent.py` (`836`) + `episode_batch.py` (`742`) + `learning_data.py` (`639`) + `verl_agent_loop.py` (`362`) + `episodes.py` (`551`) + `environment.py` (`325`) | **V1** | `3,455` | Duplicated runner/driver wrappers and prematurely coupled VeRL loop | Unified runtime (`runner.py` + `episodes.py` + `proxy.py` + `snapshot.py` + `verifier.py`: **`850 LOC`**) + QLoRA RSI package (`src/foundry_v2/rsi/`: **`562 LOC`**) |
| `provenance.py` (`307`) + `tree_manifest.py` (`68`) + `frozen_inputs.py` (`106`) + `project_identity.py` (`190`) + remaining V1 modules (`research.py`, `episode_runtime.py`, etc. = `10,072`) | **V1** | `10,743` | Web-crawl provenance & multi-repo ceremony | Lightweight SHA-256 `FREEZE.json` check (`scripts/eval_clinic.py`) + `foundry verify-freeze` (`cli.py`: **`52 LOC`**) |
| **`miner.py` (uncommitted 0-LLM draft)** | **Mid-V2 (M2 draft → V2.1 reset)** | *(~544 draft, never committed)* | Dual audits (`M2 Implementation Critic` + Codex `gpt-6.2-astra`) caught domain-specific prose regexes and column aliases creeping into 0-LLM Python | Replaced before `e94a91c` by domain-agnostic `proposer.py` (`screen.py` runs 0-LLM mutations) + static substring scan (`test_task_gen_contains_no_domain_hardcoding`) |

> Total V1 `src/agent_env_foundry/` verified sum: `4,709 + 3,533 + 2,087 + 3,455 + 10,743 = 24,527 LOC`.  
> Current V2 `src/foundry_v2/` verified sum: `1,264` (`src/foundry_v2/*.py`) + `1,086` (`env_gen/`) + `1,296` (`task_gen/`) + `562` (`rsi/`) = **`4,208 LOC`**.

---

## 3. Real Engineering Bugs Caught & Fixed Across M0 → M3

1. **Fault counter conflation & verifier gaming (`M0`, before freeze `7df5e8c`)**:
   - *Symptom*: Early pre-freeze drafts risked conflating invalid-argument calls or rejected business calls with fault triggers, plus verifier edge holes around turn ordering, ID prefixes, and prompt hints.
   - *Fix*: Separated `_valid_counts` and `_commit_counts` in `src/foundry_v2/proxy.py`, tightened `src/foundry_v2/verifier.py`, and froze 9 adversarial failure trajectories across 7 regression tests in `tests/test_proxy_and_verifier_gaming.py`.
2. **M1 grounding & rejection purity holes (`M1`, `f2513dc`)**:
   - *Symptom*: Initial `verify_grounding` missed multi-threshold swaps (`<= 500` → `<= 5000`), symbolic comparators (`>= clock_utc`), and unit swaps (`days` → `hours`); business rejections (`ok=False`) could leave partial DB diffs; Stage-3 repair did not re-run `qualify_stage2`.
   - *Fix*: Hardened `ingest.py` grounding checks, blocked any DB mutation on `ok=False` in `qualify.py`, enforced 100% write-tool paired pre/post-commit drop distinguishability, and required post-Stage-3 Stage-2 re-verification.
3. **Domain hardcoding drift in M2 draft (`M2 → V2.1`, `e94a91c`)**:
   - *Symptom*: Attempting 0-LLM policy parsing in an uncommitted `miner.py` draft produced domain-specific regexes across `order_ops`/`warehouse_ops`/`helpdesk_ops`.
   - *Fix*: Scrapped `miner.py` before commit, implemented the 4-stage domain-agnostic funnel (`proposer.py` + `screen.py` mutation killer) + `test_task_gen_contains_no_domain_hardcoding`, and verified 1-shot generalization on unseen `specs/library_ops.md` (`18` tasks in V2.1, `28` in V2.2) with zero core edits.
4. **Multi-hop FK & empty-table omissions in `relevant_seed_rows` (`V2.1 → V2.2`, `e94a91c`, `7137a47`)**:
   - *Symptom*: Blind Stage-3 auditor legitimately rejected valid `order_ops` and `warehouse_ops` candidates as `ambiguous` / `env_spec_mismatch` because empty child tables (`shipments=[]`) and grandparent FK rows (`transfers -> stock -> warehouses`) were missing from `pre_state`.
   - *Fix*: Preserved empty table keys and added upward transitive parent FK traversal in `src/foundry_v2/task_gen/diversity.py`.
5. **Cross-batch proposal repetition & batch truncation (`V2.2`, `cb88c17`, `a6fe4b3`)**:
   - *Symptom*: Stateless proposer with `batch_size=8` repeatedly targeted early seed rows and truncated completions on verbose models (`gpt-6.2-sol-fast`).
   - *Fix*: Reduced `batch_size=4`, widened completion cap, injected anti-duplication context (`already_tried_scenarios`, `remaining_quotas_by_bucket`, `excluded_entities`), widened `stratified_sample` 10 → 25 rows, and invoked `gpt-6.2-astra` explicitly for live V2.2/R1 synthesis runs (CLI default remains `gpt-6.2-sol-fast` unless `--proposal-model` is passed).
6. **Multi-domain targeted filter dropping sibling domains (`V2.2`, `9ed29ed`)**:
   - *Symptom*: Global `target_policies`/`target_write_tools` derived from failing dev domains caused `helpdesk_ops` (which had 0 dev tasks, 18 grounded candidates) to lose candidates in targeted multi-domain runs (`30` `target_filter` rejections across domains in `v22_rsi_r1`).
   - *Fix*: Intersected `target_policies` and `target_write_tools` with each bundle's own catalog in `scripts/synthesize_tasks.py`. (Note: the saved `v22_rsi_r1` synthesis manifest predates `9ed29ed`.)
7. **Qwen2.5-Coder-3B `<tool_call>` Token Embedding Fix (`V2.2`, `fa679ce`, `6a21298`)**:
   - *Symptom*: An initial frozen-embedding 4-bit QLoRA pilot collapsed to `<|im_end|>` responses despite dropping training loss, while unadapted Base scored `0/40` on `clinic_ops` by emitting non-tool JSON immediately.
   - *Diagnostic & Fix*: Session weight inspection indicated untrained `<tool_call>` / `</tool_call>` vectors (`151657`/`151658`) colinear with `<|im_end|>` (`151645`). We unfroze `[151657, 151658]` via PEFT `trainable_token_indices` with `--token-lr 5e-3` in `scripts/train_qlora_3060.py`. The saved `.artifacts/v22_gpu/` evaluation establishes Base (`0.00%`, 0/40) → R0 (`45.00%`, 18/40) for the full checkpoint rather than isolating `--token-lr` via a separate ordinary-QLoRA ablation.

---

## 4. Core LOC Discipline Across Milestones

| Milestone | Commit | Core `src/foundry_v2/` LOC | Make Guard / Roadmap Cap | Key Addition |
|---|---|---:|---|---|
| **M0** | `7df5e8c` | `1,162` | `<= 1,500` roadmap | Runtime core, `SpecPack`, collateral diff guard, frozen 40-task `clinic_ops` |
| **M1** | `f2513dc` | `2,279` | `<= 2,300` M1 / `<= 2,700` roadmap | Incremental Spec-to-Env compiler, grounding checks, 3-stage fail-closed gate |
| **M2 + M3 (V2.1)** | `e94a91c` | `4,133` | `<= 4,150` M3_V21 / `<= 4,500` roadmap | 100% domain-agnostic `task_gen/` funnel + `rsi/` package |
| **M4** | `b0a9e48` | **`4,208`** | **`<= 4,400` Make guard (`192` headroom) / `<= 5,000` roadmap (`792` headroom)** | Anti-dup & transitive FK fixes + 52-LOC `foundry` CLI |
