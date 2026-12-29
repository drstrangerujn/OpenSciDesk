#!/usr/bin/env bash
# OpenSciDesk · build a self-contained relocatable Linux .tar.gz bundle.
#
#   bash scripts/desktop/build_linux_bundle.sh
#   ARCH=aarch64 bash scripts/desktop/build_linux_bundle.sh
set -euo pipefail

APP_NAME="OpenSciDesk"
APP_NAME_LOWER="openscidesk"
PYSERIES="3.13"

REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}"
BUILD="${BUILD:-$REPO_ROOT/.build/desktop-linux}"
DIST="${DIST:-$REPO_ROOT/dist}"

VERSION="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$REPO_ROOT/openscidesk/__init__.py" | head -1)"
if [ -z "$VERSION" ]; then
  echo "error: could not read __version__ from openscidesk/__init__.py" >&2
  exit 1
fi

HOST_OS="$(uname -s)"
ARCH="${ARCH:-$(uname -m)}"
case "$ARCH" in
  x86_64|amd64)  ARCH="x86_64";  UV_TRIPLE="x86_64-unknown-linux-gnu"  ;;
  aarch64|arm64) ARCH="aarch64"; UV_TRIPLE="aarch64-unknown-linux-gnu" ;;
  *) echo "error: unsupported arch: $ARCH" >&2; exit 1 ;;
esac

CROSS=0
if [ "$HOST_OS" != "Linux" ]; then
  CROSS=1
elif [ "$ARCH" != "$(uname -m | sed -e 's/^amd64$/x86_64/' -e 's/^arm64$/aarch64/')" ]; then
  CROSS=1
fi

STAGE="$BUILD/stage"
APPDIR="$STAGE/$APP_NAME-$VERSION-linux-$ARCH"
RUNTIME="$APPDIR/runtime"
SRC="$APPDIR/src"
TARBALL="$DIST/$APP_NAME-$VERSION-linux-$ARCH.tar.gz"

echo "== OpenSciDesk Linux packaging =="
echo "  repo    : $REPO_ROOT"
echo "  version : $VERSION"
echo "  arch    : $ARCH"
echo "  host    : $HOST_OS $(uname -m)$( [ "$CROSS" = 1 ] && echo '  (CROSS-BUILD)' )"
echo "  build   : $BUILD"
echo "  tar out : $TARBALL"

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1"
  else shasum -a 256 "$1"
  fi
}

# 0) standalone CPython
echo "-- [0/10] locating standalone CPython $PYSERIES (linux-$ARCH) --"
PY_KEY="cpython-$PYSERIES-linux-$ARCH-gnu"
uv python install "$PY_KEY" >/dev/null 2>&1 || true
UV_PY_DIR="$(uv python dir 2>/dev/null || echo "$HOME/.local/share/uv/python")"
STDPY_ROOT="$(ls -d "$UV_PY_DIR"/cpython-"$PYSERIES".*-linux-"$ARCH"-gnu 2>/dev/null | sort -V | tail -1 || true)"
if [ -z "${STDPY_ROOT:-}" ] || [ ! -f "$STDPY_ROOT/bin/python3" ]; then
  echo "error: could not find a uv-managed standalone CPython $PYSERIES for linux-$ARCH" >&2
  exit 1
fi
echo "   using: $STDPY_ROOT"

# 1) clean & skeleton
echo "-- [1/10] cleaning & creating bundle skeleton --"
rm -rf "$BUILD"
mkdir -p "$RUNTIME" "$SRC" "$APPDIR/bin" "$DIST"

# 2) copy embedded Python runtime
echo "-- [2/10] copying embedded Python runtime --"
cp -R "$STDPY_ROOT/." "$RUNTIME/"
rm -f "$RUNTIME/BUILD" 2>/dev/null || true
rm -rf "$RUNTIME"/lib/python*/test "$RUNTIME"/lib/python*/idlelib \
       "$RUNTIME"/lib/python*/turtledemo "$RUNTIME"/lib/python*/lib2to3 2>/dev/null || true
find "$RUNTIME" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
python3 - "$RUNTIME" "$STDPY_ROOT" <<'SCRUB'
import pathlib, sys
runtime, prefix = pathlib.Path(sys.argv[1]), sys.argv[2]
for pat in ("_sysconfigdata*.py", "build-details.json", "*.pc"):
    for f in runtime.rglob(pat):
        if f.is_file():
            txt = f.read_text(encoding="utf-8", errors="surrogateescape")
            if prefix in txt:
                f.write_text(txt.replace(prefix, "/install"), encoding="utf-8", errors="surrogateescape")
