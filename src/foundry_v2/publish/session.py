"""Thread-safe zero-GPU pull-mode TaskSessionPool with C-07/C-08 guards and RunBundle recording."""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, cast

from foundry_v2 import snapshot
from foundry_v2.env_gen.loader import LoadedEnvironment, episode_workspace, load_env_package
from foundry_v2.episodes import DefectOwner, EpisodeRecord, FailureCode, RewardDisposition
from foundry_v2.publish.guards import SEALED_OOD_DOMAINS
from foundry_v2.run_bundle import (
    LoadedRunBundle,
    RunBundleWriter,
    RunEnvironment,
    RunKind,
    RunMeta,
    RunSplit,
    TasksetKind,
    TrialSplit,
    reject_symlink,
    sha256_file,
)
from foundry_v2.runner import DriverCall, EpisodeSession, SessionReset, StepResult
from foundry_v2.task_spec.blueprint import TaskBlueprint, compile_blueprint
from foundry_v2.task_spec.dataset import PublicTask, load_task_dataset
from foundry_v2.task_spec.replay import effective_seed_path, effective_workspace_path
from foundry_v2.task_spec.screen import check_static
from foundry_v2.types import JSONObject, SHA256Digest
from foundry_v2.verifier import TaskSpec

SessionPurpose = Literal["train", "eval"]


@dataclass(frozen=True, slots=True)
class SessionVerdict:
    instance_id: str
    domain_id: str
    task_id: str
    split: TrialSplit
    disposition: RewardDisposition
    reward: float | None
    reward_valid: bool
    failure_codes: tuple[FailureCode, ...]
    axes: JSONObject | None
    defect_owner: DefectOwner | None
    defect_code: str | None
    record: EpisodeRecord


@dataclass(frozen=True, slots=True)
class _TaskEntry:
    domain_id: str
    task_id: str
    split: TrialSplit
    loaded: LoadedEnvironment
    blueprint: TaskBlueprint | None = None
    task_spec: TaskSpec | None = None


@dataclass(slots=True)
class _InstanceState:
    lock: threading.Lock
    entry: _TaskEntry
    temp_dir: TemporaryDirectory[str]
    session: EpisodeSession
    eff_seed: Path
    eff_ws_digest: SHA256Digest | None
    finalized: bool = False
    released: bool = False


