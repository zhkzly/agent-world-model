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
from foundry_v2.proxy import FaultProxy, ProxyDefectError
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


class PolicyDriver(Protocol):
    @property
    def policy_spec(self) -> PolicySpec: ...
    def start(self, system_prompt: str, instruction: str, reset_obs: JSONValue, tools: tuple[ToolSpec, ...]) -> None: ...
    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision: ...
    def close(self) -> None: ...


def build_system_prompt(policy_doc: str) -> str:
    schema_txt = json.dumps(NEUTRAL_OUTPUT_SCHEMA, separators=(",", ":"), sort_keys=True)
    return (
        "You are an operational tool-use agent. Follow the domain policy strictly, rely ONLY on "
        "tool observations, never fabricate IDs or assume an unconfirmed write succeeded/failed. "
        f"When done, reply with ONLY a JSON object matching:\n{schema_txt}\n\n{policy_doc}"
    )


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
        self._tools = [
            {"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
            for t in tools
        ]

    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
        for res in prior_results:
            self._messages.append({"role": "tool", "tool_call_id": res.call_id, "content": canonical_json_bytes(res.observation).decode()})
        try:
            resp: Any = self._client.chat.completions.create(  # type: ignore[call-overload]
                model=self._spec.model_id, messages=self._messages, tools=self._tools,
                tool_choice="auto", temperature=self._temperature, max_tokens=self._max_tokens,
            )
        except Exception as exc:
            return DriverDecision(defect_owner="provider", defect_code=type(exc).__name__)
        if not resp.choices:
            return DriverDecision(defect_owner="provider", defect_code="empty_choices")
        msg, usage = resp.choices[0].message, resp.usage
        p_tok = int(usage.prompt_tokens) if usage and usage.prompt_tokens else 0
        c_tok = int(usage.completion_tokens) if usage and usage.completion_tokens else 0
        amsg: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
        calls: list[DriverCall] = []
        if msg.tool_calls:
            raw_tcs: list[dict[str, Any]] = []
            for tc in msg.tool_calls:
                fn = getattr(tc, "function", None)
                if fn is None or not tc.id:
                    return DriverDecision(defect_owner="adapter", defect_code="malformed_tool_call")
                raw_tcs.append({"id": tc.id, "type": "function", "function": {"name": fn.name, "arguments": fn.arguments}})
                calls.append(DriverCall(tc.id, fn.name, fn.arguments))
            amsg["tool_calls"] = raw_tcs
        self._messages.append(amsg)
        return DriverDecision(tuple(calls), None if calls else (msg.content or ""), p_tok, c_tok)

    def close(self) -> None:
        self._client.close()


def _parse_args(raw: str | JSONObject) -> JSONObject | None:
    if isinstance(raw, str):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return obj if is_json_object(obj) else None
    return raw if is_json_object(raw) else None


def run_episode(
    *, env: Environment, write_tools: frozenset[str], task: TaskSpec, driver: PolicyDriver,
    seed_db: Path, final_db: Path, primary_keys: Mapping[str, tuple[str, ...]], policy_doc: str,
) -> EpisodeRecord:
    sp = build_system_prompt(policy_doc)
    policy = PolicySpec(driver.policy_spec.model_id, driver.policy_spec.driver_id,
                        hashlib.sha256(sp.encode()).hexdigest(), driver.policy_spec.max_turns)
    proxy: FaultProxy | None = None
    tools: tuple[ToolSpec, ...] = ()
    turns: list[PolicyTurn] = []
    parse_errs = max_tok = 0
    final_text: str | None = None
    d_owner: DefectOwner | None = None
    d_code: str | None = None
    reset_obs: JSONValue = None

    try:
        proxy = FaultProxy(ValidatedEnvironment(env), write_tools=write_tools, rules=task.fault_rules)
        tools = proxy.tools()
        reset_obs = proxy.reset(None)
        driver.start(sp, task.instruction, reset_obs, tools)
        prior: tuple[TurnCall, ...] = ()
        for tidx in range(1, policy.max_turns + 1):
            dec = driver.next_decision(prior)
            max_tok = max(max_tok, dec.prompt_tokens + dec.completion_tokens)
            if dec.defect_owner is not None:
                d_owner, d_code = dec.defect_owner, dec.defect_code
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
                    obs = failure_observation("contract.invalid_arguments", "malformed JSON arguments")
                    tcalls.append(TurnCall(call.call_id, call.tool_name, {}, obs))
                else:
                    tcalls.append(TurnCall(call.call_id, call.tool_name, args, proxy.invoke(call.tool_name, args)))
            prior = tuple(tcalls)
            turns.append(PolicyTurn(tidx, prior, None, dec.prompt_tokens, dec.completion_tokens))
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

    if d_owner is not None or proxy is None:
        return EpisodeRecord(task.task_id, task.domain_id, task.bucket, policy, sp, task.instruction,
                             reset_obs, tools, tuple(turns), final_text, None, "abstain", None,
                             d_owner or "infrastructure", d_code or "missing_proxy", parse_errs, max_tok)
    try:
        axes = verify_reopened_episode(task=task, seed_db=seed_db, final_db=final_db,
                                       primary_keys=primary_keys, ledger=proxy.ledger, final_text=final_text)
    except (VerifierDefectError, SnapshotError) as exc:
        return EpisodeRecord(task.task_id, task.domain_id, task.bucket, policy, sp, task.instruction,
                             reset_obs, tools, tuple(turns), final_text, None, "abstain", None,
                             "verifier", str(exc), parse_errs, max_tok)
    return EpisodeRecord(task.task_id, task.domain_id, task.bucket, policy, sp, task.instruction,
                         reset_obs, tools, tuple(turns), final_text, axes,
                         "verified_success" if axes.passed else "verified_failure",
                         1.0 if axes.passed else 0.0, None, None, parse_errs, max_tok)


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
