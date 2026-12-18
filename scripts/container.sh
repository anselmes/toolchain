#!/usr/bin/env bash

# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

# Wrapper kept for existing callers; see `tools/container.py` (`uv run container --help`).
set -Eeuo pipefail
exec uv run --project "$(dirname "${BASH_SOURCE[0]}")/.." container "$@"
