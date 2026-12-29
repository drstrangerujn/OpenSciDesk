#!/usr/bin/env bash
# OpenSciDesk · build a self-contained macOS .app + .dmg desktop application.
#
# Packages a native Rust (tao + wry/WKWebView) macOS shell (`OpenSciDesk.app`),
# an embedded relocatable CPython 3.13 + science + PyJWT/cryptography stack,
# and the complete OpenSciDesk + OpenAI4S source tree.
#
#   bash scripts/desktop/build_macos_app.sh
set -euo pipefail

APP_NAME="OpenSciDesk"
APP_NAME_LOWER="openscidesk"
PYSERIES="3.13"
BUNDLE_ID="com.openscidesk.app"

REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}"
BUILD="${BUILD:-$REPO_ROOT/.build/desktop-dmg}"
DIST="${DIST:-$REPO_ROOT/dist}"

VERSION="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$REPO_ROOT/openscidesk/__init__.py" | head -1)"
if [ -z "$VERSION" ]; then
  echo "error: could not read __version__ from openscidesk/__init__.py" >&2
  exit 1
fi

ARCH="${ARCH:-$(uname -m)}"
case "$ARCH" in
  arm64|aarch64) ARCH="arm64";  PYARCH="aarch64" ;;
  x86_64|amd64)  ARCH="x86_64"; PYARCH="x86_64"  ;;
  *) echo "error: unsupported arch: $ARCH" >&2; exit 1 ;;
esac
if [ "$ARCH" != "$(uname -m | sed 's/^aarch64$/arm64/')" ]; then
  echo "error: cannot cross-build $ARCH on $(uname -m)" >&2
  exit 1
fi

STAGE="$BUILD/stage"
APP="$STAGE/$APP_NAME.app"
CONTENTS="$APP/Contents"
RES="$CONTENTS/Resources"
RUNTIME="$RES/runtime"
SRC="$RES/src"
DMG="$DIST/$APP_NAME-$VERSION-macos-$ARCH.dmg"

echo "== OpenSciDesk macOS Desktop App packaging =="
echo "  repo    : $REPO_ROOT"
echo "  version : $VERSION"
echo "  arch    : $ARCH"
echo "  build   : $BUILD"
echo "  dmg out : $DMG"

# 0) locate a relocatable standalone CPython (python-build-standalone via uv)
echo "-- [0/10] locating standalone CPython $PYSERIES ($ARCH) --"
uv python install "$PYSERIES" >/dev/null 2>&1 || true
UV_PY_DIR="$(uv python dir 2>/dev/null || echo "$HOME/.local/share/uv/python")"
STDPY_BIN="$(ls -d "$UV_PY_DIR"/cpython-"$PYSERIES"*-macos-"$PYARCH"-none/bin/python3 2>/dev/null | sort -V | tail -1 || true)"
if [ -z "${STDPY_BIN:-}" ] || [ ! -x "$STDPY_BIN" ]; then
  echo "error: could not find a uv-managed standalone CPython $PYSERIES for $PYARCH" >&2
  exit 1
fi
STDPY_ROOT="$(cd "$(dirname "$STDPY_BIN")/.." && pwd)"
echo "   using: $STDPY_ROOT"

# 1) clean & skeleton
echo "-- [1/10] cleaning & creating bundle skeleton --"
rm -rf "$BUILD"
mkdir -p "$RUNTIME" "$SRC" "$CONTENTS/MacOS" "$DIST"

# 2) copy the embedded Python runtime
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
for dylib in "$RUNTIME"/lib/libpython*.dylib; do
  [ -f "$dylib" ] && [ ! -L "$dylib" ] && install_name_tool -id "@rpath/$(basename "$dylib")" "$dylib"
done
RUNPY="$RUNTIME/bin/python3"
echo "   runtime python: $("$RUNPY" -c 'import sys;print(sys.version.split()[0])')"

# 3) pre-bake science stack + PyJWT/cryptography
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
"$RUNPY" -m pip install --upgrade --no-warn-script-location pip >/dev/null
# shellcheck disable=SC2086
"$RUNPY" -m pip install --no-warn-script-location $PKGS
python3 "$REPO_ROOT/scripts/relocate_bundle_scripts.py" "$RUNTIME"
find "$RUNTIME"/lib/python*/site-packages \
  \( -type d -name tests -o -type d -name test \) -prune -exec rm -rf {} + 2>/dev/null || true
