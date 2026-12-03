"""Run explicit candidate sources, screen whole families, and publish one snapshot."""

import json
import os
import random
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, replace
from itertools import chain, islice
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from foundry_v2.env_gen.loader import LoadedEnvironment, file_sha256
from foundry_v2.env_gen.mechanism_graph import build_static_mechanism_graph, verify_static_rename_invariance
from foundry_v2.task_spec import contracts
from foundry_v2.task_spec.blueprint import SynthesisRequest, TaskBlueprint, compile_blueprint
from foundry_v2.task_spec.screen import DriverFactory, ScreenResult, screen_task
from foundry_v2.types import JSONObject, JSONValue, canonical_json_bytes

from . import diversity
from .admission import Accepted, Compiler, Screener, ground_candidate
from .boundaries import BoundaryCandidateSource
from .explore import CLOCK, ExploreCandidateSource
from .pool import ProvenanceEntityPool, event_time
from .public_env import InvocationBudget, environment_identity, make_public_env_factory, metered_mount
from .topology import Execution, extract_dynamic_topologies, verify_topology_rename_invariance

type Selector = Callable[[Sequence[contracts.CandidateFamily], frozenset[diversity.FactorPair], SynthesisRequest,
                          int, Mapping[str, float]], diversity.Selection]
type Grounder = Callable[[contracts.CandidateFamily, contracts.CandidateMember, LoadedEnvironment, LoadedEnvironment, Compiler, Screener], Accepted]
FILES = ("candidates.jsonl", "candidates_trusted.jsonl", "tasks.jsonl", "boundary_ledger.json",
         "selection_report.json", "topology_report.json", "summary.json")

def verify_snapshot(out: Path, key: str | None = None) -> JSONObject:
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    if (manifest.get("schema_version") != "discovery-snapshot/1" or key is not None and manifest.get("request_sha256") != key
            or manifest.get("sha256") != {name: file_sha256(out / name) for name in FILES}):
        raise ValueError("resume snapshot metadata or SHA-256 mismatch")
    return cast(JSONObject, json.loads((out / "summary.json").read_text(encoding="utf-8")))

def _json(path: Path, data: object) -> None:
    path.write_bytes(canonical_json_bytes(contracts._normalize(data)) + b"\n")

def _screen(bp: TaskBlueprint, loaded: LoadedEnvironment, driver: DriverFactory, prompt: str | None) -> ScreenResult:
    return screen_task(bp, loaded, driver, strict_public_closure=True, system_prompt=prompt)

def _whole(family: contracts.CandidateFamily, members: list[Accepted]) -> bool:
    if family.source_kind != "boundary_twin":
        return bool(members)
    if len(members) != 2:
        return False
    (a, *_), (b, refusal, *_) = sorted(members, key=lambda item: item[0].expected_status)
    probe, field, steps = refusal.isolated_refusal_probe, a.changed_variable, a.turn_groups[-1].calls
    if ((a.role, b.role) != ("just_inside", "must_refuse") or not probe or not field or field != b.changed_variable
            or len(steps) != 1 or steps[0].tool_name != probe.tool_name
            or [g.calls for g in a.turn_groups[:-1]] != [g.calls for g in b.turn_groups]):
        return False
    left, right = steps[0].arguments, probe.arguments
    if field == CLOCK:
        first, second = event_time(a.reset_clock_utc), event_time(b.reset_clock_utc)
        return first is not None and second is not None and abs(first - second) == 1 and left == right
    x, y = left.get(field), right.get(field)
    return (a.reset_clock_utc == b.reset_clock_utc and type(x) in (int, float) and type(y) in (int, float)
            and abs(cast(float, x) - cast(float, y)) == 1 and left | {field: y} == right)

