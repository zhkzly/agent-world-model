"""Canonical Artifact 2 (TaskDataset: foundry-taskset/1) & swappable TaskSampler contract."""

from __future__ import annotations

import json
import tomllib
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final, Literal, cast

from foundry_v2 import snapshot
from foundry_v2.env_gen.loader import LoadedEnvironment, file_sha256
from foundry_v2.episodes import EpisodeRecord, archive_raw_text, episode_json
from foundry_v2.proxy import FaultRule
from foundry_v2.run_bundle import (
    HEX64_RE,
    LoadedRunBundle,
    RunBundleWriter,
    RunEnvironment,
    RunKind,
    RunMeta,
    RunSplit,
    atomic_write_bytes,
    ledger_to_dicts,
    reject_symlink,
    verify_sha256_manifest,
    write_sha256_manifest,
)
from foundry_v2.snapshot import WorkspaceRule, WriteRule
from foundry_v2.task_spec import contracts, replay
from foundry_v2.task_spec.blueprint import (
    BUCKETS,
    AggregateCheck,
    MechanismTag,
    OutputSpec,
    ProcessSpec,
    RowMatch,
    Signature,
    SynthesisRequest,
    TaskBlueprint,
    WorkspaceMatch,
    compile_blueprint,
)
from foundry_v2.task_spec.replay import (
    effective_seed_path,
    effective_workspace_path,
    seed_override_relpath,
    validate_seed_relpath,
)
from foundry_v2.task_spec.screen import DriverFactory, check_static
from foundry_v2.types import JSONObject, SHA256Digest, canonical_json_bytes, is_json_object
from foundry_v2.verifier import ComplexityTier

__all__ = [
    "PUBLIC_TASK_SCHEMA_VERSION", "TASK_DATASET_SCHEMA_VERSION", "TASK_SETUP_SCHEMA_VERSION",
    "TASK_SOLUTION_SCHEMA_VERSION", "TASK_VERIFIER_SCHEMA_VERSION",
    "LoadedTaskDataset", "PublicTask", "TaskDatasetMeta", "TaskEnvironmentRef", "TaskSampler",
    "TaskSetup", "TaskVerifierSpec", "env_ref_from_loaded", "load_public_tasks", "load_task_dataset",
    "merge_task_datasets", "parse_dataset_toml", "run_task_dataset", "solution_from_episode",
    "solution_from_trial", "verify_task_dataset", "write_task_dataset",
]

TASK_DATASET_SCHEMA_VERSION: Final = "foundry-taskset/1"
PUBLIC_TASK_SCHEMA_VERSION: Final = "foundry-task-public/1"
TASK_SETUP_SCHEMA_VERSION: Final = "foundry-task-setup/1"
TASK_VERIFIER_SCHEMA_VERSION: Final = "foundry-task-verifier/1"
TASK_SOLUTION_SCHEMA_VERSION: Final = "foundry-task-solution/1"

_DATASET_TOML: Final = "dataset.toml"
_PUBLIC_TASKS: Final = "public/tasks.jsonl"
_PRIVATE_SETUP: Final = "private/setup.jsonl"
_PRIVATE_VERIFIERS: Final = "private/verifiers.jsonl"
_PRIVATE_SOLUTIONS: Final = "private/solutions.jsonl"
_MANIFEST_FILES: Final = (_DATASET_TOML, _PUBLIC_TASKS, _PRIVATE_SETUP, _PRIVATE_VERIFIERS, _PRIVATE_SOLUTIONS)


@dataclass(frozen=True, slots=True)
class TaskEnvironmentRef:
    env_digest: SHA256Digest
    seed_digest: SHA256Digest
    workspace_digest: SHA256Digest | None = None

    def __post_init__(self) -> None:
        if (not HEX64_RE.fullmatch(self.env_digest) or not HEX64_RE.fullmatch(self.seed_digest)
                or (self.workspace_digest is not None and not HEX64_RE.fullmatch(self.workspace_digest))):
            raise ValueError("TaskEnvironmentRef digests must be 64-hex SHA-256")


