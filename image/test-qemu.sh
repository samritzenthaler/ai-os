#!/usr/bin/env bash
# Boot-test AI OS installation media under QEMU (BIOS, UEFI, UEFI Secure Boot).
#
# Requires: qemu-system-x86_64, SeaBIOS (shipped with QEMU), OVMF firmware for
# the UEFI test, KVM (recommended; TCG fallback is much slower).
#
# Exit codes:
#   0  all selected modes PASSED
#   1  at least one selected mode FAILED
#   2  usage error / ISO missing
#   3  nothing failed, but at least one selected mode was SKIPPED (missing
#      dependency such as qemu, OVMF or KVM).  Skips are reported, never hidden.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ISO=""
MODE="all"
TIMEOUT=300
MEMORY=4096
ACCEL="auto"
EXPECT="AIOS_LIVE_READY"
SERIAL_LOG=""
OVMF_CODE=""
OVMF_VARS=""
CUSTOM_KEYS=""
QEMU_BIN="${QEMU_BIN:-qemu-system-x86_64}"
EXTRA_QEMU_ARGS=""

usage() {
    cat <<EOF
AI OS QEMU boot test

Usage: image/test-qemu.sh --iso PATH [OPTIONS]

Options:
  --iso PATH             Installation ISO to boot (required)
  --mode MODE            bios | uefi | uefi-secureboot | all (default: all)
  --timeout SECONDS      Boot timeout per mode (default: 300)
  --memory MB            Guest RAM (default: 4096)
  --accel auto|kvm|tcg   Virtualisation backend (default: auto: kvm then tcg)
  --expect MARKER        Serial marker that proves the AI OS live environment
                         started (default: AIOS_LIVE_READY)
  --serial-log PATH      Write combined serial logs under this path prefix
  --ovmf-code FILE       OVMF CODE firmware file
  --ovmf-vars FILE       OVMF VARS template (copied before each boot)
  --custom-keys DIR      Unused placeholder for custom-key OVMF vars: pass
                         --ovmf-code/--ovmf-vars with your enrolled variables.
  --extra-qemu-args STR  Additional raw arguments appended to qemu
  -h, --help             Show this help

Notes:
  * BIOS uses SeaBIOS with -machine q35.
  * UEFI uses OVMF; the Secure Boot test uses OVMF's Microsoft-enrolled
    variables (OVMF_CODE_4M.ms.fd / OVMF_VARS_4M.ms.fd) when available, which
    accepts the distribution-signed shim+GRUB chain.
  * A PASS means the serial log contained the marker and no kernel panic was
    seen.  It does not prove hardware compatibility.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --iso) ISO="${2:?}"; shift 2 ;;
        --mode) MODE="${2:?}"; shift 2 ;;
        --timeout) TIMEOUT="${2:?}"; shift 2 ;;
        --memory) MEMORY="${2:?}"; shift 2 ;;
        --accel) ACCEL="${2:?}"; shift 2 ;;
        --expect) EXPECT="${2:?}"; shift 2 ;;
        --serial-log) SERIAL_LOG="${2:?}"; shift 2 ;;
        --ovmf-code) OVMF_CODE="${2:?}"; shift 2 ;;
        --ovmf-vars) OVMF_VARS="${2:?}"; shift 2 ;;
        --custom-keys) CUSTOM_KEYS="${2:?}"; shift 2 ;;
        --extra-qemu-args) EXTRA_QEMU_ARGS="${2:?}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "error: unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

[ -n "$ISO" ] || { echo "error: --iso is required" >&2; exit 2; }
[ -f "$ISO" ] || { echo "error: ISO not found: $ISO" >&2; exit 2; }
case "$MODE" in bios|uefi|uefi-secureboot|all) ;; *) echo "error: invalid --mode $MODE" >&2; exit 2 ;; esac

LOG_DIR="$(dirname "$ISO")/qemu-logs"
if [ -n "$SERIAL_LOG" ]; then
    mkdir -p "$(dirname "$SERIAL_LOG")"
    LOG_PREFIX="$SERIAL_LOG"
else
    mkdir -p "$LOG_DIR"
    LOG_PREFIX="$LOG_DIR/$(basename "$ISO" .iso)-$(date +%Y%m%d-%H%M%S)"
