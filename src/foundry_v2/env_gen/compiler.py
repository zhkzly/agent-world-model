"""Build and locally repair EnvPackage v1 bundles from grounded documents."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from pathlib import Path
from shutil import rmtree
from tempfile import TemporaryDirectory
from typing import Any, Literal, cast

from foundry_v2.env_gen import qualify
from foundry_v2.env_gen.backend import CodeGenBackend, CodeGenResponse, CodexBuilderBackend, Usage, unwrap_fence
from foundry_v2.env_gen.ingest import PROMPTS, complete_spec_shell, ingest_documents, shell_gaps
from foundry_v2.env_gen.loader import write_env_manifest, write_env_toml
from foundry_v2.env_gen.qualify import TEST_FILE, FrozenTestError, QualificationError
from foundry_v2.snapshot import diff_sqlite, diff_workspace, ident, open_readonly_sqlite
from foundry_v2.spec_pack import SpecPack, save_spec_pack

_SEED_FILES = ("seed/schema.sql", "seed/seeder.py")
_MODULES = ("runtime/tools_read.py", "runtime/tools_write.py")
_CODEX_FILES = (TEST_FILE, *_SEED_FILES, *_MODULES, "runtime/service.py")
_SEED, _WORKSPACE, _RUNTIME, _TESTS, _CODEX = (PROMPTS[n].strip() for n in ("seed", "workspace", "runtime", "tests", "codex"))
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


def _safe_child_bytes(root: Path, rel: str) -> bytes:
    target = root / rel
    cur = target
    while True:
        if cur.is_symlink():
            raise QualificationError(f"symlink forbidden in builder workspace: {rel}")
        if cur == root:
            break
        cur = cur.parent
    if not target.resolve().is_relative_to(root.resolve()) or not target.is_file():
        raise QualificationError(f"{rel} must be a nonempty regular source file")
    data = target.read_bytes()
    if not data.strip():
        raise QualificationError(f"{rel} must be a nonempty regular source file")
    return data


class BuildSession:
    """Mutable compilation state shared across api, codex, and custom EnvBuilder callables."""

    def __init__(
        self, bundle: Path, backend: CodeGenBackend, repairs: int, minimum: int, parent: str | None, builder_name: str,
    ) -> None:
        self.bundle, self.backend, self.repairs, self.minimum = bundle, backend, repairs, minimum
        self.builder_name = builder_name
        self.usage = Usage()
        self.stage = "ingest"
        self.test_hash = ""
        self.supplement_used = False
        self.report: dict[str, Any] = {
            "qualified": False, "stage_results": {}, "one_shot_passed": False, "repair_rounds": 0,
            "fk_depth": None, "tool_count": None, "table_count": None, "seed_row_count": None,
            "write_readback_ready_tools": [], "policy_count": 0, "policy_index_path": None,
            "parent_bundle_digest": parent, "bundle_digest": None,
        }

    def complete_json(self, system: str, user: str) -> CodeGenResponse:
        return self.usage.add(self.backend.complete_json(system, user))

    def complete_code(self, system: str, user: str) -> CodeGenResponse:
        return self.usage.add(self.backend.complete_code(system, user))

    def text(self, rel: str) -> str:
        return (self.bundle / rel).read_text(encoding="utf-8")

    def write(self, rel: str, content: str) -> None:
        target = self.bundle / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content.rstrip() + "\n", encoding="utf-8")

    def stage_result(self) -> dict[str, Any]:
        return cast(dict[str, Any], self.report["stage_results"].setdefault(
            self.stage, {"passed": False, "attempts": 0, "repair_rounds": 0, "errors": []},
        ))

    def code(self, system: str, user: str) -> str:
        response = self.complete_code(system, user)
        content = unwrap_fence(response.content, "python|py")
        if not content.strip():
            raise QualificationError("backend returned empty Python source")
        return content

    def files(self, system: str, user: str, *, initial: bool, allowed: tuple[str, ...] = _SEED_FILES) -> None:
        response = self.complete_json(system, user)
        try:
            files = json.loads(unwrap_fence(response.content, "json"))
        except json.JSONDecodeError as exc:
            raise QualificationError(f"backend returned invalid JSON: {exc}") from exc
        if (not isinstance(files, dict) or not files or set(files) - set(allowed)
                or (initial and set(files) != set(allowed))
                or any(not isinstance(code, str) or not code.strip() for code in files.values())):
            raise QualificationError(f"expected nonempty source strings keyed by {allowed}")
        for name, content in files.items():
            self.write(name, content)

    def contract(self, *, schema: bool = True) -> str:
        text = "spec_pack.json\n" + self.text("spec_pack.json")
        return text + ("\nseed/schema.sql\n" + self.text("seed/schema.sql") if schema else "")

    def record_metrics(self, metrics: dict[str, Any], *, update_stage: bool = True) -> None:
        clean = dict(metrics)
        if (graph := clean.pop("discovery_graph", None)) is not None:
            self.write("qualification/discovery_graph.json", json.dumps(graph, indent=2, sort_keys=True))
            clean["discovery_graph_path"] = "qualification/discovery_graph.json"
            clean["discovery_summary"] = {
                "read_edge_count": len(graph.get("reads", ())),
                "write_tool_count": len(graph.get("writes", {})),
                "ambiguous_probes": graph.get("ambiguous_probes", 0),
                "natural_search_probes": graph.get("natural_search_probes", 0),
            }
        if (policy_index := clean.pop("policy_index", None)) is not None:
            self.write("qualification/policy_index.json", json.dumps(policy_index, indent=2, sort_keys=True))
            clean["policy_index_path"] = "qualification/policy_index.json"
            clean["policy_count"] = len(policy_index)
        if update_stage:
            stage_metrics = {
                k: v for k, v in clean.items()
                if k not in {"policy_index_path", "discovery_graph_path", "write_readback_ready_tools"}
            }
            if "write_readback_ready_tools" in clean:
                stage_metrics["write_readback_ready_count"] = len(clean["write_readback_ready_tools"])
            self.stage_result()["metrics"] = stage_metrics
        self.report.update(clean)

    def check(self, fn: Callable[[], dict[str, Any]]) -> None:
        result = self.stage_result()
        result.update(passed=False, attempts=result["attempts"] + 1)
        self.record_metrics(fn(), update_stage=True)
        result["passed"] = True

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
                try:
                    repair(str(exc))
                except FrozenTestError:
                    raise
                except (QualificationError, ValueError, json.JSONDecodeError) as repair_exc:
                    result["errors"].append(f"repair format error: {repair_exc}")
            else:
                return

    def gate(self, check: Callable[[], dict[str, Any]], repair: Callable[[str], None]) -> None:
        self.retry(lambda: self.check(check), repair)

    def repair_service(self, error: str) -> None:
        if (self.bundle / _MODULES[0]).is_file():
            allowed = ("runtime/service.py", *_MODULES)
            sources = "\n".join(name + "\n" + self.text(name) for name in allowed)
            self.files(_RUNTIME + "\n" + _WORKSPACE + f"\nReturn JSON with changed files from {allowed}.",
                       self.contract() + "\n" + sources + "\nQualification failure:\n" + _repair_summary(self.stage, error),
                       initial=False, allowed=allowed)
            if self.stage == "stage3":
                qualify.verify_frozen_bytes(self.bundle / TEST_FILE, self.test_hash)
            return
        fixed = self.code(
            f"{self.stage}: repair runtime/service.py only. Keep working behavior and fix the reported failure.\n" + _RUNTIME,
            self.contract() + "\nruntime/service.py\n" + self.text("runtime/service.py") + "\nQualification failure:\n" + error,
        )
        if self.stage == "stage3":
            qualify.verify_frozen_bytes(self.bundle / TEST_FILE, self.test_hash)
        self.write("runtime/service.py", fixed)

    def supplement(self, spec: SpecPack, error: str) -> None:
        original = self.text("seed/seeder.py")
        fixed = self.code(
            "Stage 1 seed supplement: change only seed/seeder.py to append 1–12 missing fixture rows. Preserve every existing row.",
            self.contract() + "\nseed/seeder.py\n" + original + "\nFailed SQL fixture predicates:\n" + error,
        )
        qualify.verify_frozen_bytes(self.bundle / TEST_FILE, self.test_hash)
        with TemporaryDirectory(prefix="seed-supplement-", dir=self.bundle) as scratch:
            candidate = Path(scratch) / "candidate.db"
            self.write("seed/seeder.py", fixed)
            try:
                stats = qualify.qualify_seed_into(self.bundle, spec, candidate, self.minimum)
                changes = diff_sqlite(self.bundle / "seed" / "seed.db", candidate, qualify.primary_keys_map(spec))
                if not 1 <= len(changes) <= 12 or any(change.op != "insert" for change in changes):
                    raise QualificationError("seed supplement must add 1–12 rows without modifying existing rows")
                if diff_workspace(self.bundle / "seed" / "seed_workspace", candidate.with_name("seed_workspace")):
                    raise QualificationError("seed supplement changed frozen workspace documents")
                candidate.replace(self.bundle / "seed" / "seed.db")
            except BaseException:
                self.write("seed/seeder.py", original)
                raise
        self.report.update(stats)
        self.report["stage_results"]["stage1"]["metrics"] = stats

    def repair_flows(self, spec: SpecPack, error: str) -> None:
        qualify.verify_frozen_bytes(self.bundle / TEST_FILE, self.test_hash)
        if not self.supplement_used and _SEED_GAP.search(error):
            self.supplement_used = True
            self.stage_result()["seed_supplement_used"] = True
            self.supplement(spec, error)
        else:
            self.repair_service(error)

    def lock_tests(self) -> str:
        self.test_hash = hashlib.sha256((self.bundle / TEST_FILE).read_bytes()).hexdigest()
        return self.test_hash


type EnvBuilder = Callable[[BuildSession, SpecPack], None]


def discovery_checks(session: BuildSession, spec: SpecPack) -> tuple[tuple[str, Callable[[], dict[str, Any]]], ...]:
    return (
        ("public_discovery", lambda: qualify.qualify_public_discovery(session.bundle, spec)),
        ("hidden_sensitivity", lambda: qualify.qualify_hidden_sensitivity(session.bundle, spec)),
    )


def _build_api_pre_stage3(session: BuildSession, spec: SpecPack) -> None:
    workspace = qualify.is_two_plane_spec(spec)
    session.stage = "stage1"
    seed_prompt = (
        f"Stage 1: Return JSON keyed by {_SEED_FILES} with source strings.\n"
        + _SEED.format(minimum=session.minimum)
        + ("\n" + _WORKSPACE if workspace else "")
    )
    session.files(seed_prompt, session.contract(schema=False), initial=True)
    session.gate(
        lambda: qualify.qualify_stage1(session.bundle, spec, min_seed_rows=session.minimum),
        lambda error: session.files(
            seed_prompt + "\nReturn only files that need changes.",
            session.contract() + "\nseed/seeder.py\n" + session.text("seed/seeder.py") + "\n" + error,
            initial=False,
        ),
    )

    session.stage = "stage2"
    contract = session.contract()
    if workspace:
        reads = session.code(_RUNTIME + "\nWrite runtime/tools_read.py with invoke(db, workspace, name, args).", contract)
        session.write(_MODULES[0], reads)
        session.files(
            "\n".join((_RUNTIME, _WORKSPACE, PROMPTS["api_write"].strip())),
            contract + "\nruntime/tools_read.py\n" + reads,
            initial=True, allowed=("runtime/tools_write.py", "runtime/service.py"),
        )
    else:
        skeleton = session.code(
            "Stage 2a: write shared runtime/service.py skeleton and all read tools. Leave named write stubs.\n" + _RUNTIME, contract,
        )
        session.write("runtime/service.py", session.code(
            "Stage 2b: implement all writes and dispatch in the supplied skeleton; preserve its read tools.\n" + _RUNTIME,
            contract + "\nStage 2a skeleton:\n" + skeleton,
        ))
    session.gate(lambda: qualify.qualify_stage2(session.bundle, spec), session.repair_service)
    discovery = discovery_checks(session, spec) if workspace else ()
    for session.stage, check in discovery:
        session.gate(check, session.repair_service)


def _build_api_stage3(session: BuildSession, spec: SpecPack) -> None:
    workspace = qualify.is_two_plane_spec(spec)
    discovery = discovery_checks(session, spec) if workspace else ()
    session.stage = "stage3"
    summary = _seed_summary(session.bundle / "seed" / "seed.db", spec)
    session.write(TEST_FILE, session.code(_TESTS + "\nReturn only Python source.", session.contract() + "\nRead-only seed.db summary\n" + summary))
    session.stage_result()["test_sha256"] = session.lock_tests()
    session.gate(
        lambda: qualify.qualify_stage3(session.bundle, spec, session.test_hash),
        lambda error: session.repair_flows(spec, error),
    )
    if workspace or session.stage_result()["repair_rounds"]:
        qualify.qualify_stage2(session.bundle, spec)
    for stage_name, check in discovery:
        session.stage = stage_name
        session.record_metrics(check(), update_stage=True)


def build_with_api(session: BuildSession, spec: SpecPack) -> None:
    _build_api_pre_stage3(session, spec)
    _build_api_stage3(session, spec)


def build_with_codex(session: BuildSession, spec: SpecPack) -> None:
    frozen = {name: hashlib.sha256((session.bundle / name).read_bytes()).hexdigest() for name in ("spec_pack.json", "env.toml")}
    gates = (
        ("stage1", lambda: qualify.qualify_stage1(session.bundle, spec, min_seed_rows=session.minimum)),
        ("stage2", lambda: qualify.qualify_stage2(session.bundle, spec)),
        *discovery_checks(session, spec),
        ("stage3", lambda: qualify.qualify_stage3(session.bundle, spec, session.test_hash)),
    )
    session.report["spec_pack_sha256"] = frozen["spec_pack.json"]
    with TemporaryDirectory(prefix="foundry-codex-", dir="/tmp") as scratch:
        workspace = Path(scratch)
        for name in frozen:
            (workspace / name).write_bytes((session.bundle / name).read_bytes())

        def generate(prompt: str) -> None:
            try:
                CodexBuilderBackend().build(workspace, prompt)
            finally:
                for name, digest in frozen.items():
                    qualify.verify_frozen_bytes(workspace / name, digest)
                    qualify.verify_frozen_bytes(session.bundle / name, digest)

        def check_all() -> None:
            session.stage = "builder"
            for name in _CODEX_FILES:
                data = _safe_child_bytes(workspace, name)
                dst = session.bundle / name
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)
                if name == TEST_FILE:
                    session.test_hash = frozen.setdefault(TEST_FILE, hashlib.sha256(data).hexdigest())
            for stage, check in gates:
                session.stage = stage
                if stage == "stage3":
                    session.stage_result()["test_sha256"] = session.test_hash
                session.check(check)
                if stage == "stage1":
                    frozen["env.toml"] = hashlib.sha256((session.bundle / "env.toml").read_bytes()).hexdigest()
                    (workspace / "env.toml").write_bytes((session.bundle / "env.toml").read_bytes())
            for name, digest in frozen.items():
                qualify.verify_frozen_bytes(session.bundle / name, digest)

        session.stage = "builder"
        generate("\n\n".join((_CODEX, _SEED.format(minimum=session.minimum), _RUNTIME, _WORKSPACE, _TESTS, session.text("spec_pack.json"))))
        session.retry(check_all, lambda error: generate(_repair_summary(session.stage, error)))


BUILDERS: Mapping[str, EnvBuilder] = {"api": build_with_api, "codex": build_with_codex}


def _repair_summary(stage: str, error: str) -> str:
    messages = [line.strip() for line in error.splitlines() if line.startswith(("E ", "FAILED "))
                or re.match(r"^[\w.]+(?:Error|Exception): ", line)]
    detail = "\n".join(messages)[-3000:] if messages else error.splitlines()[-1]
    if stage == "hidden_sensitivity":
        stage, detail = "runtime", PROMPTS["repair_private"].strip()
    return json.dumps({
        "stage": stage, "error": detail,
        "task": f"Repair the source files. Preserve spec_pack.json, env.toml, and {TEST_FILE} byte for byte.",
    })


def _heal_shell_pre_stage3(
    session: BuildSession, base_spec: SpecPack, spec: SpecPack, docs: Mapping[str, str],
    builder_name: str, failure: str,
) -> SpecPack:
    out = session.bundle
    session.stage = "shell_heal"
    session.report["repair_rounds"] += 1
    healed, heal_metrics = complete_spec_shell(
        base_spec, docs, session, shell_gaps(spec) or ["pre_stage3_failure"], failure=failure,
    )
    session.stage_result().update(passed=True, **heal_metrics)
    for subdir in ("seed", "runtime"):
        rmtree(out / subdir, ignore_errors=True)
    for stale_file in ("discovery_graph.json", "policy_index.json"):
        (out / "qualification" / stale_file).unlink(missing_ok=True)
    for stale_stage in ("stage1", "stage2", "public_discovery", "hidden_sensitivity"):
        session.report["stage_results"].pop(stale_stage, None)
    for stale_key in (
        "seed_workspace_doc_count", "discovery_graph_path", "discovery_summary",
        "public_write_tool_count", "rekeyed_deterministic", "attribute_sensitive", "workspace_sensitive",
    ):
        session.report.pop(stale_key, None)
    session.report.update(seed_row_count=None, fk_depth=None, policy_count=0, policy_index_path=None)
    save_spec_pack(healed, out / "spec_pack.json")
    write_env_toml(out, healed, builder=builder_name, seed_workspace=False)
    session.report.update(tool_count=len(healed.tools), table_count=len(healed.entities))
    return healed


def compile_environment(
    doc_paths: Sequence[Path], out_dir: Path, backend: CodeGenBackend, *,
    max_repair_rounds: int = 3, min_seed_rows: int = 60, parent_bundle_digest: str | None = None,
    builder: Literal["api", "codex"] | EnvBuilder = "api",
) -> dict[str, Any]:
    if max_repair_rounds < 0 or min_seed_rows < 0:
        raise ValueError("repair budget and minimum seed rows must be nonnegative")
    if callable(builder):
        builder_fn: EnvBuilder = builder
        builder_name = getattr(builder, "__name__", type(builder).__name__)
    else:
        if builder not in BUILDERS:
            raise ValueError(f"unknown builder: {builder!r}")
        builder_fn = BUILDERS[builder]
        builder_name = builder
    out = out_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)
    session = BuildSession(out, backend, max_repair_rounds, min_seed_rows, parent_bundle_digest, builder_name)
    try:
        if not doc_paths or len({path.name for path in doc_paths}) != len(doc_paths):
            raise ValueError("provide source documents with distinct filenames")
        source_dir = out / "sources"
        source_dir.mkdir(exist_ok=True)
        sources = [source_dir / path.name for path in doc_paths]
        for src, dst in zip(doc_paths, sources, strict=True):
            dst.write_bytes(src.read_bytes())
        base_spec, ingest_metrics = ingest_documents(sources, session)
        session.stage_result().update(passed=True, **ingest_metrics)
        docs = {p.name: p.read_text(encoding="utf-8") for p in sources}
        spec, shell_synthesized, shell_attempts = base_spec, False, 1
        if gaps := shell_gaps(base_spec):
            session.stage = "shell_synthesize"
            spec, shell_metrics = complete_spec_shell(base_spec, docs, session, gaps)
            session.stage_result().update(passed=True, **shell_metrics)
            shell_synthesized, shell_attempts = True, shell_metrics["attempts"]
        save_spec_pack(spec, out / "spec_pack.json")
        write_env_toml(out, spec, builder=builder_name, seed_workspace=False)
        session.report.update(tool_count=len(spec.tools), table_count=len(spec.entities), builder=builder_name)
        if shell_synthesized and builder_fn is build_with_api and max_repair_rounds > 0:
            try:
                _build_api_pre_stage3(session, spec)
            except QualificationError as exc:
                if session.test_hash:
                    raise
                spec = _heal_shell_pre_stage3(session, base_spec, spec, docs, builder_name, str(exc))
                _build_api_pre_stage3(session, spec)
            _build_api_stage3(session, spec)
        else:
            builder_fn(session, spec)
        if session.test_hash:
            qualify.verify_frozen_bytes(out / TEST_FILE, session.test_hash)
        digest = write_env_manifest(out)
        session.report.update(
            qualified=True,
            one_shot_passed=not session.report["repair_rounds"] and ingest_metrics["attempts"] == 1 and shell_attempts == 1,
            bundle_digest=digest,
        )
        if builder_fn is build_with_codex or qualify.is_two_plane_spec(spec):
            session.report["gate_results"] = dict.fromkeys(
                ("seed_and_runtime", "public_discovery", "hidden_sensitivity", "business_flows"), True,
            )
    except Exception as exc:
        result = session.stage_result()
        message = str(exc)
        if message not in result["errors"]:
            result["errors"].append(f"{type(exc).__name__}: {message}")
        if isinstance(exc, FrozenTestError):
            raise
    finally:
        session.report.update(tokens=session.usage.tokens(), latency_s=session.usage.latency_s)
        session.write("qualification/report.json", json.dumps(session.report, indent=2, sort_keys=True))
    return session.report
