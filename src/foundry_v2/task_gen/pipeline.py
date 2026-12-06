"""Run explicit candidate sources, screen whole families, and publish a canonical TaskDataset."""

from __future__ import annotations

import json
import os
import random
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, replace
from itertools import chain, islice
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, cast

from foundry_v2.env_gen.loader import LoadedEnvironment, file_sha256
from foundry_v2.env_gen.mechanism_graph import build_static_mechanism_graph, verify_static_rename_invariance
from foundry_v2.episodes import episode_to_messages
from foundry_v2.run_bundle import (
    RunEnvironment,
    RunMeta,
    RunSplit,
    load_run_bundle,
    write_run_bundle,
)
from foundry_v2.task_spec import contracts
from foundry_v2.task_spec.blueprint import SynthesisRequest, TaskBlueprint, compile_blueprint
from foundry_v2.task_spec.dataset import (
    LoadedTaskDataset,
    env_ref_from_loaded,
    load_task_dataset,
    solution_from_episode,
    solution_from_trial,
    write_task_dataset,
)
from foundry_v2.task_spec.replay import effective_workspace_path, seed_override_relpath
from foundry_v2.task_spec.screen import DriverFactory, ScreenResult, screen_task
from foundry_v2.types import JSONObject, JSONValue, canonical_json_bytes

from . import diversity
from .admission import Accepted, Compiler, Screener, ground_candidate
from .boundaries import BoundaryCandidateSource
from .explore import CLOCK, ExploreCandidateSource
from .pool import ProvenanceEntityPool, event_time
from .public_env import InvocationBudget, environment_identity, make_public_env_factory, metered_mount
from .topology import Execution, extract_dynamic_topologies, verify_topology_rename_invariance

if TYPE_CHECKING:
    from .verbalize import JsonBackend

type Selector = Callable[[Sequence[contracts.CandidateFamily], frozenset[diversity.FactorPair], SynthesisRequest,
                          int, Mapping[str, float]], diversity.Selection]
type Grounder = Callable[[contracts.CandidateFamily, contracts.CandidateMember, LoadedEnvironment, LoadedEnvironment, Compiler, Screener], Accepted]

SAMPLER_RESUME_SCHEMA = "sampler-resume/1"
SAMPLER_FILES = ("candidates.jsonl", "candidates_trusted.jsonl", "boundary_ledger.json",
                 "selection_report.json", "topology_report.json", "summary.json")
LIVE_SAMPLER_FILES = ("live_checkpoint.jsonl", "live_report.json", "live_checkpoint.head.json")


def verify_snapshot(out: Path, key: str | None = None) -> JSONObject:
    sampler_dir = out / "sampler"
    manifest = json.loads((sampler_dir / "resume_manifest.json").read_text(encoding="utf-8"))
    live = bool(manifest.get("live"))
    files = SAMPLER_FILES + (LIVE_SAMPLER_FILES if live else ())
    if (manifest.get("schema_version") != SAMPLER_RESUME_SCHEMA
            or key is not None and manifest.get("request_sha256") != key
            or manifest.get("sha256") != {name: file_sha256(sampler_dir / name) for name in files}):
        raise ValueError("resume snapshot metadata or SHA-256 mismatch")
    ds = load_task_dataset(out)
    if manifest.get("taskset_digest") != ds.digest:
        raise ValueError("resume snapshot taskset_digest mismatch")
    if live:
        tr = load_run_bundle(out / "teacher_run")
        if manifest.get("teacher_run_digest") != tr.digest:
            raise ValueError("resume snapshot teacher_run_digest mismatch")
    return cast(JSONObject, json.loads((sampler_dir / "summary.json").read_text(encoding="utf-8")))


def _json(path: Path, data: object) -> None:
    path.write_bytes(canonical_json_bytes(contracts.normalize_json(data)) + b"\n")


def _screen(bp: TaskBlueprint, loaded: LoadedEnvironment, driver: DriverFactory, prompt: str | None) -> ScreenResult:
    return screen_task(bp, loaded, driver, system_prompt=prompt)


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


