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
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--max-repair-rounds", type=int, default=3)
    args = parser.parse_args(argv)

    report = compile_environment(
        args.doc, args.out, OpenAIJSONBackend(model=args.model), max_repair_rounds=args.max_repair_rounds,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["qualified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
