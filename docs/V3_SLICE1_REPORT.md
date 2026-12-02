# Foundry V3 Slice-1 Report: 2-Plane Automated Environments, Outbound MCP & Evidence-First Long-Horizon Task Discovery

**Branch**: `v2-clean-foundry` (`/home/kelong/pycodes/foundry-v2-clean`)  
**Target Domain Slice**: `order_ops_v3` ([specs/order_ops_v3.md](../specs/order_ops_v3.md)) vs Legacy V2 `order_ops`  
**Core Source Size**: **`4,996 LOC`** under `src/foundry_v2/` (`<= 5,000 LOC` limit enforced by `Makefile`)  
**Frozen OOD Guard**: `benchmarks/clinic_ops/` untouched vs `7df5e8c` (`FREEZE.json` SHA-256 `62f43f3f810c43d227fab460e882466c2bf3b2de64cf7b323cf5f19fffd45502`, `40` tasks)

---

## 1. Architecture Summary

Foundry V3 Slice-1 upgrades Foundry V2 across a single end-to-end vertical slice while preserving the M0–M4 frozen OOD benchmark and strict core line-count budget:

1. **Automated 2-Plane Environment Generation (`SQLite + WorkspaceFS`)**: Codex CLI (`gpt-6.2-sol`) compiles `specs/order_ops_v3.md` into modular generated code (`tools_read.py`, `tools_write.py`, `service.py`, `seeder.py`, `schema.sql`, `seed_workspace/`) gated by 4 host-enforced checks (`seed_and_runtime`, `public_discovery`, `hidden_sensitivity`, `business_flows`).
2. **Layered Runtime Release (`Core + Outbound stdio MCP`)**: In-process Layer-0 Core (`1.32 ms` warm reset median, `5,463.8 calls/s`) powers fast episode rollouts/pruning, while Layer-1 `foundry serve-mcp` ([server.py](../src/foundry_v2/mcp/server.py)) exposes public business tools cleanly over newline-delimited JSON-RPC stdio (hiding `reset`/`snapshot`/`diff`/`faults`/`reward` and stripping schema `examples`).
3. **Evidence-First 6-Stage Long-Horizon Discovery** ([synthesize_v3_tasks.py](../scripts/synthesize_v3_tasks.py)): Pre-declares item/document obligations (`CoverageCell`) across 3 domain-agnostic archetypes, grounds from 0-LLM backward discovery graphs and workspace files, explores via pure public interfaces, minimizes via 0-LLM `prune_witness` with fresh-reset dynamic ID rebinding, synthesizes instructions *last* under 0-LLM natural-attribute uniqueness and ID-leak checks, and admits only tasks passing blind Teacher rollout (`9 gpt-6.2-sol + 3 gpt-6.2-astra`, `max_turns=16`), 100% 0-LLM 2-plane mutations, blind `gpt-6.2-astra` Spec-vs-Diff audit (per-task provenance recorded in `v3_manifest.json`), gateway redaction guards (`_REDACTED`), and exact Qwen2.5-Coder-3B tokenizer length (`<= 3,750` tokens).
4. **Long-Sequence RTX 3060 12GB Training Support** ([train_qlora_3060.py](../scripts/train_qlora_3060.py)): Adds masked-only `lm_head` cross-entropy (`masked_causal_lm_loss`, guarding softcap/logit scaling and all-ignored FP16 stability) + `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` alongside gradient checkpointing so the longest `3,712`-token V3 sequence (and earlier `3,748`-token pre-purge sequence) fits on a single `12 GB` RTX 3060.

---

## 2. Before vs. After Comparison (`order_ops` V2 vs. `order_ops_v3` V3)

Comparison metrics below are measured directly by `compare_public_closure` in `.artifacts/v3_slice1/order_ops_v2_baseline.json` and live discovery metrics in `.artifacts/v3_slice1/order_ops_v3_tasks/v3_manifest.json`:

