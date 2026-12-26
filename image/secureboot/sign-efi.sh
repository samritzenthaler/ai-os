#!/usr/bin/env bash
# Sign a UEFI PE binary (GRUB or Linux kernel) with the custom Secure Boot db key.
#
# Usage:
#   sign-efi.sh grub   KEYS_DIR INPUT.efi OUTPUT.efi
#   sign-efi.sh kernel KEYS_DIR vmlinuz  vmlinuz.signed
#
# Requires sbsign (package sbsigntool) and db.key/db.crt in KEYS_DIR.
set -Eeuo pipefail

KIND="${1:?usage: sign-efi.sh grub|kernel KEYS_DIR INPUT OUTPUT}"
KEYS_DIR="${2:?}"
IN="${3:?}"
OUT="${4:?}"

case "$KIND" in grub|kernel) ;; *) echo "error: kind must be grub or kernel" >&2; exit 2 ;; esac
[ -f "$IN" ] || { echo "error: input not found: $IN" >&2; exit 1; }
[ -f "$KEYS_DIR/db.key" ] && [ -f "$KEYS_DIR/db.crt" ] || {
    echo "error: $KEYS_DIR/db.key and db.crt are required (run generate-keys.sh first)" >&2
    exit 1
}
if ! command -v sbsign >/dev/null 2>&1; then
    echo "error: sbsign not found (install sbsigntool)" >&2
    exit 1
fi
mkdir -p "$(dirname "$OUT")"
sbsign --key "$KEYS_DIR/db.key" --cert "$KEYS_DIR/db.crt" --output "$OUT" "$IN"
sbverify --cert "$KEYS_DIR/db.crt" "$OUT" >/dev/null
echo "signed $KIND: $OUT (verified against db.crt)"
