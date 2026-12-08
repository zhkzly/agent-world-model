"""Exercise writes within FK-scoped public evidence."""

import random
import re
from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from functools import partial
from itertools import islice, product, zip_longest
from math import ceil
from pathlib import PurePosixPath
from typing import Literal, cast

from foundry_v2 import types
from foundry_v2.env_gen.mechanism_graph import distinct_roles, properties, required, tool_guards
from foundry_v2.spec_pack import ToolContract
from foundry_v2.task_spec import contracts
from foundry_v2.task_spec.blueprint import SynthesisRequest

from .pool import ProvenanceEntityPool, PublicRecord, clock_text, event_time, merge_calls, project, records, variants

CLOCK = "reset_start.clock_utc"
type KeyMode = Literal["fresh_key", "pooled_replay_same", "pooled_replay_conflict"]
type Identity = tuple[str, str, str]
type Fault = Literal["none", "post_commit_drop", "pre_commit_drop", "must_refuse"]

@dataclass(frozen=True, slots=True)
class Operation:
    call: contracts.CallStep
    reads: tuple[contracts.CallStep, ...]
    targets: tuple[PublicRecord, ...]
    fields: types.JSONObject
    floor: int
    mode: KeyMode = "fresh_key"
    @property
    def canonical_target_key(self) -> str:
        keys = [row.key for row in self.targets]
        return keys[0] if len(keys) == 1 else types.canonical_json_bytes(keys).decode()

def token_field(name: str) -> bool:
    return re.search(r"idempot|^(?:request|client)_(?:key|ref|token)$", name) is not None

def time_limits(expression: str) -> tuple[int, int | None]:
    scale = next((unit for word, unit in (("week", 604800), ("day", 86400), ("hour", 3600),
                                         ("minute", 60), ("second", 1)) if word in expression.lower()), 1)
    lower, upper = re.search(r">=?\s*(\d+)", expression), re.search(r"<=?\s*(\d+)", expression)
    return (int(lower[1]) * scale if lower else 0, int(upper[1]) * scale if upper else None)

def chronology_floor(pool: ProvenanceEntityPool, targets: tuple[PublicRecord, ...], fields: types.JSONObject,
                     paths: Collection[str] = (), roots: Collection[str] = ()) -> float:
    keys, clock_cap = {row.key for row in targets}, event_time(pool.pack.clock_utc)
    sched_cols = {(r.table, c) for r in pool.rows.values() if r.table for c, v in r.own.items()
                  if clock_cap is not None and (t := event_time(v)) is not None and t > clock_cap + 60}
    sched_names = {c for _, c in sched_cols}
    ancestors = pool.related(sorted(keys), parents=True)
    parents = {p for row in ancestors for p in pool.links[0].get(row.key, ())}
    anchors = [row.key for row in ancestors if row.key in roots or row.key in keys - parents or len(row.pk_tuple) > 1
               or any(event_time(v) is not None for c, v in row.own.items() if (row.table, c) not in sched_cols)]
    history = pool.related(anchors, parents=False)
    values = [v for row in (*ancestors, *history) for c, v in row.own.items()
              if (t := event_time(v)) is not None and not ((row.table, c) in sched_cols and clock_cap is not None and t > clock_cap)]
    values.extend(v for c, v in fields.items()
                  if (t := event_time(v)) is not None and not (c in sched_names and clock_cap is not None and t > clock_cap))
    for doc in pool.documents:
        if doc.key in keys or doc.pk_tuple[0] in paths or any(
                row.table and pool.linked_document(row, doc) for row in history):
            values.extend(re.findall(r"\b\d{4}-\d{2}-\d{2}(?:T\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?)?", str(doc.own)))
    return max((t for v in values if (t := event_time(v)) is not None), default=0)

