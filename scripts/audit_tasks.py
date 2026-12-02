#!/usr/bin/env python3
"""Replay every admitted witness and export a stratified spec-only blind packet."""

from __future__ import annotations

import argparse
import ast
import json
import math
import random
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import closing
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from foundry_v2.env_gen.loader import LoadedEnvironment, load_generated_env
from foundry_v2.proxy import FaultRule
from foundry_v2.runner import DriverCall, DriverDecision, ScriptedDriver
from foundry_v2.snapshot import WorkspaceRule, WriteRule, diff_workspace
from foundry_v2.task_gen.blueprint import (
    BUCKETS,
    AggregateCheck,
    OutcomeSpec,
    OutputSpec,
    ProcessSpec,
    RowMatch,
    TaskBlueprint,
    WorkspaceMatch,
    effective_seed_path,
)
from foundry_v2.task_gen.diversity import (
    load_seed_rows,
    relevant_seed_rows,
)
from foundry_v2.task_gen.screen import COMPACT_CONTEXT_PROMPT, screen_task
from foundry_v2.types import JSONObject


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def read_blueprint(raw: dict[str, Any]) -> TaskBlueprint:
    raw = dict(raw)
    raw["fault_rules"] = tuple(FaultRule(**r) for r in raw["fault_rules"])
    raw["allowed_writes"] = tuple(WriteRule(r["table"], frozenset(r["ops"]),
        None if r["allowed_columns"] is None else frozenset(r["allowed_columns"]),
        None if r["allowed_pks"] is None else frozenset(map(tuple, r["allowed_pks"]))) for r in raw["allowed_writes"])
    raw["state_assertions"] = tuple(AggregateCheck(**a) if "agg" in a else RowMatch(
        a["table"], a["where"], {k: tuple(v) for k, v in a["expected"].items()}, a["count"]) for a in raw["state_assertions"])
    process = raw["process_spec"]
    raw["process_spec"] = ProcessSpec(**{**process, **{key: tuple(process.get(key, ()))
                                         for key in ("write_tools", "read_tools", "absent_error_codes",
                                                     "required_fact_groups", "required_fact_keys", "forbidden_writes")}})
    output = dict(raw["output_spec"])
    output["expected_outcomes"] = tuple(OutcomeSpec(**item) for item in output.get("expected_outcomes", ()))
    raw["output_spec"] = OutputSpec(**output)
    raw["allowed_workspace_writes"] = tuple(
        WorkspaceRule(r["path_prefix"], frozenset(r["ops"])) for r in raw.get("allowed_workspace_writes", ()))
    raw["workspace_assertions"] = tuple(
        WorkspaceMatch(item["path"], item.get("exists", True), tuple(item.get("contains", ())))
        for item in raw.get("workspace_assertions", ()))
    for field in ("policy_ids", "primary_entities", "tool_subgraph", "read_write_pattern"):
        raw[field] = tuple(raw[field])
    tools, pattern, mechanism, tier = raw["signature_4d"]
    raw["signature_4d"] = frozenset(tools), tuple(pattern), mechanism, tier
    return TaskBlueprint(**raw)


def replay_decision(turn: dict[str, Any]) -> DriverDecision:
    calls = tuple(DriverCall(call["call_id"], call["tool_name"], call.get("raw_arguments", call["arguments"]))
                  for call in turn["calls"])
    return DriverDecision(calls, None if calls else turn["raw_text"], turn["prompt_tokens"], turn["completion_tokens"],
                          assistant_text=turn["raw_text"] if calls else None)


def replay_driver(witness: dict[str, Any]) -> ScriptedDriver:
    decisions = [replay_decision(turn) for turn in witness["turns"]]
    return ScriptedDriver(decisions, max_turns=witness["policy"]["max_turns"])


BRIEF_SYSTEM_PREFIX = "Follow these operational policies. Ground every ID in prior tool observations."


def brief_system_prompt(task: TaskBlueprint, bundle: LoadedEnvironment) -> str:
    pack = bundle.spec_pack
    clock = (task.reset_start or {}).get("clock_utc") or pack.clock_utc
    format_text = ('Return only JSON with status ("completed" or "refused"), entity_id and policy_id '
                   '(strings or null), and a nonempty summary.')
    if task.output_spec.expected_outcomes or task.workspace_assertions:
        format_text += " An optional summary_facts value is an object."
    if task.output_spec.expected_outcomes:
        format_text += (" Include an outcomes array of objects with status, entity_id, policy_id, "
                        "and optional item_key (string or null).")
    return "\n".join((
        BRIEF_SYSTEM_PREFIX,
        "Check the state of any unconfirmed write before retrying. Reuse observations. "
        "For a single sought record use precise filters and the smallest suitable result limit. Keep the report brief.",
        format_text, f"{pack.domain_id} policy (clock={clock})",
        *(f"{p.policy_id} {p.rule_text}" for p in pack.policies),
    ))


