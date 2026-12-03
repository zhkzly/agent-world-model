"""Versioned JSON and JSONL contracts for public candidates and trusted tasks."""

from __future__ import annotations

import hashlib
import random
import re
import typing
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from functools import cache
from pathlib import Path
from types import UnionType
from typing import Any, Final, Literal, Protocol, cast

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
    "TurnGroup", "artifact_payload", "decode_artifact", "decode_blueprint", "encode_artifact", "read_artifacts",
    "sha256", "write_artifacts",
]

CANDIDATE_FAMILY_SCHEMA_VERSION: Final = "candidate-family/1"
CANDIDATE_TRUSTED_SCHEMA_VERSION: Final = "candidate-trusted/1"
TASK_BLUEPRINT_SCHEMA_VERSION: Final = "task-blueprint/1"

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

@dataclass(frozen=True, slots=True)
class CallStep:
    tool_name: str
    arguments: types.JSONObject

@dataclass(frozen=True, slots=True)
class TurnGroup:
    turn: int
    calls: tuple[CallStep, ...]
    observations: tuple[types.ToolObservation, ...] = ()

@dataclass(frozen=True, slots=True)
class BehaviorDescriptor:
    write_multiset: tuple[tuple[str, int], ...]
    mutated_table_cols: tuple[str, ...]
    workspace_op: Literal["none", "insert", "update", "mixed"]
    refusal_code: str | None
    hop_depth: int
    fault_mode: Literal["none", "post_commit_drop", "pre_commit_drop", "must_refuse"]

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

@dataclass(frozen=True, slots=True)
class IsolatedRefusalProbe:
    tool_name: str
    arguments: types.JSONObject
    error_code: str
    error_message: str
    scoped_fact_checks: tuple[tuple[CallStep, types.JSONValue], ...] = ()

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

class PublicEnvironmentFactory(Protocol):
    def __call__(self, work_label: str) -> types.Environment: ...

class CandidateSource(Protocol):
    def generate(self, request: SynthesisRequest, public_env_factory: PublicEnvironmentFactory,
                 rng: random.Random) -> Iterator[CandidateFamily]: ...

type Artifact = CandidateFamily | CandidateTrusted | TaskBlueprint

def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def _normalize(value: Any) -> types.JSONValue:
    if isinstance(value, (set, frozenset)):
        return sorted((_normalize(item) for item in value), key=types.canonical_json_bytes)
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    if isinstance(value, dict):
        return {k: _normalize(item) for k, item in value.items()}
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
    normalized = _normalize(doc)
    if not types.is_json_object(normalized):
        raise ValueError("artifact must be a finite JSON object")
    return cast(types.JSONObject, normalized)

def encode_artifact(value: Artifact, *, bundle_dir: Path | None = None) -> str:
    return types.canonical_json_bytes(artifact_payload(value, bundle_dir=bundle_dir)).decode()

@cache
def _field_types(record: type[object]) -> dict[str, Any]:
    return typing.get_type_hints(record, include_extras=True)

def _alias(doc: dict[str, Any], name: str, alternate: str) -> None:
    if alternate in doc:
        value = doc.pop(alternate)
        if name in doc and not types.json_equal(doc[name], value):
            raise ValueError(f"conflicting {name} and {alternate}")
        doc[name] = value

def _wire_value(kind: Any, value: Any, path: str) -> Any:
    """Decode only the field types used by the three versioned artifact records."""
    if kind is types.ToolObservation:
        try:
            types.validate_observation(value, role=path, allow_contract_errors=True)
        except types.EnvironmentRuntimeError as exc:
            raise ValueError(str(exc)) from exc
        return value
    origin, args = typing.get_origin(kind), typing.get_args(kind)
    if kind is Any or kind is types.JSONValue:
        return value
    if isinstance(kind, typing.TypeAliasType):
        if kind is not types.SHA256Digest:
            return _wire_value(kind.__value__, value, path)
        if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
            return value
    elif origin in (UnionType, typing.Union):
        for option in args:
            try:
                return _wire_value(option, value, path)
            except ValueError:
                continue
    elif origin is Literal and any(type(value) is type(option) and value == option for option in args):
        return value
    elif origin in (tuple, frozenset) and isinstance(value, list):
        variadic = origin is frozenset or args[-1] is Ellipsis
        if variadic or len(value) == len(args):
            elements = [args[0]] * len(value) if variadic else args
            return origin(_wire_value(item, v, f"{path}[{i}]") for i, (item, v) in enumerate(zip(elements, value, strict=True)))
    elif isinstance(value, dict) and origin is dict:
        return {k: _wire_value(args[1], v, f"{path}.{k}") for k, v in value.items()}
    elif isinstance(value, dict) and (is_dataclass(kind) or typing.is_typeddict(kind)):
        return _wire_record(kind, value, path)
    elif origin is typing.NotRequired:
        return _wire_value(args[0], value, path)
    elif type(value) is kind or kind is float and type(value) is int:
        return value
    raise ValueError(f"{path}: invalid {kind}")

