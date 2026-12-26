#!/usr/bin/env bash
# AI OS bootable installation media builder.
#
# Builds a single hybrid ISO for Legacy BIOS and UEFI from an Ubuntu (casper)
# live root filesystem.  Must run as root on a Debian/Ubuntu build host (or in
# the privileged builder container described in image/Dockerfile).
#
# See image/README.md for dependencies, flags and verification status.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
# shellcheck source=lib/common.sh
. "$SCRIPT_DIR/lib/common.sh"

MISSING_CMDS=()

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
MODEL_ID="qwen2.5-3b-instruct-q4km"
MODEL_ID_EXPLICIT=0
MODEL_FILE=""
MODEL_SHA256=""
ALLOW_UNVERIFIED_MODEL=0
LLAMA_FLAVOR="cpu"
LLAMA_TARBALL=""
LLAMA_SHA256_OVERRIDE="${AIOS_LLAMA_SHA256:-}"
VERSION="$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' "$REPO_ROOT/aios/__init__.py" | head -1)"
VERSION="${VERSION:-1.0.0}"
SUITE="noble"
MIRROR="http://archive.ubuntu.com/ubuntu"
OUTPUT_DIR="$SCRIPT_DIR/out"
WORK_DIR=""
KEEP_WORK=0
SECBOOT="signed"
KEYS_DIR=""
SECBOOT_CHECK=1
ISO_LABEL="AIOSLIVE"
EXTRA_CMDLINE=""
CHECK_PREREQS_ONLY=0
SKIP_MODEL=0

LLAMA_BUILD="b13718"
LLAMA_BASE_URL="https://github.com/ggml-org/llama.cpp/releases/download/$LLAMA_BUILD"

# Pinned checksum for the CPU llama.cpp release tarball used by default.
LLAMA_CPU_SHA256="0aeb71e7a2227da4e52ce64b9af50a5eb7d232730f846cd3d586392cbd50e0ff"

GRUB_I386_DIR="/usr/lib/grub/i386-pc"
GRUB_EFI_DIR="/usr/lib/grub/x86_64-efi"

usage() {
    cat <<EOF
AI OS installer image builder — version $VERSION

Usage: image/build.sh [OPTIONS]

Model options:
  --model-id ID             Registry model id (default: qwen2.5-3b-instruct-q4km)
  --model-file PATH         Use a local GGUF file (air-gapped build). SHA-256 is
                            verified against the registry entry when --model-id
                            is known, or against --model-sha256.
  --model-sha256 HEX        Expected sha256 for a custom model file.
  --allow-unverified-model  Permit a custom model with no sha256 (NOT recommended).
  --skip-model              Build media without a bundled model (bring your own).
  --llama-flavor cpu|vulkan|cuda   llama.cpp release flavor (default: cpu).
  --llama-tarball PATH      Use a local llama.cpp release tarball.

Image options:
  --version VER             Image version string (default: $VERSION)
  --suite SUITE             Ubuntu suite for the live rootfs (default: noble)
  --mirror URL              Ubuntu archive mirror (default: $MIRROR)
  --secboot MODE            signed | custom | none (default: signed)
                              signed = Ubuntu signed shim + signed GRUB (SSP)
                              custom = own keys, sbsign signed GRUB + kernel
                              none   = unsigned UEFI + BIOS boot
  --keys-dir DIR            Existing Secure Boot keys for --secboot custom
  --no-secureboot-check     Skip the post-build signed-binary sanity check
  --iso-label LABEL         ISO volume label (default: AIOSLIVE)
  --extra-cmdline STRING    Extra kernel command line options
  --output DIR              Output directory (default: image/out)
  --work-dir DIR            Build work directory (default: mktemp)
  --keep-work               Keep the work directory after a successful build

Other:
  --check-prereqs           Check prerequisites, print a report and exit
  -h, --help                Show this help

Outputs (in --output):
  aios-<version>-<secboot>-amd64.iso
  aios-<version>-<secboot>-amd64.iso.sha256
  aios-<version>-<secboot>-amd64.manifest.json
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --model-id) MODEL_ID="${2:?}"; MODEL_ID_EXPLICIT=1; shift 2 ;;
        --model-file) MODEL_FILE="${2:?}"; shift 2 ;;
        --model-sha256) MODEL_SHA256="${2:?}"; shift 2 ;;
        --allow-unverified-model) ALLOW_UNVERIFIED_MODEL=1; shift ;;
        --skip-model) SKIP_MODEL=1; shift ;;
        --llama-flavor) LLAMA_FLAVOR="${2:?}"; shift 2 ;;
        --llama-tarball) LLAMA_TARBALL="${2:?}"; shift 2 ;;
        --version) VERSION="${2:?}"; shift 2 ;;
        --suite) SUITE="${2:?}"; shift 2 ;;
        --mirror) MIRROR="${2:?}"; shift 2 ;;
        --secboot) SECBOOT="${2:?}"; shift 2 ;;
        --keys-dir) KEYS_DIR="${2:?}"; shift 2 ;;
        --no-secureboot-check) SECBOOT_CHECK=0; shift ;;
        --iso-label) ISO_LABEL="${2:?}"; shift 2 ;;
        --extra-cmdline) EXTRA_CMDLINE="${2:?}"; shift 2 ;;
        --output) OUTPUT_DIR="${2:?}"; shift 2 ;;
        --work-dir) WORK_DIR="${2:?}"; shift 2 ;;
        --keep-work) KEEP_WORK=1; shift ;;
        --check-prereqs) CHECK_PREREQS_ONLY=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1 (try --help)" ;;
    esac