class TaskSessionPool:
    """Thread-safe pull-mode session pool managing isolated workspaces and optional RunBundle recording."""

    def __init__(
        self,
        *,
        purpose: SessionPurpose,
        taskset_kind: TasksetKind,
        taskset_digest: SHA256Digest,
        split: RunSplit,
        max_turns: int,
        model_id: str,
        driver_id: str,
        entries: Sequence[_TaskEntry],
        public_tasks: Sequence[PublicTask] = (),
        writer: RunBundleWriter | None = None,
        owned_temp: TemporaryDirectory[str] | None = None,
    ) -> None:
        self.purpose, self.taskset_kind, self.taskset_digest, self.split = purpose, taskset_kind, taskset_digest, split
        self.max_turns, self.model_id, self.driver_id = max_turns, model_id, driver_id
        self.public_tasks = tuple(public_tasks)
        self._tasks = {(e.domain_id, e.task_id): e for e in entries}
        self._order = tuple(self._tasks)
        self._writer, self._owned_temp = writer, owned_temp
        self._lock, self._closed = threading.Lock(), False
        self._instances: dict[str, _InstanceState | None] = {}

    def __enter__(self) -> TaskSessionPool:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def task_keys(self) -> tuple[tuple[str, str], ...]:
        return self._order

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for state in self._instances.values() if state is not None)

    def _get_live_state(self, instance_id: str) -> _InstanceState:
        with self._lock:
            state = self._instances.get(instance_id)
        if state is None:
            raise KeyError(f"unknown or initializing instance_id: {instance_id!r}")
        return state

    def instance_turn_index(self, instance_id: str) -> int:
        state = self._get_live_state(instance_id)
        with state.lock:
            if state.released:
                raise KeyError(f"instance_id was released: {instance_id!r}")
            return state.session.turn_index

    def _build_session(self, entry: _TaskEntry, tmp_root: Path) -> tuple[EpisodeSession, Path, SHA256Digest | None]:
        loaded = entry.loaded
        if entry.blueprint is not None:
            bp = entry.blueprint
            eff_seed = effective_seed_path(bp, loaded)
            if reason := check_static(bp, loaded, eff_seed):
                raise ValueError(f"task {bp.task_id}: {reason}")
            eff_ws = effective_workspace_path(eff_seed, loaded)
            clock = cast(str | None, (bp.reset_start or {}).get("clock_utc"))
            task = compile_blueprint(bp, loaded, effective_seed=eff_seed)
        else:
            assert entry.task_spec is not None
            task, eff_seed, eff_ws = entry.task_spec, loaded.seed_db, loaded.seed_workspace
            clock = cast(str | None, (task.reset_start or {}).get("clock_utc"))
        eff_ws_digest = snapshot.workspace_digest(eff_ws) if eff_ws is not None else None
        final_db = tmp_root / "final.db"
        final_ws = episode_workspace(final_db) if eff_ws is not None else None
        session = EpisodeSession(
            env=loaded.env_factory(final_db, seed_override=eff_seed),
            write_tools=loaded.write_tools,
            task=task,
            seed_db=eff_seed,
            final_db=final_db,
            primary_keys=loaded.primary_keys,
            policy_doc=loaded.spec_pack.policy_text(clock),
            model_id=self.model_id,
            driver_id=self.driver_id,
            max_turns=self.max_turns,
            seed_workspace=eff_ws,
            final_workspace=final_ws,
            include_outcomes=task.allow_extended_output,
        )
        return session, eff_seed, eff_ws_digest

    def create(
        self,
        instance_id: str,
        *,
        domain_id: str,
        task_id: str,
        expected_taskset_digest: str | None = None,
    ) -> SessionReset:
        if not isinstance(instance_id, str) or not instance_id:
            raise ValueError("instance_id must be a non-empty string")
        if expected_taskset_digest is not None and expected_taskset_digest != self.taskset_digest:
            raise ValueError(f"taskset_digest mismatch: expected {expected_taskset_digest!r}, pool has {self.taskset_digest!r}")
        entry = self._tasks.get((domain_id, task_id))
        if entry is None:
            raise KeyError(f"task ({domain_id!r}, {task_id!r}) not available in pool split={self.split!r}")
        with self._lock:
            if self._closed:
                raise RuntimeError("TaskSessionPool is closed")
            if instance_id in self._instances:
                raise ValueError(f"instance_id already exists: {instance_id!r}")
            self._instances[instance_id] = None

        tmp: TemporaryDirectory[str] | None = None
        session: EpisodeSession | None = None
        committed = False
        try:
            tmp = TemporaryDirectory(prefix="foundry-session-")
            session, eff_seed, eff_ws_digest = self._build_session(entry, Path(tmp.name))
            reset_info = session.reset()
            state = _InstanceState(threading.Lock(), entry, tmp, session, eff_seed, eff_ws_digest)
            with self._lock:
                if self._closed:
                    self._instances.pop(instance_id, None)
                    raise RuntimeError("TaskSessionPool closed during create()")
                self._instances[instance_id] = state
                committed = True
            return reset_info
        except BaseException:
            if not committed:
                with self._lock:
                    if self._instances.get(instance_id) is None:
                        self._instances.pop(instance_id, None)
                if session is not None:
                    session.close()
                if tmp is not None:
                    tmp.cleanup()
            raise

    def step(
        self,
        instance_id: str,
        calls: Sequence[DriverCall],
        *,
        assistant_text: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        metered: bool = True,
    ) -> StepResult:
        state = self._get_live_state(instance_id)
        with state.lock:
            if state.released or state.finalized:
                raise RuntimeError(f"instance {instance_id!r} is finalized or released")
            return state.session.step(
                calls, assistant_text=assistant_text, prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens, metered=metered,
            )

    def _finalize_instance(self, instance_id: str, finalize: Callable[[EpisodeSession], EpisodeRecord]) -> SessionVerdict:
        state = self._get_live_state(instance_id)
        with state.lock:
            if state.released or state.finalized:
                raise RuntimeError(f"instance {instance_id!r} is already finalized or released")
            rec = finalize(state.session)
            state.finalized = True
            if self._writer is not None:
                with self._lock:
                    self._writer.append_episode(
                        rec, split=state.entry.split, env_digest=state.entry.loaded.verify_bundle(),
                        seed_digest=sha256_file(state.eff_seed), workspace_digest=state.eff_ws_digest,
                    )
        pub_axes = cast(JSONObject | None, rec.to_public_view()["axes"])
        codes = rec.axes.failure_codes if rec.axes is not None else ()
        return SessionVerdict(
            instance_id, rec.domain_id, rec.task_id, state.entry.split, rec.disposition,
            rec.reward, rec.reward_valid, codes, pub_axes, rec.defect_owner, rec.defect_code, rec,
        )

    def finish(
        self,
        instance_id: str,
        final_text: str | None = None,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        metered: bool = True,
    ) -> SessionVerdict:
        return self._finalize_instance(
            instance_id,
            lambda s: s.finish(final_text, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, metered=metered),
        )

    def abstain(
        self,
        instance_id: str,
        defect_owner: DefectOwner,
        defect_code: str | None = None,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        metered: bool = True,
    ) -> SessionVerdict:
        return self._finalize_instance(
            instance_id,
            lambda s: s.abstain(defect_owner, defect_code, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, metered=metered),
        )

    @staticmethod
    def _release_state(state: _InstanceState) -> None:
        with state.lock:
            state.released = True
            try:
                state.session.close()
            finally:
                state.temp_dir.cleanup()

    def release(self, instance_id: str) -> None:
        with self._lock:
            if instance_id not in self._instances:
                return
            if self._instances[instance_id] is None:
                raise RuntimeError(f"instance {instance_id!r} is still initializing")
            state = self._instances.pop(instance_id)
        assert state is not None
        self._release_state(state)

    def seal_run(self) -> LoadedRunBundle | None:
        with self._lock:
            return self._writer.seal() if self._writer is not None else None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            live_keys = [k for k, v in self._instances.items() if v is not None]
            states = [cast(_InstanceState, self._instances.pop(k)) for k in live_keys]
            owned_temp, self._owned_temp = self._owned_temp, None
        for state in states:
            self._release_state(state)
        if owned_temp is not None:
            owned_temp.cleanup()