def blind_case(task: TaskBlueprint, bundle: LoadedEnvironment) -> dict[str, Any]:
    seed = effective_seed_path(task, bundle)
    anchors: dict[str, list[JSONObject]] = defaultdict(list)
    for entity in task.primary_entities:
        _, table, identifier = entity.split("/", 2)
        anchors[table].append(dict(zip(bundle.primary_keys[table], ast.literal_eval(identifier), strict=True)))
    for table, records in load_seed_rows(seed, bundle.primary_keys).items():
        for row in records:
            keys = {k: row[k] for k in bundle.primary_keys[table]}
            if all(isinstance(v, (str, int)) and re.search(rf"(?<![\w-]){re.escape(str(v))}(?![\w-])", task.instruction)
                   for v in keys.values()):
                anchors[table].append(keys)
    relevant = relevant_seed_rows(seed, bundle.primary_keys, anchors)
    clock = (task.reset_start or {}).get("clock_utc")
    packet: dict[str, Any] = {
        "policy_doc": bundle.spec_pack.policy_text(clock if isinstance(clock, str) else None),
        "instruction": task.instruction, "seed_db_rows": relevant,
    }
    workspace = seed.with_name("seed_workspace")
    if not workspace.is_dir() and bundle.seed_workspace is not None:
        workspace = bundle.seed_workspace
    with TemporaryDirectory(prefix="foundry-blind-") as tmp, closing(bundle.env_factory(Path(tmp) / "context.db", seed_override=seed)) as env:
        packet["reset_obs"] = env.reset(task.reset_start)
        if workspace.is_dir():
            packet["seed_workspace_documents"] = {
                file.path: file.after_text for file in diff_workspace(Path(tmp) / "absent", workspace)}
    return packet


def automated_audit(
    tasks: list[TaskBlueprint], witnesses: dict[str, dict[str, Any]], bundles: dict[str, LoadedEnvironment],
    *, strict_public_closure: bool = False,
) -> dict[str, Any]:
    summary: dict[str, Counter[str]] = defaultdict(Counter)
    failures = []
    for task in tasks:
        report = summary[task.bucket]
        report["tasks"] += 1
        witness = witnesses.get(task.task_id)
        if witness is None:
            failures.append({"task_id": task.task_id, "reason": "missing_witness"})
            continue
        bundle = bundles[task.domain_id]
        prompt = str(witness.get("system_prompt", ""))
        result = screen_task(task, bundle, partial(replay_driver, witness),
                             strict_public_closure=strict_public_closure,
                             compact_context=COMPACT_CONTEXT_PROMPT in prompt,
                             system_prompt=brief_system_prompt(task, bundle) if prompt.startswith(BRIEF_SYSTEM_PREFIX) else None)
        report["mutations"] += len(result.mutations)
        report["killed"] += sum(result.mutations.values())
        public = result.episode.to_public_view() if result.episode else {}
        same = all(public.get(k) == witness.get(k) for k in ("turns", "final_text", "reset_observation", "system_prompt"))
        if result.rejection or not same:
            failures.append({"task_id": task.task_id, "reason": result.rejection or "witness_changed"})
        else:
            report["passed"] += 1
    return {"count": len(tasks), "passed": len(tasks) - len(failures), "by_bucket": dict(summary), "failures": failures}


def audit_sample(tasks: list[TaskBlueprint], *, rng_seed: int = 0, per_bucket: int = 12) -> list[TaskBlueprint]:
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

    return (invert(successes - 1, 1 - alpha) if successes else 0.0,
            invert(successes, alpha) if successes < trials else 1.0)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="Synthesis output directory")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--bundle", action="append", type=Path, help="Override a bundle path in the synthesis manifest")
    parser.add_argument("--rng-seed", type=int, default=0)
    parser.add_argument("--automated-only", action="store_true")
    args = parser.parse_args(argv)
    v3 = (args.input / "v3_manifest.json").is_file()
    manifest = json.loads((args.input / ("v3_manifest.json" if v3 else "synthesis_manifest.json")).read_text())
    bundles: dict[str, LoadedEnvironment] = {}
    for path in args.bundle or ():
        bundle = load_generated_env(path)
        bundles[bundle.spec_pack.domain_id] = bundle
    for domain, path in manifest["request"]["domain_bundles"].items():
        if domain not in bundles:
            bundles[domain] = load_generated_env(Path(path))
    tasks = [read_blueprint(doc) for doc in read_jsonl(args.input / "tasks.jsonl")]
    witnesses = {doc["task_id"]: doc for doc in read_jsonl(args.input / "teacher_episodes.jsonl")}
    args.out.mkdir(parents=True, exist_ok=True)
    automated = automated_audit(tasks, witnesses, bundles, strict_public_closure=v3)
    (args.out / "automated_summary.json").write_text(json.dumps(automated, indent=2) + "\n")
    if not args.automated_only:
        try:
            sample = tasks if v3 else audit_sample(tasks, rng_seed=args.rng_seed)
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
        packets = [blind_case(task, bundles[task.domain_id]) for task in sample]
        (args.out / "blind_packet.jsonl").write_text("".join(json.dumps(case, ensure_ascii=False) + "\n" for case in packets))
        (args.out / "audit_index.json").write_text(json.dumps({
            "private_answer_key": [{"line": i, "task_id": task.task_id, "bucket": task.bucket}
                                   for i, task in enumerate(sample, 1)],
            **({"95_percent_interval_if_0_failures": clopper_pearson(0, len(sample))} if v3 and sample else
               {"95_percent_interval_if_0_of_12": clopper_pearson(0, 12)} if not v3 else {}),
        }, indent=2) + "\n")
    return 0 if tasks and automated["passed"] == len(tasks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
