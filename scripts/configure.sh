#!/bin/bash

configure_system() {
  local locale="${1:-C.UTF-8}"
  local timezone="${2:-UTC}"

  set -eux

  # the devcontainer runs as a regular user, so escalate unless already root
  local -a sudo=()
  if [[ $(id -u) -ne 0 ]]; then
    sudo=(sudo)
  fi

  # disable swap; swapoff fails when there is no swap, which is fine
  "${sudo[@]}" swapoff -a || true
  "${sudo[@]}" sed -ri '/\sswap\s/s/^#?/#/' /etc/fstab

  # localectl and timedatectl need a running systemd, which plain containers lack
  if [[ -d /run/systemd/system ]]; then
    # set locale
    "${sudo[@]}" localectl set-locale LANG="${locale}"

    # set timezone
    "${sudo[@]}" timedatectl set-ntp true
    "${sudo[@]}" timedatectl set-timezone "${timezone}"
  else
    echo "systemd is not running: skipping locale and timezone" >&2
  fi
}

# If script is run directly (not sourced), call the function
if [[ ${BASH_SOURCE[0]} == "${0}" ]]; then
  configure_system "$@"
fi
