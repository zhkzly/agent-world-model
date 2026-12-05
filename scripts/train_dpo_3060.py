#!/usr/bin/env python3
"""Train assistant-only first-divergence Contrastive DPO with 4-bit QLoRA on a single CUDA device."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from foundry_v2.rsi.dataset import QWEN_MODEL
from foundry_v2.rsi.dpo import train_dpo


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=Path, required=True, help="Contrastive DPO pairs JSONL.")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--base-model", default=QWEN_MODEL)
    parser.add_argument("--start-adapter", type=Path, required=True, help="Shared Round-0 LoRA adapter.")
    parser.add_argument("--beta", type=float, default=0.1)
    parser.add_argument("--nll-weight", type=float, default=0.1)
    parser.add_argument("--anchor-sft", type=Path, default=None, help="Optional full-trajectory SFT replay anchor JSONL.")
    parser.add_argument("--anchor-weight", type=float, default=0.0)
    parser.add_argument("--length-norm", action="store_true")
    parser.add_argument("--learning-rate", type=float, default=5e-5)
    parser.add_argument("--token-lr", type=float, default=None)
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--max-steps", type=int, default=None)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--max-seq-len", type=int, default=4608)
    parser.add_argument("--warmup-ratio", type=float, default=0.1)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--vram-smoke-test", action="store_true")
    train_dpo(parser.parse_args(argv))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
