"""Alg 4 dynamic fingerprints. Node and edge labels contain structure only."""

import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import count, pairwise
from typing import cast

from foundry_v2.proxy import LedgerEntry
from foundry_v2.snapshot import RowChange, WorkspaceChange
from foundry_v2.task_spec.replay import json_leaves
from foundry_v2.types import JSONObject, JSONValue, canonical_json_bytes

type _Token = tuple[str, bytes] | bytes

@dataclass(frozen=True, slots=True)
class Execution:
    ledger: tuple[LedgerEntry, ...]
    sql: tuple[RowChange, ...]
    workspace: tuple[WorkspaceChange, ...]
    guards: tuple[str, ...] = ()

def _fields(value: JSONValue) -> set[tuple[str, bytes]]:
    return {(path[-1], canonical_json_bytes(item)) for path, item in json_leaves(value)
            if path and isinstance(path[-1], str) and item is not None and type(item) is not bool}

def _waves(writes: list[int], operands: list[set[_Token]], produced: list[set[_Token]]) -> tuple[list[int], list[int]]:
    """Return each call's wave and the boundary after which reads exclude echoes."""
    waves, barriers = [0] * len(operands), [0] * len(operands)
    wave, prior_produced = 0, set[_Token]()
    for previous, stop in pairwise((-1, *writes, len(operands))):
        if previous >= 0:
            wave += 1
            waves[previous] = barriers[previous] = wave
            prior_produced.update(produced[previous])
        barrier, remaining = wave, set(range(previous + 1, stop))
        epoch_produced, known = set().union(*(produced[i] for i in remaining)) - prior_produced, set[_Token]()
        while remaining:
            ready = {i for i in remaining if (operands[i] & epoch_produced) <= known} or remaining
            wave += 1
            for i in ready:
                waves[i], barriers[i] = wave, barrier
                known.update(produced[i])
            remaining -= ready
        prior_produced.update(known)
    return waves, barriers

def causal_links(ledger: Sequence[LedgerEntry]) -> list[tuple[int, int, str, int]]:
    scopes = [_fields(e.arguments) for e in ledger]
    facts = [_fields(e.observation_data) if e.returned_ok else set() for e in ledger]
    aliases = [{canonical_json_bytes(v) for _, v in json_leaves(e.observation_data) if isinstance(v, str) and len(v) >= 4}
               if e.returned_ok else set() for e in ledger]
    inputs = [{value for _, value in scope} for scope in scopes]
    operands: list[set[_Token]] = [scope | values for scope, values in zip(scopes, inputs, strict=True)]
    produced: list[set[_Token]] = [facts[i] | aliases[i] if e.is_write else
        {field for field in facts[i] if field[1] not in inputs[i]} | (aliases[i] - inputs[i])
        for i, e in enumerate(ledger)]
    writes = [i for i, e in enumerate(ledger) if e.is_write]
    waves, barriers = _waves(writes, operands, produced)
    edges = [(i, j, "write_order", 0) for i, j in pairwise(writes)]
    for j, b in enumerate(ledger):
        counts: Counter[int] = Counter()
        for key, val in scopes[j]:
            candidates = [i for i, wave in enumerate(waves) if wave < waves[j]
                          and (wave <= barriers[j] or val not in inputs[i])
                          and ((key, val) in facts[i] or val in aliases[i])]
            first_wave = min((waves[i] for i in candidates), default=waves[j])
            counts.update(i for i in candidates if waves[i] == first_wave)
        edges.extend((i, j, "dataflow", width) for i, width in counts.items())
        for i, a in enumerate(ledger[:j]):
            if a.turn == b.turn:
                edges.extend(((i, j, "same_turn", 0), (j, i, "same_turn", 0)))
            elif a.turn < b.turn and a.fault_injected:
                if not b.is_write and scopes[i] & (scopes[j] | facts[j]):
                    edges.append((i, j, "recovery_read", 0))
                if b.is_write and (a.tool_name, a.arguments) == (b.tool_name, b.arguments):
                    edges.append((i, j, "retry", 0))
    return edges

def _hash(value: object) -> str:
    return sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()

def _fingerprint(execution: Execution) -> str:
    write_order, edges = count(), causal_links(execution.ledger)
    colors = [_hash([e.is_write, e.fault_mode, e.returned_ok, e.commit_recorded, next(write_order) if e.is_write else None])
              for e in execution.ledger]
    for _ in range(2):
        neighbors: list[list[list[JSONValue]]] = [[] for _ in colors]
        for i, j, label, width in edges:
            neighbors[i].append(["out", label, width, colors[j]])
            neighbors[j].append(["in", label, width, colors[i]])
        colors = [_hash([color, sorted(neighborhood)]) for color, neighborhood in zip(colors, neighbors, strict=True)]
    graph = sorted([colors[i], colors[j], label, width] for i, j, label, width in edges)
    tables, deltas = defaultdict[str, list[list[JSONValue]]](list), defaultdict[str, list[int | float]](list)
    for change in execution.sql:
        tables[change.table].append([change.op, len(change.pk), len(change.changed_columns)])
        for col in change.changed_columns:
            old, new = (change.before or {}).get(col), (change.after or {}).get(col)
            if type(old) in (int, float) and type(new) in (int, float):
                deltas[col].append(cast(float, new) - cast(float, old))
    conservation = sorted(len(values) for values in deltas.values() if len(values) > 1 and sum(values) == 0)
    return _hash([sorted(colors), graph, sorted(sorted(shape) for shape in tables.values()), conservation,
                  sorted(w.op for w in execution.workspace), sorted(execution.guards)])

def extract_dynamic_topologies(executions: Iterable[Execution]) -> Counter[str]:
    return Counter(map(_fingerprint, executions))

def compare_dynamic_topologies(base: Iterable[str], candidate: Iterable[str]) -> JSONObject:
    old, new = set(base), set(candidate)
    return {"base_topologies": len(old), "candidate_topologies": len(new),
            "new_topologies": len(new - old), "fingerprints": cast(list[JSONValue], sorted(new - old))}

def verify_topology_rename_invariance(executions: Sequence[Execution]) -> JSONObject:
    def relabel(value: JSONValue) -> JSONValue:
        if isinstance(value, dict):
            return {_hash(key): relabel(item) for key, item in value.items()}
        return list(map(relabel, value)) if isinstance(value, list) else value
    original, renamed = list(map(_fingerprint, executions)), []
    for trace in executions:
        ledger = tuple(replace(e, tool_name=_hash(e.tool_name), arguments=cast(JSONObject, relabel(e.arguments)),
                               commit_data=relabel(e.commit_data), observation_data=relabel(e.observation_data)) for e in trace.ledger)
        changes = tuple(replace(c, table=_hash(c.table), changed_columns=frozenset(map(_hash, c.changed_columns)),
                                before=cast(JSONObject | None, relabel(c.before)),
                                after=cast(JSONObject | None, relabel(c.after))) for c in trace.sql)
        renamed.append(_fingerprint(replace(trace, ledger=ledger, sql=changes)))
    comparison = compare_dynamic_topologies(original, renamed)
    return comparison | {"trace_count": len(original), "new_topologies_after_rename": comparison["new_topologies"],
                         "passed": original == renamed}
