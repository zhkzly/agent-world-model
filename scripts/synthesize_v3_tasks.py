"""Discover and verify long-horizon tasks using frozen public environments."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from importlib import import_module
from itertools import groupby
from pathlib import Path, PurePosixPath
from statistics import median
from tempfile import TemporaryDirectory
from threading import Lock
from time import sleep
from typing import Any, Literal, TypedDict, cast

from openai import APIConnectionError, APIStatusError, OpenAIError
from scripts.audit_tasks import automated_audit, brief_system_prompt, read_blueprint, read_jsonl
from scripts.synthesize_tasks import _json_default

from foundry_v2.env_gen.backend import CodeGenBackend, CodeGenResponse, OpenAIJSONBackend
from foundry_v2.env_gen.discovery import _facts
from foundry_v2.env_gen.loader import LoadedEnvironment, episode_workspace, load_generated_env
from foundry_v2.episodes import EpisodeRecord, TurnCall
from foundry_v2.openai_driver import OpenAIChatDriver
from foundry_v2.proxy import FaultMode, FaultProxy, FaultRule, LedgerEntry
from foundry_v2.rsi.dataset import _lengths, episode_to_chat_messages, export_verified_sft, prepare_sft
from foundry_v2.runner import DriverDecision, chat_tools
from foundry_v2.snapshot import (
    RowChange,
    WorkspaceChange,
    WorkspaceRule,
    check_workspace_collateral,
    diff_sqlite,
    diff_workspace,
    open_readonly_sqlite,
)
from foundry_v2.spec_pack import SpecPack, ToolContract
from foundry_v2.task_gen import blueprint as bp
from foundry_v2.task_gen.blueprint import ScenarioCall
from foundry_v2.task_gen.diversity import load_seed_rows, relevant_seed_rows
from foundry_v2.task_gen.proposer import GroundedRecipe, audit_spec_compliance
from foundry_v2.task_gen.screen import (
    DriverFactory,
    leaked_internal_ids,
    prompt_is_clean,
    screen_task,
    seed_id_values,
)
from foundry_v2.task_gen.synthesizer import SynthesisUsage, complete_packet
from foundry_v2.task_spec import artifact_payload
from foundry_v2.task_spec.replay import replay_writes
from foundry_v2.types import Environment, JSONObject, JSONValue, ToolObservation, ValidatedEnvironment
from foundry_v2.verifier import parse_neutral_output

type Scalar = str | int | float | bool | None
type Goal = Callable[[Environment, tuple[LedgerEntry, ...], Path, Path, Path | None, Path | None], bool]
type Archetype = Literal["cross_doc_disambig_mutate", "mixed_partial_refusal", "mid_chain_fault_pair"]
ARCHETYPES: tuple[Archetype, ...] = ("cross_doc_disambig_mutate", "mixed_partial_refusal", "mid_chain_fault_pair")
QWEN_MODEL = "Qwen/Qwen2.5-Coder-3B-Instruct"
_REDACTED = re.compile(r"\[[\u4e00-\u9fff]+\]")


def _wire(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _mentioned(value: object, text: str) -> bool:
    return bool(value) and re.search(rf"(?<![\w-]){re.escape(str(value))}(?![\w-])", text, re.I) is not None


def _fields(value: JSONValue, field: str = "") -> Iterator[tuple[str, Scalar]]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _fields(item, key)
    elif isinstance(value, list):
        for item in value:
            yield from _fields(item, field)
    else:
        yield field, value


def _identity(field: str, id_columns: frozenset[str]) -> bool:
    return field in id_columns or field in {"id", "ids", "pk", "reference"} or field.endswith(("_id", "_ids", "_ref"))


def _seed_workspace(loaded: LoadedEnvironment, seed: Path) -> Path | None:
    adjacent = seed.with_name("seed_workspace")
    return adjacent if adjacent.is_dir() else loaded.seed_workspace


def _seed_operands(loaded: LoadedEnvironment, seed: Path) -> frozenset[Scalar]:
    data = load_seed_rows(seed, loaded.primary_keys)
    return frozenset(cast(Scalar, row[k]) for table, records in data.items()
                     for row in records for k in loaded.primary_keys[table] if row[k] is not None)


class WitnessState(TypedDict):
    reset_observation: JSONValue
    ledger: tuple[LedgerEntry, ...]
    observations: tuple[ToolObservation, ...]
    db_changes: tuple[RowChange, ...]
    workspace_changes: tuple[WorkspaceChange, ...]
    one_hop_shortcut: bool


@dataclass(frozen=True, slots=True)
class _Trace:
    steps: dict[int, tuple[ScenarioCall, ToolObservation]]
    state: WitnessState
    passed: bool


def _bind_observation(old: JSONValue, new: JSONValue, identities: frozenset[str],
                      bind: dict[Scalar, Scalar], field: str = "") -> None:
    if isinstance(old, dict) and isinstance(new, dict):
        for key in old.keys() & new.keys():
            _bind_observation(old[key], new[key], identities, bind, key)
    elif isinstance(old, list) and isinstance(new, list):
        for before in old:
            if isinstance(before, dict):
                stable = {key: val for key, val in before.items() if val is not None and not isinstance(val, (dict, list))
                          and not _identity(key, identities)}
                matching = [row for row in new if isinstance(row, dict) and bp.matches(row, stable)]
                if len(matching) == 1:
                    _bind_observation(before, matching[0], identities, bind, field)
            elif len(old) == len(new) == 1 or before in new:
                _bind_observation(before, new[0] if len(new) == 1 else before, identities, bind, field)
    elif (isinstance(old, (str, int)) and isinstance(new, type(old)) and not isinstance(new, (dict, list))
          and _identity(field, identities)):
        bind[old] = new


def _replayed(loaded: LoadedEnvironment, seed: Path, start: JSONObject | None, calls: Sequence[ScenarioCall],
              indices: Sequence[int], goal: Goal, *, reference: Mapping[int, ToolObservation],
              seed_ids: frozenset[Scalar], identities: frozenset[str], bootstrap: bool = False) -> _Trace:
    seed_ws = _seed_workspace(loaded, seed)
    produced = {value for obs in reference.values() for field, value in _fields(obs["data"]) if _identity(field, identities)}
    bound: dict[Scalar, Scalar] = {}
    steps: dict[int, tuple[ScenarioCall, ToolObservation]] = {}
    with TemporaryDirectory(prefix="foundry-v3-replay-") as temp:
        db = Path(temp) / "work.db"
        workspace = episode_workspace(db) if seed_ws is not None else None
        with closing(FaultProxy(ValidatedEnvironment(loaded.env_factory(db, seed_override=seed)),
                                write_tools=loaded.write_tools)) as env:
            reset = env.reset(start)
            observed: list[JSONValue] = [reset]
            for index in indices:
                call = calls[index]
                public = {value for item in observed for _, value in _fields(item)}
                public_text = _wire(observed)

                def rebind(value: JSONValue, key: str = "", *, public: set[Scalar] = public,
                           public_text: str = public_text) -> JSONValue:
                    if isinstance(value, dict):
                        return {name: rebind(item, name) for name, item in value.items()}
                    if isinstance(value, list):
                        return [rebind(item, key) for item in value]
                    if value in seed_ids and (isinstance(value, str) or _identity(key, identities)):
                        if value not in public and not (isinstance(value, str) and _mentioned(value, public_text)):
                            raise ValueError("unobserved seeded operand")
                        return value
                    if value in bound:
                        return bound[value]
                    if value in public:
                        return value
                    if value in produced:
                        raise ValueError("missing producer")
                    if bootstrap and _identity(key, identities):
                        matches = {item for obs in observed for name, item in _fields(obs)
                                   if name == key and isinstance(item, (str, int)) and item not in seed_ids}
                        if len(matches) == 1:
                            return next(iter(matches))
                        if matches:
                            raise ValueError("ambiguous producer")
                    return value

                try:
                    args = cast(JSONObject, rebind(call["arguments"]))
                except ValueError:
                    continue
                env.set_turn_context(len(steps) + 1)
                result = env.invoke(call["tool_name"], args)
                steps[index] = (ScenarioCall(tool_name=call["tool_name"], arguments=args), result)
                observed.append(cast(JSONObject, result))
                if index in reference:
                    _bind_observation(reference[index]["data"], result["data"], identities, bound)
            ledger = env.ledger
            passed = len(steps) == len(indices) and goal(env, ledger, seed, db, seed_ws, workspace)
        state = WitnessState(reset_observation=reset, ledger=ledger, observations=tuple(o for _, o in steps.values()),
                             db_changes=diff_sqlite(seed, db, loaded.primary_keys),
                             workspace_changes=diff_workspace(seed_ws, workspace) if seed_ws and workspace else (),
                             one_hop_shortcut=False)
    return _Trace(steps, state, passed)


def prune_witness(loaded: LoadedEnvironment, calls: Sequence[ScenarioCall], *, seed_override: Path | None = None,
                  reset_start: JSONObject | None = None, check_goal: Goal,
                  protected_read_predicate: Callable[[ScenarioCall], bool] | None = None,
                  ) -> tuple[list[ScenarioCall], WitnessState]:
    """Replay and minimize a public trace. Raw steps may include captured observations."""
    seed = seed_override if seed_override is not None else loaded.seed_db
    seed_ids = _seed_operands(loaded, seed)
    id_columns = frozenset(field for fields in loaded.primary_keys.values() for field in fields)
    original = list(range(len(calls)))
    captured = {i: cast(ToolObservation, obs) for i, call in enumerate(calls)
                if isinstance(obs := cast(Mapping[str, object], call).get("observation"), dict)}

    def replay(indices: Sequence[int], reference: Mapping[int, ToolObservation], *, bootstrap: bool = False) -> _Trace:
        return _replayed(loaded, seed, reset_start, calls, indices, check_goal, reference=reference,
                         seed_ids=seed_ids, identities=id_columns, bootstrap=bootstrap)

    protected = {i for i, call in enumerate(calls) if protected_read_predicate and
                 call["tool_name"] not in loaded.write_tools and protected_read_predicate(call)}
    first = replay(original, captured, bootstrap=not captured)
    if not protected <= first.steps.keys():
        raise ValueError("a decisive read has no public replay")
    canonical = [(i, c, o) for i, (c, o) in first.steps.items()]
    calls = [c for _, c, _ in canonical]
    reference = {i: o for i, (_, _, o) in enumerate(canonical)}
    protected = {i for i, (origin, _, _) in enumerate(canonical) if origin in protected}
    indices = list(reference)
    final = replay(indices, reference)
    if not final.passed:
        indices = [i for i in indices if reference[i]["ok"] or i in protected
                   or calls[i]["tool_name"] not in loaded.write_tools]
        final = replay(indices, reference)
    if not final.passed:
        indices = [i for i in indices if reference[i]["ok"] or i in protected]
        final = replay(indices, reference)
    if not final.passed:
        raise ValueError("raw trace does not contain a publicly replayable goal")

    changed = True
    protected_facts = {i: _wire([calls[i], reference[i]]) for i in protected}
    while changed:
        changed = False
        for index in reversed(indices):
            if index in protected_facts and not any(
                    i != index and protected_facts.get(i) == protected_facts[index] for i in indices):
                continue
            kept = [i for i in indices if i != index]
            result = replay(kept, reference)
            if result.passed:
                indices, final, changed = kept, result, True
    final.state["one_hop_shortcut"] = replay([], reference).passed or any(
        replay([i], reference).passed for i in reference)
    return [call for call, _ in final.steps.values()], final.state


@dataclass(frozen=True, slots=True)
class Document:
    path: str
    title: str
    text: str

    @property
    def query(self) -> str:
        return PurePosixPath(self.path).stem

    def labels(self) -> set[str]:
        return {self.query, PurePosixPath(self.path).name, self.title, self.path}


def _documents(root: Path | None) -> tuple[Document, ...]:
    if root is None:
        return ()
    output = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        heading = next((line.strip("# ") for line in text.splitlines() if line.startswith("# ")), path.stem)
        if path.suffix.lower() == ".json":
            try:
                obj = json.loads(text)
                if isinstance(obj, dict):
                    heading = next((obj[k] for k in ("title", "subject", "name") if isinstance(obj.get(k), str)), heading)
            except ValueError:
                pass
        output.append(Document(path.relative_to(root).as_posix(), heading, text))
    return tuple(output)


def natural_attribute_uniqueness_ok(instruction: str, target_pk_map: Mapping[str, JSONObject], seed_db: Path,
                                    primary_keys: Mapping[str, tuple[str, ...]], spec_pack: SpecPack,
                                    seed_workspace: Path | None = None) -> bool:
    ids = seed_id_values(seed_db, primary_keys)
    documents = _documents(seed_workspace)
    entities = {e.table: e for e in spec_pack.entities}
    with closing(open_readonly_sqlite(seed_db)) as conn:
        for table, keys in target_pk_map.items():
            if keys.keys() != set(primary_keys.get(table, ())) or table not in entities:
                return False
            if any(isinstance(value, str) and value in ids and _mentioned(value, instruction) for value in keys.values()):
                return False
            target = bp.rows(conn, table, keys).fetchone()
            if target is None:
                return False
            shared = [key for key in entities[table].natural_keys if target[key] is not None and
                      _mentioned(target[key], instruction)]
            all_rows = [dict(raw_row) for raw_row in bp.rows(conn, table, {}) if not bp.matches(dict(raw_row), keys)]
            others = [row for row in all_rows if any(row[k] == target[k] for k in shared)] if shared else all_rows
            if not others:
                continue
            distinguishing = [value for key in target.keys() if key not in keys
                              and isinstance(value := target[key], (str, int)) and str(value) not in ids
                              and all(row[key] != value for row in others)]
            if any(_mentioned(value, instruction) for value in distinguishing):
                continue
            if any(any(_mentioned(name, instruction)
                       and sum(name.casefold() in {v.casefold() for v in other.labels()} for other in documents) == 1
                       for name in doc.labels())
                   and any(_mentioned(value, doc.text) for value in distinguishing) for doc in documents):
                continue
            return False
    return True


def _required(tool: ToolContract) -> tuple[str, ...]:
    return tuple(cast(list[str], tool.input_schema.get("required", [])))


def _properties(tool: ToolContract) -> dict[str, JSONObject]:
    return cast(dict[str, JSONObject], tool.input_schema.get("properties", {}))


def _output_fields(tool: ToolContract) -> frozenset[str]:
    return frozenset(key for node in bp.objects(tool.output_schema)
                     if isinstance(props := node.get("properties"), dict) for key in props)


def _unique(items: Iterable[JSONObject]) -> list[JSONObject]:
    return list({_wire(item): item for item in items}.values())


@dataclass(frozen=True, slots=True)
class Record:
    table: str
    key: JSONObject
    data: JSONObject


@dataclass(frozen=True, slots=True)
class Catalog:
    records: dict[str, list[Record]]
    foreign_keys: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...]
    id_columns: frozenset[str]
    seed_ids: frozenset[Scalar]
    natural_keys: dict[str, tuple[str, ...]]
    documents: tuple[Document, ...]
    tool_map: dict[str, ToolContract]
    graph: JSONObject


def _catalog(loaded: LoadedEnvironment) -> Catalog:
    raw = load_seed_rows(loaded.seed_db, loaded.primary_keys)
    records = {table: [Record(table, {k: row[k] for k in loaded.primary_keys[table]}, row) for row in values]
               for table, values in raw.items()}
    foreign = []
    with closing(open_readonly_sqlite(loaded.seed_db)) as db:
        for table in records:
            links = db.execute('SELECT id, seq, "table", "from", "to" FROM pragma_foreign_key_list(?) ORDER BY id, seq', (table,))
            for _, group in groupby(links, key=lambda r: r["id"]):
                entries = list(group)
                parent = entries[0]["table"]
                if parent in records:
                    columns = tuple((r["from"], r["to"] or loaded.primary_keys[parent][r["seq"]]) for r in entries)
                    foreign.append((table, parent, columns))
    identities = frozenset(k for fields in loaded.primary_keys.values() for k in fields) | frozenset(
        k for _, _, links in foreign for pair in links for k in pair)
    report_file = loaded.bundle_dir / "env_gen_report.json"
    report = json.loads(report_file.read_text(encoding="utf-8")) if report_file.is_file() else {}
    return Catalog(records, tuple(foreign), identities, _seed_operands(loaded, loaded.seed_db),
                   {e.table: e.natural_keys for e in loaded.spec_pack.entities}, _documents(loaded.seed_workspace),
                   {t.name: t for t in loaded.spec_pack.tools}, report.get("discovery_graph", {}))


def _graph_reads(catalog: Catalog) -> list[JSONObject]:
    return cast(list[JSONObject], catalog.graph.get("reads", []))


def _public_values(record: Record, catalog: Catalog) -> list[str]:
    return [v for k in catalog.natural_keys[record.table] if isinstance(v := record.data.get(k), str)
            and v.strip() and not any(isinstance(pk, str) and _mentioned(pk, v) for pk in catalog.seed_ids)]


def _document_roles(catalog: Catalog) -> tuple[ToolContract | None, ToolContract | None, str]:
    for lookup in catalog.tool_map.values():
        args = _required(lookup)
        if lookup.is_write or len(args) != 1:
            continue
        field = args[0]
        for doc in catalog.documents:
            related = [e for e in _graph_reads(catalog) if (field, doc.path) in set(_fields(e.get("data")))
                       or (field, doc.path) in set(_fields(e.get("arguments")))]
            listing = next((catalog.tool_map[str(e["tool"])] for e in related if e.get("tool") in catalog.tool_map
                            and e.get("tool") != lookup.name and (field, doc.path) in set(_fields(e.get("data")))), None)
            if listing and any(e.get("tool") == lookup.name for e in related):
                return listing, lookup, field
    return None, None, ""


def _publicly_reachable(loaded: LoadedEnvironment, catalog: Catalog) -> dict[str, Any]:
    """Run a breadth-first fixed point, admitting arguments from the preceding frontier."""
    roots: list[JSONObject] = []
    for records in catalog.records.values():
        for record in records:
            attrs = {k: record.data[k] for k in catalog.natural_keys[record.table] if record.data[k] is not None
                     and record.data[k] not in catalog.seed_ids}
            roots.append(attrs)
            for value in _public_values(record, catalog):
                roots.append({"query": value})
    roots.extend({"query": doc.query} for doc in catalog.documents
                 if not any(isinstance(v, str) and _mentioned(v, doc.query) for v in catalog.seed_ids))
    reads = [t for t in catalog.tool_map.values() if not t.is_write]
    facts = _unique([{}, *roots])
    seen: set[tuple[str, str]] = set()
    successes: Counter[str] = Counter()
    writer_depth: dict[str, int] = {}
    words = {doc.path for doc in catalog.documents}
    _, _, path_key = _document_roles(catalog)
    with TemporaryDirectory(prefix="foundry-v3-bfs-") as tmp, closing(
            ValidatedEnvironment(loaded.env_factory(Path(tmp) / "walk.db"))) as env:
        reset = env.reset()
        facts += list(_facts(reset, {}))
        exposed: set[Scalar] = set()
        for depth in range(1, len(reads) + 2):
            frontier: list[JSONObject] = []
            for tool in reads:
                required = set(_required(tool))
                fields = _properties(tool)
                keys = required | ({"query"} if "query" in fields else set())
                templates = [required] if required == keys else [required, keys]
                args = _unique({k: f[k] for k in selected} for selected in templates for f in facts if selected <= f.keys())
                for candidate in args:
                    sig = (tool.name, _wire(candidate))
                    if sig in seen or any(value in catalog.seed_ids and value not in exposed
                                          for _, value in _fields(candidate)):
                        continue
                    seen.add(sig)
                    obs = env.invoke(tool.name, candidate)
                    if obs["ok"]:
                        successes[tool.name] += 1
                        frontier.extend(_facts(obs["data"], candidate))
                        for field, observed_value in _fields(obs["data"]):
                            if field in catalog.id_columns:
                                frontier.append({field: observed_value})
            if not frontier:
                break
            facts = _unique([*facts, *frontier])
            exposed.update(value for f in frontier for _, value in _fields(f))
            for tool in (t for t in catalog.tool_map.values() if t.is_write and t.name not in writer_depth):
                required_ids = catalog.id_columns.intersection(_required(tool))
                for fact in facts:
                    if not required_ids <= fact.keys() or not all(fact[key] in exposed for key in required_ids):
                        continue
                    if tool.mutates_workspace_paths:
                        path = fact.get(path_key)
                        if not isinstance(path, str) or path not in words or not any(
                                PurePosixPath(path).is_relative_to(p) for p in tool.mutates_workspace_paths):
                            continue
                    writer_depth[tool.name] = depth
                    break
    return {"read_attempts": len(seen), "successful_reads_by_tool": dict(sorted(successes.items())),
            "public_write_depth": dict(sorted(writer_depth.items())), "public_write_tool_count": len(writer_depth),
            "unreachable_write_tools": sorted(loaded.write_tools - writer_depth.keys()), "seed_ids_in_starting_clues": 0}


def compare_public_closure(legacy_bundle_dir: Path, v3_bundle_dir: Path) -> dict[str, Any]:
    def measure(path: Path) -> dict[str, Any]:
        loaded = load_generated_env(path)
        catalog = _catalog(loaded)
        duplicates = {}
        for table, keys in catalog.natural_keys.items():
            for field in keys:
                groups = Counter(str(row.data[field]) for row in catalog.records[table] if row.data[field] is not None)
                if groups := Counter({k: count for k, count in groups.items() if count > 1}):
                    duplicates[f"{table}.{field}"] = dict(sorted(groups.items()))
        writes, tools = len(loaded.write_tools), len(catalog.tool_map)
        bfs = _publicly_reachable(loaded, catalog)
        return {"domain_id": loaded.spec_pack.domain_id, "tool_count": tools, "read_tool_count": tools - writes,
                "write_tool_count": writes, "table_count": len(catalog.records),
                "seed_rows_by_table": {table: len(rows) for table, rows in catalog.records.items()},
                "seed_row_count": sum(map(len, catalog.records.values())), "workspace_doc_count": len(catalog.documents),
                "workspace_write_tools": sorted(t.name for t in catalog.tool_map.values() if t.mutates_workspace_paths),
                "foreign_key_count": len(catalog.foreign_keys),
                "natural_keys": {table: keys for table, keys in catalog.natural_keys.items() if keys},
                "natural_key_field_count": sum(map(len, catalog.natural_keys.values())),
                "distractor_group_count": sum(map(len, duplicates.values())), "distractor_groups": duplicates,
                "reported_discovery_read_count": len(_graph_reads(catalog)),
                "public_write_reachability": bfs["public_write_tool_count"] / writes if writes else 0.0,
                "strict_public_closure": bool(writes and bfs["public_write_tool_count"] == writes), **bfs}

    return {"legacy": measure(legacy_bundle_dir), "v3": measure(v3_bundle_dir)}


@dataclass(frozen=True, slots=True)
class CoverageCell:
    family: str
    archetype: Archetype
    subject: Record
    target: Record
    actions: tuple[str, ...]
    source: Document
    destination: Document
    workspace_rule: WorkspaceRule
    workspace_assertion: bp.WorkspaceMatch
    cluster: tuple[Record, ...]
    refused: Record | None = None
    refusal_policy: str | None = None
    fault_write: str | None = None
    downstream_write: str | None = None
    refusal_relations: tuple[Record, ...] = ()


def _children(catalog: Catalog, parent: Record) -> Iterator[Record]:
    for table, parent_table, links in catalog.foreign_keys:
        if parent.table == parent_table:
            yield from (r for r in catalog.records[table]
                        if all(r.data[source] == parent.data[target] for source, target in links))


def _clock(value: JSONValue) -> datetime | None:
    if isinstance(value, str) and "T" in value:
        try:
            parsed = datetime.fromisoformat(value)
            return parsed if parsed.tzinfo is not None else None
        except ValueError:
            return None
    return None


def _recent(record: Record) -> datetime | None:
    return next((date for v in record.data.values() if (date := _clock(v)) is not None), None)


def _direct_write(tool: ToolContract, record: Record, catalog: Catalog) -> bool:
    return (record.table in tool.mutates_tables and bool(record.key)
            and set(record.key) == set(_required(tool)) & catalog.id_columns)


def _policy_relations(bundle: LoadedEnvironment, catalog: Catalog, tool: ToolContract, record: Record) -> tuple[Record, ...]:
    text = " ".join(p.rule_text for p in bundle.spec_pack.policies if p.policy_id in tool.policy_ids)
    return tuple(child for child in _children(catalog, record)
                 if any(_mentioned(term, text) for label in (child.table, child.table.removesuffix("s"))
                        for term in (label, label.replace("_", " "))))


def _lookup_readers(catalog: Catalog, record: Record) -> list[ToolContract]:
    return [t for t in catalog.tool_map.values() if not t.is_write and not set(_required(t)) & catalog.id_columns
            and record.key.keys() <= _output_fields(t) and (not _required(t) or len(_required(t)) == 1)]


def _coverage_cells(loaded: LoadedEnvironment, catalog: Catalog) -> list[CoverageCell]:
    if not all(_document_roles(catalog)[:2]):
        return []
    tools = tuple(t for t in catalog.tool_map.values() if t.is_write)
    workspace_writers = tuple(t for t in tools if t.mutates_workspace_paths)
    declarations = cast(dict[str, JSONObject], catalog.graph.get("writes", {}))
    boundaries = {p.policy_id for p in loaded.spec_pack.policies if p.boundary_expression is not None}
    reset_clock = _clock(loaded.spec_pack.clock_utc)
    cells: dict[Archetype, list[CoverageCell]] = {k: [] for k in ARCHETYPES}

    def add(kind: Archetype, subject: Record, target: Record, source: Document, dest: Document,
            actions: tuple[ToolContract, ...], cluster: tuple[Record, ...], *, refused: Record | None = None,
            fault: ToolContract | None = None, downstream: ToolContract | None = None) -> None:
        signature = _wire([kind, subject.key, target.key, source.path, dest.path,
                           [t.name for t in actions], refused.key if refused else None])
        family = "v3-" + hashlib.sha256(signature.encode()).hexdigest()[:14]
        text = "Matched and reviewed." if fault else f"Reviewed for the current service request: {dest.title}."
        cells[kind].append(CoverageCell(
            family, kind, subject, target, tuple(t.name for t in actions), source, dest,
            WorkspaceRule(dest.path, frozenset({"update"})), bp.WorkspaceMatch(dest.path, exact=text),
            cluster, refused, actions[0].policy_ids[0] if refused else None, fault.name if fault else None,
            downstream.name if downstream else None))

    for records in catalog.records.values():
        for subject in records:
            public = _public_values(subject, catalog)
            if not public or not _lookup_readers(catalog, subject):
                continue
            siblings = tuple(row for row in records if row != subject and set(_public_values(row, catalog)) & set(public))
            distinct = [v for v in public if all(v not in _public_values(row, catalog) for row in siblings)]
            documents = [doc for doc in catalog.documents if any(_mentioned(v, doc.text) for v in distinct)]
            if len(documents) < 2:
                continue
            related = list(_children(catalog, subject))
            if not related:
                continue
            for ws_tool in workspace_writers:
                destinations = [doc for doc in documents if any(PurePosixPath(doc.path).is_relative_to(prefix)
                                                                 for prefix in ws_tool.mutates_workspace_paths)]
                sources = [doc for doc in documents if doc not in destinations]
                if not destinations or not sources:
                    continue
                for source in sources[:4]:
                    # Pair the source with the closest linked document by shared public words.
                    words = set(re.findall(r"[\w-]{3,}", source.text.casefold()))
                    ordered = sorted(destinations, key=lambda d: -len(words & set(re.findall(r"[\w-]{3,}", d.text.casefold()))))
                    if siblings:
                        for tool in tools:
                            if _direct_write(tool, subject, catalog) and not tool.mutates_workspace_paths:
                                for dest in ordered:
                                    add(ARCHETYPES[0], subject, subject, source, dest, (tool, ws_tool), siblings)
                source, dest = sources[0], destinations[0]
                timed = sorted(((date, r) for r in related if (date := _recent(r)) is not None),
                               key=lambda entry: entry[0], reverse=True)
                ready = [r for date, r in timed if reset_clock is not None and date <= reset_clock]
                for tool in tools:
                    possible = [r for r in ready if _direct_write(tool, r, catalog)]
                    if not possible or tool.name not in declarations:
                        continue
                    for target in possible[:3]:
                        peer_rows = [r for _, r in timed if r.table == target.table and r != target and _recent(r) != _recent(target)]
                        if len(tool.policy_ids) == 1 and boundaries.intersection(tool.policy_ids):
                            state_fields = {key for key, prop in cast(dict[str, JSONObject],
                                            tool.output_schema.get("properties", {})).items() if "const" in prop and key in target.data}
                            peers = [r for r in peer_rows if state_fields and any(r.data[k] != target.data[k] for k in state_fields)]
                            if peers:
                                refused = min(peers, key=lambda r: len(_policy_relations(loaded, catalog, tool, r)))
                                add(ARCHETYPES[1], subject, target, source, dest, (tool, ws_tool),
                                    tuple(peer_rows), refused=refused)
                                cells[ARCHETYPES[1]][-1] = replace(cells[ARCHETYPES[1]][-1],
                                    refusal_relations=_policy_relations(loaded, catalog, tool, refused))
                        new_fields = (_output_fields(tool) & catalog.id_columns) - set(_required(tool))
                        for follow in tools:
                            keys = set(_required(follow))
                            if (follow != tool and keys & new_fields and keys & catalog.id_columns <= new_fields | target.data.keys()
                                    and set(tool.mutates_tables) & set(follow.mutates_tables)
                                    and follow.name in declarations):
                                add(ARCHETYPES[2], subject, target, source, dest, (tool, follow, ws_tool),
                                    tuple(peer_rows), fault=tool, downstream=follow)
    # Coverage across subjects precedes further variants within the same cluster.
    ranked = {}
    for kind, pool in cells.items():
        seen: Counter[str] = Counter()
        entries = []
        for cell in pool:
            subject_key = _wire(cell.subject.key)
            entries.append((seen[subject_key], cell))
            seen[subject_key] += 1
        ranked[kind] = [c for _, c in sorted(entries, key=lambda item: item[0])]
    return [ranked[kind][idx] for idx in range(max(map(len, ranked.values()), default=0))
            for kind in ARCHETYPES if idx < len(ranked[kind])]


@dataclass(frozen=True, slots=True)
class BackwardPrior:
    listing: ToolContract
    document: ToolContract
    path_field: str
    natural_lookup: ToolContract
    traversal: ToolContract | None
    readback: ToolContract | None
    clue: str
    public_doc_paths: tuple[str, ...] = ()


def _backward_prior(catalog: Catalog, cell: CoverageCell) -> BackwardPrior:
    listing, document, path_field = _document_roles(catalog)
    if listing is None or document is None:
        raise ValueError("no proven workspace entry path")
    candidates = _lookup_readers(catalog, cell.subject)
    public = [v for v in _public_values(cell.subject, catalog) if _mentioned(v, cell.source.text)]
    if not candidates or not public:
        raise ValueError("no natural starting evidence")
    lookup = candidates[0]
    reads = [t for t in catalog.tool_map.values() if not t.is_write and t.name in {e.get("tool") for e in _graph_reads(catalog)}]
    traversal = next((t for t in reads if set(_required(t)) == cell.subject.key.keys()
                      and cell.target.key.keys() <= _output_fields(t)), None)
    if cell.target != cell.subject and traversal is None:
        raise ValueError("no public relationship traversal")
    readback = None
    if cell.fault_write and cell.downstream_write:
        needed = set(_required(catalog.tool_map[cell.downstream_write])) & catalog.id_columns
        readback = next((t for t in reads if set(_required(t)) <= cell.target.key.keys()
                         and needed <= _output_fields(t)), None)
        if readback is None:
            raise ValueError("no public readback for the downstream operand")
    paths = (cell.source.path, cell.destination.path) if cell.fault_write else ()
    if any(isinstance(pk, str) and _mentioned(pk, path) for pk in catalog.seed_ids for path in paths):
        raise ValueError("workspace path exposes a seeded identifier")
    return BackwardPrior(listing, document, path_field, lookup, traversal, readback, public[0], paths)


def _projection(tool: ToolContract, record: Record, *, include_dates: bool = True) -> JSONObject:
    fields = _output_fields(tool)
    attrs = {k: v for k, v in record.data.items() if k in fields and k not in record.key and
             (include_dates and _clock(v) is not None or isinstance(v, str) and len(v) <= 32)}
    return record.key | attrs


def _natural_row(record: Record, catalog: Catalog) -> JSONObject:
    return {k: v for k, v in record.data.items() if k not in catalog.id_columns and not isinstance(v, (dict, list))
            and v not in catalog.seed_ids and not any(isinstance(pk, str) and isinstance(v, str)
                                                       and _mentioned(pk, v) for pk in catalog.seed_ids)}


def _fresh_literal(field: str, props: JSONObject, cell: CoverageCell) -> JSONValue:
    if isinstance(choices := props.get("enum"), list) and choices:
        return choices[0]
    if "const" in props:
        return props["const"]
    if props.get("type") == "integer":
        return cast(int, props.get("minimum", 1))
    if field.endswith(("_key", "_code", "_ref")):
        return "case-review-" + str(int(cell.family[-6:], 16))
    return cell.workspace_assertion.contains[0]


def _write_literals(cell: CoverageCell, catalog: Catalog, prior: BackwardPrior,
                    planned: Mapping[str, JSONObject]) -> dict[str, JSONObject]:
    literals: dict[str, JSONObject] = {}
    for name in cell.actions:
        tool = catalog.tool_map[name]
        fields = _properties(tool)
        strings = [key for key in _required(tool) if key not in catalog.id_columns
                   and (key != prior.path_field or not tool.mutates_workspace_paths)]
        literals[name] = {}
        for key in strings:
            proposed = planned.get(name, {}).get(key)
            if _requires_literal(tool, key, catalog):
                if cell.archetype == ARCHETYPES[0] and (not isinstance(proposed, str) or not proposed.strip()):
                    proposed = cell.workspace_assertion.contains[0]
                if (not isinstance(proposed, str) or not proposed.strip() or len(proposed) > 120
                        or any(isinstance(pk, str) and _mentioned(pk, proposed) for pk in catalog.seed_ids)):
                    raise ValueError(f"planner omitted or invalidated required public text {key}")
                literals[name][key] = proposed
            else:
                literals[name][key] = _fresh_literal(key, fields[key], cell)
    return literals


def _requires_literal(tool: ToolContract, key: str, catalog: Catalog) -> bool:
    prop = _properties(tool)[key]
    return (key not in catalog.id_columns and not tool.mutates_workspace_paths
            and prop.get("type") == "string" and not {"enum", "const"} & prop.keys()
            and not key.endswith(("_key", "_code", "_ref")))


def _planning_literals(bundle: LoadedEnvironment, catalog: Catalog, cell: CoverageCell, proposer: CodeGenBackend,
                       usage: SynthesisUsage) -> dict[str, JSONObject]:
    tools = [catalog.tool_map[name] for name in cell.actions]
    fields = {t.name: [k for k in _required(t) if _requires_literal(t, k, catalog)] for t in tools}
    if not any(fields.values()):
        return {}
    raw = complete_packet(proposer, usage.proposal,
        "Choose one realistic human-supplied string of at most 60 characters for every field in required_text. Match its meaning. "
        "For a company or service provider field supply a plausible short company or provider name. For a rationale supply "
        "a short business reason. For a note supply a short sentence. Use distinct substantive text for different fields. "
        'Return JSON with "literals" mapping the exact operation names to objects with all their required_text keys.',
        {"actions": [{"name": t.name, "description": t.description, "required_text": fields[t.name]} for t in tools if fields[t.name]],
         "task_type": cell.archetype, "natural_hints": _natural_row(cell.subject, catalog),
         "source_title": cell.source.title, "clock": bundle.spec_pack.clock_utc}, remaining=1_000_000, maximum=270)
    proposed = raw.get("literals", {})
    return {k: v for k, v in proposed.items() if isinstance(v, dict)} if isinstance(proposed, dict) else {}


@dataclass(frozen=True, slots=True)
class Exploration:
    calls: list[ScenarioCall]
    facts: tuple[JSONObject, ...]
    recovery_before: bp.Reads
    recovery_after: bp.Reads
    fault_changes: tuple[RowChange, ...]
    refusal_code: str | None


def _explore(bundle: LoadedEnvironment, catalog: Catalog, cell: CoverageCell, prior: BackwardPrior,
             literals: Mapping[str, JSONObject]) -> Exploration:
    calls: list[ScenarioCall] = []
    facts: list[JSONObject] = []
    before: bp.Reads = []
    after: bp.Reads = []
    fault_changes: tuple[RowChange, ...] = ()
    seed = bundle.seed_db
    seed_ids = catalog.seed_ids
    with TemporaryDirectory(prefix="foundry-v3-explore-") as tmp:
        path = Path(tmp) / "explore.db"
        with closing(ValidatedEnvironment(bundle.env_factory(path))) as env:
            visible: list[JSONValue] = [env.reset()]

            def interact(tool: ToolContract, args: JSONObject) -> tuple[ScenarioCall, ToolObservation]:
                if len(calls) >= 15:
                    raise ValueError("forward exploration exceeded 15 calls")
                public = _wire(visible)
                if any(v in seed_ids and not _mentioned(v, public) for field, v in _fields(args)
                       if isinstance(v, str) or _identity(field, catalog.id_columns)):
                    raise ValueError(f"{tool.name}: arguments are missing public grounding")
                result = env.invoke(tool.name, args)
                raw: dict[str, Any] = {"tool_name": tool.name, "arguments": args, "observation": result}
                calls.append(cast(ScenarioCall, raw))
                visible.append(cast(JSONObject, result))
                if not result["ok"]:
                    error = result["error"]
                    raise ValueError(f"{tool.name}: {error['code'] if error else 'failed'}")
                return ScenarioCall(tool_name=tool.name, arguments=args), result

            def read_document(doc: Document) -> None:
                if doc.path not in prior.public_doc_paths:
                    props = _properties(prior.listing)
                    args: JSONObject = {"query": doc.query} if "query" in props else {}
                    parent = PurePosixPath(doc.path).parent.as_posix()
                    for field, schema in props.items():
                        enum = schema.get("enum", [])
                        if isinstance(enum, list) and parent in enum:
                            args[field] = parent
                    _, listed = interact(prior.listing, args)
                    if (prior.path_field, doc.path) not in set(_fields(listed["data"])):
                        raise ValueError("document not publicly listable")
                _, opened = interact(prior.document, {prior.path_field: doc.path})
                found = next(({k: v for k, v in item.items() if v in (doc.path, doc.text)}
                              for item in bp.objects(opened["data"]) if doc.text in item.values()), None)
                if not found:
                    raise ValueError("document reader does not expose full evidence")
                facts.append({prior.document.name: cast(JSONObject, found)})

            read_document(cell.source)
            if cell.archetype == ARCHETYPES[0]:
                read_document(cell.destination)
            query = _required(prior.natural_lookup)
            _, lookup = interact(prior.natural_lookup, {query[0]: prior.clue} if query else {})
            if not bp.contains(lookup["data"], cell.subject.key):
                raise ValueError("natural lookup missed predeclared identity")
            subject_fact = _projection(prior.natural_lookup, cell.subject)
            if not bp.contains(lookup["data"], subject_fact):
                subject_fact = cell.subject.key
            facts.append({prior.natural_lookup.name: subject_fact})
            if prior.traversal is not None:
                args = {k: cell.subject.key[k] for k in _required(prior.traversal)}
                needed = [record for record in (cell.target, cell.refused) if record is not None]
                limit = _properties(prior.traversal).get("limit", {})
                if limit.get("type") == "integer":
                    size = min(cast(int, limit.get("maximum", 3)), max(cast(int, limit.get("minimum", 1)), 3))
                    _, relation = interact(prior.traversal, args | {"limit": size})
                    if not all(bp.contains(relation["data"], record.key) for record in needed):
                        _, relation = interact(prior.traversal, args)
                else:
                    _, relation = interact(prior.traversal, args)
                for record in (cell.target, cell.refused):
                    if record is None:
                        continue
                    expected = _projection(prior.traversal, record)
                    if not bp.contains(relation["data"], expected):
                        raise ValueError("related record was not publicly observed with its decisive fields")
                    variants: JSONObject = {prior.traversal.name: expected}
                    for alternative in catalog.tool_map.values():
                        if not alternative.is_write and expected.keys() <= _output_fields(alternative):
                            variants[alternative.name] = expected
                    facts.append(variants)
            for related in cell.refusal_relations:
                assert cell.refused is not None
                reader = next((t for t in catalog.tool_map.values() if not t.is_write
                               and set(_required(t)) == cell.refused.key.keys() and related.key.keys() <= _output_fields(t)), None)
                if reader is None:
                    raise ValueError("no decisive related-state read for refused record")
                _, obs = interact(reader, cell.refused.key)
                expected = _projection(reader, related)
                if not bp.contains(obs["data"], expected):
                    raise ValueError("refused record's related fact was not observed")
                facts.append({reader.name: expected})
            if prior.readback is not None:
                recover_args = {k: cell.target.key[k] for k in _required(prior.readback)}
                before.append(interact(prior.readback, recover_args))
            if cell.archetype != ARCHETYPES[0] and cell.destination.path not in prior.public_doc_paths:
                # The destination may be named by the caller or listed before writing.
                interact(prior.listing, {"query": cell.destination.query} if "query" in _properties(prior.listing) else {})

            operands = cell.subject.key | cell.target.key
            denial: tuple[ToolContract, JSONObject] | None = None
            for name in cell.actions:
                tool = catalog.tool_map[name]
                args = dict(literals[name])
                args.update({k: operands[k] for k in _required(tool) if k in operands})
                if tool.mutates_workspace_paths:
                    args[prior.path_field] = cell.destination.path
                    if cell.destination.path not in prior.public_doc_paths and (prior.path_field, cell.destination.path) not in {
                        pair for obs in visible for pair in _fields(obs)
                    }:
                        raise ValueError("workspace operand has no earlier public observation")
                _, result = interact(tool, args)
                if cell.refused is not None and name == cell.actions[0]:
                    denial = tool, args | cell.refused.key
                if name == cell.fault_write and prior.readback is not None:
                    fault_changes = diff_sqlite(seed, path, bundle.primary_keys)
                    after.append(interact(prior.readback, before[0][0]["arguments"]))
                operands.update({k: v for k, v in _fields(result["data"]) if k in catalog.id_columns and v is not None})

        refusal_code = None
        if denial is not None:
            refused_tool, refused_args = denial
            with closing(ValidatedEnvironment(bundle.env_factory(Path(tmp) / "negative.db"))) as env:
                env.reset()
                for call in calls:
                    if call["tool_name"] in bundle.write_tools:
                        break
                    env.invoke(call["tool_name"], call["arguments"])
                result = env.invoke(refused_tool.name, refused_args)
                if result["ok"] or not result["error"]:
                    raise ValueError("predeclared sibling did not independently refuse")
                refusal_code = result["error"]["code"]
    return Exploration(calls, tuple(facts), before, after, fault_changes, refusal_code)


def _goal(bundle: LoadedEnvironment, catalog: Catalog, cell: CoverageCell, prior: BackwardPrior,
          exploration: Exploration) -> Goal:
    declared = set().union(*(set(catalog.tool_map[name].mutates_tables) for name in cell.actions))
    allowed = (cell.target, cell.subject)
    path_expect = cell.workspace_assertion

    def check(env: Environment, ledger: tuple[LedgerEntry, ...], seed: Path, final: Path,
              seed_ws: Path | None, final_ws: Path | None) -> bool:
        writes = [entry for entry in ledger if entry.is_write]
        if ([e.tool_name for e in writes if e.commit_recorded] != list(cell.actions) or len(writes) != len(cell.actions)
                or not seed_ws or not final_ws):
            return False
        reads = [e for e in ledger if not e.is_write and e.returned_ok]
        required_docs = {cell.source.path, cell.destination.path} if cell.archetype == ARCHETYPES[0] else {cell.source.path}
        discovered: set[Scalar] = set(prior.public_doc_paths)
        for entry in ledger:
            if entry.tool_name == prior.listing.name and entry.returned_ok:
                discovered.update(v for k, v in _fields(entry.observation_data) if k == prior.path_field)
            if entry.tool_name == prior.document.name or entry.tool_name == cell.actions[-1]:
                if entry.arguments.get(prior.path_field) not in discovered:
                    return False
        observed_paths = {v for r in reads if r.tool_name == prior.document.name
                          for k, v in _fields(r.observation_data) if k == prior.path_field}
        if not required_docs <= observed_paths or not all(
                any(r.tool_name in group and isinstance(fact := group[r.tool_name], dict)
                    and bp.contains(r.observation_data, fact) for r in reads) for group in exploration.facts):
            return False
        if prior.readback is not None:
            target_turn = next(e.turn for e in writes if e.tool_name == cell.fault_write)
            follow = next(e for e in writes if e.tool_name == cell.downstream_write)
            readback_operands = {pair for pair in _fields(follow.arguments) if pair[0] in catalog.id_columns
                                 and pair[0] not in cell.target.key}
            if not any(r.tool_name == prior.readback.name and target_turn < r.turn < follow.turn
                       and readback_operands <= set(_fields(r.observation_data))
                       for r in reads):
                return False
        changes = diff_sqlite(seed, final, bundle.primary_keys)
        for change in changes:
            if change.table not in declared:
                return False
            if change.before is not None:
                if not any(r.table == change.table and bp.matches(change.before, r.key) for r in allowed):
                    return False
            elif change.after is not None and not any(
                    child == change.table and record.table == parent
                    and all(change.after[k] == record.data[v] for k, v in pairs)
                    for child, parent, pairs in catalog.foreign_keys for record in allowed):
                return False
        workspace_changes = diff_workspace(seed_ws, final_ws)
        return (any(c.table == cell.target.table for c in changes)
                and len(workspace_changes) == 1 and check_workspace_collateral(workspace_changes, (cell.workspace_rule,))[0]
                and all(text in (workspace_changes[0].after_text or "") for text in path_expect.contains))
    return check


def _record_time(record: Record) -> str | None:
    return next((str(v) for v in record.data.values() if _clock(v) is not None), None)


def _synthesize_instruction(bundle: LoadedEnvironment, catalog: Catalog, cell: CoverageCell, prior: BackwardPrior,
                            literals: Mapping[str, JSONObject], witness: Sequence[ScenarioCall],
                            proposer: CodeGenBackend, usage: SynthesisUsage) -> str:
    docs = list(prior.public_doc_paths) or [PurePosixPath(doc.path).name for doc in (cell.source, cell.destination)]
    target_times = [v for r in (cell.target, cell.refused) if r is not None and r != cell.subject
                    and (v := _record_time(r)) is not None]
    literal_values = list(dict.fromkeys(str(v) for fields in literals.values() for v in fields.values()))
    obligations = {
        ARCHETYPES[0]: "Confirm the identity shared by the two documents and make both requested updates for that matched record.",
        ARCHETYPES[1]: "Apply the same requested change independently to both dated records whenever policy allows. "
                       "Keep any ineligible record untouched, and replace the destination document's contents with only the exact provided line.",
        ARCHETYPES[2]: "State explicitly that the event has happened and its completion is confirmed by the person making the request. "
                       "Ask to register the event and record its completion for the one record selected by the exact timestamp.",
    }[cell.archetype]
    raw = complete_packet(proposer, usage.clarification,
        "Write one concise realistic operational request using the exact supplied workspace identifiers, dates and literal values. "
        "The source and destination identifiers identify workspace records. Say to consult the source to confirm identity. "
        "If dates are supplied state that the source is for identity and the request covers only the precise supplied timestamps. "
        "Do not infer any target, product, history, or business action from either filename. Do not add any product or item name "
        "for a dated record. Say to replace the destination file's contents with only the exact line provided. Keep separate literal values attached "
        "to the intended operations. Do not say what decision policy will require. Use human business language and make "
        "no references to tools, data tables, algorithms, steps for finding records, or JSON. "
        "Ask for the main record's reference and a brief confirmation. For a two-document identity update explicitly "
        "ask for the matched subject's own record reference. For a two-record review ask for the related subject's "
        "reference as the main reference, report both individual record references and each result, and cite policy only "
        "for a declined item. For a multi-step operation on one target, ask for the target reference rather than the related subject's. "
        'Return {"instruction": "..."} only.',
        {"kind": cell.archetype, "obligations": obligations, "files": docs, "subject_name": prior.clue,
         "dates_to_match_exactly": target_times, "literals_for_operations": literals,
         "related_evidence_to_consult": sorted({r.table.replace("_", " ") for r in cell.refusal_relations}),
         "operation_descriptions": [catalog.tool_map[call["tool_name"]].description for call in witness
                                    if call["tool_name"] in cell.actions]},
        remaining=1_000_000, maximum=480)
    instruction = raw.get("instruction")
    if not isinstance(instruction, str) or not prompt_is_clean(instruction):
        raise ValueError("instruction did not pass the neutral prose gate")
    if not all(v in instruction for v in (*docs, *target_times, *literal_values)):
        raise ValueError("instruction omitted an exact public operand")
    if leaked_internal_ids(instruction, bundle.seed_db, bundle.primary_keys):
        raise ValueError("instruction leaked a seeded identifier")
    for record in (cell.subject, cell.target, cell.refused):
        if record is not None and not natural_attribute_uniqueness_ok(
                instruction, {record.table: record.key}, bundle.seed_db, bundle.primary_keys,
                bundle.spec_pack, bundle.seed_workspace):
            raise ValueError("instruction contains an ambiguous natural clue")
    return instruction


def _compile_cell(bundle: LoadedEnvironment, catalog: Catalog, cell: CoverageCell, exploration: Exploration,
                  witness: list[ScenarioCall], snapshot: WitnessState, instruction: str) -> list[bp.TaskBlueprint]:
    creation_args = {(change.table, change.pk): entry.arguments
                     for entry, changes, _, _ in replay_writes(bundle, bundle.seed_db, None, snapshot["ledger"])
                     for change in changes if change.op == "insert"}
    rule, assertions = bp.obligations(bundle, snapshot["db_changes"], creation_args=creation_args)
    readers = set().union(*(g.keys() for g in exploration.facts))
    writes = dict(Counter(cell.actions))
    process = bp.ProcessSpec("normal_write", cell.actions, tuple(sorted(readers)), writes,
                             required_fact_groups=exploration.facts, allow_partial_order=True)
    output_record = cell.subject if cell.refused else cell.target
    output_id = str(next(iter(output_record.key.values())))
    outcomes: tuple[bp.OutcomeSpec, ...] = ()
    policies = tuple(sorted(set().union(*(set(catalog.tool_map[name].policy_ids) for name in cell.actions))))
    if cell.refused is not None:
        outcomes = (bp.OutcomeSpec("completed", str(next(iter(cell.target.key.values())))),
                    bp.OutcomeSpec("refused", str(next(iter(cell.refused.key.values()))), cell.refusal_policy))
        process = replace(process, forbidden_writes=tuple(sorted(bundle.write_tools - writes.keys())))
    output = bp.OutputSpec("completed", entity_id_literal=output_id, expected_outcomes=outcomes)
    domain = bundle.spec_pack.domain_id
    entities = tuple(dict.fromkeys(f"{domain}/{r.table}/{tuple(r.key.values())!r}" for r in
                                  (cell.subject, cell.target, cell.refused) if r is not None))
    pattern = tuple(("write:" if c["tool_name"] in bundle.write_tools else "read:") + c["tool_name"] for c in witness)
    complexity: Literal["L4"] = "L4"
    core = bp.TaskBlueprint(
        cell.family, cell.family, domain, "normal_l1_l2", complexity, "l4_composite", policies,
        bp.bundle_digest(bundle), bp.digest(bundle.seed_db), None, None,
        instruction, "operations request", (), rule, assertions, process, output, entities,
        tuple(sorted(readers | writes.keys())), pattern, (frozenset(writes), pattern, "l4_composite", complexity),
        allowed_workspace_writes=(cell.workspace_rule,), workspace_assertions=(cell.workspace_assertion,),
        policy_id=cell.refusal_policy)
    if not cell.fault_write:
        return [core]

    fault_args = next(c["arguments"] for c in witness if c["tool_name"] == cell.fault_write)
    recovery = bp.bind_fault_recovery(bundle, exploration.recovery_before, exploration.recovery_after,
                                      list(exploration.fault_changes), process, fault_args)
    if recovery is None:
        raise ValueError("fault target lacks entity-scoped pre- and post-state evidence")
    children = []
    modes: tuple[tuple[FaultMode, bp.MechanismTag], ...] = (
        ("post_commit_drop", "m1_post_commit_drop"), ("pre_commit_drop", "m1_pre_commit_drop"))
    for (mode, tag), spec in zip(modes, recovery, strict=True):
        spec = replace(spec, read_tools=tuple(sorted(set(spec.read_tools) | readers)), fault_write_tool=cell.fault_write,
                       absent_match_keys=recovery[1].absent_match_keys)
        rule_fault = FaultRule(cell.fault_write, 1, mode, bundle.timeout_code, bundle.timeout_message)
        children.append(replace(core, task_id=f"{cell.family}-{mode}", bucket=tag, mechanism_tag=tag,
                                process_spec=spec, fault_rules=(rule_fault,),
                                tool_subgraph=tuple(sorted(set(spec.read_tools) | writes.keys())),
                                signature_4d=(frozenset(writes), pattern, tag, complexity)))
    return children


def _audit_evidence(bundle: LoadedEnvironment, catalog: Catalog, cell: CoverageCell, task: bp.TaskBlueprint,
                    episode: EpisodeRecord, exploration: Exploration) -> GroundedRecipe:
    seed = bundle.seed_db
    seed_ws = _seed_workspace(bundle, seed)
    with TemporaryDirectory(prefix="foundry-v3-audit-") as tmp:
        final = Path(tmp) / "final.db"
        with closing(FaultProxy(ValidatedEnvironment(bundle.env_factory(final)), write_tools=bundle.write_tools,
                                rules=task.fault_rules)) as env:
            reset = env.reset(task.reset_start)
            for turn in episode.turns:
                for i, call in enumerate(turn.calls):
                    env.set_turn_context(turn.turn_index, i)
                    if env.invoke(call.tool_name, call.arguments) != call.observation:
                        raise ValueError("blind episode replay changed a public observation")
            ledger = env.ledger
        changes = diff_sqlite(seed, final, bundle.primary_keys)
        files = diff_workspace(seed_ws, episode_workspace(final)) if seed_ws is not None else ()

    anchors: dict[str, list[JSONObject]] = defaultdict(list)
    for record in (cell.subject, cell.target, cell.refused):
        if record is not None:
            anchors[record.table].append(record.key)
    obs_trace = [
        {"tool": entry.tool_name, "arguments": entry.arguments, "data": entry.observation_data,
         "turn": entry.turn, "error": entry.returned_error_code, "write_committed": entry.commit_recorded}
        for entry in ledger
    ]
    if _REDACTED.search(_wire(obs_trace)):
        raise ValueError("gateway redaction in blind episode")
    parsed, _ = parse_neutral_output(
        episode.final_text,
        allow_extended=bool(task.output_spec.expected_outcomes or task.workspace_assertions or task.output_spec.checks_summary),
    )
    packet: dict[str, object] = {
        "instruction": task.instruction, "reset_observation": reset, "policy_doc": bundle.spec_pack.policy_text(),
        "write_contracts": [asdict(catalog.tool_map[name]) for name in cell.actions],
        "seed_db_rows": relevant_seed_rows(seed, bundle.primary_keys, anchors),
        "teacher_trace": obs_trace, "observed_output": parsed,
        "db_diff": [asdict(change) | {"changed_columns": sorted(change.changed_columns)} for change in changes],
        "workspace_diff": [asdict(change) for change in files],
    }
    if exploration.refusal_code:
        packet["isolated_negative_probe"] = {"error_code": exploration.refusal_code, "write_committed": False}
    refusal_tables = frozenset({cell.refused.table, *(r.table for r in cell.refusal_relations)}) if cell.refused else frozenset()
    return GroundedRecipe(task, packet, refusal_tables)


@dataclass(frozen=True, slots=True)
class Qualified:
    cell: CoverageCell
    blueprints: tuple[bp.TaskBlueprint, ...]
    episodes: tuple[EpisodeRecord, ...]
    witness: tuple[ScenarioCall, ...]
    raw_calls: int
    mutations: int
    audit_reasons: tuple[str, ...]
    replay: WitnessState


@dataclass(frozen=True, slots=True)
class CandidateResult:
    family: str
    archetype: Archetype
    stage: str
    reason: str
    usage: SynthesisUsage
    qualified: Qualified | None = None


def _attempt_cell(bundle: LoadedEnvironment, catalog: Catalog, cell: CoverageCell, proposer: CodeGenBackend,
                  auditor: CodeGenBackend, teacher: DriverFactory, token_counter: Any, max_tokens: int,
                  tokenize_lock: Lock) -> CandidateResult:
    stage, usage = "backward", SynthesisUsage()
    try:
        prior = _backward_prior(catalog, cell)
        stage = "forward"
        planned = _planning_literals(bundle, catalog, cell, proposer, usage)
        literals = _write_literals(cell, catalog, prior, planned)
        exploration = _explore(bundle, catalog, cell, prior, literals)
        stage = "pruning"
        witness, snapshot = prune_witness(bundle, exploration.calls,
                                          check_goal=_goal(bundle, catalog, cell, prior, exploration))
        if len(witness) < 5 or snapshot["one_hop_shortcut"]:
            raise ValueError(f"non-long-horizon public witness ({len(witness)} calls)")
        stage = "instruction"
        instruction = _synthesize_instruction(bundle, catalog, cell, prior, literals, witness, proposer, usage)
        if _REDACTED.search(instruction):
            raise ValueError("gateway redaction in instruction")
        stage = "teacher"
        tasks = _compile_cell(bundle, catalog, cell, exploration, witness, snapshot, instruction)
        episodes, mutations = [], 0
        for task in tasks:
            prompt = brief_system_prompt(task, bundle)
            result = screen_task(task, bundle, teacher, strict_public_closure=True, system_prompt=prompt)
            episode = result.episode
            if episode is not None and episode.defect_owner == "provider":
                sleep(3)
                result = screen_task(task, bundle, teacher, strict_public_closure=True, system_prompt=prompt)
                episode = result.episode
            if result.rejection or episode is None or episode.policy.max_turns > 16 or episode.tool_parse_errors:
                explanation = result.rejection or "invalid blind episode"
                if episode is not None:
                    if _REDACTED.search(_wire(episode.to_public_view())):
                        raise ValueError("gateway redaction in blind episode")
                    tools = [call.tool_name for turn in episode.turns for call in turn.calls]
                    survivors = [k for k, killed in result.mutations.items() if not killed]
                    explanation += f" ({task.bucket}; calls={tools}; survivors={survivors}; output={episode.final_text})"
                raise ValueError(explanation)
            if _REDACTED.search(_wire(episode.to_public_view())):
                raise ValueError("gateway redaction in blind episode")
            mutations += len(result.mutations)
            episodes.append(episode)
        stage = "tokenizer"
        records = {t.task_id: asdict(t) for t in tasks}
        with tokenize_lock:
            groups, dropped = prepare_sft((e.to_public_view() for e in episodes), records,
                                          allowed_domains=(bundle.spec_pack.domain_id,), max_seq_tokens=max_tokens,
                                          token_counter=token_counter)
            if dropped or sum(map(len, groups)) != len(tasks):
                lengths = [_lengths(episode_to_chat_messages(ep.to_public_view()), chat_tools(ep.tool_specs), token_counter)[0]
                           for ep in episodes]
                raise ValueError(f"family does not fit the exact context limit or is missing a twin: {lengths}")
        stage = "audit"
        cases = [_audit_evidence(bundle, catalog, cell, task, episode, exploration)
                 for task, episode in zip(tasks, episodes, strict=True)]
        verdicts = audit_spec_compliance(cases, auditor, usage, remaining=1_000_000)
        for verdict, reason in verdicts.values():
            if verdict != "pass" or _REDACTED.search(reason):
                raise ValueError(f"blind audit {verdict}: {reason}")
        if verdicts.keys() != records.keys():
            raise ValueError("blind audit omitted an episode")
        qualified = Qualified(cell, tuple(tasks), tuple(episodes), tuple(witness), len(exploration.calls), mutations,
                              tuple(verdicts[t.task_id][1] for t in tasks), snapshot)
        return CandidateResult(cell.family, cell.archetype, "admitted", "pass", usage, qualified)
    except (OpenAIError, ValueError, OSError) as exc:
        return CandidateResult(cell.family, cell.archetype, stage, str(exc), usage)


def _jsonl(path: Path, values: Iterable[object]) -> None:
    with path.open("w", encoding="utf-8") as stream:
        for value in values:
            stream.write(json.dumps(value, ensure_ascii=False, default=_json_default) + "\n")


def _previous_run(out: Path, bundle: LoadedEnvironment, quotas: Mapping[str, int],
                  max_seq_tokens: int) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    path = out / "v3_manifest.json"
    if not path.is_file():
        return {}, {}, []
    prior = json.loads(path.read_text(encoding="utf-8"))
    records = read_jsonl(out / "tasks.jsonl")
    tasks = {record["task_id"]: record for record in records}
    episodes = read_jsonl(out / "teacher_episodes.jsonl")
    domain = bundle.spec_pack.domain_id
    ep_by_id = {row["task_id"]: row for row in episodes}
    if (prior["version"] != "v3-discovery/1" or prior["request"]["quotas"] != quotas
            or prior["request"]["max_seq_tokens"] != max_seq_tokens or len(tasks) != len(records)
            or prior["admitted_tasks"] != prior["blind_audit_passed"] or prior["admitted_tasks"] != len(tasks)
            or set(tasks) != ep_by_id.keys() or set(tasks) != {row["task_id"] for row in prior["tasks"]}
            or any(record["domain_id"] != domain or record["seed_digest"] != bp.digest(bundle.seed_db)
                   or record["bundle_digest"] != bp.bundle_digest(bundle)
                   or _REDACTED.search(record["instruction"]) for record in records)
            or any(_REDACTED.search(_wire(ep)) for ep in episodes)
            or any(_REDACTED.search(str(row.get("audit_reason", "")))
                   or (row.get("teacher_model") not in {None, ep_by_id[row["task_id"]]["policy"]["model_id"]})
                   for row in prior["tasks"])):
        raise ValueError("resume artifacts do not match the exact bundle, evidence, or admission configuration")
    replay = automated_audit(list(map(read_blueprint, records)), ep_by_id,
                             {domain: bundle}, strict_public_closure=True)
    if replay["passed"] != len(tasks):
        raise ValueError(f"resume replay failed: {replay['failures']}")
    replay_mutations = sum(bucket["mutations"] for bucket in replay["by_bucket"].values())
    prior = dict(prior) | {"mutation_probes": replay_mutations, "mutation_kills": replay_mutations}
    return prior, tasks, episodes


def _public_witness(calls: Sequence[ScenarioCall], state: WitnessState) -> dict[str, Any]:
    return {"reset_observation": state["reset_observation"],
            "calls": [dict(call) | {"observation": obs}
                      for call, obs in zip(calls, state["observations"], strict=True)]}


def _restore_witnesses(bundle: LoadedEnvironment, catalog: Catalog, cells: Sequence[CoverageCell],
                       prior: dict[str, Any], episodes: list[dict[str, Any]]) -> dict[str, Any]:
    witnesses = dict(prior.get("public_witnesses", {}))
    by_family = {cell.family: cell for cell in cells}
    by_task = {episode["task_id"]: episode for episode in episodes}
    checked: set[str] = set()
    for entry in prior.get("tasks", []):
        family = entry["scenario_family"]
        if family in witnesses:
            saved = witnesses[family]
            calls = saved.get("calls") if isinstance(saved, dict) else None
            if (not isinstance(calls, list) or not calls or len(calls) != entry["pruned_tool_calls"]
                    or _REDACTED.search(_wire(saved))):
                raise ValueError(f"invalid resume public witness for {family}")
            if family not in checked:
                with (
                    TemporaryDirectory(prefix="foundry-v3-witness-") as tmp,
                    closing(ValidatedEnvironment(bundle.env_factory(Path(tmp) / "witness.db"))) as env,
                ):
                    if env.reset() != saved.get("reset_observation"):
                        raise ValueError(f"invalid resume public witness for {family}")
                    writes: list[str] = []
                    for step in calls:
                        if (not isinstance(step, dict) or not isinstance(tool_name := step.get("tool_name"), str)
                                or not isinstance(args := step.get("arguments"), dict)
                                or env.invoke(tool_name, args) != step.get("observation")):
                            raise ValueError(f"invalid resume public witness for {family}")
                        if tool_name in bundle.write_tools:
                            writes.append(tool_name)
                    if family in by_family and writes != list(by_family[family].actions):
                        raise ValueError(f"invalid resume public witness for {family}")
                checked.add(family)
            continue
        cell = by_family[family]
        backward = _backward_prior(catalog, cell)
        write_args = {call["tool_name"]: call["arguments"] for turn in by_task[entry["task_id"]]["turns"]
                      for call in turn["calls"] if call["tool_name"] in cell.actions}
        exploration = _explore(bundle, catalog, cell, backward, write_args)
        witness, state = prune_witness(bundle, exploration.calls, check_goal=_goal(bundle, catalog, cell, backward, exploration))
        if state["one_hop_shortcut"] or len(witness) != entry["pruned_tool_calls"]:
            raise ValueError(f"resume public witness changed for {family}")
        witnesses[family] = _public_witness(witness, state)
    return witnesses


def discover_v3_tasks(
    bundle: LoadedEnvironment, *, out_dir: Path, proposer_backend: CodeGenBackend,
    auditor_backend: CodeGenBackend, teacher_factory: DriverFactory, token_counter: Any,
    quotas: dict[str, int] | None = None, max_seq_tokens: int = 3750, max_candidates: int = 60, progress: bool = False,
    resume: bool = False,
) -> dict[str, Any]:
    """Predeclare action coverage, then admit only complete verified families."""
    quotas = dict.fromkeys(ARCHETYPES, 4) if quotas is None else quotas
    if (quotas.keys() - set(ARCHETYPES) or any(type(n) is not int or n < 0 for n in quotas.values())
            or quotas.get(ARCHETYPES[2], 0) % 2 or not 0 < max_seq_tokens <= 3750 or max_candidates < 1
            or token_counter is None):
        raise ValueError("invalid coverage quotas, candidate limit, or exact tokenizer configuration")
    catalog = _catalog(bundle)
    cells = _coverage_cells(bundle, catalog)
    prior, previous_tasks, previous_episodes = _previous_run(out_dir, bundle, quotas, max_seq_tokens) if resume else ({}, {}, [])
    public_witnesses = _restore_witnesses(bundle, catalog, cells, prior, previous_episodes)
    previous = {task["scenario_family"] for task in previous_tasks.values()}
    realized: Counter[str] = Counter(prior.get("admitted_by_archetype", {}))
    eligible = [cell for cell in cells if quotas.get(cell.archetype, 0) > realized[cell.archetype] and cell.family not in previous]
    results: list[CandidateResult] = []
    admitted: list[Qualified] = []
    domain = bundle.spec_pack.domain_id
    out_dir.mkdir(parents=True, exist_ok=True)
    parallel = 3 if isinstance(proposer_backend, OpenAIJSONBackend) else 1
    tokenize_lock = Lock()

    def publish() -> dict[str, Any]:
        flat = [(family, task, episode, reason) for family in admitted for task, episode, reason in
                zip(family.blueprints, family.episodes, family.audit_reasons, strict=True)]
        tasks = previous_tasks | {task.task_id: artifact_payload(task) for _, task, _, _ in flat}
        episodes = [*previous_episodes, *(episode.to_public_view() for _, _, episode, _ in flat)]
        train = out_dir / "v3_train.jsonl"
        with tokenize_lock:
            sft = export_verified_sft(episodes, tasks, out_path=train, allowed_domains=(domain,),
                                      max_seq_tokens=max_seq_tokens, token_counter=token_counter)
        _jsonl(out_dir / "tasks.jsonl", tasks.values())
        _jsonl(out_dir / "teacher_episodes.jsonl", episodes)
        token_counts = {row["task_id"]: row["total_tokens"] for row in
                        (json.loads(line) for line in train.read_text(encoding="utf-8").splitlines())}
        if sft["count"] != len(tasks) or token_counts.keys() != tasks.keys():
            raise RuntimeError("SFT export diverged from verified admission")
        cells_per_archetype = Counter(cell.archetype for cell in cells)
        auditor_name = getattr(auditor_backend, "model", type(auditor_backend).__name__)
        prior_by_id = {row["task_id"]: row for row in prior.get("tasks", [])}
        ep_by_id = {row["task_id"]: row for row in previous_episodes}
        measurements = [
            *(row | {"teacher_model": row.get("teacher_model") or ep_by_id[row["task_id"]]["policy"]["model_id"],
                     "auditor_model": row.get("auditor_model") or prior.get("request", {}).get("auditor_model")}
              for row in prior_by_id.values()),
            *({"task_id": task.task_id, "scenario_family": task.scenario_family, "archetype": family.cell.archetype,
               "raw_tool_calls": family.raw_calls, "pruned_tool_calls": len(family.witness),
               "witness_read_write_pattern": task.read_write_pattern, "total_tokens": token_counts[task.task_id],
               "teacher_tool_calls": sum(len(t.calls) for t in episode.turns),
               "teacher_model": episode.policy.model_id, "auditor_model": auditor_name, "audit_reason": reason}
              for family, task, episode, reason in flat),
        ]
        public_witnesses.update({f.cell.family: _public_witness(f.witness, f.replay) for f in admitted})
        calls = [row["pruned_tool_calls"] for row in measurements]
        rejections = [*prior.get("rejections", []), *(
            {"family": r.family, "archetype": r.archetype, "stage": r.stage, "reason": r.reason}
            for r in results if r.qualified is None)]
        mutations = prior.get("mutation_probes", 0) + sum(f.mutations for f in admitted)
        manifest: dict[str, Any] = {
            "version": "v3-discovery/1", "request": {"domain_bundles": {domain: str(bundle.bundle_dir)}, "quotas": quotas,
                                                   "max_candidates": max_candidates, "max_seq_tokens": max_seq_tokens,
                                                   "auditor_model": auditor_name,
                                                   "tokenizer": getattr(token_counter, "name_or_path", type(token_counter).__name__)},
            "coverage_cells_by_archetype": dict(cells_per_archetype), "attempted_families": len(results),
            "previously_attempted_families": prior.get("attempted_families", 0) + prior.get("previously_attempted_families", 0),
            "admitted_tasks": len(tasks), "admitted_by_archetype": dict(realized), "admitted_families": len(admitted) + len(previous),
            "matched_fault_pairs": realized[ARCHETYPES[2]] // 2,
            "leaked_internal_ids": sum(len(leaked_internal_ids(t["instruction"], bundle.seed_db, bundle.primary_keys))
                                       for t in tasks.values()),
            "pruned_tool_calls": {"min": min(calls, default=0), "median": median(calls) if calls else 0, "max": max(calls, default=0)},
            "one_hop_shortcuts": 0, "strict_public_closure_passed": len(tasks),
            "mutation_kills": mutations, "mutation_probes": mutations,
            "blind_teacher_passed": len(tasks), "blind_audit_passed": len(tasks), "teacher_max_turns": 16,
            "sft": sft, "max_exported_tokens": max(token_counts.values(), default=0),
            "rejections_by_stage": dict(Counter(row["stage"] for row in rejections)), "rejections": rejections,
            "llm_tokens": {phase: prior.get("llm_tokens", {}).get(phase, 0)
                           + sum(getattr(r.usage, phase).tokens()["total"] for r in results)
                           for phase in ("proposal", "clarification", "audit")},
            "tasks": measurements, "public_witnesses": public_witnesses,
        }
        manifest["targets_met"] = all(realized[k] >= n for k, n in quotas.items()) and bool(calls and median(calls) >= 6)
        (out_dir / "v3_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return manifest

    with ThreadPoolExecutor(max_workers=parallel) as pool:
        for offset in range(0, len(eligible), parallel):
            if len(results) >= max_candidates or all(realized[k] >= n for k, n in quotas.items()):
                break
            batch = [c for c in eligible[offset:offset + parallel] if realized[c.archetype] < quotas[c.archetype]]
            futures = [pool.submit(_attempt_cell, bundle, catalog, cell, proposer_backend, auditor_backend,
                                   teacher_factory, token_counter, max_seq_tokens, tokenize_lock)
                       for cell in batch[:max_candidates - len(results)]]
            for future in futures:
                result = future.result()
                results.append(result)
                if progress:
                    print(f"{result.archetype} {result.family} {result.stage}: {result.reason}", file=sys.stderr, flush=True)
                family = result.qualified
                if family and realized[result.archetype] + len(family.blueprints) <= quotas[result.archetype]:
                    admitted.append(family)
                    realized[result.archetype] += len(family.blueprints)
                    publish()
    return publish()


def _tokenizer(model: str) -> Any:
    tokenizer_class = import_module("transformers").AutoTokenizer
    cache = os.environ.get("HF_HUB_CACHE")
    path = Path(model)
    if cache and not path.exists():
        model_cache = Path(cache) / ("models--" + model.replace("/", "--"))
        snapshots = sorted(p.parent for p in model_cache.glob("snapshots/*/tokenizer.json") if p.is_file())
        if snapshots:
            model = str(snapshots[-1])
    tokenizer = tokenizer_class.from_pretrained(model, use_fast=True, local_files_only=True)
    if not tokenizer.is_fast:
        raise ValueError("the exact fast tokenizer is required")
    return tokenizer


class _GatewayJSONBackend(OpenAIJSONBackend):
    def complete_json(self, system: str, user: str, *, max_completion_tokens: int | None = None) -> CodeGenResponse:
        for delay in (0, 5, 15):
            if delay:
                sleep(delay)
            try:
                return super().complete_json(system, user, max_completion_tokens=max_completion_tokens)
            except (APIConnectionError, APIStatusError) as exc:
                if delay == 15 or isinstance(exc, APIStatusError) and exc.status_code not in {429, 500, 502, 503, 504}:
                    raise
        raise AssertionError("provider retry loop did not return")


class _GatewayTeacher(OpenAIChatDriver):
    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
        decision = super().next_decision(prior_results)
        for delay in (5, 15):
            if decision.defect_owner != "provider" or decision.defect_code not in {
                "APIConnectionError", "APITimeoutError", "InternalServerError", "RateLimitError",
            }:
                break
            sleep(delay)
            # The previous call already appended the public tool results.
            decision = super().next_decision(())
        return decision


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", required=True, type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--legacy-bundle", type=Path)
    parser.add_argument("--comparison-out", type=Path)
    parser.add_argument("--max-candidates", type=int, default=60)
    parser.add_argument("--max-seq-tokens", type=int, default=3750)
    parser.add_argument("--proposer-model", default="gpt-6.2-sol")
    parser.add_argument("--teacher-model", default="gpt-6.2-sol")
    parser.add_argument("--auditor-model", default="gpt-6.2-astra")
    parser.add_argument("--tokenizer", default=QWEN_MODEL)
    parser.add_argument("--quota", action="append", default=[], metavar="ARCHETYPE=COUNT")
    parser.add_argument("--progress", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    if args.comparison_out:
        if not args.legacy_bundle:
            parser.error("--comparison-out requires --legacy-bundle")
        comparison = compare_public_closure(args.legacy_bundle, args.bundle)
        args.comparison_out.parent.mkdir(parents=True, exist_ok=True)
        args.comparison_out.write_text(json.dumps(comparison, indent=2) + "\n", encoding="utf-8")
        print(_wire(comparison), flush=True)
    if not args.out:
        return 0 if args.comparison_out else 2
    url, key = os.environ["OPENAI_BASE_URL"], os.environ["OPENAI_API_KEY"]
    manifest = discover_v3_tasks(
        load_generated_env(args.bundle), out_dir=args.out,
        proposer_backend=_GatewayJSONBackend(args.proposer_model, base_url=url, api_key=key),
        auditor_backend=_GatewayJSONBackend(args.auditor_model, base_url=url, api_key=key),
        teacher_factory=lambda: _GatewayTeacher(model_id=args.teacher_model, base_url=url, api_key=key, max_turns=16),
        token_counter=_tokenizer(args.tokenizer), max_seq_tokens=args.max_seq_tokens, max_candidates=args.max_candidates,
        quotas={k: int(v) for k, v in (item.split("=", 1) for item in args.quota)} if args.quota else None,
        progress=args.progress, resume=args.resume)
    print(_wire({k: manifest[k] for k in ("admitted_tasks", "admitted_by_archetype", "pruned_tool_calls",
                                          "mutation_kills", "max_exported_tokens", "targets_met")}), flush=True)
    return 0 if manifest["targets_met"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
