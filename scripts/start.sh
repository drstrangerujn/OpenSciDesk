#!/usr/bin/env bash
# OpenSciDesk · start the daemon + web UI from an already-configured environment.
# Run ./scripts/setup.sh first. Opens http://127.0.0.1:8760/ (set your model in the UI).
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -x .venv/bin/openscidesk ]; then
  RUN=(.venv/bin/openscidesk)
elif [ -x .venv/bin/python ]; then
  RUN=(.venv/bin/python -m openscidesk)
else
  echo "no .venv found — run ./scripts/setup.sh first." >&2
  exit 1
fi

echo "· starting OpenSciDesk → http://127.0.0.1:8760/  (set your model in Customize → Models)"
exec "${RUN[@]}" serve "$@"
