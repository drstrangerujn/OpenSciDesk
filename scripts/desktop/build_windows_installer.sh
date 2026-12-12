#!/usr/bin/env bash
# OpenSciDesk · build the Windows NSIS setup installer (.exe) wrapping:
#   - native Rust + WebView2 GUI shell (OpenSciDesk.exe)
#   - offline Ubuntu 24.04 + bubblewrap WSL2 rootfs (openscidesk-wsl-rootfs-x86_64.tar.gz)
#   - verified OpenSciDesk Linux payload (OpenSciDesk-<version>-linux-x86_64.tar.gz)
#
# Usage:
#   PAYLOAD=/abs/path/to/OpenSciDesk-0.4.0-linux-x86_64.tar.gz \
#   PREBUILT_WIN_EXE=/abs/path/to/OpenSciDesk.exe \
#     bash scripts/desktop/build_windows_installer.sh
set -euo pipefail

APP_NAME="OpenSciDesk"
REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}"
BUILD="${BUILD:-$REPO_ROOT/.build/desktop-windows-installer}"
DIST="${DIST:-$REPO_ROOT/dist}"
WIN_APP_SRC="$REPO_ROOT/scripts/desktop/windows-app"
RUST_DESKTOP_SRC="$REPO_ROOT/scripts/desktop/desktop-rs"
WIN_LEGACY_SRC="$REPO_ROOT/scripts/desktop/windows"

PYTHON_BIN="$(command -v python3 || command -v python || true)"
if [ -z "$PYTHON_BIN" ]; then
  echo "error: python3/python is required" >&2
  exit 1
fi

native_path() {
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -m "$1"
  else
    printf '%s\n' "$1"
  fi
}

makensis_path() {
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -w "$1"
  else
    printf '%s\n' "$1"
  fi
}

VERSION="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$REPO_ROOT/openscidesk/__init__.py" | head -1)"
if [ -z "$VERSION" ]; then
  echo "error: could not read __version__ from openscidesk/__init__.py" >&2
  exit 1
fi
VERSION_NUMERIC="$("$PYTHON_BIN" -c '
import sys
parts = [p for p in sys.argv[1].split(".") if p.isdigit()]
while len(parts) < 4: parts.append("0")
print(".".join(parts[:4]))
' "$VERSION")"

ARCH="${ARCH:-x86_64}"
case "$ARCH" in
  x86_64|amd64) ARCH="x86_64"; WINARCH="x86_64"; RID="win-x64" ;;
  *) echo "error: unsupported arch for Windows installer: $ARCH" >&2; exit 1 ;;
esac

OUT_EXE="$DIST/$APP_NAME-$VERSION-windows-$WINARCH-setup.exe"
STAGE="$BUILD/stage"
PUBLISH_DIR="$BUILD/publish"
CARGO_TARGET="$BUILD/cargo-target"
ICO_PATH="$BUILD/OpenSciDesk.ico"

echo "== OpenSciDesk Windows NSIS Installer Packaging =="
echo "  repo    : $REPO_ROOT"
echo "  version : $VERSION ($VERSION_NUMERIC)"
echo "  build   : $BUILD"
echo "  out exe : $OUT_EXE"

sha256_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$(dirname "$1")" && sha256sum "$(basename "$1")" > "$(basename "$1").sha256")
  else
    (cd "$(dirname "$1")" && shasum -a 256 "$(basename "$1")" > "$(basename "$1").sha256")
  fi
}

to_crlf() {
  awk '{ sub(/\r$/, ""); printf "%s\r\n", $0 }' "$1" > "$2"
}

to_lf() {
  awk '{ sub(/\r$/, ""); printf "%s\n", $0 }' "$1" > "$2"
}

mkdir -p "$BUILD" "$DIST"

# 1) Generate multi-res Windows icon
echo "-- [1/6] generating OpenSciDesk.ico --"
if [ -x "$REPO_ROOT/.venv/bin/python" ]; then
  "$REPO_ROOT/.venv/bin/python" "$WIN_LEGACY_SRC/make_ico.py" "$REPO_ROOT/assets/app-icon-1024.png" "$ICO_PATH"
elif uv run --quiet --no-project --with pillow "$PYTHON_BIN" "$WIN_LEGACY_SRC/make_ico.py" "$REPO_ROOT/assets/app-icon-1024.png" "$ICO_PATH" 2>/dev/null; then
  :
else
  "$PYTHON_BIN" "$WIN_LEGACY_SRC/make_ico.py" "$(native_path "$REPO_ROOT/assets/app-icon-1024.png")" "$(native_path "$ICO_PATH")"
fi

# 2) Build or verify OpenSciDesk.exe (native Rust + WebView2 desktop shell)
echo "-- [2/6] resolving OpenSciDesk.exe ($RID) --"
rm -rf "$PUBLISH_DIR"
mkdir -p "$PUBLISH_DIR" "$CARGO_TARGET"

