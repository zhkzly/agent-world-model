"""M4 Acceptance Tests: Push/Pull EpisodeSession parity, TaskSessionPool concurrency/C-07/C-08, and verl interop."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from foundry_v2 import EpisodeSession, SessionReset, StepResult
from foundry_v2.env_gen.clinic_adapter import default_clinic_bench_dir, load_clinic_env_package, load_clinic_suite
from foundry_v2.env_gen.loader import LoadedEnvironment, episode_workspace, load_env_package
from foundry_v2.episodes import EpisodeRecord, TurnCall
from foundry_v2.eval import ArmInput, build_scorecard
from foundry_v2.proxy import LedgerEntry
from foundry_v2.publish import (
    VERL_PROMPT_SCHEMA_VERSION,
    FoundryVerlAdapter,
    export_verl_prompts,
    open_clinic_session_pool,
    open_task_session_pool,
    publish_dataset,
    verify_derived_dataset,
)
from foundry_v2.run_bundle import ledger_to_dicts
from foundry_v2.runner import DriverCall, DriverDecision, PolicyDriver, ScriptedDriver, run_episode
from foundry_v2.task_spec import compile_blueprint, env_ref_from_loaded, regrade_run_bundle, write_task_dataset
from foundry_v2.task_spec.replay import effective_seed_path, effective_workspace_path
from foundry_v2.types import EnvironmentRuntimeError, JSONObject, JSONValue, ToolObservation, ToolSpec
from test_clinic_suite_and_runner import _public_policy_solver
from test_m2_taskset_runbundle_regrade import FORBIDDEN_PUBLIC_KEYS
from test_publish_and_eval import CharTokenizer
from test_task_blueprint_and_mutations import ARGS, FIND, answer, blueprint, call, make_bundle
from test_v3_phase3_long_horizon import DOC, _workspace_blueprint, _workspace_bundle

ROOT = Path(__file__).resolve().parents[1]


def _drive_pull(session: EpisodeSession, driver: PolicyDriver) -> EpisodeRecord:
    """Drive a pull-mode EpisodeSession using the same PolicyDriver decisions as push-mode run_episode."""
    info = session.reset()
    assert isinstance(info, SessionReset)
    if not info.ok:
        driver.close()
        return session.finish()
    driver.start(info.system_prompt, info.instruction, info.reset_observation, info.tools)
    prior: tuple[TurnCall, ...] = ()
    try:
        while not session.done:
            dec = driver.next_decision(prior)
            if dec.defect_owner is not None:
                return session.abstain(
                    dec.defect_owner, dec.defect_code,
                    prompt_tokens=dec.prompt_tokens, completion_tokens=dec.completion_tokens, metered=dec.metered,
                )
            if not dec.calls:
                return session.finish(
                    dec.final_text,
                    prompt_tokens=dec.prompt_tokens, completion_tokens=dec.completion_tokens, metered=dec.metered,
                )
            res = session.step(
                dec.calls, assistant_text=dec.assistant_text,
                prompt_tokens=dec.prompt_tokens, completion_tokens=dec.completion_tokens, metered=dec.metered,
            )
            assert isinstance(res, StepResult)
            prior = res.calls
        return session.finish()
    finally:
        driver.close()


def _assert_bit_for_bit_parity(push_rec: EpisodeRecord, pull_rec: EpisodeRecord) -> None:
    assert pull_rec.to_public_view() == push_rec.to_public_view()
    assert ledger_to_dicts(pull_rec.ledger) == ledger_to_dicts(push_rec.ledger)
    assert pull_rec.axes == push_rec.axes
    assert pull_rec.disposition == push_rec.disposition
    assert pull_rec.reward == push_rec.reward
    assert pull_rec.reward_valid == push_rec.reward_valid
    assert pull_rec.defect_owner == push_rec.defect_owner
    assert pull_rec.defect_code == push_rec.defect_code
    assert pull_rec.max_tokens_seen == push_rec.max_tokens_seen
    assert pull_rec.unmetered == push_rec.unmetered
    assert pull_rec.tool_parse_errors == push_rec.tool_parse_errors


# ---------------------------------------------------------------------------
# AC #1: Bit-for-bit Push/Pull Parity (2-plane TaskDataset + clinic_ops) & Lifecycle Guards
# ---------------------------------------------------------------------------
def test_ac1_push_pull_bit_for_bit_parity_on_two_plane_and_faults(tmp_path: Path) -> None:
    # 1. Two-plane SQLite + workspace EnvPackage parity
    ws_loaded = _workspace_bundle(tmp_path / "ws_env")
    ws_bp = _workspace_blueprint(ws_loaded)
    ws_seed = effective_seed_path(ws_bp, ws_loaded)
    ws_eff = effective_workspace_path(ws_seed, ws_loaded)
    assert ws_eff is not None
    ws_task = compile_blueprint(ws_bp, ws_loaded, effective_seed=ws_seed)
    ws_policy = ws_loaded.spec_pack.policy_text(ws_bp.reset_start["clock_utc"] if ws_bp.reset_start else None)

    ws_steps = [
        call("list_slots", {}, 0),
        call("write_note", DOC, 1),
        call("reserve", ARGS, 2),
        DriverDecision(final_text=answer().final_text, prompt_tokens=120, completion_tokens=45),
    ]
    push_db, pull_db = tmp_path / "ws_push.db", tmp_path / "ws_pull.db"
    push_ledger: list[LedgerEntry] = []
    pull_ledger: list[LedgerEntry] = []
    push_rec = run_episode(
        env=ws_loaded.env_factory(push_db, seed_override=ws_seed), write_tools=ws_loaded.write_tools,
        task=ws_task, driver=ScriptedDriver(ws_steps, model_id="m", max_turns=8),
        seed_db=ws_seed, final_db=push_db, primary_keys=ws_loaded.primary_keys, policy_doc=ws_policy,
        ledger_sink=push_ledger, seed_workspace=ws_eff, final_workspace=episode_workspace(push_db),
        include_outcomes=ws_task.allow_extended_output,
    )
    with EpisodeSession(
        env=ws_loaded.env_factory(pull_db, seed_override=ws_seed), write_tools=ws_loaded.write_tools,
        task=ws_task, seed_db=ws_seed, final_db=pull_db, primary_keys=ws_loaded.primary_keys, policy_doc=ws_policy,
        model_id="m", driver_id="scripted", max_turns=8, ledger_sink=pull_ledger,
        seed_workspace=ws_eff, final_workspace=episode_workspace(pull_db),
        include_outcomes=ws_task.allow_extended_output,
    ) as session:
        pull_rec = _drive_pull(session, ScriptedDriver(ws_steps, model_id="m", max_turns=8))
    _assert_bit_for_bit_parity(push_rec, pull_rec)
    assert push_ledger == pull_ledger
    assert push_rec.disposition == "verified_success" and push_rec.reward == 1.0

    # 2. Fault injection scenarios: post_commit_drop, retry_same_turn, malformed write JSON, max_turns, provider abstain
    loaded = make_bundle(tmp_path / "env")
    scenarios: list[tuple[str, Any, list[DriverDecision], int]] = [
        (
            "post_commit_drop_ok",
            blueprint(loaded, mode="post_commit_drop"),
            [call("list_slots", {}, 0), call("reserve", ARGS, 1), call("get_hold", FIND, 2), answer()],
            6,
        ),
        (
            "retry_same_turn_fail",
            blueprint(loaded, mode="pre_commit_drop"),
            [
                call("list_slots", {}, 0),
                call("reserve", ARGS, 1),
                DriverDecision(calls=(DriverCall("c2", "get_hold", FIND), DriverCall("c3", "reserve", ARGS))),
                answer(),
            ],
            6,
        ),
        (
            "malformed_write_json",
            blueprint(loaded, mode="normal_write"),
            [
                call("list_slots", {}, 0),
                DriverDecision(calls=(DriverCall("c1", "reserve", "{bad json"),)),
                call("reserve", ARGS, 2),
                answer(),
            ],
            6,
        ),
        (
            "max_turns_exhausted",
            blueprint(loaded, mode="normal_write"),
            [call("list_slots", {}, 0), call("list_slots", {}, 1)],
            2,
        ),
        (
            "provider_abstain",
            blueprint(loaded, mode="normal_write"),
            [
                call("list_slots", {}, 0),
                DriverDecision(defect_owner="provider", defect_code="rate_limit", prompt_tokens=77, completion_tokens=0, metered=False),
            ],
            6,
        ),
    ]
    for name, bp, steps, max_turns in scenarios:
        task = compile_blueprint(bp, loaded)
        pdoc = loaded.spec_pack.policy_text(bp.reset_start["clock_utc"] if bp.reset_start else None)
        db_a, db_b = tmp_path / f"{name}_push.db", tmp_path / f"{name}_pull.db"
        rec_a = run_episode(
            env=loaded.env_factory(db_a), write_tools=loaded.write_tools, task=task,
            driver=ScriptedDriver(steps, model_id="m", max_turns=max_turns),
            seed_db=loaded.seed_db, final_db=db_a, primary_keys=loaded.primary_keys, policy_doc=pdoc,
        )
        with EpisodeSession(
            env=loaded.env_factory(db_b), write_tools=loaded.write_tools, task=task,
            seed_db=loaded.seed_db, final_db=db_b, primary_keys=loaded.primary_keys, policy_doc=pdoc,
            model_id="m", driver_id="scripted", max_turns=max_turns,
        ) as session:
            rec_b = _drive_pull(session, ScriptedDriver(steps, model_id="m", max_turns=max_turns))
        _assert_bit_for_bit_parity(rec_a, rec_b)
        if name == "retry_same_turn_fail":
            assert rec_b.axes is not None and "retry_same_turn" in rec_b.axes.failure_codes
        elif name == "malformed_write_json":
            assert rec_b.tool_parse_errors == 1 and rec_b.disposition == "verified_failure"
        elif name == "max_turns_exhausted":
            assert len(rec_b.turns) == 2 and rec_b.final_text is None
        elif name == "provider_abstain":
            assert rec_b.disposition == "abstain" and rec_b.reward is None and rec_b.unmetered is True


def test_ac1_push_pull_defects_driver_close_and_lifecycle_guards(tmp_path: Path) -> None:
    loaded = make_bundle(tmp_path / "env")
    bp = blueprint(loaded, mode="normal_write")
    task = compile_blueprint(bp, loaded)
    pdoc = loaded.spec_pack.policy_text(bp.reset_start["clock_utc"] if bp.reset_start else None)

    class _ExplodingEnv:
        def __init__(self, *, fail_on: str) -> None:
            self._fail_on = fail_on
            self.closed = False

        def reset(self, _start: JSONObject | None = None) -> JSONValue:
            if self._fail_on == "reset":
                raise EnvironmentRuntimeError("reset_boom")
            return {"clock_utc": bp.reset_start["clock_utc"]} if bp.reset_start else {}

        def tools(self) -> tuple[ToolSpec, ...]:
            return (
                {"name": "list_slots", "description": "list", "input_schema": {"type": "object"}, "output_schema": {"type": "object"}},
            )

        def invoke(self, _name: str, _args: JSONObject) -> ToolObservation:
            raise EnvironmentRuntimeError("invoke_boom")

        def close(self) -> None:
            self.closed = True

    # Reset defect parity + abstain preserves original defect_owner
    env_push = _ExplodingEnv(fail_on="reset")
    env_pull = _ExplodingEnv(fail_on="reset")
    push_reset_err = run_episode(
        env=env_push, write_tools=loaded.write_tools, task=task,
        driver=ScriptedDriver([answer()], model_id="m", max_turns=4),
        seed_db=loaded.seed_db, final_db=tmp_path / "r1.db", primary_keys=loaded.primary_keys, policy_doc=pdoc,
    )
    with EpisodeSession(
        env=env_pull, write_tools=loaded.write_tools, task=task,
        seed_db=loaded.seed_db, final_db=tmp_path / "r2.db", primary_keys=loaded.primary_keys, policy_doc=pdoc,
        model_id="m", driver_id="scripted", max_turns=4,
    ) as session:
        info = session.reset()
        assert not info.ok and info.done and info.defect_owner == "environment" and "reset_boom" in (info.defect_code or "")
        assert env_pull.closed
        assert len(info.tools) == 1
        with pytest.raises(RuntimeError):
            session.step((DriverCall("c1", "list_slots", {}),))
        # Calling abstain() after a reset defect must preserve original environment defect!
        pull_reset_err = session.abstain("infrastructure", "external_abort")
    _assert_bit_for_bit_parity(push_reset_err, pull_reset_err)

    # Step defect parity
    env_sp_push = _ExplodingEnv(fail_on="invoke")
    env_sp_pull = _ExplodingEnv(fail_on="invoke")
    push_step_err = run_episode(
        env=env_sp_push, write_tools=loaded.write_tools, task=task,
        driver=ScriptedDriver([call("list_slots", {}, 0), answer()], model_id="m", max_turns=4),
        seed_db=loaded.seed_db, final_db=tmp_path / "s1.db", primary_keys=loaded.primary_keys, policy_doc=pdoc,
    )
    with EpisodeSession(
        env=env_sp_pull, write_tools=loaded.write_tools, task=task,
        seed_db=loaded.seed_db, final_db=tmp_path / "s2.db", primary_keys=loaded.primary_keys, policy_doc=pdoc,
        model_id="m", driver_id="scripted", max_turns=4,
    ) as session:
        assert session.reset().ok
        sr = session.step((DriverCall("c0", "list_slots", {}),))
        assert sr.done and sr.defect_owner == "environment" and "invoke_boom" in (sr.defect_code or "") and sr.tool_messages == ()
        pull_step_err = session.finish()
    _assert_bit_for_bit_parity(push_step_err, pull_step_err)

    # driver.close() failure converts a clean episode to abstain("adapter", "driver_close_failed:...")
    class _BadCloseDriver(ScriptedDriver):
        def close(self) -> None:
            raise RuntimeError("close_boom")

    close_rec = run_episode(
        env=loaded.env_factory(tmp_path / "dc.db"), write_tools=loaded.write_tools, task=task,
        driver=_BadCloseDriver([call("list_slots", {}, 0), call("reserve", ARGS, 1), answer()], max_turns=4),
        seed_db=loaded.seed_db, final_db=tmp_path / "dc.db", primary_keys=loaded.primary_keys, policy_doc=pdoc,
    )
    assert close_rec.disposition == "abstain" and close_rec.reward is None
    assert close_rec.defect_owner == "adapter" and close_rec.defect_code == "driver_close_failed:close_boom"

    # Lifecycle fail-closed guards (double reset, step before reset, empty calls, iterator calls, max_turns finish, double finish, manual close)
    with pytest.raises(ValueError, match="max_turns"):
        EpisodeSession(
            env=loaded.env_factory(tmp_path / "bad_mt.db"), write_tools=loaded.write_tools, task=task,
            seed_db=loaded.seed_db, final_db=tmp_path / "bad_mt.db", primary_keys=loaded.primary_keys,
            policy_doc=pdoc, max_turns=0,
        )

    with EpisodeSession(
        env=loaded.env_factory(tmp_path / "lc.db"), write_tools=loaded.write_tools, task=task,
        seed_db=loaded.seed_db, final_db=tmp_path / "lc.db", primary_keys=loaded.primary_keys,
        policy_doc=pdoc, max_turns=1,
    ) as session:
        with pytest.raises(RuntimeError):
            session.step((DriverCall("c1", "list_slots", {}),))
        with pytest.raises(RuntimeError):
            session.finish()
        assert session.reset().ok
        with pytest.raises(RuntimeError):
            session.reset()
        with pytest.raises(ValueError):
            session.step(())
        # Pass a single-use generator to prove step() materializes iterators cleanly
        sr = session.step(iter([DriverCall("c1", "list_slots", {})]))  # type: ignore[arg-type]
        assert sr.done and sr.turn_index == 1
        with pytest.raises(RuntimeError):
            session.step((DriverCall("c2", "list_slots", {}),))
        with pytest.raises(ValueError, match="max_turns"):
            session.finish("cannot_append_turn_2")
        rec = session.finish()
        assert rec.final_text is None and len(rec.turns) == 1
        with pytest.raises(RuntimeError):
            session.finish()
        with pytest.raises(RuntimeError):
            session.abstain("infrastructure", "late")
        session.close()  # idempotent

    # Manual close before finish fails closed
    with EpisodeSession(
        env=loaded.env_factory(tmp_path / "mc.db"), write_tools=loaded.write_tools, task=task,
        seed_db=loaded.seed_db, final_db=tmp_path / "mc.db", primary_keys=loaded.primary_keys,
        policy_doc=pdoc, max_turns=4,
    ) as session:
        assert session.reset().ok
        session.close()
        with pytest.raises(RuntimeError):
            session.finish()


def test_ac1_frozen_clinic_ops_push_pull_parity_and_cross_thread_safety(tmp_path: Path) -> None:
    bench_dir = default_clinic_bench_dir()
    clinic_loaded = load_clinic_env_package(bench_dir, seed_db=tmp_path / "clinic_seed.db")
    suite = load_clinic_suite(bench_dir)
    # Pick a normal booking task so _public_policy_solver executes multi-turn SQLite reads & writes
    booking_task = next(t for t in suite if "requests booking slot" in t.instruction and t.bucket == "normal")
    pdoc = clinic_loaded.spec_pack.policy_text(booking_task.reset_start["clock_utc"] if booking_task.reset_start else None)

    push_db = tmp_path / "clinic_push.db"
    push_ok = run_episode(
        env=clinic_loaded.env_factory(push_db), write_tools=clinic_loaded.write_tools,
        task=booking_task, driver=_public_policy_solver(booking_task.instruction),
        seed_db=clinic_loaded.seed_db, final_db=push_db, primary_keys=clinic_loaded.primary_keys, policy_doc=pdoc,
    )
    assert push_ok.disposition == "verified_success" and push_ok.reward == 1.0

    # Cross-thread pull execution via open_clinic_session_pool:
    # create on Thread A -> step(s) on Thread B -> finish & release on Thread C -> close on Main Thread!
    clinic_run_dir = tmp_path / "clinic_pull_run"
    with open_clinic_session_pool(
        bench_dir=bench_dir, max_turns=12, model_id="scripted", driver_id="scripted", out_run_dir=clinic_run_dir,
    ) as pool:
        assert pool.purpose == "eval" and pool.split == "sealed_ood"
        solver = _public_policy_solver(booking_task.instruction)
        with ThreadPoolExecutor(max_workers=1) as t_a, ThreadPoolExecutor(max_workers=1) as t_b, ThreadPoolExecutor(max_workers=1) as t_c:
            info = t_a.submit(pool.create, "clinic-1", domain_id=booking_task.domain_id, task_id=booking_task.task_id).result()
            assert info.ok
            solver.start(info.system_prompt, info.instruction, info.reset_observation, info.tools)
            prior: tuple[TurnCall, ...] = ()
            final_text: str | None = None
            while True:
                dec = solver.next_decision(prior)
                if not dec.calls:
                    final_text = dec.final_text
                    break
                step_res = t_b.submit(pool.step, "clinic-1", dec.calls).result()
                assert step_res.defect_owner is None
                prior = step_res.calls
            verdict = t_c.submit(pool.finish, "clinic-1", final_text).result()
            t_c.submit(pool.release, "clinic-1").result()

        # Also run a failing noop trajectory on the same task
        info2 = pool.create("clinic-noop", domain_id=booking_task.domain_id, task_id=booking_task.task_id)
        assert info2.ok
        noop_verdict = pool.finish("clinic-noop", "{}")
        assert noop_verdict.disposition == "verified_failure" and noop_verdict.reward == 0.0
        pool.release("clinic-noop")
        sealed = pool.seal_run()
        assert sealed is not None and sealed.meta.trial_count == 2

    _assert_bit_for_bit_parity(push_ok, verdict.record)
    # Regrade the sealed frozen clinic_ops pull-mode RunBundle!
    rg = regrade_run_bundle(
        clinic_run_dir,
        env_packages={clinic_loaded.spec_pack.domain_id: clinic_loaded},
        task_specs={(t.domain_id, t.task_id): t for t in suite},
        expected_taskset_digest=sealed.meta.taskset_digest,
    )
    assert rg.diffs == () and rg.matched_original == 2 and rg.regraded == 2


# ---------------------------------------------------------------------------
# Helper: build a clean multi-split TaskDataset for AC #2 & AC #3
# ---------------------------------------------------------------------------
def _make_dataset(tmp_path: Path) -> tuple[LoadedEnvironment, Path, Path]:
    env_dir = tmp_path / "env"
    loaded = make_bundle(env_dir)
    dom = loaded.spec_pack.domain_id
    bps = [
        replace(blueprint(loaded, mode="normal_write"), task_id="tr-1", scenario_family="fam-tr-1", split="train"),
        replace(blueprint(loaded, mode="post_commit_drop"), task_id="tr-2", scenario_family="fam-tr-2", split="train"),
        replace(blueprint(loaded, mode="pre_commit_drop"), task_id="dev-1", scenario_family="fam-dev-1", split="dev_holdout"),
    ]
    ds_dir = tmp_path / "taskset"
    write_task_dataset(ds_dir, bps, environments={dom: env_ref_from_loaded(loaded)}, sampler_name="m4_test_sampler")
    return loaded, env_dir, ds_dir


# ---------------------------------------------------------------------------
# AC #2: Thread-Safe Pool, Isolation, Cleanup, C-07 & C-08 Guards
# ---------------------------------------------------------------------------
def test_ac2_pool_concurrency_isolation_cleanup_and_c07_c08(tmp_path: Path) -> None:
    loaded, env_dir, ds_dir = _make_dataset(tmp_path)
    dom = loaded.spec_pack.domain_id
    run_dir = tmp_path / "concurrent_run"

    # Concurrent multi-threaded rollouts on the SAME task: success + failure + abstain
    with open_task_session_pool(ds_dir, [env_dir], purpose="train", split="train", max_turns=6, out_run_dir=run_dir) as pool:
        assert pool.purpose == "train" and pool.split == "train"
        assert pool.task_keys() == ((dom, "tr-1"), (dom, "tr-2"))
        # dev_holdout task is absent from train pool!
        with pytest.raises(KeyError):
            pool.create("bad-dev", domain_id=dom, task_id="dev-1")

        barrier = threading.Barrier(3)

        def _worker(kind: str) -> Any:
            iid = f"inst-{kind}"
            info = pool.create(iid, domain_id=dom, task_id="tr-1")
            assert info.ok
            barrier.wait(timeout=5.0)
            pool.step(iid, (DriverCall("c0", "list_slots", {}),))
            if kind == "ok":
                pool.step(iid, (DriverCall("c1", "reserve", ARGS),))
                verdict = pool.finish(iid, answer().final_text)
            elif kind == "fail":
                verdict = pool.finish(iid, json.dumps({"status": "completed", "entity_id": "WRONG", "policy_id": "POL-1", "summary": "bad"}))
            else:
                verdict = pool.abstain(iid, "provider", "worker_timeout")
            pool.release(iid)
            pool.release(iid)  # idempotent
            return verdict

        with ThreadPoolExecutor(max_workers=3) as ex:
            v_ok, v_fail, v_abs = [f.result() for f in (ex.submit(_worker, "ok"), ex.submit(_worker, "fail"), ex.submit(_worker, "abs"))]

        assert v_ok.disposition == "verified_success" and v_ok.reward == 1.0 and v_ok.reward_valid is True
        assert v_ok.axes is not None and v_ok.axes["passed"] is True
        assert v_fail.disposition == "verified_failure" and v_fail.reward == 0.0 and v_fail.reward_valid is True
        assert v_abs.disposition == "abstain" and v_abs.reward is None and v_abs.reward_valid is False
        assert v_abs.defect_owner == "provider" and v_abs.defect_code == "worker_timeout" and v_abs.axes is None
        assert pool.active_count() == 0

        # Active + finalized-but-unreleased temp dirs must BOTH be cleaned up by pool.close()
        assert pool.create("leak-active", domain_id=dom, task_id="tr-1").ok
        assert pool.create("leak-finalized", domain_id=dom, task_id="tr-1").ok
        pool.finish("leak-finalized", "{}")
        # Double finish must fail closed
        with pytest.raises(RuntimeError):
            pool.finish("leak-finalized", "{}")
        with pytest.raises(RuntimeError):
            pool.abstain("leak-finalized", "infrastructure", "dup")
        # Duplicate instance_id must fail closed
        with pytest.raises(ValueError, match="already exists"):
            pool.create("leak-active", domain_id=dom, task_id="tr-1")
        sealed = pool.seal_run()
        assert sealed is not None and sealed.meta.trial_count == 4 and sealed.meta.abstain_count == 1
        assert pool.active_count() == 2

    assert pool.active_count() == 0
    with pytest.raises(RuntimeError, match="closed"):
        pool.create("after-close", domain_id=dom, task_id="tr-1")

    # C-08 fail-closed checks on open_task_session_pool
    with pytest.raises(ValueError, match="split='train'"):
        open_task_session_pool(ds_dir, [env_dir], purpose="train", split="dev_holdout")
    with pytest.raises(ValueError, match="split='train'"):
        open_task_session_pool(ds_dir, [env_dir], purpose="train", split="all")
    with pytest.raises(ValueError, match="duplicate"):
        open_task_session_pool(ds_dir, [env_dir, env_dir], purpose="train", split="train")
    with pytest.raises(ValueError, match="at least one"):
        open_task_session_pool(ds_dir, [], purpose="train", split="train")
    with pytest.raises(ValueError, match="max_turns"):
        open_task_session_pool(ds_dir, [env_dir], purpose="train", split="train", max_turns=0)

    # Sealed OOD policy_role / domain rejected in TaskDataset session pools (both train and eval!)
    ood_env_dir = tmp_path / "ood_env"
    make_bundle(ood_env_dir)
    env_toml = ood_env_dir / "env.toml"
    env_toml.write_text(env_toml.read_text().replace('policy_role = "train_eval"', 'policy_role = "sealed_ood_eval"'))
    from foundry_v2.env_gen.loader import write_env_manifest
    write_env_manifest(ood_env_dir)
    with pytest.raises(ValueError, match="sealed_ood"):
        open_task_session_pool(ds_dir, [ood_env_dir], purpose="train", split="train")
    with pytest.raises(ValueError, match="sealed_ood"):
        open_task_session_pool(ds_dir, [ood_env_dir], purpose="eval", split="dev_holdout")

    # Symlink out_run_dir rejected
    sym_dir = tmp_path / "sym_run"
    sym_dir.symlink_to(tmp_path / "concurrent_run")
    with pytest.raises(ValueError, match="symlink"):
        open_task_session_pool(ds_dir, [env_dir], purpose="train", out_run_dir=sym_dir)


# ---------------------------------------------------------------------------
# AC #3: CLI verl-prompts -> FoundryVerlAdapter -> RunBundle -> regrade / Scorecard / GRPO / DPO / SFT
# ---------------------------------------------------------------------------
def test_ac3_simulated_verl_end_to_end_and_downstream_consumers(tmp_path: Path) -> None:
    loaded, env_dir, ds_dir = _make_dataset(tmp_path)
    dom = loaded.spec_pack.domain_id

    # 1. Export train & dev_holdout prompts via CLI `foundry export verl-prompts`
    train_prompts_path = tmp_path / "verl_train.jsonl"
    dev_prompts_path = tmp_path / "verl_dev.jsonl"
    for split, out_p in (("train", train_prompts_path), ("dev_holdout", dev_prompts_path)):
        proc = subprocess.run(
            [
                sys.executable, "-m", "foundry_v2.cli", "export", "verl-prompts",
                "--taskset", str(ds_dir), "--bundle", str(env_dir), "--out", str(out_p), "--split", split, "--max-turns", "6",
            ],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        summary = json.loads(proc.stdout)
        assert summary["schema_version"] == VERL_PROMPT_SCHEMA_VERSION
        assert summary["split"] == split
        assert summary["eval_only"] is (split != "train")

    train_rows = [json.loads(line) for line in train_prompts_path.read_text().splitlines() if line.strip()]
    dev_rows = [json.loads(line) for line in dev_prompts_path.read_text().splitlines() if line.strip()]
    assert len(train_rows) == 2 and len(dev_rows) == 1

    # Verify zero private/oracle/verifier key leakage anywhere in exported JSONL!
    def _all_keys(obj: Any) -> set[str]:
        if isinstance(obj, dict):
            keys = set(obj)
            for v in obj.values():
                keys |= _all_keys(v)
            return keys
        if isinstance(obj, list):
            keys = set()
            for v in obj:
                keys |= _all_keys(v)
            return keys
        return set()

    for row in (*train_rows, *dev_rows):
        assert row["schema_version"] == VERL_PROMPT_SCHEMA_VERSION
        assert row["data_source"] == f"foundry:{dom}"
        assert row["ability"] == "stateful_tool_use"
        assert not (_all_keys(row) & FORBIDDEN_PUBLIC_KEYS)

    # 2. Mixed pull-mode rollout via FoundryVerlAdapter (paired success + clean failure on tr-1, success on tr-2, abstain on tr-2)
    mixed_run_dir = tmp_path / "verl_mixed_run"
    with FoundryVerlAdapter(
        open_task_session_pool(ds_dir, [env_dir], purpose="train", split="train", max_turns=6, model_id="verl-sim", driver_id="verl_adapter", out_run_dir=mixed_run_dir),
    ) as adapter:
        # C-08: dev_holdout ground_truth must fail closed in train pool (both via eval_only AND via split even if eval_only=False!)
        dev_gt = dev_rows[0]["reward_model"]["ground_truth"]
        with pytest.raises(ValueError, match="eval_only"):
            adapter.create("bad-eval-only", ground_truth=dev_gt)
        with pytest.raises(ValueError, match="split"):
            adapter.create("bad-split", ground_truth={**dev_gt, "eval_only": False})
        with pytest.raises(ValueError, match="taskset_digest"):
            adapter.create("bad-digest", ground_truth={**train_rows[0]["reward_model"]["ground_truth"], "taskset_digest": "0" * 64})
        with pytest.raises(ValueError, match="disagrees"):
            adapter.create(
                "bad-digest-conflict",
                ground_truth=train_rows[0]["reward_model"]["ground_truth"],
                expected_taskset_digest="f" * 64,
            )

        # Prompt parity check against live EpisodeSession.reset() + paired success via execute_tool
        gt1 = train_rows[0]["reward_model"]["ground_truth"]
        iid_ok, info_ok = adapter.create("rollout-tr1-ok", ground_truth=gt1)
        assert info_ok.ok
        assert train_rows[0]["prompt"] == info_ok.initial_messages
        assert train_rows[0]["tools"] == info_ok.chat_tools

        obs1, r1, m1 = adapter.execute_tool(iid_ok, "list_slots", {})
        assert json.loads(obs1)["ok"] is True and r1 == 0.0 and m1["turn_index"] == 1 and m1["done"] is False
        obs2, _, m2 = adapter.execute_tool(iid_ok, "reserve", json.dumps(ARGS))
        assert json.loads(obs2)["ok"] is True and m2["turn_index"] == 2
        res_ok = adapter.calc_reward(iid_ok, answer().final_text)
        assert res_ok["score"] == 1.0 and res_ok["reward_valid"] is True and res_ok["disposition"] == "verified_success"
        adapter.release(iid_ok)

        # Paired clean failure (tool_parse_errors == 0!) on tr-1 via execute_turn with OpenAI tool-call dict
        iid_fail, _ = adapter.create("rollout-tr1-fail", ground_truth=gt1)
        step_fail = adapter.execute_turn(iid_fail, [{"id": "call_1", "type": "function", "function": {"name": "list_slots", "arguments": "{}"}}])
        assert step_fail.turn_index == 1 and not step_fail.done
        # Reject malformed tool-call dicts cleanly
        with pytest.raises(ValueError, match="unsupported tool call type"):
            adapter.execute_turn(iid_fail, [{"id": "c", "type": "bad", "function": {"name": "list_slots", "arguments": "{}"}}])
        with pytest.raises(ValueError, match="both"):
            adapter.calc_reward(iid_fail, "text", aborted_reason="boom")
        with pytest.raises(ValueError, match="non-empty"):
            adapter.calc_reward(iid_fail, aborted_reason="   ")
        res_fail = adapter.calc_reward(iid_fail, json.dumps({"status": "completed", "entity_id": "WRONG", "policy_id": "POL-1", "summary": "missed write"}))
        assert res_fail["score"] == 0.0 and res_fail["reward_valid"] is True and res_fail["disposition"] == "verified_failure"
        adapter.release(iid_fail)

        # tr-2 post_commit_drop success + tr-2 aborted_reason abstain (C-07!)
        gt2 = train_rows[1]["reward_model"]["ground_truth"]
        iid_t2, _ = adapter.create("rollout-tr2-ok", ground_truth=gt2)
        adapter.execute_tool(iid_t2, "list_slots", {})
        obs_drop, _, _ = adapter.execute_tool(iid_t2, "reserve", ARGS)
        assert json.loads(obs_drop)["ok"] is False
        adapter.execute_tool(iid_t2, "get_hold", FIND)
        res_t2 = adapter.calc_reward(iid_t2, answer().final_text)
        assert res_t2["score"] == 1.0 and res_t2["reward_valid"] is True
        adapter.release(iid_t2)

        iid_abs, _ = adapter.create("rollout-tr2-abstain", ground_truth=gt2)
        adapter.execute_tool(iid_abs, "list_slots", {})
        res_abs = adapter.calc_reward(iid_abs, aborted_reason="vllm_engine_oom", defect_owner="infrastructure")
        assert res_abs["score"] is None and res_abs["reward_valid"] is False and res_abs["disposition"] == "abstain"
        adapter.release(iid_abs)

        mixed_bundle = adapter.seal_run()
        assert mixed_bundle is not None and mixed_bundle.meta.trial_count == 4 and mixed_bundle.meta.abstain_count == 1

    # Feed mixed pull-mode RunBundle directly into regrade, Scorecard, GRPO group encoding, and publish_dataset(train_dpo)!
    rg = regrade_run_bundle(mixed_run_dir, env_packages={dom: loaded}, taskset_dir=ds_dir)
    assert rg.diffs == () and rg.matched_original == 4 and rg.preserved_abstain == 1 and rg.regraded == 3

    sc = build_scorecard([ArmInput(dataset="train", arm="verl-sim", run_dir=mixed_run_dir)], tasksets={"train": ds_dir})
    overall = sc["datasets"]["train"]["runs"]["verl-sim"]["overall"]
    assert overall["count"] == 4 and overall["abstain"] == 1 and overall["scored"] == 3

    from integrations.trl.grpo_trl import build_grpo_task_index
    from integrations.verl.bridge import score_from_verdict

    from foundry_v2.task_spec import load_public_tasks

    grpo_rows, grpo_idx = build_grpo_task_index([t for t in load_public_tasks(ds_dir) if t.split == "train"])
    assert len(grpo_rows) == 2 and len(grpo_idx) == 2
    assert score_from_verdict({"reward_valid": False, "score": 0.0}) is None
    assert score_from_verdict({"reward_valid": True, "score": 1.0}) == 1.0

    # 3. Verified-success pull-mode RunBundle -> publish_dataset(train_sft & train_dpo) + verify_derived_dataset
    sft_run_dir = tmp_path / "verl_sft_run"
    with FoundryVerlAdapter(
        open_task_session_pool(ds_dir, [env_dir], purpose="train", split="train", max_turns=6, model_id="verl-teacher", driver_id="verl_adapter", out_run_dir=sft_run_dir, run_kind="teacher"),
    ) as adapter:
        iid1, _ = adapter.create("sft-1", ground_truth=train_rows[0]["reward_model"]["ground_truth"])
        adapter.execute_tool(iid1, "list_slots", {})
        adapter.execute_tool(iid1, "reserve", ARGS)
        assert adapter.calc_reward(iid1, answer().final_text)["score"] == 1.0
        adapter.release(iid1)

        iid2, _ = adapter.create("sft-2", ground_truth=train_rows[1]["reward_model"]["ground_truth"])
        adapter.execute_tool(iid2, "list_slots", {})
        adapter.execute_tool(iid2, "reserve", ARGS)
        adapter.execute_tool(iid2, "get_hold", FIND)
        assert adapter.calc_reward(iid2, answer().final_text)["score"] == 1.0
        adapter.release(iid2)
        sft_bundle = adapter.seal_run()
        assert sft_bundle is not None and sft_bundle.meta.scored_count == 2

    dpo_pub_dir = tmp_path / "pub_dpo"
    publish_dataset(
        dpo_pub_dir, purpose="train_dpo", chosen_run=sft_run_dir, rejected_run=mixed_run_dir, taskset_dir=ds_dir,
        token_counter=CharTokenizer(), max_seq_tokens=8192,
    )
    verify_derived_dataset(dpo_pub_dir)

    sft_pub_dir = tmp_path / "pub_sft"
    publish_dataset(
        sft_pub_dir, purpose="train_sft", train_run=sft_run_dir, taskset_dir=ds_dir,
        token_counter=CharTokenizer(), max_seq_tokens=8192,
    )
    verify_derived_dataset(sft_pub_dir)


def test_verl_execute_tool_defect_resilience_without_index_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When an env raises during execute_tool, FoundryVerlAdapter must return JSON defect payload (never IndexError)."""
    loaded, env_dir, ds_dir = _make_dataset(tmp_path)
    dom = loaded.spec_pack.domain_id

    class _FailOnInvokeEnv:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def reset(self, start: JSONObject | None = None) -> JSONValue:
            return self._inner.reset(start)

        def tools(self) -> tuple[ToolSpec, ...]:
            return self._inner.tools()

        def invoke(self, _tool: str, _args: JSONObject) -> ToolObservation:
            raise EnvironmentRuntimeError("simulated_crash")

        def close(self) -> None:
            self._inner.close()

    orig_load = load_env_package

    def _wrapped_load(path: Path) -> LoadedEnvironment:
        env_pkg = orig_load(path)
        orig_factory = env_pkg.env_factory
        return replace(env_pkg, env_factory=lambda work_db, seed_override=None: _FailOnInvokeEnv(orig_factory(work_db, seed_override=seed_override)))

    monkeypatch.setattr("foundry_v2.publish.session.load_env_package", _wrapped_load)
    with FoundryVerlAdapter(open_task_session_pool(ds_dir, [env_dir], purpose="train", split="train")) as adapter:
        iid, info = adapter.create("crash-1", domain_id=dom, task_id="tr-1")
        assert info.ok
        obs_text, step_reward, metrics = adapter.execute_tool(iid, "list_slots", {})
        parsed = json.loads(obs_text)
        assert parsed["ok"] is False and parsed["defect_owner"] == "environment" and "simulated_crash" in parsed["defect_code"]
        assert step_reward == 0.0
        assert metrics["done"] is True and metrics["defect_owner"] == "environment" and "simulated_crash" in str(metrics["defect_code"])
        reward_info = adapter.calc_reward(iid)
        assert reward_info["score"] is None and reward_info["reward_valid"] is False and reward_info["defect_owner"] == "environment"
        adapter.release(iid)

    # export_verl_prompts also rejects symlink out_path & bad split
    sym_out = tmp_path / "sym.jsonl"
    sym_out.symlink_to(tmp_path / "target.jsonl")
    with pytest.raises(ValueError, match="symlink"):
        export_verl_prompts(ds_dir, [env_dir], sym_out)


