"""Seed evidence and family-preserving, entity-disjoint selection."""

import random
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from heapq import heapify, heappop, heappush
from itertools import combinations, product
from pathlib import Path
from typing import cast

from foundry_v2.env_gen.mechanism_graph import properties, required, tool_guards
from foundry_v2.snapshot import ident, open_readonly_sqlite
from foundry_v2.spec_pack import SpecPack
from foundry_v2.task_gen.blueprint import Signature, TaskBlueprint, rows
from foundry_v2.task_spec.blueprint import SynthesisRequest
from foundry_v2.task_spec.contracts import CandidateFamily
from foundry_v2.task_spec.state import foreign_keys, objects
from foundry_v2.types import JSONObject, JSONValue

from .explore import CLOCK, time_limits, token_field
from .pool import event_time

timestamp = event_time

def stratified_sample(rows: list[JSONObject]) -> list[JSONObject]:
    features: list[set[tuple[str, str, bool]]] = [set() for _ in rows]
    for col in rows[0] if rows else ():
        values = [row[col] for row in rows]
        ranked = [v if isinstance(v, (int, float)) and not isinstance(v, bool) else timestamp(v) for v in values]
        ordered = [v for v in ranked if v is not None]
        extremes = {min(ordered), max(ordered)} if ordered and all(
            v is None or rank is not None for v, rank in zip(values, ranked, strict=True)) else set()
        for tags, value, rank in zip(features, values, ranked, strict=True):
            if not extremes or rank in extremes:
                tags.add((col, repr(rank if extremes else value), bool(extremes)))
    selected: list[JSONObject] = []
    unseen = set().union(*features)
    pending = list(range(len(rows)))
    while pending and len(selected) < 25:
        index = max(pending, key=lambda i: (sum(x[2] for x in features[i] & unseen), len(features[i] & unseen)))
        pending.remove(index)
        selected.append(rows[index])
        unseen -= features[index]
    return selected
def load_seed_rows(seed: Path, keys: Mapping[str, tuple[str, ...]]) -> dict[str, list[JSONObject]]:
    with closing(open_readonly_sqlite(seed)) as conn:
        return {table: [dict(row) for row in conn.execute(
            f"SELECT * FROM {ident(table)} ORDER BY {', '.join(map(ident, pk))}")] for table, pk in keys.items()}

def relevant_seed_rows(
    seed: Path, keys: Mapping[str, tuple[str, ...]], anchors: Mapping[str, Sequence[JSONObject]],
) -> dict[str, list[JSONObject]]:
    """Return concrete pre-state rows at the anchors and one FK hop away."""
    with closing(open_readonly_sqlite(seed)) as conn:
        relevant: dict[str, dict[tuple[JSONValue, ...], JSONObject]] = defaultdict(dict)
        def include(table: str, selector: JSONObject) -> None:
            for row in rows(conn, table, selector):
                relevant[table][tuple(row[k] for k in keys[table])] = dict(row)
        for table, selectors in anchors.items():
            for selector in selectors:
                include(table, {k: selector[k] for k in keys[table]} if set(keys[table]) <= selector.keys() else selector)
        direct = {table: [*selectors, *relevant[table].values()] for table, selectors in anchors.items()}
        fks = [(child, parent, pairs) for child in keys for parent, pairs in foreign_keys(conn, keys, child)]
        for child, parent, pairs in fks:
            for source, target, columns in ((child, parent, pairs), (parent, child, [(p, c) for c, p in pairs])):
                for anchor in direct.get(source, ()):
                    if all(anchor.get(src) is not None for src, _ in columns):
                        include(target, {dst: anchor[src] for src, dst in columns})
        while True:
            before = sum(map(len, relevant.values()))
            for child, parent, pairs in fks:
                for row in list(relevant[child].values()):
                    if all(row.get(src) is not None for src, _ in pairs):
                        include(parent, {dst: row[src] for src, dst in pairs})
            if sum(map(len, relevant.values())) == before:
                break
    return {table: list(relevant[table].values()) for table in keys}

def families(tasks: Iterable[TaskBlueprint]) -> list[list[TaskBlueprint]]:
    groups: dict[str, list[TaskBlueprint]] = defaultdict(list)
    for task in tasks:
        groups[task.scenario_family].append(task)
    return list(groups.values())

def signature_fits(group: list[TaskBlueprint], counts: Counter[Signature], cap: int = 4) -> bool:
    return all(n + counts[s] <= cap for s, n in Counter(t.signature_4d for t in group).items())