| Dimension | Legacy V2 `order_ops` | V3 Slice-1 `order_ops_v3` |
|---|---:|---:|
| Public Tools (Read / Write) | `9` (`5` read / `4` write) | **`15`** (`9` read / `6` write) |
| Seed SQLite Rows (`6` Tables) | `74` | **`411`** (`22` customers, `107` orders, `214` items, `56` shipments, `6` refunds, `6` refund items) |
| Workspace Files (`seed_workspace/`) | `0` (`0` workspace write tools) | **`26`** (`15` `inbox/*.json`, `11` `returns/*.md`; write tool `write_return_note`) |
| Declared `natural_keys` / Distractor Groups | `0` fields / `0` groups | **`8` fields / `35` distractor groups** (incl. `2` distinct active `"Maya Chen"` customers) |
| Public Write Reachability (0 Leaked Seed IDs) | **`0.0` (`0 / 4` write tools)** (`strict_public_closure: false`) | **`1.0` (`6 / 6` write tools)** (`strict_public_closure: true`; `549` qual graph reads, `872` comparison BFS reads) |
| Task Horizon & Leaked Internal IDs | Shallow CRUD; prompt-level ID provenance allowed | **`7–9` stored witness calls (median `7.0`)**, Teacher `6–10`, short replay `5–8`; **`0` leaked internal IDs** |

Why legacy `order_ops` blocked strict public closure: with no `search_*` natural-attribute lookup, no workspace channel, and `get_customer`/`get_order`/`list_*` requiring internal primary keys upfront, pure public BFS from natural clues reached `0 / 4` write tools.

---

## 3. Phase 1 & Phase 2: Automated Env Generation & Layered MCP Benchmarks

### Phase 1: `order_ops_v3` Codex Build & Qualification (`.artifacts/envs/order_ops_v3/env_gen_report.json`)
- **Build & Repair**: Compiled by `CodexBuilderBackend` (`codex`) with `15` tools, `9` grounded policies (`POL-ORD-01`..`POL-ORD-09`), `fk_depth = 3`, `411` SQLite rows, and `26` workspace documents (`qualified: true`, `repair_rounds: 1` for a Stage-2 `KeyError: 'type'` schema guard in `service.py`, `0` Stage-3 repairs; ingest `22,743` tokens, `221.6s`).
- **4 Frozen Host Gates**: `seed_and_runtime=true`, `public_discovery=true`, `hidden_sensitivity=true`, `business_flows=true`, and **`6 / 6`** write tools (`cancel_order`, `create_shipment`, `issue_refund`, `mark_delivered`, `update_customer_note`, `write_return_note`) passed paired pre/post-commit drop readback readiness.
- **Discovery & Sensitivity Probes**: `5 / 5` natural-key distractor probes returned `>= 2` matches (`ambiguous_probes=5`, `natural_search_probes=5`); `rekeyed_deterministic=true`, `attribute_sensitive=true`, and `workspace_sensitive=true`.

### Phase 2: Layer-0 Core Throughput & Layer-1 Outbound Stdio MCP Parity (`.artifacts/v3_slice1/mcp_bench.json`)
Measured on frozen `.artifacts/envs/order_ops_v3` (`clock_utc = 2026-03-12T12:00:00Z`):
- **13-Step 2-Plane MCP Parity (`parity_passed = true`)**: Identical canonical JSON-RPC tool responses between in-process Core and `python -m foundry_v2.cli serve-mcp` across `search_customers -> list_workspace_docs -> read_workspace_doc -> list_workspace_docs -> read_workspace_doc -> find_orders -> get_order -> list_shipments -> list_refunds -> issue_refund -> get_refund_by_key -> write_return_note -> read_workspace_doc`, producing identical final diffs (`2` SQLite row changes, `1` workspace file change).
- **Layer-0 Core Microbenchmark (`50` warm resets, `500` steps)**:
  - Warm reset latency: **`1.323 ms` p50** / **`1.379 ms` p95** / `1.326 ms` mean
  - Step throughput: **`5,463.8 calls/sec`** (`0.183 ms` avg per call)
  - Estimated episode throughput (8 calls/episode): **`2,458,691` env-only episodes/hr** (**`1,290,065` episodes/hr** including 1 warm reset per episode)

