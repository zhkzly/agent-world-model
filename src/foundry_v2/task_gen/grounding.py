"""Synthesis grounding from observed reads and durable writes."""

import json
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import cast

from foundry_v2.env_gen.loader import LoadedEnvironment, workspace_texts
from foundry_v2.snapshot import RowChange, WriteRule, open_readonly_sqlite
from foundry_v2.spec_pack import SpecPack
from foundry_v2.task_spec import state
from foundry_v2.task_spec.blueprint import AggregateCheck, Op, ProcessSpec, RowMatch, RowReference
from foundry_v2.task_spec.replay import Reads, seed_id_values, token_visible
from foundry_v2.types import JSONObject, JSONValue, canonical_json_bytes
from foundry_v2.types import json_fields_match as matches


def project_details(data: JSONObject, schema: JSONObject, related: list[JSONObject], *, root: bool) -> JSONObject | None:
    if not related or not isinstance(properties := schema.get("properties"), dict):
        return {}
    projection: JSONObject = {}
    for name, definition in properties.items():
        if not root and name not in data:
            continue
        items = definition.get("items") if isinstance(definition, dict) else None
        fields = items.get("properties") if isinstance(items, dict) else None
        if not isinstance(fields, dict) or not (shared := fields.keys() & related[0].keys()):
            continue
        expected: list[JSONValue] = [{k: row[k] for k in shared} for row in related]
        if not state.projects(data.get(name), expected):
            return None
        projection[name] = expected
    return projection

type ParentInsert = tuple[RowChange, state.ColumnPairs]
type NaturalAttributes = dict[tuple[int | str, ...], str]

def insert_identities(
    loaded: LoadedEnvironment, seed: Path, inserts: Sequence[RowChange],
    creation_args: Mapping[tuple[str, tuple[JSONValue, ...]], JSONObject], writers: Sequence[str],
) -> tuple[dict[int, set[str]], dict[int, list[ParentInsert]]]:
    """Locate generated key columns and links to other inserts with generated keys."""
    # In effect-only synthesis each possible writer must accept a key before treating it as supplied.
    generated = {id(c): state.generated_columns(loaded, c, args) if (args := creation_args.get((c.table, c.pk))) is not None
                 else {col for col in state.row_key(loaded, c) if any(
                     col not in cast(JSONObject, tool.input_schema.get("properties", {}))
                     for tool in loaded.spec_pack.tools if tool.is_write and c.table in tool.mutates_tables
                     and (not writers or tool.name in writers))} for c in inserts}
    edges: dict[int, list[ParentInsert]] = defaultdict(list)
    with closing(open_readonly_sqlite(seed)) as conn:
        for child in inserts:
            assert child.after is not None
            for table, pairs in state.foreign_keys(conn, loaded.primary_keys, child.table):
                where = {dst: child.after[src] for src, dst in pairs}
                if None in where.values():
                    continue
                if state.rows(conn, table, where).fetchone() is not None:
                    generated[id(child)].difference_update(src for src, _ in pairs)
                edges[id(child)].extend((p, pairs) for p in inserts
                                        if p.table == table and matches(p.after or {}, where))
    while True:
        size = sum(map(len, generated.values()))
        for child in inserts:
            generated[id(child)].update(src for parent, pairs in edges[id(child)] for src, dst in pairs
                                        if dst in generated[id(parent)] and src in loaded.primary_keys[child.table])
        if sum(map(len, generated.values())) == size:
            break
    return generated, {id(c): [(p, pairs) for p, pairs in edges[id(c)] if any(dst in generated[id(p)] for _, dst in pairs)]
                       for c in inserts}

