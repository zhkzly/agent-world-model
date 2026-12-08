"""Find adjacent policy transitions in freshly reset sandboxes."""

import random
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from dataclasses import replace
from functools import partial
from math import ceil
from typing import cast

from foundry_v2.env_gen.mechanism_graph import tool_guards
from foundry_v2.task_spec.blueprint import SynthesisRequest
from foundry_v2.task_spec.contracts import CallStep, CandidateFamily, PublicEnvironmentFactory, sha256
from foundry_v2.types import JSONObject, JSONValue, ToolObservation, canonical_json_bytes, json_fields_match

from .explore import CLOCK, Identity, Operation, operations, probe, provisional_family, time_limits, token_field
from .pool import ProvenanceEntityPool, clock_text, event_time, merge_calls, records, table_rows

type Edge = tuple[int, int, str]

def adjacent_edge(probe: Callable[[int], ToolObservation], start: int, direction: int, hint: tuple[int, int] | None = None) -> Edge | None:
    """A successful interior anchors one search in each direction."""
    if hint is not None:
        inside, outside = (start + delta for delta in hint)
        good, bad = probe(inside), probe(outside)
        if good["ok"] and not bad["ok"] and bad["error"]:
            return inside, outside, bad["error"]["code"]
    inside = start
    for exponent in range(25):
        outside = start + direction * (1 << exponent)
        if not probe(outside)["ok"]:
            break
        inside = outside
    else:
        return None
    while abs(inside - outside) > 1:
        mid = (inside + outside) // 2
        inside, outside = (mid, outside) if probe(mid)["ok"] else (inside, mid)
    bad = probe(outside)
    return (inside, outside, bad["error"]["code"]) if probe(inside)["ok"] and bad["error"] else None

