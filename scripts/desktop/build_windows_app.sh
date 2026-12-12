#!/usr/bin/env bash
# OpenSciDesk · build the Windows desktop launcher package (.zip).
#
# Packages OpenSciDesk.cmd + ASCII-only PowerShell 5.1 launcher (openscidesk.ps1)
# + OpenSciDesk.ico + LF-only wsl/bootstrap.sh + verified Linux payload (.tar.gz).
#
#   bash scripts/desktop/build_windows_app.sh
#   ARCH=aarch64 bash scripts/desktop/build_windows_app.sh
set -euo pipefail

APP_NAME="OpenSciDesk"
REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}"
BUILD="${BUILD:-$REPO_ROOT/.build/desktop-windows}"
DIST="${DIST:-$REPO_ROOT/dist}"
SOURCES="$REPO_ROOT/scripts/desktop/windows"

VERSION="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$REPO_ROOT/openscidesk/__init__.py" | head -1)"
if [ -z "$VERSION" ]; then
  echo "error: could not read __version__ from openscidesk/__init__.py" >&2
  exit 1
fi

ARCH="${ARCH:-x86_64}"
case "$ARCH" in
  x86_64|amd64)  ARCH="x86_64";  WINARCH="x86_64" ;;
  aarch64|arm64) ARCH="aarch64"; WINARCH="arm64"  ;;
  *) echo "error: unsupported arch: $ARCH" >&2; exit 1 ;;
esac

STAGE="$BUILD/stage"
PKGNAME="$APP_NAME-$VERSION-windows-$WINARCH"
PKG="$STAGE/$PKGNAME"
ZIP="$DIST/$PKGNAME.zip"

echo "== OpenSciDesk Windows packaging =="
echo "  repo    : $REPO_ROOT"
echo "  version : $VERSION"
echo "  payload : linux-$ARCH"
echo "  zip out : $ZIP"

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1"
  else shasum -a 256 "$1"
  fi
}

to_crlf() {
  awk '{ sub(/\r$/, ""); printf "%s\r\n", $0 }' "$1" > "$2"
}

to_lf() {
  awk '{ sub(/\r$/, ""); printf "%s\n", $0 }' "$1" > "$2"
}

# 0) Linux payload
echo "-- [0/5] resolving Linux payload --"
PAYLOAD="${PAYLOAD:-$DIST/$APP_NAME-$VERSION-linux-$ARCH.tar.gz}"
if [ ! -f "$PAYLOAD" ]; then
  echo "   no payload at $PAYLOAD — building it"
  ARCH="$ARCH" bash "$REPO_ROOT/scripts/desktop/build_linux_bundle.sh"
fi
PAYLOAD_NAME="$(basename "$PAYLOAD")"
if [ "$PAYLOAD_NAME" != "$APP_NAME-$VERSION-linux-$ARCH.tar.gz" ]; then
  echo "error: payload $PAYLOAD_NAME does not match $APP_NAME-$VERSION-linux-$ARCH.tar.gz" >&2
  exit 1
fi

# 1) clean & skeleton
echo "-- [1/5] staging package layout --"
rm -rf "$BUILD"
mkdir -p "$PKG/wsl" "$PKG/payload" "$DIST"

# 2) launcher + icon
echo "-- [2/5] staging launcher, icon, and WSL bootstrap --"
for name in OpenSciDesk.cmd openscidesk.ps1; do
  if [ ! -f "$SOURCES/$name" ]; then
    echo "error: missing $SOURCES/$name" >&2
    exit 1
  fi
  to_crlf "$SOURCES/$name" "$PKG/$name"
done
python3 - "$PKG/openscidesk.ps1" <<'ASCII_CHECK'
import sys
from pathlib import Path
raw = Path(sys.argv[1]).read_bytes()
bad = [b for b in raw if b > 0x7F]
if bad:
    raise SystemExit(f"error: non-ASCII byte 0x{bad[0]:02x} in openscidesk.ps1")
ASCII_CHECK

to_lf "$SOURCES/bootstrap.sh" "$PKG/wsl/bootstrap.sh"
chmod +x "$PKG/wsl/bootstrap.sh"

