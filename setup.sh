#!/bin/sh
# Creates .venv next to this file and installs what the helper needs.
set -eu
cd "$(dirname "$0")"

PY=""
for c in python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$c" >/dev/null 2>&1; then
    if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then PY="$c"; break; fi
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.9 or newer is required (try: brew install python)." >&2
  exit 1
fi

echo "Using $($PY --version) at $(command -v "$PY")"
"$PY" -m venv .venv
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet -r requirements.txt
echo
echo "Installed. Next:"
echo "  .venv/bin/python -m reach doctor --prompt     # check permissions and capture"
echo "  .venv/bin/python -m reach serve               # run the helper"