def _stratified(rows: Sequence[PublicRecord], pks: set[str], limit: int) -> list[PublicRecord]:
    if len(rows) <= limit:
        return list(rows)
    cols = [col for col in sorted({k for r in rows for k in r.own if k not in pks and not k.endswith("_id")})
            if (vals := [r.own.get(col) for r in rows])
            and all(v is None or isinstance(v, (bool, str)) and (not isinstance(v, str) or len(v) <= 24)
                    or type(v) is int and v in (0, 1) for v in vals)
            and 2 <= len({repr(v) for v in vals}) <= min(6, max(2, len(rows) // 2))]
    if not cols:
        return list(rows[:limit])
    buckets: dict[tuple[str, ...], list[PublicRecord]] = {}
    for row in rows:
        buckets.setdefault(tuple(repr(row.own.get(c)) for c in cols), []).append(row)
    return [row for slot in zip_longest(*buckets.values()) for row in slot if row is not None][:limit]

def _fk_positions(pool: ProvenanceEntityPool, tool: ToolContract, args: set[str], pks: set[str]
                  ) -> tuple[set[str], list[tuple[tuple[PublicRecord, ...], types.JSONObject]]]:
    fk_map: dict[str, tuple[str, str]] = {}
    for shape in (*(pool.tables[t] for t in tool.mutates_tables if t in pool.tables),
                  *(s for t, s in pool.tables.items() if t not in tool.mutates_tables)):
        for fk in shape.foreign_keys:
            if len(fk.columns) == 1 and (src := fk.columns[0][0]) in args:
                fk_map.setdefault(src, (fk.parent, fk.columns[0][1]))
    for tname, shape in pool.tables.items():
        if len(shape.pk) == 1 and shape.pk[0] in args:
            fk_map.setdefault(shape.pk[0], (tname, shape.pk[0]))
    if not (bound := (args & pks) | set(fk_map)):
        return bound, []
    table = max((n for n, s in pool.tables.items() if set(s.pk) <= bound),
                key=lambda n: (n in tool.mutates_tables, len(bound & set(pool.tables[n].columns))), default=None)
    positions: list[tuple[tuple[PublicRecord, ...], types.JSONObject]] = [
        ((r,), r.fields) for r in pool.rows.values() if r.table == table and all(r.fields.get(k) is not None for k in bound)]
    def pfactor(k: str, cap: int) -> list[tuple[PublicRecord, types.JSONObject]]:
        pt, pc = fk_map[k]
        return [(r, {k: r.fields[pc]}) for r in _stratified(
            [row for row in pool.rows.values() if row.table == pt and row.fields.get(pc) is not None], pks, cap)]
    factors: list[list[tuple[PublicRecord, types.JSONObject]]] = []
    if table is not None:
        incomplete = [r for r in pool.rows.values() if r.table == table and any(r.fields.get(k) is None for k in bound)]
        if incomplete and (missing := [k for k in sorted(fk_map) if k not in pool.tables[table].pk and any(r.fields.get(k) is None for r in incomplete)]):
            cap = max(2, min(8, round(64 ** (1 / (1 + len(missing))))))
            factors = [[(r, dict(r.fields)) for r in _stratified(incomplete, pks, cap)], *(pfactor(k, cap) for k in missing)]
    elif bound <= fk_map.keys():
        cap = max(2, min(8, round(64 ** (1 / len(fk_map)))))
        factors = [pfactor(k, cap) for k in sorted(fk_map)]
    if factors and all(factors):
        for combo in islice(product(*factors), 64):
            if all((merged := {c: v for _, fs in combo for c, v in fs.items()}).get(k) is not None for k in bound):
                positions.append((tuple({r.key: r for r, _ in combo}.values()), merged))
    return bound, positions

def _fill_string(k: str, prop: types.JSONObject, pool: ProvenanceEntityPool, targets: tuple[PublicRecord, ...],
                 top_ex: types.JSONObject, default_clock: int, dt_offset: int, prefixes: tuple[str, ...] = (),
                 ) -> tuple[str, tuple[contracts.CallStep, ...] | None, str | None]:
    if "pattern" in prop:
        try:
            pat = re.compile(str(prop["pattern"]))
        except re.error:
            pat = None
        if pat is not None and (matches := [d for d in pool.documents if pat.fullmatch(str(d.pk_tuple[0]))]):
            doc = next((d for d in matches if any(t.table and pool.linked_document(t, d) for t in targets)), matches[0])
            return str(doc.pk_tuple[0]), doc.source_trace, str(doc.pk_tuple[0])
        if isinstance(val := top_ex.get(k), str) and (pat is None or pat.fullmatch(val)):
            return val, None, None
    elif prop.get("format") in ("date-time", "date"):
        if isinstance(val := top_ex.get(k), str):
            return val, None, None
        ts = clock_text(default_clock + (3600 * (3 + dt_offset) if prop.get("format") == "date-time" else 0))
        return (ts if prop.get("format") == "date-time" else ts[:10]), None, None
    return (
        (str(d.pk_tuple[0]), d.source_trace, str(d.pk_tuple[0]))
        if k == pool.workspace_path_arg and (d := next(
            (d for d in pool.documents
             if (not prefixes or any(PurePosixPath(str(d.pk_tuple[0])).is_relative_to(p) for p in prefixes))
             and any(t.table and pool.linked_document(t, d) for t in targets)), None)) is not None
        else (val, None, None) if k == pool.workspace_path_arg and isinstance(val := top_ex.get(k), str)
        else (f"{p}/note.md" if (p := prefixes[0].rstrip("/")) else "note.md", None, None)
        if k == pool.workspace_path_arg and prefixes
        else ("Reviewed for this request.", None, None)
    )

def operations(pool: ProvenanceEntityPool, tool: ToolContract, seed: int) -> Iterator[Operation]:
    schema, ws_arg = tool.input_schema, pool.workspace_path_arg
    args, roles = set(required(schema)), distinct_roles(pool.tables, tool)
    pks = {k for t in pool.tables.values() for k in t.pk}
    positions: list[tuple[tuple[PublicRecord, ...], types.JSONObject]] = []
    if roles:
        bound = args & (pks | {k for a, b, _ in roles for k in (a, b)})
        for a, b, parent in roles:
            key = (bound - {a, b}) | {parent}
            eligible = [row for row in pool.rows.values() if row.table and key <= set(pool.tables[row.table].pk)]
            for first, second in product(eligible, repeat=2):
                if first.fields[parent] != second.fields[parent] and types.json_fields_match(second.fields, {k: first.fields[k] for k in key - {parent}}):
                    positions.append(((first, second), second.fields | first.fields | {a: first.fields[parent], b: second.fields[parent]}))
    elif tool.mutates_workspace_paths and not (args & pks):
        bound, positions = set(), [((doc,), doc.fields) for doc in pool.documents
                                   if any(PurePosixPath(str(doc.pk_tuple[0])).is_relative_to(p) for p in tool.mutates_workspace_paths)]
    else:
        bound, positions = _fk_positions(pool, tool, args, pks)
        if not bound:
            positions = [((), {})]
    exs, default_clock = schema.get("examples"), ceil(cast(float, event_time(pool.pack.clock_utc)))
    top_ex: types.JSONObject = exs[0] if isinstance(exs, list) and exs and isinstance(exs[0], dict) else {}
    dt_rank = {k: i for i, k in enumerate(sorted(
        (k for k in args - bound if properties(schema)[k].get("format") == "date-time" and not isinstance(top_ex.get(k), str)),
        key=lambda n: (any(t in n.lower() for t in ("end", "stop", "until", "expir", "finish", "close", "checkout", "due")), n)))}
    seen: set[bytes] = set()
    for targets, fields in positions:
        reads = merge_calls(*(row.source_trace for row in targets))
        token = contracts.sha256(types.canonical_json_bytes([seed, tool.name, *(row.key for row in targets)]))[:10]
        base: types.JSONObject = {k: fields[k] for k in sorted(bound)}
        extra_reads: list[tuple[contracts.CallStep, ...]] = []
        extra_paths: list[str] = []
        base_floor = ceil(chronology_floor(pool, targets, fields))
        for k in sorted(args - bound):
            prop = properties(schema)[k]
            kind = prop.get("type")
            if k == ws_arg and tool.mutates_workspace_paths and targets and not targets[0].table:
                base[k] = targets[0].pk_tuple[0]
            elif token_field(k) or k.endswith("_code"):
                base[k] = f"review-{token}"
            elif kind in ("number", "integer"):
                base[k] = prop.get("minimum", 1)
            elif kind == "string":
                base[k], trace, ws_path = _fill_string(k, prop, pool, targets, top_ex, max(default_clock, base_floor), dt_rank.get(k, 0), tool.mutates_workspace_paths)
                if trace:
                    extra_reads.append(trace)
                if ws_path:
                    extra_paths.append(ws_path)
        reads = merge_calls(reads, *extra_reads) if extra_reads else reads
        floor = ceil(chronology_floor(pool, targets, fields, paths=extra_paths)) if extra_paths else base_floor
        for extra in variants(schema):
            if args <= (supplied := base | extra).keys():
                alternate = ((supplied | {ws_arg: str(PurePosixPath(path).with_stem(f"review-{token}"))},)
                             if tool.mutates_workspace_paths and isinstance(path := supplied.get(ws_arg), str) else ())
                for proposal in (supplied, *alternate):
                    if (serialized := types.canonical_json_bytes(proposal)) not in seen:
                        seen.add(serialized)
                        yield Operation(contracts.CallStep(tool.name, proposal), reads, targets, fields, floor)

def provisional_family(pool: ProvenanceEntityPool, identity: Identity, request: SynthesisRequest, clock: str,
                       operations: Sequence[Operation], *, reads: Sequence[contracts.CallStep] | None = None,
                       variable: str | None = None, role: str = "", fault: Fault = "none",
                       refused: Operation | None = None, policy: str | None = None,
                       readbacks: Sequence[contracts.CallStep] = (), error: str | None = None,
                       edge: str | None = None) -> contracts.CandidateFamily:
    tracked = (*operations, *((refused,) if refused else ()))
    if cast(float, event_time(clock)) < (floor := max(op.floor for op in tracked)):
        raise ValueError("candidate clock precedes scoped public events")
    calls = (*(tuple(reads) if reads is not None else merge_calls(*(op.reads for op in tracked))), *(op.call for op in operations))
    targets = tuple({row.key: row for op in tracked for row in op.targets}.values())
    covered = {row.key for row in pool.related((row.key for row in targets), parents=True)}
    bound = set().union(*(pool.argument_targets(op.call) for op in tracked))
    clue_targets = (*targets, *(pool.rows[k] for k in sorted(bound - covered)
                                if not any(k in pool.links[0].get(other, ()) for other in bound)))
    info: types.JSONObject = {
        "key_mode": tracked[0].mode, "chronology_floor_utc": clock_text(floor),
        "readbacks": [asdict(c) for c in readbacks], "edge_direction": edge,
        "target_clues": {t.key: [{k: v for k, v in r.own.items() if type(v) in (str, int) and 1 <= len(str(v)) <= 100}
                                 for r in pool.related((t.key,), parents=True)] for t in clue_targets},
        **({"isolated_probe": asdict(refused.call), "error_code": error} if refused else {}),
    }
    label = contracts.sha256(types.canonical_json_bytes([list(identity), request.rng_seed, clock, variable, policy, fault, info, [asdict(c) for c in calls]]))[:24]
    ws_arg = pool.workspace_path_arg
    member = contracts.CandidateMember(
        label, clock, (), tuple(contracts.TurnGroup(i, (c,)) for i, c in enumerate(calls, 1)), variable,
        contracts.BehaviorDescriptor((), (), "none", None, 0, fault), (), (policy,) if policy else (), role=role,
        expected_status="refused" if refused else "completed", target_entities=tuple(f"{identity[0]}/{r.key}" for r in targets if r.table),
        workspace_paths=tuple(sorted({str(c.arguments[ws_arg]) for c in calls if ws_arg in c.arguments})), expected_policy_id=policy, metadata=info,
    )
    return contracts.CandidateFamily(label, "boundary_twin" if variable else "explore", *identity, request.rng_seed, (member,))

def probe(env: types.Environment, call: contracts.CallStep, clock: str) -> types.ToolObservation:
    env.reset({"clock_utc": clock})
    return env.invoke(call.tool_name, call.arguments)

class ExploreCandidateSource:
    def __init__(self, pool: ProvenanceEntityPool, identity: Identity, *, refill: bool = False) -> None:
        self.pool, self.identity, self.refill = pool, identity, refill
        self.key_probes: Counter[str] = Counter()
    def generate(self, request: SynthesisRequest, public_env_factory: contracts.PublicEnvironmentFactory,
                 rng: random.Random) -> Iterator[contracts.CandidateFamily]:
        pack = self.pool.pack
        tools = [t for t in pack.tools if t.is_write and
                 (not self.refill or not request.target_write_tools or t.name in request.target_write_tools)]
        plans = {t.name: list(operations(self.pool, t, request.rng_seed)) for t in tools}
        successful: list[tuple[ToolContract, Operation, str]] = []
        family = partial(provisional_family, self.pool, self.identity, request)
        default, cap = ceil(cast(float, event_time(pack.clock_utc))), 3 if self.refill else 7
        with closing(public_env_factory("explore")) as env:
            for tool in sorted(tools, key=lambda t: t.name not in request.target_write_tools):
                rng.shuffle(viable := plans[tool.name])
                guards = [p for v, p in tool_guards(pack, tool) if v == CLOCK]
                windows = [time_limits(p.boundary_expression or "") for p in guards]
                lower, passed, refused = max((start for start, _ in windows), default=0), 0, set[str]()
                for op in viable:
                    if passed >= cap and (not guards or refused):
                        break
                    for ts in dict.fromkeys((max(default, op.floor), (op.floor + lower) if op.floor else default)):
                        clock = clock_text(ts)
                        result = probe(env, op.call, clock)
                        if result["ok"]:
                            if passed < cap:
                                passed += 1
                                successful.append((tool, op, clock))
                                if any(token_field(k) for k in op.call.arguments):
                                    self.key_probes["fresh_key:ok"] += 1
                                yield family(clock, (op,))
                                if tool.mutates_workspace_paths and not tool.mutates_tables:
                                    yield family(clock, (replace(op, reads=()),))
                                if tool.mutates_tables and passed <= (1 if self.refill else 3):
                                    readbacks = self.pool.scoped_reads(op.fields | op.call.arguments)
                                    for mode in ("post_commit_drop", "pre_commit_drop"):
                                        yield family(clock, (op,), fault=mode, readbacks=readbacks)
                            break
                        terminal = any(sum(event_time(v) is not None for v in r.own.values()) > 1 for r in op.targets)
                        if result["error"] and (code := result["error"]["code"]) not in refused and ((0, None) not in windows or terminal):
                            if policy := next((p for p in guards if code in p.rule_text), None):
                                refused.add(code)
                                yield family(clock, (), role="must_refuse", fault="must_refuse", refused=op, policy=policy.policy_id, error=code)
                for same in islice(self._pooled(tool), 1 if self.refill else 8):
                    clock = clock_text(max(default, same.floor))
                    if not probe(env, same.call, clock)["ok"]:
                        continue
                    self.key_probes["pooled_replay_same:ok"] += 1
                    yield family(clock, (same,))
                    args = same.call.arguments
                    if change := next(({k: v + 1} for k, v in args.items() if type(v) is int), {}):
                        conflict = replace(same, mode="pooled_replay_conflict", call=replace(same.call, arguments=args | change))
                        result = probe(env, conflict.call, clock)
                        code = result["error"]["code"] if result["error"] else ""
                        if policy := next((p for p in pack.policies if p.policy_id in tool.policy_ids
                                           and code.endswith("_conflict") and code in p.rule_text), None):
                            self.key_probes["pooled_replay_conflict:refused"] += 1
                            yield family(clock, (), role="must_refuse", fault="must_refuse", refused=conflict, policy=policy.policy_id, error=code)
            yield from self._multi(env, successful, tools, request, plans)
    def _pooled(self, tool: ToolContract) -> Iterator[Operation]:
        if not any(token_field(k) for k in required(tool.input_schema)):
            return
        seen: set[bytes] = set()
        for row in (r for r in self.pool.rows.values() if r.table in tool.mutates_tables):
            for _, _, fields in records(row.own, parent=row.fields):
                args = project(tool.input_schema, fields)
                lookup = tuple(c for c in self.pool.scoped_reads(fields) if any(token_field(k) for k in c.arguments))
                if args and lookup and (key := types.canonical_json_bytes(args)) not in seen:
                    seen.add(key)
                    yield Operation(contracts.CallStep(tool.name, args), merge_calls(row.source_trace, lookup), (row,), fields,
                                    ceil(chronology_floor(self.pool, (row,), fields)), "pooled_replay_same")
    def _multi(self, env: types.Environment, successful: list[tuple[ToolContract, Operation, str]], tools: list[ToolContract],
               request: SynthesisRequest, plans: dict[str, list[Operation]]) -> Iterator[contracts.CandidateFamily]:
        emitted, family = set[tuple[str, str, str]](), partial(provisional_family, self.pool, self.identity, request)
        for writer, first, clock in successful:
            if not writer.mutates_tables:
                continue
            obs, prior = probe(env, first.call, clock), first.fields | first.call.arguments
            for follower in tools:
                key = writer.name, follower.name, "producer_consumer"
                if key not in emitted and follower != writer and follower.mutates_tables:
                    for _, _, produced in records(obs["data"]):
                        args = project(follower.input_schema, prior | produced)
                        if args is not None and args.keys() & (produced.keys() - prior.keys()) and env.invoke(follower.name, args)["ok"]:
                            emitted.add(key)
                            yield family(clock, (first, replace(first, call=contracts.CallStep(follower.name, args), reads=(), fields=produced)), role=key[2])
                            probe(env, first.call, clock)
                            break
            if not first.targets:
                continue
            a = first.targets[0]
            siblings = (op for op in plans[writer.name] if op.targets and a.parent_key and a.parent_key == op.targets[0].parent_key)
            for follower, second, _ in [*successful, *((writer, op, clock) for op in siblings)]:
                if not second.targets:
                    continue
                b = second.targets[0]
                insert = b.pk_tuple[0] != second.call.arguments.get(self.pool.workspace_path_arg)
                motif = "sibling_batch" if writer == follower else "cross_plane"
                key = writer.name, follower.name, motif + ("_insert" if motif == "cross_plane" and insert else "")
                if key in emitted or (writer == follower and (a.key == b.key or not a.parent_key or a.parent_key != b.parent_key)) or (
                        writer != follower and (b.table or not follower.mutates_workspace_paths or not (insert or self.pool.linked_document(a, b)))):
                    continue
                if writer != follower and insert:
                    second = replace(second, reads=(), targets=(), floor=first.floor)
                if second.floor <= cast(float, event_time(clock)) and probe(env, first.call, clock)["ok"] and env.invoke(follower.name, second.call.arguments)["ok"]:
                    emitted.add(key)
                    yield family(clock, (first, second), role=motif)