@dataclass(frozen=True, slots=True)
class TaskDatasetMeta:
    sampler_name: str
    task_count: int
    splits: Mapping[str, int]
    buckets: Mapping[str, int]
    environments: Mapping[str, TaskEnvironmentRef]
    schema_version: Literal["foundry-taskset/1"] = TASK_DATASET_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if (self.schema_version != TASK_DATASET_SCHEMA_VERSION or not self.sampler_name
                or self.task_count < 0 or not self.environments
                or sum(self.splits.values()) != self.task_count or sum(self.buckets.values()) != self.task_count
                or set(self.splits) - {"train", "dev_holdout", "sealed_ood"}
                or ("sealed_ood" in self.splits and len(self.splits) > 1)
                or set(self.buckets) - set(BUCKETS)):
            raise ValueError("invalid TaskDatasetMeta fields or counts")


@dataclass(frozen=True, slots=True)
class PublicTask:
    task_id: str
    domain_id: str
    scenario_family: str
    split: Literal["train", "dev_holdout", "sealed_ood"]
    complexity: ComplexityTier
    instruction: str
    reset_start: JSONObject | None
    allow_extended_output: bool
    style_register: str
    schema_version: Literal["foundry-task-public/1"] = PUBLIC_TASK_SCHEMA_VERSION


@dataclass(frozen=True, slots=True)
class TaskSetup:
    task_id: str
    domain_id: str
    bundle_digest: SHA256Digest
    seed_digest: SHA256Digest
    effective_workspace_digest: SHA256Digest | None
    seed_override_relpath: str | None
    fault_rules: tuple[FaultRule, ...]
    primary_entities: tuple[str, ...]
    tool_subgraph: tuple[str, ...]
    read_write_pattern: tuple[str, ...]
    signature_4d: Signature
    schema_version: Literal["foundry-task-setup/1"] = TASK_SETUP_SCHEMA_VERSION


@dataclass(frozen=True, slots=True)
class TaskVerifierSpec:
    task_id: str
    domain_id: str
    bucket: str
    mechanism_tag: MechanismTag
    policy_ids: tuple[str, ...]
    policy_id: str | None
    allowed_writes: tuple[WriteRule, ...]
    allowed_workspace_writes: tuple[WorkspaceRule, ...]
    state_assertions: tuple[RowMatch | AggregateCheck, ...]
    workspace_assertions: tuple[WorkspaceMatch, ...]
    process_spec: ProcessSpec
    output_spec: OutputSpec
    schema_version: Literal["foundry-task-verifier/1"] = TASK_VERIFIER_SCHEMA_VERSION


@dataclass(frozen=True, slots=True)
class LoadedTaskDataset:
    dataset_dir: Path
    meta: TaskDatasetMeta
    digest: SHA256Digest
    public_tasks: tuple[PublicTask, ...]
    blueprints: tuple[TaskBlueprint, ...]
    solutions: Mapping[tuple[str, str], JSONObject]


type TaskSampler = Callable[[LoadedEnvironment, Path, SynthesisRequest], LoadedTaskDataset]


def env_ref_from_loaded(loaded: LoadedEnvironment) -> TaskEnvironmentRef:
    ws_digest = snapshot.workspace_digest(loaded.seed_workspace) if loaded.seed_workspace is not None else None
    return TaskEnvironmentRef(loaded.verify_bundle(), file_sha256(loaded.seed_db), ws_digest)


def _split_blueprint(bp: TaskBlueprint, *, bundle_dir: Path | None = None) -> tuple[PublicTask, TaskSetup, TaskVerifierSpec]:
    rel = bp.seed_override_path
    if rel is not None:
        rel = validate_seed_relpath(seed_override_relpath(Path(rel), bundle_dir) if bundle_dir and Path(rel).is_absolute() else rel)
    extended = bool(bp.output_spec.expected_outcomes or bp.output_spec.checks_summary)
    return (
        PublicTask(bp.task_id, bp.domain_id, bp.scenario_family, bp.split, bp.complexity,
                   bp.instruction, bp.reset_start, extended, bp.style_register),
        TaskSetup(bp.task_id, bp.domain_id, bp.bundle_digest, bp.seed_digest, bp.effective_workspace_digest,
                  rel, bp.fault_rules, bp.primary_entities, bp.tool_subgraph, bp.read_write_pattern, bp.signature_4d),
        TaskVerifierSpec(bp.task_id, bp.domain_id, bp.bucket, bp.mechanism_tag, bp.policy_ids, bp.policy_id,
                         bp.allowed_writes, bp.allowed_workspace_writes, bp.state_assertions, bp.workspace_assertions,
                         bp.process_spec, bp.output_spec),
    )


