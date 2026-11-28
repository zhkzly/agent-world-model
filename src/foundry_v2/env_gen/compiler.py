"""Build and locally repair a stateful environment from grounded documents."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from foundry_v2.env_gen.backend import CodeGenBackend, CodeGenResponse, Usage, unwrap_fence
from foundry_v2.env_gen.ingest import ingest_documents
from foundry_v2.env_gen.qualify import (
    TEST_FILE,
    FrozenTestError,
    QualificationError,
    _identifier,
    _keys,
    _qualify_seed,
    frozen_test_bytes,
    qualify_stage1,
    qualify_stage2,
    qualify_stage3,
)
from foundry_v2.snapshot import diff_sqlite, open_readonly_sqlite
from foundry_v2.spec_pack import SpecPack, save_spec_pack
from foundry_v2.types import canonical_json_bytes

_SEED_FILES = ("schema.sql", "seeder.py")
_BUNDLE_FILES = ("spec_pack.json", *_SEED_FILES, "seed.db", "service.py", TEST_FILE)

_SEED = """Stage 1: Generate schema.sql and seeder.py as string-valued keys in one JSON object.
Use exactly the declared entity tables, columns and primary keys, with realistic foreign keys and no
auxiliary state tables. seed_db(db_path: Path) must create a new database at db_path by reading schema.sql
next to __file__, enable and satisfy foreign keys, commit, and close all connections. No external data.
Populate at least {minimum} deterministic rows in total and at least three per table. For every POL-* rule
seed SQL-selectable positive and negative fixtures, including values at and on both sides of each threshold
and each relevant state. Use stable keys, the fixed UTC clock and amounts in the specified units.
Include records matching schema-valid tool examples. Preserve fixture relationships across tools."""

_RUNTIME = """Implement build_environment(seed_db: Path, work_db: Path) returning the Foundry Environment
protocol: reset(start: JSONObject | None = None) -> JSONValue, tools() -> tuple[ToolSpec, ...],
invoke(tool_name: str, arguments: JSONObject) -> ToolObservation, and close() -> None.
Import ToolSpec, success_observation(data), and failure_observation(code, message) from foundry_v2.types.
Every ToolSpec dict has exactly name, description, input_schema and output_schema copied from the SpecPack.
Successful data must match output_schema. Preserve tool names, domain error codes and policy boundaries.
Use the passed paths. Construction initializes the default clock and preserves any existing work_db.
reset always calls
foundry_v2.snapshot.backup_sqlite(seed_db, work_db) and sets self.clock_utc to start["clock_utc"] if
provided, else the spec clock. Use the effective clock for all comparisons. No datetime.now/utcnow or
uuid4. Open/close SQLite connections per operation; writes use transactions with foreign keys enabled.
Read tools never mutate state. Writes may only change declared mutates_tables and must commit before success.
Rejected calls (ok=False) must leave zero DB changes; enforce required non-empty strings and caller role checks.
Use only stdlib and foundry_v2. Return a single complete Python file."""

_TESTS = """Stage 3: Write a standalone pytest file, test_business_flows.py, from the SpecPack,
SQL schema and seed summary. Use only the public interface and read-only SQL to select fixtures.
Import BusinessFlow from foundry_v2.env_gen.qualify and use
with contextlib.closing(BusinessFlow(tmp_path / "work.db", clock_utc=optional_iso_utc)) as flow:
    # flow.seed_db and flow.work_db are Paths. For read-only SQL, use
    # contextlib.closing(foundry_v2.snapshot.open_readonly_sqlite(flow.seed_db)).
    result = flow.invoke("tool_name", arguments)
    flow.assert_paired_drop("write_tool", write_args, "public_read_tool", read_args)
