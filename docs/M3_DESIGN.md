# M3 Converged Design Spec (Post 2-Round Multi-Agent Research & Review)

**Milestone**: M3 — Domain-Agnostic RSI Feedback Loop (`FailureClassifier` → `DeficitSpec` → Matched-Budget `Targeted vs. Random` → Verified QLoRA SFT on RTX 3060 12GB)  
**Hard Code Budget**: M3 core additions under `src/foundry_v2/rsi/` **`<= 600 LOC`** (Cumulative `src/foundry_v2/` `<= 4,100 LOC`, strictly under `PROJECT.md`'s `4,500 LOC` M3 cap and `5,000 LOC` final cap).  
**OOD Isolation Invariant**: `SEALED_OOD_DOMAINS = frozenset({"clinic_ops"})`. `FailureClassifier`, `compile_matched_requests`, and `dataset.py` MUST enforce an explicit `allowed_domains` + `split` allowlist at every input (diagnosis reads ONLY `dev_holdout` of M1 training domains; training/replay reads ONLY `train` of M1 training domains). Frozen `benchmarks/clinic_ops/` is NEVER touched until final sealed OOD scoring. `library_ops` serves as our **4th unseen domain generality smoke test** (explicitly distinct from sealed OOD `clinic_ops`!).

---

## 1. Final Locked Course-Corrections (Codex `gpt-6.2-astra` non-fast + Antigravity M3 Reviewer)

1. **Unified Domain-Agnostic `FailureClassifier -> DeficitSpec -> SynthesisRequest`**:
   - One schema for BOTH auto-diagnosis (`source="auto_eval"`) and human CLI prescription (`source="human_prescription"`, e.g. `--prescribe "..."`):
     - `DeficitSpec(schema_version="deficit-spec/1", source, allowed_domains, failure_counts, mechanism_scores, target_mechanisms, target_policies, target_write_tools, quotas_by_bucket, steering_directives, replay_mix, quota_total, notes)`.
   - **No Multi-Axis Double-Counting**: Each `verified_failure` dev episode is assigned ONE primary root-cause axis via fixed priority (`format -> process -> collateral -> state -> output`) AND joined by `(domain_id, task_id)` to the allowlisted M1 dev manifest to retrieve `(mechanism_tag, complexity, policy_ids)`.
   - **Wilson 95% Lower Bound Ranking**: Rank each `mechanism_tag` by Wilson 95% LB of `verified_failure / scored` (denominator = ALL scored episodes in that mechanism; `abstain` strictly excluded from failure counts and reported separately!). Deterministic tie-breaking + low-`n` / zero-LB fallback so small dev sets never starve quotas.
   - **Anti-Catastrophic-Forgetting & Twin Coupling**:
     - Boosting `m1_post_commit_drop` auto-pairs `m1_pre_commit_drop`; boosting `m2_must_refuse` auto-pairs `m2_just_inside`.
     - Frozen **60/20/20 Replay Mix** measured in realized assistant-loss tokens (tolerance `±2%`): `60%` fresh families + `20%` Normal L1/L2 replay + `20%` 1:1 Boundary (`just_inside`/`must_refuse`) replay drawn from identical fixed `replay_task_ids` in Round-0 `train` across BOTH arms (entity/family-disjoint from `dev_holdout` and new 60%).
2. **Airtight Matched-Budget Parity (`Targeted RSI` vs `Random Synthesis`)**:
   - `compile_matched_requests(deficit, base_request, ...)` emits BOTH `targeted_request` and `random_request` with:
     - **Identical** `domain_bundles`, `seed_overrides`, `max_llm_tokens`, `max_candidates`, `exclude_task_ids`, `exclude_entities`, `exclude_4d_signatures`, and **explicit `quotas_by_bucket`** (no hidden tier-cap relaxation in targeted mode!);
     - `random_request` clears all diagnosis-derived `target_mechanisms`/`target_policies`/`target_write_tools`/`steering_directives` and uses uniform balanced bucket quotas;
     - `targeted_request` tilts `quotas_by_bucket` + `target_mechanisms` + `steering_directives` according to `DeficitSpec` (keeping twin-coupling).
   - **Two-Stage Match**: Equal synthesis token budget (counting proposal + spec-audit + clarification + teacher + rejects, rejecting `unmetered` runs for matched claims!) AND deterministic stratified downsampling of the larger arm's train set so both arms match realized **assistant-loss tokens (±2%) and optimizer steps**, starting from identical `ckpt_r0` with paired seeds.
3. **Exact Wire-Format ChatML SFT Export (`dataset.py`)**:
   - Reconstructs exact `OpenAIChatDriver` wire messages (`system_prompt`, `user` with `Initial context: ...`, assistant `content` + `tool_calls` with JSON-stringified `arguments`, `tool` observations via `canonical_json_bytes`), verified by unit test against `OpenAIChatDriver._messages`.
   - Applies student tokenizer/template (`Qwen2.5-Coder-3B-Instruct` when available, or deterministic char/token estimator in offline CPU tests) to compute **complete rendered sequence length `<= 4096`** (excluding overlength traces intact while keeping twins paired) and **assistant-only loss masks** (supervising assistant text, tool calls, and final JSON once; masking system/user/tool/padding). Excludes `abstain` and `tool_parse_errors > 0`.
   - Also supports exporting **Same-Task Contrastive DPO pairs** (verified success vs student verified failure on identical `(task_id, reset_start, fault_rules)`, excluding malformed-call negatives whose args were replaced with `{}`) for V2.2!
4. **Statistical Honesty (`metrics.py`)**:
   - Reports scheduled / scored / abstained counts per arm, common-scored paired deltas, worst-case abstain bounds, exact two-sided McNemar p-value, and scenario-family paired bootstrap 95% CI. Publishes nulls and regressions candidly.
5. **RTX 3060 12GB Trainer (`scripts/train_qlora_3060.py`) & Immediate E2E CLI (`scripts/run_rsi_e2e.py`)**:
   - `scripts/train_qlora_3060.py`: 4-bit NF4 QLoRA (`r=16, alpha=32`, gradient checkpointing, `paged_adamw_8bit`, assistant-only loss masking, `micro_batch=1`, `grad_accum=8`, `--vram-smoke-test` running 1 longest-sequence step before full training).
   - `scripts/run_rsi_e2e.py`: One-command reproducible E2E RSI orchestrator (`eval_dev -> diagnose DeficitSpec -> matched Targeted vs Random M2 synthesis -> 60/20/20 ChatML SFT export -> manifest`). Runs end-to-end on CPU/API immediately AND seamlessly feeds `train_qlora_3060.py` once `desktop` RTX 3060 is free!

---

## 2. Exact File Layout (`<= 600 LOC` Core Addition under `src/foundry_v2/rsi/`)

```text
src/foundry_v2/rsi/
  __init__.py      # (~20 LOC)
  diagnose.py      # (~145 LOC) FailureClassifier (Wilson LB, primary root-cause axis, OOD guard,
                   #            twin-coupling, 60/20/20 replay spec) + DeficitSpec + human --prescribe
  compile_req.py   # (~105 LOC) DeficitSpec -> matched-budget (targeted, random) SynthesisRequest pair
  dataset.py       # (~155 LOC) OpenAIChatDriver-exact ChatML SFT exporter (assistant-only masks,
                   #            4096-tok intact filter, 60/20/20 replay, unmetered guard) + DPO pair exporter
  metrics.py       # (~135 LOC) Paired McNemar exact p-value, family bootstrap 95% CI, abstain bounds,
                   #            realized token/step match checker
scripts/
  run_rsi_e2e.py       # Reproducible E2E RSI loop CLI
  train_qlora_3060.py  # Single RTX 3060 12GB 4-bit NF4 QLoRA SFT trainer (+ VRAM smoke test)
tests/
  test_rsi_loop.py     # Offline E2E tests covering all guards, parity, ChatML wire match, stats
```
