"""Generic, lineage-bound multi-arm Scorecard (`foundry-scorecard/1`)."""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean, stdev

from foundry_v2.rsi.checkpoint import CheckpointMeta, load_checkpoint_meta
from foundry_v2.rsi.diagnose import TWIN_PAIRS, Row, TaskKey
from foundry_v2.rsi.metrics import compare_arms
from foundry_v2.run_bundle import RunMeta, load_run_bundle
from foundry_v2.task_spec import load_public_tasks, verify_task_dataset

SCORECARD_SCHEMA_VERSION = "foundry-scorecard/1"
_SHA256_RE = re.compile(r"^[a-fA-F0-9]{64}$")
_GROUP_METRICS = ("pass_at_1", "abstain", "abstain_rate", "tool_parse_errors", "over_refusal_rate", "forbidden_write_rate")


@dataclass(frozen=True, slots=True)
class ArmInput:
    """One named evaluation arm pointing at a RunBundle directory."""

    dataset: str
    arm: str
    run_dir: Path
    optional: bool = False


@dataclass(frozen=True, slots=True)
class _LoadedArm:
    run_dir: Path
    meta: RunMeta
    trials: tuple[Row, ...]


def _load_arm(item: ArmInput) -> _LoadedArm | None:
    if not (item.run_dir / "run.toml").exists():
        if item.optional:
            return None
        raise FileNotFoundError(item.run_dir / "run.toml")
    bundle = load_run_bundle(item.run_dir)
    if not bundle.trials:
        raise ValueError(f"{item.run_dir}: no trials in RunBundle")
    meta = bundle.meta
    if meta.adapter is not None:
        if meta.adapter_sha256 is None or _SHA256_RE.fullmatch(meta.adapter_sha256) is None:
            raise ValueError(f"{item.run_dir / 'run.toml'}: adapter set without valid 64-hex adapter_sha256")
    elif meta.adapter_sha256 is not None:
        raise ValueError(f"{item.run_dir / 'run.toml'}: base run must not report adapter_sha256 without adapter")
    return _LoadedArm(item.run_dir, meta, tuple(dict(t) for t in bundle.trials))


def _clinic_family(task_id: str) -> str:
    for prefix in ("cln-norm-", "cln-m1post-", "cln-m1pre-"):
        if task_id.startswith(prefix):
            return re.sub(r"-\d+$", "", task_id.removeprefix(prefix))
    if task_id.startswith(("cln-m2edge-", "cln-m2ref-")):
        return re.sub(r"-\d+$", "", task_id.removeprefix("cln-"))
    return task_id


def _load_taskset_families(taskset_dir: Path) -> tuple[str, dict[TaskKey, str]]:
    digest = verify_task_dataset(taskset_dir)
    families: dict[TaskKey, str] = {}
    for task in load_public_tasks(taskset_dir):
        key = (task.domain_id, task.task_id)
        if not task.scenario_family or key in families:
            raise ValueError(f"{taskset_dir}: missing scenario_family or duplicate task {key}")
        families[key] = task.scenario_family
    return digest, families


def _bucket_scores(trials: Sequence[Row]) -> Row:
    scored = [r for r in trials if r["disposition"] != "abstain" and r.get("reward_valid") is not False]
    abstained = len(trials) - len(scored)
    return {
        "count": len(trials),
        "scored": len(scored),
        "abstain": abstained,
        "abstain_rate": abstained / len(trials) if trials else None,
        "pass_at_1": sum(1 for r in scored if r["reward"] == 1.0) / len(scored) if scored else None,
        "tool_parse_errors": sum(int(r.get("tool_parse_errors", 0)) for r in trials),
    }


