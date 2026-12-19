#!/usr/bin/env bash

# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

# Verify the workflow lockfile when the gh actions-lock extension is installed.
set -Eeuo pipefail

if ! command -v gh >/dev/null 2>&1; then
  echo "skipping: gh is not installed (CI still enforces the lockfile)" >&2
  exit 0
fi

# A failing gh (not logged in, no network) must not read as "extension missing".
extensions="$(gh extension list)"
if grep -Eq '(^|[[:space:]])gh actions-lock([[:space:]]|$)' <<<"${extensions}"; then
  gh actions-lock --verify-local
else
  echo "skipping: the gh actions-lock extension is not installed (CI still enforces the lockfile)" >&2
fi
