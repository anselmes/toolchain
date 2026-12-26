# Toolchain

Developer tooling for building, packaging and testing infrastructure: a stdlib-only Python toolset
for charts, container images, VMs and certificates, plus shell scripts for ONIE installer images.

---

[![OpenSSF Scorecard][ossf-score-badge]][ossf-score-link]
[![Continuous Integration][ci-badge]][ci-link]
[![Review][review-badge]][review-link]

[ossf-score-badge]: https://api.securityscorecards.dev/projects/github.com/anselmes/toolchain/badge
[ossf-score-link]: https://securityscorecards.dev/viewer/?uri=github.com/anselmes/toolchain
[ci-badge]: https://github.com/anselmes/toolchain/actions/workflows/cicd.yml/badge.svg
[ci-link]: https://github.com/anselmes/toolchain/actions/workflows/cicd.yml
[review-badge]: https://github.com/anselmes/toolchain/actions/workflows/required/anselmes/cicd/.github/workflows/review.yml/badge.svg
[review-link]: https://github.com/anselmes/toolchain/actions/workflows/required/anselmes/cicd/.github/workflows/review.yml

---

## Features

- **One `tools` command** for the Python tools in [`tools/`](tools/), managed with uv and using only the
  standard library.
- **Standalone commands** installed alongside it: `flash-esp`, `chatgpt-export-parser` and
  `git-resign-stack` (the `git resign-stack` subcommand).
- **Layered configuration**: every command except `git resign-stack` reads a command-line flag, then an
  environment variable, then an optional JSON file, then a neutral default. Nothing identity-specific is hardcoded.
- **Shell scripts** in [`scripts/`](scripts/) for the dev container, ONIE installers and host helpers.
- **Quality gates**: Trunk linting, pre-commit hooks, signed commits, and GitHub Actions CI with
  Trivy and Scorecard.

## Prerequisites