def _teacher_trials(
    episodes: Sequence[JSONObject],
    tasks: Sequence[TaskBlueprint],
    base_env_digest: str,
) -> list[JSONObject]:
    by_key = {(bp.domain_id, bp.task_id): bp for bp in tasks}
    trials: list[JSONObject] = []
    for idx, ep in enumerate(episodes):
        bp = by_key[(str(ep["domain_id"]), str(ep["task_id"]))]
        ep_id = str(ep["episode_id"])
        pol = cast(dict[str, Any], ep["policy"])
        trials.append(cast(JSONObject, {
            **ep,
            "trial_index": idx,
            "trial_id": f"t{idx:06d}-{ep_id[:16]}",
            "split": bp.split,
            "messages": episode_to_messages(ep),
            "provenance": {
                "env_digest": base_env_digest,
                "seed_digest": bp.seed_digest,
                "workspace_digest": bp.effective_workspace_digest,
                "system_prompt_digest": str(pol["system_prompt_digest"]),
            },
        }))
    return trials


def _publish_snapshot(
    out: Path,
    base_loaded: LoadedEnvironment,
    *,
    candidates: Sequence[contracts.CandidateFamily],
    admitted: Mapping[str, list[Accepted]],
    chosen: Sequence[Accepted],
    tasks: Sequence[TaskBlueprint],
    boundary_ledger: object,
    selection_report: object,
    topology: object,
    summary: JSONObject,
    key: str,
    built_in: bool,
    stream_sha: str,
    live: bool,
    work: Path,
    live_report: Mapping[str, Any],
    episodes: Sequence[JSONObject],
) -> None:
    domain = base_loaded.spec_pack.domain_id
    base_ref = env_ref_from_loaded(base_loaded)
    solutions = [solution_from_trial(ep) for ep in episodes] if live else [solution_from_episode(a[3]) for a in chosen]
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix=".foundry-discovery-") as temp:
        stage = Path(temp) / "snapshot"
        ds = write_task_dataset(
            stage, tasks, environments={domain: base_ref}, sampler_name="v4-discovery",
            solutions=solutions, bundle_dirs={domain: base_loaded.bundle_dir},
        )
        teacher_run_digest: str | None = None
        if live:
            trials = _teacher_trials(episodes, tasks, base_ref.env_digest)
            splits = {bp.split for bp in tasks}
            run_split: RunSplit = "all" if len(splits) > 1 else (cast(RunSplit, next(iter(splits))) if splits else "train")
            pol: dict[str, Any] = cast(dict[str, Any], episodes[0]["policy"]) if episodes else {"model_id": "teacher", "driver_id": "teacher", "max_turns": 8}
            meta = RunMeta(
                "teacher", str(pol["model_id"]), str(pol["driver_id"]), int(pol["max_turns"]),
                run_split, "task_dataset", ds.digest,
                {domain: RunEnvironment(base_ref.env_digest, base_ref.seed_digest, base_loaded.policy_role, base_ref.workspace_digest)},
            )
            teacher_run_digest = write_run_bundle(stage / "teacher_run", meta, trials).digest
        sampler = stage / "sampler"
        sampler.mkdir()
        contracts.write_artifacts(sampler / SAMPLER_FILES[0], candidates)
        contracts.write_artifacts(sampler / SAMPLER_FILES[1], (a[1] for f in candidates for a in admitted[f.family_id]))
        for name, payload in zip(SAMPLER_FILES[2:], (boundary_ledger, selection_report, topology, summary), strict=True):
            _json(sampler / name, payload)
        if live:
            for name in (LIVE_SAMPLER_FILES[0], LIVE_SAMPLER_FILES[2]):
                copyfile(work / name, sampler / name)
            _json(sampler / LIVE_SAMPLER_FILES[1], live_report)
        files = SAMPLER_FILES + (LIVE_SAMPLER_FILES if live else ())
        resume_meta: dict[str, Any] = {
            "schema_version": SAMPLER_RESUME_SCHEMA,
            "live": live,
            "request_sha256": key,
            "taskset_digest": ds.digest,
            "sha256": {name: file_sha256(sampler / name) for name in files},
        }
        if teacher_run_digest is not None:
            resume_meta["teacher_run_digest"] = teacher_run_digest
        if not built_in:
            resume_meta["source_stream_sha256"] = stream_sha
        _json(sampler / "resume_manifest.json", resume_meta)
        os.rename(stage, out)


