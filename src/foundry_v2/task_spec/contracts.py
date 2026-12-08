"""Versioned JSON and JSONL contracts for public candidates and trusted tasks."""

from __future__ import annotations

import hashlib
import random
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Annotated, Any, Final, Literal, Protocol, cast

from pydantic import AfterValidator, with_config

from foundry_v2 import types
from foundry_v2.proxy import FaultRule, LedgerEntry
from foundry_v2.snapshot import RowChange, WorkspaceChange
from foundry_v2.task_spec.blueprint import BUCKETS, AggregateCheck, RowMatch, SynthesisRequest, TaskBlueprint
from foundry_v2.task_spec.replay import seed_override_relpath, validate_seed_relpath
from foundry_v2.verifier import ComplexityTier

__all__ = [
    "CANDIDATE_FAMILY_SCHEMA_VERSION", "CANDIDATE_TRUSTED_SCHEMA_VERSION", "TASK_BLUEPRINT_SCHEMA_VERSION",
    "BehaviorDescriptor", "CallStep", "CandidateFamily", "CandidateMember", "CandidateSource", "CandidateTrusted",
    "IsolatedRefusalProbe", "ProvenanceRef", "PublicEnvironmentFactory",
    "TurnGroup", "artifact_payload", "decode_artifact", "decode_blueprint", "encode_artifact", "normalize_json",
    "read_artifacts", "sha256", "wire_record", "write_artifacts",
]

CANDIDATE_FAMILY_SCHEMA_VERSION: Final = "candidate-family/1"
CANDIDATE_TRUSTED_SCHEMA_VERSION: Final = "candidate-trusted/1"
TASK_BLUEPRINT_SCHEMA_VERSION: Final = "task-blueprint/1"

def _validate_observations(items: tuple[types.ToolObservation, ...]) -> tuple[types.ToolObservation, ...]:
    for i, obs in enumerate(items):
        try:
            types.validate_observation(obs, role=f"observations[{i}]", allow_contract_errors=True)
        except types.EnvironmentRuntimeError as exc:
            raise ValueError(str(exc)) from exc
    return items