ICON_SRC="$REPO_ROOT/assets/app-icon-1024.png"
if ! uv run --quiet --no-project --with pillow python3 "$SOURCES/make_ico.py" "$ICON_SRC" "$PKG/OpenSciDesk.ico" 2>/dev/null; then
  python3 "$SOURCES/make_ico.py" "$ICON_SRC" "$PKG/OpenSciDesk.ico"
fi

printf '%s\r\n' "$VERSION" > "$PKG/VERSION"
cp "$REPO_ROOT/LICENSE" "$PKG/LICENSE"

# 3) payload + verified checksum
echo "-- [3/5] staging payload and sha256 --"
cp "$PAYLOAD" "$PKG/payload/$PAYLOAD_NAME"
( cd "$PKG/payload" && sha256_of "$PAYLOAD_NAME" > "$PAYLOAD_NAME.sha256" )

# 4) bilingual readme
echo "-- [4/5] writing READ ME FIRST.txt --"
NOTE_SRC="$BUILD/READ_ME_FIRST.txt"
cat > "$NOTE_SRC" <<NOTE
OpenSciDesk $VERSION - Windows Desktop App (WSL2)
=================================================

1. Double-click OpenSciDesk.cmd.

   - First launch automatically checks WSL2 + bubblewrap, installs the bundled
     offline Python 3.13 scientific stack inside WSL2 (~1 GB unpacked, zero
     download), creates a Desktop shortcut with the OpenSciDesk icon, and opens
     OpenSciDesk in a standalone desktop app window (Microsoft Edge App Mode).
   - All your sessions, artifacts, and settings live in:
       \\\\wsl\$\\<distro>\\home\\<you>\\.openscidesk
   - Sign in with ChatGPT inside Settings -> Models (no CLI needed).

2. If WSL2 is not installed yet:
   Open PowerShell as Administrator and run:
     wsl --install -d Ubuntu-24.04
   Reboot, create your Ubuntu username/password, then double-click OpenSciDesk.cmd.

3. Command line shortcuts:
   OpenSciDesk.cmd status
   OpenSciDesk.cmd url
   OpenSciDesk.cmd stop
   OpenSciDesk.cmd doctor
   OpenSciDesk.cmd setup      (installs optional R kernel)
NOTE
to_crlf "$NOTE_SRC" "$PKG/READ ME FIRST.txt"
rm -f "$NOTE_SRC"

# 5) zip it cleanly (deflate-9 for launcher/docs, stored for gzipped tarball)
echo "-- [5/5] building Windows zip --"
rm -f "$ZIP" "$ZIP.sha256"
if command -v zip >/dev/null 2>&1; then
  ( cd "$STAGE" && COPYFILE_DISABLE=1 zip -q -r -X -9 "$ZIP" "$PKGNAME" -x "$PKGNAME/payload/*" )
  ( cd "$STAGE" && COPYFILE_DISABLE=1 zip -q -r -X -0 "$ZIP" "$PKGNAME/payload" )
else
  python3 - "$STAGE" "$PKGNAME" "$ZIP" <<'PYZIP'
import os
import sys
import zipfile
from pathlib import Path

stage, pkgname, zip_path = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
root = stage / pkgname

with zipfile.ZipFile(zip_path, "w") as zf:
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(stage).as_posix()
        is_payload = rel.startswith(f"{pkgname}/payload/")
        info = zipfile.ZipInfo(rel)
        mode = path.stat().st_mode & 0o777
        info.external_attr = (mode << 16)
        data = path.read_bytes()
        if is_payload:
            zf.writestr(info, data, compress_type=zipfile.ZIP_STORED)
        else:
            zf.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
PYZIP
fi

( cd "$DIST" && sha256_of "$(basename "$ZIP")" > "$(basename "$ZIP").sha256" )

echo
echo "== DONE =="
echo "  dir  : $(du -sh "$PKG" | cut -f1)   $PKG"
echo "  zip  : $(du -h "$ZIP" | cut -f1)   $ZIP"
echo "  sha  : $(cut -d' ' -f1 "$ZIP.sha256")"
