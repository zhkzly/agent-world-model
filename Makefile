UV ?= uv
RESULTS_DIR ?= .artifacts/v22_gpu
R1_DIR ?= .artifacts/v22_rsi_r1
DEV_TASKS ?= .artifacts/v22_r0/combined_r0/tasks.jsonl

.PHONY: verify report

verify:
	$(UV) run --locked ruff check src benchmarks scripts tests
	$(UV) run --locked mypy src benchmarks scripts
	HF_HUB_OFFLINE=1 $(UV) run --locked pytest -v
	$(UV) run --locked foundry verify-freeze
	@files=$$(find src/foundry_v2 -type f -name '*.py') && test -n "$$files" && \
		loc=$$(cat $$files | wc -l) && \
		printf 'Core LOC %s (limit 5000)\n' "$$loc" && \
		test "$$loc" -le 5000

report:
	@$(UV) run --locked python scripts/summarize_gpu_results.py \
		--results-dir "$(RESULTS_DIR)" --r1-dir "$(R1_DIR)" --dev-tasks "$(DEV_TASKS)"
