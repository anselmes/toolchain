#!/bin/bash

# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2025 Schubert Anselme <schubert@anselm.es>

alias dir="dir --color=auto"
alias vdir="vdir --color=auto"

alias ls="ls -G"
alias ll="ls -l"
alias la="ls -lAFh"
alias l="ls -lCF"

alias grep="grep --color=auto"
alias fgrep="fgrep --color=auto"
alias egrep="egrep --color=auto"

# alias vbmc="sudo -E vbmc"
# alias virsh="sudo -E virsh"
# alias virt-install="sudo -E virt-install"
# alias virt-manager="sudo -E virt-manager"

alias h="helm"
alias k="kubectl"
alias kb="kustomize build --enabled-helm"

# shellcheck disable=SC2139 # resolve the binary once, when the alias is defined
alias vault="$(command -v bao)"
