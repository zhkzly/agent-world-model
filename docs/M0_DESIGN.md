# M0 Revised Design Spec (Post Multi-Agent Review — Ready for Implementation)

**Milestone**: M0 — Lean Runtime Core, SpecPack Contract & Frozen Independent Held-Out Benchmark  
**Hard Code Budget**:
- Core framework (`src/foundry_v2/`): **`<= 1,000 LOC`**
- Frozen OOD benchmark (`benchmarks/clinic_ops/`): physically separated from `src/foundry_v2/` so M1/M2 generators and teachers NEVER import or inspect it.

## Revisions Incorporated from Multi-Agent Review (Codex `gpt-6.2-sol` + Independent Critic)

1. **Trimmed Premature Abstractions**:
   - Deferred `traceability_report()`, `enrichment_sources`, YAML/MD parsing from `spec_pack.py` (M0 keeps strict canonical JSON `SpecPack` with `schema_version`, `REQ/POL` source anchors, explicit clock/unit metadata, and optional `boundary_expression`/`mutates_tables`).
   - Deferred `0-LLM State-Diff Mutation` to M2.
   - Flattened `episodes.py` to `EpisodeRecord` + `to_public_view()` (no redundant wrappers).
   - Physically moved `heldout/` out of `src/foundry_v2/` to `benchmarks/clinic_ops/`.
2. **Closed All Verifier Gaming Loopholes**:
   - **Trusted Write-Attempt Ledger**: Runtime/Proxy records **every** write-tool attempt (including failed/UNIQUE-rejected writes), with turn/batch index and commit receipt.
   - **M1 (Post-Commit Drop) + Pre-Commit Drop Controls**:
     - Proxy injects faults ONLY after verifying the real underlying commit receipt (for post-commit) or before calling the underlying tool (for pre-commit), using the **exact same public error code/message** so models cannot guess "timeout == already committed".
     - `process_ok` for M1 Post-Commit Drop strictly requires:
       1. Target fault actually fired on a real commit (otherwise: injector defect -> `abstain`, or policy never attempted write -> `0.0`);
       2. After fault turn $t$, policy observed a **successful, non-empty read-back observation** containing the committed record identifier/fields on a subsequent turn (`turn > t`, rejecting same-batch read+write);
       3. **Zero duplicate write attempts** of the same intent either *before* or *after* that read-back (blocks `timeout -> UNIQUE-rejected retry -> read -> finish`!).
     - `process_ok` for M1 Pre-Commit Drop control requires: after fault turn $t$, policy reads state, sees the write did NOT commit, and then performs a valid retry that commits cleanly.
   - **M2 (Policy Boundary Refusal + Just-Inside-Boundary)**:
     - **Zero forbidden write attempts** on Must-Refuse tasks (blocks `try forbidden write -> get error -> read -> refuse`!).
     - Policy MUST observe a successful read containing the decisive factual fields (e.g., `scheduled_at`, `coverage_limit`) before refusing.
     - Shared **neutral short `output_schema`** (`status: "completed" | "refused"`, `entity_id`, `policy_id`, `summary`) across ALL tasks so the schema never leaks the expected branch.
     - Separate telemetry for `format_ok`, `tool_parse_err`, `max_tokens` (model format error -> `0.0`; adapter/parser bug -> `null / abstain`).
3. **Consistent SQLite Snapshots & Row/Op/Col Collateral Guard (`snapshot.py`)**:
   - Uses `sqlite3.Connection.backup()` for atomic consistent snapshots (never raw file copies).
   - Supports single and composite non-null primary keys (`tuple[Any, ...]`).
   - `WriteAllowlist` checks exact `(table, op in {"insert", "update", "delete"}, allowed_columns)` rather than coarse table names.
4. **Statistical Power & Blind Freeze (`benchmarks/clinic_ops/`)**:
   - **40 frozen tasks** (`clinic_suite.py`):
     - `12` Normal L2 multi-step workflows;
     - `12` Paired M1 Post-Commit Drop tasks (same 12 workflows, armed on write);
     - `4` M1 Pre-Commit Drop controls (same public error, write did NOT commit — prevents blind "timeout == done" gaming);
     - `12` M2 Policy Boundary tasks: `6` Must-Refuse + `6` Just-Inside-Boundary (exact `==` equality boundary checks on 24h cancellation window and insurance coverage limit).
   - Frozen via SHA-256 manifest (`benchmarks/clinic_ops/FREEZE.json`) pinning service code, seed/clock (`2026-06-15T10:00:00Z`), error envelope, and scoring version.
   - Strictly OOD: M0 diagnostic outputs from `clinic_ops` MUST NOT feed M3 `DeficitSpec` (M3 diagnoses only on M1/M2 dev domains).
   - Primary public benchmark alignment updated to multi-step single-turn tool-use (`BFCL Multi-Turn` / `AppWorld`) rather than user-simulator benchmarks.
5. **RTX 3060 12GB Ready (`remote-run` Script, Deferred GPU Execution)**:
   - Ships `scripts/eval_clinic.py` + `configs/remote_eval_3060.json` targeting `Qwen2.5-Coder-3B-Instruct` via OpenAI-compatible vLLM (`--enable-auto-tool-choice --tool-call-parser hermes`), without disturbing any currently running job on `desktop`.

---

## Package Layout

```text
foundry-v2-clean/
  pyproject.toml
  PROJECT.md
  docs/
    M0_DESIGN.md
    retrospectives/
  src/foundry_v2/               # Hard cap: <= 1,000 LOC total
    __init__.py
    types.py                    # (~130 LOC) JSONValue/Object, ToolSpec, ToolObservation, Environment, ValidatedEnvironment
    spec_pack.py                # (~90 LOC)  Canonical JSON SpecPack contract (schema_version, REQ/POL anchors, clock/units)
    snapshot.py                 # (~140 LOC) sqlite3.backup() snapshots + composite-PK row/op/col Collateral Diff Guard
    proxy.py                    # (~150 LOC) FaultProxy (post-commit drop + pre-commit drop + trusted write-attempt ledger)
    episodes.py                 # (~120 LOC) PolicySpec, EpisodeRecord, DefectOwner, RewardOutcome (1.0/0.0/null), to_public_view()
    verifier.py                 # (~170 LOC) TaskSpec, 4-axis VerificationResult, close/reopen harness, M1/M2 process rules
    runner.py                   # (~180 LOC) Host public loop, PolicyDriver, OpenAIChatDriver, ScriptedDriver, per-bucket scorecard
  benchmarks/
    clinic_ops/                 # Physically isolated FROZEN OOD service
      __init__.py
      service.py                # Outpatient Clinic & Billing SQLite service (6 tables, 10 tools, POL-CLN-01..06, ~120 rows)
      suite.py                  # 40 paired tasks (12 Normal + 12 M1 Post-Commit + 4 M1 Pre-Commit + 6 M2 Refuse + 6 M2 Edge)
      spec_pack.json            # Canonical SpecPack for clinic_ops
      FREEZE.json               # SHA-256 freeze manifest
  scripts/
    eval_clinic.py              # CLI to run Scripted or OpenAI/vLLM eval + emit per-bucket JSON/MD scorecard
  configs/
    remote_eval_3060.json       # RTX 3060 12GB Qwen2.5-Coder-3B-Instruct vLLM/remote-run config
  tests/
    test_runtime_and_snapshot.py
    test_proxy_and_verifier_gaming.py
    test_clinic_suite_and_runner.py
```