def bind_fault_recovery(loaded: LoadedEnvironment, before: Reads, after: Reads, relevant: list[RowChange],
                   base: ProcessSpec, args: JSONObject, *, seed: Path | None = None) -> tuple[ProcessSpec, ProcessSpec] | None:
    commits, absent, previous, bindings, identities, commit_args = (dict[str, JSONValue]() for _ in range(6))
    errors: set[str] = set()
    schemas = {tool.name: tool.output_schema for tool in loaded.spec_pack.tools}
    keys = loaded.primary_keys
    with closing(open_readonly_sqlite(seed or loaded.seed_db)) as conn:
        unique = {t: state.unique_keys(conn, keys[t], t) for t in {c.table for c in relevant}}
        fks = {t: state.foreign_keys(conn, keys, t) for t in unique}
    for (call, old), (replayed, new) in zip(before, after, strict=True):
        if call != replayed or not new["ok"]:
            continue
        name, read_args = call["tool_name"], call["arguments"]
        for change in relevant:
            if (record := change.after) is None or not matches(
                read_args, {k: record[k] for k in read_args.keys() & record.keys()}
            ):
                continue
            pk = state.row_key(loaded, change)
            related = [c.after for c in relevant if c is not change and c.after is not None
                       and any(parent == change.table and all(c.after[src] == record[dst] for src, dst in cols)
                               for parent, cols in fks[c.table])]
            proof = None
            for row in state.objects(new["data"]):
                identity = state.lookup_identity(record, read_args | row, unique[change.table])
                visible = {k: record[k] for k in change.changed_columns - pk.keys() if k in row}
                if not visible and change.op == "insert":
                    visible = {k: record[k] for k in pk.keys() & row.keys()}
                if not identity or not visible or not matches(row, visible):
                    continue
                if (details := project_details(row, schemas.get(name, {}), related, root=row is new["data"])) is None:
                    continue
                proof = identity, {k: record[k] for k in identity.keys() & row.keys()} | visible | details
                break
            if proof is None:
                continue
            identity, observed = proof
            if old["ok"] and state.contains(old["data"], observed):
                continue
            prior = {k: change.before[k] for k in observed.keys() & change.before.keys()} if change.before else {}
            shown_identity = {k: v for k, v in identity.items() if k in observed}
            code = old["error"]["code"] if old["error"] else ""
            scopes = unique[change.table] + [frozenset(src for src, _ in cols) for _, cols in fks[change.table]
                                             if "array" in state.schema_types(schemas.get(name, {}))]
            bound = code.rsplit(".", 1)[-1] == "not_found" and any(
                keys <= read_args.keys() and all(record[k] is not None for k in keys)
                and matches(read_args, {k: record[k] for k in keys})
                for keys in scopes)
            if name not in commits:
                commits[name], commit_args[name] = observed, read_args
            if name not in absent and (bound or (old["ok"] and (
                    state.contains(old["data"], prior) if prior else not state.contains(old["data"], shown_identity)))):
                absent[name], previous[name], bindings[name] = observed, prior, read_args
                identities[name] = identity
                if bound:
                    errors.add(code)
    if not commits or not absent:
        return None
    return (replace(base, mode="post_commit_drop", read_tools=tuple(sorted(commits)), commit_match_keys=commits,
                    absent_match_keys=commit_args, expected_retry_args=args),
            replace(base, mode="pre_commit_drop", read_tools=tuple(sorted(absent)), commit_match_keys=absent,
                    decisive_read_fields=previous, absent_match_keys=bindings, absent_error_codes=tuple(sorted(errors)),
                    expected_retry_args=args, commit_identity_keys=identities))

