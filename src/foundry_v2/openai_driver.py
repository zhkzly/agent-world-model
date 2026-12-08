"""OpenAI-compatible policy driver for live generation and evaluation."""

from typing import Any

from openai import OpenAI, omit

from foundry_v2.env_gen.backend import CodeGenResponse
from foundry_v2.episodes import PolicySpec, TurnCall
from foundry_v2.runner import DriverCall, DriverDecision, chat_tools
from foundry_v2.types import JSONValue, ToolSpec, canonical_json_bytes


class OpenAIChatDriver:
    def __init__(
        self, *, model_id: str, base_url: str, api_key: str,
        max_turns: int = 12, temperature: float = 0.0, max_tokens: int = 512, timeout: float = 240.0,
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

    def complete_json(self, system: str, user: str, *, max_completion_tokens: int | None = None) -> CodeGenResponse:
        """Probe the same endpoint and model used for tool turns."""
        result = self._client.chat.completions.create(
            model=self.policy_spec.model_id, messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_object"}, max_tokens=max_completion_tokens if max_completion_tokens else omit,
        )
        prompt, completion = (result.usage.prompt_tokens, result.usage.completion_tokens) if result.usage else (None, None)
        choice = next(iter(result.choices), None)
        return CodeGenResponse((choice.message.content or "") if choice else "", prompt or 0, completion or 0,
                               metered=prompt is not None and completion is not None,
                               finish_reason=choice.finish_reason if choice else "empty_choices")
