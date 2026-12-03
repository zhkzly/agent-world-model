"""CLI to run the frozen clinic_ops benchmark against OpenAI/vLLM or verify its freeze manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import cast

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from benchmarks.clinic_ops.service import (  # noqa: E402
    CLOCK_UTC,
    DOMAIN_ID,
    PRIMARY_KEYS,
    RPC_TIMEOUT_CODE,
    WRITE_TOOLS,
    ClinicOpsEnvironment,
    build_clinic_spec_pack,
    seed_clinic_db,
)
from benchmarks.clinic_ops.suite import build_clinic_suite  # noqa: E402

from foundry_v2.episodes import append_episode_jsonl  # noqa: E402
from foundry_v2.openai_driver import OpenAIChatDriver  # noqa: E402
from foundry_v2.runner import run_episode, summarize_episodes  # noqa: E402
from foundry_v2.spec_pack import save_spec_pack  # noqa: E402

SCORING_VERSION = "foundry-v2-clinic-eval/1"
_FROZEN_FILES = ("service.py", "suite.py", "spec_pack.json")


def write_freeze_manifest(bench_dir: Path) -> Path:
    spec = build_clinic_spec_pack()
    save_spec_pack(spec, bench_dir / "spec_pack.json")
    digests = {f: hashlib.sha256((bench_dir / f).read_bytes()).hexdigest() for f in _FROZEN_FILES}
    manifest = {
        "domain_id": DOMAIN_ID,
        "scoring_version": SCORING_VERSION,
        "clock_utc": CLOCK_UTC,
        "timeout_error_code": RPC_TIMEOUT_CODE,
        "task_count": len(build_clinic_suite()),
        "spec_pack_digest": spec.digest,
        "file_sha256": digests,
    }
    freeze_path = bench_dir / "FREEZE.json"
    freeze_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return freeze_path


def verify_freeze_manifest(bench_dir: Path) -> dict[str, object]:
    freeze_path = bench_dir / "FREEZE.json"
    manifest = json.loads(freeze_path.read_text(encoding="utf-8"))
    for fname in _FROZEN_FILES:
        actual = hashlib.sha256((bench_dir / fname).read_bytes()).hexdigest()
        expected = manifest["file_sha256"].get(fname)
        if actual != expected:
            raise ValueError(f"frozen benchmark drift in {fname}: expected {expected}, got {actual}")
    spec = build_clinic_spec_pack()
    if manifest["spec_pack_digest"] != spec.digest:
        raise ValueError("frozen spec_pack_digest mismatch")
    if manifest["task_count"] != len(build_clinic_suite()):
        raise ValueError("frozen task_count mismatch")
    return cast(dict[str, object], manifest)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Evaluate a model on frozen clinic_ops benchmark")
    parser.add_argument("--freeze-only", action="store_true", help="Write spec_pack.json & FREEZE.json")
    parser.add_argument("--model", default="Qwen/Qwen2.5-Coder-3B-Instruct")
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL", "http://127.0.0.1:8000/v1"))
    parser.add_argument("--api-key", default=os.getenv("OPENAI_API_KEY", "EMPTY"))
    parser.add_argument("--max-turns", type=int, default=12)
    parser.add_argument("--max-tokens", type=int, default=512)
    parser.add_argument("--output-dir", type=Path, default=Path(".artifacts/clinic_eval"))
    args = parser.parse_args(argv)

    bench_dir = _REPO_ROOT / "benchmarks" / "clinic_ops"
    if args.freeze_only:
        out = write_freeze_manifest(bench_dir)
        print(f"Wrote freeze manifest: {out}")
        return

    verify_freeze_manifest(bench_dir)
    spec = build_clinic_spec_pack()
    suite = build_clinic_suite()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = args.output_dir / "episodes.jsonl"
    if jsonl_path.exists():
        jsonl_path.unlink()

    records = []
    with tempfile.TemporaryDirectory(prefix="clinic_eval_") as tmp:
        seed_db = Path(tmp) / "seed.db"
        seed_clinic_db(seed_db)
        for task in suite:
            work_db = Path(tmp) / f"{task.task_id}.db"
            env = ClinicOpsEnvironment(seed_db, work_db)
            driver = OpenAIChatDriver(
                model_id=args.model,
                base_url=args.base_url,
                api_key=args.api_key,
                max_turns=args.max_turns,
                max_tokens=args.max_tokens,
            )
            rec = run_episode(
                env=env,
                write_tools=WRITE_TOOLS,
                task=task,
                driver=driver,
                seed_db=seed_db,
                final_db=work_db,
                primary_keys=PRIMARY_KEYS,
                policy_doc=spec.policy_text(),
            )
            append_episode_jsonl(jsonl_path, rec)
            records.append(rec)

    summary = summarize_episodes(records)
    (args.output_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
