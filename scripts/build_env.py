"""Build a qualified stateful environment from business documents."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path

from foundry_v2.env_gen import OpenAIJSONBackend, compile_environment
from foundry_v2.env_gen.backend import DEFAULT_MODEL


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--doc", action="append", type=Path, required=True, help="Repeat --doc for mixed inputs")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--builder", choices=("api", "codex"), default="api")
    parser.add_argument("--model", help="API generation model, or Codex ingestion model")
    parser.add_argument("--ingest-model", help="Override the ingestion model for the Codex builder")
    parser.add_argument("--min-seed-rows", type=int, help="Defaults to 180 for Codex and 60 for API")
    parser.add_argument("--max-repair-rounds", type=int, default=3)
    args = parser.parse_args(argv)

    model = (args.ingest_model if args.builder == "codex" else None) or args.model or (
        "gpt-6.2-astra" if args.builder == "codex" else DEFAULT_MODEL
    )
    minimum = args.min_seed_rows if args.min_seed_rows is not None else (180 if args.builder == "codex" else 60)
    report = compile_environment(
        args.doc, args.out, OpenAIJSONBackend(model=model), max_repair_rounds=args.max_repair_rounds,
        builder=args.builder, min_seed_rows=minimum,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["qualified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