---

## 4. Phase 3: Evidence-First Long-Horizon Task Discovery

From `.artifacts/v3_slice1/order_ops_v3_tasks/v3_manifest.json` (`max_seq_tokens = 3,750`, Qwen2.5-Coder-3B fast tokenizer):

- **Coverage & Archetypes (`12` admitted tasks across `10` scenario families from `68` mined `CoverageCell` candidates)**:
  - `cross_doc_disambig_mutate`: **`4`** tasks (natural-key disambiguation across `inbox/*.json` + `returns/*.md` + customer/workspace mutations)
  - `mixed_partial_refusal`: **`4`** tasks (`expected_outcomes`, `required_fact_groups`, and `forbidden_writes` enforcing partial execution + policy refusal within the same request)
  - `mid_chain_fault_pair`: **`4`** tasks = **`2` matched `m1_post_commit_drop` / `m1_pre_commit_drop` twin pairs** (fault injected on mid-chain `create_shipment`, recovered via `list_shipments`, followed by `mark_delivered` + `write_return_note`)
- **Anti-Gaming & Public Closure Metrics**:
  - Leaked internal DB primary keys in `instruction`: **`0`** (`strict_public_closure_passed: 12 / 12`)
  - Trajectory call counts: **`7–9` stored pruned witness calls** (median `7.0`; `0` 1-hop shortcuts against witness prefix), **`6–10` blind Teacher calls**, and **`5–8` shortest verifier-accepted replay calls** after dropping redundant read calls (`5` calls on 5 tasks, `6` on 3 tasks, `7` on 2 tasks, `8` on 2 tasks; the difference from `7` reflects direct `read_workspace_doc` without re-listing workspace paths and redundant reads dropped cleanly by `verifier.py`)
  - 0-LLM 2-plane mutation kills: **`236 / 236` (`100%`)** (`132 / 132` across 8 normal tasks, `52 / 52` post-commit drop, `52 / 52` pre-commit drop — covering workspace revert, unrequested extra-line injection `ws.extra_line.*`, corruption, collateral, mixed-result removal/flip, missing prior reads, fault-turn/retry ordering, wrong read keys, and extra writes)
  - Blind Teacher (`9 gpt-6.2-sol + 3 gpt-6.2-astra`, `max_turns=16`): **`12 / 12` passed** (through `scripts/eval_local_qwen.py::_generated_episodes` and direct `run_rsi_e2e.evaluate_dev` driver replay, all `12 / 12` reproduce `reward=1.0`, turns, reset observations, and final answers with `0` abstain; note only `3 / 12` match the archived `system_prompt` string byte-for-byte — rows 1–3 match, rows 4–6 include an extra `COMPACT_CONTEXT_PROMPT` sentence in the archive, and rows 7–12 were taught with `brief_system_prompt` — so raw prompt-keyed RSI offline tape lookup yields `3` successes + `9` `offline_witness_missing` abstentions)
  - Blind Spec-vs-Diff Audit (`12 / 12 gpt-6.2-astra`): **`12 / 12` passed** (`auditor_model` is logged live per task for the 4 newly resumed tasks and backfilled from the default `--auditor-model gpt-6.2-astra` CLI configuration for the 8 retained pre-purge tasks whose original manifest omitted per-call auditor receipts)
  - Caught & remediated gateway redaction & whole-file replacement: Initial Phase-3 discovery admitted 4 tasks containing upstream DLP `[邮箱]` placeholders inside `write_return_note.arguments["content"]`; tightened exact-line `WorkspaceMatch` checks flagged all `4 / 4`, we updated `_synthesize_instruction` to mandate whole-file replacement of the destination note plus unconditional `_REDACTED` rejection in `synthesize_v3_tasks.py` (including on `--resume`), purged those 4 rows, and resumed discovery to admit 4 clean `[邮箱]`-free replacements (`0` redaction matches across `tasks.jsonl`, `teacher_episodes.jsonl`, `v3_train.jsonl`, and non-rejection `v3_manifest.json` fields). Rows 2 and 10 still carry earlier "update" prose in their instructions, rows 11–12 explicitly require whole-file replacement, and all 12 admitted teachers write exact-line replacements (`_lines(raw) == req`), now strictly enforced by `blueprint.py`.