if [ -n "${PREBUILT_WIN_EXE:-}" ]; then
  if [ ! -f "$PREBUILT_WIN_EXE" ]; then
    echo "error: PREBUILT_WIN_EXE does not exist: $PREBUILT_WIN_EXE" >&2
    exit 1
  fi
  echo "   using prebuilt Windows shell: $PREBUILT_WIN_EXE"
  if [ -f "$PREBUILT_WIN_EXE.sha256" ]; then
    expected_sha="$(awk '{print $1}' "$PREBUILT_WIN_EXE.sha256" | head -n 1)"
    if command -v sha256sum >/dev/null 2>&1; then
      actual_sha="$(sha256sum "$PREBUILT_WIN_EXE" | awk '{print $1}')"
    else
      actual_sha="$(shasum -a 256 "$PREBUILT_WIN_EXE" | awk '{print $1}')"
    fi
    if [ -n "$expected_sha" ] && [ "$expected_sha" != "$actual_sha" ]; then
      echo "error: sha256 mismatch for $PREBUILT_WIN_EXE ($actual_sha != $expected_sha)" >&2
      exit 1
    fi
  fi
  cp "$PREBUILT_WIN_EXE" "$PUBLISH_DIR/OpenSciDesk.exe"
else
  HOST_UNAME="$(uname -s || true)"
  case "$HOST_UNAME" in
    MINGW*|MSYS*|CYGWIN*|Windows_NT)
      export PATH="${HOME:+$HOME/.cargo/bin:}$PATH"
      if ! command -v cargo >/dev/null 2>&1; then
        echo "error: cargo toolchain is required to compile OpenSciDesk.exe on Windows" >&2
        exit 1
      fi
      export OPENSCIDESK_ICON_PATH="$(native_path "$ICO_PATH")"
      export OPENSCIDESK_VERSION="$VERSION"
      CARGO_HOME_EFF="${CARGO_HOME:-${USERPROFILE:+$USERPROFILE/.cargo}}"
      [ -z "$CARGO_HOME_EFF" ] && [ -n "${HOME:-}" ] && CARGO_HOME_EFF="$HOME/.cargo"
      REMAP_FLAGS="--remap-path-prefix=$(native_path "$REPO_ROOT")=/src"
      if [ -n "${HOME:-}" ]; then
        REMAP_FLAGS="$REMAP_FLAGS --remap-path-prefix=$(native_path "$HOME")=/builder"
      fi
      if [ -n "${USERPROFILE:-}" ] && [ "${USERPROFILE:-}" != "${HOME:-}" ]; then
        REMAP_FLAGS="$REMAP_FLAGS --remap-path-prefix=$(native_path "$USERPROFILE")=/builder"
      fi
      if [ -n "$CARGO_HOME_EFF" ]; then
        REMAP_FLAGS="$REMAP_FLAGS --remap-path-prefix=$(native_path "$CARGO_HOME_EFF")=/cargo"
      fi
      if command -v cygpath >/dev/null 2>&1; then
        REMAP_FLAGS="$REMAP_FLAGS --remap-path-prefix=$(cygpath -w "$REPO_ROOT")=/src"
        [ -n "${HOME:-}" ] && REMAP_FLAGS="$REMAP_FLAGS --remap-path-prefix=$(cygpath -w "$HOME")=/builder"
        [ -n "${USERPROFILE:-}" ] && [ "${USERPROFILE:-}" != "${HOME:-}" ] && REMAP_FLAGS="$REMAP_FLAGS --remap-path-prefix=$(cygpath -w "$USERPROFILE")=/builder"
        [ -n "$CARGO_HOME_EFF" ] && REMAP_FLAGS="$REMAP_FLAGS --remap-path-prefix=$(cygpath -w "$CARGO_HOME_EFF")=/cargo"
      fi
      export RUSTFLAGS="$REMAP_FLAGS${RUSTFLAGS:+ $RUSTFLAGS}"
      MSYS_NO_PATHCONV=1 cargo build --release \
        --manifest-path "$(native_path "$RUST_DESKTOP_SRC/Cargo.toml")" \
        --target x86_64-pc-windows-msvc \
        --target-dir "$(native_path "$CARGO_TARGET")"
      BUILT_EXE="$CARGO_TARGET/x86_64-pc-windows-msvc/release/OpenSciDesk.exe"
      if [ ! -f "$BUILT_EXE" ]; then
        BUILT_EXE="$CARGO_TARGET/release/OpenSciDesk.exe"
      fi
      cp "$BUILT_EXE" "$PUBLISH_DIR/OpenSciDesk.exe"
      ;;
    *)
      echo "error: cross-compiling OpenSciDesk.exe on $HOST_UNAME is unsupported without PREBUILT_WIN_EXE=/abs/path/to/OpenSciDesk.exe" >&2
      exit 1
      ;;
  esac
fi

test -f "$PUBLISH_DIR/OpenSciDesk.exe"
sha256_file "$PUBLISH_DIR/OpenSciDesk.exe"

