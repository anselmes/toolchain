#!/usr/bin/env bash

# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

# Verify the workflow lockfile when the gh actions-lock extension is installed.
set -Eeuo pipefail

extensions="$(gh extension list 2>/dev/null || true)"
if [[ ${extensions} == *actions-lock* ]]; then
  gh actions-lock --verify-local
else
  # CI still enforces the lockfile
  echo "skipping: the gh actions-lock extension is not installed" >&2
fi
