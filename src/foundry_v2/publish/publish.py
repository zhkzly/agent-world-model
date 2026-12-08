"""Artifact 4: DerivedDataset (`foundry-derived-dataset/1`) publisher & verifier with split isolation."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, cast

import typer

from foundry_v2.publish.cli_util import run_cli
from foundry_v2.publish.dataset import QWEN_MODEL, export_verified_sft
from foundry_v2.publish.dpo import build_contrastive_dpo_pairs
from foundry_v2.publish.guards import SEALED_OOD_DOMAINS, Row, check_domains, episode_view
from foundry_v2.run_bundle import (
    LoadedRunBundle,
    load_run_bundle,
    read_jsonl,
    reject_symlink,
    sha256_file,
    verify_sha256_manifest,
    write_jsonl,
    write_sha256_manifest,
)
from foundry_v2.task_spec import (
    LoadedTaskDataset,
    PublicTask,
    load_public_tasks,
    load_task_dataset,
    verify_task_dataset,
)

DERIVED_DATASET_SCHEMA = "foundry-derived-dataset/1"
type PublishPurpose = Literal["train_sft", "train_dpo", "eval_benchmark", "full_archive"]
type TrainFormat = Literal["sft", "dpo"]
_PURPOSES = frozenset({"train_sft", "train_dpo", "eval_benchmark", "full_archive"})


def _load_bundle(source: Path | LoadedRunBundle) -> LoadedRunBundle:
    return source if isinstance(source, LoadedRunBundle) else load_run_bundle(source)


def _check_train_run(run: LoadedRunBundle, taskset: LoadedTaskDataset, label: str) -> None:
    if run.meta.split != "train":
        raise ValueError(f"{label} RunBundle must have split='train', got {run.meta.split!r}")
    if any(env.policy_role == "sealed_ood_eval" for env in run.meta.environments.values()):
        raise ValueError(f"{label} RunBundle contains sealed_ood_eval environment")
    if blocked := set(run.meta.environments) & SEALED_OOD_DOMAINS:
        raise ValueError(f"{label} RunBundle contains sealed OOD domain(s): {sorted(blocked)}")
    if run.meta.taskset_digest != taskset.digest:
        raise ValueError(f"{label} RunBundle taskset_digest {run.meta.taskset_digest} != TaskDataset {taskset.digest}")


def _allowed_train_domains(taskset: LoadedTaskDataset) -> tuple[str, ...]:
    domains = tuple(sorted({bp.domain_id for bp in taskset.blueprints if bp.split == "train"}))
    if not domains:
        raise ValueError("TaskDataset contains no train split tasks")
    check_domains(domains, domains)
    return domains


def _public_eval_rows(tasks: Sequence[PublicTask], run: LoadedRunBundle | None, split: str) -> list[Row]:
    by_key: dict[tuple[str, str], list[Row]] = {}
    if run is not None:
        for trial in run.trials:
            view = episode_view(trial)
            by_key.setdefault((str(view["domain_id"]), str(view["task_id"])), []).append({
                "disposition": view.get("disposition"),
                "reward": view.get("reward"),
                "reward_valid": view.get("reward_valid"),
                "turns": view.get("turns", []),
                "final_text": view.get("final_text"),
            })
    rows: list[Row] = []
    for task in tasks:
        row: Row = {
            "domain_id": task.domain_id,
            "task_id": task.task_id,
            "scenario_family": task.scenario_family,
            "complexity": task.complexity,
            "instruction": task.instruction,
            "reset_start": task.reset_start,
            "allow_extended_output": task.allow_extended_output,
            "style_register": task.style_register,
            "split": split,
            "eval_only": True,
        }
        if (trials := by_key.get((task.domain_id, task.task_id))) is not None:
            row["trials"] = trials
        rows.append(row)
    return rows


def _sealed_run_rows(run: LoadedRunBundle) -> list[Row]:
    rows: list[Row] = []
    for trial in run.trials:
        view = episode_view(trial)
        rows.append({
            "domain_id": str(view["domain_id"]),
            "task_id": str(view["task_id"]),
            "bucket": str(view["bucket"]),
            "instruction": str(view.get("instruction", "")),
            "split": "sealed_ood",
            "eval_only": True,
            "disposition": view.get("disposition"),
            "reward": view.get("reward"),
            "reward_valid": view.get("reward_valid"),
        })
    return rows


def _emit_train_split(
    out_dir: Path,
    *,
    taskset: LoadedTaskDataset,
    train_run: LoadedRunBundle | None,
    chosen_run: LoadedRunBundle | None,
    rejected_run: LoadedRunBundle | None,
    token_counter: Any,
    max_seq_tokens: int,
    max_pairs_by_bucket: Mapping[str, int] | None,
    max_refusal_share: float | None,
) -> tuple[TrainFormat, int, set[str], dict[str, str]]:
    allowed = _allowed_train_domains(taskset)
    out_path = out_dir / "splits" / "train.jsonl"
    if train_run is not None:
        _check_train_run(train_run, taskset, "train")
        stats = export_verified_sft(
            train_run, taskset, out_path=out_path, allowed_domains=allowed,
            allowed_split="train", max_seq_tokens=max_seq_tokens, token_counter=token_counter,
        )
        if int(stats["count"]) < 1:
            raise ValueError("train_sft export produced 0 eligible training rows")
        return "sft", int(stats["count"]), set(allowed), {"train": train_run.digest}
    assert chosen_run is not None and rejected_run is not None
    _check_train_run(chosen_run, taskset, "chosen")
    _check_train_run(rejected_run, taskset, "rejected")
    bucket_caps = {"m2_must_refuse": 1} if max_pairs_by_bucket is None else max_pairs_by_bucket
    pairs, _ = build_contrastive_dpo_pairs(
        chosen_run, rejected_run, taskset, out_path=out_path, allowed_domains=allowed,
        token_counter=token_counter, max_seq_tokens=max_seq_tokens,
        max_pairs_by_bucket=bucket_caps, max_refusal_share=max_refusal_share,
    )
    if not pairs:
        raise ValueError("train_dpo export produced 0 eligible contrastive DPO pairs")
    return "dpo", len(pairs), {str(p["domain_id"]) for p in pairs}, {"chosen": chosen_run.digest, "rejected": rejected_run.digest}


def _emit_eval_splits(
    out_dir: Path,
    *,
    taskset_dir: Path | None,
    dev_run: LoadedRunBundle | None,
    sealed_run: LoadedRunBundle | None,
    require_nonempty: bool,
) -> tuple[dict[str, int], set[str], str | None, dict[str, str]]:
    counts: dict[str, int] = {}
    domains: set[str] = set()
    run_digests: dict[str, str] = {}
    taskset_digest: str | None = None
    if dev_run is not None and dev_run.meta.split != "dev_holdout":
        raise ValueError(f"dev_run must have split='dev_holdout', got {dev_run.meta.split!r}")
    if sealed_run is not None:
        if sealed_run.meta.split != "sealed_ood" or any(e.policy_role != "sealed_ood_eval" for e in sealed_run.meta.environments.values()):
            raise ValueError(f"sealed_run must be sealed_ood with sealed_ood_eval role, got split={sealed_run.meta.split!r}")
        if not sealed_run.trials:
            raise ValueError("sealed_run contains 0 trials")
    pub_tasks = load_public_tasks(taskset_dir) if taskset_dir is not None else ()
    taskset_digest = verify_task_dataset(taskset_dir) if taskset_dir is not None else None
    dev_tasks = [t for t in pub_tasks if t.split == "dev_holdout"]
    sealed_tasks = [t for t in pub_tasks if t.split == "sealed_ood"]
    if sealed_tasks:
        if dev_run is not None:
            raise ValueError("cannot mix dev_run with sealed_ood TaskDataset")
        if sealed_run is not None:
            if sealed_run.meta.taskset_kind != "task_dataset" or sealed_run.meta.taskset_digest != taskset_digest:
                raise ValueError(f"sealed_run taskset mismatch against sealed_ood TaskDataset {taskset_digest}")
            run_digests["sealed_ood"] = sealed_run.digest
        counts["sealed_ood"] = write_jsonl(out_dir / "splits" / "sealed_ood.jsonl", _public_eval_rows(sealed_tasks, sealed_run, "sealed_ood"))
        domains.update(t.domain_id for t in sealed_tasks)
        return counts, domains, taskset_digest, run_digests
    if sealed_run is not None:
        rows = _sealed_run_rows(sealed_run)
        counts["sealed_ood"] = write_jsonl(out_dir / "splits" / "sealed_ood.jsonl", rows)
        domains.update(str(r["domain_id"]) for r in rows)
        run_digests["sealed_ood"] = sealed_run.digest
    if taskset_dir is not None:
        if dev_run is not None and dev_run.meta.taskset_digest != taskset_digest:
            raise ValueError(f"dev_run taskset_digest {dev_run.meta.taskset_digest} != TaskDataset {taskset_digest}")
        if dev_tasks:
            counts["dev_holdout"] = write_jsonl(out_dir / "splits" / "dev_holdout.jsonl", _public_eval_rows(dev_tasks, dev_run, "dev_holdout"))
            domains.update(t.domain_id for t in dev_tasks)
            if dev_run is not None:
                run_digests["dev_holdout"] = dev_run.digest
        elif dev_run is not None or (require_nonempty and not counts):
            raise ValueError(f"TaskDataset {taskset_dir} contains 0 dev_holdout tasks")
    elif dev_run is not None:
        raise ValueError("dev_run requires --taskset for public task grounding")
    if require_nonempty and not counts:
        raise ValueError("eval_benchmark requires at least one non-empty dev_holdout or sealed_ood input")
    return counts, domains, taskset_digest, run_digests


def _write_manifest(out_dir: Path, card: Row) -> None:
    (out_dir / "dataset_card.json").write_text(json.dumps(card, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    write_sha256_manifest(out_dir, ("dataset_card.json", *sorted(card["files"])))


def _clear_stale_splits(out_dir: Path) -> None:
    if (splits_dir := out_dir / "splits").is_symlink():
        raise ValueError(f"splits/ cannot be a symlink: {splits_dir}")
    for child in splits_dir.iterdir() if splits_dir.is_dir() else ():
        reject_symlink(child, child.name)
        if child.is_file():
            child.unlink()


def publish_dataset(
    out_dir: Path,
    *,
    purpose: PublishPurpose,
    taskset_dir: Path | None = None,
    train_run: Path | LoadedRunBundle | None = None,
    chosen_run: Path | LoadedRunBundle | None = None,
    rejected_run: Path | LoadedRunBundle | None = None,
    dev_run: Path | LoadedRunBundle | None = None,
    sealed_run: Path | LoadedRunBundle | None = None,
    token_counter: Any = None,
    max_seq_tokens: int = 4096,
    max_pairs_by_bucket: Mapping[str, int] | None = None,
    max_refusal_share: float | None = 0.4,
) -> Row:
    """Publish a self-describing DerivedDataset bundle with strict split isolation."""
    if purpose not in _PURPOSES:
        raise ValueError(f"unsupported publish purpose: {purpose!r}")
    reject_symlink(out_dir, "out_dir")
    t_run, c_run, r_run, d_run, s_run = (_load_bundle(x) if x is not None else None
                                         for x in (train_run, chosen_run, rejected_run, dev_run, sealed_run))
    _clear_stale_splits(out_dir)
    if purpose == "train_sft" and (taskset_dir is None or t_run is None or any((c_run, r_run, d_run, s_run))):
        raise ValueError("train_sft requires taskset_dir and train_run only (no dev/sealed/dpo inputs)")
    if purpose == "train_dpo" and (taskset_dir is None or c_run is None or r_run is None or any((t_run, d_run, s_run))):
        raise ValueError("train_dpo requires taskset_dir, chosen_run, and rejected_run only")
    if purpose == "eval_benchmark" and any((t_run, c_run, r_run)):
        raise ValueError("eval_benchmark forbids train_run / chosen_run / rejected_run inputs")
    if (t_run is not None and (c_run is not None or r_run is not None)) or ((c_run is None) != (r_run is None)):
        raise ValueError("cannot mix train_run (sft) with chosen_run/rejected_run (dpo), and DPO requires both pairs")

    row_counts, domains, run_digests = dict[str, int](), set[str](), dict[str, str]()
    taskset_digest: str | None = None
    train_format: TrainFormat | None = None
    if t_run is not None or c_run is not None:
        if taskset_dir is None:
            raise ValueError(f"{purpose} train export requires taskset_dir")
        if "sealed_ood" in (ts := load_task_dataset(taskset_dir)).meta.splits:
            raise ValueError("sealed_ood TaskDataset forbidden in train export")
        taskset_digest = ts.digest
        train_format, row_counts["train"], doms, rdig = _emit_train_split(
            out_dir, taskset=ts, train_run=t_run, chosen_run=c_run, rejected_run=r_run,
            token_counter=token_counter, max_seq_tokens=max_seq_tokens,
            max_pairs_by_bucket=max_pairs_by_bucket, max_refusal_share=max_refusal_share,
        )
        domains.update(doms)
        run_digests.update(rdig)
    if purpose in ("eval_benchmark", "full_archive"):
        ecounts, doms, tdig, rdig = _emit_eval_splits(
            out_dir, taskset_dir=taskset_dir, dev_run=d_run, sealed_run=s_run, require_nonempty=(purpose == "eval_benchmark"),
        )
        row_counts.update(ecounts)
        domains.update(doms)
        taskset_digest = taskset_digest or tdig
        run_digests.update(rdig)
    if not row_counts:
        raise ValueError(f"{purpose} requires at least one non-empty split input")

    splits = [s for s in ("train", "dev_holdout", "sealed_ood") if s in row_counts]
    files = {f"splits/{s}.jsonl": sha256_file(out_dir / "splits" / f"{s}.jsonl") for s in splits}
    card: Row = {
        "schema_version": DERIVED_DATASET_SCHEMA,
        "purpose": purpose,
        "train_format": train_format,
        "splits": splits,
        "trainable_splits": ["train"] if ("train" in splits and train_format is not None) else [],
        "domains": sorted(domains),
        "row_counts": row_counts,
        "source_taskset_digest": taskset_digest,
        "source_run_digests": run_digests,
        "sealed_ood_included": "sealed_ood" in splits,
        "dev_holdout_included": "dev_holdout" in splits,
        "files": files,
    }
    _write_manifest(out_dir, card)
    return card


def _verify_split_rows(path: Path, split: str, train_format: str | None) -> int:
    rows = read_jsonl(path)
    for idx, row in enumerate(rows, 1):
        if split == "train":
            if row.get("split") != "train" or row.get("domain_id") in SEALED_OOD_DOMAINS or row.get("eval_only") is True:
                raise ValueError(f"{path}:{idx}: forbidden split/domain/eval_only row in train split")
            if train_format == "sft" and "messages" not in row:
                raise ValueError(f"{path}:{idx}: SFT train row missing 'messages'")
            if train_format == "dpo" and not {"prompt", "chosen", "rejected"} <= row.keys():
                raise ValueError(f"{path}:{idx}: DPO train row missing prompt/chosen/rejected")
        else:
            if row.get("split") != split or row.get("eval_only") is not True:
                raise ValueError(f"{path}:{idx}: eval split row must carry split={split!r} and eval_only=True")
            if split == "dev_holdout" and row.get("domain_id") in SEALED_OOD_DOMAINS:
                raise ValueError(f"{path}:{idx}: sealed OOD domain forbidden in dev_holdout split")
    return len(rows)


def _verify_card_contract(card: Row, card_path: Path) -> tuple[list[str], str | None, dict[str, str]]:
    if not isinstance(card, dict) or card.get("schema_version") != DERIVED_DATASET_SCHEMA:
        raise ValueError(f"{card_path}: unsupported schema_version")
    purpose = card.get("purpose")
    if purpose not in _PURPOSES:
        raise ValueError(f"{card_path}: invalid purpose {purpose!r}")
    splits = card.get("splits")
    if (not isinstance(splits, list) or not splits or len(set(splits)) != len(splits)
            or not set(splits) <= {"train", "dev_holdout", "sealed_ood"}):
        raise ValueError(f"{card_path}: invalid splits {splits!r}")
    files = card.get("files")
    expected_split_files = {f"splits/{s}.jsonl" for s in splits}
    if not isinstance(files, dict) or set(files) != expected_split_files:
        raise ValueError(f"{card_path}: files keys {sorted(files) if isinstance(files, dict) else files!r} != {sorted(expected_split_files)}")
    row_counts = card.get("row_counts")
    if (not isinstance(row_counts, dict) or set(row_counts) != set(splits)
            or any(type(v) is not int or v <= 0 for v in row_counts.values())):
        raise ValueError(f"{card_path}: invalid row_counts {row_counts!r}")
    if card.get("sealed_ood_included") is not ("sealed_ood" in splits):
        raise ValueError(f"{card_path}: sealed_ood_included mismatch")
    if card.get("dev_holdout_included") is not ("dev_holdout" in splits):
        raise ValueError(f"{card_path}: dev_holdout_included mismatch")
    train_fmt = card.get("train_format")
    trainable = card.get("trainable_splits")
    if purpose == "train_sft":
        ok = splits == ["train"] and train_fmt == "sft" and trainable == ["train"]
    elif purpose == "train_dpo":
        ok = splits == ["train"] and train_fmt == "dpo" and trainable == ["train"]
    elif purpose == "eval_benchmark":
        ok = "train" not in splits and train_fmt is None and trainable == []
    else:
        has_train = "train" in splits
        ok = (trainable == (["train"] if has_train else [])
              and (train_fmt in ("sft", "dpo") if has_train else train_fmt is None))
    if not ok:
        raise ValueError(f"{card_path}: purpose={purpose!r} inconsistent with splits/train_format/trainable_splits")
    return [str(s) for s in splits], cast(str | None, train_fmt), cast(dict[str, str], files)


def verify_derived_dataset(out_dir: Path) -> Row:
    """Verify DerivedDataset card, MANIFEST.sha256, top-level & splits hygiene, and split purity."""
    reject_symlink(out_dir, "DerivedDataset directory")
    if not out_dir.is_dir():
        raise FileNotFoundError(out_dir)
    top_entries = set()
    for c in out_dir.iterdir():
        reject_symlink(c, c.name)
        top_entries.add(c.name)
    expected_top = {"dataset_card.json", "MANIFEST.sha256", "splits"}
    if top_entries != expected_top:
        raise ValueError(f"{out_dir}: unexpected or missing top-level entries {sorted(top_entries)} vs {sorted(expected_top)}")
    card_path, splits_dir = out_dir / "dataset_card.json", out_dir / "splits"
    if not card_path.is_file() or not (out_dir / "MANIFEST.sha256").is_file() or not splits_dir.is_dir():
        raise ValueError(f"{out_dir}: malformed DerivedDataset entry types")
    _, train_fmt, files = _verify_card_contract(card := json.loads(card_path.read_text(encoding="utf-8")), card_path)
    actual_splits = set()
    for c in splits_dir.iterdir():
        reject_symlink(c, c.name)
        if not c.is_file():
            raise ValueError(f"unexpected entry under splits/: {c}")
        actual_splits.add(f"splits/{c.name}")
    if actual_splits != set(files):
        raise ValueError(f"unexpected or missing split files: disk={sorted(actual_splits)} card={sorted(files)}")
    verify_sha256_manifest(out_dir, ["dataset_card.json", *files])
    for rel, expected_sha in files.items():
        if sha256_file(out_dir / rel) != expected_sha:
            raise ValueError(f"{rel}: card/manifest digest mismatch")
        if _verify_split_rows(out_dir / rel, Path(rel).stem, train_fmt) != card["row_counts"][Path(rel).stem]:
            raise ValueError(f"{rel}: row count != declared {card['row_counts'][Path(rel).stem]}")
    return cast(Row, card)


def resolve_train_jsonl(source: Path, *, expected_format: TrainFormat) -> Path:
    """Resolve either a JSONL file or a verified DerivedDataset directory for training (fail-closed)."""
    if source.is_symlink():
        raise ValueError(f"training dataset path cannot be a symlink: {source}")
    if source.is_dir():
        card = verify_derived_dataset(source)
        if "train" not in card.get("trainable_splits", ()):
            raise ValueError(f"{source}: DerivedDataset purpose={card.get('purpose')!r} has no trainable 'train' split")
        if card.get("train_format") != expected_format:
            raise ValueError(f"{source}: expected train_format={expected_format!r}, got {card.get('train_format')!r}")
        return source / "splits" / "train.jsonl"
    if not source.is_file():
        raise FileNotFoundError(source)
    return source


def iter_train_rows(source: Path, max_seq_len: int, *, expected_format: TrainFormat) -> list[Row]:
    """Load and validate train-only rows, rejecting sealed OOD, dev_holdout, eval_only, and format mismatches."""
    if not 0 < max_seq_len <= 8192:
        raise ValueError("max_seq_len must be between 1 and 8192")
    jsonl_path = resolve_train_jsonl(source, expected_format=expected_format)
    rows: list[Row] = []
    for line_no, row in enumerate(read_jsonl(jsonl_path), 1):
        if row.get("domain_id") in SEALED_OOD_DOMAINS:
            raise ValueError(f"{jsonl_path}:{line_no}: sealed OOD domain {row.get('domain_id')!r}")
        if row.get("split") != "train":
            raise ValueError(f"{jsonl_path}:{line_no}: training requires explicit split='train', got {row.get('split')!r}")
        if row.get("eval_only") is True:
            raise ValueError(f"{jsonl_path}:{line_no}: eval_only row forbidden in training")
        if expected_format == "sft" and "messages" not in row:
            raise ValueError(f"{jsonl_path}:{line_no}: SFT row missing 'messages'")
        if expected_format == "dpo" and not {"prompt", "chosen", "rejected"} <= row.keys():
            raise ValueError(f"{jsonl_path}:{line_no}: DPO row missing prompt/chosen/rejected")
        rows.append(row)
    if not rows:
        raise ValueError(f"{jsonl_path}: empty {expected_format} training dataset")
    return rows


def _cli_publish(
    ctx: typer.Context,
    purpose: Annotated[Literal["train_sft", "train_dpo", "eval_benchmark", "full_archive"], typer.Option("--purpose")],
    out: Annotated[Path, typer.Option("--out")],
    taskset: Annotated[Path | None, typer.Option("--taskset")] = None,
    train_run: Annotated[Path | None, typer.Option("--train-run")] = None,
    chosen_run: Annotated[Path | None, typer.Option("--chosen-run")] = None,
    rejected_run: Annotated[Path | None, typer.Option("--rejected-run")] = None,
    dev_run: Annotated[Path | None, typer.Option("--dev-run")] = None,
    sealed_run: Annotated[Path | None, typer.Option("--sealed-run")] = None,
    tokenizer: Annotated[str | None, typer.Option("--tokenizer", help=f"Optional HF tokenizer path/ID (e.g. {QWEN_MODEL}).")] = None,
    local_files_only: Annotated[bool, typer.Option("--local-files-only")] = False,
    max_seq_tokens: Annotated[int, typer.Option("--max-seq-tokens")] = 4096,
    max_refusal_share: Annotated[float, typer.Option("--max-refusal-share")] = 0.4,
    no_refusal_cap: Annotated[bool, typer.Option("--no-refusal-cap")] = False,
) -> int:
    loader = ctx.obj
    if tokenizer and loader is None:
        raise ValueError("HF tokenizer requested without token_counter_loader (invoke via `foundry` CLI)")
    token_counter = loader(tokenizer, local_files_only) if tokenizer and loader else None
    card = publish_dataset(
        out, purpose=purpose, taskset_dir=taskset, train_run=train_run,
        chosen_run=chosen_run, rejected_run=rejected_run, dev_run=dev_run, sealed_run=sealed_run,
        token_counter=token_counter, max_seq_tokens=max_seq_tokens,
        max_refusal_share=None if no_refusal_cap else max_refusal_share,
    )
    print(json.dumps(card, indent=2, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None, *, token_counter_loader: Callable[[str, bool], Any] | None = None) -> int:
    return run_cli(_cli_publish, argv, prog="foundry dataset publish", obj=token_counter_loader, help_text=__doc__)
