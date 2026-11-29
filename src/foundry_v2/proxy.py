"""Fault & Policy Proxy with trusted write-attempt and commit-receipt ledger."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from foundry_v2.types import (
    CONTRACT_INVALID_ARGUMENTS,
    CONTRACT_UNKNOWN_TOOL,
    Environment,
    EnvironmentContractError,
    JSONObject,
    JSONValue,
    ToolObservation,
    ToolSpec,
    failure_observation,
    is_json_object,
    validate_instance,
    validate_tool_catalog,
)

FaultMode = Literal["post_commit_drop", "pre_commit_drop"]


class ProxyDefectError(RuntimeError): ...


@dataclass(frozen=True, slots=True)
class FaultRule:
    tool_name: str
    occurrence: int
    mode: FaultMode
    error_code: str
    error_message: str
    error_details: JSONValue | None = None

    def __post_init__(self) -> None:
        if self.occurrence <= 0 or not self.tool_name or not self.error_code:
            raise ValueError("FaultRule requires positive occurrence, tool_name, and error_code")


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    seq: int
    turn: int
    batch_index: int
    tool_name: str
    arguments: JSONObject
    is_write: bool
    underlying_called: bool
    underlying_ok: bool | None
    commit_recorded: bool
    commit_data: JSONValue | None
    fault_injected: bool
    fault_mode: FaultMode | None
    returned_ok: bool
    returned_error_code: str | None
    observation_data: JSONValue | None


class FaultProxy:
    """Inject domain-authentic faults with independent valid-call vs commit counters."""

    def __init__(self, inner: Environment, *, write_tools: frozenset[str], rules: Sequence[FaultRule] = ()) -> None:
        self._inner, self._write_tools, self._rules = inner, write_tools, tuple(rules)
        self._catalog = validate_tool_catalog(inner.tools())
        for r in self._rules:
            if r.tool_name not in self._catalog:
                raise ProxyDefectError(f"FaultRule targets unknown tool {r.tool_name!r}")
            if r.mode == "post_commit_drop" and r.tool_name not in write_tools:
                raise ProxyDefectError(f"post_commit_drop requires write tool, got {r.tool_name!r}")
        self._valid_counts: dict[str, int] = {}
        self._commit_counts: dict[str, int] = {}
        self._ledger: list[LedgerEntry] = []
        self._turn = self._batch = 0

    @property
    def ledger(self) -> tuple[LedgerEntry, ...]:
        return tuple(self._ledger)

    def set_turn_context(self, turn: int, batch_index: int = 0) -> None:
        self._turn, self._batch = turn, batch_index

    def reset(self, start: JSONObject | None = None) -> JSONValue:
        self._valid_counts.clear()
        self._commit_counts.clear()
        self._ledger.clear()
        self._turn = self._batch = 0
        return self._inner.reset(start)

    def tools(self) -> tuple[ToolSpec, ...]:
        return self._inner.tools()

    def _rule_for(self, tool_name: str, mode: FaultMode, occ: int) -> FaultRule | None:
        return next(
            (r for r in self._rules if r.tool_name == tool_name and r.mode == mode and r.occurrence == occ),
            None,
        )

    def _invalid(self, tool_name: str, arguments: JSONObject | None, message: str) -> ToolObservation:
        if tool_name in self._write_tools:
            self._ledger.append(LedgerEntry(
                len(self._ledger) + 1, self._turn, self._batch, tool_name, dict(arguments or {}), True,
                False, None, False, None, False, None, False, CONTRACT_INVALID_ARGUMENTS, None))
        return failure_observation(CONTRACT_INVALID_ARGUMENTS, message, {"tool": tool_name} if arguments is not None else None)

    def invoke(self, tool_name: str, arguments: JSONValue) -> ToolObservation:
        # Validate schema BEFORE consuming any pre_commit_drop occurrence.
        if not isinstance(tool_name, str) or tool_name not in self._catalog:
            return failure_observation(CONTRACT_UNKNOWN_TOOL, f"unknown tool {tool_name!r}")
        if not isinstance(arguments, dict) or not is_json_object(arguments):
            return self._invalid(tool_name, None, "arguments must be a JSON object")
        try:
            validate_instance(arguments, self._catalog[tool_name]["input_schema"], role=f"{tool_name}.input")
        except EnvironmentContractError as exc:
            return self._invalid(tool_name, arguments, str(exc))

        seq = len(self._ledger) + 1
        is_write = tool_name in self._write_tools
        valid_occ = self._valid_counts.get(tool_name, 0) + 1
        self._valid_counts[tool_name] = valid_occ

        pre_rule = self._rule_for(tool_name, "pre_commit_drop", valid_occ)
        if pre_rule is not None:
            obs = failure_observation(pre_rule.error_code, pre_rule.error_message, pre_rule.error_details)
            self._ledger.append(
                LedgerEntry(seq, self._turn, self._batch, tool_name, dict(arguments), is_write,
                            False, None, False, None, True, "pre_commit_drop", False, pre_rule.error_code, None)
            )
            return obs

        obs = self._inner.invoke(tool_name, arguments)
        ok = obs["ok"]
        committed = is_write and ok
        cdata = obs["data"] if committed else None

        if committed:
            self._commit_counts[tool_name] = self._commit_counts.get(tool_name, 0) + 1
        post_rule = self._rule_for(tool_name, "post_commit_drop", self._commit_counts[tool_name]) if committed else None
        returned = failure_observation(post_rule.error_code, post_rule.error_message, post_rule.error_details) if post_rule else obs
        self._ledger.append(
            LedgerEntry(seq, self._turn, self._batch, tool_name, dict(arguments), is_write,
                        True, ok, committed, cdata, post_rule is not None, post_rule.mode if post_rule else None,
                        returned["ok"], returned["error"]["code"] if returned["error"] else None, returned["data"])
        )
        return returned

    def close(self) -> None:
        self._inner.close()
