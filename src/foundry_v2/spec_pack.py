"""Canonical JSON SpecPack contract consumed by M1 env-gen and M2 task-synth."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, cast

from foundry_v2.types import JSONObject, canonical_json_bytes, validate_schema

SPEC_PACK_SCHEMA_VERSION = "spec-pack/1"


class SpecPackError(ValueError): ...


@dataclass(frozen=True, slots=True)
class PolicyClause:
    policy_id: str
    title: str
    rule_text: str
    source_ref: str
    boundary_expression: str | None = None
    source_quotes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EntitySpec:
    req_id: str
    table: str
    primary_key: tuple[str, ...]
    description: str
    source_ref: str
    columns: tuple[str, ...] = ()
    source_quotes: tuple[str, ...] = ()
    natural_keys: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ToolContract:
    name: str
    description: str
    input_schema: JSONObject
    output_schema: JSONObject
    is_write: bool
    policy_ids: tuple[str, ...] = ()
    mutates_tables: tuple[str, ...] = ()
    mutates_workspace_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SpecPack:
    schema_version: str
    domain_id: str
    version: str
    summary: str
    clock_utc: str
    units: JSONObject
    entities: tuple[EntitySpec, ...]
    policies: tuple[PolicyClause, ...]
    tools: tuple[ToolContract, ...]
    timeout_error_code: str | None = None
    timeout_error_message: str | None = None

    def __post_init__(self) -> None:
        if self.schema_version != SPEC_PACK_SCHEMA_VERSION:
            raise SpecPackError(f"unsupported schema_version: {self.schema_version!r}")
        if not self.domain_id or not self.version or not self.clock_utc:
            raise SpecPackError("domain_id, version, and clock_utc are required")
        eids, tables = [e.req_id for e in self.entities], [e.table for e in self.entities]
        if len(set(eids)) != len(eids) or len(set(tables)) != len(tables):
            raise SpecPackError("duplicate entity req_id or table")
        if any(not e.primary_key for e in self.entities):
            raise SpecPackError("every entity must declare primary_key")
        pids = [p.policy_id for p in self.policies]
        if len(set(pids)) != len(pids):
            raise SpecPackError("duplicate policy_id")
        pset, tset, seen = set(pids), set(tables), set()
        for t in self.tools:
            if not t.name or t.name in seen:
                raise SpecPackError(f"invalid or duplicate tool {t.name!r}")
            seen.add(t.name)
            validate_schema(t.input_schema, require_object=True, role=f"{t.name}.input")
            validate_schema(t.output_schema, role=f"{t.name}.output")
            if set(t.policy_ids) - pset:
                raise SpecPackError(f"tool {t.name!r} references unknown policy")
            if set(t.mutates_tables) - tset:
                raise SpecPackError(f"tool {t.name!r} mutates unknown table")

    def to_dict(self) -> JSONObject:
        raw = asdict(self)
        raw["entities"] = [
            {**e, "primary_key": list(e["primary_key"])} for e in raw["entities"]
        ]
        raw["policies"] = list(raw["policies"])
        for item in raw["entities"] + raw["policies"]:
            for field in ("source_quotes", "columns", "natural_keys"):
                if field in item:
                    if item[field] == ():
                        del item[field]
                    else:
                        item[field] = list(item[field])
        for field in ("timeout_error_code", "timeout_error_message"):
            if raw[field] is None:
                del raw[field]
        raw["tools"] = [
            {**t, "policy_ids": list(t["policy_ids"]), "mutates_tables": list(t["mutates_tables"])}
            for t in raw["tools"]
        ]
        for tool in raw["tools"]:
            if paths := tool.pop("mutates_workspace_paths"):
                tool["mutates_workspace_paths"] = list(paths)
        return cast(JSONObject, raw)

    @property
    def digest(self) -> str:
        return hashlib.sha256(canonical_json_bytes(self.to_dict())).hexdigest()

    def policy_text(self, clock_utc: str | None = None) -> str:
        hdr = f"# {self.domain_id} Policy (clock={clock_utc or self.clock_utc})"
        return "\n".join([hdr, *(f"- [{p.policy_id}] {p.title}: {p.rule_text}" for p in self.policies)])


def load_spec_pack(path: Path) -> SpecPack:
    return parse_spec_pack(json.loads(path.read_text(encoding="utf-8")))


def parse_spec_pack(raw: dict[str, Any]) -> SpecPack:
    def strings(item: dict[str, Any], field: str) -> tuple[str, ...]:
        values = item.get(field, ())
        if not isinstance(values, (tuple, list)) or any(not isinstance(value, str) for value in values):
            raise SpecPackError(f"{field} must be an array of strings")
        return tuple(values)

    return SpecPack(
        schema_version=raw["schema_version"],
        domain_id=raw["domain_id"],
        version=raw["version"],
        summary=raw["summary"],
        clock_utc=raw["clock_utc"],
        units=cast(JSONObject, raw["units"]),
        entities=tuple(
            EntitySpec(
                e["req_id"], e["table"], tuple(e["primary_key"]), e["description"], e["source_ref"],
                strings(e, "columns"), strings(e, "source_quotes"), strings(e, "natural_keys"),
            )
            for e in raw["entities"]
        ),
        policies=tuple(PolicyClause(**{**p, "source_quotes": strings(p, "source_quotes")}) for p in raw["policies"]),
        tools=tuple(
            ToolContract(
                t["name"], t["description"], cast(JSONObject, t["input_schema"]),
                cast(JSONObject, t["output_schema"]), bool(t["is_write"]),
                tuple(t.get("policy_ids", ())), tuple(t.get("mutates_tables", ())),
                strings(t, "mutates_workspace_paths"),
            )
            for t in raw["tools"]
        ),
        timeout_error_code=raw.get("timeout_error_code"),
        timeout_error_message=raw.get("timeout_error_message"),
    )


def save_spec_pack(pack: SpecPack, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(pack.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
