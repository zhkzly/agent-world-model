"""Cold-mount versioned EnvPackage v1 bundles under the runtime contract."""

from __future__ import annotations

import hashlib
import json
import sys
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from importlib.abc import MetaPathFinder
from importlib.machinery import SOURCE_SUFFIXES, FileFinder, ModuleSpec, SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from shutil import copyfile
from types import CodeType, ModuleType
from typing import Any, Literal, Protocol
from uuid import uuid4

from foundry_v2.snapshot import backup_sqlite, backup_workspace, open_readonly_sqlite
from foundry_v2.spec_pack import SpecPack, load_spec_pack, save_spec_pack
from foundry_v2.types import Environment, canonical_json_bytes

ENV_PACKAGE_SCHEMA_VERSION = "foundry-env/1"
PolicyRole = Literal["train_eval", "sealed_ood_eval"]

_GENERATED_PREFIX = "_foundry_generated_"
_MANIFEST_NAME = "MANIFEST.sha256"
_ENV_TOML_NAME = "env.toml"
_REQUIRED_PACKAGE_FILES = frozenset({"env.toml", "spec_pack.json", "runtime/service.py", "seed/seed.db"})
_TOP_KEYS = frozenset({
    "schema_version", "domain_id", "version", "policy_role", "builder",
    "entrypoint", "spec_pack", "seed_db", "seed_workspace", "capabilities",
})
_CAP_KEYS = frozenset({"workspace", "entity_searches"})
_WS_KEYS = frozenset({
    "list_tool", "read_tool", "path_arg", "path_field", "content_arg", "content_field", "list_folder_arg",
})
_SEARCH_KEYS = frozenset({"table", "search_tool", "query_arg", "label_column", "disambiguator_columns"})


class EnvironmentFactory(Protocol):
    def __call__(self, work_db: Path, seed_override: Path | None = None) -> Environment: ...


@dataclass(frozen=True, slots=True)
class WorkspaceCapability:
    list_tool: str
    read_tool: str
    path_arg: str = "path"
    path_field: str = "path"
    content_arg: str = "content"
    content_field: str = "content"
    list_folder_arg: str = ""


@dataclass(frozen=True, slots=True)
class EntitySearchCapability:
    table: str
    search_tool: str
    query_arg: str
    label_column: str
    disambiguator_columns: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EnvCapabilities:
    workspace: WorkspaceCapability | None = None
    entity_searches: tuple[EntitySearchCapability, ...] = ()

    def search_for_tool(self, tool_name: str) -> EntitySearchCapability | None:
        return next((cap for cap in self.entity_searches if cap.search_tool == tool_name), None)

    def search_for_table(self, table: str) -> EntitySearchCapability | None:
        return next((cap for cap in self.entity_searches if cap.table == table), None)


@dataclass(frozen=True, slots=True)
class EnvPackageMeta:
    schema_version: str
    domain_id: str
    version: str
    policy_role: PolicyRole
    builder: str
    entrypoint: str
    spec_pack: str
    seed_db: str
    seed_workspace: str | None
    capabilities: EnvCapabilities


@dataclass(frozen=True, slots=True)
class LoadedEnvironment:
    spec_pack: SpecPack
    bundle_dir: Path
    seed_db: Path
    primary_keys: dict[str, tuple[str, ...]]
    write_tools: frozenset[str]
    timeout_code: str
    timeout_message: str
    env_factory: EnvironmentFactory
    bundle_digest: str
    seed_workspace: Path | None = None
    policy_role: PolicyRole = "train_eval"
    capabilities: EnvCapabilities = EnvCapabilities()
    bundle_verifier: Callable[[], str] | None = None

    def verify_bundle(self) -> str:
        if self.bundle_verifier is not None:
            return self.bundle_verifier()
        actual = compute_bundle_digest(self.bundle_dir)
        if actual != self.bundle_digest:
            raise ValueError(f"loaded bundle changed on disk: {self.bundle_dir}")
        return actual

    def with_seed(self, seed: Path, workspace: Path | None) -> LoadedEnvironment:
        def build(work_db: Path, seed_override: Path | None = None) -> Environment:
            return self.env_factory(work_db, seed_override or seed)

        return replace(self, seed_db=seed, seed_workspace=workspace, env_factory=build)