def _mount_bundles(bundle_paths: Sequence[Path], *, allow_sealed_ood: bool = False) -> dict[str, LoadedEnvironment]:
    if not bundle_paths:
        raise ValueError("open_task_session_pool requires at least one EnvPackage bundle path")
    mounted: dict[str, LoadedEnvironment] = {}
    for path in bundle_paths:
        loaded = load_env_package(path)
        domain = loaded.spec_pack.domain_id
        if domain in mounted:
            raise ValueError(f"duplicate EnvPackage mounted for domain {domain!r}")
        if domain in SEALED_OOD_DOMAINS or (loaded.policy_role == "sealed_ood_eval") != allow_sealed_ood:
            raise ValueError(f"sealed_ood policy_role {loaded.policy_role!r} disallowed for domain {domain!r}")
        mounted[domain] = loaded
    return mounted


def open_task_session_pool(
    taskset_dir: Path,
    bundle_paths: Sequence[Path],
    *,
    purpose: SessionPurpose = "train",
    split: RunSplit | None = None,
    max_turns: int = 12,
    model_id: str = "external",
    driver_id: str = "pull_session",
    out_run_dir: Path | None = None,
    run_kind: RunKind | None = None,
    resume: bool = False,
    adapter: str | None = None,
    adapter_sha256: SHA256Digest | None = None,
    do_sample: bool | None = None,
    max_tokens: int | None = None,
) -> TaskSessionPool:
    """Open a pull-mode TaskSessionPool over a verified TaskDataset with strict C-08 isolation."""
    if purpose not in ("train", "eval"):
        raise ValueError(f"unsupported session pool purpose: {purpose!r}")
    if max_turns < 1:
        raise ValueError("max_turns must be >= 1")
    active_split: RunSplit = split if split is not None else ("train" if purpose == "train" else "dev_holdout")
    if purpose == "train" and active_split != "train":
        raise ValueError(f"purpose='train' strictly requires split='train', got {active_split!r}")
    if active_split not in ("train", "dev_holdout", "sealed_ood", "all"):
        raise ValueError(f"TaskDataset session pool does not accept split={active_split!r}")
    if active_split == "sealed_ood" and run_kind not in (None, "eval", "regrade"):
        raise ValueError(f"sealed_ood session pool requires run_kind in ('eval', 'regrade'), got {run_kind!r}")
    if out_run_dir is not None:
        reject_symlink(out_run_dir, "out_run_dir")

    dataset = load_task_dataset(taskset_dir)
    if any(dom in SEALED_OOD_DOMAINS for dom in dataset.meta.environments):
        raise ValueError("sealed_ood domains are forbidden inside TaskDataset session pools")
    if ("sealed_ood" in dataset.meta.splits) != (active_split == "sealed_ood"):
        raise ValueError("sealed_ood TaskDataset strictly requires split='sealed_ood'")
    mounted = _mount_bundles(bundle_paths, allow_sealed_ood=(active_split == "sealed_ood"))
    selected_bps = [bp for bp in dataset.blueprints if active_split == "all" or bp.split == active_split]
    selected_pubs = [pub for pub in dataset.public_tasks if active_split == "all" or pub.split == active_split]
    if not selected_bps:
        raise ValueError(f"TaskDataset contains 0 tasks for split={active_split!r}")

    active_domains = {bp.domain_id for bp in selected_bps}
    run_envs: dict[str, RunEnvironment] = {}
    for dom in sorted(active_domains):
        if dom not in mounted:
            raise ValueError(f"missing mounted EnvPackage for domain {dom!r}")
        loaded = mounted[dom]
        ref = dataset.meta.environments[dom]
        ws_digest = snapshot.workspace_digest(loaded.seed_workspace) if loaded.seed_workspace is not None else None
        if loaded.verify_bundle() != ref.env_digest or sha256_file(loaded.seed_db) != ref.seed_digest or ws_digest != ref.workspace_digest:
            raise ValueError(f"{dom}: mounted EnvPackage digests disagree with TaskDataset")
        run_envs[dom] = RunEnvironment(ref.env_digest, ref.seed_digest, loaded.policy_role, ref.workspace_digest)

    writer = (
        RunBundleWriter(
            out_run_dir,
            RunMeta(
                run_kind if run_kind is not None else ("grpo_rollout" if purpose == "train" else "eval"),
                model_id, driver_id, max_turns, active_split, "task_dataset", dataset.digest, run_envs,
                adapter=adapter, adapter_sha256=adapter_sha256, do_sample=do_sample, max_tokens=max_tokens,
            ),
            resume=resume,
        )
        if out_run_dir is not None else None
    )

    entries = [
        _TaskEntry(bp.domain_id, bp.task_id, bp.split, mounted[bp.domain_id], blueprint=bp)
        for bp in selected_bps
    ]
    return TaskSessionPool(
        purpose=purpose, taskset_kind="task_dataset", taskset_digest=dataset.digest, split=active_split,
        max_turns=max_turns, model_id=model_id, driver_id=driver_id, entries=entries,
        public_tasks=selected_pubs, writer=writer,
    )