class BoundaryCandidateSource:
    def __init__(self, pool: ProvenanceEntityPool, identity: Identity, *, refill: bool = False) -> None:
        self.pool, self.identity, self.refill = pool, identity, refill
        self.ledger: list[JSONObject] = []
    def generate(self, request: SynthesisRequest, public_env_factory: PublicEnvironmentFactory, rng: random.Random) -> Iterator[CandidateFamily]:
        pack, default = self.pool.pack, ceil(cast(float, event_time(self.pool.pack.clock_utc)))
        with closing(public_env_factory("boundaries")) as env:
            for tool in (t for t in pack.tools if t.is_write and (not self.refill or not request.target_write_tools or t.name in request.target_write_tools)):
                plans: dict[str, Operation] = {}
                for op in operations(self.pool, tool, request.rng_seed):
                    plans.setdefault(op.canonical_target_key, op)
                guards = tool_guards(pack, tool)
                first_policy = dict(reversed(guards))
                for variable in dict.fromkeys(v for v, _ in guards):
                    policy, timed = first_policy[variable], variable == CLOCK
                    lower, upper = time_limits(policy.boundary_expression or "")
                    hints: dict[int, tuple[int, int]] = {}
                    twins: dict[int, list[tuple[Operation, int, Edge]]] = {-1: [], 1: []}
                    for target, op in plans.items():
                        entry: JSONObject = {"tool": tool.name, "variable": variable, "canonical_target_key": target,
                            "source_key": op.targets[0].key if op.targets else "", "targets": [r.key for r in op.targets],
                            "chronology_floor_utc": clock_text(op.floor), "status": "masked"}
                        self.ledger.append(entry)
                        scalar = op.call.arguments.get(variable)
                        if not timed and type(scalar) is not int:
                            entry["status"] = "inapplicable"
                            continue
                        def sample(point: int, fixed: int, op: Operation = op, timed: bool = timed, variable: str = variable) -> ToolObservation:
                            call = op.call if timed else replace(op.call, arguments=op.call.arguments | {variable: point})
                            return probe(env, call, clock_text(point if timed else fixed))
                        probe_clocks = (op.floor + lower, max(default, op.floor)) if op.floor else (default,)
                        first: tuple[int, ToolObservation] | None = None
                        for fixed in dict.fromkeys(probe_clocks if timed else (max(default, op.floor), op.floor or default)):
                            start = fixed if timed else cast(int, scalar)
                            interior = sample(start, fixed)
                            first = first or (fixed, interior)
                            if interior["ok"]:
                                break
                        else:
                            if timed and first is not None:
                                fixed, interior = first
                        entry["interior_clock_utc"] = clock_text(fixed)
                        if not interior["ok"]:
                            entry["error_code"] = interior["error"]["code"] if interior["error"] else None
                            continue
                        directions = (-1, 1) if not timed else (
                            *((-1,) if (lower > 0 or upper is not None) and fixed > op.floor else ()),
                            *((1,) if lower > 0 or upper is not None else ()),
                        )
                        edges: list[JSONValue] = []
                        for direction in directions:
                            edge = adjacent_edge(partial(sample, fixed=fixed), start, direction, hints.get(direction))
                            if not edge:
                                continue
                            inside, outside, code = edge
                            if code not in policy.rule_text or timed and min(inside, outside) < op.floor:
                                continue
                            hints[direction] = inside - start, outside - start
                            twins[direction].append((op, fixed, edge))
                            edges.append({"edge_direction": "upper" if direction == 1 else "lower", "inside": inside, "outside": outside, "error_code": code})
                        entry["edges"] = edges
                        entry["status"] = ("twinned" if len(edges) == 2 else "single_sided" if edges else "zero_offset_lower_bound" if timed and not directions else "inapplicable")
                    if not plans:
                        self.ledger.append({"tool": tool.name, "variable": variable, "status": "unreachable"})
                    excluded = set(request.exclude_entities)
                    def touched(op: Operation, tables: tuple[str, ...] = tool.mutates_tables) -> set[str]:
                        return {f"{self.identity[0]}/{r.key}" for r in self.pool.related((t.key for t in op.targets), parents=True) if r.table in tables or r in op.targets}
                    selected = [p for p in (twins[1] if not timed and twins[1] else [*twins[1], *twins[-1]]) if not (excluded & touched(p[0]))]
                    selected.sort(key=lambda plan: (not timed and not self._history(plan[0], tool.mutates_tables), -plan[2][0] if not timed else 0, plan[0].canonical_target_key))
                    distinct: dict[tuple[int, int] | tuple[str], tuple[Operation, int, Edge]] = {}
                    for plan in selected:
                        distinct.setdefault(plan[2][:2] if timed else (plan[0].canonical_target_key,), plan)
                    sample_plans = list(distinct.values())
                    if not timed and (historical := [plan for plan in sample_plans if self._history(plan[0], tool.mutates_tables)]):
                        sample_plans = [max(historical, key=lambda plan: plan[2][0])]
                    # Keep one clock representative for a tool with only a clock guard.
                    width = 1 if timed and all(v == CLOCK for v, _ in guards) else 2
                    offset = width if self.refill and not excluded else 0
                    for op, fixed, (inside, outside, code) in sample_plans[offset:offset + width]:
                        scoped = self.pool.scoped_reads(op.fields | op.call.arguments)
                        hist = () if timed else tuple(c for c in self._history(op, tool.mutates_tables) if probe(env, c, clock_text(fixed))["ok"])
                        kept = tuple(c for c in scoped if (obs := probe(env, c, clock_text(fixed)))["ok"] and any(r.table and table_rows(obs["data"], r.table, self.pool.tables, r.pk_tuple) for r in op.targets))
                        yield self._twin(request, op, variable, policy.policy_id, fixed, inside, outside, merge_calls(op.reads, hist, kept), code)
    def _history(self, op: Operation, tables: tuple[str, ...]) -> tuple[CallStep, ...]:
        if {r.table for r in op.targets if r.table} & set(tables):
            return ()
        hist = {t for t in tables if any(token_field(c) for c in self.pool.tables[t].columns)}
        scope = {k: v for r in op.targets for k, v in r.own.items() if r.table and k in self.pool.tables[r.table].pk and k in op.call.arguments}
        return merge_calls(*(merge_calls(row.source_trace, tuple(c for c in self.pool.scoped_reads(row.fields) if any(token_field(k) for k in c.arguments)))
            for row in self.pool.rows.values() if scope and row.table in hist and row not in op.targets and any(json_fields_match(fields, scope) for _, _, fields in records(row.own, parent=row.fields))))
    def _twin(self, request: SynthesisRequest, op: Operation, variable: str, policy: str, fixed: int, inside: int, outside: int, reads: Sequence[CallStep], code: str) -> CandidateFamily:
        if variable == CLOCK:
            good_clock, bad_clock, good, bad = clock_text(inside), clock_text(outside), op, op
        else:
            good_clock = bad_clock = clock_text(fixed)
            good, bad = (replace(op, call=replace(op.call, arguments=op.call.arguments | {variable: point})) for point in (inside, outside))
        family = partial(provisional_family, self.pool, self.identity, request, reads=reads, variable=variable, policy=policy, edge="upper" if outside == inside + 1 else "lower")
        accept, refusal = family(good_clock, (good,), role="just_inside"), family(bad_clock, (), role="must_refuse", fault="must_refuse", refused=bad, error=code)
        members = (*accept.members, *refusal.members)
        family_id = sha256(canonical_json_bytes([m.member_id for m in members]))[:24]
        return replace(accept, family_id=family_id, members=tuple(replace(m, member_id=f"{family_id}-{suffix}") for m, suffix in zip(members, ("inside", "refusal"), strict=True)))
