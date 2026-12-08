"""Replay every admitted witness in a TaskDataset/RunBundle and export a spec-only blind packet."""

from __future__ import annotations

import json
import math
import random
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Annotated, Any

import typer

from foundry_v2.env_gen.loader import LoadedEnvironment, load_env_package
from foundry_v2.publish.cli_util import cli_error, run_cli
from foundry_v2.run_bundle import load_run_bundle, write_jsonl
from foundry_v2.task_gen.verbalize import blind_case as public_blind_case
from foundry_v2.task_spec import BUCKETS, TaskBlueprint, load_task_dataset, replay_driver, screen_task
from foundry_v2.task_spec.screen import COMPACT_CONTEXT_PROMPT

BRIEF_SYSTEM_PREFIX = "Follow these operational policies. Ground every ID in prior tool observations."


def brief_system_prompt(task: TaskBlueprint, bundle: LoadedEnvironment) -> str:
    pack = bundle.spec_pack
    clock = (task.reset_start or {}).get("clock_utc") or pack.clock_utc
    format_text = ('Return only JSON with status ("completed" or "refused"), entity_id and policy_id '
                   '(strings or null), and a nonempty summary.'
                   + (" Include a summary_facts object with the requested facts." if task.output_spec.checks_summary else "")
                   + (" Include an outcomes array of objects with status, entity_id, policy_id, and optional item_key (string or null)."
                      if task.output_spec.expected_outcomes else ""))
    return "\n".join((
        BRIEF_SYSTEM_PREFIX,
        "Check the state of any unconfirmed write before retrying. Reuse observations. "
        "For a single sought record use precise filters and the smallest suitable result limit. Keep the report brief.",
        format_text, f"{pack.domain_id} policy (clock={clock})",
        *(f"{p.policy_id} {p.rule_text}" for p in pack.policies),
    ))


def blind_case(task: TaskBlueprint, bundle: LoadedEnvironment) -> dict[str, Any]:
    packet = public_blind_case(task, bundle)
    packet["policy_doc"], packet["reset_obs"] = packet.pop("policy_text"), packet.pop("reset_observation")
    return packet


def automated_audit(
    tasks: Sequence[TaskBlueprint],
    witnesses: Mapping[Any, Mapping[str, Any]],
    bundles: Mapping[str, LoadedEnvironment],
) -> dict[str, Any]:
    summary: dict[str, Counter[str]] = defaultdict(Counter)
    failures = []
    for task in tasks:
        report = summary[task.bucket]
        report["tasks"] += 1
        witness = witnesses.get((task.domain_id, task.task_id)) or witnesses.get(task.task_id)
        if witness is None:
            failures.append({"task_id": task.task_id, "reason": "missing_witness"})
            continue
        bundle = bundles[task.domain_id]
        prompt = str(witness.get("system_prompt", ""))
        result = screen_task(
            task, bundle, partial(replay_driver, witness),
            compact_context=COMPACT_CONTEXT_PROMPT in prompt,
            system_prompt=brief_system_prompt(task, bundle) if prompt.startswith(BRIEF_SYSTEM_PREFIX) else None,
        )
        report["mutations"] += len(result.mutations)
        report["killed"] += sum(result.mutations.values())
        public = result.episode.to_public_view() if result.episode else {}
        same = all(public.get(k) == witness.get(k) for k in ("turns", "final_text", "reset_observation", "system_prompt"))
        if result.rejection or not same:
            failures.append({"task_id": task.task_id, "reason": result.rejection or "witness_changed"})
        else:
            report["passed"] += 1
    return {"count": len(tasks), "passed": len(tasks) - len(failures), "by_bucket": dict(summary), "failures": failures}


def audit_sample(tasks: Sequence[TaskBlueprint], *, rng_seed: int = 0, per_bucket: int = 12) -> list[TaskBlueprint]:
    rng = random.Random(rng_seed)
    samples = []
    for bucket in BUCKETS:
        pool = sorted((task for task in tasks if task.bucket == bucket), key=lambda task: task.task_id)
        if len(pool) < per_bucket:
            raise ValueError(f"{bucket}: need {per_bucket} audit tasks, found {len(pool)}")
        samples.extend(random.Random(f"{rng_seed}/{bucket}").sample(pool, per_bucket))
    rng.shuffle(samples)
    return samples


def clopper_pearson(successes: int, trials: int, confidence: float = 0.95) -> tuple[float, float]:
    if not 0 <= successes <= trials or trials < 1 or not 0 < confidence < 1:
        raise ValueError("invalid binomial interval inputs")
    alpha = (1 - confidence) / 2

    def invert(count: int, target: float) -> float:
        lo, hi = 0.0, 1.0
        for _ in range(55):
            p = (lo + hi) / 2
            cdf = sum(math.comb(trials, k) * p**k * (1 - p)**(trials - k) for k in range(count + 1))
            if cdf > target:
                lo = p
            else:
                hi = p
        return (lo + hi) / 2

    return (
        invert(successes - 1, 1 - alpha) if successes else 0.0,
        invert(successes, alpha) if successes < trials else 1.0,
    )


def _cli_audit(
    input_dir: Annotated[Path, typer.Option("--input")],
    out: Annotated[Path, typer.Option("--out")],
    bundle: Annotated[list[Path], typer.Option("--bundle")],
    run: Annotated[Path | None, typer.Option("--run")] = None,
    rng_seed: Annotated[int, typer.Option("--rng-seed")] = 0,
    automated_only: Annotated[bool, typer.Option("--automated-only")] = False,
) -> int:
    _ = rng_seed
    dataset = load_task_dataset(input_dir)
    bundles = {(b := load_env_package(p)).spec_pack.domain_id: b for p in bundle}
    if missing := set(dataset.meta.environments) - bundles.keys():
        cli_error(f"missing --bundle for domain(s): {sorted(missing)}", code=2)
    run_path = run or ((input_dir / "teacher_run") if (input_dir / "teacher_run" / "run.toml").is_file() else None)
    witnesses: Mapping[tuple[str, str], Mapping[str, Any]] = (
        {(str(t["domain_id"]), str(t["task_id"])): t for t in load_run_bundle(run_path).trials}
        if run_path is not None else dict(dataset.solutions)
    )
    out.mkdir(parents=True, exist_ok=True)
    automated = automated_audit(tasks := list(dataset.blueprints), witnesses, bundles)
    (out / "automated_summary.json").write_text(json.dumps(automated, indent=2) + "\n", encoding="utf-8")
    if not automated_only:
        write_jsonl(out / "blind_packet.jsonl", (blind_case(t, bundles[t.domain_id]) for t in tasks))
        (out / "audit_index.json").write_text(json.dumps({
            "private_answer_key": [{"line": i, "task_id": t.task_id, "bucket": t.bucket} for i, t in enumerate(tasks, 1)],
            **({"95_percent_interval_if_0_failures": clopper_pearson(0, len(tasks))} if tasks else {}),
        }, indent=2) + "\n", encoding="utf-8")
    return 0 if tasks and automated["passed"] == len(tasks) else 1


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(_cli_audit, argv, prog="foundry audit", help_text=__doc__)
