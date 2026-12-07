"""Host-owned public episode loop, PolicyDrivers, and per-bucket scorecard."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from foundry_v2 import types, verifier
from foundry_v2.episodes import DefectOwner, EpisodeRecord, PolicySpec, PolicyTurn, RewardDisposition, TurnCall
from foundry_v2.proxy import FaultProxy, LedgerEntry, ProxyDefectError
from foundry_v2.snapshot import SnapshotError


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

def strip_schema_examples(value: types.JSONValue) -> types.JSONValue:
    if isinstance(value, dict):
        return {key: strip_schema_examples(item) for key, item in value.items() if key != "examples"}
    if isinstance(value, list):
        return [strip_schema_examples(item) for item in value]
    return value

def chat_tools(tools: Sequence[types.ToolSpec]) -> list[dict[str, Any]]:
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"],
            "parameters": strip_schema_examples(t["input_schema"])}} for t in tools]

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

@dataclass(frozen=True, slots=True)
class SessionReset:
    system_prompt: str
    instruction: str
    reset_observation: types.JSONValue
    tools: tuple[types.ToolSpec, ...]
    chat_tools: list[dict[str, Any]]
    initial_messages: list[dict[str, Any]]
    done: bool = False
    defect_owner: DefectOwner | None = None
    defect_code: str | None = None

    @property
    def ok(self) -> bool:
        return not self.done


@dataclass(frozen=True, slots=True)
class StepResult:
    turn_index: int
    calls: tuple[TurnCall, ...]
    tool_messages: tuple[dict[str, Any], ...]
    done: bool
    defect_owner: DefectOwner | None = None
    defect_code: str | None = None


def _defect_for(exc: Exception) -> tuple[DefectOwner, str]:
    owner: DefectOwner = (
        "proxy" if isinstance(exc, ProxyDefectError)
        else "environment" if isinstance(exc, types.EnvironmentRuntimeError) else "infrastructure"
    )
    return owner, (type(exc).__name__ if owner == "infrastructure" else str(exc))


class EpisodeSession:
    """Host-owned single-episode push/pull execution kernel sharing proxy, poisoning, and verification."""

    def __init__(
        self, *, env: types.Environment, write_tools: frozenset[str], task: verifier.TaskSpec,
        seed_db: Path, final_db: Path, primary_keys: Mapping[str, tuple[str, ...]], policy_doc: str,
        model_id: str = "external", driver_id: str = "pull_session", max_turns: int = 12,
        ledger_sink: list[LedgerEntry] | None = None, seed_workspace: Path | None = None,
        final_workspace: Path | None = None, include_outcomes: bool = False, system_prompt: str | None = None,
    ) -> None:
        if max_turns < 1:
            raise ValueError("max_turns must be >= 1")
        self._sp = system_prompt if system_prompt is not None else build_system_prompt(policy_doc, include_outcomes=include_outcomes)
        self.policy = PolicySpec(model_id, driver_id, hashlib.sha256(self._sp.encode()).hexdigest(), max_turns)
        self._env, self._write_tools, self._task, self._seed_db, self._final_db, self._primary_keys = (
            env, write_tools, task, seed_db, final_db, primary_keys,
        )
        self._seed_ws, self._final_ws, self._ledger_sink = seed_workspace, final_workspace, ledger_sink
        self._proxy: FaultProxy | None = None
        self._tools: tuple[types.ToolSpec, ...] = ()
        self._turns: list[PolicyTurn] = []
        self.defect_owner: DefectOwner | None = None
        self.defect_code: str | None = None
        self._reset_obs: types.JSONValue = None
        self.turn_index = self._parse_errs = self._max_tok = 0
        self._unmetered = self._started = self.done = self._closed = self._finalized = False

    def __enter__(self) -> EpisodeSession:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _capture_defect(self, exc: Exception) -> None:
        if self.defect_owner is None:
            self.defect_owner, self.defect_code = _defect_for(exc)
        self.done = True
        self.close()

    def reset(self) -> SessionReset:
        if self._started or self._closed or self._finalized:
            raise RuntimeError("EpisodeSession.reset() requires a fresh session")
        self._started = True
        try:
            self._proxy = FaultProxy(types.ValidatedEnvironment(self._env), write_tools=self._write_tools, rules=self._task.fault_rules)
            self._tools = self._proxy.tools()
            self._reset_obs = self._proxy.reset(self._task.reset_start)
            if (self._task.reset_start and "clock_utc" in self._task.reset_start and
                    (not isinstance(self._reset_obs, dict) or self._reset_obs.get("clock_utc") is None
                     or self._reset_obs.get("clock_utc") != self._task.reset_start["clock_utc"])):
                raise types.EnvironmentRuntimeError("reset clock_utc differs from requested clock")
        except Exception as exc:
            self._capture_defect(exc)
        return SessionReset(
            self._sp, self._task.instruction, self._reset_obs, self._tools, chat_tools(self._tools),
            [{"role": "system", "content": self._sp},
             {"role": "user", "content": f"{self._task.instruction}\n\nInitial context: {types.canonical_json_bytes(self._reset_obs).decode()}"}],
            self.done, self.defect_owner, self.defect_code,
        )

    def step(
        self, calls: Sequence[DriverCall], *, assistant_text: str | None = None,
        prompt_tokens: int = 0, completion_tokens: int = 0, metered: bool = True,
    ) -> StepResult:
        if not self._started or self._finalized or self.done or self._closed or self._proxy is None:
            raise RuntimeError("EpisodeSession.step() requires an active non-done session")
        if not (call_seq := tuple(calls)):
            raise ValueError("EpisodeSession.step() requires at least one tool call")
        self._unmetered, self._max_tok = self._unmetered or not metered, max(self._max_tok, prompt_tokens + completion_tokens)
        tidx = self.turn_index + 1
        try:
            tcalls: list[TurnCall] = []
            for bidx, call in enumerate(call_seq):
                self._proxy.set_turn_context(tidx, bidx)
                args = _parse_args(call.raw_arguments)
                if args is None:
                    self._parse_errs += 1
                    if call.tool_name in self._write_tools:
                        self._proxy.invoke(call.tool_name, None)
                obs = (types.failure_observation("contract.invalid_arguments", "malformed JSON arguments")
                       if args is None else self._proxy.invoke(call.tool_name, args))
                tcalls.append(TurnCall(call.call_id, call.tool_name, args or {}, obs,
                                       call.raw_arguments if isinstance(call.raw_arguments, str) else None))
            prior = tuple(tcalls)
            self.turn_index, self.done = tidx, tidx >= self.policy.max_turns
            self._turns.append(PolicyTurn(tidx, prior, assistant_text, prompt_tokens, completion_tokens))
            return StepResult(tidx, prior, tuple(
                {"role": "tool", "tool_call_id": c.call_id, "content": types.canonical_json_bytes(c.observation).decode()}
                for c in prior
            ), self.done)
        except Exception as exc:
            self._capture_defect(exc)
            return StepResult(tidx, (), (), True, self.defect_owner, self.defect_code)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                (self._proxy if self._proxy is not None else self._env).close()
            except Exception as exc:
                if self.defect_owner is None:
                    self.defect_owner, self.defect_code = "environment", f"close_failed:{exc}"

    def _finalize(
        self, *, final_text: str | None = None, defect_owner: DefectOwner | None = None,
        defect_code: str | None = None, prompt_tokens: int = 0, completion_tokens: int = 0, metered: bool = True,
    ) -> EpisodeRecord:
        recorded_final: str | None = None
        if self.defect_owner is None:
            self.defect_owner, self.defect_code = defect_owner, defect_code
            if defect_owner is not None or self.turn_index < self.policy.max_turns:
                self._unmetered, self._max_tok = self._unmetered or not metered, max(self._max_tok, prompt_tokens + completion_tokens)
            if self._started and self.turn_index < self.policy.max_turns and (defect_owner is None or prompt_tokens or completion_tokens):
                recorded_final = final_text if defect_owner is None else None
                self._turns.append(PolicyTurn(self.turn_index + 1, (), recorded_final, prompt_tokens, completion_tokens))
        self.done = self._finalized = True
        self.close()
        if self._proxy is not None and self._ledger_sink is not None:
            self._ledger_sink.extend(self._proxy.ledger)
        axes = None
        if self.defect_owner is None and self._proxy is not None:
            try:
                axes = verifier.verify_reopened_episode(
                    task=self._task, seed_db=self._seed_db, final_db=self._final_db, primary_keys=self._primary_keys,
                    ledger=self._proxy.ledger, final_text=recorded_final,
                    seed_workspace=self._seed_ws, final_workspace=self._final_ws,
                )
            except (verifier.VerifierDefectError, SnapshotError) as exc:
                self.defect_owner, self.defect_code = "verifier", str(exc)
        disposition: RewardDisposition = ("verified_success" if axes.passed else "verified_failure") if axes is not None else "abstain"
        if axes is None:
            self.defect_owner, self.defect_code = self.defect_owner or "infrastructure", self.defect_code or "missing_proxy"
        return EpisodeRecord(
            self._task.task_id, self._task.domain_id, self._task.bucket, self.policy, self._sp, self._task.instruction,
            self._reset_obs, self._tools, tuple(self._turns), recorded_final, axes, disposition,
            float(axes.passed) if axes else None, self.defect_owner, self.defect_code,
            self._parse_errs, self._max_tok, self._unmetered, ledger=self._proxy.ledger if self._proxy is not None else (),
        )

    def abstain(
        self, defect_owner: DefectOwner, defect_code: str | None = None, *,
        prompt_tokens: int = 0, completion_tokens: int = 0, metered: bool = True,
    ) -> EpisodeRecord:
        if self._finalized:
            raise RuntimeError("EpisodeSession is already finalized")
        return self._finalize(defect_owner=defect_owner, defect_code=defect_code,
                              prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, metered=metered)

    def finish(
        self, final_text: str | None = None, *, prompt_tokens: int = 0, completion_tokens: int = 0, metered: bool = True,
    ) -> EpisodeRecord:
        if not self._started or self._finalized or (self._closed and self.defect_owner is None):
            raise RuntimeError("EpisodeSession.finish() requires a started, non-finalized session")
        if (self.defect_owner is None and self.turn_index >= self.policy.max_turns
                and (final_text is not None or prompt_tokens or completion_tokens or not metered)):
            raise ValueError("max_turns already reached; finish() cannot accept final_text or token counts")
        return self._finalize(final_text=final_text, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, metered=metered)


def run_episode(
    *, env: types.Environment, write_tools: frozenset[str], task: verifier.TaskSpec, driver: PolicyDriver,
    seed_db: Path, final_db: Path, primary_keys: Mapping[str, tuple[str, ...]], policy_doc: str,
    ledger_sink: list[LedgerEntry] | None = None,
    seed_workspace: Path | None = None, final_workspace: Path | None = None, include_outcomes: bool = False, system_prompt: str | None = None,
) -> EpisodeRecord:
    with EpisodeSession(
        env=env, write_tools=write_tools, task=task, seed_db=seed_db, final_db=final_db, primary_keys=primary_keys,
        policy_doc=policy_doc, model_id=driver.policy_spec.model_id, driver_id=driver.policy_spec.driver_id,
        max_turns=driver.policy_spec.max_turns, ledger_sink=ledger_sink, seed_workspace=seed_workspace,
        final_workspace=final_workspace, include_outcomes=include_outcomes, system_prompt=system_prompt,
    ) as session:
        terminal = DriverDecision()
        try:
            if (info := session.reset()).ok:
                driver.start(info.system_prompt, info.instruction, info.reset_observation, info.tools)
                prior: tuple[TurnCall, ...] = ()
                while not session.done:
                    dec = driver.next_decision(prior)
                    if dec.defect_owner is not None or not dec.calls:
                        terminal = dec
                        break
                    prior = session.step(dec.calls, assistant_text=dec.assistant_text, prompt_tokens=dec.prompt_tokens,
                                         completion_tokens=dec.completion_tokens, metered=dec.metered).calls
        except Exception as exc:
            owner, code = _defect_for(exc)
            terminal = DriverDecision(defect_owner=owner, defect_code=code)
        finally:
            try:
                driver.close()
            except Exception as exc:
                if terminal.defect_owner is None and session.defect_owner is None:
                    terminal = DriverDecision(defect_owner="adapter", defect_code=f"driver_close_failed:{exc}",
                                              prompt_tokens=terminal.prompt_tokens, completion_tokens=terminal.completion_tokens,
                                              metered=terminal.metered)
        return (
            session.abstain(terminal.defect_owner, terminal.defect_code, prompt_tokens=terminal.prompt_tokens,
                            completion_tokens=terminal.completion_tokens, metered=terminal.metered)
            if terminal.defect_owner is not None else
            session.finish(terminal.final_text, prompt_tokens=terminal.prompt_tokens,
                           completion_tokens=terminal.completion_tokens, metered=terminal.metered)
        )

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
