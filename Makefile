# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

.DEFAULT_GOAL := help
.PHONY: help sync test lint fmt

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-8s %s\n", $$1, $$2}'

sync: ## Create the uv environment
	uv sync

test: ## Run unit tests
	uv run python -m unittest discover -s tests -t .

lint: ## Run trunk check
	trunk check

fmt: ## Run trunk fmt
	trunk fmt
