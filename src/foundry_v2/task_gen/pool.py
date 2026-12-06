"""Discover public records and preserve the argument chain that made each visible."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import cached_property
from itertools import islice, product
from pathlib import PurePosixPath
from string import ascii_lowercase, digits
from typing import cast

from foundry_v2.env_gen.loader import EnvCapabilities
from foundry_v2.env_gen.mechanism_graph import Table, properties, required
from foundry_v2.spec_pack import SpecPack
from foundry_v2.task_spec.contracts import CallStep, PublicEnvironmentFactory
from foundry_v2.types import JSONObject, JSONValue, canonical_json_bytes, json_fields_match


def event_time(value: JSONValue) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.replace(tzinfo=dt.tzinfo or UTC).timestamp()
    except (ValueError, OSError, OverflowError):
        return None

def clock_text(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat().replace("+00:00", "Z")

def records(data: JSONValue, path: str = "$", parent: JSONObject | None = None
            ) -> Iterator[tuple[str, JSONObject, JSONObject]]:
    if isinstance(data, dict):
        own = {k: v for k, v in data.items() if not isinstance(v, (list, dict))}
        fields = (parent or {}) | own
        if own:
            yield path, data, fields
        for k, value in data.items():
            yield from records(value, f"{path}.{k}", fields)
    elif isinstance(data, list):
        for i, value in enumerate(data):
            yield from records(value, f"{path}[{i}]", parent)

def table_rows(data: JSONValue, table: str, tables: Mapping[str, Table], pk: tuple[JSONValue, ...] | None = None) -> list[JSONObject]:
    """Return record dicts in `data` genuinely owned by `table` (optionally matching `pk`)."""
    tbl = tables[table]
    pk_cols, cols = tbl.pk, set(tbl.columns)
    foreign_pks = [set(s.pk) for other, s in tables.items() if other != table and s.pk and not (set(s.pk) <= cols)]
    return [row for _, row, _ in records(data) if pk_cols and set(pk_cols) <= row.keys()
            and (pk is None or all(row[k] == v for k, v in zip(pk_cols, pk, strict=True)))
            and len(row.keys() & cols) > len(pk_cols) and not any(fp <= row.keys() for fp in foreign_pks)]

def merge_calls(*chains: Sequence[CallStep]) -> tuple[CallStep, ...]:
    return tuple({(call.tool_name, canonical_json_bytes(call.arguments)): call for chain in chains for call in chain}.values())

def project(schema: JSONObject, fields: JSONObject) -> JSONObject | None:
    keys = required(schema)
    return {k: fields[k] for k in keys} if all(k in fields and fields[k] is not None for k in keys) else None

def variants(schema: JSONObject) -> tuple[JSONObject, ...]:
    knobs = {}
    mandatory = required(schema)
    for name, field in properties(schema).items():
        values = field.get("enum", [False, True] if field.get("type") == "boolean" else [])
        if isinstance(values, list) and values:
            knobs[name] = values if name in mandatory else [None, *values]
    return tuple({k: v for k, v in zip(knobs, values, strict=True) if v is not None}
                 for values in islice(product(*knobs.values()), 48))

@dataclass(frozen=True, slots=True)
class PublicRecord:
    table: str
    pk_tuple: tuple[JSONValue, ...]
    parent_key: str | None
    source_trace: tuple[CallStep, ...]
    fields: JSONObject
    own: JSONObject
    @property
    def key(self) -> str:
        return record_key(self.table, self.pk_tuple)

def record_key(table: str, pk: Sequence[JSONValue]) -> str:
    return f"{table}/{canonical_json_bytes(list(pk)).decode()}"

def merge_projection(other: JSONObject, preferred: JSONObject) -> JSONObject:
    scalars = {k: v for k, v in other.items() if v is not None and not isinstance(v, (dict, list))}
    return preferred | scalars | {k: v for k, v in preferred.items() if v is not None}

class ProvenanceEntityPool:
    def __init__(self, pack: SpecPack, tables: Mapping[str, Table], capabilities: EnvCapabilities | None = None) -> None:
        self.pack, self.tables = pack, tables
        self.capabilities = capabilities or EnvCapabilities()
        self.rows: dict[str, PublicRecord] = {}
        self.readers = tuple(t for t in pack.tools if not t.is_write)
        self.natural = {e.table: e.natural_keys for e in pack.entities}
        self._search_arg = {es.search_tool: es.query_arg for es in self.capabilities.entity_searches}
        self._search_cols = {es.table: (es.label_column, *es.disambiguator_columns)
                             for es in self.capabilities.entity_searches}
        self.workspace_path_arg = self.capabilities.workspace.path_arg if self.capabilities.workspace else "path"
        self.workspace_path_field = self.capabilities.workspace.path_field if self.capabilities.workspace else "path"
        self._scores: dict[str, tuple[int, tuple[int, int]]] = {}
    def matching(self, table: str, fields: JSONObject) -> Iterator[str]:
        pk = self.tables[table].pk
        if set(pk) <= fields.keys():
            key = record_key(table, tuple(fields[col] for col in pk))
            if key in self.rows and json_fields_match(self.rows[key].fields, fields):
                yield key
        else:
            yield from (r.key for r in self.rows.values() if r.table == table and json_fields_match(r.fields, fields))
    def argument_targets(self, call: CallStep, *, role: str | None = None) -> set[str]:
        args = call.arguments
        tables = next((t.mutates_tables for t in self.pack.tools if t.name == call.tool_name), ())
        selectors = [(t, {k: args[k] for k in shape.pk}) for t, shape in self.tables.items() if role is None and set(shape.pk) <= args.keys()]
        for table in tables:
            shape = self.tables[table]
            selectors.extend((table, {k: args[k] for k in index}) for index in shape.uniques if role is None and set(index) <= args.keys())
            for fk in shape.foreign_keys:
                if role is not None and all(source != role for source, _ in fk.columns):
                    continue
                bound = {dst: args[src] for src, dst in fk.columns if src in args}
                if len(bound) == len(fk.columns):
                    selectors.append((fk.parent, bound))
                for parent in self.tables[fk.parent].foreign_keys:
                    if all(src in bound for src, _ in parent.columns):
                        selectors.append((parent.parent, {dst: bound[src] for src, dst in parent.columns}))
        return {key for table, fields in selectors if None not in fields.values() for key in self.matching(table, fields)}
    @cached_property
    def links(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        parents, children = defaultdict(list), defaultdict(list)
        for row in self.rows.values():
            for fk in self.tables[row.table].foreign_keys if row.table else ():
                by_col = {dst: row.fields.get(src) for src, dst in fk.columns}
                if None not in by_col.values():
                    for parent in self.matching(fk.parent, by_col):
                        parents[row.key].append(parent)
                        children[parent].append(row.key)
        return parents, children
    def related(self, keys: Iterable[str], *, parents: bool) -> tuple[PublicRecord, ...]:
        links = self.links[0 if parents else 1]
        ordered = list(dict.fromkeys(keys))
        seen = set(ordered)
        for key in ordered:
            for linked in links.get(key, ()):
                if linked not in seen:
                    ordered.append(linked)
                    seen.add(linked)
        return tuple(self.rows[k] for k in ordered)
    @cached_property
    def clue_terms(self) -> tuple[dict[str, set[str]], Counter[tuple[str, str]]]:
        terms = {r.key: {v.casefold() for k, v in r.own.items() if isinstance(v, str) and len(v) >= 5
                         and (k in self.natural[r.table] or event_time(v) is not None)}
                 for r in self.rows.values() if r.table}
        return terms, Counter((self.rows[key].table, term) for key, words in terms.items() for term in words)
    def linked_document(self, row: PublicRecord, doc: PublicRecord) -> bool:
        terms, counts = self.clue_terms
        text = str(doc.own).casefold()
        return (any(v in text and (counts[row.table, v] == 1 or event_time(v.upper()) is not None) for v in terms[row.key])
                and all(any(v in text for v in terms[r.key]) for r in self.related((row.key,), parents=True)[1:]
                        if not self.links[0].get(r.key) and terms[r.key]))
    @cached_property
    def documents(self) -> tuple[PublicRecord, ...]:
        return tuple(row for row in self.rows.values() if not row.table)
    def _ingest(self, step: CallStep, data: JSONValue, chain: tuple[CallStep, ...]) -> None:
        for cached in ("links", "clue_terms", "documents"):
            self.__dict__.pop(cached, None)
        parents: dict[str, str] = {}
        specificity = sum(len(v) for c in chain
                          if isinstance(v := c.arguments.get(self._search_arg.get(c.tool_name, "query")), str)), -len(chain)
        for path, own, carried in records(data, parent=step.arguments):
            possible = (name for name, table in self.tables.items()
                        if set(table.pk) & own.keys() and all(carried.get(k) is not None for k in table.pk))
            matched = max(possible, key=lambda name: (len(own.keys() & set(self.tables[name].columns)), len(self.tables[name].pk)), default="")
            if matched:
                table, pk = matched, tuple(carried[k] for k in self.tables[matched].pk)
            elif (isinstance(path_value := own.get(self.workspace_path_field, own.get(self.workspace_path_arg)), str)
                  and any(self.workspace_path_arg in properties(t.input_schema) for t in self.pack.tools)):
                table, pk = "", (path_value,)
            else:
                continue
            parent = next((parents[p] for p in reversed(parents) if path.startswith(p + ".")), None)
            row = PublicRecord(table, pk, parent, chain, carried, own)
            parents[path] = key = row.key
            score = (len(own) if table else max(len(str(v)) for v in own.values()), specificity)
            prior = self.rows.get(key)
            if prior is None or score > self._scores[key]:
                self._scores[key] = score
                prior, row = row, prior
            self.rows[key] = prior if row is None else replace(
                prior, fields=merge_projection(row.fields, prior.fields), own=merge_projection(row.own, prior.own))
    def bindings(self, fields: JSONObject) -> Iterator[JSONObject]:
        """Map declared FK role columns and workspace path fields into the scope of the observed target tuple."""
        yield fields
        if self.workspace_path_field != self.workspace_path_arg and self.workspace_path_field in fields:
            yield fields | {self.workspace_path_arg: fields[self.workspace_path_field]}
        for table in self.tables.values():
            for fk in table.foreign_keys:
                if all(src in fields for src, _ in fk.columns):
                    yield fields | {dst: fields[src] for src, dst in fk.columns}
                if all(dst in fields for _, dst in fk.columns):
                    yield fields | {src: fields[dst] for src, dst in fk.columns}
    def scoped_reads(self, fields: JSONObject) -> tuple[CallStep, ...]:
        return tuple(CallStep(t.name, args) for t in self.readers
                     if (args := project(t.input_schema, fields)) and self._search_arg.get(t.name, "query") not in args)
    def bootstrap(self, factory: PublicEnvironmentFactory) -> None:
        with closing(factory("pool")) as env:
            reset = cast(JSONObject, env.reset())
            self._ingest(CallStep("", {}), reset, ())
            runtime = {tool["name"]: tool["input_schema"] for tool in env.tools()}
            seen: set[tuple[str, bytes]] = set()
            def sweep(name: str, args: JSONObject, prior: tuple[CallStep, ...] = ()) -> None:
                schema = runtime[name]
                for knobs in variants(schema):
                    page, chain = args | knobs, prior
                    for _ in range(24):
                        key = name, canonical_json_bytes(page)
                        if key in seen or not set(required(schema)) <= page.keys():
                            break
                        seen.add(key)
                        call = CallStep(name, page)
                        obs = env.invoke(name, page)
                        if not obs["ok"]:
                            break
                        chain = merge_calls(chain, (call,))
                        self._ingest(call, obs["data"], chain)
                        if (cursor := next_page(schema, page, obs["data"])) is None:
                            break
                        page = page | cursor
            for tool in self.readers:
                schema = runtime[tool.name]
                if (bound := project(schema, reset)) is not None:
                    sweep(tool.name, bound)
                if ((ws := self.capabilities.workspace) and tool.name == ws.list_tool
                        and ws.list_folder_arg and ws.list_folder_arg in required(schema)):
                    prefixes = sorted({PurePosixPath(p).parts[0] for t in self.pack.tools
                                       for p in t.mutates_workspace_paths if PurePosixPath(p).parts})
                    for prefix in prefixes:
                        sweep(tool.name, {ws.list_folder_arg: prefix})
                q_arg = self._search_arg.get(tool.name)
                if q_arg is None and not self._search_arg and "query" in properties(schema):
                    q_arg = "query"
                if (q_arg and q_arg in properties(schema) and set(required(schema)) <= {q_arg}
                        and (required(schema) or "limit" in properties(schema))):
                    for query in ascii_lowercase + digits:
                        sweep(tool.name, {q_arg: query})
                    terms = {str(v) for row in self.rows.values()
                             for k, v in row.own.items() if isinstance(v, str) and v
                             and (k in self.natural.get(row.table, ()) or k in self._search_cols.get(row.table, ())
                                  or k == self.workspace_path_field)}
                    for term in sorted(terms):
                        sweep(tool.name, {q_arg: PurePosixPath(term).name})
            for table in self.tables.values():
                pk = set(table.pk)
                links = [f for f in table.foreign_keys if {k for k, _ in f.columns} <= pk]
                if len(pk) < 2 or pk != {k for f in links for k, _ in f.columns}:
                    continue
                sources = [[({k: r.fields[v] for k, v in f.columns}, r.source_trace)
                            for r in self.rows.values() if r.table == f.parent and all(v in r.fields for _, v in f.columns)]
                           for f in links]
                for parts in islice(product(*sources), 256):
                    fields = {k: v for part, _ in parts for k, v in part.items()}
                    if all(fields[k] == v for part, _ in parts for k, v in part.items()):
                        for call in self.scoped_reads(fields):
                            if call.arguments.keys() == pk:
                                sweep(call.tool_name, fields, merge_calls(*(chain for _, chain in parts)))
            for _ in range(5):
                size = len(seen)
                for row in tuple(self.rows.values()):
                    for fields in self.bindings(row.fields):
                        for call in self.scoped_reads(fields):
                            sweep(call.tool_name, call.arguments, row.source_trace)
                if size == len(seen):
                    break

def next_page(schema: JSONObject, args: JSONObject, data: JSONValue) -> JSONObject | None:
    if not isinstance(data, dict):
        return None
    fields = properties(schema)
    for param, field in fields.items():
        if (param.endswith(("cursor", "page_token")) and (token := data.get(f"next_{param}", data.get(param)))
                and token != args.get(param)):
            return {param: token}
        if not param.endswith("_before") or field.get("format") != "date-time":
            continue
        limit = args.get("limit", fields.get("limit", {}).get("default", fields.get("limit", {}).get("maximum")))
        if not isinstance(limit, int) or not any(isinstance(v, list) and len(v) >= limit for v in data.values()):
            continue
        stem = param.removesuffix("_before")
        events = [ts for _, row, _ in records(data) for key, v in row.items()
                  if (key == stem or key.startswith(stem + "_")) and (ts := event_time(v)) is not None]
        if events:
            return {param: clock_text(min(events))}
    return None