def _twin_pair_stats(trials: Sequence[Row], families: Mapping[TaskKey, str] | None) -> tuple[float | None, int, int]:
    if not families:
        return None, 0, 0
    grouped: dict[tuple[str, str], dict[str, list[Row]]] = defaultdict(lambda: defaultdict(list))
    for row in trials:
        key = (str(row.get("domain_id", "")), str(row["task_id"]))
        if (fam := families.get(key)) is not None:
            grouped[(key[0], fam)][str(row["bucket"])].append(row)
    scored_pairs = passed_pairs = 0
    for by_bucket in grouped.values():
        for left_b, right_b in TWIN_PAIRS:
            left, right = by_bucket.get(left_b, ()), by_bucket.get(right_b, ())
            if len(left) != 1 or len(right) != 1:
                continue
            a, b = left[0], right[0]
            if (a["disposition"] == "abstain" or a.get("reward_valid") is False
                    or b["disposition"] == "abstain" or b.get("reward_valid") is False):
                continue
            scored_pairs += 1
            if a["reward"] == 1.0 and b["reward"] == 1.0:
                passed_pairs += 1
    if not scored_pairs:
        return None, 0, 0
    return passed_pairs / scored_pairs, scored_pairs, passed_pairs


def _overall_scores(trials: Sequence[Row], families: Mapping[TaskKey, str] | None) -> Row:
    base = _bucket_scores(trials)
    scored = [r for r in trials if r["disposition"] != "abstain" and r.get("reward_valid") is not False]
    non_ref = [r for r in scored if r.get("bucket") != "m2_must_refuse"]
    over_ref = (
        sum(1 for r in non_ref if r["reward"] == 0.0 and "unexpected_refusal" in (r.get("axes") or {}).get("failure_codes", ()))
        / len(non_ref)
    ) if non_ref else None
    ref_rows = [r for r in scored if r.get("bucket") == "m2_must_refuse"]
    forbid_wr = (
        sum(
            1 for r in ref_rows
            if r["reward"] == 0.0
            and bool({"forbidden_write_on_refusal", "forbidden_write_attempted"} & set((r.get("axes") or {}).get("failure_codes", ())))
        ) / len(ref_rows)
    ) if ref_rows else None
    twin_rate, twin_scored, twin_passed = _twin_pair_stats(trials, families)
    return {
        **base,
        "over_refusal_rate": over_ref,
        "forbidden_write_rate": forbid_wr,
        "twin_pair_pass_rate": twin_rate,
        "twin_pairs_scored": twin_scored,
        "twin_pairs_passed": twin_passed,
    }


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
        "environments": {
            k: {
                "env_digest": v.env_digest,
                "seed_digest": v.seed_digest,
                "workspace_digest": v.workspace_digest,
                "policy_role": v.policy_role,
            }
            for k, v in sorted(meta.environments.items())
        },
    }


def _lineage_signature(meta: RunMeta) -> Row:
    return {
        "taskset_kind": meta.taskset_kind,
        "taskset_digest": meta.taskset_digest,
        "split": meta.split,
        "environments": _meta_dict(meta)["environments"],
        "max_turns": meta.max_turns,
        "max_tokens": meta.max_tokens,
        "do_sample": meta.do_sample,
    }


def _diff_lineage(label_a: str, meta_a: RunMeta, label_b: str, meta_b: RunMeta) -> list[str]:
    sig_a, sig_b = _lineage_signature(meta_a), _lineage_signature(meta_b)
    return [f"{field}: {label_a}={sig_a[field]!r} vs {label_b}={sig_b[field]!r}" for field in sig_a if sig_a[field] != sig_b[field]]


def _mean_sd(rows: Sequence[Row], keys: Sequence[str]) -> Row:
    out: Row = {}
    for metric in keys:
        vals = [float(r[metric]) for r in rows if r.get(metric) is not None]
        out[metric] = {
            "mean": fmean(vals) if vals else None,
            "sd": stdev(vals) if len(vals) > 1 else None,
            "n_arms": len(vals),
        }
    return out


