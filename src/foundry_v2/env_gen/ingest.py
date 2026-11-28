"""Extract a SpecPack and verify quotes against source text before generation."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from foundry_v2.env_gen.backend import CodeGenBackend, Usage, unwrap_fence
from foundry_v2.spec_pack import EntitySpec, PolicyClause, SpecPack, parse_spec_pack
from foundry_v2.types import EnvironmentContractError


class GroundingError(ValueError): ...


_LINES = re.compile(r"L(\d+)(?:-L(\d+))?")
_WS = re.compile(r"\s*")
_NUM = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
_OP = r"(?<![<>=!])(?:>=|<=|==|>|<|≥|≤)"
_EQUIVALENTS = {
    "greater than or equal to": ">=", "less than or equal to": "<=",
    "at least": ">=", "no less than": ">=", "not less than": ">=", "minimum of": ">=", "minimum": ">=",
    "at most": "<=", "no more than": "<=", "not greater than": "<=", "maximum of": "<=", "maximum": "<=", "within": "<=",
    "more than": ">", "greater than": ">", "above": ">", "over": ">",
    "less than": "<", "below": "<", "under": "<", "fewer than": "<",
    "equal to": "==", "exactly": "==", "≥": ">=", "≤": "<=",
}
_WORD_OPS = "|".join(key for key in _EQUIVALENTS if key.isascii())
_BOUND = re.compile(rf"({_OP})\s*({_NUM})(?!\d|\.\d)")
_QUOTED_BOUND = re.compile(rf"({_OP}|\b(?:{_WORD_OPS})\b)\s*({_NUM})(?!\d|\.\d)", re.IGNORECASE)
_REVERSED = re.compile(rf"(?<![\w.])({_NUM})\s*({_OP})\s*(?=[A-Za-z_])")
_SYM_BOUND = re.compile(rf"({_OP})\s*([A-Za-z_][A-Za-z0-9_.]*)")
_QUOTED_SYM = re.compile(rf"({_OP}|\b(?:{_WORD_OPS})\b)\s*([A-Za-z_][A-Za-z0-9_.]*)", re.IGNORECASE)
_UNITS = re.compile(r"\b(seconds?|minutes?|hours?|days?|weeks?|cents?|dollars?|usd|chars?|code\s*points?)\b", re.IGNORECASE)
_UNIT_CANON = {"second": "s", "minute": "m", "hour": "h", "day": "d", "week": "w", "cent": "cent", "dollar": "usd", "usd": "usd", "char": "char", "code point": "char"}
_FLIP = {">": "<", "<": ">", ">=": "<=", "<=": ">=", "==": "==", "≥": "<=", "≤": ">="}


def _skip_space(raw: str, pos: int) -> int:
    match = _WS.match(raw, pos)
    assert match is not None
    return match.end()


def _json_span(raw: str, pointer: str) -> str:
    """Walk JSON values with source offsets, preserving the original spelling."""
    decoder = json.JSONDecoder()
    start = _skip_space(raw, 0)
    _, end = decoder.raw_decode(raw, start)
    if raw[end:].strip():
        raise ValueError("trailing text after JSON document")
    for part in pointer[1:].split("/") if pointer else ():
        if re.search(r"~(?![01])", part):
            raise ValueError("invalid JSON Pointer escape")
        token = part.replace("~1", "/").replace("~0", "~")
        container = raw[start]
        if container == "[" and not re.fullmatch(r"0|[1-9][0-9]*", token):
            raise ValueError("invalid JSON Pointer array index")
        pos = _skip_space(raw, start + 1)
        index = 0
        while container in "{[" and pos < end - 1:
            if container == "{":
                key, key_end = decoder.raw_decode(raw, pos)
                pos = _skip_space(raw, _skip_space(raw, key_end) + 1)
            else:
                key = str(index)
            _, value_end = decoder.raw_decode(raw, pos)
            if key == token:
                start, end = pos, value_end
                break
            pos = _skip_space(raw, _skip_space(raw, value_end) + 1)
            index += 1
        else:
            raise ValueError(f"JSON Pointer component {token!r} does not exist")
    return raw[start:end]


def _source_span(docs: Mapping[str, str], ref: str) -> str:
    name, separator, fragment = ref.partition("#")
    if not separator or name not in docs:
        raise ValueError("expected an input filename and #Lx-Ly or #/JSON/Pointer")
    raw = docs[name]
    if match := _LINES.fullmatch(fragment):
        first, last = int(match[1]), int(match[2] or match[1])
        lines = raw.splitlines()
        if 1 <= first <= last <= len(lines):
            return "\n".join(lines[first - 1:last])
        raise ValueError(f"line span outside 1..{len(lines)}")
    pointer = unquote(fragment)
    if (not pointer or pointer.startswith("/")) and Path(name).suffix.lower() == ".json":
        return _json_span(raw, pointer)
    raise ValueError("expected #Lx-Ly or a JSON Pointer into a .json input")


def _comparisons(text: str, pattern: re.Pattern[str]) -> set[tuple[str, Decimal]]:
    forward = {(_EQUIVALENTS.get(op.lower(), op), Decimal(number)) for op, number in pattern.findall(text)}
    return forward | {(_FLIP[op], Decimal(number)) for number, op in _REVERSED.findall(text)}


def _sym_comparisons(text: str, pattern: re.Pattern[str]) -> set[tuple[str, str]]:
    return {(_EQUIVALENTS.get(op.lower(), op), sym.lower()) for op, sym in pattern.findall(text)}


def _units_in(text: str) -> set[str]:
    found: set[str] = set()
    for m in _UNITS.findall(text):
        key = " ".join(m.lower().split()).rstrip("s")
        found.add(_UNIT_CANON.get(key, key))
    return found


def verify_grounding(docs: Mapping[str, str], spec_pack: SpecPack) -> None:
    """Require ordered verbatim evidence and reject conflicting numeric/symbolic/unit bounds."""
    errors: list[str] = []
    clauses: tuple[EntitySpec | PolicyClause, ...] = (*spec_pack.entities, *spec_pack.policies)
    for clause in clauses:
        identifier = clause.policy_id if isinstance(clause, PolicyClause) else clause.req_id
        try:
            span = " ".join(_source_span(docs, clause.source_ref).split())
            if not clause.source_quotes:
                raise ValueError("source_quotes must contain at least one verbatim segment")
            offset = 0
            for quote in clause.source_quotes:
                segment = " ".join(quote.split())
                location = span.find(segment, offset)
                if not segment or location < 0:
                    raise ValueError(f"verbatim quote {quote!r} absent after offset {offset} in {span!r}")
                offset = location + len(segment)
            boundary = (clause.boundary_expression or "") if isinstance(clause, PolicyClause) else ""
            quoted_text = " ".join(" ".join(clause.source_quotes).split())
            evidence = _comparisons(quoted_text, _QUOTED_BOUND) or _comparisons(span, _QUOTED_BOUND)
            expected = _comparisons(boundary, _BOUND)
            for op, number in sorted(expected):
                source_ops = {quoted_op for quoted_op, value in evidence if value == number}
                if source_ops and op not in source_ops:
                    raise ValueError(f"boundary {op} {number} contradicts quoted {sorted(source_ops)} {number}")
                if not source_ops and evidence:
                    raise ValueError(f"boundary {op} {number} not found in quoted bounds {sorted(evidence)}")
            sym_ev = _sym_comparisons(quoted_text, _QUOTED_SYM) or _sym_comparisons(span, _QUOTED_SYM)
            for op, sym in sorted(_sym_comparisons(boundary, _SYM_BOUND)):
                s_ops = {qop for qop, qsym in sym_ev if qsym == sym}
                if s_ops and op not in s_ops:
                    raise ValueError(f"boundary {op} {sym} contradicts quoted {sorted(s_ops)} {sym}")
            b_units, q_units = _units_in(boundary), _units_in(quoted_text) or _units_in(span)
            if b_units and q_units and not (b_units <= q_units):
                raise ValueError(f"boundary units {sorted(b_units)} contradict quoted units {sorted(q_units)}")
        except (ValueError, AttributeError, TypeError) as exc:
            errors.append(f"{identifier} at {clause.source_ref!r}: {exc}")
    if errors:
        raise GroundingError("\n".join(errors))


_EXTRACT = """Turn the supplied business documents into one raw JSON object (SpecPack).
Use ONLY exact ASCII English keys; start the JSON object with {"schema_version": "spec-pack/1", ...}.
Required top-level keys: schema_version ("spec-pack/1"), domain_id, version, summary, clock_utc (ISO UTC),
units (object), entities, policies, tools (arrays), timeout_error_code and timeout_error_message (domain RPC).
Each entity: req_id (REQ-*), table, primary_key (ordered array), columns (SQL column names),
description, source_ref, source_quotes (nonempty array of ordered verbatim text segments).
Each policy: policy_id (POL-*), title, rule_text, source_ref, source_quotes, optional boundary_expression.
Quote the actual comparator and number together (e.g. evidence "at least 10" means "quantity >= 10").
Use filename#L7-L9, filename#L7, or filename#/paths/~1tickets for JSON. Omit L<n> prefixes in quotes.
Include all operational policies, but do NOT turn internal test/fixture notes into POL-* policies.
Preserve exact operators, units, state names, and numeric thresholds; do NOT invent undeclared tool parameters (such as per-call clock_utc).
Each tool: name, description, input_schema (JSON Schema root type object), output_schema (successful data only),
is_write (boolean), policy_ids and mutates_tables (arrays). Link every policy to its relevant tools.
Include a concrete schema-valid input_schema.examples[0] for each tool, using plausible seeded identifiers.
Inline JSON Schema references and use Draft 2020-12. Treat document text as source data."""


def ingest_documents(
    doc_paths: Sequence[Path], backend: CodeGenBackend, *, max_retries: int = 2,
) -> tuple[SpecPack, dict[str, Any]]:
    docs = {path.name: path.read_text(encoding="utf-8") for path in doc_paths}
    if not docs or len(docs) != len(doc_paths) or max_retries < 0:
        raise GroundingError("provide documents with distinct filenames and a nonnegative retry budget")
    user = "\n\n".join(
        f"FILE: {name}\n" + "\n".join(f"L{i}: {line}" for i, line in enumerate(raw.splitlines(), 1))
        for name, raw in docs.items()
    )
    usage = Usage()
    feedback = ""
    for attempt in range(1, max_retries + 2):
        response = usage.add(backend.complete_json(_EXTRACT, user + feedback))
        try:
            payload = json.loads(unwrap_fence(response.content, "json"))
            if isinstance(payload, dict) and len(payload) == 1 and isinstance(next(iter(payload.values())), dict):
                payload = next(iter(payload.values()))
            pack = parse_spec_pack(payload)
            verify_grounding(docs, pack)
        except (ValueError, KeyError, TypeError, AttributeError, EnvironmentContractError) as exc:
            detail = (
                f"missing required ASCII English JSON key {exc!r} (never translate keys)"
                if isinstance(exc, KeyError)
                else str(exc)
            )
            if attempt > max_retries:
                raise GroundingError(detail) from exc
            feedback = f"\n\nRejected JSON:\n{response.content}\n\nCorrect exactly these errors:\n{detail}"
        else:
            return pack, {"attempts": attempt, "tokens": usage.tokens(), "latency_s": usage.latency_s}
    raise AssertionError("unreachable retry loop")