SCRUB
RUNPY="$RUNTIME/bin/python3"
SITE="$(ls -d "$RUNTIME"/lib/python*/site-packages | head -1)"
if [ -z "$SITE" ]; then
  echo "error: the embedded runtime has no site-packages directory" >&2
  exit 1
fi
if [ "$CROSS" = 0 ]; then
  echo "   runtime python: $("$RUNPY" -c 'import sys;print(sys.version.split()[0])')"
else
  echo "   runtime python: $(basename "$STDPY_ROOT")  (cross-build)"
fi

# 3) install desktop science + auth stack
echo "-- [3/10] installing desktop package stack --"
rm -f "$RUNTIME"/lib/python*/EXTERNALLY-MANAGED 2>/dev/null || true
MANIFEST_NAME="desktop_packages.txt"
[ "${BUNDLE_PROFILE:-slim}" = "full" ] && MANIFEST_NAME="desktop_packages_full.txt"
MANIFEST="$REPO_ROOT/scripts/desktop/$MANIFEST_NAME"
if [ ! -f "$MANIFEST" ]; then
  echo "error: missing package manifest $MANIFEST" >&2
  exit 1
fi
PKGS=$(awk -v arch="$ARCH" 'NF && $1 !~ /^#/ {
  keep = 1
  for (i = 3; i <= NF; i++) if ($i == "skip_arch=" arch) keep = 0
  if (keep) print $1
}' "$MANIFEST")
echo "   bundling $(printf '%s\n' "$PKGS" | grep -c .) packages from $(basename "$MANIFEST")"
if [ "$CROSS" = 0 ]; then
  "$RUNPY" -m pip install --upgrade --no-warn-script-location pip >/dev/null
  # shellcheck disable=SC2086
  "$RUNPY" -m pip install --no-warn-script-location $PKGS
  python3 "$REPO_ROOT/scripts/relocate_bundle_scripts.py" "$RUNTIME"
else
  case "$ARCH" in
    x86_64)  PIP_PLAT=manylinux_2_28_x86_64  ;;
    aarch64) PIP_PLAT=manylinux_2_28_aarch64 ;;
  esac
  # shellcheck disable=SC2086
  uv pip install --python-platform "$UV_TRIPLE" --python-version "$PYSERIES" \
    --target "$SITE" $PKGS >/dev/null || \
  "$RUNPY" -m pip install --no-deps --only-binary=:all: --platform "$PIP_PLAT" \
    --python-version "$PYSERIES" --target "$SITE" $PKGS
fi
find "$SITE" \( -type d -name tests -o -type d -name test \) -prune -exec rm -rf {} + 2>/dev/null || true
find "$RUNTIME" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

# 4) copy full source tree
echo "-- [4/10] copying OpenSciDesk source tree --"
EXTRA_RSYNC_EXCLUDES=()
if [ "${BUNDLE_PROFILE:-slim}" != "full" ]; then
  EXTRA_RSYNC_EXCLUDES+=(--exclude '/openai4s/server/webui/vendor/ketcher')
fi
rsync -a --include '/openai4s/server/webui/dist/***' \
  "${EXTRA_RSYNC_EXCLUDES[@]}" \
  --exclude '.git' --exclude '.venv' --exclude '.build' --exclude 'dist' \
  --exclude '__pycache__' --exclude '*.pyc' --exclude '.pytest_cache' \
  --exclude '*.egg-info' --exclude '.env' --exclude '.env.*' --exclude '!.env.example' \
  --exclude '*.db' --exclude '.DS_Store' --exclude 'tests' --exclude 'readme-gifs-hd' \
  --exclude '.claude' --exclude 'AGENTS.md' \
  --exclude 'docs/progress' --exclude 'docs/plans' --exclude 'scripts/export_public_release.py' \
  --exclude 'desktop-rs/target' \
  "$REPO_ROOT/openscidesk" "$REPO_ROOT/openai4s" \
  "$REPO_ROOT/openai4s_compute_provider" "$REPO_ROOT/openai4s_worker_runtime" \
  "$REPO_ROOT/envs" "$REPO_ROOT/skills" \
  "$REPO_ROOT/scripts" "$REPO_ROOT/docs" \
  "$SRC/"
cp "$REPO_ROOT/README.md" "$REPO_ROOT/README_zh.md" "$REPO_ROOT/LICENSE" \
   "$REPO_ROOT/NOTICE" "$REPO_ROOT/deploy/.env.example" "$REPO_ROOT/pyproject.toml" "$SRC/" 2>/dev/null || true
cp "$REPO_ROOT/LICENSE" "$APPDIR/LICENSE"
printf '%s\n' "$VERSION" > "$APPDIR/VERSION"