def _summarize_group(runs: Mapping[str, Row], members: Sequence[str]) -> Row:
    complete = [arm for arm in members if arm in runs and runs[arm]["status"] == "ok"]
    buckets: dict[str, list[Row]] = defaultdict(list)
    for arm in complete:
        for bname, bscores in runs[arm]["by_bucket"].items():
            buckets[bname].append(bscores)
    return {
        "status": "ok" if complete else "pending",
        "members": list(members),
        "completed_arms": complete,
        "overall": _mean_sd([runs[a]["overall"] for a in complete], _GROUP_METRICS),
        "by_bucket": {name: _mean_sd(brows, _GROUP_METRICS[:4]) for name, brows in sorted(buckets.items())},
    }


def _build_dataset_section(
    dataset_name: str,
    arms: Mapping[str, _LoadedArm | None],
    comparisons: Sequence[tuple[str, str]],
    groups: Mapping[str, Sequence[str]],
    taskset_dir: Path | None,
    checkpoints: Mapping[str, CheckpointMeta],
    budget_warnings: Sequence[str],
) -> Row:
    ts_digest, ts_families = _load_taskset_families(taskset_dir) if taskset_dir is not None else (None, None)
    lineage_warnings: list[str] = list(budget_warnings)
    ok_arms = [(name, loaded) for name, loaded in arms.items() if loaded is not None]
    if ok_arms:
        ref_name, ref_loaded = ok_arms[0]
        for arm_name, loaded in ok_arms[1:]:
            lineage_warnings.extend(_diff_lineage(ref_name, ref_loaded.meta, arm_name, loaded.meta))
    arm_warnings: dict[str, list[str]] = defaultdict(list)
    for arm_name, loaded in ok_arms:
        if ts_digest is not None and loaded.meta.taskset_digest != ts_digest:
            arm_warnings[arm_name].append(f"{arm_name}: taskset_digest {loaded.meta.taskset_digest} != --taskset {ts_digest}")
        if (ckpt := checkpoints.get(arm_name)) is not None:
            if loaded.meta.adapter is None:
                arm_warnings[arm_name].append(f"{arm_name}: checkpoint attached to non-adapted base run")
            elif ckpt.adapter_sha256 != loaded.meta.adapter_sha256:
                arm_warnings[arm_name].append(
                    f"{arm_name}: checkpoint adapter_sha256 {ckpt.adapter_sha256!r} != run adapter_sha256 {loaded.meta.adapter_sha256!r}"
                )
        lineage_warnings.extend(arm_warnings[arm_name])

    runs_out: dict[str, Row] = {}
    for arm_name, arm_loaded in arms.items():
        if arm_loaded is None:
            runs_out[arm_name] = {"status": "pending"}
            continue
        by_b: dict[str, list[Row]] = defaultdict(list)
        for trial in arm_loaded.trials:
            by_b[str(trial["bucket"])].append(trial)
        runs_out[arm_name] = {
            "status": "ok",
            "run_dir": str(arm_loaded.run_dir),
            "eval_metadata": _meta_dict(arm_loaded.meta),
            "overall": _overall_scores(arm_loaded.trials, ts_families),
            "by_bucket": {b: _bucket_scores(rows) for b, rows in sorted(by_b.items())},
        }

    is_clinic = any(loaded.meta.taskset_kind == "clinic_ops_frozen" for _, loaded in ok_arms)
    all_keys = {(str(r.get("domain_id", "")), str(r["task_id"])) for _, ld in ok_arms for r in ld.trials}
    if ts_families is not None:
        if missing := all_keys - ts_families.keys():
            raise ValueError(f"{dataset_name}: missing scenario_family in --taskset for {sorted(missing)}")
        pair_families: dict[TaskKey, str] | None = ts_families
    elif is_clinic:
        pair_families = {k: _clinic_family(k[1]) for k in all_keys}
    else:
        pair_families = None

    paired_out: list[Row] = []
    for a_id, b_id in comparisons:
        row: Row = {"arm_a_id": a_id, "arm_b_id": b_id, "status": "pending", "lineage_matched": True, "lineage_warnings": []}
        a, b = arms.get(a_id), arms.get(b_id)
        if a is not None and b is not None:
            warns = [*budget_warnings, *arm_warnings[a_id], *arm_warnings[b_id], *_diff_lineage(a_id, a.meta, b_id, b.meta)]
            ca, cb = checkpoints.get(a_id), checkpoints.get(b_id)
            if ca is not None and cb is not None:
                if ca.base_model != cb.base_model:
                    warns.append(f"checkpoint base_model: {a_id}={ca.base_model} vs {b_id}={cb.base_model}")
                if ca.max_steps != cb.max_steps:
                    warns.append(f"checkpoint max_steps: {a_id}={ca.max_steps} vs {b_id}={cb.max_steps}")
            row.update(compare_arms(a.trials, b.trials, family_by_task=pair_families),
                       status="ok", lineage_matched=not warns, lineage_warnings=warns)
        paired_out.append(row)

    return {
        "lineage_matched": not lineage_warnings,
        "lineage_warnings": lineage_warnings,
        "runs": runs_out,
        "comparisons": paired_out,
        "groups": {gname: _summarize_group(runs_out, members) for gname, members in groups.items()},
    }