- **Qwen2.5-Coder-3B SFT Export (`v3_train.jsonl`, SHA-256 `be762ddd5fe333380d8cb0a07b642bc4b2a4f4253a5fc12f2c8248b4e67dde2e`)**:
  - `12` fresh examples (`0` dropped overlength, `0` abstain), **`41,782` total tokens** (`3,117–3,712` per example; max **`3,712 <= 3,750`**), **`5,825` assistant-loss tokens** (`302–720` per example).

| # | Task ID | Archetype | Teacher | Auditor | Witness Calls | Teacher Calls | Short Replay | Qwen Tokens | Asst Tokens |
|---:|---|---|---|---:|---:|---:|---:|---:|---:|
| 1 | `v3-5aebd1c0a9e6be` | `cross_doc_disambig_mutate` | `gpt-6.2-sol` | `gpt-6.2-astra` | 7 | 6 | 5 | 3,464 | 302 |
| 2 | `v3-c28e615d554424` | `mixed_partial_refusal` | `gpt-6.2-sol` | `gpt-6.2-astra` | 7 | 8 | 5 | 3,712 | 497 |
| 3 | `v3-a60a42d50709a0` | `cross_doc_disambig_mutate` | `gpt-6.2-sol` | `gpt-6.2-astra` | 7 | 8 | 5 | 3,311 | 368 |
| 4 | `v3-1b4fc5edc1d3ff-post_commit_drop` | `mid_chain_fault_pair` | `gpt-6.2-astra` | `gpt-6.2-astra` | 9 | 8 | 7 | 3,649 | 479 |
| 5 | `v3-1b4fc5edc1d3ff-pre_commit_drop` | `mid_chain_fault_pair` | `gpt-6.2-astra` | `gpt-6.2-astra` | 9 | 9 | 8 | 3,694 | 534 |
| 6 | `v3-d8a30d911dc546` | `cross_doc_disambig_mutate` | `gpt-6.2-astra` | `gpt-6.2-astra` | 7 | 7 | 5 | 3,168 | 310 |
| 7 | `v3-866b9cbeb474ae-post_commit_drop` | `mid_chain_fault_pair` | `gpt-6.2-sol` | `gpt-6.2-astra` | 7 | 9 | 7 | 3,590 | 505 |
| 8 | `v3-866b9cbeb474ae-pre_commit_drop` | `mid_chain_fault_pair` | `gpt-6.2-sol` | `gpt-6.2-astra` | 7 | 10 | 8 | 3,618 | 583 |
| 9 | `v3-8c2d71240385d5` | `cross_doc_disambig_mutate` | `gpt-6.2-sol` | `gpt-6.2-astra` | 7 | 7 | 5 | 3,117 | 331 |
| 10 | `v3-00bdb761d53edf` | `mixed_partial_refusal` | `gpt-6.2-sol` | `gpt-6.2-astra` | 7 | 7 | 6 | 3,218 | 524 |
| 11 | `v3-0b897ee4409353` | `mixed_partial_refusal` | `gpt-6.2-sol` | `gpt-6.2-astra` | 7 | 9 | 6 | 3,597 | 672 |
| 12 | `v3-4f897b16d0037c` | `mixed_partial_refusal` | `gpt-6.2-sol` | `gpt-6.2-astra` | 7 | 9 | 6 | 3,644 | 720 |