# 3) Resolve Linux payload + minimal WSL2 rootfs
echo "-- [3/6] resolving WSL2 rootfs and Linux payload --"
ROOTFS="$BUILD/openscidesk-wsl-rootfs-$ARCH.tar.gz"
PAYLOAD="${PAYLOAD:-$DIST/$APP_NAME-$VERSION-linux-$ARCH.tar.gz}"

if [ "${STUB_PAYLOAD:-0}" = "1" ]; then
  STUB_TMP="$BUILD/.stub-tmp"
  rm -rf "$STUB_TMP"
  mkdir -p "$STUB_TMP/rootfs/etc" "$STUB_TMP/rootfs/usr/bin"
  printf '[user]\ndefault=openscidesk\n' > "$STUB_TMP/rootfs/etc/wsl.conf"
  printf '#!/bin/sh\necho bwrap 0.9.0\n' > "$STUB_TMP/rootfs/usr/bin/bwrap"
  tar -czf "$ROOTFS" -C "$STUB_TMP/rootfs" .
  sha256_file "$ROOTFS"

  PAYLOAD="$BUILD/$APP_NAME-$VERSION-linux-$ARCH.tar.gz"
  PKG_ROOT="$STUB_TMP/$APP_NAME-$VERSION-linux-$ARCH"
  mkdir -p "$PKG_ROOT/bin" "$PKG_ROOT/src/openscidesk"
  printf '#!/bin/sh\necho OpenSciDesk %s\n' "$VERSION" > "$PKG_ROOT/bin/openscidesk"
  printf '__version__ = "%s"\n' "$VERSION" > "$PKG_ROOT/src/openscidesk/__init__.py"
  tar -czf "$PAYLOAD" -C "$STUB_TMP" "$APP_NAME-$VERSION-linux-$ARCH"
  rm -rf "$STUB_TMP"
else
  if [ ! -f "$PAYLOAD" ]; then
    echo "   no Linux payload at $PAYLOAD — building it"
    ARCH="$ARCH" bash "$REPO_ROOT/scripts/desktop/build_linux_bundle.sh"
  fi
  if [ ! -f "$ROOTFS" ]; then
    echo "   no WSL2 rootfs at $ROOTFS — building it"
    OUT_DIR="$BUILD" PAYLOAD="$PAYLOAD" ARCH="$ARCH" bash "$REPO_ROOT/scripts/desktop/build_wsl_rootfs.sh"
  fi
fi

# 4) Stage clean NSIS input tree
echo "-- [4/6] staging installer tree --"
rm -rf "$STAGE"
mkdir -p "$STAGE/wsl" "$STAGE/payload"
cp "$PUBLISH_DIR/OpenSciDesk.exe" "$STAGE/OpenSciDesk.exe"
cp "$ICO_PATH" "$STAGE/OpenSciDesk.ico"
printf '%s\r\n' "$VERSION" > "$STAGE/VERSION"
to_crlf "$REPO_ROOT/LICENSE" "$STAGE/LICENSE.txt"
to_lf "$WIN_LEGACY_SRC/bootstrap.sh" "$STAGE/wsl/bootstrap.sh"

cp "$ROOTFS" "$STAGE/wsl/openscidesk-wsl-rootfs-$ARCH.tar.gz"
sha256_file "$STAGE/wsl/openscidesk-wsl-rootfs-$ARCH.tar.gz"

PAYLOAD_BASENAME="$APP_NAME-$VERSION-linux-$ARCH.tar.gz"
cp "$PAYLOAD" "$STAGE/payload/$PAYLOAD_BASENAME"
sha256_file "$STAGE/payload/$PAYLOAD_BASENAME"

# Ensure UTF-8 BOM on OpenSciDesk.nsi copy for makensis Unicode parsing
NSI_STAGE="$BUILD/OpenSciDesk.nsi"
"$PYTHON_BIN" -c '
import sys
from pathlib import Path
src, dst = Path(sys.argv[1]).read_bytes(), Path(sys.argv[2])
if not src.startswith(b"\xef\xbb\xbf"):
    src = b"\xef\xbb\xbf" + src
dst.write_bytes(src)
' "$(native_path "$WIN_APP_SRC/OpenSciDesk.nsi")" "$(native_path "$NSI_STAGE")"

# 5) Compile NSIS installer
echo "-- [5/6] compiling NSIS installer with makensis --"
rm -f "$OUT_EXE" "$OUT_EXE.sha256"
MSYS_NO_PATHCONV=1 makensis -V2 \
  -DAPP_DIR="$(makensis_path "$STAGE")" \
  -DVERSION="$VERSION" \
  -DVERSION_NUMERIC="$VERSION_NUMERIC" \
  -DOUTPUT_FILE="$(makensis_path "$OUT_EXE")" \
  "$(makensis_path "$NSI_STAGE")"

test -f "$OUT_EXE"

# 6) Generate SHA-256
echo "-- [6/6] computing SHA-256 digest --"
sha256_file "$OUT_EXE"

echo ""
echo "== DONE =="
ls -lh "$OUT_EXE" "$OUT_EXE.sha256"
cat "$OUT_EXE.sha256"
