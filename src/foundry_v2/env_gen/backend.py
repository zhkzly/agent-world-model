"""Generation backends with explicit per-response accounting."""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from subprocess import run
from time import perf_counter
from typing import Any, Protocol, cast

from foundry_v2.types import JSONObject, is_json_object

DEFAULT_MODEL = "gpt-6.2-sol-fast"


@dataclass(frozen=True, slots=True)
class CodeGenResponse:
    content: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_s: float = 0.0
    model_id: str = ""
    metered: bool = True
    finish_reason: str | None = None


class CodeGenBackend(Protocol):
    def complete_json(self, system: str, user: str) -> CodeGenResponse: ...
    def complete_code(self, system: str, user: str) -> CodeGenResponse: ...


@dataclass(slots=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_s: float = 0.0
    unmetered: bool = False

    def add(self, response: CodeGenResponse) -> CodeGenResponse:
        self.prompt_tokens += response.prompt_tokens
        self.completion_tokens += response.completion_tokens
        self.latency_s += response.latency_s
        self.unmetered |= not response.metered
        return response

    def tokens(self) -> dict[str, int]:
        return {"prompt": self.prompt_tokens, "completion": self.completion_tokens,
                "total": self.prompt_tokens + self.completion_tokens}

def strict_json_object(raw: str | bytes) -> JSONObject:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        if len(doc := dict(pairs)) != len(pairs):
            raise ValueError("duplicate JSON field")
        return doc

    result = json.loads(raw, object_pairs_hook=unique)
    if not is_json_object(result):
        raise ValueError("expected a finite JSON object")
    return cast(JSONObject, result)


def unwrap_fence(content: str, language: str) -> str:
    text = content.strip()
    fence = chr(96) * 3
    block = re.search(rf"(?im)^[ \t]*{fence}(?:{language})?[ \t]*\r?\n([\s\S]*?)\r?\n[ \t]*{fence}[ \t]*$", text)
    return block[1].strip() if block else text


def complete_chat_json(
    client: Any,
    model: str,
    system: str,
    user: str,
    *,
    as_json: bool = True,
    max_completion_tokens: int | None = None,
    disable_retries: bool = False,
) -> CodeGenResponse:
    from openai import omit

    start = perf_counter()
    active = client.with_options(max_retries=0) if disable_retries else client
    response = active.chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        response_format={"type": "json_object"} if as_json else {"type": "text"},
        max_tokens=max_completion_tokens if max_completion_tokens is not None else omit,
    )
    choice = response.choices[0] if response.choices else None
    content = (choice.message.content or "") if choice else ""
    usage = response.usage
    prompt, completion = (None, None) if usage is None else (usage.prompt_tokens, usage.completion_tokens)
    return CodeGenResponse(
        content if as_json else unwrap_fence(content, "python|py"),
        prompt or 0,
        completion or 0,
        perf_counter() - start,
        getattr(response, "model", None) or model,
        metered=prompt is not None and completion is not None,
        finish_reason=getattr(choice, "finish_reason", None) if choice else "empty_choices",
    )


class OpenAIJSONBackend:
    def __init__(
        self, model: str = DEFAULT_MODEL, *, base_url: str | None = None, api_key: str | None = None, timeout: float = 240.0,
    ) -> None:
        from openai import OpenAI

        self.model = model
        self.usage = Usage()
        self._client = OpenAI(base_url=base_url, api_key=api_key, timeout=timeout)

    @property
    def route(self) -> str:
        return str(self._client.base_url)

    def _complete(self, system: str, user: str, *, as_json: bool, max_completion_tokens: int | None = None) -> CodeGenResponse:
        return self.usage.add(complete_chat_json(
            self._client,
            self.model,
            system,
            user,
            as_json=as_json,
            max_completion_tokens=max_completion_tokens,
            disable_retries=(max_completion_tokens is not None),
        ))

    def complete_json(self, system: str, user: str, *, max_completion_tokens: int | None = None) -> CodeGenResponse:
        return self._complete(system, user, as_json=True, max_completion_tokens=max_completion_tokens)

    def complete_code(self, system: str, user: str) -> CodeGenResponse:
        return self._complete(system, user, as_json=False)


class CodexBuilderBackend:
    def build(self, workspace: Path, prompt: str) -> None:
        source = Path(__file__).resolve().parent
        host = next((parent for parent in source.parents if (parent / "pyproject.toml").is_file()), source)
        profile = f'{{":root"="read", ":workspace_roots"="write", {json.dumps(str(host))}="deny"}}'
        result = run(
            ["codex", "exec", "-m", "gpt-6.2-sol", "-c", 'model_reasoning_effort="max"',
             "-c", 'service_tier="fast"', "--skip-git-repo-check", "-c", 'default_permissions="workspace-write"',
             "-c", f"permissions.workspace-write.filesystem={profile}", "-c", "permissions.workspace-write.network.enabled=false",
             "--enable", "skip_host_skill_discovery",
             "--ignore-user-config", "--ignore-rules", "--ephemeral", "-c", 'shell_environment_policy.inherit="none"', "-"],
            cwd=workspace, input=prompt, text=True, capture_output=True, timeout=1200, check=False,
        )
        if result.returncode:
            raise RuntimeError(f"codex exec exited with {result.returncode}: {(result.stderr or result.stdout)[-3500:]}")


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

    def complete_json(self, system: str, user: str, *, max_completion_tokens: int | None = None) -> CodeGenResponse:
        return self._complete("json", system, user)

    def complete_code(self, system: str, user: str) -> CodeGenResponse:
        return self._complete("code", system, user)