done

case "$SECBOOT" in signed|custom|none) ;; *) die "--secboot must be signed, custom or none" ;; esac
case "$LLAMA_FLAVOR" in
    cpu) LLAMA_ASSET="llama-$LLAMA_BUILD-bin-ubuntu-x64.tar.gz"; LLAMA_PINNED="$LLAMA_CPU_SHA256" ;;
    vulkan) LLAMA_ASSET="llama-$LLAMA_BUILD-bin-ubuntu-vulkan-x64.tar.gz"; LLAMA_PINNED="" ;;
    cuda) LLAMA_ASSET="llama-$LLAMA_BUILD-bin-ubuntu-cuda-12.8-x64.tar.gz"; LLAMA_PINNED="" ;;
    *) die "--llama-flavor must be cpu, vulkan or cuda" ;;
esac
if [ -n "$LLAMA_SHA256_OVERRIDE" ]; then LLAMA_PINNED="$LLAMA_SHA256_OVERRIDE"; fi

# ---------------------------------------------------------------------------
# Prerequisite checks
# ---------------------------------------------------------------------------
print_prereqs() {
    local missing_host=() missing_root=()
    local cmds=(debootstrap chroot mount umount mksquashfs xorriso grub-mkimage mkfs.vfat mmd mcopy \
                python3 curl rsync sha256sum find awk sed gzip openssl)
    local hints=(debootstrap coreutils util-linux util-linux squashfs-tools xorriso grub-common \
                 dosfstools mtools mtools python3 curl rsync coreutils findutils gawk sed gzip openssl)
    local i
    for i in "${!cmds[@]}"; do
        if ! command -v "${cmds[$i]}" >/dev/null 2>&1; then
            printf 'MISSING command: %s (package: %s)\n' "${cmds[$i]}" "${hints[$i]}"
            missing_host+=("${cmds[$i]}")
        fi
    done
    if [ "$SECBOOT" = "custom" ] && ! command -v sbsign >/dev/null 2>&1; then
        printf 'MISSING command: sbsign (package: sbsigntool) — required for --secboot custom\n'
        missing_host+=("sbsign")
    fi
    if [ ! -d "$GRUB_I386_DIR" ]; then
        printf 'MISSING directory: %s (package: grub-pc-bin)\n' "$GRUB_I386_DIR"
        missing_host+=("$GRUB_I386_DIR")
    fi
    if [ ! -f "$GRUB_I386_DIR/boot_hybrid.img" ]; then
        printf 'MISSING file: %s (package: grub-pc-bin)\n' "$GRUB_I386_DIR/boot_hybrid.img"
        missing_host+=("$GRUB_I386_DIR/boot_hybrid.img")
    fi
    if [ "$SECBOOT" != "signed" ] && [ ! -d "$GRUB_EFI_DIR" ]; then
        printf 'MISSING directory: %s (package: grub-efi-amd64-bin)\n' "$GRUB_EFI_DIR"
        missing_host+=("$GRUB_EFI_DIR")
    fi
    local is_root=0
    [ "$(id -u)" -eq 0 ] && is_root=1 || printf 'NOT root: image/build.sh runs debootstrap, chroot and mount; run as root or in a privileged container.\n'
    if [ "${#missing_host[@]}" -eq 0 ] && [ "$is_root" -eq 1 ]; then
        printf 'All prerequisites present (root=%s, secboot=%s, llama=%s).\n' "$is_root" "$SECBOOT" "$LLAMA_ASSET"
        return 0
    fi
    printf 'Prerequisite check: %d missing host item(s), root=%s\n' "${#missing_host[@]}" "$is_root"
    return 1
}

if [ "$CHECK_PREREQS_ONLY" -eq 1 ]; then
    set +e
    print_prereqs
    rc=$?
    set -e
    exit "$rc"
fi

require_root
if ! print_prereqs >/dev/null 2>&1; then
    print_prereqs >&2 || true
    die "install the missing prerequisites (or use image/Dockerfile) and re-run"
fi
if [ -n "$MODEL_FILE" ] && [ ! -f "$MODEL_FILE" ]; then
    die "--model-file not found: $MODEL_FILE"
fi
if [ ! -f "$REPO_ROOT/image/grub/grub.cfg" ]; then
    die "GRUB template missing: image/grub/grub.cfg"
fi