def open_clinic_session_pool(
    *,
    bench_dir: Path | None = None,
    max_turns: int = 12,
    model_id: str = "external",
    driver_id: str = "pull_session",
    out_run_dir: Path | None = None,
    run_kind: RunKind = "eval",
    resume: bool = False,
    adapter: str | None = None,
    adapter_sha256: SHA256Digest | None = None,
    do_sample: bool | None = None,
    max_tokens: int | None = None,
) -> TaskSessionPool:
    """Open an eval-only pull-mode TaskSessionPool over frozen benchmarks/clinic_ops (C-02)."""
    if max_turns < 1:
        raise ValueError("max_turns must be >= 1")
    if out_run_dir is not None:
        reject_symlink(out_run_dir, "out_run_dir")
    from foundry_v2.env_gen.clinic_adapter import (
        clinic_taskset_digest,
        default_clinic_bench_dir,
        load_clinic_env_package,
        load_clinic_suite,
    )

    target = default_clinic_bench_dir() if bench_dir is None else bench_dir
    owned_temp = TemporaryDirectory(prefix="foundry-clinic-pool-")
    try:
        loaded = load_clinic_env_package(target, seed_db=Path(owned_temp.name) / "clinic_seed.db")
        suite = load_clinic_suite(target)
        digest = clinic_taskset_digest(target)
        writer: RunBundleWriter | None = None
        if out_run_dir is not None:
            env_ref = RunEnvironment(loaded.verify_bundle(), sha256_file(loaded.seed_db), "sealed_ood_eval", None)
            meta = RunMeta(
                run_kind, model_id, driver_id, max_turns, "sealed_ood", "clinic_ops_frozen", digest,
                {loaded.spec_pack.domain_id: env_ref},
                adapter=adapter, adapter_sha256=adapter_sha256, do_sample=do_sample, max_tokens=max_tokens,
            )
            writer = RunBundleWriter(out_run_dir, meta, resume=resume)
        entries = [_TaskEntry(t.domain_id, t.task_id, "sealed_ood", loaded, task_spec=t) for t in suite]
        return TaskSessionPool(
            purpose="eval", taskset_kind="clinic_ops_frozen", taskset_digest=digest, split="sealed_ood",
            max_turns=max_turns, model_id=model_id, driver_id=driver_id, entries=entries,
            writer=writer, owned_temp=owned_temp,
        )
    except BaseException:
        owned_temp.cleanup()
        raise


__all__ = [
    "SessionPurpose",
    "SessionVerdict",
    "TaskSessionPool",
    "open_clinic_session_pool",
    "open_task_session_pool",
]
