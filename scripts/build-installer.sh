#!/usr/bin/env sh
# Convenience wrapper: build AI OS installation media.
#   scripts/build-installer.sh [image/build.sh options]
# Example:
#   sudo scripts/build-installer.sh --model-id qwen2.5-3b-instruct-q4km --output image/out
set -eu
HERE="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec "$HERE/../image/build.sh" "$@"
