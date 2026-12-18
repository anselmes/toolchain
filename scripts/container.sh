#!/usr/bin/env bash

# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

# Wrapper kept for existing callers; see `tools/container.py` (`uv run container --help`).
set -Eeuo pipefail
# Variables the Bash script read keep working; the tool's own TOOLCHAIN_* settings win.
[[ -z ${UPLOAD:-} ]] || export TOOLCHAIN_CONTAINER_UPLOAD="${TOOLCHAIN_CONTAINER_UPLOAD:-${UPLOAD}}"
[[ -z ${TAG:-} ]] || export TOOLCHAIN_CONTAINER_TAG="${TOOLCHAIN_CONTAINER_TAG:-${TAG}}"
exec uv run --project "$(dirname "${BASH_SOURCE[0]}")/.." container "$@"