class _FreshSourceLoader(SourceFileLoader):
    def get_code(self, fullname: str) -> CodeType:
        return compile(self.get_data(self.path), self.path, "exec")


class _BundleFinder(MetaPathFinder):
    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        if path is None or not fullname.startswith(_GENERATED_PREFIX):
            return None
        for directory in path:
            finder = FileFinder(directory, (_FreshSourceLoader, SOURCE_SUFFIXES))
            if spec := finder.find_spec(fullname):
                return spec
        raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)


sys.meta_path.insert(0, _BundleFinder())


def load_source_module(path: Path) -> ModuleType:
    """Load an entry point and its relative imports directly from source."""
    pkg_name = f"{_GENERATED_PREFIX}{uuid4().hex}"
    package = ModuleType(pkg_name)
    package.__path__ = [str(path.parent)]
    package.__package__ = pkg_name
    source = _FreshSourceLoader(f"{pkg_name}.{path.stem}", str(path))
    spec = spec_from_file_location(source.name, path, loader=source)
    assert spec is not None
    module = module_from_spec(spec)
    sys.modules[pkg_name] = package
    sys.modules[module.__name__] = module
    try:
        source.exec_module(module)
    except BaseException:
        for name in tuple(sys.modules):
            if name == pkg_name or name.startswith(f"{pkg_name}."):
                sys.modules.pop(name, None)
        raise
    setattr(package, path.stem, module)
    return module


def episode_workspace(work_db: Path) -> Path:
    return work_db.with_suffix(".workspace")


def workspace_texts(workspace: Path) -> Iterator[tuple[Path, str]]:
    for path in sorted(workspace.rglob("*")):
        if path.is_file() and not path.is_symlink():
            yield path.relative_to(workspace), path.read_text(encoding="utf-8", errors="replace")


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"{label} is a symlink: {path}")


def _reject_root_symlink(bundle_dir: Path) -> Path:
    _reject_symlink(bundle_dir, "bundle directory")
    return bundle_dir.resolve()