def _join_blueprint(pub: PublicTask, setup: TaskSetup, ver: TaskVerifierSpec) -> TaskBlueprint:
    key = (pub.domain_id, pub.task_id)
    if key != (setup.domain_id, setup.task_id) or key != (ver.domain_id, ver.task_id) or ver.bucket not in BUCKETS:
        raise ValueError(f"mismatched keys or invalid bucket for {key}")
    if pub.allow_extended_output != bool(ver.output_spec.expected_outcomes or ver.output_spec.checks_summary):
        raise ValueError(f"{pub.task_id}: allow_extended_output disagrees with private/verifiers.jsonl")
    rel = validate_seed_relpath(setup.seed_override_relpath) if setup.seed_override_relpath is not None else None
    return TaskBlueprint(
        pub.task_id, pub.scenario_family, pub.domain_id, ver.bucket, pub.complexity, ver.mechanism_tag, ver.policy_ids,
        setup.bundle_digest, setup.seed_digest, rel, pub.reset_start, pub.instruction, pub.style_register,
        setup.fault_rules, ver.allowed_writes, ver.state_assertions, ver.process_spec, ver.output_spec,
        setup.primary_entities, setup.tool_subgraph, setup.read_write_pattern, setup.signature_4d,
        pub.split, ver.allowed_workspace_writes, ver.workspace_assertions, ver.policy_id, setup.effective_workspace_digest,
    )


def solution_from_trial(trial: Mapping[str, Any]) -> JSONObject:
    """Build a canonical foundry-task-solution/1 record (cycle-free; omits taskset_digest)."""
    keys = ("domain_id", "task_id", "policy", "system_prompt", "reset_observation", "tool_specs", "turns", "final_text")
    sol: dict[str, Any] = {"schema_version": TASK_SOLUTION_SCHEMA_VERSION, **{k: trial[k] for k in keys},
                           "ledger": trial.get("ledger", [])}
    if "final_text_surrogate_utf8" in trial:
        sol["final_text_surrogate_utf8"] = trial["final_text_surrogate_utf8"]
    archive_raw_text(sol, "final_text")
    return cast(JSONObject, sol)


def solution_from_episode(record: EpisodeRecord) -> JSONObject:
    return solution_from_trial({**record.to_public_view(), "ledger": ledger_to_dicts(record.ledger)})


def _render_dataset_toml(meta: TaskDatasetMeta) -> str:
    lines = [
        f"schema_version = {json.dumps(meta.schema_version)}",
        f"sampler_name = {json.dumps(meta.sampler_name)}",
        f"task_count = {meta.task_count}",
        "", "[splits]", *(f"{json.dumps(k)} = {meta.splits[k]}" for k in sorted(meta.splits)),
        "", "[buckets]", *(f"{json.dumps(k)} = {meta.buckets[k]}" for k in sorted(meta.buckets)),
    ]
    for domain in sorted(meta.environments):
        env = meta.environments[domain]
        lines.extend(["", f"[environments.{json.dumps(domain)}]",
                      f"env_digest = {json.dumps(env.env_digest)}", f"seed_digest = {json.dumps(env.seed_digest)}"])
        if env.workspace_digest is not None:
            lines.append(f"workspace_digest = {json.dumps(env.workspace_digest)}")
    return "\n".join(lines) + "\n"


