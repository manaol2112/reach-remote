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

# Hardware video engine (macOS only). Reach still works without it, using
# still images, so a failed build is reported but does not stop the setup.
if [ "$(uname -s)" = "Darwin" ]; then
  if command -v swiftc >/dev/null 2>&1; then
    mkdir -p .build
    echo "Building the video engine..."
    if swiftc -O -swift-version 5 macvideo/main.swift -o .build/reach-video; then
      echo "Built .build/reach-video"
    else
      echo "The video engine did not compile. Fix macvideo/main.swift (see CLAUDE.md) and re-run." >&2
    fi
  else
    echo "swiftc not found: install the Xcode command line tools (xcode-select --install)" >&2
    echo "and re-run ./setup.sh to get smooth hardware video." >&2
  fi
fi

echo
echo "Installed. Next:"
echo "  .venv/bin/python -m reach doctor --prompt     # check permissions and capture"
echo "  .venv/bin/python -m reach serve               # run the helper"
