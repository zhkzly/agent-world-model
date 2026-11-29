"""Shared model budgeting and the optional public-instruction clarification."""

import json
import re
from collections import Counter
from dataclasses import dataclass, field

from foundry_v2.env_gen.backend import CodeGenBackend, OpenAIJSONBackend, Usage
from foundry_v2.task_gen.screen import prompt_is_clean
from foundry_v2.types import JSONObject, is_json_object

REGISTERS = ("operations request", "support message", "dispatch note", "terse email", "shift briefing")
IDENTIFIER = re.compile(r"\b(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]+\b")

@dataclass(slots=True)
class SynthesisUsage:
    proposal: Usage = field(default_factory=Usage)
    audit: Usage = field(default_factory=Usage)
    clarification: Usage = field(default_factory=Usage)
    rejected: Counter[str] = field(default_factory=Counter)
    drafts: int = 0
    proposed: int = 0
    candidates: int = 0

    @property
    def total_tokens(self) -> int:
        return sum(u.prompt_tokens + u.completion_tokens for u in (self.proposal, self.audit, self.clarification))

    @property
    def unmetered(self) -> bool:
        return any(u.unmetered for u in (self.proposal, self.audit, self.clarification))

class TokenBudgetExhausted(RuntimeError): ...

def complete_packet(
    backend: CodeGenBackend, usage: Usage, system: str, packet: object, *, remaining: int, maximum: int,
) -> JSONObject:
    payload = json.dumps(packet, ensure_ascii=False, allow_nan=False)
    if remaining <= 0:
        raise TokenBudgetExhausted
    if isinstance(backend, OpenAIJSONBackend):
        ceiling = min(maximum, remaining - len((system + payload).encode()) - 128)
        if ceiling < 1:
            raise TokenBudgetExhausted
        response = backend.complete_json(system, payload, max_completion_tokens=ceiling)
    else:
        response = backend.complete_json(system, payload)
    usage.add(response)
    raw: JSONObject = json.loads(response.content)
    if not is_json_object(raw):
        raise ValueError("expected a JSON object")
    if response.prompt_tokens + response.completion_tokens > remaining:
        raise TokenBudgetExhausted(raw)
    return raw

def clarify_instruction(backend: CodeGenBackend, stats: SynthesisUsage, instruction: str,
                        teacher_text: str, *, remaining: int) -> str | None:
    try:
        raw = complete_packet(backend, stats.clarification,
            'Clarify only the ambiguity reported by the reader. Use only the supplied public text. '
            'Preserve the action, record, operands and output request. Do not add new identifiers, '
            'policy decisions or procedural hints. Return {"instruction": "..."}.',
            {"instruction": instruction, "teacher_text": teacher_text}, remaining=remaining, maximum=240)
        text = raw.get("instruction")
        if (isinstance(text, str) and text != instruction and prompt_is_clean(text)
                and set(IDENTIFIER.findall(text)) <= set(IDENTIFIER.findall(instruction))
                and all(literal in text for literal in re.findall(r'"([^"\n]+)"', instruction))):
            return text
    except (ValueError, TokenBudgetExhausted):
        pass
    stats.rejected["clarification:failed"] += 1
    return None