def parse_dataset_toml(path: Path) -> TaskDatasetMeta:
    reject_symlink(path, _DATASET_TOML)
    if not path.is_file():
        raise FileNotFoundError(path)
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    if raw.get("schema_version") != TASK_DATASET_SCHEMA_VERSION:
        raise ValueError(f"unsupported dataset.toml schema_version: {raw.get('schema_version')!r}")
    envs_raw = raw.get("environments")
    if not isinstance(envs_raw, dict) or not envs_raw:
        raise ValueError("dataset.toml requires non-empty [environments]")
    envs = {str(d): TaskEnvironmentRef(str(e["env_digest"]), str(e["seed_digest"]), e.get("workspace_digest"))
            for d, e in envs_raw.items()}
    return TaskDatasetMeta(str(raw["sampler_name"]), int(raw["task_count"]),
                           {str(k): int(v) for k, v in (raw.get("splits") or {}).items()},
                           {str(k): int(v) for k, v in (raw.get("buckets") or {}).items()}, envs)


def _encode_dataclass(record: Any) -> bytes:
    payload = contracts.normalize_json(asdict(record))
    if not is_json_object(payload):
        raise ValueError("TaskDataset record must serialize to a finite JSON object")
    return canonical_json_bytes(payload) + b"\n"


def _parse_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in path.read_bytes().splitlines() if line.strip()]
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError(f"{path.name}: expected JSON object per line")
    return rows


def verify_task_dataset(dataset_dir: Path) -> SHA256Digest:
    reject_symlink(dataset_dir, "root")
    root = dataset_dir.resolve()
    for sub, allowed in (("public", {"tasks.jsonl"}), ("private", {"setup.jsonl", "verifiers.jsonl", "solutions.jsonl"})):
        sub_path = root / sub
        reject_symlink(sub_path, sub)
        if not sub_path.is_dir():
            raise FileNotFoundError(sub_path)
        if extra := {p.name for p in sub_path.iterdir()} - allowed:
            raise ValueError(f"unexpected files in {sub}/: {sorted(extra)}")
    return verify_sha256_manifest(root, _MANIFEST_FILES)


def _decode_public_tasks(root: Path, meta: TaskDatasetMeta) -> tuple[PublicTask, ...]:
    tasks: list[PublicTask] = []
    seen: set[tuple[str, str]] = set()
    for idx, raw in enumerate(_parse_jsonl(root / _PUBLIC_TASKS)):
        if raw.get("schema_version") != PUBLIC_TASK_SCHEMA_VERSION:
            raise ValueError(f"public/tasks.jsonl line {idx + 1}: invalid schema_version")
        task = cast(PublicTask, contracts.wire_record(PublicTask, raw, f"public/tasks.jsonl[{idx}]"))
        key = (task.domain_id, task.task_id)
        if key in seen or task.domain_id not in meta.environments:
            raise ValueError(f"duplicate task key or undeclared domain in public/tasks.jsonl: {key}")
        seen.add(key)
        tasks.append(task)
    if len(tasks) != meta.task_count or Counter(t.split for t in tasks) != Counter(meta.splits):
        raise ValueError("public/tasks.jsonl count or splits disagree with dataset.toml")
    return tuple(tasks)


def load_public_tasks(dataset_dir: Path) -> tuple[PublicTask, ...]:
    """Verify TaskDataset manifest and load ONLY dataset.toml + public/tasks.jsonl."""
    verify_task_dataset(dataset_dir)
    root = dataset_dir.resolve()
    return _decode_public_tasks(root, parse_dataset_toml(root / _DATASET_TOML))


