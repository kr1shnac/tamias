#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
PYTHON="${PYTHON:-python3}"
exec "$PYTHON" -m pytest -q -p no:cacheprovider qa_regression
