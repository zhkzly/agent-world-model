"""Build and locally repair a stateful environment from grounded documents."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal, cast

from foundry_v2.env_gen import qualify
from foundry_v2.env_gen.backend import CodeGenBackend, CodeGenResponse, CodexBuilderBackend, Usage, unwrap_fence
from foundry_v2.env_gen.ingest import _PROMPTS, ingest_documents
from foundry_v2.env_gen.qualify import TEST_FILE, FrozenTestError, QualificationError, frozen_test_bytes
from foundry_v2.snapshot import diff_sqlite, diff_workspace, ident, open_readonly_sqlite
from foundry_v2.spec_pack import SpecPack, save_spec_pack
from foundry_v2.types import canonical_json_bytes

_SEED_FILES = ("schema.sql", "seeder.py")
_MODULES = ("tools_read.py", "tools_write.py")
_CODEX_FILES = (TEST_FILE, *_SEED_FILES, *_MODULES, "service.py")
_SEED, _WORKSPACE, _RUNTIME, _TESTS, _CODEX = (_PROMPTS[n].strip() for n in ("seed", "workspace", "runtime", "tests", "codex"))
_SEED_GAP = re.compile(r"(?m)^(?:E\s+)?(?:Failed|AssertionError): SEED_GAP:")


def _seed_summary(db: Path, spec: SpecPack) -> str:
    samples = {}
    with closing(open_readonly_sqlite(db)) as conn:
        for entity in spec.entities:
            name, order = ident(entity.table), ", ".join(map(ident, entity.primary_key))
            rows = [dict(row) for row in conn.execute(f"SELECT * FROM {name} ORDER BY {order} LIMIT 5")]
            limits = {col: list(conn.execute(f"SELECT min({ident(col)}), max({ident(col)}) FROM {name}").fetchone())
                      for col in rows[0]}
            count = conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            samples[entity.table] = {"count": count, "first_rows": rows, "min_max": limits}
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
        return cast(dict[str, Any], self.report["stage_results"].setdefault(
            self.stage, {"passed": False, "attempts": 0, "repair_rounds": 0, "errors": []},
        ))

    def code(self, system: str, user: str) -> str:
        response = self.complete_code(system, user)
        content = unwrap_fence(response.content, "python|py")
        if not content.strip():
            raise ValueError("backend returned empty Python source")
        return content

    def files(self, system: str, user: str, *, initial: bool, allowed: tuple[str, ...] = _SEED_FILES) -> None:
        response = self.complete_json(system, user)
        files = json.loads(unwrap_fence(response.content, "json"))
        if (not isinstance(files, dict) or not files or set(files) - set(allowed)
                or (initial and set(files) != set(allowed))
                or any(not isinstance(code, str) or not code.strip() for code in files.values())):
            raise ValueError(f"expected nonempty source strings keyed by {allowed}")
        for name, content in files.items():
            self.write(name, content)

    def contract(self, *, schema: bool = True) -> str:
        text = "spec_pack.json\n" + self.text("spec_pack.json")
        return text + ("\nschema.sql\n" + self.text("schema.sql") if schema else "")

    def check(self, qualify: Callable[[], dict[str, Any]]) -> None:
        result = self.stage_result()
        result.update(passed=False, attempts=result["attempts"] + 1)
        metrics = qualify()
        result.update(passed=True, metrics={key: value for key, value in metrics.items() if key != "discovery_graph"})
        self.report.update(metrics)

    def retry(self, perform: Callable[[], None], repair: Callable[[str], None]) -> None:
        for round_number in range(self.repairs + 1):
            try:
                perform()
            except FrozenTestError:
                raise
            except QualificationError as exc:
                result = self.stage_result()
                result["errors"].append(str(exc))
                if round_number == self.repairs:
                    raise
                result["repair_rounds"] += 1
                self.report["repair_rounds"] += 1
                repair(str(exc))
            else:
                return

    def gate(self, check: Callable[[], dict[str, Any]], repair: Callable[[str], None]) -> None:
        self.retry(lambda: self.check(check), repair)

    def repair_service(self, error: str) -> None:
        if (self.bundle / _MODULES[0]).is_file():
            allowed = ("service.py", *_MODULES)
            sources = "\n".join(name + "\n" + self.text(name) for name in allowed)
            self.files(_RUNTIME + "\n" + _WORKSPACE + f"\nReturn JSON with changed files from {allowed}.",
                       self.contract() + "\n" + sources + "\nQualification failure:\n" + _repair_summary(self.stage, error),
                       initial=False, allowed=allowed)
            return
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
                stats = qualify._qualify_seed(self.bundle, spec, candidate, self.minimum)
                changes = diff_sqlite(self.bundle / "seed.db", candidate, qualify._keys(spec))
                if not 1 <= len(changes) <= 12 or any(change.op != "insert" for change in changes):
                    raise QualificationError("seed supplement must add 1–12 rows without modifying existing rows")
                if diff_workspace(self.bundle / "seed_workspace", candidate.with_name("seed_workspace")):
                    raise QualificationError("seed supplement changed frozen workspace documents")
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

    def build(self, sources: Sequence[Path], builder: Literal["api", "codex"]) -> None:
        spec, ingest_metrics = ingest_documents(sources, self)
        save_spec_pack(spec, self.bundle / "spec_pack.json")
        self.stage_result().update(passed=True, **ingest_metrics)
        self.report.update(tool_count=len(spec.tools), table_count=len(spec.entities), builder=builder)
        if builder == "codex":
            self.build_codex(spec)
        else:
            self.build_api(spec)
        frozen_test_bytes(self.bundle, self.test_hash)
        files = [*(self.bundle / name for name in ("spec_pack.json", *_SEED_FILES, "seed.db", "service.py", TEST_FILE)), *sources,
                 *self.bundle.glob("tools_*.py"), *(p for p in (self.bundle / "seed_workspace").rglob("*") if p.is_file())]
        hashes = {p.relative_to(self.bundle).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        self.report.update(
            qualified=True,
            one_shot_passed=not self.report["repair_rounds"] and ingest_metrics["attempts"] == 1,
            bundle_digest=hashlib.sha256(canonical_json_bytes(hashes)).hexdigest(),
        )
        if builder == "codex" or qualify._two_plane(spec):
            self.report["gate_results"] = dict.fromkeys(("seed_and_runtime", "public_discovery", "hidden_sensitivity", "business_flows"), True)

    def build_api(self, spec: SpecPack) -> None:
        workspace = qualify._two_plane(spec)
        self.stage = "stage1"
        seed_prompt = ("Stage 1: Return JSON with schema.sql and seeder.py source strings.\n"
                       + _SEED.format(minimum=self.minimum) + ("\n" + _WORKSPACE if workspace else ""))
        self.files(seed_prompt, self.contract(schema=False), initial=True)
        self.gate(lambda: qualify.qualify_stage1(self.bundle, spec, min_seed_rows=self.minimum),
                  lambda error: self.files(seed_prompt + "\nReturn only files that need changes.",
                                           self.contract() + "\n" + self.text("seeder.py") + "\n" + error, initial=False))

        self.stage = "stage2"
        contract = self.contract()
        if workspace:
            reads = self.code(_RUNTIME + "\nWrite tools_read.py with invoke(db, workspace, name, args).", contract)
            self.write(_MODULES[0], reads)
            self.files("\n".join((_RUNTIME, _WORKSPACE, _PROMPTS["api_write"])),
                       contract + "\ntools_read.py\n" + reads, initial=True, allowed=("tools_write.py", "service.py"))
        else:
            skeleton = self.code("Stage 2a: write shared skeleton and all read tools. Leave named write stubs.\n" + _RUNTIME, contract)
            self.write("service.py", self.code(
                "Stage 2b: implement all writes and dispatch in the supplied skeleton; preserve its read tools.\n" + _RUNTIME,
                contract + "\nStage 2a skeleton:\n" + skeleton,
            ))
        self.gate(lambda: qualify.qualify_stage2(self.bundle, spec), self.repair_service)
        discovery = self.discovery_checks(spec) if workspace else ()
        for self.stage, check in discovery:
            self.gate(check, self.repair_service)

        self.stage = "stage3"
        summary = _seed_summary(self.bundle / "seed.db", spec)
        self.write(TEST_FILE, self.code(_TESTS + "\nReturn only Python source.", contract + "\nRead-only seed.db summary\n" + summary))
        self.test_hash = hashlib.sha256((self.bundle / TEST_FILE).read_bytes()).hexdigest()
        self.stage_result()["test_sha256"] = self.test_hash
        self.gate(lambda: qualify.qualify_stage3(self.bundle, spec, self.test_hash), lambda error: self.repair_flows(spec, error))
        if workspace or self.stage_result()["repair_rounds"]:
            qualify.qualify_stage2(self.bundle, spec)
        for _, check in discovery:
            self.report.update(check())

    def discovery_checks(self, spec: SpecPack) -> tuple[tuple[str, Callable[[], dict[str, Any]]], ...]:
        return (("public_discovery", lambda: qualify.qualify_public_discovery(self.bundle, spec)),
                ("hidden_sensitivity", lambda: qualify.qualify_hidden_sensitivity(self.bundle, spec)))

    def build_codex(self, spec: SpecPack) -> None:
        pack = "spec_pack.json"
        frozen = {pack: hashlib.sha256((self.bundle / pack).read_bytes()).hexdigest()}
        gates = (("stage1", lambda: qualify.qualify_stage1(self.bundle, spec, min_seed_rows=self.minimum)),
                 ("stage2", lambda: qualify.qualify_stage2(self.bundle, spec)), *self.discovery_checks(spec),
                 ("stage3", lambda: qualify.qualify_stage3(self.bundle, spec, self.test_hash)))
        self.report["spec_pack_sha256"] = frozen[pack]
        with TemporaryDirectory(prefix="foundry-codex-", dir="/tmp") as scratch:
            workspace = Path(scratch)
            (workspace / pack).write_bytes((self.bundle / pack).read_bytes())

            def generate(prompt: str) -> None:
                try:
                    CodexBuilderBackend().build(workspace, prompt)
                finally:
                    for name, digest in frozen.items():
                        qualify._frozen_bytes(workspace / name, digest)
                        qualify._frozen_bytes(self.bundle / name, digest)

            def check_all() -> None:
                self.stage = "builder"
                for name in _CODEX_FILES:
                    path = workspace / name
                    if path.is_symlink() or not path.is_file() or not (data := path.read_bytes()).strip():
                        raise QualificationError(f"{name} must be a nonempty regular source file")
                    (self.bundle / name).write_bytes(data)
                    if name == TEST_FILE:
                        self.test_hash = frozen.setdefault(TEST_FILE, hashlib.sha256(data).hexdigest())
                for stage, check in gates:
                    self.stage = stage
                    if stage == "stage3":
                        self.stage_result()["test_sha256"] = self.test_hash
                    self.check(check)
                for name, digest in frozen.items():
                    qualify._frozen_bytes(self.bundle / name, digest)

            self.stage = "builder"
            generate("\n\n".join((_CODEX, _SEED.format(minimum=self.minimum), _RUNTIME, _WORKSPACE, _TESTS, self.text(pack))))
            self.retry(check_all, lambda error: generate(_repair_summary(self.stage, error)))


def _repair_summary(stage: str, error: str) -> str:
    messages = [line.strip() for line in error.splitlines() if line.startswith(("E ", "FAILED "))
                or re.match(r"^[\w.]+(?:Error|Exception): ", line)]
    detail = "\n".join(messages)[-3000:] if messages else error.splitlines()[-1]
    if stage == "hidden_sensitivity":
        stage, detail = "runtime", _PROMPTS["repair_private"].strip()
    return json.dumps({"stage": stage, "error": detail,
                       "task": "Repair the source files. Preserve spec_pack.json and test_business_flows.py byte for byte."})

def compile_environment(
    doc_paths: Sequence[Path], out_dir: Path, backend: CodeGenBackend, *,
    max_repair_rounds: int = 3, min_seed_rows: int = 60, parent_bundle_digest: str | None = None,
    builder: Literal["api", "codex"] = "api",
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
        compiler.build(sources, builder)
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