def load_task_dataset(dataset_dir: Path) -> LoadedTaskDataset:
    """Verify MANIFEST.sha256 and load the complete TaskDataset (public + private)."""
    digest = verify_task_dataset(dataset_dir)
    root = dataset_dir.resolve()
    meta = parse_dataset_toml(root / _DATASET_TOML)
    public_tasks = _decode_public_tasks(root, meta)
    setup_raw, ver_raw = _parse_jsonl(root / _PRIVATE_SETUP), _parse_jsonl(root / _PRIVATE_VERIFIERS)
    if not (len(public_tasks) == len(setup_raw) == len(ver_raw)):
        raise ValueError("public/tasks.jsonl, private/setup.jsonl, and private/verifiers.jsonl lengths differ")
    blueprints: list[TaskBlueprint] = []
    for idx, (pub, s_row, v_row) in enumerate(zip(public_tasks, setup_raw, ver_raw, strict=True)):
        if s_row.get("schema_version") != TASK_SETUP_SCHEMA_VERSION or v_row.get("schema_version") != TASK_VERIFIER_SCHEMA_VERSION:
            raise ValueError(f"invalid private schema_version at line {idx + 1}")
        setup = cast(TaskSetup, contracts.wire_record(TaskSetup, s_row, f"private/setup.jsonl[{idx}]"))
        ver = cast(TaskVerifierSpec, contracts.wire_record(TaskVerifierSpec, v_row, f"private/verifiers.jsonl[{idx}]"))
        env = meta.environments[pub.domain_id]
        if setup.bundle_digest != env.env_digest or (setup.seed_override_relpath is None and (
            setup.seed_digest != env.seed_digest or setup.effective_workspace_digest != env.workspace_digest
        )):
            raise ValueError(f"{pub.task_id}: setup digests disagree with dataset.toml [environments]")
        blueprints.append(_join_blueprint(pub, setup, ver))
    if Counter(bp.bucket for bp in blueprints) != Counter(meta.buckets):
        raise ValueError("private/verifiers.jsonl bucket counts disagree with dataset.toml")
    known_keys = {(bp.domain_id, bp.task_id) for bp in blueprints}
    solutions: dict[tuple[str, str], JSONObject] = {}
    for idx, sol in enumerate(_parse_jsonl(root / _PRIVATE_SOLUTIONS)):
        skey = (str(sol.get("domain_id", "")), str(sol.get("task_id", "")))
        if (sol.get("schema_version") != TASK_SOLUTION_SCHEMA_VERSION or skey not in known_keys
                or skey in solutions or not isinstance(sol.get("turns"), list) or not isinstance(sol.get("ledger"), list)):
            raise ValueError(f"private/solutions.jsonl line {idx + 1}: invalid, unknown, or duplicate solution")
        solutions[skey] = cast(JSONObject, sol)
    return LoadedTaskDataset(root, meta, digest, public_tasks, tuple(blueprints), solutions)


def write_task_dataset(
    out_dir: Path,
    blueprints: Sequence[TaskBlueprint],
    *,
    environments: Mapping[str, TaskEnvironmentRef],
    sampler_name: str,
    solutions: Sequence[Mapping[str, Any]] = (),
    bundle_dirs: Mapping[str, Path] | None = None,
) -> LoadedTaskDataset:
    """Write and seal a canonical foundry-taskset/1 TaskDataset directory."""
    if not environments:
        raise ValueError("write_task_dataset requires at least one environment provenance entry")
    (out_dir / "public").mkdir(parents=True, exist_ok=True)
    (out_dir / "private").mkdir(parents=True, exist_ok=True)
    pub_bytes, setup_bytes, ver_bytes = [], [], []
    splits, buckets, seen = Counter[str](), Counter[str](), set[tuple[str, str]]()
    for bp in blueprints:
        key = (bp.domain_id, bp.task_id)
        if key in seen or bp.domain_id not in environments:
            raise ValueError(f"duplicate task key or undeclared domain: {key}")
        seen.add(key)
        pub, setup, ver = _split_blueprint(bp, bundle_dir=(bundle_dirs or {}).get(bp.domain_id))
        pub_bytes.append(_encode_dataclass(pub))
        setup_bytes.append(_encode_dataclass(setup))
        ver_bytes.append(_encode_dataclass(ver))
        splits[pub.split] += 1
        buckets[ver.bucket] += 1
    meta = TaskDatasetMeta(sampler_name, len(blueprints), dict(splits), dict(buckets), dict(environments))
    atomic_write_bytes(out_dir / _PUBLIC_TASKS, b"".join(pub_bytes))
    atomic_write_bytes(out_dir / _PRIVATE_SETUP, b"".join(setup_bytes))
    atomic_write_bytes(out_dir / _PRIVATE_VERIFIERS, b"".join(ver_bytes))
    atomic_write_bytes(out_dir / _PRIVATE_SOLUTIONS, b"".join(episode_json(sol, canonical=True) + b"\n" for sol in solutions))
    atomic_write_bytes(out_dir / _DATASET_TOML, _render_dataset_toml(meta).encode("utf-8"))
    write_sha256_manifest(out_dir, _MANIFEST_FILES)
    return load_task_dataset(out_dir)