def test_ac2_reservation_races_temp_cleanup_and_raw_malformed_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove Blocker-2 reservation safety, temp-dir cleanup on release/close/error, and raw JSON passthrough."""
    loaded, env_dir, ds_dir = _make_dataset(tmp_path)
    dom = loaded.spec_pack.domain_id

    # 1. Verify temp dirs created inside a controlled tmp root are physically removed on release, close, and failed create
    temp_root = tmp_path / "session_temps"
    temp_root.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp_root))

    with open_task_session_pool(ds_dir, [env_dir], purpose="train", split="train") as pool:
        assert pool.create("rel-1", domain_id=dom, task_id="tr-1").ok
        assert pool.create("act-1", domain_id=dom, task_id="tr-1").ok
        assert pool.create("fin-1", domain_id=dom, task_id="tr-1").ok
        pool.finish("fin-1", "{}")
        assert len(list(temp_root.glob("foundry-session-*"))) == 3
        pool.release("rel-1")
        assert len(list(temp_root.glob("foundry-session-*"))) == 2
    assert list(temp_root.glob("foundry-session-*")) == []

    # 2. Mid-create release() raises RuntimeError without popping reservation; mid-create close() cleans up cleanly
    entered = threading.Event()
    proceed = threading.Event()
    orig_load = load_env_package

    def _slow_load(path: Path) -> LoadedEnvironment:
        env_pkg = orig_load(path)
        orig_factory = env_pkg.env_factory

        def _slow_factory(work_db: Path, seed_override: Path | None = None) -> Any:
            entered.set()
            proceed.wait(timeout=5.0)
            return orig_factory(work_db, seed_override=seed_override)

        return replace(env_pkg, env_factory=_slow_factory)

    monkeypatch.setattr("foundry_v2.publish.session.load_env_package", _slow_load)
    pool = open_task_session_pool(ds_dir, [env_dir], purpose="train", split="train")
    with ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(pool.create, "slow-1", domain_id=dom, task_id="tr-1")
        assert entered.wait(timeout=5.0)
        # While initializing: duplicate create, release, step, and turn_index all fail closed cleanly
        with pytest.raises(ValueError, match="already exists"):
            pool.create("slow-1", domain_id=dom, task_id="tr-1")
        with pytest.raises(RuntimeError, match="still initializing"):
            pool.release("slow-1")
        with pytest.raises(KeyError):
            pool.step("slow-1", (DriverCall("c", "list_slots", {}),))
        with pytest.raises(KeyError):
            pool.instance_turn_index("slow-1")
        # Close pool while slow-1 is in-flight -> slow-1 must detect closed, clean up its temp dir, and raise RuntimeError
        pool.close()
        proceed.set()
        with pytest.raises(RuntimeError, match="closed during create"):
            fut.result()
    assert list(temp_root.glob("foundry-session-*")) == []

    # 3. execute_tool passes malformed raw JSON string straight through (preserving malformed write-tool poisoning)
    monkeypatch.setattr("foundry_v2.publish.session.load_env_package", orig_load)
    with FoundryVerlAdapter(open_task_session_pool(ds_dir, [env_dir], purpose="train", split="train")) as adapter:
        iid, info = adapter.create("malformed-1", domain_id=dom, task_id="tr-1")
        assert info.ok
        adapter.execute_tool(iid, "list_slots", {})
        obs_bad, _, _ = adapter.execute_tool(iid, "reserve", "{not valid json")
        assert json.loads(obs_bad)["ok"] is False
        assert json.loads(obs_bad)["error"]["code"] == "contract.invalid_arguments"
        adapter.execute_tool(iid, "reserve", ARGS)
        verdict = adapter.calc_reward(iid, answer().final_text)
        assert verdict["score"] == 0.0 and verdict["disposition"] == "verified_failure" and verdict["failure_codes"]
        adapter.release(iid)