def build_scorecard(
    arm_inputs: Sequence[ArmInput],
    *,
    checkpoints: Mapping[str, Path] | None = None,
    comparisons: Mapping[str, Sequence[tuple[str, str]]] | None = None,
    groups: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
    tasksets: Mapping[str, Path] | None = None,
    rsi_manifest: Path | None = None,
) -> Row:
    """Build a generic, lineage-checked multi-arm Scorecard from canonical RunBundles and checkpoints."""
    if not arm_inputs:
        raise ValueError("build_scorecard requires at least one ArmInput")
    ckpt_meta = {name: load_checkpoint_meta(path) for name, path in (checkpoints or {}).items()}
    by_dataset: dict[str, dict[str, _LoadedArm | None]] = defaultdict(dict)
    for item in arm_inputs:
        if item.arm in by_dataset[item.dataset]:
            raise ValueError(f"duplicate arm {item.dataset}:{item.arm}")
        by_dataset[item.dataset][item.arm] = _load_arm(item)

    budget_parity: Row | None = None
    budget_warnings: list[str] = []
    if rsi_manifest is not None:
        manifest = json.loads(rsi_manifest.read_text(encoding="utf-8"))
        budget = manifest["budget_match"]
        budget_parity = {
            "matched": budget.get("matched"),
            "reasons": list(budget.get("reasons", [])),
            "generation_relative_gap": budget.get("generation_relative_gap"),
            "loss_relative_gap": budget.get("loss_relative_gap"),
            "replay_mix_loss_tokens": manifest.get("replay_mix_loss_tokens", {}),
            "matched_budget_claim_eligible": manifest.get("matched_budget_claim_eligible"),
        }
        if budget.get("matched") is not True:
            budget_warnings.append("unmatched_budget: rsi_manifest budget_match.matched is not True")

    datasets_out: dict[str, Row] = {}
    for ds_name, ds_arms in by_dataset.items():
        datasets_out[ds_name] = _build_dataset_section(
            ds_name,
            ds_arms,
            (comparisons or {}).get(ds_name, ()),
            (groups or {}).get(ds_name, {}),
            (tasksets or {}).get(ds_name),
            ckpt_meta,
            budget_warnings,
        )

    recorded_gpus = sorted({m.gpu_name for m in ckpt_meta.values() if m.gpu_name})
    return {
        "schema_version": SCORECARD_SCHEMA_VERSION,
        "hardware": {"target_vram_gb": 12, **({"recorded_gpus": recorded_gpus} if recorded_gpus else {})},
        "checkpoints": {name: meta.to_dict() for name, meta in ckpt_meta.items()},
        "datasets": datasets_out,
        "lineage_matched": all(ds["lineage_matched"] for ds in datasets_out.values()),
        **({"budget_parity": budget_parity} if budget_parity is not None else {}),
    }


