#!/usr/bin/env bash
# Generate a custom UEFI Secure Boot key hierarchy (PK, KEK, db).
#
# Outputs (in OUTDIR):
#   PK.key PK.crt PK.esl PK.auth    Platform Key (enrolls in firmware setup mode)
#   KEK.key KEK.crt KEK.esl KEK.auth Key Exchange Key (used to sign db updates)
#   db.key db.crt db.esl db.auth    Signature Database (signs GRUB + kernel)
#
# Requires: openssl.  The .esl/.auth files are produced when cert-to-efi-sig-list,
# sign-efi-sig-list and efi-updatevar are available (package efitools); otherwise
# only the keys/certs are written and the script prints how to finish enrollment.
# For QEMU OVMF testing the .esl files can be enrolled with EnrollDefaultKeys or
# the OVMF "VirtFW" variables tooling; physical machines use the firmware setup
# UI (or KeyTool) to enroll PK/KEK/db from the generated .auth files.
set -Eeuo pipefail

OUTDIR="${1:?usage: generate-keys.sh OUTDIR}"
mkdir -p "$OUTDIR"
cd "$OUTDIR"

command -v openssl >/dev/null 2>&1 || { echo "error: openssl is required" >&2; exit 1; }

new_key() {
    local name="$1" cn="$2"
    if [ -f "$name.key" ] && [ -f "$name.crt" ]; then
        echo "keeping existing $name key/cert"
        return 0
    fi
    openssl req -new -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 \
        -subj "/CN=AI OS Secure Boot $cn/" \
        -keyout "$name.key" -out "$name.crt" >/dev/null 2>&1
    chmod 600 "$name.key"
    echo "generated $name.key / $name.crt"
}

new_key PK "Platform Key"
new_key KEK "Key Exchange Key"
new_key db "Signature Database"

# Microsoft-compatible GUIDs (must be unique per key role).
cat > GUID.txt <<'GUIDEOF'
PK=$(python3 -c 'import uuid; print(uuid.uuid4())' 2>/dev/null || echo 11111111-2222-3333-4444-555555555551)
KEK=$(python3 -c 'import uuid; print(uuid.uuid4())' 2>/dev/null || echo 11111111-2222-3333-4444-555555555552)
db=$(python3 -c 'import uuid; print(uuid.uuid4())' 2>/dev/null || echo 11111111-2222-3333-4444-555555555553)
GUIDEOF
# shellcheck disable=SC1091
. ./GUID.txt

have_efitools=1
for tool in cert-to-efi-sig-list sign-efi-sig-list; do
    command -v "$tool" >/dev/null 2>&1 || have_efitools=0
done

if [ "$have_efitools" -eq 1 ]; then
    cert-to-efi-sig-list -g "$PK"  PK.crt  PK.esl
    cert-to-efi-sig-list -g "$KEK" KEK.crt KEK.esl
    cert-to-efi-sig-list -g "$db"  db.crt  db.esl
    # Self-sign PK; KEK and db updates are signed by their parent key.
    sign-efi-sig-list -k PK.key  -c PK.crt  PK  PK.esl  PK.auth
    sign-efi-sig-list -k PK.key  -c PK.crt  KEK KEK.esl KEK.auth
    sign-efi-sig-list -k KEK.key -c KEK.crt db  db.esl  db.auth
    echo "wrote PK.esl PK.auth KEK.esl KEK.auth db.esl db.auth"
else
    echo "efitools not installed: wrote keys/certs only."
    echo "Install efitools (cert-to-efi-sig-list, sign-efi-sig-list) to produce .esl/.auth for firmware enrollment,"
    echo "or enroll db.crt (and PK.crt/KEK.crt) in firmware setup mode manually."
fi

echo "Keys are in $OUTDIR."
echo "Sign the GRUB binary and kernel with:"
echo "  image/secureboot/sign-efi.sh grub   $OUTDIR <grubx64.unsigned.efi> <grubx64.signed.efi>"
echo "  image/secureboot/sign-efi.sh kernel $OUTDIR <vmlinuz> <vmlinuz.signed>"
echo "Then enroll PK/KEK/db in the target firmware (see image/secureboot/README.md)."
