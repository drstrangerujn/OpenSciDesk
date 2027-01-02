#!/usr/bin/env bash
# OpenSciDesk · environment setup (uv)
# Creates the .venv and installs the project + tooling with uv. Optionally also
# creates the comprehensive Python and R kernel environments. Run this once,
# then launch the app with ./scripts/start.sh.
set -euo pipefail
cd "$(dirname "$0")/.."

usage() {
  cat <<'EOF'
Usage: ./scripts/setup.sh [OPTION]

  (no option)              install the lightweight control .venv
  --with-kernel-envs       also create the standard Python + R Conda envs
  --update-kernel-envs     create or update the standard Python + R Conda envs
  -h, --help               show this help

The kernel-env options require micromamba, mamba, or conda on PATH.
EOF
}

kernel_envs_mode="none"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --with-kernel-envs)
      kernel_envs_mode="create"
      ;;
    --update-kernel-envs)
      kernel_envs_mode="update"
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

if ! command -v uv >/dev/null 2>&1; then
  echo "error: 'uv' not found. Install it first:" >&2
  echo "  curl -LsSf https://astral.sh/uv/install.sh | sh    # or: pip install uv" >&2
  exit 1
fi

# 1) first-run config (secrets optional — set your model in the UI later)
if [ ! -f .env ] && [ -f deploy/.env.example ]; then
  cp deploy/.env.example .env
  echo "· created .env from deploy/.env.example"
fi

# 2) create .venv and install: core + dev tools (pytest) + science extra
uv sync --extra science
echo "· environment ready → .venv/"

# 3) optionally build the comprehensive, persistent Python + R kernel envs
if [ "$kernel_envs_mode" != "none" ]; then
  conda_exe=""
  for candidate in micromamba mamba conda; do
    if command -v "$candidate" >/dev/null 2>&1; then
      conda_exe="$candidate"
      break
    fi
  done
  if [ -z "$conda_exe" ]; then
    echo "error: micromamba, mamba, or conda not found on PATH." >&2
    exit 1
  fi
  env_verb="create"
  if [ "$kernel_envs_mode" = "update" ]; then
    env_verb="update"
  fi
  for spec in envs/python.yml envs/r.yml; do
    if [ ! -f "$spec" ]; then
      echo "warn: missing $spec, skipping" >&2
      continue
    fi
    "$conda_exe" env "$env_verb" -f "$spec"
  done
  uv run openscidesk doctor || true
  echo "· Python + R kernel environments ready"
fi

echo "· setup complete — launch with ./scripts/start.sh"
