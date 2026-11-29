# Foundry V2

Foundry V2 builds stateful tool-use environments from specifications, synthesizes and verifies tasks, and uses held-out development results to guide the next round of training. See [PROJECT.md](PROJECT.md) for the design and milestones.

## Verify the checkout

```sh
make verify
uv run foundry --help
uv run foundry verify-freeze
```

`make verify` runs Ruff, strict mypy, and offline pytest, checks the frozen `clinic_ops` manifest, and applies the 4,400-line core limit. Supply `HF_HUB_CACHE` and make `transformers` importable to run the tests that use the cached Qwen tokenizer.

The `foundry` command forwards `build-env`, `synthesize`, `audit`, `rsi`, `train`, `eval`, and `summarize` to the corresponding scripts. Use `foundry eval` for the frozen clinic suite against an OpenAI-compatible endpoint and `uv run python scripts/eval_local_qwen.py` for local checkpoint evaluations.

## Rebuild the GPU scorecard

```sh
make report
uv run foundry summarize --json-out .artifacts/scorecard.json --md-out .artifacts/scorecard.md
```

By default the scorecard reads Base and R0 evidence from `.artifacts/v22_gpu`, the R1 manifest and available seed evidence from `.artifacts/v22_rsi_r1`, and development task families from `.artifacts/v22_r0/combined_r0/tasks.jsonl`. Override these paths with `--results-dir`, `--r1-dir`, and `--dev-tasks`, or with `RESULTS_DIR`, `R1_DIR`, and `DEV_TASKS` for `make report`.

The default outputs are `gpu_scorecard.json` in the results directory and Markdown on stdout. Missing R1 evaluations appear as **pending**. Pass@1 uses scored episodes, and R1 means and sample standard deviations use available seeds for each arm and dataset.