fi

PASS_COUNT=0
FAIL_COUNT=0
SKIP_COUNT=0

report() {
    local mode="$1" status="$2" log="$3" reason="${4:-}"
    printf 'RESULT mode=%s status=%s log=%s%s\n' "$mode" "$status" "$log" "${reason:+ reason=$reason}"
    case "$status" in
        PASS) PASS_COUNT=$((PASS_COUNT + 1)) ;;
        FAIL) FAIL_COUNT=$((FAIL_COUNT + 1)) ;;
        SKIP) SKIP_COUNT=$((SKIP_COUNT + 1)) ;;
    esac
}

find_first() {
    local f
    for f in "$@"; do
        if [ -f "$f" ]; then printf '%s' "$f"; return 0; fi
    done
    return 1
}

select_accel() {
    local want="$ACCEL" accel_args=""
    if [ "$want" = "auto" ]; then
        if [ -r /dev/kvm ] && { [ -w /dev/kvm ] || [ -c /dev/kvm ]; } && "$QEMU_BIN" -accel help 2>/dev/null | grep -qw kvm; then
            want="kvm"
        else
            want="tcg"
        fi
    fi
    if [ "$want" = "kvm" ]; then
        if [ -c /dev/kvm ] && "$QEMU_BIN" -accel help 2>/dev/null | grep -qw kvm; then
            accel_args="-accel kvm -cpu host"
        elif [ "$ACCEL" = "kvm" ]; then
            ACCEL_ERR="KVM requested but not available"
            return 1
        else
            accel_args="-accel tcg"
            ACCEL_USED="tcg"
            return 0
        fi
    else
        accel_args="-accel tcg"
    fi
    ACCEL_USED="$want"
    ACCEL_ARGS="$accel_args"
    return 0
}

qemu_available() {
    command -v "$QEMU_BIN" >/dev/null 2>&1
}

