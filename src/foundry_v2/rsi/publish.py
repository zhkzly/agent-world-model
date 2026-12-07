"""Artifact 4: DerivedDataset (`foundry-derived-dataset/1`) publisher & verifier with split isolation."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, Literal, cast

from foundry_v2.env_gen.loader import file_sha256
from foundry_v2.rsi.dataset import QWEN_MODEL, export_verified_sft
from foundry_v2.rsi.diagnose import SEALED_OOD_DOMAINS, Row, check_domains, episode_view
from foundry_v2.rsi.dpo import build_contrastive_dpo_pairs
from foundry_v2.run_bundle import LoadedRunBundle, load_run_bundle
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


def _reject_symlink(path: Path, label: str = "path") -> None:
    if path.is_symlink():
        raise ValueError(f"{label} cannot be a symlink: {path}")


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


def _write_jsonl(path: Path, rows: Iterable[Row]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            count += 1
    return count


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
    pairs, _ = build_contrastive_dpo_pairs(
        chosen_run, rejected_run, taskset, out_path=out_path, allowed_domains=allowed,
        token_counter=token_counter, max_seq_tokens=max_seq_tokens,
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
        is_sealed = sealed_run.meta.split == "sealed_ood" or any(
            e.policy_role == "sealed_ood_eval" for e in sealed_run.meta.environments.values()
        )
        if not is_sealed:
            raise ValueError(f"sealed_run must be sealed_ood, got split={sealed_run.meta.split!r}")
        rows = _sealed_run_rows(sealed_run)
        if not rows:
            raise ValueError("sealed_run contains 0 trials")
        counts["sealed_ood"] = _write_jsonl(out_dir / "splits" / "sealed_ood.jsonl", rows)
        domains.update(str(r["domain_id"]) for r in rows)
        run_digests["sealed_ood"] = sealed_run.digest
    if taskset_dir is not None:
        taskset_digest = verify_task_dataset(taskset_dir)
        if dev_run is not None and dev_run.meta.taskset_digest != taskset_digest:
            raise ValueError(f"dev_run taskset_digest {dev_run.meta.taskset_digest} != TaskDataset {taskset_digest}")
        dev_tasks = [t for t in load_public_tasks(taskset_dir) if t.split == "dev_holdout"]
        if dev_tasks:
            rows = _public_eval_rows(dev_tasks, dev_run, "dev_holdout")
            counts["dev_holdout"] = _write_jsonl(out_dir / "splits" / "dev_holdout.jsonl", rows)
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
    card_path = out_dir / "dataset_card.json"
    card_path.write_text(json.dumps(card, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    entries = [("dataset_card.json", file_sha256(card_path)), *sorted(card["files"].items())]
    manifest_lines = [f"{digest}  {rel}" for rel, digest in entries]
    (out_dir / "MANIFEST.sha256").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")


def _clear_stale_splits(out_dir: Path) -> None:
    splits_dir = out_dir / "splits"
    if splits_dir.is_symlink():
        raise ValueError(f"splits/ cannot be a symlink: {splits_dir}")
    if splits_dir.is_dir():
        for child in splits_dir.iterdir():
            _reject_symlink(child, child.name)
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
) -> Row:
    """Publish a self-describing DerivedDataset bundle with strict split isolation."""
    if purpose not in _PURPOSES:
        raise ValueError(f"unsupported publish purpose: {purpose!r}")
    _reject_symlink(out_dir, "out_dir")
    t_run = _load_bundle(train_run) if train_run is not None else None
    c_run = _load_bundle(chosen_run) if chosen_run is not None else None
    r_run = _load_bundle(rejected_run) if rejected_run is not None else None
    d_run = _load_bundle(dev_run) if dev_run is not None else None
    s_run = _load_bundle(sealed_run) if sealed_run is not None else None
    _clear_stale_splits(out_dir)

    row_counts: dict[str, int] = {}
    domains: set[str] = set()
    run_digests: dict[str, str] = {}
    taskset_digest: str | None = None
    train_format: TrainFormat | None = None

    if purpose == "train_sft":
        if taskset_dir is None or t_run is None or any(x is not None for x in (c_run, r_run, d_run, s_run)):
            raise ValueError("train_sft requires taskset_dir and train_run only (no dev/sealed/dpo inputs)")
        ts = load_task_dataset(taskset_dir)
        taskset_digest = ts.digest
        train_format, row_counts["train"], doms, rdig = _emit_train_split(
            out_dir, taskset=ts, train_run=t_run, chosen_run=None, rejected_run=None,
            token_counter=token_counter, max_seq_tokens=max_seq_tokens,
        )
        domains.update(doms)
        run_digests.update(rdig)
    elif purpose == "train_dpo":
        if taskset_dir is None or c_run is None or r_run is None or any(x is not None for x in (t_run, d_run, s_run)):
            raise ValueError("train_dpo requires taskset_dir, chosen_run, and rejected_run only")
        ts = load_task_dataset(taskset_dir)
        taskset_digest = ts.digest
        train_format, row_counts["train"], doms, rdig = _emit_train_split(
            out_dir, taskset=ts, train_run=None, chosen_run=c_run, rejected_run=r_run,
            token_counter=token_counter, max_seq_tokens=max_seq_tokens,
        )
        domains.update(doms)
        run_digests.update(rdig)
    elif purpose == "eval_benchmark":
        if any(x is not None for x in (t_run, c_run, r_run)):
            raise ValueError("eval_benchmark forbids train_run / chosen_run / rejected_run inputs")
        ecounts, doms, tdig, rdig = _emit_eval_splits(
            out_dir, taskset_dir=taskset_dir, dev_run=d_run, sealed_run=s_run, require_nonempty=True,
        )
        row_counts.update(ecounts)
        domains.update(doms)
        taskset_digest = tdig
        run_digests.update(rdig)
    else:
        has_sft = t_run is not None
        has_dpo = c_run is not None or r_run is not None
        if has_sft and has_dpo:
            raise ValueError("full_archive cannot mix train_run (sft) with chosen_run/rejected_run (dpo)")
        if has_dpo and (c_run is None or r_run is None):
            raise ValueError("full_archive DPO requires both chosen_run and rejected_run")
        if has_sft or has_dpo:
            if taskset_dir is None:
                raise ValueError("full_archive train export requires taskset_dir")
            ts = load_task_dataset(taskset_dir)
            taskset_digest = ts.digest
            train_format, row_counts["train"], doms, rdig = _emit_train_split(
                out_dir, taskset=ts, train_run=t_run, chosen_run=c_run, rejected_run=r_run,
                token_counter=token_counter, max_seq_tokens=max_seq_tokens,
            )
            domains.update(doms)
            run_digests.update(rdig)
        ecounts, doms, tdig, rdig = _emit_eval_splits(
            out_dir, taskset_dir=taskset_dir, dev_run=d_run, sealed_run=s_run, require_nonempty=False,
        )
        row_counts.update(ecounts)
        domains.update(doms)
        taskset_digest = taskset_digest or tdig
        run_digests.update(rdig)
        if not row_counts:
            raise ValueError("full_archive requires at least one non-empty split input")

    splits = [s for s in ("train", "dev_holdout", "sealed_ood") if s in row_counts]
    files = {f"splits/{s}.jsonl": file_sha256(out_dir / "splits" / f"{s}.jsonl") for s in splits}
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
    count = 0
    for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        count += 1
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
    return count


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
    _reject_symlink(out_dir, "DerivedDataset directory")
    if not out_dir.is_dir():
        raise FileNotFoundError(out_dir)
    top_entries = set()
    for child in out_dir.iterdir():
        _reject_symlink(child, child.name)
        top_entries.add(child.name)
    expected_top = {"dataset_card.json", "MANIFEST.sha256", "splits"}
    if top_entries != expected_top:
        raise ValueError(f"{out_dir}: unexpected or missing top-level entries {sorted(top_entries)} vs {sorted(expected_top)}")
    card_path, manifest_path, splits_dir = out_dir / "dataset_card.json", out_dir / "MANIFEST.sha256", out_dir / "splits"
    if not card_path.is_file() or not manifest_path.is_file() or not splits_dir.is_dir():
        raise ValueError(f"{out_dir}: malformed DerivedDataset entry types")
    card = json.loads(card_path.read_text(encoding="utf-8"))
    splits, train_fmt, files = _verify_card_contract(card, card_path)
    manifest: dict[str, str] = {}
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, _, rel = line.partition("  ")
        if len(digest) != 64 or not rel:
            raise ValueError(f"{manifest_path}: malformed line {line!r}")
        manifest[rel] = digest
    expected_files = {"dataset_card.json", *files.keys()}
    if set(manifest) != expected_files:
        raise ValueError(f"{manifest_path}: file list mismatch {sorted(manifest)} vs {sorted(expected_files)}")
    actual_splits = set()
    for child in splits_dir.iterdir():
        _reject_symlink(child, child.name)
        if not child.is_file():
            raise ValueError(f"unexpected entry under splits/: {child}")
        actual_splits.add(f"splits/{child.name}")
    if actual_splits != set(files):
        raise ValueError(f"unexpected or missing split files: disk={sorted(actual_splits)} card={sorted(files)}")
    for rel, expected_sha in manifest.items():
        target = out_dir / rel
        _reject_symlink(target, rel)
        actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual_sha != expected_sha:
            raise ValueError(f"{rel}: SHA-256 mismatch (expected {expected_sha}, got {actual_sha})")
        if rel in files and files[rel] != expected_sha:
            raise ValueError(f"{rel}: card/manifest digest mismatch")
    for split in splits:
        rel = f"splits/{split}.jsonl"
        count = _verify_split_rows(out_dir / rel, split, train_fmt)
        if count != card["row_counts"][split]:
            raise ValueError(f"{rel}: row count {count} != declared {card['row_counts'][split]}")
    return cast(Row, card)


def main(
    argv: Sequence[str] | None = None,
    *,
    token_counter_loader: Callable[[str, bool], Any] | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="foundry dataset publish", description=__doc__)
    parser.add_argument("--purpose", choices=sorted(_PURPOSES), required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--taskset", type=Path)
    parser.add_argument("--train-run", type=Path)
    parser.add_argument("--chosen-run", type=Path)
    parser.add_argument("--rejected-run", type=Path)
    parser.add_argument("--dev-run", type=Path)
    parser.add_argument("--sealed-run", type=Path)
    parser.add_argument("--tokenizer", help=f"Optional HF tokenizer path/ID (e.g. {QWEN_MODEL}).")
    parser.add_argument("--local-files-only", action="store_true")
    parser.add_argument("--max-seq-tokens", type=int, default=4096)
    args = parser.parse_args(argv)
    token_counter = None
    if args.tokenizer:
        if token_counter_loader is None:
            raise ValueError("HF tokenizer requested without token_counter_loader (invoke via `foundry` CLI)")
        token_counter = token_counter_loader(args.tokenizer, args.local_files_only)
    card = publish_dataset(
        args.out,
        purpose=cast(PublishPurpose, args.purpose),
        taskset_dir=args.taskset,
        train_run=args.train_run,
        chosen_run=args.chosen_run,
        rejected_run=args.rejected_run,
        dev_run=args.dev_run,
        sealed_run=args.sealed_run,
        token_counter=token_counter,
        max_seq_tokens=args.max_seq_tokens,
    )
    print(json.dumps(card, indent=2, sort_keys=True))
    return 0
