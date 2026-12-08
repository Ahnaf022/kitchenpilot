#!/usr/bin/env bash
# One-time environment bootstrap.
#
# Arch (and Debian 12+) mark the system Python as externally managed, so a bare
# `pip install` fails with `externally-managed-environment`. A venv is the right
# answer anyway -- it keeps this project's deps off your system Python.
set -euo pipefail

cd "$(dirname "$0")"

if [ ! -d .venv ]; then
    echo "Creating .venv ..."
    python3 -m venv .venv
fi

# shellcheck disable=SC1091
source .venv/bin/activate
python -m pip install --upgrade pip --quiet
python -m pip install -r requirements.txt

echo
echo "Done."
echo
echo "Run it directly -- no activation needed, works in any shell:"
echo "    .venv/bin/python -m kitchenpilot.cli backtest --synthetic"
echo "    .venv/bin/pytest -q"
echo
echo "Or activate first (pick the one matching your shell):"
echo "    fish:      source .venv/bin/activate.fish"
echo "    bash/zsh:  source .venv/bin/activate"