def _gap_fill(
    loaded: LoadedEnvironment,
    pool: ProvenanceEntityPool,
    identity: tuple[str, str, str],
    request: SynthesisRequest,
    budget: InvocationBudget,
    explore: ExploreCandidateSource,
    archive: Mapping[tuple[object, ...], contracts.CandidateFamily],
    selection: diversity.Selection,
    feasible: frozenset[diversity.FactorPair],
    limit: int,
    remaining: int,
    feed: Callable[..., None],
) -> tuple[list[contracts.CandidateFamily], diversity.Selection]:
    initial_gaps = feasible - selection.covered
    missing: dict[str, set[str]] = defaultdict(set)
    for axis, value in chain.from_iterable(initial_gaps):
        missing[axis].add(value)
    targeted = replace(request, mode="targeted", max_candidates=min(24, remaining),
                       target_write_tools=tuple(t.name for t in loaded.spec_pack.tools
                           if t.is_write and (t.name in missing["write_tool"] or missing["policy_id"].intersection(t.policy_ids)
                                              or (missing["workspace_op"] - {"none"} and t.mutates_workspace_paths))),
                       target_policies=tuple(sorted(missing["policy_id"] - {"none"})))
    meter, refill_explore = InvocationBudget(min(3000, budget.limit - budget.total)), ExploreCandidateSource(pool, identity, refill=True)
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
    candidates = sorted({f.family_id: f for f in (*archive.values(), *selection.selected)}.values(), key=lambda f: f.family_id)
    revised = diversity.select_families(candidates, feasible, targeted, limit, {})
    improves = (len(revised.covered), len(revised.selected)) > (len(selection.covered), len(selection.selected))
    return candidates, revised if improves else replace(selection, reserve=tuple(f for f in candidates if f not in selection.selected))


