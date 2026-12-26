# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

.DEFAULT_GOAL := help
.PHONY: help sync test lint fmt build install uninstall

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-10s %s\n", $$1, $$2}'

sync: ## Create the uv environment
	uv sync

build: ## Build the wheel into dist/
	rm -f dist/toolchain-*.whl
	uv build --wheel -o dist

install: build ## Install the commands with uv tool
	uv tool install --force dist/toolchain-*.whl
	-uv tool update-shell # exits non-zero if the shell config is current but not yet reloaded

uninstall: ## Remove the uv tool installation
	uv tool uninstall toolchain

test: ## Run unit tests
	uv run python -m unittest discover -s tests -t .

lint: ## Run trunk check
	trunk check

fmt: ## Run trunk fmt
	trunk fmt