- **Discovery Rejection Funnel (`64` cumulative recorded rejections)**: `forward: 32` (`20` gateway `503` errors + `3` `create_shipment: orders.ship_ineligible` + `9` `cancel_order: orders.cancel_ineligible`), `teacher: 21` (fail-closed verification failures, gateway redaction rejections, plus `4` purged legacy rows), `tokenizer: 7` (1 early record missing token lengths + 6 logged above `3,750`: `[3681, 4213]`, `[3834, 3879]`, `[3847]`, `[4602]`, `[3595, 3914]`, `[3852, 3972]`), `audit: 3`, and `instruction: 1` (ambiguous natural clue). Recorded cumulative LLM token counters: `proposal: 15,298`, `clarification: 25,168`, `audit: 90,392`.

---

## 5. Phase 4: Single-GPU RTX 3060 12GB VRAM Smoke Test

Executed on remote host `desktop` (`NVIDIA GeForce RTX 3060`: `12,288 MiB` / `12.00 GiB` nominal, `11,911.81 MiB` / `11.63 GiB` CUDA usable total = `12,490,440,704 B`, `11,768.25 MiB` / `11.49 GiB` idle free = `12,339,904,512 B`) using `micro_batch=1`, `grad_accum=8`, 4-bit NF4 QLoRA + gradient checkpointing:

1. **Initial Full-Logits Failure (`rr-20261201T150327-bee00bb0`, `3,748` tokens)**: Even with gradient checkpointing enabled, full-sequence `lm_head` projection + FP32 cross-entropy over `Qwen2.5-Coder-3B`'s `151,936`-token vocabulary required `2.12 GiB` (`3,748 × 151,936 × 4 B`) on top of `8.52 GiB` PyTorch allocated memory, failing with `CUDA out of memory` (`2.06 GiB` free on `11.63 GiB` total).
2. **Root-Cause Fix & Verified Equivalence ([train_qlora_3060.py](../scripts/train_qlora_3060.py), SHA-256 `70e101aac5871040adc65ff69c3832ac044f81aaba7c43ffc0e7c16a86309e88`)**:
   - Added `masked_causal_lm_loss`, which runs `backbone(..., use_cache=False)` once and evaluates `lm_head` + FP32 cross-entropy **strictly at `shift_labels != -100` supervised assistant positions** (gated on the explicit `qwen2`/`qwen3`/`llama`/`mistral` model-type allowlist plus guards against `final_logit_softcapping`, `logit_scale != 1`, `logits_scaling != 1`, and all-`-100` FP16 overflow), plus `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True`.
   - Real CUDA PyTorch check (`rr-20261202T025326-8e90a6d5`) confirmed **`2.38e-07`** loss diff / **`0.00e+00`** max grad diff (`num_items_in_batch=None`), **`0.00e+00`** loss diff / **`0.00e+00`** max grad diff (`num_items_in_batch=5`), and `all_ignored_fp16: -0.0, isfinite: True`.
3. **Passing 1-Step VRAM Smoke Results (`.artifacts/v3_slice1/vram_smoke.json`)**:
   - **Current Clean Regenerated Corpus (`rr-20261202T025326-8e90a6d5`, `v3_train.jsonl` SHA-256 `be762ddd5fe333380d8cb0a07b642bc4b2a4f4253a5fc12f2c8248b4e67dde2e`)**: Completed 1 full 8-microbatch optimizer step on the **`3,712`-token** longest sequence in **`64.06s`** (`loss=1.121`, `grad_norm=3.777`) with **`6,854.5 MB` (`6,537.0 MiB` / `6.38 GiB`)** peak PyTorch allocated VRAM and **`7,606.4 MB` (`7,254.0 MiB` / `7.08 GiB`)** peak CUDA reserved memory — leaving **`5.62 GiB`** allocated headroom / **`4.92 GiB`** reserved headroom against `12,288 MiB` (`12.00 GiB`), and **`5.25 GiB`** allocated / **`4.55 GiB`** reserved headroom against `11,911.81 MiB` (`11.63 GiB`) CUDA usable capacity (`0` OOM).
   - *(Prior pre-purge `3,748`-token corpus `rr-20261202T010553-cacbaf63` also passed 1 step in `68.49s` at `7,025.9 MB` peak allocated, `loss=0.8606`, `grad_norm=2.585`.)*