# 4b) pip site config
echo "-- [4b/10] writing pip site config --"
cat > "$RUNTIME/pip.conf" <<'PIPCONF'
[install]
user = true
break-system-packages = true
PIPCONF

# 4c) bundled CLI
echo "-- [4c/10] writing bundled openscidesk CLI --"
cat > "$APPDIR/bin/$APP_NAME_LOWER" <<'CLI'
#!/bin/bash
set -e
SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  case "$SOURCE" in /*) ;; *) SOURCE="$DIR/$SOURCE" ;; esac
done
APPDIR="$(cd -P "$(dirname "$SOURCE")/.." && pwd)"
export PYTHONPATH="$APPDIR/src${PYTHONPATH:+:$PYTHONPATH}"
DATA_DIR="${OPENAI4S_DATA_DIR:-${OPENSCIDESK_DATA_DIR:-$HOME/.openscidesk}}"
export OPENAI4S_DATA_DIR="$DATA_DIR"
export OPENSCIDESK_SLIM_RUNTIME="${OPENSCIDESK_SLIM_RUNTIME:-1}"
export PYTHONUSERBASE="${PYTHONUSERBASE:-$DATA_DIR/pysite}"
export PATH="$APPDIR/runtime/bin:$PATH"
exec "$APPDIR/runtime/bin/python3" -P -m openscidesk "$@"
CLI
chmod +x "$APPDIR/bin/$APP_NAME_LOWER"

# 5) launcher (unified Rust shell for native Linux builds; shell fallback for cross-builds)
echo "-- [5/10] building OpenSciDesk launcher --"
RUST_DESKTOP_DIR="$REPO_ROOT/scripts/desktop/desktop-rs"
export PATH="${HOME:+$HOME/.cargo/bin:}$PATH"
if [ "$CROSS" = 0 ] && [ -f "$RUST_DESKTOP_DIR/Cargo.toml" ] && command -v cargo >/dev/null 2>&1; then
  CARGO_TARGET="$BUILD/cargo-target"
  mkdir -p "$CARGO_TARGET"
  RUST_REMAP="--remap-path-prefix=$HOME=/builder --remap-path-prefix=${CARGO_HOME:-$HOME/.cargo}=/cargo --remap-path-prefix=$REPO_ROOT=/src"
  OPENSCIDESK_VERSION="$VERSION" \
  RUSTFLAGS="$RUST_REMAP${RUSTFLAGS:+ $RUSTFLAGS}" \
  cargo build --release \
    --manifest-path "$RUST_DESKTOP_DIR/Cargo.toml" \
    --target-dir "$CARGO_TARGET"
  cp "$CARGO_TARGET/release/$APP_NAME" "$APPDIR/$APP_NAME"
  chmod +x "$APPDIR/$APP_NAME"
else
  cat > "$APPDIR/$APP_NAME" <<'LAUNCHER'
#!/bin/bash
set -e
SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  case "$SOURCE" in /*) ;; *) SOURCE="$DIR/$SOURCE" ;; esac
done
APPDIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
PY="$APPDIR/runtime/bin/python3"
SRC="$APPDIR/src"

export PYTHONPATH="$SRC${PYTHONPATH:+:$PYTHONPATH}"
DATA_DIR="${OPENAI4S_DATA_DIR:-${OPENSCIDESK_DATA_DIR:-$HOME/.openscidesk}}"
export OPENAI4S_DATA_DIR="$DATA_DIR"
export OPENSCIDESK_SLIM_RUNTIME="${OPENSCIDESK_SLIM_RUNTIME:-1}"
export OPENAI4S_HOST="${OPENAI4S_HOST:-127.0.0.1}"
export OPENAI4S_PORT="${OPENAI4S_PORT:-8760}"
export MPLBACKEND="Agg"
export PATH="$APPDIR/runtime/bin:/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin${PATH:+:$PATH}"
export PYTHONUSERBASE="$DATA_DIR/pysite"

mkdir -p "$DATA_DIR/logs"
cd "$DATA_DIR"

URL="http://$OPENAI4S_HOST:$OPENAI4S_PORT/"

open_url() {
  local target="${1:-$URL}"
  for opener in xdg-open gio open sensible-browser x-www-browser www-browser; do
    if command -v "$opener" >/dev/null 2>&1; then
      "$opener" "$target" >/dev/null 2>&1 &
      return 0
    fi
  done
  echo "OpenSciDesk is serving at $URL (run 'openscidesk url' for a sign-in link)" >&2
  return 0
}

if "$PY" - "$OPENAI4S_HOST" "$OPENAI4S_PORT" <<'PROBE'
import socket, sys
s = socket.socket()
s.settimeout(0.4)
sys.exit(0 if s.connect_ex((sys.argv[1], int(sys.argv[2]))) == 0 else 1)
PROBE
then
  SIGN_IN_URL=""
  if "$PY" -P -m openscidesk status >/dev/null 2>&1; then
    SIGN_IN_URL="$("$PY" -P -m openscidesk url 2>/dev/null | tail -n 1)" || SIGN_IN_URL=""
    case "$SIGN_IN_URL" in
      http://*|https://*) ;;
      *) SIGN_IN_URL="" ;;
    esac
  fi
  open_url "${SIGN_IN_URL:-$URL}"
  exit 0
fi

(
  sleep 2
  SIGN_IN_URL="$("$PY" -P -m openscidesk url 2>/dev/null | tail -n 1)" || SIGN_IN_URL=""
  open_url "${SIGN_IN_URL:-$URL}"
) >/dev/null 2>&1 &

exec "$PY" -u -P -m openscidesk serve --no-browser >>"$DATA_DIR/logs/app.out" 2>&1
LAUNCHER
  chmod +x "$APPDIR/$APP_NAME"
fi

# 6) desktop entry + install/uninstall
echo "-- [6/10] writing desktop entry, install.sh and uninstall.sh --"
mkdir -p "$APPDIR/share/applications"
cat > "$APPDIR/share/applications/$APP_NAME_LOWER.desktop.in" <<DESKTOP
[Desktop Entry]
Type=Application
Name=$APP_NAME
GenericName=Scientific research workbench
Comment=Local Code-as-Action scientific research workbench
Exec=@APPDIR@/$APP_NAME
Icon=@ICON@
Terminal=false
Categories=Science;Development;IDE;
Keywords=science;research;agent;python;r;notebook;llm;
StartupNotify=true
DESKTOP

cat > "$APPDIR/install.sh" <<'INSTALL'
#!/bin/bash
set -euo pipefail
APPDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${XDG_BIN_HOME:-$HOME/.local/bin}"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}"

mkdir -p "$BIN_DIR" "$DATA_DIR/applications"
ln -sf "$APPDIR/bin/openscidesk" "$BIN_DIR/openscidesk"

ICON=""
for size in 512 256 128 64 48 32 16; do
  src="$APPDIR/share/icons/hicolor/${size}x${size}/apps/openscidesk.png"
  [ -f "$src" ] || continue
  dest="$DATA_DIR/icons/hicolor/${size}x${size}/apps"
  mkdir -p "$dest"
  cp -f "$src" "$dest/openscidesk.png"
  ICON="openscidesk"
done
if [ -z "$ICON" ]; then
  ICON="$APPDIR/share/icons/hicolor/512x512/apps/openscidesk.png"
fi

"$APPDIR/runtime/bin/python3" -I - "$APPDIR" "$ICON" \
  "$DATA_DIR/applications/openscidesk.desktop" <<'DESKTOP_ENTRY'
import sys
from pathlib import Path

app, icon, destination = sys.argv[1:]


def desktop_string(value):
    return (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


argument = "".join(
    "\\" + char if char in '\\"`$' else char
    for char in str(Path(app) / "OpenSciDesk")
)
replacements = {
    "Exec=@APPDIR@/OpenSciDesk": "Exec="
    + desktop_string('"' + argument.replace("%", "%%") + '"'),
    "Icon=@ICON@": "Icon=" + desktop_string(icon),
}
template = Path(app) / "share/applications/openscidesk.desktop.in"
lines = template.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
drifted = [key for key in replacements if lines.count(key) != 1]
if drifted:
    sys.exit("install.sh: template drifted")
rendered = "\n".join(replacements.get(line, line) for line in lines)
Path(destination).write_text(
    rendered + "\n", encoding="utf-8", errors="surrogateescape"
)
DESKTOP_ENTRY
chmod 644 "$DATA_DIR/applications/openscidesk.desktop"

command -v update-desktop-database >/dev/null 2>&1 && \
  update-desktop-database "$DATA_DIR/applications" >/dev/null 2>&1 || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && \
  gtk-update-icon-cache -qtf "$DATA_DIR/icons/hicolor" >/dev/null 2>&1 || true

echo "Installed CLI: $BIN_DIR/openscidesk"
echo "Run the app  : $APPDIR/OpenSciDesk"
INSTALL
chmod +x "$APPDIR/install.sh"

cat > "$APPDIR/uninstall.sh" <<'UNINSTALL'
#!/bin/bash
set -euo pipefail
BIN_DIR="${XDG_BIN_HOME:-$HOME/.local/bin}"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}"
rm -f "$BIN_DIR/openscidesk"
rm -f "$DATA_DIR/applications/openscidesk.desktop"
for size in 512 256 128 64 48 32 16; do
  rm -f "$DATA_DIR/icons/hicolor/${size}x${size}/apps/openscidesk.png"
done
command -v update-desktop-database >/dev/null 2>&1 && \
  update-desktop-database "$DATA_DIR/applications" >/dev/null 2>&1 || true
echo "Removed OpenSciDesk desktop integration. Data in ~/.openscidesk was preserved."
UNINSTALL
chmod +x "$APPDIR/uninstall.sh"

# 7) icons
echo "-- [7/10] slicing icon ladder --"
ICON_SRC="$REPO_ROOT/assets/app-icon-1024.png"
if [ ! -f "$ICON_SRC" ]; then
  echo "error: missing $ICON_SRC" >&2
  exit 1
fi
uv run --quiet --no-project --with pillow python - \
  "$ICON_SRC" "$APPDIR/share/icons/hicolor" "$APP_NAME_LOWER" <<'ICONS'
import sys
from pathlib import Path
from PIL import Image

source, root, name = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
image = Image.open(source).convert("RGBA")
for size in (16, 32, 48, 64, 128, 256, 512):
    target = root / f"{size}x{size}" / "apps"
    target.mkdir(parents=True, exist_ok=True)
    image.resize((size, size), Image.LANCZOS).save(target / f"{name}.png")
print(f"   icons: {len(list(root.rglob('*.png')))} sizes under {root.name}/")
ICONS

# 8) precompile unchecked-hash bytecode
echo "-- [8/10] precompiling bytecode --"
COMPILER="$RUNPY"
if [ "$CROSS" = 1 ]; then
  uv python install "$PYSERIES" >/dev/null 2>&1 || true
  COMPILER="$(uv python find "$PYSERIES" 2>/dev/null || true)"
  if [ -z "$COMPILER" ] || [ ! -x "$COMPILER" ]; then
    echo "error: cross-build needs a host CPython $PYSERIES" >&2
    exit 1
  fi
fi
"$COMPILER" -m compileall -q -f --invalidation-mode unchecked-hash \
  -s "$APPDIR" -p "OpenSciDesk" \
  "$RUNTIME/lib" "$SRC" >/dev/null 2>&1 || true
echo "   compiled: $(find "$APPDIR" -name '*.pyc' | wc -l | tr -d ' ') .pyc files"

# 9) first-launch note + in-build smoke
echo "-- [9/10] writing note & running in-build smoke --"
cat > "$APPDIR/READ ME — first launch.txt" <<NOTE
OpenSciDesk $VERSION — Linux ($ARCH, ${BUNDLE_PROFILE:-slim})
=====================================

1. Run directly out of this folder:
     ./OpenSciDesk
2. Optional desktop entry:
     ./install.sh
3. Data directory: ~/.openscidesk  (logs: ~/.openscidesk/logs/app.out)
4. Sign in with ChatGPT inside Settings -> Models (no CLI needed).
5. Install optional local science packages or configure SSH remote servers inside
   Settings -> Compute & Servers.
NOTE

if [ "$CROSS" = 0 ]; then
  if "$APPDIR/bin/$APP_NAME_LOWER" --help 2>&1 | grep -q serve; then
    echo "   smoke: bundled CLI runs (\`openscidesk --help\` lists 'serve')"
  else
    echo "error: bundled CLI failed" >&2
    exit 1
  fi
fi

# 10) tar it up
echo "-- [10/10] building tarball --"
rm -f "$TARBALL" "$TARBALL.sha256"
TAR_FLAGS=(--owner=0 --group=0)
if ! tar --version 2>/dev/null | head -1 | grep -qi 'gnu tar'; then
  TAR_FLAGS=(--uid 0 --gid 0 --numeric-owner --no-mac-metadata)
fi
COPYFILE_DISABLE=1 tar -C "$STAGE" "${TAR_FLAGS[@]}" -czf "$TARBALL" "$(basename "$APPDIR")"
( cd "$DIST" && sha256_of "$(basename "$TARBALL")" > "$(basename "$TARBALL").sha256" )

echo
echo "== DONE =="
echo "  dir  : $(du -sh "$APPDIR" | cut -f1)   $APPDIR"
echo "  tar  : $(du -h "$TARBALL" | cut -f1)   $TARBALL"
echo "  sha  : $(cut -d' ' -f1 "$TARBALL.sha256")"