def obligations(
    loaded: LoadedEnvironment, changes: tuple[RowChange, ...], *,
    seed: Path | None = None, open_pk_tables: frozenset[str] | None = None,
    creation_args: Mapping[tuple[str, tuple[JSONValue, ...]], JSONObject] | None = None,
    writers: Sequence[str] = (),
) -> tuple[tuple[WriteRule, ...], tuple[RowMatch | AggregateCheck, ...]]:
    rules: list[WriteRule] = []
    assertions: list[RowMatch | AggregateCheck] = []
    counts: Counter[str] = Counter()
    inserts = [c for c in changes if c.op == "insert" and (open_pk_tables is None or c.table in open_pk_tables)]
    generated_keys, refs = insert_identities(loaded, seed or loaded.seed_db, inserts, creation_args or {}, writers)
    generated = [c for c in inserts if generated_keys[id(c)]]
    stable: dict[int, JSONObject] = {
        id(c): {col: value for col, value in (c.after or {}).items() if col not in
                generated_keys[id(c)].union(src for p, cols in refs[id(c)] for src, dst in cols if dst in generated_keys[id(p)])}
        for c in generated
    }
    requirements: dict[bytes, RowMatch] = {}
    for c in generated:
        links = tuple(RowReference(tuple(src for src, _ in cols), p.table, tuple(dst for _, dst in cols), stable[id(p)])
                      for p, cols in refs[id(c)])
        selector = stable[id(c)]
        identity = canonical_json_bytes([c.table, selector, [
            [list(r.columns), r.parent_table, list(r.parent_columns), r.parent_where] for r in links]])
        existing = requirements.get(identity)
        requirements[identity] = RowMatch(c.table, selector, {}, 1 if existing is None else existing.count + 1, True, links)
    assertions.extend(requirements.values())
    for change in changes:
        table, key, after = change.table, state.row_key(loaded, change), change.after
        is_open = id(change) in stable
        expected: dict[str, tuple[Op, JSONValue]] = {
            col: ("==", after[col]) for col in sorted(change.changed_columns - key.keys()) if after is not None}
        if not is_open:
            assertions.append(RowMatch(table, key, expected, int(after is not None)))
        rules.append(WriteRule(table, frozenset({change.op}), change.changed_columns, None if is_open else frozenset({change.pk})))
        if change.op != "update":
            counts[table] += 1 if change.op == "insert" else -1
        elif change.before is not None and after is not None:
            assertions.extend(AggregateCheck(table, key, "sum", col, delta_vs_seed=after[col] - change.before[col])
                         for col in expected if all(type(row[col]) in (int, float) for row in (change.before, after)))
    assertions.extend(AggregateCheck(table, {}, "count", delta_vs_seed=n) for table, n in counts.items())
    return tuple(rules), tuple(assertions)

REFERENCE = r"\b(?:filing|reference|ref|case|document|label|identifier)\b"

def operand_tokens(text: str, pattern: re.Pattern[str]) -> dict[int, str]:
    text = re.sub(r"""(?<!\w)(?:"[^"\n]*"|“[^”\n]*”|'[^'\n]*'|‘[^’\n]*’)""", lambda m: " " * len(m[0]), text)
    operands = {}
    for match in pattern.finditer(text):
        sentence = re.split(r"\.\s+|[!?\n]", text[:match.start()])[-1]
        clause = re.split(r"[,;]", sentence)[-1]
        if (re.match(r"\s*Match\b", sentence, re.I) or re.search(rf"{REFERENCE}|\w\s*[:=]\s*$", clause, re.I)
                or re.search(r"\b(?:available|ordered|reserved|on[- ]hand)\s*$", clause, re.I)
                or re.match(rf"\s*(?:units?\s+)?(?:is|as|for)\s+(?:the\s+)?{REFERENCE}", text[match.end():], re.I)):
            continue
        operands[match.start(1)] = match[1]
    return operands

def directional_clauses(instruction: str, roles: tuple[str, str]) -> tuple[str, str] | None:
    if re.search(r"\b(?:(?:either|both) directions?|either way|interchangeable|vice versa|or (?:the )?reverse)\b", instruction, re.I):
        return None
    source, destination = {"from", "source", "origin", "sender", "dispatch"}, {"to", "destination", "dest", "into", "recipient", "receiving"}
    first, second = (source if role in source else destination if role in destination else {role} for role in roles)
    anchors = "|".join(map(re.escape, sorted(first | second)))
    parts = re.split(rf"\b({anchors})\b|\.\s+|[!?\n]", instruction, flags=re.I)
    # Each split keeps the role marker and its following clause. Sentence breaks have no role marker.
    clauses = [(marker.casefold(), clause) for marker, clause in zip(parts[1::2], parts[2::2], strict=True) if marker]
    left, right = ("\n".join(clause for marker, clause in clauses if marker in aliases) for aliases in (first, second))
    return (left, right) if left.strip() and right.strip() else None