# ---------------------------------------------------------------------------
# Work directory and cleanup
# ---------------------------------------------------------------------------
CREATED_WORK=0
if [ -z "$WORK_DIR" ]; then
    WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/aios-image.XXXXXX")"
    CREATED_WORK=1
fi
mkdir -p "$WORK_DIR" "$OUTPUT_DIR"
ROOTFS="$WORK_DIR/rootfs"
ISO_ROOT="$WORK_DIR/iso-root"
mkdir -p "$ROOTFS" "$ISO_ROOT"

CHROOT_MOUNTS=()
cleanup_mounts() {
    local m
    for (( idx=${#CHROOT_MOUNTS[@]}-1 ; idx>=0 ; idx-- )); do
        m="${CHROOT_MOUNTS[$idx]}"
        if mountpoint -q "$m" 2>/dev/null; then
            umount "$m" 2>/dev/null || umount -l "$m" 2>/dev/null || true
        fi
    done
    CHROOT_MOUNTS=()
}
cleanup() {
    local rc=$?
    set +e
    cleanup_mounts
    if [ "$CREATED_WORK" -eq 1 ] && [ "$KEEP_WORK" -eq 0 ] && [ "$rc" -eq 0 ]; then
        rm -rf "$WORK_DIR"
    elif [ "$CREATED_WORK" -eq 1 ]; then
        warn "work directory kept: $WORK_DIR"
    fi
    exit "$rc"
}
trap cleanup EXIT

mount_chroot_dirs() {
    mkdir -p "$ROOTFS/proc" "$ROOTFS/sys" "$ROOTFS/dev" "$ROOTFS/dev/pts" "$ROOTFS/run"
    mount --bind /dev "$ROOTFS/dev"
    CHROOT_MOUNTS+=("$ROOTFS/dev")
    mount --bind /dev/pts "$ROOTFS/dev/pts"
    CHROOT_MOUNTS+=("$ROOTFS/dev/pts")
    mount -t proc proc "$ROOTFS/proc"
    CHROOT_MOUNTS+=("$ROOTFS/proc")
    mount -t sysfs sysfs "$ROOTFS/sys"
    CHROOT_MOUNTS+=("$ROOTFS/sys")
    if [ -d /sys/firmware/efi/efivars ]; then
        mount --bind /sys/firmware/efi/efivars "$ROOTFS/sys/firmware/efi/efivars" 2>/dev/null || true
    fi
}

in_chroot() {
    chroot "$ROOTFS" /usr/bin/env -i \
        HOME=/root PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
        DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8 LANG=C.UTF-8 \
        "$@"
}

# ---------------------------------------------------------------------------
# 1. Live root filesystem (Ubuntu base + casper)
# ---------------------------------------------------------------------------
ROOTFS_PKGS=(
    systemd systemd-sysv udev dbus dbus-user-session
    casper
    linux-image-generic linux-firmware
    busybox-static
    python3 python3-minimal
    ca-certificates curl wget gnupg
    iproute2 iputils-ping isc-dhcp-client wpasupplicant iw rfkill network-manager
    pciutils usbutils lshw
    e2fsprogs dosfstools gdisk parted util-linux kmod
    rsync xz-utils zstd bzip2 tar
    sudo locales tzdata less nano procps psmisc kbd console-setup
    grub-common grub2-common grub-pc-bin grub-efi-amd64-bin
)
if [ "$SECBOOT" = "signed" ]; then
    ROOTFS_PKGS+=(shim-signed grub-efi-amd64-signed)
fi

log "Building live root filesystem ($SUITE) in $ROOTFS"
APT_COMPONENTS="main restricted universe multiverse"
debootstrap --arch=amd64 --variant=minbase --components="$APT_COMPONENTS" \
    "$SUITE" "$ROOTFS" "$MIRROR" >"$WORK_DIR/debootstrap.log" 2>&1 \
    || { tail -n 40 "$WORK_DIR/debootstrap.log" >&2; die "debootstrap failed (see $WORK_DIR/debootstrap.log)"; }

mkdir -p "$ROOTFS/etc/apt" "$ROOTFS/usr/sbin"
cat > "$ROOTFS/etc/apt/sources.list" <<EOF
deb $MIRROR $SUITE $APT_COMPONENTS
deb $MIRROR $SUITE-updates $APT_COMPONENTS
deb $MIRROR $SUITE-security $APT_COMPONENTS
EOF
printf '#!/bin/sh\nexit 101\n' > "$ROOTFS/usr/sbin/policy-rc.d"
chmod 0755 "$ROOTFS/usr/sbin/policy-rc.d"
if [ -f /etc/resolv.conf ]; then
    cp /etc/resolv.conf "$ROOTFS/etc/resolv.conf"
else
    printf 'nameserver 1.1.1.1\nnameserver 9.9.9.9\n' > "$ROOTFS/etc/resolv.conf"
fi
mount_chroot_dirs

log "Installing live environment packages (this takes a few minutes)"
in_chroot apt-get update >"$WORK_DIR/apt-update.log" 2>&1 \
    || { tail -n 40 "$WORK_DIR/apt-update.log" >&2; die "apt-get update failed"; }
in_chroot apt-get install -y --no-install-recommends --no-install-suggests "${ROOTFS_PKGS[@]}" \
    >"$WORK_DIR/apt-install.log" 2>&1 \
    || { tail -n 60 "$WORK_DIR/apt-install.log" >&2; die "package installation failed"; }
in_chroot apt-get clean >/dev/null 2>&1 || true
rm -rf "$ROOTFS/var/lib/apt/lists"/* "$ROOTFS/var/cache/apt/archives"/*.deb
rm -f "$ROOTFS/usr/sbin/policy-rc.d"

# ---------------------------------------------------------------------------
# 2. AI OS overlay, runtime, user and systemd units
# ---------------------------------------------------------------------------
log "Installing AI OS overlay and runtime"
cp -a "$SCRIPT_DIR/overlay/rootfs/." "$ROOTFS/"
mkdir -p "$ROOTFS/usr/lib/aios/models" "$ROOTFS/usr/lib/aios/bin"
cp -a "$REPO_ROOT/aios" "$ROOTFS/usr/lib/aios/aios"
find "$ROOTFS/usr/lib/aios/aios" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
find "$ROOTFS/usr/lib/aios/aios" -name '*.pyc' -delete 2>/dev/null || true
chmod 0755 "$ROOTFS/usr/local/bin/aios" "$ROOTFS/usr/local/bin/aios-live-banner" \
           "$ROOTFS/usr/local/bin/aios-live-chat" "$ROOTFS/usr/local/bin/aios-persist" \
           "$ROOTFS/usr/local/sbin/aios-emergency-notice" 2>/dev/null || true
# Convenience symlink so 'aios' is found from every shell.
ln -sf /usr/local/bin/aios "$ROOTFS/usr/bin/aios"

cat > "$ROOTFS/etc/os-release" <<EOF
NAME="AI OS Live"
PRETTY_NAME="AI OS $VERSION (live installer environment)"
ID=aios-live
ID_LIKE=ubuntu
VERSION_ID="$VERSION"
VERSION="$VERSION"
HOME_URL="https://example.invalid/ai-os"
SUPPORT_URL="https://example.invalid/ai-os"
BUG_REPORT_URL="https://example.invalid/ai-os"
AIOS_LIVE="1"
EOF

# Unprivileged user for emergency shells; the agent itself runs as root.
if ! in_chroot id aios >/dev/null 2>&1; then
    in_chroot useradd -m -s /bin/bash -G sudo,adm,video,audio,render,input,netdev,dialout aios || \
        in_chroot useradd -m -s /bin/bash -G sudo,adm,video,audio,render,input aios
fi
cat > "$ROOTFS/etc/sudoers.d/90-aios" <<'EOF'
aios ALL=(ALL) NOPASSWD: ALL
Defaults:aios !lecture
EOF
chmod 0440 "$ROOTFS/etc/sudoers.d/90-aios"

# Disable the tty1 getty so aios-chat.service owns tty1; tty2 stays as an
# emergency recovery shell (autologin drop-in already installed by the overlay).
ln -sf /dev/null "$ROOTFS/etc/systemd/system/getty@tty1.service"
in_chroot systemctl enable aios-persist.service aios-banner.service aios-chat.service \
    >"$WORK_DIR/systemctl-enable.log" 2>&1 \
    || { cat "$WORK_DIR/systemctl-enable.log" >&2; die "failed to enable AI OS systemd units"; }
# Make sure autologin drop-ins are enabled for tty2 and serial console.
in_chroot systemctl enable getty@tty2.service >/dev/null 2>&1 || true
in_chroot systemctl enable serial-getty@ttyS0.service >/dev/null 2>&1 || true

# ---------------------------------------------------------------------------
# 3. llama.cpp inference engine
# ---------------------------------------------------------------------------
log "Installing llama.cpp ($LLAMA_FLAVOR, build $LLAMA_BUILD)"
LLAMA_TGZ="$WORK_DIR/$LLAMA_ASSET"
if [ -n "$LLAMA_TARBALL" ]; then
    [ -f "$LLAMA_TARBALL" ] || die "--llama-tarball not found: $LLAMA_TARBALL"
    cp "$LLAMA_TARBALL" "$LLAMA_TGZ"
else
    curl -fsSL --retry 3 -o "$LLAMA_TGZ.part" "$LLAMA_BASE_URL/$LLAMA_ASSET"
    mv "$LLAMA_TGZ.part" "$LLAMA_TGZ"
fi
ACTUAL_LLAMA_SHA="$(sha256_of "$LLAMA_TGZ")"
if [ -n "$LLAMA_PINNED" ]; then
    if [ "$ACTUAL_LLAMA_SHA" != "$LLAMA_PINNED" ]; then
        die "llama.cpp tarball checksum mismatch: expected $LLAMA_PINNED, got $ACTUAL_LLAMA_SHA"
    fi
else
    warn "no pinned checksum for $LLAMA_ASSET; recording measured sha256 $ACTUAL_LLAMA_SHA in the manifest"
fi
mkdir -p "$WORK_DIR/llama-extract"
tar -xzf "$LLAMA_TGZ" -C "$WORK_DIR/llama-extract"
LLAMA_DIR="$(dirname "$(find "$WORK_DIR/llama-extract" -type f -name llama-server | head -1)")"
[ -n "$LLAMA_DIR" ] && [ -x "$LLAMA_DIR/llama-server" ] || die "llama-server not found in $LLAMA_ASSET"
cp -a "$LLAMA_DIR/." "$ROOTFS/usr/lib/aios/llama/"
if [ "$LLAMA_FLAVOR" = "cuda" ]; then
    log "CUDA flavor selected: installing cudart runtime tarball"
    CUDART_ASSET="cudart-llama-$LLAMA_BUILD-bin-ubuntu-cuda-12.8-x64.tar.gz"
    curl -fsSL --retry 3 -o "$WORK_DIR/$CUDART_ASSET" "$LLAMA_BASE_URL/$CUDART_ASSET"
    mkdir -p "$WORK_DIR/cudart-extract"
    tar -xzf "$WORK_DIR/$CUDART_ASSET" -C "$WORK_DIR/cudart-extract"
    cp -a "$WORK_DIR/cudart-extract/." "$ROOTFS/usr/lib/aios/llama/"
fi
cat > "$ROOTFS/usr/lib/aios/bin/llama-server" <<'EOF'
#!/bin/sh
# Wrapper so llama-server finds the shared libraries shipped in its release.
D=/usr/lib/aios/llama
export LD_LIBRARY_PATH="$D${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
exec "$D/llama-server" "$@"
EOF
chmod 0755 "$ROOTFS/usr/lib/aios/bin/llama-server"

# ---------------------------------------------------------------------------
# 4. Local AI model (verified download or air-gapped file)
# ---------------------------------------------------------------------------
MODEL_META_JSON="$WORK_DIR/model.json"
if [ "$SKIP_MODEL" -eq 0 ]; then
    log "Resolving and verifying local model"
    FETCH_ARGS=(--dest "$WORK_DIR/model" --json)
    if [ -n "$MODEL_FILE" ]; then FETCH_ARGS+=(--model-file "$MODEL_FILE"); fi
    # For an air-gapped custom file, only verify against the registry when the
    # user explicitly named a model id; otherwise --model-sha256 is authoritative.
    if [ -n "$MODEL_ID" ] && { [ -z "$MODEL_FILE" ] || [ "$MODEL_ID_EXPLICIT" -eq 1 ]; }; then
        FETCH_ARGS+=(--model-id "$MODEL_ID")
    fi
    if [ -n "$MODEL_SHA256" ]; then FETCH_ARGS+=(--model-sha256 "$MODEL_SHA256"); fi
    if [ "$ALLOW_UNVERIFIED_MODEL" -eq 1 ]; then FETCH_ARGS+=(--allow-unverified-model); fi
    python3 "$SCRIPT_DIR/fetch_model.py" "${FETCH_ARGS[@]}" > "$MODEL_META_JSON" \
        || die "model fetch/verification failed"
    MODEL_PATH="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["path"])' "$MODEL_META_JSON")"
    MODEL_FILENAME="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["filename"])' "$MODEL_META_JSON")"
    cp "$MODEL_PATH" "$ROOTFS/usr/lib/aios/models/$MODEL_FILENAME"
    {
        printf 'AI OS image model\n'
        printf 'file: %s\n' "$MODEL_FILENAME"
        printf 'sha256: %s\n' "$(sha256_of "$MODEL_PATH")"
        printf 'source: %s\n' "$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get("model_id"))' "$MODEL_META_JSON")"
    } > "$ROOTFS/usr/lib/aios/models/README.txt"
else
    log "Skipping bundled model (--skip-model); provide one in /usr/lib/aios/models on the live system"
    printf '{"model_id":"none","filename":"","sha256":"","verified":false}\n' > "$MODEL_META_JSON"
    printf 'No model bundled. Add a GGUF model to /usr/lib/aios/models/ before starting the agent.\n' \
        > "$ROOTFS/usr/lib/aios/models/README.txt"
fi

# Locale / timezone defaults for the live environment.
in_chroot locale-gen en_US.UTF-8 >/dev/null 2>&1 || true
ln -sf /usr/share/zoneinfo/UTC "$ROOTFS/etc/localtime" 2>/dev/null || true
printf 'en_US.UTF-8 UTF-8\nC.UTF-8 UTF-8\n' > "$ROOTFS/etc/locale.gen" 2>/dev/null || true

# ---------------------------------------------------------------------------
# 5. Initramfs (regenerated with casper hooks) and kernel/initrd extraction
# ---------------------------------------------------------------------------
log "Regenerating initramfs inside the target root"
in_chroot update-initramfs -u -k all >"$WORK_DIR/initramfs.log" 2>&1 \
    || { tail -n 40 "$WORK_DIR/initramfs.log" >&2; die "update-initramfs failed"; }
cleanup_mounts

KERNEL="$(find "$ROOTFS/boot" -maxdepth 1 -type f -name 'vmlinuz-*' | sort -V | tail -1)"
if [ -z "$KERNEL" ] && [ -f "$ROOTFS/boot/vmlinuz" ]; then KERNEL="$ROOTFS/boot/vmlinuz"; fi
INITRD="$(find "$ROOTFS/boot" -maxdepth 1 -type f -name 'initrd.img-*' | sort -V | tail -1)"
if [ -z "$INITRD" ] && [ -f "$ROOTFS/boot/initrd" ]; then INITRD="$ROOTFS/boot/initrd"; fi
[ -n "$KERNEL" ] && [ -f "$KERNEL" ] || die "no kernel image found under $ROOTFS/boot"
[ -n "$INITRD" ] && [ -f "$INITRD" ] || die "no initramfs found under $ROOTFS/boot"

mkdir -p "$ISO_ROOT/casper" "$ISO_ROOT/live" "$ISO_ROOT/boot/grub/i386-pc" \
         "$ISO_ROOT/EFI/BOOT" "$ISO_ROOT/EFI/ubuntu" "$ISO_ROOT/.disk"
cp "$KERNEL" "$ISO_ROOT/casper/vmlinuz"
cp "$INITRD" "$ISO_ROOT/casper/initrd"

# ---------------------------------------------------------------------------
# 6. Secure Boot material and UEFI boot files
# ---------------------------------------------------------------------------
log "Preparing UEFI boot files (secure boot mode: $SECBOOT)"
BOOTX64="$WORK_DIR/BOOTX64.EFI"
GRUBX64_EXTRA=""
GRUB_UEFI_MODULES=(part_gpt part_msdos fat ext2 normal configfile loopback chain search search_label
                   search_fs_uuid search_fs_file linux echo test true all_video gfxterm gfxmenu
                   efi_gop efi_uga serial terminal terminfo reboot halt)
build_unsigned_grub() {
    local out="$1"
    grub-mkimage -O x86_64-efi -o "$out" -p /boot/grub -d "$GRUB_EFI_DIR" "${GRUB_UEFI_MODULES[@]}"
}

case "$SECBOOT" in
    none)
        build_unsigned_grub "$BOOTX64"
        ;;
    signed)
        SHIM=""
        for cand in shimx64.efi.signed shimx64.efi.dualsigned shimx64.efi.signed.latest shimx64.efi; do
            SHIM="$(find "$ROOTFS/usr/lib" -type f -name "$cand" 2>/dev/null | head -1)"
            [ -n "$SHIM" ] && break
        done
        SGRUB="$(find "$ROOTFS/usr/lib" -type f -name 'grubx64.efi.signed' 2>/dev/null | head -1)"
        [ -n "$SHIM" ] || die "signed shim not found in target rootfs (package shim-signed). Use --secboot none to build unsigned media."
        [ -n "$SGRUB" ] || die "signed grub not found in target rootfs (package grub-efi-amd64-signed). Use --secboot none to build unsigned media."
        cp "$SHIM" "$BOOTX64"
        split_pe="$WORK_DIR/grubx64.efi"
        cp "$SGRUB" "$split_pe"
        GRUBX64_EXTRA="$split_pe"
        log "Using signed chain: $(basename "$SHIM") + $(basename "$SGRUB") (SHA-256 recorded in manifest)"
        ;;
    custom)
        if [ -z "$KEYS_DIR" ]; then
            KEYS_DIR="$WORK_DIR/secureboot-keys"
        fi
        if [ ! -f "$KEYS_DIR/db.key" ] || [ ! -f "$KEYS_DIR/db.crt" ]; then
            log "Generating Secure Boot custom keys in $KEYS_DIR"
            "$SCRIPT_DIR/secureboot/generate-keys.sh" "$KEYS_DIR"
        fi
        build_unsigned_grub "$WORK_DIR/grubx64.unsigned.efi"
        "$SCRIPT_DIR/secureboot/sign-efi.sh" grub "$KEYS_DIR" "$WORK_DIR/grubx64.unsigned.efi" "$WORK_DIR/grubx64.signed.efi"
        cp "$WORK_DIR/grubx64.signed.efi" "$BOOTX64"
        GRUBX64_EXTRA="$WORK_DIR/grubx64.signed.efi"
        # GRUB verifies the kernel in Secure Boot mode; sign it with db.
        "$SCRIPT_DIR/secureboot/sign-efi.sh" kernel "$KEYS_DIR" "$KERNEL" "$WORK_DIR/vmlinuz.signed"
        cp "$WORK_DIR/vmlinuz.signed" "$ISO_ROOT/casper/vmlinuz"
        mkdir -p "$OUTPUT_DIR/keys"
        cp "$KEYS_DIR"/*.crt "$KEYS_DIR"/*.esl "$KEYS_DIR"/*.auth "$OUTPUT_DIR/keys/" 2>/dev/null || true
        ;;
esac

# ---------------------------------------------------------------------------
# 7. GRUB configuration for BIOS, UEFI and serial console
# ---------------------------------------------------------------------------
CMDLINE="boot=casper iso-scan/filename=/live/aios.squashfs noprompt noeject console=ttyS0,115200 console=tty0"
if [ -n "$EXTRA_CMDLINE" ]; then CMDLINE="$CMDLINE $EXTRA_CMDLINE"; fi
python3 - "$SCRIPT_DIR/grub/grub.cfg" "$WORK_DIR/grub.cfg" "$VERSION" "$CMDLINE" <<'PY'
import sys
tpl, out, version, cmdline = sys.argv[1:5]
text = open(tpl, encoding="utf-8").read().replace("@VERSION@", version).replace("@CMDLINE@", cmdline)
open(out, "w", encoding="utf-8").write(text)
PY
for dest in "$ISO_ROOT/boot/grub/grub.cfg" "$ISO_ROOT/EFI/BOOT/grub.cfg" "$ISO_ROOT/EFI/ubuntu/grub.cfg"; do
    cp "$WORK_DIR/grub.cfg" "$dest"
done

# Build the FAT EFI System Partition image used for UEFI boot (and El Torito).
EFI_IMG="$ISO_ROOT/boot/grub/efi.img"
dd if=/dev/zero of="$EFI_IMG" bs=1M count=40 status=none
mkfs.vfat -F 32 -n AIOSEFI "$EFI_IMG" >/dev/null
mmd -i "$EFI_IMG" ::/EFI ::/EFI/BOOT ::/EFI/ubuntu ::/boot ::/boot/grub
mcopy -i "$EFI_IMG" "$BOOTX64" ::/EFI/BOOT/BOOTX64.EFI
if [ -n "$GRUBX64_EXTRA" ]; then
    mcopy -i "$EFI_IMG" "$GRUBX64_EXTRA" ::/EFI/BOOT/grubx64.efi
fi
mcopy -i "$EFI_IMG" "$WORK_DIR/grub.cfg" ::/EFI/BOOT/grub.cfg
mcopy -i "$EFI_IMG" "$WORK_DIR/grub.cfg" ::/EFI/ubuntu/grub.cfg
mcopy -i "$EFI_IMG" "$WORK_DIR/grub.cfg" ::/boot/grub/grub.cfg

# ---------------------------------------------------------------------------
# 8. BIOS El Torito boot image (GRUB core.img)
# ---------------------------------------------------------------------------
log "Building GRUB BIOS El Torito image"
ELTORITO="$ISO_ROOT/boot/grub/i386-pc/eltorito.img"
grub-mkimage -O i386-pc-eltorito -o "$ELTORITO" -p /boot/grub -d "$GRUB_I386_DIR" \
    biosdisk iso9660 part_gpt part_msdos fat ext2 normal configfile loopback chain \
    search search_label search_fs_uuid search_fs_file linux echo test true serial terminal \
    terminfo reboot halt
BOOT_HYBRID="$GRUB_I386_DIR/boot_hybrid.img"
[ -f "$BOOT_HYBRID" ] || die "missing $BOOT_HYBRID (package grub-pc-bin)"

# ---------------------------------------------------------------------------
# 9. Squashfs live root (read-only lower layer for casper overlay)
# ---------------------------------------------------------------------------
log "Creating squashfs live root (zstd)"
cleanup_mounts
mksquashfs "$ROOTFS" "$ISO_ROOT/live/aios.squashfs" \
    -comp zstd -Xcompression-level 15 -noappend -no-progress \
    -wildcards -e 'proc/*' 'sys/*' 'dev/*' 'tmp/*' 'run/*' 'var/cache/*' 'var/tmp/*' \
    'var/lib/apt/lists/*' 'var/lib/aios/*' 'usr/lib/aios/models/*.part' >"$WORK_DIR/mksquashfs.log" 2>&1 \
    || { tail -n 30 "$WORK_DIR/mksquashfs.log" >&2; die "mksquashfs failed"; }

cat > "$ISO_ROOT/.disk/info" <<EOF
AI OS $VERSION — live installation environment ($SECBOOT secure boot mode)
EOF
cat > "$ISO_ROOT/README.txt" <<EOF
AI OS $VERSION live installation media.

The AI agent starts automatically on tty1. Emergency shells: tty2 (Ctrl+Alt+F2)
and the serial console. Run 'aios chat' from any shell.

Persistence: create a partition labelled AIOSDATA (ext4). It is mounted at
/var/lib/aios, so conversation history and installation state survive reboots.

This medium runs from the USB drive / ISO; the root filesystem is a read-only
squashfs with a tmpfs overlay (casper). To update AI OS, flash a new release image.
EOF

# Secure Boot material sanity check before assembling the ISO.
# This checks that the expected signed binaries are present in the staging
# area.  It does NOT prove that firmware will accept them; boot verification is
# done separately by image/test-qemu.sh (UEFI Secure Boot test).
if [ "$SECBOOT_CHECK" -eq 1 ] && [ "$SECBOOT" != "none" ]; then
    [ -s "$WORK_DIR/BOOTX64.EFI" ] || die "Secure Boot sanity check failed: BOOTX64.EFI missing"
    if [ "$SECBOOT" = "signed" ]; then
        [ -s "$WORK_DIR/grubx64.efi" ] || die "Secure Boot sanity check failed: signed grubx64.efi missing"
    else
        [ -s "$WORK_DIR/grubx64.signed.efi" ] || die "Secure Boot sanity check failed: signed grubx64.efi missing"
        [ -s "$WORK_DIR/vmlinuz.signed" ] || die "Secure Boot sanity check failed: signed kernel missing"
    fi
fi

# ---------------------------------------------------------------------------
# 10. Hybrid ISO (Legacy BIOS + UEFI, isohybrid for USB)
# ---------------------------------------------------------------------------
OUT_NAME="aios-$VERSION-$SECBOOT-amd64"
OUT_ISO="$OUTPUT_DIR/$OUT_NAME.iso"
log "Assembling hybrid ISO: $OUT_ISO"
xorriso -as mkisofs \
    -r -J -joliet-long -iso-level 3 -V "$ISO_LABEL" \
    --grub2-mbr "$BOOT_HYBRID" --grub2-boot-info \
    -b boot/grub/i386-pc/eltorito.img -no-emul-boot -boot-load-size 4 -boot-info-table \
    -eltorito-alt-boot -e boot/grub/efi.img -no-emul-boot -isohybrid-gpt-basdat \
    -o "$OUT_ISO" "$ISO_ROOT" >"$WORK_DIR/xorriso.log" 2>&1 \
    || { tail -n 30 "$WORK_DIR/xorriso.log" >&2; die "xorriso failed"; }

# ---------------------------------------------------------------------------
# 11. Checksums, package list and build manifest
# ---------------------------------------------------------------------------
( cd "$OUTPUT_DIR" && sha256sum "$OUT_NAME.iso" > "$OUT_NAME.iso.sha256" )
ISO_SHA="$(sha256_of "$OUT_ISO")"
ISO_BYTES="$(stat -c '%s' "$OUT_ISO")"
in_chroot dpkg-query -W -f='${Package}=${Version}\n' 2>/dev/null | sort > "$WORK_DIR/packages.txt" || true

MODEL_ID_FOR_MANIFEST="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("model_id",""))' "$MODEL_META_JSON")"
MODEL_FILE_FOR_MANIFEST="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("filename",""))' "$MODEL_META_JSON")"
MODEL_SHA_FOR_MANIFEST="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("sha256",""))' "$MODEL_META_JSON")"
MODEL_LICENSE_FOR_MANIFEST="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("license",""))' "$MODEL_META_JSON")"
MODEL_METHOD_FOR_MANIFEST="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("method",""))' "$MODEL_META_JSON")"
MANIFEST_ARGS=(--version "$VERSION" --output "$OUTPUT_DIR/$OUT_NAME.manifest.json" --iso "$OUT_ISO"
               --secure-boot "$SECBOOT" --packages-file "$WORK_DIR/packages.txt"
               --llama-source "llama.cpp $LLAMA_BUILD ($LLAMA_FLAVOR, sha256 $ACTUAL_LLAMA_SHA)"
               --model-json "$MODEL_META_JSON" --model-id "$MODEL_ID_FOR_MANIFEST"
               --model-license "$MODEL_LICENSE_FOR_MANIFEST" --model-method "$MODEL_METHOD_FOR_MANIFEST")
if [ -n "$MODEL_FILE_FOR_MANIFEST" ]; then
    MANIFEST_ARGS+=(--model-file "$ROOTFS/usr/lib/aios/models/$MODEL_FILE_FOR_MANIFEST"
                    --model-sha256 "$MODEL_SHA_FOR_MANIFEST")
fi
python3 "$SCRIPT_DIR/mkmanifest.py" "${MANIFEST_ARGS[@]}" >/dev/null \
    || die "manifest generation failed"

if [ "$ISO_BYTES" -ge 4294967296 ]; then
    SIZE_MIB=$((ISO_BYTES / 1024 / 1024))
    warn "ISO is ${SIZE_MIB} MiB, above the 4 GiB target. Use --model-id with a smaller tier or --skip-model."
fi

echo
echo "Build complete"
echo "  ISO:      $OUT_ISO ($((ISO_BYTES / 1024 / 1024)) MiB, sha256 $ISO_SHA)"
echo "  SHA256:   $OUTPUT_DIR/$OUT_NAME.iso.sha256"
echo "  Manifest: $OUTPUT_DIR/$OUT_NAME.manifest.json"
echo "  Secure bootstrap: $SECBOOT (see manifest; verify by booting, not by assumption)"
echo "  Flash:    sudo dd if=$OUT_ISO of=/dev/sdX bs=4M status=progress oflag=sync"
exit 0
