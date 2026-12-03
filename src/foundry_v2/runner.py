"""Host-owned public episode loop, PolicyDrivers, and per-bucket scorecard."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from foundry_v2 import types, verifier
from foundry_v2.episodes import DefectOwner, EpisodeRecord, PolicySpec, PolicyTurn, RewardDisposition, TurnCall
from foundry_v2.proxy import FaultProxy, LedgerEntry, ProxyDefectError
from foundry_v2.snapshot import SnapshotError

if TYPE_CHECKING:
    from foundry_v2.openai_driver import OpenAIChatDriver as OpenAIChatDriver

def __getattr__(name: str) -> object:
    if name == "OpenAIChatDriver":
        from foundry_v2.openai_driver import OpenAIChatDriver

        return OpenAIChatDriver
    raise AttributeError(name)

@dataclass(frozen=True, slots=True)
class DriverCall:
    call_id: str
    tool_name: str
    raw_arguments: str | types.JSONObject

@dataclass(frozen=True, slots=True)
class DriverDecision:
    calls: tuple[DriverCall, ...] = ()
    final_text: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    defect_owner: DefectOwner | None = None
    defect_code: str | None = None
    assistant_text: str | None = None
    metered: bool = True

class PolicyDriver(Protocol):
    @property
    def policy_spec(self) -> PolicySpec: ...
    def start(self, system_prompt: str, instruction: str, reset_obs: types.JSONValue, tools: tuple[types.ToolSpec, ...]) -> None: ...
    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision: ...
    def close(self) -> None: ...

def build_system_prompt(policy_doc: str, *, include_outcomes: bool = False) -> str:
    schema_txt = json.dumps(verifier.EXTENDED_OUTPUT_SCHEMA if include_outcomes else verifier.NEUTRAL_OUTPUT_SCHEMA, separators=(",", ":"), sort_keys=True)
    return (
        "You are an operational tool-use agent. Follow the domain policy strictly, rely ONLY on "
        "tool observations, never fabricate IDs or assume an unconfirmed write succeeded/failed. "
        f"When done, reply with ONLY a JSON object matching:\n{schema_txt}\n\n{policy_doc}"
    )

def _strip_examples(value: types.JSONValue) -> types.JSONValue:
    if isinstance(value, dict):
        return {key: _strip_examples(item) for key, item in value.items() if key != "examples"}
    if isinstance(value, list):
        return [_strip_examples(item) for item in value]
    return value

def chat_tools(tools: Sequence[types.ToolSpec]) -> list[dict[str, Any]]:
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"],
            "parameters": _strip_examples(t["input_schema"])}} for t in tools]

class ScriptedDriver:
    def __init__(
        self,
        steps: Sequence[DriverDecision | Callable[[tuple[TurnCall, ...]], DriverDecision]],
        *,
        model_id: str = "scripted",
        max_turns: int = 12,
    ) -> None:
        self._steps, self._idx = list(steps), 0
        self._spec = PolicySpec(model_id, "scripted", "", max_turns)

    @property
    def policy_spec(self) -> PolicySpec:
        return self._spec

    def start(self, system_prompt: str, instruction: str, reset_obs: types.JSONValue, tools: tuple[types.ToolSpec, ...]) -> None:
        self._idx = 0

    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
        if self._idx >= len(self._steps):
            return DriverDecision()
        step = self._steps[self._idx]
        self._idx += 1
        return step(prior_results) if callable(step) else step

    def close(self) -> None:
        pass

def _parse_args(raw: str | types.JSONObject) -> types.JSONObject | None:
    try:
        obj = types.parse_json(raw) if isinstance(raw, str) else raw
        return obj if types.is_json_object(obj) and isinstance(obj, dict) else None
    except (ValueError, RecursionError):
        return None

def run_episode(
    *, env: types.Environment, write_tools: frozenset[str], task: verifier.TaskSpec, driver: PolicyDriver,
    seed_db: Path, final_db: Path, primary_keys: Mapping[str, tuple[str, ...]], policy_doc: str,
    ledger_sink: list[LedgerEntry] | None = None,
    seed_workspace: Path | None = None, final_workspace: Path | None = None, include_outcomes: bool = False, system_prompt: str | None = None,
) -> EpisodeRecord:
    sp = system_prompt if system_prompt is not None else build_system_prompt(policy_doc, include_outcomes=include_outcomes)
    policy = PolicySpec(driver.policy_spec.model_id, driver.policy_spec.driver_id,
                        hashlib.sha256(sp.encode()).hexdigest(), driver.policy_spec.max_turns)
    proxy: FaultProxy | None = None
    tools: tuple[types.ToolSpec, ...] = ()
    turns: list[PolicyTurn] = []
    parse_errs = max_tok = 0
    unmetered = False
    final_text: str | None = None
    d_owner: DefectOwner | None = None
    d_code: str | None = None
    reset_obs: types.JSONValue = None

    try:
        proxy = FaultProxy(types.ValidatedEnvironment(env), write_tools=write_tools, rules=task.fault_rules)
        tools = proxy.tools()
        reset_obs = proxy.reset(task.reset_start)
        if (task.reset_start and "clock_utc" in task.reset_start and
                (not isinstance(reset_obs, dict) or reset_obs.get("clock_utc") is None
                 or reset_obs.get("clock_utc") != task.reset_start["clock_utc"])):
            raise types.EnvironmentRuntimeError("reset clock_utc differs from requested clock")
        driver.start(sp, task.instruction, reset_obs, tools)
        prior: tuple[TurnCall, ...] = ()
        for tidx in range(1, policy.max_turns + 1):
            dec = driver.next_decision(prior)
            unmetered |= not dec.metered
            max_tok = max(max_tok, dec.prompt_tokens + dec.completion_tokens)
            if dec.defect_owner is not None:
                d_owner, d_code = dec.defect_owner, dec.defect_code
                if dec.prompt_tokens or dec.completion_tokens:
                    turns.append(PolicyTurn(tidx, (), None, dec.prompt_tokens, dec.completion_tokens))
                break
            if not dec.calls:
                final_text = dec.final_text
                turns.append(PolicyTurn(tidx, (), final_text, dec.prompt_tokens, dec.completion_tokens))
                break
            tcalls: list[TurnCall] = []
            for bidx, call in enumerate(dec.calls):
                proxy.set_turn_context(tidx, bidx)
                args = _parse_args(call.raw_arguments)
                raw = call.raw_arguments if isinstance(call.raw_arguments, str) else None
                if args is None:
                    parse_errs += 1
                    if call.tool_name in write_tools:
                        proxy.invoke(call.tool_name, None)
                    obs = types.failure_observation("contract.invalid_arguments", "malformed JSON arguments")
                else:
                    obs = proxy.invoke(call.tool_name, args)
                tcalls.append(TurnCall(call.call_id, call.tool_name, args or {}, obs, raw))
            prior = tuple(tcalls)
            turns.append(PolicyTurn(tidx, prior, dec.assistant_text, dec.prompt_tokens, dec.completion_tokens))
    except ProxyDefectError as exc:
        d_owner, d_code = "proxy", str(exc)
    except types.EnvironmentRuntimeError as exc:
        d_owner, d_code = "environment", str(exc)
    except Exception as exc:
        d_owner, d_code = "infrastructure", type(exc).__name__
    finally:
        try:
            driver.close()
        except Exception as exc:
            if d_owner is None:
                d_owner, d_code = "adapter", f"driver_close_failed:{exc}"
        if proxy is not None:
            try:
                proxy.close()
            except Exception as exc:
                if d_owner is None:
                    d_owner, d_code = "environment", f"close_failed:{exc}"

    if proxy is not None and ledger_sink is not None:
        ledger_sink.extend(proxy.ledger)
    axes = None
    if d_owner is None and proxy is not None:
        try:
            axes = verifier.verify_reopened_episode(task=task, seed_db=seed_db, final_db=final_db,
                                           primary_keys=primary_keys, ledger=proxy.ledger, final_text=final_text,
                                           seed_workspace=seed_workspace, final_workspace=final_workspace)
        except (verifier.VerifierDefectError, SnapshotError) as exc:
            d_owner, d_code = "verifier", str(exc)
    disposition: RewardDisposition = "abstain"
    if axes is not None:
        disposition = "verified_success" if axes.passed else "verified_failure"
    else:
        d_owner, d_code = d_owner or "infrastructure", d_code or "missing_proxy"
    return EpisodeRecord(task.task_id, task.domain_id, task.bucket, policy, sp, task.instruction,
                         reset_obs, tools, tuple(turns), final_text, axes, disposition,
                         float(axes.passed) if axes else None, d_owner, d_code, parse_errs, max_tok, unmetered)

def summarize_episodes(records: Sequence[EpisodeRecord]) -> dict[str, Any]:
    buckets: dict[str, list[EpisodeRecord]] = defaultdict(list)
    for r in records:
        buckets[r.bucket].append(r)

    def _agg(items: Sequence[EpisodeRecord]) -> dict[str, Any]:
        if not items:
            return {"count": 0}
        scored = [r for r in items if r.disposition != "abstain"]
        d = len(scored) or 1
        return {
            "count": len(items), "scored": len(scored), "abstain": len(items) - len(scored),
            "abstain_rate": round((len(items) - len(scored)) / len(items), 4),
            "pass_at_1": round(sum(1 for r in scored if r.reward == 1.0) / d, 4) if scored else None,
            "state_ok": round(sum(1 for r in scored if r.axes and r.axes.state_ok) / d, 4),
            "collateral_ok": round(sum(1 for r in scored if r.axes and r.axes.collateral_ok) / d, 4),
            "process_ok": round(sum(1 for r in scored if r.axes and r.axes.process_ok) / d, 4),
            "output_ok": round(sum(1 for r in scored if r.axes and r.axes.output_ok) / d, 4),
            "format_ok": round(sum(1 for r in scored if r.axes and r.axes.format_ok) / d, 4),
            "tool_parse_errors": sum(r.tool_parse_errors for r in items),
            "avg_turns": round(sum(len(r.turns) for r in items) / len(items), 2),
            "max_tokens_seen": max(r.max_tokens_seen for r in items),
        }

    return {"overall": _agg(records), "by_bucket": {k: _agg(v) for k, v in sorted(buckets.items())}}