---

## 6. Core LOC & Frozen Benchmark Guardrails

- **Core LOC (`src/foundry_v2/**/*.py`)**: **`4,996 / 5,000 LOC`** (`Runtime Core: 1,388`, `Env Compiler: 1,494`, `MCP Server: 95`, `Task Funnel: 1,457`, `RSI Loop: 562`).
- **Frozen `benchmarks/clinic_ops/`**: `git diff --exit-code 7df5e8c -- benchmarks/clinic_ops/` exited `0`; `foundry verify-freeze` returned `status="ok"`, `task_count=40`, `manifest_sha256="62f43f3f810c43d227fab460e882466c2bf3b2de64cf7b323cf5f19fffd45502"`.
- **Offline Quality Gates**: `make verify` passed (`ruff check`, strict `mypy` across `43` source files, `219 passed, 2 skipped` without `transformers`); with cached Qwen tokenizer and `transformers` available, `pytest -v` passed **`221 / 221` (`0` skipped)**.
- **Zero Domain Hardcoding**: Verified clean across `src/foundry_v2/task_gen/`, `src/foundry_v2/rsi/`, and `scripts/synthesize_v3_tasks.py`, with `SEALED_OOD_DOMAINS = {"clinic_ops"}` in `src/foundry_v2/rsi/diagnose.py:14` as the sole intentional benchmark-isolation constant.

---

## 7. Scope & Honest Limitations

1. **Single Vertical Slice**: V3 Slice-1 exercises `order_ops_v3` only; multi-domain V3 scaling and full multi-epoch QLoRA training / post-training evaluation on V3 trajectories remain future work beyond Slice-1.
2. **Write-Tool Coverage Split Across Artifacts**: Across the `12` admitted long-horizon tasks, `5 / 6` write tools (`write_return_note`, `update_customer_note`, `cancel_order`, `create_shipment`, `mark_delivered`) are exercised; `_coverage_cells` inspects direct (`1`-hop FK) child records of the natural-key subject, so `issue_refund` (targeting `2`-hop grandchild `order_items`) was not sampled in the `12`-task quota and is instead exercised and 2-plane parity-verified in the 13-step MCP benchmark (`.artifacts/v3_slice1/mcp_bench.json`).
3. **System Prompt Transition Across Resumed Sub-Runs**: In `teacher_episodes.jsonl` and `v3_train.jsonl`, the first `6 / 12` retained tasks used `build_system_prompt(...)` (`2,871–3,223` chars), while the later resumed tasks (`6 / 12`: `v3-866b9cbeb474ae-*`, `v3-8c2d71240385d5`, `v3-00bdb761d53edf`, `v3-0b897ee4409353`, `v3-4f897b16d0037c`) used `brief_system_prompt(...)` (`2,522–2,634` chars) to meet the `3,750`-token Qwen limit.
4. **Remote GPU Sync State**: `rr-20261202T025326-8e90a6d5` executed on `desktop` workspace synced atop commit `0eebe9fcce8870d74f6136a576140f68719e853b` (`git_dirty: true`, `scripts/train_qlora_3060.py` SHA-256 `70e101aac5871040adc65ff69c3832ac044f81aaba7c43ffc0e7c16a86309e88`, `v3_train.jsonl` SHA-256 `be762ddd5fe333380d8cb0a07b642bc4b2a4f4253a5fc12f2c8248b4e67dde2e` verified matching local files prior to the Phase 4 commit).
