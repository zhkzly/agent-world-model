"""Host-owned public episode loop, PolicyDrivers, and per-bucket scorecard."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from openai import OpenAI

from foundry_v2.episodes import DefectOwner, EpisodeRecord, PolicySpec, PolicyTurn, TurnCall
from foundry_v2.proxy import FaultProxy, LedgerEntry, ProxyDefectError
from foundry_v2.snapshot import SnapshotError
from foundry_v2.types import (
    Environment,
    EnvironmentRuntimeError,
    JSONObject,
    JSONValue,
    ToolSpec,
    ValidatedEnvironment,
    canonical_json_bytes,
    failure_observation,
    is_json_object,
)
from foundry_v2.verifier import (
    NEUTRAL_OUTPUT_SCHEMA,
    TaskSpec,
    VerifierDefectError,
    verify_reopened_episode,
)


@dataclass(frozen=True, slots=True)
class DriverCall:
    call_id: str
    tool_name: str
    raw_arguments: str | JSONObject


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
    def start(self, system_prompt: str, instruction: str, reset_obs: JSONValue, tools: tuple[ToolSpec, ...]) -> None: ...
    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision: ...
    def close(self) -> None: ...


def build_system_prompt(policy_doc: str, *, include_outcomes: bool = False) -> str:
    schema = NEUTRAL_OUTPUT_SCHEMA
    if not include_outcomes and isinstance(properties := schema["properties"], dict):
        schema = schema | {"properties": {k: properties[k] for k in ("status", "entity_id", "policy_id", "summary")}}
    schema_txt = json.dumps(schema, separators=(",", ":"), sort_keys=True)
    return (
        "You are an operational tool-use agent. Follow the domain policy strictly, rely ONLY on "
        "tool observations, never fabricate IDs or assume an unconfirmed write succeeded/failed. "
        f"When done, reply with ONLY a JSON object matching:\n{schema_txt}\n\n{policy_doc}"
    )


def _strip_examples(value: JSONValue) -> JSONValue:
    if isinstance(value, dict):
        return {key: _strip_examples(item) for key, item in value.items() if key != "examples"}
    if isinstance(value, list):
        return [_strip_examples(item) for item in value]
    return value


def chat_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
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

    def start(self, system_prompt: str, instruction: str, reset_obs: JSONValue, tools: tuple[ToolSpec, ...]) -> None:
        self._idx = 0

    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
        if self._idx >= len(self._steps):
            return DriverDecision()
        step = self._steps[self._idx]
        self._idx += 1
        return step(prior_results) if callable(step) else step

    def close(self) -> None:
        pass


class OpenAIChatDriver:
    def __init__(
        self, *, model_id: str, base_url: str, api_key: str,
        max_turns: int = 12, temperature: float = 0.0, max_tokens: int = 512, timeout: float = 60.0,
    ) -> None:
        self._client = OpenAI(base_url=base_url, api_key=api_key, timeout=timeout, max_retries=0)
        self._spec = PolicySpec(model_id, "openai-chat", "", max_turns)
        self._temperature, self._max_tokens = temperature, max_tokens
        self._messages: list[dict[str, Any]] = []
        self._tools: list[dict[str, Any]] = []

    @property
    def policy_spec(self) -> PolicySpec:
        return self._spec

    def start(self, system_prompt: str, instruction: str, reset_obs: JSONValue, tools: tuple[ToolSpec, ...]) -> None:
        user_msg = f"{instruction}\n\nInitial context: {canonical_json_bytes(reset_obs).decode()}"
        self._messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_msg}]
        self._tools = chat_tools(tools)

    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
        for res in prior_results:
            self._messages.append({"role": "tool", "tool_call_id": res.call_id, "content": canonical_json_bytes(res.observation).decode()})
        try:
            resp: Any = self._client.chat.completions.create(  # type: ignore[call-overload]
                model=self._spec.model_id, messages=self._messages, tools=self._tools,
                tool_choice="auto", temperature=self._temperature, max_tokens=self._max_tokens,
            )
        except Exception as exc:
            return DriverDecision(defect_owner="provider", defect_code=type(exc).__name__, metered=False)
        usage = resp.usage
        prompt, completion = (None, None) if usage is None else (usage.prompt_tokens, usage.completion_tokens)
        p_tok, c_tok = int(prompt or 0), int(completion or 0)
        metered = prompt is not None and completion is not None
        if not resp.choices:
            return DriverDecision(prompt_tokens=p_tok, completion_tokens=c_tok, defect_owner="provider",
                                  defect_code="empty_choices", metered=metered)
        msg = resp.choices[0].message
        amsg: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
        calls: list[DriverCall] = []
        if msg.tool_calls:
            raw_tcs: list[dict[str, Any]] = []
            for tc in msg.tool_calls:
                fn = getattr(tc, "function", None)
                if fn is None or not tc.id:
                    return DriverDecision(prompt_tokens=p_tok, completion_tokens=c_tok, defect_owner="adapter",
                                          defect_code="malformed_tool_call", metered=metered)
                raw_tcs.append({"id": tc.id, "type": "function", "function": {"name": fn.name, "arguments": fn.arguments}})
                calls.append(DriverCall(tc.id, fn.name, fn.arguments))
            amsg["tool_calls"] = raw_tcs
        self._messages.append(amsg)
        return DriverDecision(tuple(calls), None if calls else (msg.content or ""), p_tok, c_tok,
                              assistant_text=(msg.content or None) if calls else None, metered=metered)

    def close(self) -> None:
        self._client.close()


def _parse_args(raw: str | JSONObject) -> JSONObject | None:
    try:
        obj = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return None
    return obj if is_json_object(obj) else None


def run_episode(
    *, env: Environment, write_tools: frozenset[str], task: TaskSpec, driver: PolicyDriver,
    seed_db: Path, final_db: Path, primary_keys: Mapping[str, tuple[str, ...]], policy_doc: str,
    ledger_sink: list[LedgerEntry] | None = None,
    seed_workspace: Path | None = None, final_workspace: Path | None = None, include_outcomes: bool = False, system_prompt: str | None = None,
) -> EpisodeRecord:
    sp = system_prompt if system_prompt is not None else build_system_prompt(policy_doc, include_outcomes=include_outcomes)
    policy = PolicySpec(driver.policy_spec.model_id, driver.policy_spec.driver_id,
                        hashlib.sha256(sp.encode()).hexdigest(), driver.policy_spec.max_turns)
    proxy: FaultProxy | None = None
    tools: tuple[ToolSpec, ...] = ()
    turns: list[PolicyTurn] = []
    parse_errs = max_tok = 0
    unmetered = False
    final_text: str | None = None
    d_owner: DefectOwner | None = None
    d_code: str | None = None
    reset_obs: JSONValue = None

    try:
        proxy = FaultProxy(ValidatedEnvironment(env), write_tools=write_tools, rules=task.fault_rules)
        tools = proxy.tools()
        reset_obs = proxy.reset(task.reset_start)
        if (task.reset_start and "clock_utc" in task.reset_start and
                (not isinstance(reset_obs, dict) or reset_obs.get("clock_utc") is None
                 or reset_obs.get("clock_utc") != task.reset_start["clock_utc"])):
            raise EnvironmentRuntimeError("reset clock_utc differs from requested clock")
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
                if args is None:
                    parse_errs += 1
                    if call.tool_name in write_tools:
                        proxy.invoke(call.tool_name, None)
                    obs = failure_observation("contract.invalid_arguments", "malformed JSON arguments")
                    tcalls.append(TurnCall(call.call_id, call.tool_name, {}, obs))
                else:
                    raw = call.raw_arguments if isinstance(call.raw_arguments, str) else None
                    tcalls.append(TurnCall(call.call_id, call.tool_name, args, proxy.invoke(call.tool_name, args), raw))
            prior = tuple(tcalls)
            turns.append(PolicyTurn(tidx, prior, dec.assistant_text, dec.prompt_tokens, dec.completion_tokens))
    except ProxyDefectError as exc:
        d_owner, d_code = "proxy", str(exc)
    except EnvironmentRuntimeError as exc:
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
            axes = verify_reopened_episode(task=task, seed_db=seed_db, final_db=final_db,
                                           primary_keys=primary_keys, ledger=proxy.ledger, final_text=final_text,
                                           seed_workspace=seed_workspace, final_workspace=final_workspace)
        except (VerifierDefectError, SnapshotError) as exc:
            d_owner, d_code = "verifier", str(exc)
    if axes is None:
        return EpisodeRecord(task.task_id, task.domain_id, task.bucket, policy, sp, task.instruction,
                             reset_obs, tools, tuple(turns), final_text, None, "abstain", None,
                             d_owner or "infrastructure", d_code or "missing_proxy", parse_errs, max_tok, unmetered)
    return EpisodeRecord(task.task_id, task.domain_id, task.bucket, policy, sp, task.instruction,
                         reset_obs, tools, tuple(turns), final_text, axes,
                         "verified_success" if axes.passed else "verified_failure",
                         1.0 if axes.passed else 0.0, None, None, parse_errs, max_tok, unmetered)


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