def cap_signatures(tasks: Iterable[TaskBlueprint], cap: int = 4) -> list[TaskBlueprint]:
    counts: Counter[Signature] = Counter()
    chosen = []
    for group in families(tasks):
        if signature_fits(group, counts, min(4, cap)):
            counts.update(t.signature_4d for t in group)
            chosen.extend(group)
    return chosen

def split_tasks(tasks: list[TaskBlueprint], *, rng_seed: int = 0, dev_ratio: float = 0.2,
                workspace_reads: Mapping[str, tuple[str, ...]] | None = None) -> list[TaskBlueprint]:
    parents: dict[str, str] = {}
    def root(key: str) -> str:
        while key in parents:
            key = parents[key]
        return key
    for task in tasks:
        family = root(f"family:{task.scenario_family}")
        paths = (*(workspace_reads or {}).get(task.task_id, ()), *(r.path_prefix for r in task.allowed_workspace_writes))
        resources = [*(f"entity:{e}" for e in task.primary_entities), *(f"path:{task.domain_id}/{p}" for p in paths)]
        for resource in resources:
            if (other := root(resource)) != family:
                parents[other] = family
    strata: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    owners: dict[str, str] = {}
    for task in tasks:
        component = root(f"family:{task.scenario_family}")
        strata[owners.setdefault(component, task.domain_id)][component].append(task.task_id)
    dev, rng = set[str](), random.Random(rng_seed)
    for groups in strata.values():
        target = round(sum(map(len, groups.values())) * dev_ratio)
        units = list(groups.values())
        rng.shuffle(units)
        possible: dict[int, list[str]] = {0: []}
        for group in units:
            possible.update({size + len(group): ids + group for size, ids in possible.items()
                             if size + len(group) not in possible})
        dev.update(possible[min(possible, key=lambda n: (abs(n - target), n))])
    return [replace(task, split="dev_holdout" if task.task_id in dev else "train") for task in tasks]

type FactorPair = tuple[tuple[str, str], tuple[str, str]]

def _pairs(action: str, polarity: str, fault: str, workspace: str, policy: str, hop: str) -> set[FactorPair]:
    return set(combinations(sorted(zip(("write_tool", "boundary_polarity", "fault_mode", "workspace_op",
                                       "policy_id", "hop_depth"), (action, polarity, fault, workspace, policy, hop),
                                      strict=True)), 2))

def freeze_feasible_factor_pairs(pack: SpecPack) -> frozenset[FactorPair]:
    """Freeze admissible factor profiles from the public contract before any probing."""
    feasible: set[FactorPair] = set()
    readers = [t for t in pack.tools if not t.is_write]
    writers = [t for t in pack.tools if t.is_write]
    identifiers = {key for e in pack.entities for key in e.primary_key}
    workspace = ("insert", "update")
    has_workspace = any(t.mutates_workspace_paths for t in writers)
    for tool in writers:
        own_ops = workspace if tool.mutates_workspace_paths else ("none",)
        normal_ops = (*own_ops, *workspace) if tool.mutates_tables and has_workspace else own_ops
        written = [e for e in pack.entities if e.table in tool.mutates_tables]
        fields = set(properties(tool.input_schema)) | {k for e in written for k in e.columns}
        can_recover = any(
            set(required(r.input_schema)) <= fields and bool(required(r.input_schema))
            and any(set(e.primary_key) & properties(node).keys()
                    for e in written for node in objects(r.output_schema))
                    for r in readers)
        bound = any(k in identifiers or any(k.endswith("_" + ident) for ident in identifiers)
                    for k in required(tool.input_schema))
        depths = (("linked",) if bound else ("direct", "linked")) if readers else ("direct",)
        policies = tool.policy_ids or ("none",)
        guards = tool_guards(pack, tool)
        twinnable = {p.policy_id for var, p in guards
                     if var != CLOCK or time_limits(p.boundary_expression or "") != (0, None)}
        conflicts = {p.policy_id for p in pack.policies if p.policy_id in policies and "_conflict" in p.rule_text
                     and any(token_field(k) for k in required(tool.input_schema))}
        refusals = {p.policy_id for _, p in guards} | conflicts if readers else set()
        recovery = ("pre_commit_drop", "post_commit_drop") if can_recover else ()
        for axes in (
            (("none",), ("none",), normal_ops, policies, depths),
            (("none",), recovery, own_ops, policies, ("linked",)),
            (("just_inside",), ("none",), own_ops, twinnable, depths),
            (("must_refuse",), ("must_refuse",), ("none",), refusals, ("linked",)),
        ):
            for profile in product(*axes):
                feasible |= _pairs(tool.name, *profile)
    return frozenset(feasible)

