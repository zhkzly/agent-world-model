"""Deterministic zero-LLM detached regrade over sealed RunBundles (TaskDataset or frozen clinic_ops)."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from foundry_v2 import snapshot
from foundry_v2.env_gen.loader import LoadedEnvironment
from foundry_v2.episodes import EpisodeRecord, PolicySpec, restore_raw_text
from foundry_v2.run_bundle import (
    LoadedRunBundle,
    RunMeta,
    TrialSplit,
    ledger_to_dicts,
    load_run_bundle,
    sha256_file,
    trial_from_episode,
    write_run_bundle,
)
from foundry_v2.task_spec import blueprint, dataset, replay
from foundry_v2.types import JSONObject, SHA256Digest
from foundry_v2.verifier import TaskSpec

__all__ = ["RegradeDiff", "RegradeReport", "regrade_run_bundle"]


@dataclass(frozen=True, slots=True)
class RegradeDiff:
    trial_index: int
    trial_id: str
    domain_id: str
    task_id: str
    old_disposition: str
    new_disposition: str
    old_reward: float | None
    new_reward: float | None
    old_failure_codes: tuple[str, ...]
    new_failure_codes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RegradeReport:
    source_run_digest: SHA256Digest
    total: int
    regraded: int
    preserved_abstain: int
    matched_original: int
    diffs: tuple[RegradeDiff, ...]
    out_run_digest: SHA256Digest | None = None

    def to_dict(self) -> JSONObject:
        return cast(JSONObject, {
            "source_run_digest": self.source_run_digest,
            "total": self.total,
            "regraded": self.regraded,
            "preserved_abstain": self.preserved_abstain,
            "matched_original": self.matched_original,
            "diff_count": len(self.diffs),
            "diffs": [
                {
                    "trial_index": d.trial_index,
                    "trial_id": d.trial_id,
                    "domain_id": d.domain_id,
                    "task_id": d.task_id,
                    "old_disposition": d.old_disposition,
                    "new_disposition": d.new_disposition,
                    "old_reward": d.old_reward,
                    "new_reward": d.new_reward,
                    "old_failure_codes": list(d.old_failure_codes),
                    "new_failure_codes": list(d.new_failure_codes),
                }
                for d in self.diffs
            ],
            "out_run_digest": self.out_run_digest,
        })


def _verify_base_environments(meta: RunMeta, env_packages: Mapping[str, LoadedEnvironment]) -> None:
    for domain, expected in meta.environments.items():
        if domain not in env_packages:
            raise ValueError(f"missing EnvPackage for domain {domain!r}")
        loaded = env_packages[domain]
        if loaded.verify_bundle() != expected.env_digest:
            raise ValueError(f"{domain}: env_digest mismatch (expected {expected.env_digest})")
        if sha256_file(loaded.seed_db) != expected.seed_digest:
            raise ValueError(f"{domain}: base seed_digest mismatch (expected {expected.seed_digest})")
        ws_digest = snapshot.workspace_digest(loaded.seed_workspace) if loaded.seed_workspace is not None else None
        if ws_digest != expected.workspace_digest:
            raise ValueError(f"{domain}: base workspace_digest mismatch (expected {expected.workspace_digest})")


def _check_trial_identity(
    trial: Mapping[str, Any],
    *,
    task: TaskSpec,
    loaded: LoadedEnvironment,
    effective_seed: Path,
    effective_ws_digest: str | None,
    bp: blueprint.TaskBlueprint | None,
) -> None:
    prov = trial["provenance"]
    if trial["domain_id"] != task.domain_id or trial["bucket"] != task.bucket:
        raise ValueError(f"trial {trial['trial_id']}: domain/bucket mismatch against task")
    if bp is not None and trial.get("split") != bp.split:
        raise ValueError(f"trial {trial['trial_id']}: split mismatch against task ({trial.get('split')!r} != {bp.split!r})")
    if trial["instruction"] != task.instruction:
        raise ValueError(f"trial {trial['trial_id']}: instruction mismatch against task")
    prompt_digest = hashlib.sha256(str(trial["system_prompt"]).encode()).hexdigest()
    if prompt_digest != trial["policy"]["system_prompt_digest"] or prompt_digest != prov["system_prompt_digest"]:
        raise ValueError(f"trial {trial['trial_id']}: system_prompt_digest mismatch")
    if prov["env_digest"] != loaded.verify_bundle():
        raise ValueError(f"trial {trial['trial_id']}: provenance env_digest mismatch")
    seed_digest = sha256_file(effective_seed)
    if prov["seed_digest"] != seed_digest or (bp is not None and bp.seed_digest != seed_digest):
        raise ValueError(f"trial {trial['trial_id']}: effective seed_digest mismatch")
    if prov["workspace_digest"] != effective_ws_digest or (bp is not None and bp.effective_workspace_digest != effective_ws_digest):
        raise ValueError(f"trial {trial['trial_id']}: effective workspace_digest mismatch")


def _check_execution_parity(trial: Mapping[str, Any], replayed: EpisodeRecord) -> None:
    pub = replayed.to_public_view()
    if replayed.disposition == "abstain":
        raise ValueError(f"trial {trial['trial_id']}: scored trial abstained during regrade ({replayed.defect_owner}:{replayed.defect_code})")
    for field in ("reset_observation", "tool_specs", "turns", "tool_parse_errors"):
        if pub[field] != trial[field]:
            raise ValueError(f"trial {trial['trial_id']}: replay execution diverged on {field}")
    if restore_raw_text(pub, "final_text") != restore_raw_text(trial, "final_text"):
        raise ValueError(f"trial {trial['trial_id']}: replay execution diverged on final_text")
    if ledger_to_dicts(replayed.ledger) != trial["ledger"]:
        raise ValueError(f"trial {trial['trial_id']}: replay execution diverged on ledger")


def _preserve_policy(trial: Mapping[str, Any], replayed: EpisodeRecord) -> EpisodeRecord:
    pol = trial["policy"]
    orig_policy = PolicySpec(
        model_id=str(pol["model_id"]),
        driver_id=str(pol["driver_id"]),
        system_prompt_digest=str(pol["system_prompt_digest"]),
        max_turns=int(pol["max_turns"]),
    )
    return replace(replayed, policy=orig_policy)


def regrade_run_bundle(
    run_dir: Path,
    *,
    env_packages: Mapping[str, LoadedEnvironment],
    taskset_dir: Path | None = None,
    task_specs: Mapping[tuple[str, str], TaskSpec] | None = None,
    expected_taskset_digest: SHA256Digest | None = None,
    out_dir: Path | None = None,
) -> RegradeReport:
    """Deterministically replay and regrade a RunBundle with 0 LLM calls, failing closed on any drift."""
    orig: LoadedRunBundle = load_run_bundle(run_dir)
    meta = orig.meta
    _verify_base_environments(meta, env_packages)

    bp_map: dict[tuple[str, str], blueprint.TaskBlueprint] = {}
    if meta.taskset_kind == "task_dataset":
        if taskset_dir is None or task_specs is not None:
            raise ValueError("task_dataset RunBundle requires taskset_dir (and no external task_specs)")
        ds = dataset.load_task_dataset(taskset_dir)
        if meta.taskset_digest != ds.digest:
            raise ValueError(f"taskset_digest mismatch: run has {meta.taskset_digest}, taskset has {ds.digest}")
        bp_map = {(bp.domain_id, bp.task_id): bp for bp in ds.blueprints}
    else:
        if task_specs is None or expected_taskset_digest is None or taskset_dir is not None:
            raise ValueError("clinic_ops_frozen RunBundle requires task_specs and expected_taskset_digest")
        if meta.taskset_digest != expected_taskset_digest:
            raise ValueError(f"clinic_ops freeze digest mismatch: run has {meta.taskset_digest}, expected {expected_taskset_digest}")

    regraded_trials: list[JSONObject] = []
    diffs: list[RegradeDiff] = []
    regraded_count = preserved_abstain = matched_original = 0

    with TemporaryDirectory(prefix="foundry-regrade-") as temp:
        for idx, trial in enumerate(orig.trials):
            key = (str(trial["domain_id"]), str(trial["task_id"]))
            loaded = env_packages[key[0]]
            bp = bp_map.get(key)
            if meta.taskset_kind == "task_dataset":
                if bp is None:
                    raise ValueError(f"trial {trial['trial_id']}: task {key} missing from TaskDataset")
                eff_seed = replay.effective_seed_path(bp, loaded)
                eff_ws = replay.effective_workspace_path(eff_seed, loaded)
                eff_ws_digest = snapshot.workspace_digest(eff_ws) if eff_ws is not None else None
                task = blueprint.compile_blueprint(bp, loaded, effective_seed=eff_seed)
            else:
                assert task_specs is not None
                if key not in task_specs:
                    raise ValueError(f"trial {trial['trial_id']}: task {key} missing from frozen suite")
                task = task_specs[key]
                eff_seed = loaded.seed_db
                eff_ws = loaded.seed_workspace
                eff_ws_digest = snapshot.workspace_digest(eff_ws) if eff_ws is not None else None

            _check_trial_identity(
                trial, task=task, loaded=loaded,
                effective_seed=eff_seed, effective_ws_digest=eff_ws_digest, bp=bp,
            )

            if trial["disposition"] == "abstain" or trial["reward_valid"] is False:
                preserved_abstain += 1
                matched_original += 1
                regraded_trials.append(trial)
                continue

            replayed = replay.run_witness(
                task, loaded, replay.replay_driver(trial), eff_seed, Path(temp) / f"{idx}.db",
                include_outcomes=task.allow_extended_output, system_prompt=str(trial["system_prompt"]),
            )
            _check_execution_parity(trial, replayed)
            preserved = _preserve_policy(trial, replayed)
            new_trial = trial_from_episode(
                preserved,
                trial_index=idx,
                split=cast(TrialSplit, trial["split"]),
                env_digest=loaded.verify_bundle(),
                seed_digest=sha256_file(eff_seed),
                workspace_digest=eff_ws_digest,
            )
            regraded_count += 1
            regraded_trials.append(new_trial)

            old_axes = cast(dict[str, Any], trial.get("axes") or {})
            new_axes = cast(dict[str, Any], new_trial.get("axes") or {})
            old_codes = tuple(str(c) for c in old_axes.get("failure_codes", ()))
            new_codes = tuple(str(c) for c in new_axes.get("failure_codes", ()))
            same = (
                trial["disposition"] == new_trial["disposition"]
                and trial["reward"] == new_trial["reward"]
                and old_axes == new_axes
            )
            if same:
                matched_original += 1
            else:
                diffs.append(RegradeDiff(
                    trial_index=idx,
                    trial_id=str(trial["trial_id"]),
                    domain_id=key[0],
                    task_id=key[1],
                    old_disposition=str(trial["disposition"]),
                    new_disposition=str(new_trial["disposition"]),
                    old_reward=cast(float | None, trial["reward"]),
                    new_reward=cast(float | None, new_trial["reward"]),
                    old_failure_codes=old_codes,
                    new_failure_codes=new_codes,
                ))

    out_digest: SHA256Digest | None = None
    if out_dir is not None:
        out_meta = replace(meta, run_kind="regrade", source_run_digest=orig.digest)
        out_digest = write_run_bundle(out_dir, out_meta, regraded_trials).digest
    return RegradeReport(orig.digest, len(orig.trials), regraded_count, preserved_abstain, matched_original, tuple(diffs), out_digest)
