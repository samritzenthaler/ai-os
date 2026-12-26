#!/usr/bin/env bash
# Shared helpers for AI OS image build scripts.
set -Eeuo pipefail

log()  { printf '[aios-image] %s\n' "$*" >&2; }
warn() { printf '[aios-image] WARNING: %s\n' "$*" >&2; }
die()  { printf '[aios-image] ERROR: %s\n' "$*" >&2; exit 1; }

need_cmd() {
    command -v "$1" >/dev/null 2>&1 || MISSING_CMDS+=("$1")
}

require_root() {
    if [ "$(id -u)" -ne 0 ]; then
        die "image/build.sh must run as root (debootstrap, chroot, mount). Run it in a privileged container or VM if needed."
    fi
}

sha256_of() {
    sha256sum "$1" | awk '{print $1}'
}
