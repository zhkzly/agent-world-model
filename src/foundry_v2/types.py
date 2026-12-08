"""Core transport-neutral environment types and schema-validated wrapper."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from functools import cache
from typing import Annotated, Any, Never, NotRequired, Protocol, TypedDict, cast, runtime_checkable

import tomli_w
from jsonschema.exceptions import SchemaError as MetaschemaError
from jsonschema.validators import Draft202012Validator
from pydantic import AfterValidator, ConfigDict, Field, TypeAdapter, ValidationError, with_config

type JSONValue = None | bool | int | float | str | list[JSONValue] | dict[str, JSONValue]
type JSONObject = dict[str, JSONValue]
type SHA256Digest = Annotated[str, Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")]
WIRE_CONFIG = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


def _require_nonempty(value: str) -> str:
    if not value.strip():
        raise ValueError("must be a non-empty string")
    return value


type NonEmptyStr = Annotated[str, AfterValidator(_require_nonempty)]

CONTRACT_ERROR_PREFIX = "contract."
CONTRACT_UNKNOWN_TOOL = "contract.unknown_tool"
CONTRACT_INVALID_ARGUMENTS = "contract.invalid_arguments"
_TOOL_SPEC_KEYS = frozenset({"name", "description", "input_schema", "output_schema"})
_TOOL_ERROR_KEYS = frozenset({"code", "message", "details"})

class EnvironmentContractError(Exception): ...
class EnvironmentRuntimeError(Exception): ...

class ToolSpec(TypedDict):
    name: str
    description: str
    input_schema: JSONObject
    output_schema: JSONObject

@with_config(WIRE_CONFIG)
class ToolError(TypedDict):
    code: str
    message: str
    details: NotRequired[JSONValue]

@with_config(WIRE_CONFIG)
class ToolObservation(TypedDict):
    ok: bool
    data: JSONValue | None
    error: ToolError | None

@runtime_checkable
class Environment(Protocol):
    def reset(self, start: JSONObject | None = None) -> JSONValue: ...
    def tools(self) -> tuple[ToolSpec, ...]: ...
    def invoke(self, tool_name: str, arguments: JSONObject) -> ToolObservation: ...
    def close(self) -> None: ...

def is_json_value(v: Any) -> bool:
    if isinstance(v, str):
        try:
            v.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if v is None or isinstance(v, (bool, int)):
        return True
    if isinstance(v, float):
        return math.isfinite(v)
    if isinstance(v, list):
        return all(is_json_value(i) for i in v)
    return isinstance(v, dict) and all(isinstance(k, str) and is_json_value(k) and is_json_value(x) for k, x in v.items())

def is_json_object(v: Any) -> bool:
    return isinstance(v, dict) and is_json_value(v)

def _reject_constant(value: str) -> Never:
    raise ValueError(f"non-finite JSON constant {value}")

def parse_json(text: str | bytes) -> JSONValue:
    value = json.loads(text, parse_constant=_reject_constant)
    if not is_json_value(value):
        raise ValueError("value is not finite UTF-8 JSON")
    return cast(JSONValue, value)

def canonical_json_bytes(v: Any) -> bytes:
    if not is_json_value(v):
        raise ValueError("value is not finite JSON")
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()

def json_equal(actual: JSONValue, expected: JSONValue) -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, dict) and actual.keys() == expected.keys() and json_fields_match(actual, expected)
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            json_equal(a, b) for a, b in zip(actual, expected, strict=True))
    if type(expected) in (int, float):
        return type(actual) in (int, float) and is_json_value(actual) and actual == expected
    return type(actual) is type(expected) and is_json_value(actual) and actual == expected

def json_fields_match(actual: Mapping[str, JSONValue], expected: Mapping[str, JSONValue]) -> bool:
    return is_json_value(dict(actual)) and all(is_json_value(key) and key in actual and json_equal(actual[key], value)
                                               for key, value in expected.items())

def success_observation(data: JSONValue) -> ToolObservation:
    return {"ok": True, "data": data, "error": None}

def failure_observation(code: str, message: str, details: JSONValue | None = None) -> ToolObservation:
    err: ToolError = {"code": code, "message": message}
    if details is not None:
        err["details"] = details
    return {"ok": False, "data": None, "error": err}

def is_contract_observation(obs: ToolObservation) -> bool:
    err = obs.get("error")
    return not obs.get("ok") and isinstance(err, dict) and str(err.get("code", "")).startswith(CONTRACT_ERROR_PREFIX)

def validate_schema(schema: Any, *, require_object: bool = False, role: str) -> None:
    if not is_json_object(schema):
        raise EnvironmentContractError(f"{role} schema must be a JSON object")
    try:
        Draft202012Validator.check_schema(schema)
    except MetaschemaError as exc:
        raise EnvironmentContractError(f"{role} invalid schema: {exc}") from exc
    if require_object and schema.get("type") != "object":
        raise EnvironmentContractError(f"{role} schema must have root type 'object'")

def validate_instance(instance: Any, schema: JSONObject, *, role: str) -> None:
    err = next(Draft202012Validator(schema).iter_errors(instance), None)
    if err is not None:
        raise EnvironmentContractError(f"{role} schema mismatch: {err.message}")

def validate_tool_catalog(specs: Any) -> dict[str, ToolSpec]:
    if not isinstance(specs, tuple):
        raise EnvironmentRuntimeError("tools() must return a tuple of ToolSpec")
    index: dict[str, ToolSpec] = {}
    for spec in specs:
        if not isinstance(spec, dict) or set(spec) != _TOOL_SPEC_KEYS:
            raise EnvironmentRuntimeError(f"invalid ToolSpec keys: {spec!r}")
        name = spec["name"]
        if not isinstance(name, str) or not name or name in index or not isinstance(spec["description"], str):
            raise EnvironmentRuntimeError(f"invalid or duplicate tool spec: {name!r}")
        validate_schema(spec["input_schema"], require_object=True, role=f"{name}.input")
        validate_schema(spec["output_schema"], role=f"{name}.output")
        index[name] = cast(ToolSpec, spec)
    return index

def validate_observation(obs: Any, spec: ToolSpec | None = None, *, role: str = "invoke", allow_contract_errors: bool = False) -> None:
    if not isinstance(obs, dict) or set(obs) != {"ok", "data", "error"} or not isinstance(obs["ok"], bool):
        raise EnvironmentRuntimeError(f"{role} returned malformed ToolObservation")
    if obs["ok"]:
        if obs["error"] is not None or not is_json_value(obs["data"]):
            raise EnvironmentRuntimeError(f"{role} invalid ok=True observation")
        if spec is not None:
            try:
                validate_instance(obs["data"], spec["output_schema"], role=f"{spec['name']}.output")
            except EnvironmentContractError as exc:
                raise EnvironmentRuntimeError(str(exc)) from exc
        return
    err = obs["error"]
    if obs["data"] is not None or not isinstance(err, dict) or not set(err) <= _TOOL_ERROR_KEYS:
        raise EnvironmentRuntimeError(f"{role} invalid ok=False observation")
    code, msg = err.get("code"), err.get("message")
    if (not isinstance(code, str) or not code or not isinstance(msg, str)
            or not allow_contract_errors and code.startswith(CONTRACT_ERROR_PREFIX)):
        raise EnvironmentRuntimeError(f"{role} invalid or reserved error {err!r}")

class ValidatedEnvironment:
    def __init__(self, inner: Environment) -> None:
        self._inner = inner
        self._catalog = validate_tool_catalog(inner.tools())

    def reset(self, start: JSONObject | None = None) -> JSONValue:
        if start is not None and not is_json_object(start):
            raise EnvironmentContractError("reset start must be a JSON object or None")
        try:
            obs = self._inner.reset(start)
        except Exception as exc:
            raise EnvironmentRuntimeError(f"reset failed: {exc}") from exc
        if not is_json_value(obs):
            raise EnvironmentRuntimeError("reset observation is not JSON")
        return obs

    def tools(self) -> tuple[ToolSpec, ...]:
        return tuple(self._catalog.values())

    def invoke(self, tool_name: str, arguments: JSONObject) -> ToolObservation:
        if not isinstance(tool_name, str) or tool_name not in self._catalog:
            return failure_observation(CONTRACT_UNKNOWN_TOOL, f"unknown tool {tool_name!r}")
        if not is_json_object(arguments):
            return failure_observation(CONTRACT_INVALID_ARGUMENTS, "arguments must be a JSON object")
        spec = self._catalog[tool_name]
        try:
            validate_instance(arguments, spec["input_schema"], role=f"{tool_name}.input")
        except EnvironmentContractError as exc:
            return failure_observation(CONTRACT_INVALID_ARGUMENTS, str(exc), {"tool": tool_name})
        try:
            obs = self._inner.invoke(tool_name, arguments)
        except Exception as exc:
            raise EnvironmentRuntimeError(f"invoke {tool_name!r} raised: {exc}") from exc
        validate_observation(obs, spec, role=f"invoke({tool_name})")
        return obs

    def close(self) -> None:
        try:
            self._inner.close()
        except Exception as exc:
            raise EnvironmentRuntimeError(f"close failed: {exc}") from exc


def _strip_tuples(value: Any) -> Any:
    if isinstance(value, (tuple, list)):
        return [_strip_tuples(item) for item in value]
    if isinstance(value, Mapping):
        return {k: _strip_tuples(v) for k, v in value.items()}
    return value


@cache
def wire_adapter(cls: type[Any]) -> TypeAdapter[Any]:
    return TypeAdapter(cls)


def validate_wire[T](
    cls: type[T],
    raw: str | bytes | Mapping[str, Any],
    *,
    required_keys: Sequence[str] = (),
    allow_tuples: bool = False,
) -> T:
    data: Any = parse_json(raw) if isinstance(raw, (str, bytes)) else (_strip_tuples(raw) if allow_tuples else raw)
    if not isinstance(data, Mapping) or not is_json_object(data):
        raise ValueError(f"{cls.__name__} must be a finite UTF-8 JSON object")
    if missing := [k for k in required_keys if k not in data]:
        raise ValueError(f"{cls.__name__}: missing required key(s) {missing}")
    try:
        return cast(T, wire_adapter(cast(Any, cls)).validate_json(canonical_json_bytes(data)))
    except ValidationError as exc:
        if extras := [str(e.get("loc", ())) for e in exc.errors()
                      if e.get("type") in ("extra_forbidden", "unexpected_keyword_argument")]:
            raise ValueError(f"{cls.__name__}: unknown key(s) / unknown fields {extras}: {exc}") from exc
        raise


def _toml_ready(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _toml_ready(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0])) if v is not None}
    if isinstance(value, (list, tuple)):
        if any(item is None for item in value):
            raise ValueError("TOML arrays cannot contain None")
        return [_toml_ready(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("TOML floats must be finite")
    return value


def dump_toml(data: Mapping[str, Any]) -> str:
    text = tomli_w.dumps(_toml_ready(data))
    return text if not text or text.endswith("\n") else text + "\n"
