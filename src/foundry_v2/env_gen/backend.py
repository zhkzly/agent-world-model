"""Generation backends with explicit per-response accounting."""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from time import perf_counter
from typing import Protocol

from openai import OpenAI

from foundry_v2.types import JSONObject

DEFAULT_MODEL = "gpt-6.2-sol-fast"


@dataclass(frozen=True, slots=True)
class CodeGenResponse:
    content: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_s: float = 0.0
    model_id: str = ""


class CodeGenBackend(Protocol):
    def complete_json(self, system: str, user: str) -> CodeGenResponse: ...
    def complete_code(self, system: str, user: str) -> CodeGenResponse: ...


@dataclass(slots=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_s: float = 0.0

    def add(self, response: CodeGenResponse) -> CodeGenResponse:
        self.prompt_tokens += response.prompt_tokens
        self.completion_tokens += response.completion_tokens
        self.latency_s += response.latency_s
        return response

    def tokens(self) -> dict[str, int]:
        return {"prompt": self.prompt_tokens, "completion": self.completion_tokens,
                "total": self.prompt_tokens + self.completion_tokens}


def unwrap_fence(content: str, language: str) -> str:
    text = content.strip()
    fence = chr(96) * 3
    block = re.search(rf"(?im)^[ \t]*{fence}(?:{language})?[ \t]*\r?\n([\s\S]*?)\r?\n[ \t]*{fence}[ \t]*$", text)
    return block[1].strip() if block else text


class OpenAIJSONBackend:
    def __init__(
        self, model: str = DEFAULT_MODEL, *, base_url: str | None = None, api_key: str | None = None,
    ) -> None:
        self.model = model
        self.usage = Usage()
        self._client = OpenAI(base_url=base_url, api_key=api_key)

    def _complete(self, system: str, user: str, *, as_json: bool) -> CodeGenResponse:
        start = perf_counter()
        response = self._client.chat.completions.create(
            model=self.model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_object"} if as_json else {"type": "text"},
        )
        content = response.choices[0].message.content or ""
        usage = response.usage
        return self.usage.add(CodeGenResponse(
            unwrap_fence(content, "json" if as_json else "python|py"),
            usage.prompt_tokens if usage else 0, usage.completion_tokens if usage else 0,
            perf_counter() - start, response.model or self.model,
        ))

    def complete_json(self, system: str, user: str) -> CodeGenResponse:
        return self._complete(system, user, as_json=True)

    def complete_code(self, system: str, user: str) -> CodeGenResponse:
        return self._complete(system, user, as_json=False)


class FakeBackend:
    def __init__(self, responses: Iterable[CodeGenResponse | str | JSONObject]) -> None:
        self.responses = deque(responses)
        self.calls: list[tuple[str, str, str]] = []

    def _complete(self, kind: str, system: str, user: str) -> CodeGenResponse:
        self.calls.append((kind, system, user))
        if not self.responses:
            raise ValueError(f"FakeBackend has no response for {kind} call {len(self.calls)}")
        response = self.responses.popleft()
        if isinstance(response, CodeGenResponse):
            return response
        return CodeGenResponse(response if isinstance(response, str) else json.dumps(response), model_id="fake")

    def complete_json(self, system: str, user: str) -> CodeGenResponse:
        return self._complete("json", system, user)

    def complete_code(self, system: str, user: str) -> CodeGenResponse:
        return self._complete("code", system, user)