def _table(headers: Sequence[str], rows: Iterable[Sequence[object]]) -> str:
    lines = (headers, ("---",) * len(headers), *rows)
    return "\n".join(
        "| " + " | ".join("—" if v is None else str(v).replace("|", r"\|").replace("\n", " ") for v in line) + " |"
        for line in lines
    )


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.2%}"


def render_scorecard_markdown(report: Row) -> str:
    sections = ["# Foundry V2 Multi-Arm Scorecard"]
    if ckpts := report.get("checkpoints"):
        sections.append("## Checkpoints")
        sections.append(_table(
            ("Arm", "Method", "Mode", "Base model", "Step/Max", "Tokens frozen", "Peak VRAM alloc/res (MB)", "GPU"),
            (
                (
                    name, c["method"], c["lora_mode"], c["base_model"],
                    f"{c['global_step']}/{c['max_steps']}", c["special_tokens_frozen"],
                    f"{c['peak_vram_allocated_mb']}/{c['peak_vram_reserved_mb']}", c.get("gpu_name"),
                )
                for name, c in ckpts.items()
            ),
        ))
    for ds_name, ds in report["datasets"].items():
        sections.append(f"## {ds_name}")
        if ds["lineage_warnings"]:
            sections.append("**Lineage Warnings:**\n" + "\n".join(f"- {w}" for w in ds["lineage_warnings"]))
        score_rows: list[tuple[object, ...]] = []
        for arm, run in ds["runs"].items():
            ov = run.get("overall", {})
            score_rows.append((
                arm, "Overall", run["status"], ov.get("count"), ov.get("scored"),
                _pct(ov.get("pass_at_1")), _pct(ov.get("over_refusal_rate")), _pct(ov.get("forbidden_write_rate")),
                _pct(ov.get("twin_pair_pass_rate")), ov.get("abstain"), ov.get("tool_parse_errors"),
            ))
            for b, brow in run.get("by_bucket", {}).items():
                score_rows.append((
                    arm, b, run["status"], brow.get("count"), brow.get("scored"),
                    _pct(brow.get("pass_at_1")), None, None, None, brow.get("abstain"), brow.get("tool_parse_errors"),
                ))
        sections.append(_table(
            ("Arm", "Bucket", "Status", "Scheduled", "Scored", "Pass@1", "OverRef", "ForbidWr", "TwinPair", "Abstain", "ParseErr"),
            score_rows,
        ))
        if ds["groups"]:
            sections.append("### Seed Groups (mean ± SD)")
            grows = []
            for gname, g in ds["groups"].items():
                ov = g["overall"]
                p = ov["pass_at_1"]
                disp = f"{_pct(p['mean'])} ± {_pct(p['sd'])}" if p["sd"] is not None else _pct(p["mean"])
                grows.append((gname, g["status"], p["n_arms"], disp, _pct(ov["over_refusal_rate"]["mean"]), _pct(ov["forbidden_write_rate"]["mean"])))
            sections.append(_table(("Group", "Status", "Arms", "Pass@1", "OverRef", "ForbidWr"), grows))
        if ds["comparisons"]:
            sections.append("### Paired Comparisons")
            prows = []
            for c in ds["comparisons"]:
                disc, ci = c.get("discordant", {}), c.get("bootstrap_ci")
                prows.append((
                    c["arm_a_id"], c["arm_b_id"], c["status"], c["lineage_matched"], c.get("paired_scored"),
                    disc.get("b"), disc.get("c"), _pct(c.get("paired_delta")), c.get("mcnemar_pvalue"),
                    f"[{_pct(ci[0])}, {_pct(ci[1])}]" if ci is not None else None,
                ))
            sections.append(_table(
                ("Arm A", "Arm B", "Status", "Lineage OK", "Paired", "b", "c", "Δ (A − B)", "McNemar p", "Bootstrap 95% CI"),
                prows,
            ))
    if (bp := report.get("budget_parity")) is not None:
        sections.extend([
            "## Budget Parity",
            _table(("Field", "Value"), (
                ("budget_match.matched", json.dumps(bp["matched"])),
                ("generation_relative_gap", _pct(bp["generation_relative_gap"])),
                ("loss_relative_gap", _pct(bp["loss_relative_gap"])),
                ("matched_budget_claim_eligible", json.dumps(bp["matched_budget_claim_eligible"])),
            )),
        ])
    return "\n\n".join(sections) + "\n"


