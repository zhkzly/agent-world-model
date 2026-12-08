"""Extract a SpecPack and verify quotes against source text before generation."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote

from foundry_v2.env_gen.backend import CodeGenBackend, Usage, unwrap_fence
from foundry_v2.env_gen.loader import has_output_field, infer_capabilities
from foundry_v2.spec_pack import EntitySpec, PolicyClause, SpecPack, parse_spec_pack
from foundry_v2.types import EnvironmentContractError, validate_instance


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


_WS_FOLDER = re.compile(r"(?<![A-Za-z0-9_.:/-])([A-Za-z][A-Za-z0-9_-]{2,24}/)(?=[\s`'\".,;)<]|$)")


def verify_grounding(docs: Mapping[str, str], spec_pack: SpecPack, *, allow_derived_entities: bool = False) -> None:
    """Require ordered verbatim evidence and reject conflicting numeric/symbolic/unit bounds."""
    errors: list[str] = []
    clauses: tuple[EntitySpec | PolicyClause, ...] = (*spec_pack.entities, *spec_pack.policies)
    for clause in clauses:
        identifier = clause.policy_id if isinstance(clause, PolicyClause) else clause.req_id
        try:
            if (ref := clause.source_ref) is None:
                if allow_derived_entities and isinstance(clause, EntitySpec):
                    continue
                raise ValueError("missing source_ref")
            span = " ".join(_source_span(docs, ref).split())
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
            sym_ctx = bool(re.search(r"before\s+or\s+after|±", f"{quoted_text} {span}", re.IGNORECASE))
            for op, number in sorted(expected):
                source_ops = {quoted_op for quoted_op, value in evidence if value == number}
                if sym_ctx and op == ">=" and number < 0 and ("<=", abs(number)) in evidence:
                    continue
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


PROMPTS = tomllib.loads(Path(__file__).with_name("build_contract.toml").read_text(encoding="utf-8"))
_EXTRACT = PROMPTS["extract"].strip()
_SYNTHESIZE = PROMPTS["synthesize"].strip()


def _explicit_metadata(raw: dict[str, Any], docs: Mapping[str, str]) -> None:
    for entity in raw.get("entities", ()):
        if isinstance(ref := entity.get("source_ref"), str) and ref.strip():
            span = _source_span(docs, ref)
            if match := re.search(r"\bnatural_keys:\s*((?:\x60\w+\x60(?:,\s*)?)+)", span):
                entity["natural_keys"] = re.findall(r"\x60(\w+)\x60", match[1])
    for name, content in docs.items():
        if name.endswith(".md") and (match := re.search(r"(?ims)^## [^\n]*seed data[^\n]*\n+(.*?)(?=^#{1,6} |\Z)", content)):
            if (section := match[1].strip()) not in raw.get("summary", ""):
                raw["summary"] = f'{raw["summary"]}\n\n{section}'


def _has_ref(node: Any) -> bool:
    if isinstance(node, dict):
        return "$ref" in node or any(_has_ref(v) for v in node.values())
    return isinstance(node, list) and any(_has_ref(item) for item in node)


def shell_gaps(pack: SpecPack) -> list[str]:
    """Identify missing engineering shell components that Stage 0b can synthesize."""
    gaps: list[str] = []
    if not pack.entities:
        gaps.append("missing entities")
    elif any(not entity.columns for entity in pack.entities) and (pack.policies or any(entity.source_ref is None for entity in pack.entities)):
        gaps.append("entity columns incomplete")
    if not pack.tools:
        gaps.append("missing tools")
        return gaps
    if not any(not t.is_write for t in pack.tools) or not any(t.is_write for t in pack.tools):
        gaps.append("need read and write tools")
    if any(t.is_write and not t.mutates_tables and not t.mutates_workspace_paths for t in pack.tools):
        gaps.append("write tool missing mutation scope")
    if unlinked := {p.policy_id for p in pack.policies} - {pid for t in pack.tools for pid in t.policy_ids}:
        gaps.append(f"unlinked policies: {sorted(unlinked)}")
    if any(_has_ref(t.input_schema) or _has_ref(t.output_schema) for t in pack.tools):
        gaps.append("unresolved $ref in tool schemas")
    caps = infer_capabilities(pack)
    if (any(_WS_FOLDER.search(p.rule_text) for p in pack.policies) or any(t.mutates_workspace_paths for t in pack.tools)) and caps.workspace is None:
        gaps.append("missing workspace capabilities")
    elif (
        caps.workspace
        and (lt := next(t for t in pack.tools if t.name == caps.workspace.list_tool)).output_schema.get("properties")
        and not has_output_field(lt.output_schema, caps.workspace.path_field)
    ):
        gaps.append(f"{lt.name}: list output must contain objects with {caps.workspace.path_field!r}")
    all_pks = {pk for entity in pack.entities for pk in entity.primary_key}
    if any(
        not t.is_write and not t.mutates_workspace_paths and t.name.startswith(("search_", "find_", "lookup_"))
        and not (set(cast(list[str], t.input_schema.get("required", ()))) & all_pks)
        for t in pack.tools
    ) and not caps.entity_searches:
        gaps.append("missing entity search capability / natural_keys")
    return gaps


def _check_pk_strings(schema: Any, pks: set[str], role: str) -> None:
    if isinstance(schema, dict):
        if isinstance(props := schema.get("properties"), dict):
            for name, prop in props.items():
                if name in pks and isinstance(prop, dict) and "type" in prop:
                    typ = prop["type"]
                    if typ != "string" and not (isinstance(typ, list) and set(typ) == {"string", "null"}):
                        raise ValueError(f"{role}.{name}: PK column schema must be string, got {typ!r}")
        for value in schema.values():
            _check_pk_strings(value, pks, role)
    elif isinstance(schema, list):
        for item in schema:
            _check_pk_strings(item, pks, role)


def _validate_shell(base: SpecPack, cand: SpecPack, docs: Mapping[str, str]) -> None:
    by_id = {p.policy_id: p for p in cand.policies}
    if set(by_id) != {p.policy_id for p in base.policies}:
        raise ValueError("Stage 0b cannot add or drop Stage 0a policies")
    for bp in base.policies:
        cp = by_id[bp.policy_id]
        if (cp.title, cp.source_ref, cp.source_quotes, cp.boundary_expression) != (
            bp.title, bp.source_ref, bp.source_quotes, bp.boundary_expression
        ) or not cp.rule_text.strip().startswith(bp.rule_text.strip()):
            raise ValueError(f"{bp.policy_id}: Stage 0b modified locked policy clause")
    cand_ents = {e.table: e for e in cand.entities}
    for be in base.entities:
        if be.source_ref is not None:
            ce = cand_ents.get(be.table)
            if ce is None or ce.source_ref != be.source_ref or ce.source_quotes != be.source_quotes:
                raise ValueError(f"{be.table}: Stage 0b altered grounded entity provenance")
    verify_grounding(docs, cand, allow_derived_entities=True)
    if gaps := shell_gaps(cand):
        raise ValueError("; ".join(gaps))
    if (ws := infer_capabilities(cand).workspace) and not has_output_field(
        next(t.output_schema for t in cand.tools if t.name == ws.list_tool), ws.path_field
    ):
        raise ValueError(f"{ws.list_tool}: output_schema must return objects containing {ws.path_field!r} (not bare strings)")
    pks = {pk for entity in cand.entities for pk in entity.primary_key}
    for tool in cand.tools:
        examples = tool.input_schema.get("examples")
        if not isinstance(examples, list) or not examples:
            raise ValueError(f"{tool.name}: missing input_schema.examples[0]")
        validate_instance(examples[0], tool.input_schema, role=f"{tool.name}.example")
        _check_pk_strings(tool.input_schema, pks, f"{tool.name}.input")
        _check_pk_strings(tool.output_schema, pks, f"{tool.name}.output")


def _spec_json_loop(
    system: str, user: str, backend: CodeGenBackend, validate: Callable[[dict[str, Any]], SpecPack], *, max_retries: int,
) -> tuple[SpecPack, dict[str, Any]]:
    usage, feedback = Usage(), ""
    for attempt in range(1, max_retries + 2):
        response = usage.add(backend.complete_json(system, user + feedback))
        try:
            payload = json.loads(unwrap_fence(response.content, "json"))
            if isinstance(payload, dict) and len(payload) == 1 and isinstance(next(iter(payload.values())), dict):
                payload = next(iter(payload.values()))
            pack = validate(payload)
        except (ValueError, KeyError, TypeError, AttributeError, EnvironmentContractError) as exc:
            detail = (
                (
                    f"missing required ASCII English JSON key {exc!r} "
                    "(check entities[*].req_id/table/primary_key/columns/description, "
                    "tools[*].name/description/input_schema/output_schema/is_write/policy_ids/mutates_tables, "
                    "and top-level SpecPack keys; never translate keys)"
                )
                if isinstance(exc, KeyError)
                else str(exc)
            )
            if attempt > max_retries:
                raise GroundingError(detail) from exc
            feedback = f"\n\nRejected JSON:\n{response.content}\n\nCorrect exactly these errors:\n{detail}"
        else:
            return pack, {"attempts": attempt, "tokens": usage.tokens(), "latency_s": usage.latency_s}
    raise AssertionError("unreachable retry loop")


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

    def check(payload: dict[str, Any]) -> SpecPack:
        _explicit_metadata(payload, docs)
        pack = parse_spec_pack(payload)
        if not pack.policies and (not pack.entities or not pack.tools):
            raise ValueError("at least one operational policy is required")
        verify_grounding(docs, pack)
        return pack

    return _spec_json_loop(_EXTRACT, user, backend, check, max_retries=max_retries)


def complete_spec_shell(
    base: SpecPack, docs: Mapping[str, str], backend: CodeGenBackend, gaps: Sequence[str], *,
    failure: str = "", max_retries: int = 2,
) -> tuple[SpecPack, dict[str, Any]]:
    """Lower Stage 0a policy truth into a complete SpecPack engineering shell."""
    snippets = "\n\n".join(f"FILE: {name}\n{raw[:8000]}" for name, raw in docs.items())
    parts = [f"Stage 0a SpecPack:\n{json.dumps(base.to_dict(), indent=2)}", f"Detected structural gaps: {list(gaps)}", f"Sources:\n{snippets}"]
    if failure:
        parts.append(f"Pre-Stage-3 qualification failure to resolve via shell:\n{failure}")

    def check(payload: dict[str, Any]) -> SpecPack:
        pack = parse_spec_pack(payload)
        _validate_shell(base, pack, docs)
        return pack

    return _spec_json_loop(_SYNTHESIZE, "\n\n".join(parts), backend, check, max_retries=max_retries)