invoke returns a dict with ok, data, error and checks DB diff against mutates_tables (zero for reads).
The paired-drop helper starts each branch from the seed, replays earlier flow.invoke calls, then
attempts the indicated write. Use it before performing the target write and pass read arguments known
before that write. It checks both drop responses, persisted state and public readback after reopening.
Cover each declared write tool with at least one successful state-changing case and at least one paired
drop across the suite. Include a cross-tool workflow and assert real business results and state changes.
Every POL-* must have a passing positive and negative pytest case (e.g. test_pol_01_positive and
test_pol_01_negative for POL-01; lowercase with nonalphanumeric runs replaced by underscores).
Exercise inclusive/exclusive boundary values and clock overrides for time-based rules.
Bind identifiers via SQL predicates, never hardcode seeded IDs. If a required predicate has no row,
call pytest.fail("SEED_GAP: <table, predicate, expected boundary/state>"). A rejected business operation
or malformed schema result is a test failure, not a SEED_GAP. Return only Python source."""

_SEED_GAP = re.compile(r"(?m)^(?:E\s+)?(?:Failed|AssertionError): SEED_GAP:")


def _seed_summary(db: Path, spec: SpecPack) -> str:
    samples = {}
    with closing(open_readonly_sqlite(db)) as conn:
        for table, keys in _keys(spec).items():
            name = _identifier(table)
            order = ", ".join(map(_identifier, keys))
            rows = [dict(row) for row in conn.execute(f"SELECT * FROM {name} ORDER BY {order} LIMIT 5")]
            limits = {}
            for column in rows[0]:
                quoted = _identifier(column)
                limits[column] = list(conn.execute(f"SELECT min({quoted}), max({quoted}) FROM {name}").fetchone())
            count = conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            samples[table] = {"count": count, "first_rows": rows, "min_max": limits}
    return json.dumps(samples, ensure_ascii=False, default=str)


class _Compiler:
    def __init__(self, bundle: Path, backend: CodeGenBackend, repairs: int, minimum: int, parent: str | None) -> None:
        self.bundle, self.backend, self.repairs, self.minimum = bundle, backend, repairs, minimum
        self.usage = Usage()
        self.stage = "ingest"
        self.test_hash = ""
        self.supplement_used = False
        self.report: dict[str, Any] = {
            "qualified": False, "stage_results": {}, "one_shot_passed": False, "repair_rounds": 0,
            "fk_depth": None, "tool_count": None, "table_count": None, "seed_row_count": None,
            "write_readback_ready_tools": [], "policy_index": {}, "parent_bundle_digest": parent,
            "bundle_digest": None,
        }

    def complete_json(self, system: str, user: str) -> CodeGenResponse:
        return self.usage.add(self.backend.complete_json(system, user))

    def complete_code(self, system: str, user: str) -> CodeGenResponse:
        return self.usage.add(self.backend.complete_code(system, user))

    def text(self, name: str) -> str:
        return (self.bundle / name).read_text(encoding="utf-8")

    def write(self, name: str, content: str) -> None:
        (self.bundle / name).write_text(content.rstrip() + "\n", encoding="utf-8")

    def stage_result(self) -> dict[str, Any]:
        result: dict[str, Any] = self.report["stage_results"].setdefault(
            self.stage, {"passed": False, "attempts": 0, "repair_rounds": 0, "errors": []},
        )
        return result

    def code(self, system: str, user: str) -> str:
        response = self.complete_code(system, user)
        content = unwrap_fence(response.content, "python|py")
        if not content.strip():
            raise ValueError("backend returned empty Python source")
        return content

    def seed_files(self, system: str, user: str, *, initial: bool) -> None:
        response = self.complete_json(system, user)
        files = json.loads(unwrap_fence(response.content, "json"))
        if (not isinstance(files, dict) or not files or set(files) - set(_SEED_FILES)
                or (initial and set(files) != set(_SEED_FILES))
                or any(not isinstance(code, str) or not code.strip() for code in files.values())):
            raise ValueError("expected nonempty source strings keyed by schema.sql and/or seeder.py")
        for name, content in files.items():
            self.write(name, content)

    def contract(self, *, schema: bool = True) -> str:
        text = "spec_pack.json\n" + self.text("spec_pack.json")
        return text + ("\nschema.sql\n" + self.text("schema.sql") if schema else "")

    def gate(self, qualify: Callable[[], dict[str, Any]], repair: Callable[[str], None]) -> None:
        result = self.stage_result()
        for round_number in range(self.repairs + 1):
            result["attempts"] += 1
            try:
                metrics = qualify()
            except FrozenTestError:
                raise
            except QualificationError as exc:
                result["errors"].append(str(exc))
                if round_number == self.repairs:
                    raise
                result["repair_rounds"] += 1
                self.report["repair_rounds"] += 1
                repair(str(exc))
            else:
                result.update(passed=True, metrics=metrics)
                self.report.update(metrics)
                return

    def repair_seed(self, error: str) -> None:
        self.seed_files(
            _SEED.format(minimum=self.minimum) + "\nTarget the reported failure. Return only files that need changes.",
            self.contract() + "\nseeder.py\n" + self.text("seeder.py") + "\nQualification failure:\n" + error,
            initial=False,
        )

    def repair_service(self, error: str) -> None:
        fixed = self.code(
            f"{self.stage}: repair service.py only. Keep working behavior and fix the reported failure.\n" + _RUNTIME,
            self.contract() + "\nservice.py\n" + self.text("service.py") + "\nQualification failure:\n" + error,
        )
        if self.stage == "stage3":
            frozen_test_bytes(self.bundle, self.test_hash)
        self.write("service.py", fixed)

    def supplement(self, spec: SpecPack, error: str) -> None:
        original = self.text("seeder.py")
        fixed = self.code(
            "Stage 1 seed supplement: change only seeder.py to append 1–12 missing fixture rows. Preserve every existing row.",
            self.contract() + "\nseeder.py\n" + original + "\nFailed SQL fixture predicates:\n" + error,
        )
        frozen_test_bytes(self.bundle, self.test_hash)
        with TemporaryDirectory(prefix="seed-supplement-", dir=self.bundle) as scratch:
            candidate = Path(scratch) / "candidate.db"
            self.write("seeder.py", fixed)
            try:
                stats = _qualify_seed(self.bundle, spec, candidate, self.minimum)
                changes = diff_sqlite(self.bundle / "seed.db", candidate, _keys(spec))
                if not 1 <= len(changes) <= 12 or any(change.op != "insert" for change in changes):
                    raise QualificationError("seed supplement must add 1–12 rows without modifying existing rows")
                candidate.replace(self.bundle / "seed.db")
            except BaseException:
                self.write("seeder.py", original)
                raise
        self.report.update(stats)
        self.report["stage_results"]["stage1"]["metrics"] = stats

    def repair_flows(self, spec: SpecPack, error: str) -> None:
        frozen_test_bytes(self.bundle, self.test_hash)
        if not self.supplement_used and _SEED_GAP.search(error):
            self.supplement_used = True
            self.stage_result()["seed_supplement_used"] = True
            self.supplement(spec, error)
        else:
            self.repair_service(error)

    def build(self, sources: Sequence[Path]) -> None:
        spec, ingest_metrics = ingest_documents(sources, self)
        save_spec_pack(spec, self.bundle / "spec_pack.json")
        self.stage_result().update(passed=True, **ingest_metrics)
        self.report.update(tool_count=len(spec.tools), table_count=len(spec.entities))

        self.stage = "stage1"
        self.seed_files(_SEED.format(minimum=self.minimum), self.contract(schema=False), initial=True)
        self.gate(lambda: qualify_stage1(self.bundle, spec, min_seed_rows=self.minimum), self.repair_seed)

        self.stage = "stage2"
        contract = self.contract()
        skeleton = self.code(
            "Stage 2a: write shared skeleton and all read tools. Leave named write stubs.\n" + _RUNTIME, contract,
        )
        service = self.code(
            "Stage 2b: implement all writes and dispatch in the supplied skeleton; preserve its read tools.\n" + _RUNTIME,
            contract + "\nStage 2a skeleton:\n" + skeleton,
        )
        self.write("service.py", service)
        self.gate(lambda: qualify_stage2(self.bundle, spec), self.repair_service)

        self.stage = "stage3"
        summary = _seed_summary(self.bundle / "seed.db", spec)
        self.write(TEST_FILE, self.code(_TESTS, contract + "\nRead-only seed.db summary\n" + summary))
        self.test_hash = hashlib.sha256((self.bundle / TEST_FILE).read_bytes()).hexdigest()
        self.stage_result()["test_sha256"] = self.test_hash
        self.gate(lambda: qualify_stage3(self.bundle, spec, self.test_hash), lambda error: self.repair_flows(spec, error))
        if self.stage_result()["repair_rounds"]:
            qualify_stage2(self.bundle, spec)
        frozen_test_bytes(self.bundle, self.test_hash)
        files = [*(self.bundle / name for name in _BUNDLE_FILES), *sources]
        hashes = {p.relative_to(self.bundle).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        self.report.update(
            qualified=True,
            one_shot_passed=not self.report["repair_rounds"] and ingest_metrics["attempts"] == 1,
            bundle_digest=hashlib.sha256(canonical_json_bytes(hashes)).hexdigest(),
        )


def compile_environment(
    doc_paths: Sequence[Path], out_dir: Path, backend: CodeGenBackend, *,
    max_repair_rounds: int = 3, min_seed_rows: int = 60, parent_bundle_digest: str | None = None,
) -> dict[str, Any]:
    if max_repair_rounds < 0 or min_seed_rows < 0:
        raise ValueError("repair budget and minimum seed rows must be nonnegative")
    out = out_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)
    compiler = _Compiler(out, backend, max_repair_rounds, min_seed_rows, parent_bundle_digest)
    try:
        if not doc_paths or len({path.name for path in doc_paths}) != len(doc_paths):
            raise ValueError("provide source documents with distinct filenames")
        source_dir = out / "sources"
        source_dir.mkdir(exist_ok=True)
        sources = [source_dir / path.name for path in doc_paths]
        for src, dst in zip(doc_paths, sources, strict=True):
            dst.write_bytes(src.read_bytes())
        compiler.build(sources)
    except Exception as exc:
        result = compiler.stage_result()
        message = str(exc)
        if message not in result["errors"]:
            result["errors"].append(f"{type(exc).__name__}: {message}")
        if isinstance(exc, FrozenTestError):
            raise
    finally:
        compiler.report.update(tokens=compiler.usage.tokens(), latency_s=compiler.usage.latency_s)
        compiler.write("env_gen_report.json", json.dumps(compiler.report, indent=2, sort_keys=True))
    return compiler.report