def run_pipeline(loaded: LoadedEnvironment, out: Path, request: SynthesisRequest | None = None, *,
                 sources: Sequence[contracts.CandidateSource] | None = None, selector: Selector = diversity.select_families,
                 grounder: Grounder = ground_candidate, compiler: Compiler = compile_blueprint, screener: Screener = _screen,
                 budget: InvocationBudget | None = None, limit: int = 20, weights: Mapping[str, float] | None = None,
                 resume: bool = False) -> JSONObject:
    request = request or SynthesisRequest()
    if limit < 1 or request.max_candidates < 1:
        raise ValueError("family and candidate limits must be positive")
    budget = budget or InvocationBudget()
    identity, weights = environment_identity(loaded), weights or {}
    key = contracts.sha256(canonical_json_bytes(contracts._normalize(["step2-r4", identity, asdict(request), limit, budget.limit, dict(weights),
        [type(s).__qualname__ for s in sources] if sources is not None else None,
        [getattr(f, "__qualname__", type(f).__qualname__) for f in (selector, grounder, compiler, screener)]])))
    if out.is_dir() and any(out.iterdir()):
        if resume:
            return verify_snapshot(out, key)
        raise FileExistsError(out)
    static, feasible = build_static_mechanism_graph(loaded), diversity.freeze_feasible_factor_pairs(loaded.spec_pack)
    pool = ProvenanceEntityPool(loaded.spec_pack, static.tables)
    explore, boundary = ExploreCandidateSource(pool, identity), BoundaryCandidateSource(pool, identity)
    if built_in := sources is None:
        pool.bootstrap(make_public_env_factory(loaded, budget, phase="pool"))
        sources = (explore, boundary)
    rng = random.Random(request.rng_seed)
    archive, admitted = dict[tuple[object, ...], contracts.CandidateFamily](), dict[str, list[Accepted]]()
    seen_members, attempted, rejected = set[str](), set[str](), Counter[str]()
    def feed(source: contracts.CandidateSource, req: SynthesisRequest, meter: InvocationBudget, *, refill: bool = False) -> None:
        factory = make_public_env_factory(loaded, meter, phase="boundaries" if isinstance(source, BoundaryCandidateSource) else "explore")
        replay, verify = metered_mount(loaded, meter, "replay"), metered_mount(loaded, meter, "verify")
        for family in islice(source.generate(req, factory, rng), min(req.max_candidates, request.max_candidates - len(attempted))):
            if refill and family.family_id in attempted:
                continue
            attempted.add(family.family_id)
            if (family.bundle_digest, family.effective_seed_digest, family.effective_workspace_digest) != identity:
                raise ValueError("candidate environment identity mismatch")
            try:
                batch = [grounder(family, m, replay, verify, compiler, screener) for m in family.members]
                if not _whole(family, batch):
                    raise ValueError("incomplete family or invalid twin")
            except ValueError as exc:
                if meter.exhausted:
                    raise RuntimeError(f"invocation budget exhausted ({meter.limit})") from exc
                rejected[str(exc)] += 1
                continue
            ids = {a[0].member_id for a in batch}
            if family.family_id in admitted or len(ids) != len(batch) or ids & seen_members:
                raise ValueError("duplicate candidate identity")
            seen_members.update(ids)
            family = replace(family, members=tuple(a[0] for a in batch))
            if diversity.factor_pairs(family, loaded.spec_pack) - feasible:
                raise ValueError("admitted factor pairs outside frozen denominator")
            admitted[family.family_id] = batch
            member = family.members[0]
            mode = member.metadata.get("key_mode")
            cell = (family.family_id,) if family.source_kind == "boundary_twin" else (
                member.bd, mode, member.metadata.get("action") if mode != "fresh_key" else None)
            archive[cell] = min(archive.get(cell, family), family,
                                key=lambda f: (sum(len(g.calls) for m in f.members for g in m.turn_groups), f.family_id))
    for source in sources or ():
        feed(source, request, budget)
    candidates = sorted(archive.values(), key=lambda f: f.family_id)
    selection = selector(candidates, feasible, request, limit, weights)
    initial_gaps, remaining = feasible - selection.covered, request.max_candidates - len(attempted)
    if gap_fill_passes := int(bool(built_in and initial_gaps and remaining and budget.total < budget.limit)):
        missing: dict[str, set[str]] = defaultdict(set)
        for axis, value in chain.from_iterable(initial_gaps):
            missing[axis].add(value)
        targeted = replace(request, mode="targeted", max_candidates=min(24, remaining),
                           target_write_tools=tuple(t.name for t in loaded.spec_pack.tools
                               if t.is_write and (t.name in missing["write_tool"] or missing["policy_id"].intersection(t.policy_ids)
                                                  or (missing["workspace_op"] - {"none"} and t.mutates_workspace_paths))),
                           target_policies=tuple(sorted(missing["policy_id"] - {"none"})))
        meter = InvocationBudget(min(3000, budget.limit - budget.total))
        refill_explore = ExploreCandidateSource(pool, identity, refill=True)
        explore_quota = (targeted.max_candidates + 1) // 2
        try:
            feed(refill_explore, replace(targeted, max_candidates=explore_quota), meter, refill=True)
            feed(BoundaryCandidateSource(pool, identity, refill=True),
                 replace(targeted, max_candidates=targeted.max_candidates - explore_quota), meter, refill=True)
        except RuntimeError:
            if not meter.exhausted:
                raise
        budget.by_phase.update(meter.by_phase)
        explore.key_probes.update(refill_explore.key_probes)
        candidates = sorted({f.family_id: f for f in (*archive.values(), *selection.selected)}.values(),
                            key=lambda f: f.family_id)
        revised = diversity.select_families(candidates, feasible, targeted, limit, weights)
        improves = (len(revised.covered), len(revised.selected)) > (len(selection.covered), len(selection.selected))
        selection = revised if improves else replace(selection, reserve=tuple(f for f in candidates if f not in selection.selected))
    chosen = [a for f in selection.selected for a in admitted[f.family_id]]
    tasks = diversity.split_tasks([a[2] for a in chosen], rng_seed=request.rng_seed, dev_ratio=request.dev_ratio,
                                  workspace_reads={a[2].task_id: a[0].workspace_paths for a in chosen})
    split_resources: dict[tuple[str, str], set[str]] = defaultdict(set)
    for (member, *_), task in zip(chosen, tasks, strict=True):
        for kind, names in (("entity", task.primary_entities), ("path", member.workspace_paths), ("family", (task.scenario_family,))):
            for name in names:
                split_resources[kind, name].add(task.split)
    leakage = sum(len(s) > 1 for s in split_resources.values())
    executions = [Execution(a[4], a[1].sql_diff, a[1].workspace_diff,
                            ("time_edge" if a[0].changed_variable == CLOCK else "scalar_edge",) if a[0].changed_variable else ())
                  for f in candidates for a in admitted[f.family_id]]
    topology = verify_topology_rename_invariance(executions) | {"fingerprints": dict(extract_dynamic_topologies(executions)),
        "static_rename": verify_static_rename_invariance(loaded), "static_mechanisms": sorted(map(repr, static.mechanisms))}
    explore_cells = len({m.bd for f in candidates if f.source_kind == "explore" for m in f.members})
    summary: JSONObject = {"domain": loaded.spec_pack.domain_id, "llm_calls": 0, "llm_tokens": 0,
        "invocations": budget.total, "by_phase": {k: v for k, v in budget.by_phase.items()},
        "cells_occupied": explore_cells, "explore_cells_occupied": explore_cells,
        "all_source_cells_occupied": len({m.bd for f in candidates for m in f.members}),
        "selected_families": len(selection.selected), "tasks": len(tasks),
        "boundary_twins": sum(f.source_kind == "boundary_twin" for f in selection.selected),
        "write_tools": cast(list[JSONValue], sorted({t for a in chosen for t, _ in a[0].bd.write_multiset})),
        "coverage": len(selection.covered) / len(feasible) if feasible else 1.0, "split_leakage": leakage,
        "pass_at_k": "unmeasured", "rejections": dict(rejected), "key_probes": dict(explore.key_probes)}
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix=".foundry-discovery-") as temp:
        stage = Path(temp) / "snapshot"
        stage.mkdir()
        contracts.write_artifacts(stage / FILES[0], candidates)
        contracts.write_artifacts(stage / FILES[1], (a[1] for f in candidates for a in admitted[f.family_id]))
        contracts.write_artifacts(stage / FILES[2], tasks)
        selection_report = {"p_feasible": sorted(feasible), "covered": sorted(selection.covered), "split_leakage": leakage,
            "split_scope": "declared targets, modified pre-existing rows, and explicit workspace paths",
            "legacy_signature_coordinate_4": "complexity_tier", "pass_at_k": "unmeasured",
            "initial_gaps": sorted(initial_gaps), "gap_fill_passes": gap_fill_passes, "remaining_gaps": sorted(feasible - selection.covered),
            "selected": [f.family_id for f in selection.selected], "reserve": [f.family_id for f in selection.reserve]}
        for name, payload in zip(FILES[3:], (boundary.ledger, selection_report, topology, summary), strict=True):
            _json(stage / name, payload)
        _json(stage / "manifest.json", {"schema_version": "discovery-snapshot/1", "request_sha256": key,
                                      "sha256": {name: file_sha256(stage / name) for name in FILES}})
        os.rename(stage, out)
    return summary