def merge_task_datasets(sources: Sequence[Path], out_dir: Path, *, sampler_name: str = "merged") -> LoadedTaskDataset:
    """Merge multiple verified TaskDatasets into one sealed multi-domain TaskDataset."""
    if not sources:
        raise ValueError("merge_task_datasets requires at least one source TaskDataset")
    loaded = [load_task_dataset(src) for src in sources]
    envs: dict[str, TaskEnvironmentRef] = {}
    blueprints: list[TaskBlueprint] = []
    solutions: list[JSONObject] = []
    for ds in loaded:
        for domain, ref in ds.meta.environments.items():
            if domain in envs and envs[domain] != ref:
                raise ValueError(f"conflicting environment provenance for {domain!r}")
            envs[domain] = ref
        blueprints.extend(ds.blueprints)
        solutions.extend(sol for bp in ds.blueprints if (sol := ds.solutions.get((bp.domain_id, bp.task_id))) is not None)
    return write_task_dataset(out_dir, blueprints, environments=envs, sampler_name=sampler_name, solutions=solutions)


def run_task_dataset(
    dataset_dir: Path,
    env_packages: Mapping[str, LoadedEnvironment],
    driver_factory: DriverFactory,
    out_run_dir: Path,
    *,
    split: RunSplit = "all",
    run_kind: RunKind = "eval",
    adapter: str | None = None,
    adapter_sha256: SHA256Digest | None = None,
    do_sample: bool | None = None,
    max_tokens: int | None = None,
) -> LoadedRunBundle:
    """Execute any TaskDataset through the runtime Runner and seal a canonical RunBundle."""
    dataset = load_task_dataset(dataset_dir)
    selected = [bp for bp in dataset.blueprints if split == "all" or bp.split == split]
    envs: dict[str, RunEnvironment] = {}
    for domain, ref in dataset.meta.environments.items():
        if domain not in env_packages:
            raise ValueError(f"missing mounted EnvPackage for domain {domain!r}")
        loaded = env_packages[domain]
        if loaded.verify_bundle() != ref.env_digest:
            raise ValueError(f"{domain}: mounted EnvPackage env_digest disagrees with TaskDataset")
        envs[domain] = RunEnvironment(ref.env_digest, ref.seed_digest, loaded.policy_role, ref.workspace_digest)
    with closing(driver_factory()) as probe:
        pspec = probe.policy_spec
    meta = RunMeta(run_kind, pspec.model_id, pspec.driver_id, pspec.max_turns, split, "task_dataset",
                   dataset.digest, envs, adapter=adapter, adapter_sha256=adapter_sha256,
                   do_sample=do_sample, max_tokens=max_tokens)
    writer = RunBundleWriter(out_run_dir, meta)
    with TemporaryDirectory(prefix="foundry-run-taskset-") as temp:
        for idx, bp in enumerate(selected):
            loaded = env_packages[bp.domain_id]
            seed = effective_seed_path(bp, loaded)
            if reason := check_static(bp, loaded, seed):
                raise ValueError(f"task {bp.task_id}: {reason}")
            ws = effective_workspace_path(seed, loaded)
            clock = cast(str | None, (bp.reset_start or {}).get("clock_utc"))
            task = compile_blueprint(bp, loaded, effective_seed=seed)
            rec = replay.run_witness(task, loaded, driver_factory(), seed, Path(temp) / f"{idx}.db",
                                     policy_doc=loaded.spec_pack.policy_text(clock), include_outcomes=task.allow_extended_output)
            writer.append_episode(rec, split=bp.split, env_digest=loaded.verify_bundle(),
                                  seed_digest=file_sha256(seed), workspace_digest=snapshot.workspace_digest(ws) if ws else None)
    return writer.seal()