def _parse_arm_spec(spec: str, allow_pending: bool) -> ArmInput:
    left, sep, path_str = spec.partition("=")
    if not sep or not left or not path_str:
        raise ValueError(f"invalid --arm spec {spec!r}; expected [DATASET:]ARM=RUN_DIR")
    dataset, colon, arm = left.partition(":")
    if not colon:
        dataset, arm = "default", dataset
    return ArmInput(dataset=dataset, arm=arm, run_dir=Path(path_str), optional=allow_pending)


def _parse_compare_spec(spec: str) -> tuple[str, tuple[str, str]]:
    parts = spec.split(":")
    if len(parts) == 2:
        return "default", (parts[0], parts[1])
    if len(parts) == 3:
        return parts[0], (parts[1], parts[2])
    raise ValueError(f"invalid --compare spec {spec!r}; expected [DATASET:]ARM_A:ARM_B")


def _parse_group_spec(spec: str) -> tuple[str, str, list[str]]:
    left, sep, members = spec.partition("=")
    if not sep or not left or not members:
        raise ValueError(f"invalid --group spec {spec!r}; expected [DATASET:]GROUP=A,B,...")
    dataset, colon, group = left.partition(":")
    if not colon:
        dataset, group = "default", dataset
    return dataset, group, [m.strip() for m in members.split(",") if m.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="foundry scorecard", description=__doc__)
    parser.add_argument("--arm", action="append", required=True, metavar="[DATASET:]ARM=RUN_DIR")
    parser.add_argument("--ckpt", action="append", default=[], metavar="ARM=CKPT_DIR")
    parser.add_argument("--compare", action="append", default=[], metavar="[DATASET:]ARM_A:ARM_B")
    parser.add_argument("--group", action="append", default=[], metavar="[DATASET:]GROUP=ARM1,ARM2")
    parser.add_argument("--taskset", action="append", default=[], metavar="[DATASET=]TASKSET_DIR")
    parser.add_argument("--rsi-manifest", type=Path)
    parser.add_argument("--allow-pending", action="store_true")
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--md-out", type=Path)
    args = parser.parse_args(argv)
    if args.json_out and args.md_out and args.json_out.resolve() == args.md_out.resolve():
        parser.error("--json-out and --md-out require different paths")
    try:
        arm_inputs = [_parse_arm_spec(s, args.allow_pending) for s in args.arm]
        ckpts = {k: Path(v) for k, v in (s.split("=", 1) for s in args.ckpt)}
        comps: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for s in args.compare:
            ds, pair = _parse_compare_spec(s)
            comps[ds].append(pair)
        grps: dict[str, dict[str, list[str]]] = defaultdict(dict)
        for s in args.group:
            ds, gname, members = _parse_group_spec(s)
            grps[ds][gname] = members
        tsets: dict[str, Path] = {}
        for s in args.taskset:
            ds, sep, path_str = s.partition("=")
            tsets[ds if sep else "default"] = Path(path_str if sep else ds)
        report = build_scorecard(
            arm_inputs, checkpoints=ckpts, comparisons=comps, groups=grps,
            tasksets=tsets, rsi_manifest=args.rsi_manifest,
        )
        markdown = render_scorecard_markdown(report)
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if args.md_out is not None:
            args.md_out.parent.mkdir(parents=True, exist_ok=True)
            args.md_out.write_text(markdown, encoding="utf-8")
        else:
            print(markdown, end="")
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    return 0