def run_pipeline(loaded: LoadedEnvironment, out: Path, request: SynthesisRequest | None = None, *,
                 sources: Sequence[contracts.CandidateSource] | None = None, selector: Selector = diversity.select_families,
                 grounder: Grounder = ground_candidate, compiler: Compiler = compile_blueprint, screener: Screener = _screen,
                 budget: InvocationBudget | None = None, limit: int = 20, weights: Mapping[str, float] | None = None,
                 resume: bool = False, verbalizer_backend: JsonBackend | None = None, teacher_factory: DriverFactory | None = None,
                 auditor_backend: JsonBackend | None = None, cache_dir: Path | None = None, max_llm_tokens: int | None = None,
                 check_gateway: bool = True) -> JSONObject:
    request = request or SynthesisRequest()
    if loaded.policy_role == "sealed_ood_eval":
        raise ValueError(f"cannot synthesize tasks for sealed OOD environment {loaded.spec_pack.domain_id!r}")
    if limit < 1 or request.max_candidates < 1:
        raise ValueError("family and candidate limits must be positive")
    budget, base_loaded, override = budget or InvocationBudget(), loaded, None
    if location := request.seed_overrides.get(loaded.spec_pack.domain_id):
        seed = Path(location).resolve()
        override = seed_override_relpath(seed, loaded.bundle_dir)
        loaded = loaded.with_seed(seed, effective_workspace_path(seed, loaded))
    identity, weights = environment_identity(loaded), weights or {}
    key = contracts.sha256(canonical_json_bytes(contracts.normalize_json(["step2-r4", identity, asdict(request), limit, budget.limit, dict(weights),
        [type(s).__qualname__ for s in sources] if sources is not None else None,
        [getattr(f, "__qualname__", type(f).__qualname__) for f in (selector, grounder, compiler, screener)]])))
    work = out.with_name(f".{out.name}.live")
    if live := any((verbalizer_backend, teacher_factory, auditor_backend)):
        from .verbalize import live_request_key, refine_families
        key = live_request_key(key, verbalizer_backend, teacher_factory, auditor_backend, max_llm_tokens, check_gateway)
    snapshot = None
    if out.is_dir() and any(out.iterdir()):
        if not resume:
            raise FileExistsError(out)
        snapshot = verify_snapshot(out, key)
        if sources is None:
            return snapshot
        budget = InvocationBudget(budget.limit)
    static, feasible = build_static_mechanism_graph(loaded), diversity.freeze_feasible_factor_pairs(loaded.spec_pack)
    pool = ProvenanceEntityPool(loaded.spec_pack, static.tables, loaded.capabilities)
    explore, boundary = ExploreCandidateSource(pool, identity), BoundaryCandidateSource(pool, identity)
    if built_in := sources is None:
        pool.bootstrap(make_public_env_factory(loaded, budget, phase="pool"))
        sources = (explore, boundary)
    rng = random.Random(request.rng_seed)
    archive, admitted = dict[tuple[object, ...], contracts.CandidateFamily](), dict[str, list[Accepted]]()
    seen_members, attempted, rejected, stream = set[str](), set[str](), Counter[str](), list[tuple[int, str]]()
    excluded_ids, excluded_entities, excluded_signatures = map(set, (
        request.exclude_task_ids, request.exclude_entities, request.exclude_4d_signatures))

    def feed(source: contracts.CandidateSource, req: SynthesisRequest, meter: InvocationBudget, *, refill: bool = False, slot: int = 0) -> None:
        factory = make_public_env_factory(loaded, meter, phase="boundaries" if isinstance(source, BoundaryCandidateSource) else "explore")
        replay, verify = metered_mount(loaded, meter, "replay"), metered_mount(loaded, meter, "verify")
        for family in islice(source.generate(req, factory, rng), min(req.max_candidates, request.max_candidates - len(attempted))):
            if refill and family.family_id in attempted:
                continue
            attempted.add(family.family_id)
            stream.append((slot, contracts.sha256(contracts.encode_artifact(family).encode())))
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
            if any(bp.task_id in excluded_ids or excluded_entities.intersection((*bp.primary_entities, *member.workspace_paths))
                   or bp.signature_4d in excluded_signatures for member, _, bp, *_ in batch):
                rejected["request:excluded"] += 1
                continue
            ids = {a[0].member_id for a in batch}
            if family.family_id in admitted or len(ids) != len(batch) or ids & seen_members:
                raise ValueError("duplicate candidate identity")
            seen_members.update(ids)
            family = replace(family, members=tuple(a[0] for a in batch))
            if diversity.factor_pairs(family, loaded.spec_pack) - feasible:
                raise ValueError("admitted factor pairs outside frozen denominator")
            admitted[family.family_id] = batch
            member, mode = family.members[0], family.members[0].metadata.get("key_mode")
            cell = (family.family_id,) if family.source_kind == "boundary_twin" else (
                member.bd, mode, member.metadata.get("action") if mode != "fresh_key" else None)
            archive[cell] = min(archive.get(cell, family), family,
                                key=lambda f: (sum(len(g.calls) for m in f.members for g in m.turn_groups), f.family_id))

    for slot, source in enumerate(sources or ()):
        feed(source, request, budget, slot=slot)
    candidates = sorted(archive.values(), key=lambda f: f.family_id)
    stream_sha = "" if built_in else contracts.sha256(canonical_json_bytes(contracts.normalize_json([
        stream, sorted((fid, [(asdict(a[0]), contracts.artifact_payload(a[1]), contracts.artifact_payload(a[2])) for a in b])
                       for fid, b in admitted.items()), budget.total, dict(budget.by_phase), dict(rejected)])))
    if snapshot is not None:
        materialized = "".join(contracts.encode_artifact(family) + "\n" for family in candidates).encode()
        stored = json.loads((out / "sampler" / "resume_manifest.json").read_text(encoding="utf-8")).get("source_stream_sha256")
        if contracts.sha256(materialized) != file_sha256(out / "sampler" / SAMPLER_FILES[0]) or stored != stream_sha:
            raise ValueError("resume snapshot candidate mismatch")
        return snapshot
    selection = selector(candidates, feasible, request, limit, weights)
    initial_gaps, remaining = feasible - selection.covered, request.max_candidates - len(attempted)
    if gap_fill_passes := int(bool(built_in and initial_gaps and remaining and budget.total < budget.limit)):
        candidates, selection = _gap_fill(loaded, pool, identity, request, budget, explore, archive, selection, feasible, limit, remaining, feed)
    rewrites, live_report, episodes = dict[str, str](), dict[str, Any](), list[JSONObject]()
    if live:
        discovery = {"llm_calls": 0, "llm_tokens": 0, "pass_at_k": "unmeasured", "selected_families": len(selection.selected),
                     "tasks": sum(len(f.members) for f in selection.selected), "covered": sorted(selection.covered),
                     "coverage": len(selection.covered) / len(feasible) if feasible else 1.0,
                     "write_tools": sorted({t for f in selection.selected for m in f.members for t, _ in m.bd.write_multiset})}
        selection, rewrites, episodes, live_report = refine_families(
            loaded, selection, admitted, feasible, request, limit, weights, work, request_sha256=key,
            verbalizer_backend=verbalizer_backend, teacher_factory=teacher_factory, auditor_backend=auditor_backend,
            cache_dir=cache_dir or out.parent / ".foundry-live-cache", max_llm_tokens=max_llm_tokens,
            check_gateway=check_gateway, resume=resume)
        live_report["discovery"] = discovery
    chosen = [a for f in selection.selected for a in admitted[f.family_id]]
    blueprints = [replace(bp, instruction=rewrites.get(bp.task_id, bp.instruction), seed_override_path=override)
                  if live or override else bp for _, _, bp, *_ in chosen]
    tasks = diversity.split_tasks(blueprints, rng_seed=request.rng_seed, dev_ratio=request.dev_ratio,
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
    if live:
        usage = live_report["usage"].values()
        summary.update(llm_calls=sum(u["calls"] for u in usage), llm_tokens=sum(u["prompt_tokens"] + u["completion_tokens"] for u in usage),
                       pass_at_k=live_report["pass_at_k"], unmetered=any(u["unmetered"] for u in usage))
    selection_report = {"p_feasible": sorted(feasible), "covered": sorted(selection.covered), "split_leakage": leakage,
        "split_scope": "declared targets, modified pre-existing rows, and explicit workspace paths",
        "legacy_signature_coordinate_4": "complexity_tier", "pass_at_k": summary["pass_at_k"],
        "initial_gaps": sorted(initial_gaps), "gap_fill_passes": gap_fill_passes, "remaining_gaps": sorted(feasible - selection.covered),
        "selected": [f.family_id for f in selection.selected], "reserve": [f.family_id for f in selection.reserve]}
    _publish_snapshot(out, base_loaded, candidates=candidates, admitted=admitted, chosen=chosen, tasks=tasks,
                      boundary_ledger=boundary.ledger, selection_report=selection_report, topology=topology,
                      summary=summary, key=key, built_in=built_in, stream_sha=stream_sha, live=live,
                      work=work, live_report=live_report, episodes=episodes)
    return summary


def default_task_sampler(loaded: LoadedEnvironment, out_dir: Path, request: SynthesisRequest) -> LoadedTaskDataset:
    """Built-in TaskSampler implementation delegating to run_pipeline and returning the sealed TaskDataset."""
    run_pipeline(loaded, out_dir, request)
    return load_task_dataset(out_dir)