The Python tools need [uv](https://docs.astral.sh/uv/) and Python 3.14 or later. Each command also calls
external programs, and reports a missing one by name:

| Command            | External programs                                  |
| ------------------ | -------------------------------------------------- |
| `tools chart`      | `helm`, `cosign` (when signing)                    |
| `tools container`  | `docker` (buildx), `cosign` (when signing)         |
| `tools qemu`       | `qemu-system-*`, `swtpm` (unless no TPM)           |
| `tools libvirt`    | `virt-install`, `virsh`, `qemu-img`                |
| `tools sandbox`    | `docker`, or Apple `container`                     |
| `tools genca`      | `cfssl`, `cfssljson`, `openssl`                    |
| `flash-esp`        | `esptool`                                          |
| `git resign-stack` | `git` 2.38 or later, `gh` (only to read the stack) |

## Installation

Installing the wheel provides four commands: `tools`, `flash-esp`, `chatgpt-export-parser` and
`git-resign-stack`.

### Get the wheel

Download it from a [GitHub release](https://github.com/anselmes/toolchain/releases) that has one attached,
and verify its build provenance:

```bash
gh release download <tag> --repo anselmes/toolchain --pattern '*.whl' --dir dist
gh attestation verify dist/toolchain-*.whl --repo anselmes/toolchain \
  --signer-workflow anselmes/cicd/.github/workflows/attest.yml \
  --cert-oidc-issuer https://token.actions.githubusercontent.com/anselmes
```

Or build it from a checkout:

```bash
git clone git@github.com:anselmes/toolchain.git
cd toolchain
make build
```

### Install

```bash
# Isolated (recommended): its own uv-managed environment, with only these commands
# in uv's tool directory (~/.local/bin). No system Python involved and no dependency conflicts.
uv tool install dist/toolchain-*.whl
uv tool update-shell # adds that directory to PATH if it is missing; then open a new shell

# System-wide: into the system Python's site-packages. It needs a system Python 3.14
# or later. `--break-system-packages` overrides the PEP 668 guard that Homebrew and
# Debian Pythons set to prevent exactly this, since it can conflict with other
# packages there. Prefer `uv tool install` unless you have a specific reason.
# Where that directory belongs to root, as on Linux distributions, prefix with `sudo`.
uv pip install dist/toolchain-*.whl --system --break-system-packages
```

From a checkout, `make install` builds the wheel, runs the isolated install and then `uv tool update-shell`.
Open a new shell afterwards.

### Uninstall

```bash
uv tool uninstall toolchain # isolated; same as `make uninstall`

uv pip uninstall toolchain --system --break-system-packages # system-wide
```

Alternatively, open the repository in Visual Studio Code and choose "Reopen in Container" to use the dev
container in [`.devcontainer/`](.devcontainer/); it runs [`scripts/configure.sh`](scripts/configure.sh)
after creation.

## Usage

Run `tools <command>`, for example `tools chart --help`, or one of the standalone commands. From a
checkout, without installing, prefix them with `uv run`. `tools --help` lists the commands and `tools --version` prints the version.

| Command                 | Purpose                                                             |
| ----------------------- | ------------------------------------------------------------------- |
| `tools chart`           | Lint, package and push Helm charts, with groups declared in JSON    |
| `tools container`       | Build multi-architecture images, push them, and sign them by digest |
| `tools qemu`            | Launch an x86_64, arm64 or riscv64 VM with an optional swtpm TPM    |
| `tools libvirt`         | Define and start a libvirt VM, or print its XML, with extra NICs    |
| `tools sandbox`         | Manage a privileged sandbox container                               |
| `tools genca`           | Create a root and an intermediate CA with cfssl                     |
| `flash-esp`             | Flash an ESP-IDF build to an ESP32                                  |
| `chatgpt-export-parser` | Convert a ChatGPT export into categorized Markdown                  |
| `git resign-stack`      | Re-sign every commit of a stacked-branch set and push it            |

For `git resign-stack` usage, run `git resign-stack -h` (`--help` makes Git look for a man page).

### Configuration

`--config` is always optional. Each setting resolves in this order: command-line flag, the
`TOOLCHAIN_<TOOL>_<KEY>` environment variable, the `--config file.json` file, then a built-in
default. The few settings with no default, such as the registry to push to, are required only for
the action that needs them. Convert YAML to JSON first with `yq -o=json`. Examples are in
[`hack/chart.json`](hack/chart.json) and [`hack/container.json`](hack/container.json).

- `tools chart` treats each directory of the working directory that holds `<chart>/Chart.yaml` as a group
  and pushes it to `<registry>/<group>`; `groups` and `exclude` can be set in a config file only.
- `tools container` builds locally with no repository; `--repository` is needed only with `--upload`, and the
  source label defaults to the `origin` remote.
- `tools chart` and `tools container` sign what they push with `cosign`, by digest; pass `--no-sign` to skip.
- `tools qemu` boots the U-Boot build if present. Otherwise, on arm64 only, it looks for UEFI firmware
  under the QEMU install, `/usr/share/qemu` and `/usr/share/AAVMF`; other architectures use QEMU's
  built-in firmware. arm64 has no built-in firmware, so when no firmware is found it warns that the VM will not
  boot: pass `--bios` or install QEMU's edk2 firmware. `--bios none` forces the built-in firmware.
  `--nographic` opens no window and puts the guest console on your
  terminal (quit with Ctrl-A X).
- `tools libvirt` attaches a prebuilt cloud-init (NoCloud, volume label `cidata`) ISO with `--seed-iso`, as a
  persistent read-only SCSI cdrom. It does not build the ISO, and there is no default path.
- `tools libvirt` fails early when the domain already exists (skipped with `--print`). Use `--destroy` to stop
  the VM and undefine it with its NVRAM (plain `virsh undefine` refuses a UEFI domain), `--destroy
--delete-disks` to also delete its disk images (kept by default, and any disk another domain uses is
  spared), or another `--name`. A kept `<name>.qcow2` is reused when you create the VM again.
  `--no-tpm` leaves the VM without any TPM, so it starts without `swtpm`.
- `tools libvirt` gives a VM at most 8 PCIe root ports, because the guest does not boot with more. After
  defining the VM it counts the ports libvirt assigned and, if there are more than 8, undefines it again.
  Extra disks, `--interface` and `--tcp` NICs each take a port; the `--vmnet`, `--local` and `--public` NICs take
  none. `--print` does not define anything, so it cannot check the limit.
- `tools libvirt --cdrom` attaches the installer as a read-only cdrom that stays attached. The VM boots
  its disk first and falls back to the cdrom while the disk is empty.
- `tools libvirt --interface SPEC` (repeatable) adds NICs: `udp,PORT,LOCAL` for a point-to-point link (give two
  VMs mirrored ports; only `udp` takes `address=`), `network,NAME`, `bridge,NAME` or `user`, each with
  optional `mac=`, `model=` and `boot=N`, where N is 2 or more and different for each NIC. The disk is always first, so an installed VM
  is not reinstalled; while it is empty the VM falls through to the NICs and the installer. Generated MACs use the `52:54:00` prefix. The management NIC
  comes from `--vmnet`: `shared` (the default on macOS), `host` or `bridged` need root, while `none` uses
  QEMU user-mode networking and runs without `sudo` (the default elsewhere; vmnet exists only on macOS).
  `bridged` also needs `--bridge-if` naming the host interface. `--local` and `--public` add extra vmnet
  NICs and cannot combine with `--vmnet none`. A config file can list the same specs under `interfaces`.
  `tools qemu --net bridge` likewise needs `--bridge-if`, and an unknown `--net` type is an error.
- `tools sandbox` uses Docker unless you pass `--runtime container` (or set `TOOLCHAIN_SANDBOX_RUNTIME`) for
  Apple's [`container`](https://github.com/apple/container), after `container system start`.
  - With Docker, it mounts the current directory, or `--workspace`, into a privileged container.
  - With Apple `container`, it creates a [container machine](https://github.com/apple/container/blob/main/docs/container-machine.md),
    which boots the image's `/sbin/init` and keeps its disk until `--cleanup`. The workspace must be under your
    home directory, `--container-workspace` does not apply, and shells run as your own user unless you pass
    `--user`.
  - A container machine is far less isolated than a container: it mounts your whole home directory read-write,
    forwards your SSH agent and gives your user passwordless `sudo`. Use only images you trust.

```bash
tools chart --registry oci://ghcr.io/example/charts --group service --upload
tools container --repository ghcr.io/example --image web --upload
tools qemu disk.img --arm64 -- -vnc :1
```

Arguments for QEMU itself go after `--`. [`hack/chart.json`](hack/chart.json) holds the registry and chart
groups this organization pushes to; pass it with `--config hack/chart.json`.

### Shell scripts

| Script                                             | Purpose                                                     |
| -------------------------------------------------- | ----------------------------------------------------------- |
| [`scripts/configure.sh`](scripts/configure.sh)     | Disable swap, then set the locale, timezone and NTP         |
| [`scripts/environment.sh`](scripts/environment.sh) | Export environment variables such as `GPG_TTY` and `EDITOR` |
| [`scripts/aliases.sh`](scripts/aliases.sh)         | Shell aliases                                               |
| [`scripts/helpers.sh`](scripts/helpers.sh)         | Shared shell helpers                                        |
| [`scripts/utils.sh`](scripts/utils.sh)             | Helpers: ISO and volume creation, port tunnels, caching     |
| [`scripts/motd.sh`](scripts/motd.sh)               | Configure the message of the day for ONIE-compatible images |
| [`scripts/mount.sh`](scripts/mount.sh)             | Mount and unmount a chroot's pseudo-filesystems             |
| [`scripts/onie/`](scripts/onie/)                   | ONIE installer, platform database and storage helpers       |
| [`scripts/quartus.sh`](scripts/quartus.sh)         | Intel Quartus environment variables                         |

## Development

```bash
make help    # list targets
make build   # wheel in dist/
make install # build, then install with uv tool
make test    # unit tests (uv run python -m unittest)
make lint    # trunk check
make fmt     # trunk fmt
```

Every commit and release tag must be signed. Commit messages follow the conventional format, and
multi-part changes are opened as a `gh stack` of pull requests. Pre-commit hooks and Trunk run the
linters locally; CI repeats them with super-linter.

## License

This project is licensed under the GNU General Public License, version 3 (GPL-3.0). See
[LICENSE](LICENSE) for details.
