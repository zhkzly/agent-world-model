"""Seed evidence and family-preserving, entity-disjoint selection."""

import random
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from foundry_v2.snapshot import ident, open_readonly_sqlite
from foundry_v2.task_gen.blueprint import Signature, TaskBlueprint, rows
from foundry_v2.types import JSONObject, JSONValue


def timestamp(value: JSONValue) -> float | None:
    try:
        dt = datetime.fromisoformat(value) if isinstance(value, str) else None
        return dt.replace(tzinfo=dt.tzinfo or UTC).timestamp() if dt else None
    except (ValueError, OverflowError, OSError):
        return None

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
        relevant: dict[str, dict[tuple[Any, ...], JSONObject]] = defaultdict(dict)
        def include(table: str, selector: JSONObject) -> None:
            for row in rows(conn, table, selector):
                relevant[table][tuple(row[k] for k in keys[table])] = dict(row)
        for table, selectors in anchors.items():
            for selector in selectors:
                include(table, {k: selector[k] for k in keys[table]} if set(keys[table]) <= selector.keys() else selector)
        direct = {table: [*selectors, *relevant[table].values()] for table, selectors in anchors.items()}
        names = {table.casefold(): table for table in keys}
        fks = []
        for child in keys:
            links: dict[int, list[Any]] = defaultdict(list)
            for fk in conn.execute(f"PRAGMA foreign_key_list({ident(child)})"):
                links[fk["id"]].append(fk)
            for link in links.values():
                parent = names[link[0]["table"].casefold()]
                pairs = [(fk["from"], fk["to"] or keys[parent][fk["seq"]]) for fk in link]
                fks.append((child, parent, pairs))
        for child, parent, pairs in fks:
            for source, target, columns in ((child, parent, pairs), (parent, child, [(p, c) for c, p in pairs])):
                for anchor in direct.get(source, ()):
                    if all(anchor.get(src) is not None for src, _ in columns):
                        include(target, {dst: anchor[src] for src, dst in columns})
        changed = True
        while changed:
            before = sum(map(len, relevant.values()))
            for child, parent, pairs in fks:
                for row in list(relevant[child].values()):
                    if all(row.get(src) is not None for src, _ in pairs):
                        include(parent, {dst: row[src] for src, dst in pairs})
            changed = sum(map(len, relevant.values())) > before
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

def split_tasks(tasks: list[TaskBlueprint], *, rng_seed: int = 0, dev_ratio: float = 0.2) -> list[TaskBlueprint]:
    parents: dict[str, str] = {}
    def root(key: str) -> str:
        while key in parents:
            key = parents[key]
        return key
    for task in tasks:
        family = root(f"family:{task.scenario_family}")
        for entity in task.primary_entities:
            if (other := root(f"entity:{entity}")) != family:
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
            for size, ids in list(possible.items()):
                possible.setdefault(size + len(group), ids + group)
        dev.update(possible[min(possible, key=lambda n: (abs(n - target), n))])
    return [replace(task, split="dev_holdout" if task.task_id in dev else "train") for task in tasks]
