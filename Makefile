UV ?= uv
RESULTS_DIR ?= .artifacts/v22_gpu
R1_DIR ?= .artifacts/v22_rsi_r1
DEV_TASKS ?= .artifacts/v22_r0/combined_r0/tasks.jsonl

.PHONY: verify report

verify:
	$(UV) run --locked ruff check src benchmarks scripts experiments tests
	$(UV) run --locked mypy src benchmarks scripts experiments
	HF_HUB_OFFLINE=1 $(UV) run --locked pytest -v
	$(UV) run --locked foundry verify-freeze
	$(UV) run --locked python scripts/check_architecture.py

report:
	@$(UV) run --locked python scripts/summarize_gpu_results.py \
		--results-dir "$(RESULTS_DIR)" --r1-dir "$(R1_DIR)" --dev-tasks "$(DEV_TASKS)"
