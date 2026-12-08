UV ?= uv
SCORECARD_ARGS ?=

.PHONY: verify report

verify:
	$(UV) run --locked ruff check src benchmarks scripts integrations tests
	$(UV) run --locked mypy src benchmarks scripts integrations
	HF_HUB_OFFLINE=1 $(UV) run --locked pytest -v
	$(UV) run --locked foundry verify-freeze
	$(UV) run --locked python scripts/check_architecture.py

report:
	@$(UV) run --locked foundry scorecard $(SCORECARD_ARGS)