def _require_nonempty_str(mapping: Mapping[str, Any], key: str, *, context: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{context}.{key} must be a non-empty string")
    return value


def _reject_unknown_keys(mapping: Mapping[str, Any], allowed: frozenset[str], *, context: str) -> None:
    if extra := set(mapping) - allowed:
        raise ValueError(f"{context}: unknown key(s) {sorted(extra)!r}")


def _parse_workspace_cap(raw: Any) -> WorkspaceCapability:
    if not isinstance(raw, Mapping):
        raise ValueError("capabilities.workspace must be a table")
    _reject_unknown_keys(raw, _WS_KEYS, context="capabilities.workspace")
    folder_arg = raw.get("list_folder_arg", "")
    if not isinstance(folder_arg, str):
        raise ValueError("capabilities.workspace.list_folder_arg must be a string")
    return WorkspaceCapability(
        list_tool=_require_nonempty_str(raw, "list_tool", context="capabilities.workspace"),
        read_tool=_require_nonempty_str(raw, "read_tool", context="capabilities.workspace"),
        path_arg=_require_nonempty_str(raw, "path_arg", context="capabilities.workspace"),
        path_field=_require_nonempty_str(raw, "path_field", context="capabilities.workspace"),
        content_arg=_require_nonempty_str(raw, "content_arg", context="capabilities.workspace"),
        content_field=_require_nonempty_str(raw, "content_field", context="capabilities.workspace"),
        list_folder_arg=folder_arg,
    )


def _parse_entity_search_cap(raw: Any, idx: int) -> EntitySearchCapability:
    ctx = f"capabilities.entity_searches[{idx}]"
    if not isinstance(raw, Mapping):
        raise ValueError(f"{ctx} must be a table")
    _reject_unknown_keys(raw, _SEARCH_KEYS, context=ctx)
    disambig = raw.get("disambiguator_columns", ())
    if not isinstance(disambig, list) or any(not isinstance(c, str) or not c.strip() for c in disambig):
        if disambig != ():
            raise ValueError(f"{ctx}.disambiguator_columns must be a list of non-empty strings")
    return EntitySearchCapability(
        table=_require_nonempty_str(raw, "table", context=ctx),
        search_tool=_require_nonempty_str(raw, "search_tool", context=ctx),
        query_arg=_require_nonempty_str(raw, "query_arg", context=ctx),
        label_column=_require_nonempty_str(raw, "label_column", context=ctx),
        disambiguator_columns=tuple(disambig),
    )


def parse_env_toml(path: Path) -> EnvPackageMeta:
    """Parse and structurally validate env.toml without inspecting sibling runtime/seed files."""
    _reject_symlink(path, _ENV_TOML_NAME)
    if not path.is_file():
        raise FileNotFoundError(f"missing {_ENV_TOML_NAME}: {path}")
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    _reject_unknown_keys(raw, _TOP_KEYS, context="env.toml")
    if raw.get("schema_version") != ENV_PACKAGE_SCHEMA_VERSION:
        raise ValueError(f"env.toml schema_version must be {ENV_PACKAGE_SCHEMA_VERSION!r}")
    policy_role = raw.get("policy_role")
    if policy_role not in ("train_eval", "sealed_ood_eval"):
        raise ValueError(f"env.toml policy_role invalid: {policy_role!r}")
    expected_paths = {"entrypoint": "runtime/service.py", "spec_pack": "spec_pack.json", "seed_db": "seed/seed.db"}
    for key, pinned in expected_paths.items():
        if raw.get(key) != pinned:
            raise ValueError(f"env.toml.{key} must equal {pinned!r}, got {raw.get(key)!r}")
    seed_workspace = raw.get("seed_workspace")
    if seed_workspace is not None and seed_workspace != "seed/seed_workspace":
        raise ValueError("env.toml.seed_workspace must equal 'seed/seed_workspace' when present")
    caps_raw = raw.get("capabilities", {})
    if not isinstance(caps_raw, Mapping):
        raise ValueError("env.toml.capabilities must be a table")
    _reject_unknown_keys(caps_raw, _CAP_KEYS, context="env.toml.capabilities")
    ws_cap = _parse_workspace_cap(caps_raw["workspace"]) if "workspace" in caps_raw else None
    searches_raw = caps_raw.get("entity_searches", ())
    if not isinstance(searches_raw, (list, tuple)):
        raise ValueError("capabilities.entity_searches must be an array of tables")
    searches = tuple(_parse_entity_search_cap(item, i) for i, item in enumerate(searches_raw))
    if len({s.table for s in searches}) != len(searches) or len({s.search_tool for s in searches}) != len(searches):
        raise ValueError("capabilities.entity_searches must not repeat tables or search tools")
    return EnvPackageMeta(
        schema_version=ENV_PACKAGE_SCHEMA_VERSION,
        domain_id=_require_nonempty_str(raw, "domain_id", context="env.toml"),
        version=_require_nonempty_str(raw, "version", context="env.toml"),
        policy_role=policy_role,
        builder=_require_nonempty_str(raw, "builder", context="env.toml"),
        entrypoint="runtime/service.py",
        spec_pack="spec_pack.json",
        seed_db="seed/seed.db",
        seed_workspace=seed_workspace,
        capabilities=EnvCapabilities(workspace=ws_cap, entity_searches=searches),
    )


def render_env_toml(meta: EnvPackageMeta) -> str:
    """Serialize EnvPackageMeta to canonical TOML and verify stdlib tomllib round-trip."""
    q = json.dumps
    lines = [
        f"schema_version = {q(meta.schema_version)}",
        f"domain_id = {q(meta.domain_id)}",
        f"version = {q(meta.version)}",
        f"policy_role = {q(meta.policy_role)}",
        f"builder = {q(meta.builder)}",
        f"entrypoint = {q(meta.entrypoint)}",
        f"spec_pack = {q(meta.spec_pack)}",
        f"seed_db = {q(meta.seed_db)}",
    ]
    if meta.seed_workspace is not None:
        lines.append(f"seed_workspace = {q(meta.seed_workspace)}")
    ws = meta.capabilities.workspace
    if ws is not None:
        lines.extend([
            "",
            "[capabilities.workspace]",
            f"list_tool = {q(ws.list_tool)}",
            f"read_tool = {q(ws.read_tool)}",
            f"path_arg = {q(ws.path_arg)}",
            f"path_field = {q(ws.path_field)}",
            f"content_arg = {q(ws.content_arg)}",
            f"content_field = {q(ws.content_field)}",
            f"list_folder_arg = {q(ws.list_folder_arg)}",
        ])
    for cap in meta.capabilities.entity_searches:
        lines.extend([
            "",
            "[[capabilities.entity_searches]]",
            f"table = {q(cap.table)}",
            f"search_tool = {q(cap.search_tool)}",
            f"query_arg = {q(cap.query_arg)}",
            f"label_column = {q(cap.label_column)}",
            f"disambiguator_columns = {q(list(cap.disambiguator_columns))}",
        ])
    rendered = "\n".join(lines) + "\n"
    tomllib.loads(rendered)
    return rendered


def _schema_props(schema: Mapping[str, Any]) -> dict[str, Any]:
    raw = schema.get("properties")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _schema_required(schema: Mapping[str, Any]) -> tuple[str, ...]:
    raw = schema.get("required")
    return tuple(str(x) for x in raw) if isinstance(raw, (list, tuple)) else ()


def has_output_field(schema: Any, field: str) -> bool:
    if isinstance(schema, Mapping):
        props = schema.get("properties")
        return (isinstance(props, Mapping) and field in props) or any(has_output_field(v, field) for v in schema.values())
    return isinstance(schema, list) and any(has_output_field(v, field) for v in schema)


def _enum_arg_for_prefixes(props: Mapping[str, Any], prefixes: set[str]) -> str:
    return next(
        (k for k, v in props.items() if isinstance(v, Mapping) and isinstance(ev := v.get("enum"), list) and (set(map(str, ev)) & prefixes)),
        "",
    )


def infer_capabilities(spec: SpecPack) -> EnvCapabilities:
    """Infer structural search and workspace capabilities at build/packaging time."""
    all_pks = {col for entity in spec.entities for col in entity.primary_key}
    read_tools = [t for t in spec.tools if not t.is_write]
    search_prefixes = ("search_", "find_", "lookup_")
    ordered_reads = sorted(read_tools, key=lambda t: 0 if t.name.startswith(search_prefixes) else 1)
    searches: list[EntitySearchCapability] = []
    for entity in spec.entities:
        if len(entity.primary_key) != 1 or not entity.natural_keys:
            continue
        for tool in ordered_reads:
            if not tool.name.endswith(f"_{entity.table}") or tool.mutates_workspace_paths:
                continue
            props, req = _schema_props(tool.input_schema), _schema_required(tool.input_schema)
            if set(req) & all_pks:
                continue
            opt_strs = [k for k, v in props.items() if k not in req and isinstance(v, Mapping) and v.get("type") == "string" and "enum" not in v]
            query_arg = (
                "query" if "query" in props else
                "q" if "q" in props else
                next((k for k in entity.natural_keys if k in props), "")
                or (req[0] if len(req) == 1 and isinstance(props.get(req[0]), Mapping)
                    and props[req[0]].get("type") == "string" and "enum" not in props[req[0]] else "")
                or (opt_strs[0] if not req and tool.name.startswith(search_prefixes) and len(opt_strs) == 1 else "")
            )
            if query_arg:
                non_id = [k for k in entity.natural_keys if k not in all_pks and not any(k.endswith(f"_{pk}") for pk in all_pks)]
                if keys_ord := non_id or [k for k in entity.natural_keys if k not in entity.primary_key]:
                    searches.append(EntitySearchCapability(entity.table, tool.name, query_arg, keys_ord[0], tuple(keys_ord[1:])))
                    break

    ws_cap: WorkspaceCapability | None = None
    ws_writes = [t for t in spec.tools if t.is_write and t.mutates_workspace_paths]
    if ws_writes:
        w_req = list(_schema_required(ws_writes[0].input_schema))
        ws_prefixes = {p.split("/", 1)[0] for wt in ws_writes for p in wt.mutates_workspace_paths if p}
        search_names = {s.search_tool for s in searches}
        read_cands = [t for t in read_tools if len(r := _schema_required(t.input_schema)) == 1 and r[0] in w_req and r[0] not in all_pks]
        read_t = next((t for t in read_cands if "path" in _schema_required(t.input_schema)[0].lower()), read_cands[0] if read_cands else None)
        path_arg = _schema_required(read_t.input_schema)[0] if read_t else "path"
        content_arg = next(
            (k for k in ("content", "body", "text") if k in w_req and k != path_arg),
            next((k for k in w_req if k != path_arg and k not in all_pks), "content"),
        )
        out_props = _schema_props(read_t.output_schema) if read_t else {}
        path_field = path_arg if path_arg in out_props or not out_props else next(iter(out_props), path_arg)
        content_field = content_arg if content_arg in out_props or not out_props else next(
            (k for k in out_props if k != path_field), content_arg,
        )
        list_cands = [t for t in read_tools if t is not read_t and t.name not in search_names and not (set(_schema_required(t.input_schema)) & all_pks)]
        list_t = next(
            (t for t in list_cands if _enum_arg_for_prefixes(_schema_props(t.input_schema), ws_prefixes) or has_output_field(t.output_schema, path_field)),
            next((t for t in list_cands if any(isinstance(v, Mapping) and "enum" in v for v in _schema_props(t.input_schema).values()) or "list" in t.name), None),
        )
        list_props = _schema_props(list_t.input_schema) if list_t else {}
        folder_arg = _enum_arg_for_prefixes(list_props, ws_prefixes) or next(
            (k for k, v in list_props.items() if isinstance(v, Mapping) and "enum" in v), "",
        )
        if read_t and list_t:
            ws_cap = WorkspaceCapability(list_t.name, read_t.name, path_arg, path_field, content_arg, content_field, folder_arg)
    return EnvCapabilities(workspace=ws_cap, entity_searches=tuple(searches))


def _collect_package_hashes(bundle_dir: Path) -> dict[str, str]:
    root = _reject_root_symlink(bundle_dir)
    for top_file in (_ENV_TOML_NAME, "spec_pack.json", _MANIFEST_NAME):
        _reject_symlink(root / top_file, top_file)
    hashes: dict[str, str] = {}
    for top_file in (_ENV_TOML_NAME, "spec_pack.json"):
        path = root / top_file
        if path.is_file():
            hashes[top_file] = file_sha256(path)
    for top_dir in ("runtime", "seed", "sources", "resources"):
        subdir = root / top_dir
        _reject_symlink(subdir, top_dir)
        if not subdir.exists():
            continue
        if not subdir.is_dir():
            raise ValueError(f"bundle entry must be a directory: {top_dir}")
        for entry in sorted(subdir.rglob("*")):
            rel = entry.relative_to(root)
            if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
                continue
            _reject_symlink(entry, rel.as_posix())
            if not entry.is_file():
                continue
            posix = rel.as_posix()
            in_ws = top_dir == "seed" and len(rel.parts) >= 2 and rel.parts[1] == "seed_workspace"
            keep = (
                (top_dir in ("sources", "resources"))
                or (top_dir == "runtime" and entry.suffix == ".py")
                or (top_dir == "seed" and (posix == "seed/seed.db" or in_ws or entry.suffix in {".py", ".sql"}))
            )
            if keep:
                hashes[posix] = file_sha256(entry)
    if missing := _REQUIRED_PACKAGE_FILES - hashes.keys():
        raise FileNotFoundError(f"missing bundle artifacts: {sorted(missing)}")
    return hashes


def compute_bundle_digest(bundle_dir: Path) -> str:
    """Hash canonical EnvPackage v1 artifacts cleanly, excluding qualification/ and MANIFEST.sha256."""
    return hashlib.sha256(canonical_json_bytes(_collect_package_hashes(bundle_dir))).hexdigest()


def write_env_manifest(bundle_dir: Path) -> str:
    root = _reject_root_symlink(bundle_dir)
    hashes = _collect_package_hashes(root)
    manifest = root / _MANIFEST_NAME
    _reject_symlink(manifest, _MANIFEST_NAME)
    lines = [f"{hashes[name]}  {name}\n" for name in sorted(hashes)]
    manifest.write_text("".join(lines), encoding="utf-8")
    return hashlib.sha256(canonical_json_bytes(hashes)).hexdigest()


def verify_env_manifest(bundle_dir: Path) -> str:
    root = _reject_root_symlink(bundle_dir)
    manifest = root / _MANIFEST_NAME
    _reject_symlink(manifest, _MANIFEST_NAME)
    if not manifest.is_file():
        raise FileNotFoundError(f"missing {_MANIFEST_NAME}: {manifest}")
    recorded: dict[str, str] = {}
    for line_no, raw in enumerate(manifest.read_text(encoding="utf-8").splitlines(), 1):
        if "  " not in raw:
            raise ValueError(f"malformed {_MANIFEST_NAME} line {line_no}")
        digest_hex, rel_path = raw.split("  ", 1)
        if len(digest_hex) != 64 or any(c not in "0123456789abcdef" for c in digest_hex) or rel_path in recorded:
            raise ValueError(f"invalid entry in {_MANIFEST_NAME} line {line_no}")
        recorded[rel_path] = digest_hex
    actual = _collect_package_hashes(root)
    if recorded != actual:
        raise ValueError(f"manifest mismatch in {root}: expected {sorted(recorded)}, actual {sorted(actual)}")
    return hashlib.sha256(canonical_json_bytes(actual)).hexdigest()


def write_env_toml(
    bundle_dir: Path,
    spec_pack: SpecPack,
    *,
    builder: str = "manual",
    policy_role: PolicyRole = "train_eval",
    seed_workspace: bool | None = None,
    capabilities: EnvCapabilities | None = None,
) -> Path:
    root = _reject_root_symlink(bundle_dir)
    root.mkdir(parents=True, exist_ok=True)
    has_ws = (root / "seed" / "seed_workspace").is_dir() if seed_workspace is None else seed_workspace
    caps = capabilities if capabilities is not None else infer_capabilities(spec_pack)
    meta = EnvPackageMeta(
        schema_version=ENV_PACKAGE_SCHEMA_VERSION,
        domain_id=spec_pack.domain_id,
        version=spec_pack.version,
        policy_role=policy_role,
        builder=builder,
        entrypoint="runtime/service.py",
        spec_pack="spec_pack.json",
        seed_db="seed/seed.db",
        seed_workspace="seed/seed_workspace" if has_ws else None,
        capabilities=caps,
    )
    target = root / _ENV_TOML_NAME
    _reject_symlink(target, _ENV_TOML_NAME)
    target.write_text(render_env_toml(meta), encoding="utf-8")
    return target


def write_env_package(
    bundle_dir: Path,
    spec_pack: SpecPack,
    *,
    runtime_files: Mapping[str, str],
    seed_files: Mapping[str, str] | None = None,
    seed_db: Path | None = None,
    seed_workspace: Path | None = None,
    builder: str = "manual",
    policy_role: PolicyRole = "train_eval",
    capabilities: EnvCapabilities | None = None,
    seal: bool = True,
) -> Path:
    """Materialize a complete EnvPackage v1 directory layout cleanly."""
    root = _reject_root_symlink(bundle_dir)
    root.mkdir(parents=True, exist_ok=True)
    save_spec_pack(spec_pack, root / "spec_pack.json")
    for rel, content in runtime_files.items():
        dst = root / "runtime" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    (root / "seed").mkdir(parents=True, exist_ok=True)
    for rel, content in (seed_files or {}).items():
        dst = root / "seed" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    if seed_db is not None:
        if seed_db.suffix == ".db" and seed_db.stat().st_size > 0:
            backup_sqlite(seed_db, root / "seed" / "seed.db")
        else:
            copyfile(seed_db, root / "seed" / "seed.db")
    if seed_workspace is not None:
        backup_workspace(seed_workspace, root / "seed" / "seed_workspace")
    write_env_toml(
        root, spec_pack, builder=builder, policy_role=policy_role,
        seed_workspace=(root / "seed" / "seed_workspace").is_dir(), capabilities=capabilities,
    )
    if seal:
        write_env_manifest(root)
    return root


def _validate_capabilities(caps: EnvCapabilities, spec: SpecPack, seed_db: Path) -> None:
    tools = {t.name: t for t in spec.tools}
    entities = {e.table: e for e in spec.entities}
    if ws := caps.workspace:
        for name in (ws.list_tool, ws.read_tool):
            tool = tools.get(name)
            if tool is None or tool.is_write:
                raise ValueError(f"workspace capability tool missing or write: {name!r}")
        if ws.path_arg not in _schema_props(tools[ws.read_tool].input_schema):
            raise ValueError(f"workspace read_tool missing path_arg {ws.path_arg!r}")
        if ws.list_folder_arg and ws.list_folder_arg not in _schema_props(tools[ws.list_tool].input_schema):
            raise ValueError(f"workspace list_tool missing list_folder_arg {ws.list_folder_arg!r}")
        for wt in (t for t in spec.tools if t.is_write and t.mutates_workspace_paths):
            props = _schema_props(wt.input_schema)
            if ws.path_arg not in props or ws.content_arg not in props:
                raise ValueError(f"workspace write tool {wt.name!r} missing {ws.path_arg!r}/{ws.content_arg!r}")
    if not caps.entity_searches:
        return
    with closing(open_readonly_sqlite(seed_db)) as conn:
        for es in caps.entity_searches:
            entity = entities.get(es.table)
            tool = tools.get(es.search_tool)
            if entity is None or tool is None or tool.is_write:
                raise ValueError(f"invalid entity search capability: {es.table!r} / {es.search_tool!r}")
            if es.query_arg not in _schema_props(tool.input_schema):
                raise ValueError(f"{es.search_tool}: missing query_arg {es.query_arg!r}")
            cols = (es.label_column, *es.disambiguator_columns)
            if entity.columns:
                declared = set(entity.columns) | set(entity.natural_keys)
                if missing := set(cols) - declared:
                    raise ValueError(f"{es.table}: undeclared capability columns {sorted(missing)!r}")
            db_cols = {str(r[1]) for r in conn.execute("SELECT cid, name FROM pragma_table_info(?)", (es.table,))}
            if missing_db := set(cols) - db_cols:
                raise ValueError(f"{es.table}: capability columns absent in SQLite schema {sorted(missing_db)!r}")


def mount_env_package(bundle_dir: Path, spec: SpecPack | None = None, *, verify_manifest: bool = True) -> LoadedEnvironment:
    """Mount an EnvPackage v1 bundle with strict meta, capability, SQLite, and digest verification."""
    bundle = _reject_root_symlink(bundle_dir)
    meta = parse_env_toml(bundle / _ENV_TOML_NAME)
    _reject_symlink(bundle / meta.spec_pack, "spec_pack.json")
    loaded_spec = spec if spec is not None else load_spec_pack(bundle / meta.spec_pack)
    if meta.domain_id != loaded_spec.domain_id or meta.version != loaded_spec.version:
        raise ValueError("env.toml domain_id/version mismatch against spec_pack.json")
    seed = bundle / meta.seed_db
    seed_ws = bundle / "seed" / "seed_workspace"
    _reject_symlink(seed_ws, "seed_workspace")
    if seed_ws.exists() and not seed_ws.is_dir():
        raise ValueError("seed/seed_workspace must be a directory")
    if seed_ws.is_dir() != (meta.seed_workspace is not None):
        raise ValueError("env.toml seed_workspace declaration disagrees with seed/seed_workspace on disk")
    digest = verify_env_manifest(bundle) if verify_manifest else compute_bundle_digest(bundle)
    _validate_capabilities(meta.capabilities, loaded_spec, seed)
    build = load_source_module(bundle / meta.entrypoint).build_environment

    def verify() -> str:
        try:
            current = verify_env_manifest(bundle) if verify_manifest else compute_bundle_digest(bundle)
        except (FileNotFoundError, ValueError) as exc:
            raise ValueError(f"loaded bundle changed on disk: {bundle} ({exc})") from exc
        if current != digest:
            raise ValueError(f"loaded bundle changed on disk: {bundle}")
        return current

    verify()

    def env_factory(work_db: Path, seed_override: Path | None = None) -> Environment:
        verify()
        source = (seed_override if seed_override is not None else seed).resolve()
        if not source.is_file():
            raise FileNotFoundError(source)
        if work_db.resolve() == source:
            raise ValueError("work_db must differ from the seed database")
        env = build(source, work_db.resolve())
        if not isinstance(env, Environment):
            raise TypeError("build_environment must return an Environment")
        return env

    return LoadedEnvironment(
        loaded_spec,
        bundle,
        seed,
        {entity.table: entity.primary_key for entity in loaded_spec.entities},
        frozenset(tool.name for tool in loaded_spec.tools if tool.is_write),
        loaded_spec.timeout_error_code if loaded_spec.timeout_error_code is not None else f"{loaded_spec.domain_id}.timeout",
        loaded_spec.timeout_error_message if loaded_spec.timeout_error_message is not None else "Tool call timed out",
        env_factory,
        digest,
        seed_ws if seed_ws.is_dir() else None,
        policy_role=meta.policy_role,
        capabilities=meta.capabilities,
        bundle_verifier=verify,
    )


def load_env_package(bundle_dir: Path) -> LoadedEnvironment:
    """Validate MANIFEST.sha256, env.toml, capabilities, and cold-mount an EnvPackage v1 bundle."""
    return mount_env_package(bundle_dir, verify_manifest=True)
