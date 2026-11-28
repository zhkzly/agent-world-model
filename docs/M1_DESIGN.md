# M1 Final Converged Design Spec (Post 3-Way Brainstorm & Course-Correction)

**Milestone**: M1 — Spec-Pack-Driven Incremental Stateful Environment Generator  
**Hard Code Budget**: M1 core additions under `src/foundry_v2/` **`<= 1,100 LOC`** (Cumulative `src/foundry_v2/` `<= 2,300 LOC`).  
**OOD Isolation Invariant**: M1 NEVER imports, reads, or touches `benchmarks/clinic_ops/`.

---

## 1. Key Course-Corrections Adopted from 3-Way Brainstorm
*(Codex `gpt-6.2-astra` + M1 Design Critic + M1→M2/M3 Downstream Architect)*

1. **Zero Freeze Drift on `clinic_ops`**: Extending `SpecPack` with optional fields MUST omit default (`None`/`()`) keys in `to_dict()` and convert non-empty tuples to lists. Verified by a regression test asserting `benchmarks/clinic_ops/spec_pack.json` keeps exact `spec_pack_digest == cfb714bd...` and passes `verify_freeze_manifest()`.
2. **Real Messy Multi-File Input + Operator-Preserving Grounding**:
   - `ingest.py` accepts multiple raw documents (`--doc a.json --doc b.md`) with zero extra YAML/OpenAPI parser dependencies.
   - `source_ref` supports `<filename>#L<start>-L<end>` AND JSON Pointer `<filename>#/paths/...` (for OpenAPI JSON).
   - `source_quotes: tuple[str, ...]` allows ordered verbatim segments for tables/multi-line lists.
   - **Whitespace-only normalization** (preserves all operators `>=`, `<=`, `<`, `>`, `==`, numbers, and units!). Any clause whose `boundary_expression` operator contradicts its `source_quotes` (e.g. `>= 10` rewritten as `> 10`) is deterministically rejected.
   - 3 real domains include **1 realistic OpenAPI 3.0 JSON + raw messy Policy FAQ Markdown** (`helpdesk_ops`) alongside `order_ops.md` and `warehouse_ops.md`.
3. **Anti-Gaming Frozen Blind Tests (Delete Test-vs-Impl Classifier)**:
   - Stage 3 blind test author sees ONLY `spec_pack.json` + `schema.sql` + read-only `seed.db` table summary (**NEVER `service.py`**).
   - Host freezes `test_business_flows.py` SHA-256 BEFORE the first run and re-checks hash on every repair round.
   - Repair loop (`max_repair_rounds = 3`) receives ONLY `service.py`, `spec_pack.json`, `schema.sql`, and pytest traceback, and may ONLY edit `service.py`.
   - Test fixtures bind IDs dynamically via SQL predicates; if a test fails specifically due to missing boundary seed rows (`SEED_GAP`), report honestly (and allow at most 1 bounded Stage-1 seed supplement -> re-run exact same frozen test hash).
4. **M2 / M3 Downstream Readiness Gates (~50 LOC)**:
   - **Deterministic & Injectable Clock**: `service.py` supports `reset({"clock_utc": ...})` (default `SpecPack.clock_utc`) and forbids `datetime.now()`/`uuid4()`.
   - **`mutates_tables` Purity Gate**: Stage 3 verifies each write tool's `diff_sqlite` mutated tables `<= tool.mutates_tables`.
   - **Paired Pre/Post-Commit Drop Readback Gate**: Stage 3 verifies at least 1 write tool per domain passes paired `post_commit_drop` vs `pre_commit_drop` distinguishability using ONLY public read tools and pre-write business keys (proving M2 L3 readiness!).
   - **M3 Overlay Seam & Lineage**: `loader.py` exposes `env_factory(work_db, seed_override=None)` so M3 `DeficitSpec` can clone `seed.db`, inject boundary rows (`foreign_key_check`), and mount without recompiling `service.py`; `env_gen_report.json` records `policy_index`, `fk_depth`, `write_readback_ready_tools`, `parent_bundle_digest`, `repair_rounds`, `tokens`, `latency_s`, `qualified`.
5. **Anti-Bloat Cuts**: Single LLM backend (`OpenAIJSONBackend` + offline `FakeBackend`); delete `CodexExecBackend`, delete hand-written AST import blacklist (use subprocess isolation + `timeout=30s` + temp working dir, explicitly documented as process isolation, not a security sandbox).

---

## 2. Exact File Layout (`<= 1,100 LOC` Core Addition)

```text
src/foundry_v2/
  spec_pack.py          # (+35 LOC) omit-when-default optional fields: source_quotes, columns, timeout_error_code, timeout_error_message
  env_gen/
    __init__.py         # (~20 LOC)
    backend.py          # (~110 LOC) CodeGenBackend protocol + OpenAIJSONBackend (token/latency tracking) + FakeBackend
    ingest.py           # (~200 LOC) Multi-file (--doc) PRD/OpenAPI/FAQ -> SpecPack + deterministic whitespace-only verbatim & operator grounding check
    compiler.py         # (~330 LOC) Stage 1 (DDL+Seeder w/ policy boundaries) -> Stage 2 (shared skeleton: Read tools then Write tools) -> Stage 3 (frozen blind tests + SHA-256 lock + service-only repair)
    qualify.py          # (~260 LOC) Subprocess 0-LLM gates: FK/PK/determinism/>=60 rows/fk_depth, ValidatedEnv/reset/clock/read-only/FaultProxy smoke, mutates_tables purity, paired pre/post drop readback check, policy_index & metrics
    loader.py           # (~110 LOC) Cold dynamic loader (`load_generated_env(bundle_dir)` -> `LoadedEnvironment` with `env_factory(work_db, seed_override=None)`)
specs/
  order_ops.md                  # Domain 1: E-Commerce Orders, Shipments & Refunds PRD + Policy
  warehouse_ops.md              # Domain 2: Warehouse Inventory, Allocations & Transfers PRD + Policy
  helpdesk_ops/
    openapi.json                # Domain 3 (Real messy mixed format): OpenAPI 3.0 JSON tool spec
    policy_faq.md               # Domain 3: Messy unstructured IT Helpdesk Policy FAQ Markdown
scripts/
  build_env.py                  # CLI: `uv run python scripts/build_env.py --doc ... --out ...`
tests/
  test_env_ingest_and_qualify.py
  test_env_compiler_repair.py
```

---

## 3. M1 Hard Exit Gate
1. `ruff check`, `mypy --strict`, `pytest` 100% pass (including frozen `clinic_ops` digest lock, ungrounded/operator-tampered quote rejection, Stage-3 test-hash immutability, service-only repair loop, `mutates_tables` purity, and `seed_override` overlay test).
2. Cumulative `src/foundry_v2/` `<= 2,300 LOC` (M1 addition `<= 1,100 LOC`).
3. **Real End-to-End Execution on All 3 Domains**: Run `scripts/build_env.py` on `order_ops`, `warehouse_ops`, and mixed OpenAPI+FAQ `helpdesk_ops`:
   - At least **2/3** (target 3/3) pass cold-load qualification (`qualified: true`), **MUST include the mixed OpenAPI+FAQ domain**;
   - Record honest per-domain scorecard (`docs/M1_REPORT.md` + `env_gen_report.json`): 1-shot vs repaired pass, repair rounds, tool/table/row counts, `fk_depth`, `write_readback_ready_tools`, policy positive/negative pass rates, token usage, latency, and any failures.
4. Multi-agent final audit (Codex `gpt-6.2-astra` + Independent Critic) + `docs/retrospectives/M1.md` committed.
