"""Fault & Policy Proxy with trusted write-attempt and commit-receipt ledger."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import with_config

from foundry_v2 import types

FaultMode = Literal["post_commit_drop", "pre_commit_drop"]

class ProxyDefectError(RuntimeError): ...

@with_config(types.WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class FaultRule:
    tool_name: str
    occurrence: int
    mode: FaultMode
    error_code: str
    error_message: str
    error_details: types.JSONValue | None = None
    arguments: types.JSONObject | None = None

    def __post_init__(self) -> None:
        if (type(self.occurrence) is not int or self.occurrence <= 0
                or self.mode not in ("pre_commit_drop", "post_commit_drop")
                or not self.tool_name or not self.error_code
                or not all(isinstance(text, str) and types.is_json_value(text)
                           for text in (self.tool_name, self.error_code, self.error_message))
                or not types.is_json_value(self.error_details)
                or self.arguments is not None and not types.is_json_object(self.arguments)):
            raise ValueError("invalid FaultRule fields, mode or JSON arguments")

@with_config(types.WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class LedgerEntry:
    seq: int
    turn: int
    batch_index: int
    tool_name: str
    arguments: types.JSONObject
    is_write: bool
    underlying_called: bool
    underlying_ok: bool | None
    commit_recorded: bool
    commit_data: types.JSONValue | None
    fault_injected: bool
    fault_mode: FaultMode | None
    returned_ok: bool
    returned_error_code: str | None
    observation_data: types.JSONValue | None

class FaultProxy:
    """Inject domain-authentic faults with independent valid-call vs commit counters."""

    def __init__(self, inner: types.Environment, *, write_tools: frozenset[str], rules: Sequence[FaultRule] = ()) -> None:
        self._inner, self._write_tools, self._rules = inner, write_tools, tuple(rules)
        self._catalog = types.validate_tool_catalog(inner.tools())
        for r in self._rules:
            if r.tool_name not in self._catalog:
                raise ProxyDefectError(f"FaultRule targets unknown tool {r.tool_name!r}")
            if r.mode == "post_commit_drop" and r.tool_name not in write_tools:
                raise ProxyDefectError(f"post_commit_drop requires write tool, got {r.tool_name!r}")
        self._counts: dict[int, int] = {}
        self._ledger: list[LedgerEntry] = []
        self._turn = self._batch = 0

    @property
    def ledger(self) -> tuple[LedgerEntry, ...]:
        return tuple(self._ledger)

    def set_turn_context(self, turn: int, batch_index: int = 0) -> None:
        self._turn, self._batch = turn, batch_index

    def reset(self, start: types.JSONObject | None = None) -> types.JSONValue:
        self._counts.clear()
        self._ledger.clear()
        self._turn = self._batch = 0
        return self._inner.reset(start)

    def tools(self) -> tuple[types.ToolSpec, ...]:
        return self._inner.tools()

    def _rule_for(self, tool_name: str, mode: FaultMode, args: types.JSONObject) -> FaultRule | None:
        """Advance counters independently for each eligible selector in this phase."""
        selected = None
        for index, rule in enumerate(self._rules):
            if (rule.tool_name != tool_name or rule.mode != mode
                    or rule.arguments is not None and not types.json_fields_match(args, rule.arguments)):
                continue
            self._counts[index] = self._counts.get(index, 0) + 1
            if self._counts[index] == rule.occurrence:
                if selected is not None:
                    raise ProxyDefectError(f"multiple {mode} rules trigger on {tool_name!r}")
                selected = rule
        return selected

    def _invalid(self, tool_name: str, arguments: types.JSONObject | None, message: str) -> types.ToolObservation:
        if tool_name in self._write_tools:
            self._ledger.append(LedgerEntry(
                len(self._ledger) + 1, self._turn, self._batch, tool_name, dict(arguments or {}), True,
                False, None, False, None, False, None, False, types.CONTRACT_INVALID_ARGUMENTS, None))
        return types.failure_observation(types.CONTRACT_INVALID_ARGUMENTS, message, {"tool": tool_name} if arguments is not None else None)

    def invoke(self, tool_name: str, arguments: types.JSONValue) -> types.ToolObservation:
        # Validate schema BEFORE consuming any pre_commit_drop occurrence.
        if not isinstance(tool_name, str) or tool_name not in self._catalog:
            return types.failure_observation(types.CONTRACT_UNKNOWN_TOOL, f"unknown tool {tool_name!r}")
        if not isinstance(arguments, dict) or not types.is_json_object(arguments):
            return self._invalid(tool_name, None, "arguments must be a JSON object")
        try:
            types.validate_instance(arguments, self._catalog[tool_name]["input_schema"], role=f"{tool_name}.input")
        except types.EnvironmentContractError as exc:
            return self._invalid(tool_name, arguments, str(exc))

        seq = len(self._ledger) + 1
        is_write = tool_name in self._write_tools
        pre_rule = self._rule_for(tool_name, "pre_commit_drop", arguments)
        if pre_rule is not None:
            obs = types.failure_observation(pre_rule.error_code, pre_rule.error_message, pre_rule.error_details)
            self._ledger.append(
                LedgerEntry(seq, self._turn, self._batch, tool_name, dict(arguments), is_write,
                            False, None, False, None, True, "pre_commit_drop", False, pre_rule.error_code, None)
            )
            return obs

        obs = self._inner.invoke(tool_name, arguments)
        committed = is_write and obs["ok"]
        post_rule = self._rule_for(tool_name, "post_commit_drop", arguments) if committed else None
        returned = types.failure_observation(post_rule.error_code, post_rule.error_message, post_rule.error_details) if post_rule else obs
        self._ledger.append(
            LedgerEntry(seq, self._turn, self._batch, tool_name, dict(arguments), is_write,
                        True, obs["ok"], committed, obs["data"] if committed else None,
                        post_rule is not None, post_rule.mode if post_rule else None,
                        returned["ok"], returned["error"]["code"] if returned["error"] else None, returned["data"])
        )
        return returned

    def close(self) -> None:
        self._inner.close()
