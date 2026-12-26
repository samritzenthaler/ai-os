#!/usr/bin/env bash
# Run the AI OS test suite from the repository root.
set -Eeuo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
exec "${PYTHON:-python3}" -m unittest discover -s tests "$@"