def natural_attribute_uniqueness_ok(
    instruction: str, targets: Mapping[str, JSONObject] | Sequence[tuple[str, JSONObject]],
    seed: Path, keys: Mapping[str, tuple[str, ...]], pack: SpecPack, workspace: Path | None = None, *,
    locators: Sequence[str | tuple[str, str]] | None = None,
) -> bool:
    """Check a proposed natural locator against its actual distractors and cited documents."""
    ids = seed_id_values(seed, keys)
    folded = instruction.casefold()
    if any(token_visible(pk, instruction) or (len(pk) >= 4 and pk.casefold() in folded) for pk in ids):
        return False
    docs: list[tuple[set[str], str]] = []
    if workspace and targets:
        for path, text in workspace_texts(workspace):
            labels = {path.as_posix(), path.name, path.stem,
                      *(line[2:].strip() for line in text.splitlines() if line.startswith("# "))}
            try:
                data = json.loads(text) if path.suffix == ".json" else {}
            except ValueError:
                data = {}
            if isinstance(data, dict):
                labels.update(data[k] for k in ("name", "title", "subject") if isinstance(data.get(k), str))
            docs.append((labels, text))
    labels_count = Counter(label.casefold() for labels, _ in docs for label in labels)
    def cited(context: str) -> list[str]:
        return [text for labels, text in docs if any(labels_count[label.casefold()] == 1
                                                     and token_visible(label, context) for label in labels)]
    def identifies(actual: NaturalAttributes, alternatives: list[NaturalAttributes], context: str, documents: list[str]) -> bool:
        for text in (context, *(context + "\n" + doc for doc in documents)):
            clues = {k: v for k, v in actual.items() if token_visible(v, text)}
            if clues and all(not clues.items() <= other.items() for other in alternatives):
                return True
        return False
    targets = tuple(targets.items() if isinstance(targets, Mapping) else targets)
    contexts = (instruction,) * len(targets) if locators is None else locators
    public_docs = cited(instruction)
    with closing(open_readonly_sqlite(seed)) as conn:
        links = {table: state.foreign_keys(conn, keys, table) for table in keys}
        def signature(table: str, row: JSONObject, seen: frozenset[str] = frozenset()) -> NaturalAttributes:
            fields: NaturalAttributes = {(k,): str(v) for k, v in row.items() if k not in keys[table]
                                         and type(v) in (str, int) and v != "" and str(v) not in ids}
            for i, (parent, pairs) in enumerate(links[table]):
                where = {dst: row[src] for src, dst in pairs}
                if parent not in seen | {table} and None not in where.values() and (record := state.rows(conn, parent, where).fetchone()):
                    fields.update({(i, *key): v for key, v in signature(parent, dict(record), seen | {table}).items()})
            return fields
        declared = {e.table for e in pack.entities}
        for (table, key), locator in zip(targets, contexts, strict=True):
            if table not in declared or key.keys() != set(keys.get(table, ())) or not (target := state.rows(conn, table, key).fetchone()):
                return False
            actual = signature(table, dict(target))
            alternatives = [signature(table, dict(row)) for row in state.rows(conn, table, {}) if not matches(dict(row), key)]
            if isinstance(locator, tuple):
                own, opposite = locator
                if not identifies(actual, alternatives, own, cited(own)) or identifies(actual, alternatives, opposite, cited(opposite)):
                    return False
            elif not identifies(actual, alternatives, locator, public_docs):
                return False
    return True