def _wire_record(kind: Any, raw: dict[str, Any], path: str) -> Any:
    doc = raw.copy()
    if kind is ProvenanceRef:
        _alias(doc, "parent_key", "parent_entity_key")
    elif kind is CandidateMember:
        _alias(doc, "bd_canonical", "bd")
    elif kind is CandidateTrusted:
        _alias(doc, "fault_schedule", "fault_rules")
    hints = _field_types(kind)
    if extra := doc.keys() - hints.keys():
        raise ValueError(f"{path}: unknown fields {sorted(extra)}")
    values = {key: _wire_value(hints[key], value, f"{path}.{key}") for key, value in doc.items()}
    if typing.is_typeddict(kind):
        if missing := {k for k, v in hints.items() if typing.get_origin(v) is not typing.NotRequired} - values.keys():
            raise ValueError(f"{path}: missing fields {sorted(missing)}")
        return values
    try:
        return kind(**values)
    except TypeError as exc:
        raise ValueError(f"{path}: {exc}") from exc

def decode_blueprint(raw: types.JSONObject) -> TaskBlueprint:
    """Decode a V4 blueprint or a versionless V2/V3 blueprint."""
    if not types.is_json_object(raw):
        raise ValueError("blueprint must be a finite UTF-8 JSON object")
    doc: dict[str, Any] = dict(raw)
    if "schema_version" in doc:
        if doc.pop("schema_version") != TASK_BLUEPRINT_SCHEMA_VERSION:
            raise ValueError("unsupported task blueprint schema_version")
        if "seed_override_path" in doc or "seed_override_relpath" not in doc:
            raise ValueError("task-blueprint/1 requires seed_override_relpath")
        path = doc.pop("seed_override_relpath")
        doc["seed_override_path"] = validate_seed_relpath(path) if path is not None else None
    bp = cast(TaskBlueprint, _wire_record(TaskBlueprint, doc, TASK_BLUEPRINT_SCHEMA_VERSION))
    if "schema_version" in raw:
        if bp.bucket not in BUCKETS:
            raise ValueError(f"{TASK_BLUEPRINT_SCHEMA_VERSION}.bucket: unsupported bucket {bp.bucket!r}")
        return bp
    refused = {outcome.policy_id for outcome in bp.output_spec.expected_outcomes
               if outcome.status == "refused" and outcome.policy_id is not None}
    tier = bp.signature_4d[3]
    inferred = next(iter(refused)) if len(refused) == 1 else (
        tier if not refused and tier in bp.policy_ids else None)
    return replace(bp, policy_id=bp.policy_id if "policy_id" in doc else bp.output_spec.expected_policy_id or inferred,
                   workspace_assertions=tuple(
                       replace(a, exact="\n".join(a.contains), exact_lines=True)
                       if a.exact is None and a.contains and "exact" not in raw_assertion else a
                       for a, raw_assertion in zip(bp.workspace_assertions, doc.get("workspace_assertions", ()), strict=True)))

def decode_artifact(payload: str | bytes | types.JSONObject) -> Artifact:
    raw = types.parse_json(payload) if isinstance(payload, (str, bytes)) else payload
    if not types.is_json_object(raw) or not isinstance(raw, dict):
        raise ValueError("artifact must be a finite UTF-8 JSON object")
    match raw.get("schema_version"):
        case "candidate-family/1":
            family = cast(CandidateFamily, _wire_record(CandidateFamily, raw, CANDIDATE_FAMILY_SCHEMA_VERSION))
            if not family.members:
                raise ValueError("candidate-family/1.members must be non-empty")
            return family
        case "candidate-trusted/1":
            return cast(CandidateTrusted, _wire_record(CandidateTrusted, raw, CANDIDATE_TRUSTED_SCHEMA_VERSION))
        case _:
            return decode_blueprint(raw)

def read_artifacts(path: Path) -> Iterator[Artifact]:
    with path.open(encoding="utf-8") as stream:
        yield from map(decode_artifact, filter(str.strip, stream))

def write_artifacts(path: Path, values: Iterable[Artifact], *, bundle_dir: Path | None = None) -> None:
    with path.open("w", encoding="utf-8") as stream:
        stream.writelines(encode_artifact(value, bundle_dir=bundle_dir) + "\n" for value in values)
