#!/usr/bin/env bash

# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

# Wrapper kept for existing callers; see `tools/chart.py` (`uv run chart --help`).
set -Eeuo pipefail
# Variables the Bash script read keep working; the tool's own TOOLCHAIN_* settings win.
[[ -z ${REGISTRY:-} ]] || export TOOLCHAIN_CHART_REGISTRY="${TOOLCHAIN_CHART_REGISTRY:-${REGISTRY}}"
[[ -z ${UPLOAD:-} ]] || export TOOLCHAIN_CHART_UPLOAD="${TOOLCHAIN_CHART_UPLOAD:-${UPLOAD}}"
exec uv run --project "$(dirname "${BASH_SOURCE[0]}")/.." chart "$@"