find "$RUNTIME" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

# 4) copy full source tree (openscidesk + openai4s + assets/skills)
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

# 4b) pip site config redirecting cell installs into ~/.openscidesk/pysite
echo "-- [4b/10] writing pip site config --"
cat > "$RUNTIME/pip.conf" <<'PIPCONF'
[install]
user = true
break-system-packages = true
PIPCONF

# 4c) bundled CLI
echo "-- [4c/10] writing bundled openscidesk CLI --"
cat > "$RUNTIME/bin/$APP_NAME_LOWER" <<'CLI'
#!/bin/bash
set -e
SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  case "$SOURCE" in /*) ;; *) SOURCE="$DIR/$SOURCE" ;; esac
done
BIN="$(cd -P "$(dirname "$SOURCE")" && pwd)"
RES="$(cd -P "$BIN/../.." && pwd)"
export PYTHONPATH="$RES/src${PYTHONPATH:+:$PYTHONPATH}"
DATA_DIR="${OPENAI4S_DATA_DIR:-${OPENSCIDESK_DATA_DIR:-$HOME/.openscidesk}}"
export OPENAI4S_DATA_DIR="$DATA_DIR"
export OPENSCIDESK_SLIM_RUNTIME="${OPENSCIDESK_SLIM_RUNTIME:-1}"
export PYTHONUSERBASE="${PYTHONUSERBASE:-$DATA_DIR/pysite}"
export PATH="$BIN:$PATH"
exec "$BIN/python3" -P -m openscidesk "$@"
CLI
chmod +x "$RUNTIME/bin/$APP_NAME_LOWER"

# 5) compile unified Rust macOS desktop shell
echo "-- [5/10] compiling Rust macOS desktop app shell --"
RUST_DESKTOP_DIR="$REPO_ROOT/scripts/desktop/desktop-rs"
if [ ! -f "$RUST_DESKTOP_DIR/Cargo.toml" ]; then
  echo "error: missing $RUST_DESKTOP_DIR/Cargo.toml" >&2
  exit 1
fi
export PATH="${HOME:+$HOME/.cargo/bin:}$PATH"
if ! command -v cargo >/dev/null 2>&1; then
  echo "error: cargo is required to build OpenSciDesk.app" >&2
  exit 1
fi
CARGO_TARGET="$BUILD/cargo-target"
mkdir -p "$CARGO_TARGET"
RUST_REMAP="--remap-path-prefix=$HOME=/builder --remap-path-prefix=${CARGO_HOME:-$HOME/.cargo}=/cargo --remap-path-prefix=$REPO_ROOT=/src"
OPENSCIDESK_VERSION="$VERSION" \
RUSTFLAGS="$RUST_REMAP${RUSTFLAGS:+ $RUSTFLAGS}" \
cargo build --release \
  --manifest-path "$RUST_DESKTOP_DIR/Cargo.toml" \
  --target-dir "$CARGO_TARGET"
cp "$CARGO_TARGET/release/$APP_NAME" "$CONTENTS/MacOS/$APP_NAME"
strip -x "$CONTENTS/MacOS/$APP_NAME" 2>/dev/null || true
chmod +x "$CONTENTS/MacOS/$APP_NAME"

# 6) Info.plist + PkgInfo
echo "-- [6/10] writing Info.plist --"
cat > "$CONTENTS/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>$APP_NAME</string>
  <key>CFBundleDisplayName</key><string>$APP_NAME</string>
  <key>CFBundleExecutable</key><string>$APP_NAME</string>
  <key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
  <key>CFBundleVersion</key><string>$VERSION</string>
  <key>CFBundleShortVersionString</key><string>$VERSION</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleIconFile</key><string>app.icns</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>LSApplicationCategoryType</key><string>public.app-category.education</string>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key><true/>
  </dict>
</dict>
</plist>
PLIST
printf 'APPL????' > "$CONTENTS/PkgInfo"

# 7) app icon
echo "-- [7/10] building app icon --"
ICON_SRC="$REPO_ROOT/assets/app-icon-1024.png"
if [ ! -f "$ICON_SRC" ]; then
  echo "error: missing $ICON_SRC" >&2
  exit 1
fi
ICONSET="$BUILD/$APP_NAME.iconset"
mkdir -p "$ICONSET"
for s in 16 32 128 256 512; do
  sips -z $s $s "$ICON_SRC" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  d=$((s * 2))
  sips -z $d $d "$ICON_SRC" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$RES/app.icns"
sips -z 64 64 "$ICON_SRC" --out "$RES/OpenSciDesk.png" >/dev/null

# 8) precompile unchecked-hash bytecode before signing
echo "-- [8/10] precompiling bytecode --"
"$RUNPY" -m compileall -q -f --invalidation-mode unchecked-hash \
  -s "$APP" -p "OpenSciDesk.app" \
  "$RUNTIME/lib" "$SRC" >/dev/null 2>&1 || true
echo "   compiled: $(find "$APP" -name '*.pyc' | wc -l | tr -d ' ') .pyc files"

# 9) codesign
SIGNING_IDENTITY="${OPENSCIDESK_MACOS_SIGNING_IDENTITY:-}"
if [ -n "$SIGNING_IDENTITY" ]; then
  echo "-- [9/10] codesigning with Developer ID --"
  python3 "$REPO_ROOT/scripts/sign_macos_bundle.py" --sign "$SIGNING_IDENTITY" "$APP"
  SIGNING_KIND="Developer ID signed"
else
  echo "-- [9/10] ad-hoc codesigning --"
  codesign --force --deep --sign - --timestamp=none "$APP" 2>&1 | tail -2 || true
  codesign --verify --deep "$APP"
  SIGNING_KIND="ad-hoc signed"
fi

# 10) build DMG
echo "-- [10/10] building DMG --"
ln -s /Applications "$STAGE/Applications"
ARCH_NOTE="Apple Silicon (arm64) only."
[ "$ARCH" = "x86_64" ] && ARCH_NOTE="Intel (x86_64) only."
cat > "$STAGE/READ ME — 首次打开说明.txt" <<NOTE
OpenSciDesk ${VERSION} — macOS 桌面应用使用说明
==============================================

1. 安装：将 OpenSciDesk.app 拖入右侧 Applications（应用程序）文件夹即可。

2. 首次打开（当前签名方式：${SIGNING_KIND}）：
   若系统提示“无法验证开发者”或拦截未公证的本地应用：
     • macOS 15+：双击后关闭弹窗 → 打开「系统设置 → 隐私与安全性」→ 点「仍要打开」。
     • macOS 12–14：右键（或按住 Control 点击）OpenSciDesk.app →「打开」。
     • 或在终端执行一次：
         xattr -dr com.apple.quarantine /Applications/OpenSciDesk.app

3. 登录模型（仅需 ChatGPT 账号即可使用）：
   打开应用后，点右上角「设置 → 模型与账号」→ 点击「使用 ChatGPT 账号登录」，
   在弹出的系统浏览器中完成登录授权，应用会自动同步模型并切换为省额度审阅模式。
   全部数据保存在 ~/.openscidesk（日志：~/.openscidesk/logs/app.out）。

4. 命令行与可选扩展包 / 远程服务器：
   可在应用「设置 → 计算与服务器」一键安装本机科研包（统计、单细胞、机器学习、药物化学）或图形化添加 SSH 远程服务器运行大任务。
   如需在终端使用 openscidesk 命令：
     sudo ln -sf /Applications/OpenSciDesk.app/Contents/Resources/runtime/bin/openscidesk \\
       /usr/local/bin/openscidesk
   如需 R 内核，安装 micromamba / conda 后执行：openscidesk setup

5. ${ARCH_NOTE} 内置独立 Python 3.13 与 ChatGPT 授权组件，默认精简轻量（可选重型科研包按需一键安装）。
NOTE

rm -f "$DMG" "$DMG.sha256"
hdiutil create -volname "$APP_NAME $VERSION" -srcfolder "$STAGE" \
  -ov -format UDZO "$DMG" >/dev/null
( cd "$DIST" && shasum -a 256 "$(basename "$DMG")" > "$(basename "$DMG").sha256" )

echo
echo "== DONE =="
echo "  app  : $(du -sh "$APP" | cut -f1)   $APP"
echo "  dmg  : $(du -h "$DMG" | cut -f1)   $DMG"
echo "  sha  : $(cut -d' ' -f1 "$DMG.sha256")"