def factor_pairs(family: CandidateFamily, pack: SpecPack | None = None) -> set[FactorPair]:
    policies = {t.name: t.policy_ids for t in pack.tools} if pack else {}
    return {pair for m in family.members for action in ({t for t, _ in m.bd.write_multiset} or {str(m.metadata["action"])})
            for policy in (tuple(p for p in policies[action] if p in m.policy_ids) if pack else
                           cast(dict[str, list[str]], m.metadata["action_policies"])[action]) or ("none",)
            for pair in _pairs(action, m.role if m.role in {"just_inside", "must_refuse"} else "none",
                               m.bd.fault_mode, m.bd.workspace_op, policy, "linked" if m.bd.hop_depth > 1 else "direct")}

def _features(family: CandidateFamily) -> tuple[set[str], ...]:
    return ({edge for m in family.members for edge in m.causal_edges},
            {col for m in family.members for col in m.bd.mutated_table_cols} | {t for m in family.members for t, _ in m.bd.write_multiset},
            {v for m in family.members for v in (*m.policy_ids, m.bd.refusal_code or "", m.bd.fault_mode)},
            {f"{Path(p).parent}:{m.bd.workspace_op}" for m in family.members for p in m.workspace_paths})

@dataclass(frozen=True, slots=True)
class Selection:
    selected: tuple[CandidateFamily, ...]
    reserve: tuple[CandidateFamily, ...]
    covered: frozenset[FactorPair]

def refill_selection(selected: Sequence[CandidateFamily], reserve: Sequence[CandidateFamily],
                     feasible: frozenset[FactorPair], request: SynthesisRequest,
                     limit: int, weights: Mapping[str, float]) -> Selection:
    """Fill pair gaps first; use lazy marginal facility-location gains to break ties."""
    covered = {p for f in selected for p in factor_pairs(f)}
    counts = Counter(m.bucket for f in selected for m in f.members)
    features = [_features(f) for f in (*selected, *reserve)]
    weights_by_row = [1 + sum(max(0., weights.get(v, 0.)) for v in set().union(*fs)) +
                      sum(m.mechanism_tag in request.target_mechanisms or bool(set(m.policy_ids) & set(request.target_policies))
                          or bool({t for t, _ in m.bd.write_multiset} & set(request.target_write_tools)) for m in f.members)
                      for f, fs in zip((*selected, *reserve), features, strict=True)]
    def similarity(a: tuple[set[str], ...], b: tuple[set[str], ...]) -> float:
        return sum(len(x & y) / len(x | y) if x or y else 1. for x, y in zip(a, b, strict=True)) / 4
    best = [max((similarity(fs, prior) for prior in features[:len(selected)]), default=0.) for fs in features]
    matrix = [[similarity(fs, other) for other in features] for fs in features[len(selected):]]
    def gain(i: int) -> float:
        return sum(w * max(0., score - old) for w, score, old in zip(weights_by_row, matrix[i], best, strict=True))
    remaining = list(range(len(reserve)))
    chosen = list(selected)
    pairs = [factor_pairs(f) for f in reserve]
    if (covered | set().union(*pairs)) - feasible:
        raise ValueError("candidate factor pairs outside frozen denominator")
    def boundary(family: CandidateFamily) -> tuple[str, str | None]:
        member = family.members[0]
        return str(member.metadata["action"]), member.changed_variable
    represented = {boundary(f) for f in selected if f.source_kind == "boundary_twin"}
    gains = [gain(i) for i in remaining]
    while remaining and len(chosen) < limit:
        heap = [(-int(reserve[i].source_kind == "boundary_twin" and boundary(reserve[i]) not in represented),
                 -len(pairs[i] - covered), -gains[i], reserve[i].family_id, i, False) for i in remaining
                if all(counts[b] + n <= request.quotas_by_bucket.get(b, limit * 2)
                       for b, n in Counter(m.bucket for m in reserve[i].members).items())]
        heapify(heap)
        while heap:
            edge, gap, _, name, i, current = heappop(heap)
            if current:
                break
            gains[i] = gain(i)
            heappush(heap, (edge, gap, -gains[i], name, i, True))
        else:
            break
        chosen.append(reserve[i])
        remaining.remove(i)
        counts.update(m.bucket for m in reserve[i].members)
        covered |= pairs[i]
        if reserve[i].source_kind == "boundary_twin":
            represented.add(boundary(reserve[i]))
        best = list(map(max, zip(best, matrix[i], strict=True)))
    return Selection(tuple(chosen), tuple(reserve[i] for i in remaining), frozenset(covered))

def select_families(candidates: Sequence[CandidateFamily], feasible: frozenset[FactorPair], request: SynthesisRequest,
                    limit: int, weights: Mapping[str, float]) -> Selection:
    return refill_selection((), candidates, feasible, request, limit, weights)
