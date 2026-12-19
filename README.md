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

- **Python tools** in [`tools/`](tools/), managed with uv and using only the standard library.
- **Layered configuration**: every tool except `git-resign-stack` reads a command-line flag, then an
  environment variable, then an optional JSON file, then a neutral default. Nothing identity-specific is hardcoded.
- **Shell scripts** in [`scripts/`](scripts/) for the dev container, ONIE installers and host helpers.
- **Quality gates**: Trunk linting, pre-commit hooks, signed commits, and GitHub Actions CI with
  Trivy and Scorecard.

## Prerequisites

The Python tools need [uv](https://docs.astral.sh/uv/) and Python 3.14 or later. Each tool also calls
external programs, which are checked when it starts:

| Tool               | External programs                                  |
| ------------------ | -------------------------------------------------- |
| `chart`            | `helm`                                             |
| `container`        | `docker` (buildx), `cosign` (when signing)         |
| `qemu`             | `qemu-system-*`, `swtpm` (unless no TPM)           |
| `libvirt`          | `virt-install`, `virsh`, `qemu-img`                |
| `sandbox`          | `docker`                                           |
| `genca`            | `cfssl`, `cfssljson`, `openssl`                    |
| `flash-esp`        | `esptool`                                          |
| `git-resign-stack` | `git` 2.38 or later, `gh` (only to read the stack) |

## Installation

```bash
git clone git@github.com:anselmes/toolchain.git
cd toolchain
uv sync
```

Alternatively, open the repository in Visual Studio Code and choose "Reopen in Container" to use the dev
container in [`.devcontainer/`](.devcontainer/); it runs [`scripts/configure.sh`](scripts/configure.sh)
after creation.

## Usage

Run a tool with `uv run <tool>`, for example `uv run chart --help`.

| Tool                    | Purpose                                                             |
| ----------------------- | ------------------------------------------------------------------- |
| `chart`                 | Lint, package and push Helm charts, with groups declared in JSON    |
| `container`             | Build multi-architecture images, push them, and sign them by digest |
| `qemu`                  | Launch an x86_64, arm64 or riscv64 VM with an optional swtpm TPM    |
| `libvirt`               | Define and start a libvirt VM, or print its XML, with extra NICs    |
| `sandbox`               | Manage a privileged Docker sandbox for development                  |
| `genca`                 | Create a root and an intermediate CA with cfssl                     |
| `flash-esp`             | Flash an ESP-IDF build to an ESP32                                  |
| `git-resign-stack`      | Re-sign every commit of a stacked-branch set and push it            |
| `chatgpt-export-parser` | Convert a ChatGPT export into categorized Markdown                  |

### Configuration

`--config` is always optional. Each setting resolves in this order: command-line flag, the
`TOOLCHAIN_<TOOL>_<KEY>` environment variable, the `--config file.json` file, then a built-in
default. The few settings with no default, such as the registry to push to, are required only for
the action that needs them. Convert YAML to JSON first with `yq -o=json`. Examples are in
[`hack/chart.json`](hack/chart.json) and [`hack/container.json`](hack/container.json).

- `chart` treats each directory of the working directory that holds `<chart>/Chart.yaml` as a group
  and pushes it to `<registry>/<group>`; `groups` and `exclude` can be set in a config file only.
- `container` builds locally with no repository; `--repository` is needed only with `--upload`, and the
  source label defaults to the `origin` remote.
- `chart` and `container` sign what they push with `cosign`, by digest; pass `--no-sign` to skip.
- `qemu` boots the U-Boot build if present, otherwise the UEFI firmware bundled with QEMU (and
  `/usr/share/AAVMF` for arm64). When none exists it uses QEMU's built-in firmware, except on
  arm64, which has none: it warns that the VM will not boot, so pass `--bios` or install QEMU's
  edk2 firmware. `--bios none` forces the built-in firmware. Firmware is looked up under the QEMU
  install and `/usr/share/qemu`. `--nographic` opens no window and puts the guest console on your
  terminal (quit with Ctrl-A X).
- `libvirt` attaches a prebuilt cloud-init (NoCloud, volume label `cidata`) ISO with `--seed-iso`, as a
  persistent read-only SCSI cdrom. It does not build the ISO, and there is no default path.
- `libvirt` fails early when the domain already exists (skipped with `--print`). Use `--destroy` to stop
  the VM and undefine it with its NVRAM (plain `virsh undefine` refuses a UEFI domain), `--destroy
--delete-disks` to also delete its disk images (kept by default, and any disk another domain uses is
  spared), or another `--name`. A kept `<name>.qcow2` is reused when you create the VM again.
  `--no-tpm` leaves the VM without any TPM, so it starts without `swtpm`.
- `libvirt --interface SPEC` (repeatable) adds NICs: `udp,PORT,LOCAL` for a point-to-point link (give two
  VMs mirrored ports; only `udp` takes `address=`), `network,NAME`, `bridge,NAME` or `user`, each with
  optional `mac=`, `model=` and `boot=N`. Generated MACs use the `52:54:00` prefix. The management NIC
  comes from `--vmnet`: `shared` (the default on macOS), `host` or `bridged` need root, while `none` uses
  QEMU user-mode networking and runs without `sudo` (the default elsewhere; vmnet exists only on macOS).
  `bridged` also needs `--bridge-if` naming the host interface. `--local` and `--public` add extra vmnet
  NICs and cannot combine with `--vmnet none`. A config file can list the same specs under `interfaces`.
  `qemu --net bridge` likewise needs `--bridge-if`, and an unknown `--net` type is an error.
- `sandbox` mounts the current directory unless you pass `--workspace`.

```bash
uv run chart --registry oci://ghcr.io/example/charts --group service --upload
uv run container --repository ghcr.io/example --image web --upload
uv run qemu disk.img --arm64 -- -vnc :1
```

Arguments for QEMU itself go after `--`. [`scripts/chart.sh`](scripts/chart.sh) and
[`scripts/container.sh`](scripts/container.sh) are thin wrappers around the `chart` and `container`
tools for existing callers. The registry the old chart script pushed to by default is
`registry` in [`hack/chart.json`](hack/chart.json); pass `--config hack/chart.json`, or set `REGISTRY`.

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