@with_config(types.WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class ProvenanceRef:
    turn: int
    tool_name: str
    arguments: types.JSONObject
    json_path: str
    parent_key: str | None = None
    operand: str | None = None
    consumer_turn: int | None = None
    consumer_tool: str | None = None
    call_index: int | None = None
    consumer_call_index: int | None = None

    @property
    def parent_entity_key(self) -> str | None:
        return self.parent_key

@with_config(types.WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class CallStep:
    tool_name: str
    arguments: types.JSONObject

@with_config(types.WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class TurnGroup:
    turn: int
    calls: tuple[CallStep, ...]
    observations: Annotated[tuple[types.ToolObservation, ...], AfterValidator(_validate_observations)] = ()

@with_config(types.WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class BehaviorDescriptor:
    write_multiset: tuple[tuple[str, int], ...]
    mutated_table_cols: tuple[str, ...]
    workspace_op: Literal["none", "insert", "update", "mixed"]
    refusal_code: str | None
    hop_depth: int
    fault_mode: Literal["none", "post_commit_drop", "pre_commit_drop", "must_refuse"]

@with_config(types.WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class CandidateMember:
    member_id: str
    reset_clock_utc: str
    public_clue_sources: tuple[ProvenanceRef, ...]
    turn_groups: tuple[TurnGroup, ...]
    changed_variable: str | None
    bd_canonical: BehaviorDescriptor
    causal_edges: tuple[str, ...]
    policy_ids: tuple[str, ...]
    role: str = ""
    complexity: ComplexityTier = "L1"
    expected_status: Literal["completed", "refused"] = "completed"
    mechanism_tag: str = ""
    bucket: str = ""
    target_entities: tuple[str, ...] = ()
    workspace_paths: tuple[str, ...] = ()
    expected_policy_id: str | None = None
    primary_entity_id: str | None = None
    decisive_read_hints: tuple[types.JSONObject, ...] = ()
    metadata: types.JSONObject = field(default_factory=dict)

    @property
    def bd(self) -> BehaviorDescriptor:
        return self.bd_canonical

@with_config(types.WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class CandidateFamily:
    family_id: str
    source_kind: Literal["explore", "boundary_twin", "baseline"]
    bundle_digest: types.SHA256Digest
    effective_seed_digest: types.SHA256Digest
    effective_workspace_digest: types.SHA256Digest
    rng_seed: int
    members: tuple[CandidateMember, ...]
    schema_version: Literal["candidate-family/1"] = CANDIDATE_FAMILY_SCHEMA_VERSION

@with_config(types.WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class IsolatedRefusalProbe:
    tool_name: str
    arguments: types.JSONObject
    error_code: str
    error_message: str
    scoped_fact_checks: tuple[tuple[CallStep, types.JSONValue], ...] = ()

@with_config(types.WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class CandidateTrusted:
    family_id: str
    member_id: str
    fault_schedule: tuple[FaultRule, ...]
    sql_diff: tuple[RowChange, ...]
    workspace_diff: tuple[WorkspaceChange, ...]
    oracle_assertions: tuple[RowMatch | AggregateCheck, ...] = ()
    rejection_reason: str | None = None
    schema_version: Literal["candidate-trusted/1"] = CANDIDATE_TRUSTED_SCHEMA_VERSION
    isolated_refusal_probe: IsolatedRefusalProbe | None = None
    public_reads: tuple[LedgerEntry, ...] = ()

    @property
    def fault_rules(self) -> tuple[FaultRule, ...]:
        return self.fault_schedule

type PublicEnvironmentFactory = Callable[[str], types.Environment]

class CandidateSource(Protocol):
    def generate(self, request: SynthesisRequest, public_env_factory: PublicEnvironmentFactory,
                 rng: random.Random) -> Iterator[CandidateFamily]: ...

type Artifact = CandidateFamily | CandidateTrusted | TaskBlueprint

def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def normalize_json(value: Any) -> types.JSONValue:
    if isinstance(value, (set, frozenset)):
        return sorted((normalize_json(item) for item in value), key=types.canonical_json_bytes)
    if isinstance(value, (list, tuple)):
        return [normalize_json(item) for item in value]
    if isinstance(value, dict):
        return {k: normalize_json(item) for k, item in value.items()}
    return cast(types.JSONValue, value)

def artifact_payload(value: Artifact, *, bundle_dir: Path | None = None) -> types.JSONObject:
    doc = asdict(value)
    if isinstance(value, TaskBlueprint):
        path = doc.pop("seed_override_path")
        if path is not None:
            if bundle_dir is not None and Path(path).is_absolute():
                path = seed_override_relpath(Path(path), bundle_dir)
            path = validate_seed_relpath(path)
        doc.update(schema_version=TASK_BLUEPRINT_SCHEMA_VERSION, seed_override_relpath=path)
    elif isinstance(value, CandidateFamily):
        for member in doc["members"]:
            for clue in member["public_clue_sources"]:
                clue["parent_entity_key"] = clue.pop("parent_key")
    normalized = normalize_json(doc)
    if not types.is_json_object(normalized):
        raise ValueError("artifact must be a finite JSON object")
    return cast(types.JSONObject, normalized)

def encode_artifact(value: Artifact, *, bundle_dir: Path | None = None) -> str:
    return types.canonical_json_bytes(artifact_payload(value, bundle_dir=bundle_dir)).decode()

def _alias(doc: dict[str, Any], name: str, alternate: str) -> None:
    if alternate in doc:
        value = doc.pop(alternate)
        if name in doc and not types.json_equal(doc[name], value):
            raise ValueError(f"conflicting {name} and {alternate}")
        doc[name] = value


def _normalize_aliases(kind: Any, raw: dict[str, Any]) -> dict[str, Any]:
    doc = raw.copy()
    if kind is ProvenanceRef:
        _alias(doc, "parent_key", "parent_entity_key")
    elif kind is CandidateMember:
        _alias(doc, "bd_canonical", "bd")
        if isinstance(clues := doc.get("public_clue_sources"), list):
            doc["public_clue_sources"] = [
                _normalize_aliases(ProvenanceRef, c) if isinstance(c, dict) else c for c in clues
            ]
    elif kind is CandidateFamily and isinstance(members := doc.get("members"), list):
        doc["members"] = [_normalize_aliases(CandidateMember, m) if isinstance(m, dict) else m for m in members]
    elif kind is CandidateTrusted:
        _alias(doc, "fault_schedule", "fault_rules")
    return doc


def wire_record(kind: Any, raw: dict[str, Any], path: str, *, required_keys: Sequence[str] = ()) -> Any:
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected JSON object")
    return types.validate_wire(kind, _normalize_aliases(kind, raw), required_keys=required_keys)


def decode_blueprint(raw: types.JSONObject) -> TaskBlueprint:
    """Decode a strictly versioned task-blueprint/1 JSON object."""
    if not types.is_json_object(raw):
        raise ValueError("blueprint must be a finite UTF-8 JSON object")
    doc: dict[str, Any] = dict(raw)
    if doc.pop("schema_version", None) != TASK_BLUEPRINT_SCHEMA_VERSION:
        raise ValueError("task-blueprint/1 schema_version is required")
    if "seed_override_path" in doc or "seed_override_relpath" not in doc:
        raise ValueError("task-blueprint/1 requires seed_override_relpath")
    path = doc.pop("seed_override_relpath")
    doc["seed_override_path"] = validate_seed_relpath(path) if path is not None else None
    bp = cast(TaskBlueprint, wire_record(TaskBlueprint, doc, TASK_BLUEPRINT_SCHEMA_VERSION))
    if bp.bucket not in BUCKETS:
        raise ValueError(f"{TASK_BLUEPRINT_SCHEMA_VERSION}.bucket: unsupported bucket {bp.bucket!r}")
    return bp


def decode_artifact(payload: str | bytes | types.JSONObject) -> Artifact:
    raw = types.parse_json(payload) if isinstance(payload, (str, bytes)) else payload
    if not types.is_json_object(raw) or not isinstance(raw, dict):
        raise ValueError("artifact must be a finite UTF-8 JSON object")
    match raw.get("schema_version"):
        case "candidate-family/1":
            family = cast(CandidateFamily, wire_record(CandidateFamily, raw, CANDIDATE_FAMILY_SCHEMA_VERSION, required_keys=("schema_version",)))
            if not family.members:
                raise ValueError("candidate-family/1.members must be non-empty")
            return family
        case "candidate-trusted/1":
            return cast(CandidateTrusted, wire_record(CandidateTrusted, raw, CANDIDATE_TRUSTED_SCHEMA_VERSION, required_keys=("schema_version",)))
        case "task-blueprint/1":
            return decode_blueprint(raw)
        case version:
            raise ValueError(f"unsupported artifact schema_version: {version!r}")

def read_artifacts(path: Path) -> Iterator[Artifact]:
    with path.open(encoding="utf-8") as stream:
        yield from map(decode_artifact, filter(str.strip, stream))

def write_artifacts(path: Path, values: Iterable[Artifact], *, bundle_dir: Path | None = None) -> None:
    with path.open("w", encoding="utf-8") as stream:
        stream.writelines(encode_artifact(value, bundle_dir=bundle_dir) + "\n" for value in values)
