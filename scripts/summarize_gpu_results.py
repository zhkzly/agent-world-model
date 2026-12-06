#!/usr/bin/env python3
"""Rebuild the GPU scorecard from canonical RunBundles and TaskDatasets."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean, stdev
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from foundry_v2.rsi.diagnose import Row, TaskKey
from foundry_v2.rsi.metrics import compare_arms
from foundry_v2.run_bundle import RunMeta, load_run_bundle
from foundry_v2.task_spec import load_public_tasks

RESULTS_DIR = Path(".artifacts/v22_gpu")
R1_DIR = Path(".artifacts/v22_rsi_r1")
DEV_TASKS = Path(".artifacts/v22_r0/combined_r0")
ARMS = ("targeted", "random")
SEEDS = (0, 1, 2)
METRICS = ("pass_at_1", "abstain", "abstain_rate", "tool_parse_errors")
METRIC_HEADERS = ("Pass@1", "Abstained", "Abstain rate", "Parse errors")


@dataclass(frozen=True)
class Evaluation:
    run_dir: Path
    episodes: list[Row]
    meta: RunMeta


def _read_object(path: Path) -> Row:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return value


def _optional_metadata(path: Path) -> Row | None:
    try:
        return _read_object(path)
    except FileNotFoundError:
        return None


def _meta_dict(meta: RunMeta) -> Row:
    return {
        "base_model": meta.model_id,
        "driver_id": meta.driver_id,
        "split": meta.split,
        "taskset_kind": meta.taskset_kind,
        "taskset_digest": meta.taskset_digest,
        "adapter": meta.adapter,
        "adapter_sha256": meta.adapter_sha256,
        "max_turns": meta.max_turns,
        "max_tokens": meta.max_tokens,
        "do_sample": meta.do_sample,
    }


def _load_evaluation(directory: Path, *, adapted: bool = True, optional: bool = False) -> Evaluation | None:
    if not (directory / "run.toml").exists():
        if optional:
            return None
        raise FileNotFoundError(directory / "run.toml")
    bundle = load_run_bundle(directory)
    if not bundle.trials:
        raise ValueError(f"{directory}: no trials in RunBundle")
    meta = bundle.meta
    if adapted:
        if meta.adapter_sha256 is None or re.fullmatch(r"[a-fA-F0-9]{64}", meta.adapter_sha256) is None:
            raise ValueError(f"{directory / 'run.toml'}: expected a 64-digit hexadecimal adapter_sha256")
    elif meta.adapter is not None or meta.adapter_sha256 is not None:
        raise ValueError(f"{directory / 'run.toml'}: base run must not report a non-null adapter or adapter_sha256")
    return Evaluation(directory, [dict(t) for t in bundle.trials], meta)


def _task_key(row: Row) -> TaskKey:
    return row.get("domain_id", ""), row["task_id"]


def _clinic_family(task_id: str) -> str:
    for prefix in ("cln-norm-", "cln-m1post-", "cln-m1pre-"):
        if task_id.startswith(prefix):
            return re.sub(r"-\d+$", "", task_id.removeprefix(prefix))
    if task_id.startswith(("cln-m2edge-", "cln-m2ref-")):
        return re.sub(r"-\d+$", "", task_id.removeprefix("cln-"))
    return task_id


def _dev_families(taskset_dir: Path) -> dict[TaskKey, str]:
    families: dict[TaskKey, str] = {}
    for task in load_public_tasks(taskset_dir):
        if task.split != "dev_holdout":
            continue
        key = (task.domain_id, task.task_id)
        if not task.scenario_family or key in families:
            raise ValueError(f"{taskset_dir}: missing scenario_family or duplicate dev_holdout task {key}")
        families[key] = task.scenario_family
    return families


def _scores(episodes: Sequence[Row]) -> Row:
    scored = [row for row in episodes if row["disposition"] != "abstain"]
    abstained = len(episodes) - len(scored)
    return {
        "count": len(episodes), "scored": len(scored), "abstain": abstained,
        "abstain_rate": abstained / len(episodes),
        "pass_at_1": sum(row["reward"] == 1 for row in scored) / len(scored) if scored else None,
        "tool_parse_errors": sum(row.get("tool_parse_errors", 0) for row in episodes),
    }


def _summarize(evaluation: Evaluation | None) -> Row:
    if evaluation is None:
        return {"status": "pending"}
    by_bucket: dict[str, list[Row]] = defaultdict(list)
    for row in evaluation.episodes:
        by_bucket[row["bucket"]].append(row)
    return {
        "status": "ok", "run_dir": str(evaluation.run_dir), "eval_metadata": _meta_dict(evaluation.meta),
        "overall": _scores(evaluation.episodes),
        "by_bucket": {name: _scores(rows) for name, rows in sorted(by_bucket.items())},
    }


def _mean_sd(scores: Sequence[Row]) -> Row:
    summary: Row = {}
    for metric in METRICS:
        values = [float(row[metric]) for row in scores if row[metric] is not None]
        summary[metric] = {
            "mean": fmean(values) if values else None,
            "sd": stdev(values) if len(values) > 1 else None,
            "n_seeds": len(values),
        }
    return summary


def _summarize_seeds(runs: dict[str, Row], arm: str) -> Row:
    complete = {seed: runs[f"{arm}_s{seed}"] for seed in SEEDS if runs[f"{arm}_s{seed}"]["status"] == "ok"}
    buckets: dict[str, list[Row]] = defaultdict(list)
    for run in complete.values():
        for name, scores in run["by_bucket"].items():
            buckets[name].append(scores)
    return {
        "status": "ok" if complete else "pending", "completed_seeds": list(complete),
        "overall": _mean_sd([run["overall"] for run in complete.values()]),
        "by_bucket": {name: _mean_sd(rows) for name, rows in sorted(buckets.items())},
    }


def _dataset(results_dir: Path, r1_dir: Path, *, dev_families: dict[TaskKey, str] | None = None) -> Row:
    evaluations: dict[str, Evaluation | None] = {}
    comparisons: list[tuple[str, str]] = []
    if dev_families is None:
        evaluations["base"] = _load_evaluation(results_dir / "eval_base_clinic_ops", adapted=False)
        comparisons.append(("r0", "base"))
    r0_suffix, r1_suffix = ("clinic_ops", "clinic") if dev_families is None else ("dev", "dev")
    evaluations["r0"] = _load_evaluation(results_dir / f"eval_r0_{r0_suffix}")
    for seed in SEEDS:
        targeted, random = f"targeted_s{seed}", f"random_s{seed}"
        for run in (targeted, random):
            evaluations[run] = _load_evaluation(r1_dir / f"eval_{run}_{r1_suffix}", optional=True)
        comparisons.extend(((targeted, "r0"), (random, "r0"), (targeted, random)))

    keys = {_task_key(row) for run in evaluations.values() if run is not None for row in run.episodes}
    if dev_families is None:
        families = {key: _clinic_family(key[1]) for key in keys}
    else:
        if missing := keys - dev_families.keys():
            raise ValueError(f"missing dev_holdout scenario_family for tasks {sorted(missing)}")
        families = dev_families
    paired = []
    for a_id, b_id in comparisons:
        row: Row = {"arm_a_id": a_id, "arm_b_id": b_id, "status": "pending"}
        a, b = evaluations[a_id], evaluations[b_id]
        if a is not None and b is not None:
            row.update(compare_arms(a.episodes, b.episodes, family_by_task=families), status="ok")
        paired.append(row)
    runs = {key: _summarize(value) for key, value in evaluations.items()}
    return {"runs": runs, "comparisons": paired, "r1_mean_sd": {arm: _summarize_seeds(runs, arm) for arm in ARMS}}


def build_report(results_dir: Path, r1_dir: Path, dev_tasks: Path) -> Row:
    manifest = _read_object(r1_dir / "rsi_manifest.json")
    budget = manifest["budget_match"]
    training: dict[str, Row | None] = {"r0": _read_object(results_dir / "r0_train_metadata.json")}
    training.update({f"{arm}_s{seed}": _optional_metadata(r1_dir / f"ckpt_{arm}_s{seed}/train_metadata.json")
                     for seed in SEEDS for arm in ARMS})
    recorded_gpus = sorted({str(m["gpu_name"]) for m in training.values() if isinstance(m, dict) and m.get("gpu_name")})
    hardware: Row = {"target_gpu": "NVIDIA GeForce RTX 3060", "target_vram_gb": 12}
    if recorded_gpus:
        hardware["recorded_gpus"] = recorded_gpus
    return {
        "schema_version": "foundry-v2-gpu-scorecard/1",
        "hardware": hardware,
        "training": training,
        "datasets": {
            "clinic_ops": _dataset(results_dir, r1_dir),
            "dev_holdout": _dataset(results_dir, r1_dir, dev_families=_dev_families(dev_tasks)),
        },
        "budget_parity": {
            "matched": budget.get("matched"), "reasons": budget.get("reasons", []),
            "generation_relative_gap": budget["generation_relative_gap"],
            "loss_relative_gap": budget["loss_relative_gap"],
            "replay_mix_loss_tokens": manifest["replay_mix_loss_tokens"],
            "matched_budget_claim_eligible": manifest["matched_budget_claim_eligible"],
        },
    }


def _table(headers: Sequence[str], rows: Iterable[Sequence[object]]) -> str:
    lines = (headers, ("---",) * len(headers), *rows)
    return "\n".join(
        "| " + " | ".join("—" if value is None else str(value).replace("|", r"\|").replace("\n", " ")
                          for value in line) + " |"
        for line in lines
    )


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.2%}"


def _display_metric(metric: str, value: float | None) -> str:
    if metric in ("pass_at_1", "abstain_rate"):
        return _pct(value)
    return "—" if value is None else f"{value:.2f}".rstrip("0").rstrip(".")


def _score_rows(runs: dict[str, Row]) -> Iterable[Sequence[object]]:
    for label, run in runs.items():
        for bucket, row in (("Overall", run.get("overall", {})), *run.get("by_bucket", {}).items()):
            metrics = (_display_metric(metric, row.get(metric)) for metric in METRICS)
            yield (label, bucket, run["status"], row.get("count"), row.get("scored"), *metrics)


def _mean_rows(arms: dict[str, Row]) -> Iterable[Sequence[object]]:
    for arm, run in arms.items():
        for bucket, metrics in (("Overall", run["overall"]), *run["by_bucket"].items()):
            cells = []
            for metric in METRICS:
                mean = _display_metric(metric, metrics[metric]["mean"])
                sd = metrics[metric]["sd"]
                cells.append(f"{mean} ± {_display_metric(metric, sd)}" if sd is not None else mean)
            yield (arm.title(), bucket, run["status"], metrics["abstain"]["n_seeds"], *cells)


def _paired_rows(comparisons: Iterable[Row]) -> Iterable[Sequence[object]]:
    for row in comparisons:
        discordant, ci = row.get("discordant", {}), row.get("bootstrap_ci")
        yield (row["arm_a_id"], row["arm_b_id"], row["status"], row.get("paired_scored"),
               discordant.get("b"), discordant.get("c"), _pct(row.get("paired_delta")),
               row.get("mcnemar_pvalue"), f"[{_pct(ci[0])}, {_pct(ci[1])}]" if ci is not None else None)


def render_markdown(report: Row) -> str:
    hardware = report["hardware"]
    hw_line = f"Target hardware is {hardware['target_gpu']} with {hardware['target_vram_gb']} GB VRAM."
    if recorded := hardware.get("recorded_gpus"):
        hw_line += f" Recorded execution GPU(s): {', '.join(recorded)}."
    sections = ["# Foundry V2 GPU scorecard", "## Training metadata", hw_line]
    training_fields = ("base_model", "gpu_name", "global_step", "max_steps", "peak_vram_mb", "sample_count", "assistant_loss_tokens")
    sections.append(_table(("Run", "Status", "Base model", "Recorded GPU", "Step", "Max steps", "Peak VRAM (MB)",
                            "Samples", "Assistant loss tokens"), (
        (label, "pending" if metadata is None else "ok", *((metadata or {}).get(field) for field in training_fields))
        for label, metadata in report["training"].items()
    )))
    sections.append("Pass@1 uses scored episodes. Across-seed summaries use the sample SD of available scores.")
    for name, dataset in report["datasets"].items():
        sections.extend([
            f"## {name}",
            _table(("Run", "Bucket", "Status", "Scheduled", "Scored", *METRIC_HEADERS), _score_rows(dataset["runs"])),
            "### R1 mean ± SD",
            _table(("Arm", "Bucket", "Status", "Seeds", *METRIC_HEADERS), _mean_rows(dataset["r1_mean_sd"])),
            "### Paired comparisons",
            _table(("Arm A", "Arm B", "Status", "Paired scored", "b", "c", "Δ (A − B)", "Exact McNemar p (two-sided)",
                    "Family-clustered bootstrap 95% CI"), _paired_rows(dataset["comparisons"])),
        ])
    budget = report["budget_parity"]
    sections.extend([
        "## Budget parity",
        _table(("Manifest field", "Value"), (
            ("budget_match.matched", json.dumps(budget["matched"])),
            ("generation_relative_gap", _pct(budget["generation_relative_gap"])),
            ("loss_relative_gap", _pct(budget["loss_relative_gap"])),
            ("matched_budget_claim_eligible", json.dumps(budget["matched_budget_claim_eligible"])),
        )),
        "### Replay mix by assistant-loss tokens",
        _table(("Arm", "Fresh", "Normal replay", "Boundary replay"), (
            (arm, tokens.get("fresh"), tokens.get("normal_replay"), tokens.get("boundary_replay"))
            for arm, tokens in budget["replay_mix_loss_tokens"].items()
        )),
    ])
    if budget["reasons"]:
        sections.append("\n".join(f"- {reason}" for reason in budget["reasons"]))
    return "\n\n".join(sections) + "\n"


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results-dir", type=Path, default=RESULTS_DIR)
    parser.add_argument("--r1-dir", type=Path, default=R1_DIR)
    parser.add_argument("--dev-tasks", type=Path, default=DEV_TASKS)
    parser.add_argument("--json-out", type=Path, help="JSON output (default: RESULTS_DIR/gpu_scorecard.json)")
    parser.add_argument("--md-out", type=Path, help="Markdown output (default: stdout)")
    args = parser.parse_args(argv)
    json_out = args.json_out or args.results_dir / "gpu_scorecard.json"
    if args.md_out is not None and args.md_out.resolve() == json_out.resolve():
        parser.error("--json-out and --md-out require different paths")
    try:
        report = build_report(args.results_dir, args.r1_dir, args.dev_tasks)
        markdown = render_markdown(report)
        _write(json_out, json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        if args.md_out is None:
            print(markdown, end="")
        else:
            _write(args.md_out, markdown)
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    return 0


_ = Any
if __name__ == "__main__":
    raise SystemExit(main())
