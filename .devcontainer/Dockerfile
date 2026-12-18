# syntax=docker/dockerfile:1.7.0

# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2025 Schubert Anselme <schubert@anselm.es>

ARG BASE_IMAGE=ubuntu:24.04
# checkov:skip=CKV_DOCKER_7
FROM ${BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive

# checkov:skip=CKV2_DOCKER_1
# hadolint ignore=DL3008,SC3054 # the base image tracks the distribution, so pinned versions go stale; the heredoc runs under bash
RUN <<EOF
#!/bin/bash

apt-get update -yq
apt-get install -y --no-install-recommends \
  ca-certificates \
  cpufetch \
  curl \
  git \
  gnupg2 \
  jq \
  sudo \
  vim \
  yq \
  zsh

chsh -s "$(command -v zsh)" "ubuntu"

echo "ubuntu ALL=(ALL) NOPASSWD:ALL" >/etc/sudoers.d/ubuntu
chmod 0440 /etc/sudoers.d/ubuntu

groups=(docker libvirt plugdev sudo)
for g in "${groups[@]}"; do
  usermod -aG "${g}" "ubuntu"
done

rm -rf /var/lib/apt/lists/*
EOF

HEALTHCHECK NONE

USER 1000:1000
CMD ["/bin/bash"]