boot_case() {
    local mode="$1"
    local log="${LOG_PREFIX}-${mode}.log"
    : > "$log"
    local -a args=(-machine q35 -m "$MEMORY" -display none -no-reboot -monitor none
                   -serial "file:$log" -nic user,model=e1000 -rtc base=utc)
    local accel_err=""
    ACCEL_USED=""; ACCEL_ARGS=""; ACCEL_ERR=""
    if [ "$mode" = "uefi" ]; then
        local code vars
        code="$(find_first "$OVMF_CODE" "${OVMF_CODE:-/nonexistent}" \
            /usr/share/OVMF/OVMF_CODE_4M.fd /usr/share/OVMF/OVMF_CODE.fd \
            /usr/share/ovmf/OVMF.fd /usr/share/edk2-ovmf/x64/OVMF_CODE.fd 2>/dev/null || true)"
        if [ -n "${OVMF_VARS:-}" ]; then vars="$OVMF_VARS"; else
            vars="$(find_first /usr/share/OVMF/OVMF_VARS_4M.fd /usr/share/OVMF/OVMF_VARS.fd \
                /usr/share/edk2-ovmf/x64/OVMF_VARS.fd 2>/dev/null || true)"
        fi
        if [ -z "$code" ] || [ -z "$vars" ] || [ ! -f "$code" ] || [ ! -f "$vars" ]; then
            report "$mode" SKIP "$log" "OVMF firmware not found (install ovmf)"
            return 0
        fi
        cp "$vars" "${log%.log}.ovmf-vars.fd"
        args+=(-drive "if=pflash,format=raw,unit=0,readonly=on,file=$code"
               -drive "if=pflash,format=raw,unit=1,file=${log%.log}.ovmf-vars.fd")
    elif [ "$mode" = "uefi-secureboot" ]; then
        local code vars
        code="$(find_first "${OVMF_CODE:-/nonexistent}" \
            /usr/share/OVMF/OVMF_CODE_4M.ms.fd /usr/share/OVMF/OVMF_CODE_4M.secboot.fd \
            /usr/share/edk2-ovmf/x64/OVMF_CODE.secboot.fd 2>/dev/null || true)"
        if [ -n "${OVMF_VARS:-}" ]; then vars="$OVMF_VARS"; else
            vars="$(find_first /usr/share/OVMF/OVMF_VARS_4M.ms.fd /usr/share/edk2-ovmf/x64/OVMF_VARS.ms.fd 2>/dev/null || true)"
        fi
        if [ -z "$code" ] || [ -z "$vars" ] || [ ! -f "$code" ] || [ ! -f "$vars" ]; then
            report "$mode" SKIP "$log" "OVMF Secure Boot variables (MS-enrolled) not found; pass --ovmf-code/--ovmf-vars"
            return 0
        fi
        cp "$vars" "${log%.log}.ovmf-vars.fd"
        args+=(-drive "if=pflash,format=raw,unit=0,readonly=on,file=$code"
               -drive "if=pflash,format=raw,unit=1,file=${log%.log}.ovmf-vars.fd")
    fi
    args+=(-drive "file=$ISO,format=raw,media=cdrom,readonly=on" -boot d)
    if ! select_accel; then
        report "$mode" SKIP "$log" "$ACCEL_ERR"
        return 0
    fi
    args+=($ACCEL_ARGS)
    if [ -n "$EXTRA_QEMU_ARGS" ]; then
        # shellcheck disable=SC2206
        args+=($EXTRA_QEMU_ARGS)
    fi
    echo "[test-qemu] mode=$mode accel=$ACCEL_USED timeout=${TIMEOUT}s log=$log"
    "$QEMU_BIN" "${args[@]}" >"${log%.log}.qemu.out" 2>&1 &
    local qpid=$!
    local waited=0
    local passed=0
    local reason=""
    while [ "$waited" -lt "$TIMEOUT" ]; do
        if ! kill -0 "$qpid" 2>/dev/null; then
            break
        fi
        if grep -aq "$EXPECT" "$log" 2>/dev/null; then
            passed=1
            break
        fi
        if grep -aqE "Kernel panic|Security Violation|Access Denied|No bootable device|invalid signature|Verification failed" "$log" 2>/dev/null; then
            reason="fatal boot error in serial log"
            break
        fi
        sleep 1
        waited=$((waited + 1))
    done
    kill "$qpid" 2>/dev/null || true
    wait "$qpid" 2>/dev/null || true
    if [ "$passed" -eq 1 ]; then
        if grep -aqE "Kernel panic|Security Violation|Access Denied" "$log" 2>/dev/null; then
            report "$mode" FAIL "$log" "marker seen but a fatal error was also logged"
        else
            report "$mode" PASS "$log" "marker '$EXPECT' seen after ${waited}s ($ACCEL_USED)"
        fi
    else
        if [ -z "$reason" ]; then reason="marker '$EXPECT' not seen within ${TIMEOUT}s"; fi
        report "$mode" FAIL "$log" "$reason"
        if [ -f "${log%.log}.qemu.out" ]; then
            echo "[test-qemu] qemu stderr tail:" >&2
            tail -n 5 "${log%.log}.qemu.out" >&2 || true
        fi
    fi
}

if ! qemu_available; then
    echo "SKIP: $QEMU_BIN not found. Install qemu-system-x86 (package qemu-system-x86) to run boot tests." >&2
    if [ "$MODE" = "all" ]; then
        for m in bios uefi uefi-secureboot; do report "$m" SKIP "${LOG_PREFIX}-${m}.log" "qemu not installed"; done
    else
        report "$MODE" SKIP "${LOG_PREFIX}-${MODE}.log" "qemu not installed"
    fi
    echo "[test-qemu] summary: PASS=$PASS_COUNT FAIL=$FAIL_COUNT SKIP=$SKIP_COUNT"
    exit 3
fi

case "$MODE" in
    bios) boot_case bios ;;
    uefi) boot_case uefi ;;
    uefi-secureboot) boot_case uefi-secureboot ;;
    all) boot_case bios; boot_case uefi; boot_case uefi-secureboot ;;
esac

echo "[test-qemu] summary: PASS=$PASS_COUNT FAIL=$FAIL_COUNT SKIP=$SKIP_COUNT"
if [ "$FAIL_COUNT" -gt 0 ]; then exit 1; fi
if [ "$SKIP_COUNT" -gt 0 ]; then exit 3; fi
exit 0
