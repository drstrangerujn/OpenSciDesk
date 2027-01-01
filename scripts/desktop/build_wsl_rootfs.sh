#!/usr/bin/env bash
# OpenSciDesk · build a minimal Ubuntu 24.04 + bubblewrap WSL2 rootfs tarball.
#
# Usage:
#   PAYLOAD=/path/to/OpenSciDesk-0.3.0-linux-x86_64.tar.gz \
#     bash scripts/desktop/build_wsl_rootfs.sh
set -euo pipefail

REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}"
ARCH="${ARCH:-x86_64}"
case "$ARCH" in
  x86_64|amd64)
    ARCH="x86_64"
    DOCKER_PLATFORM="linux/amd64"
    ;;
  aarch64|arm64)
    ARCH="aarch64"
    DOCKER_PLATFORM="linux/arm64"
    ;;
  *)
    echo "error: unsupported arch: $ARCH" >&2
    exit 1
    ;;
esac

OUT_DIR="${OUT_DIR:-$REPO_ROOT/.build/desktop-windows-installer}"
OUT_TAR="$OUT_DIR/openscidesk-wsl-rootfs-$ARCH.tar.gz"
IMAGE_TAG="openscidesk-wsl-rootfs:$ARCH"
PAYLOAD="${PAYLOAD:-}"

mkdir -p "$OUT_DIR"
TMP_CTX="$(mktemp -d)"
CID=""
RAW_TAR=""

cleanup() {
  if [ -n "$CID" ]; then
    docker rm -f "$CID" >/dev/null 2>&1 || true
  fi
  if [ -n "$RAW_TAR" ] && [ -f "$RAW_TAR" ]; then
    rm -f "$RAW_TAR"
  fi
  rm -rf "$TMP_CTX"
}
trap cleanup EXIT

cat > "$TMP_CTX/Dockerfile" <<'DOCKERFILE'
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    bubblewrap \
    openssh-client \
    ca-certificates \
    curl \
    iproute2 \
    procps \
    gawk \
    tar \
    gzip \
    util-linux \
    coreutils \
    bash \
    findutils \
    sed \
    grep \
    locales \
    libgomp1 \
    libxrender1 \
    libxext6 \
    libexpat1 \
    libgl1 \
    libglib2.0-0 \
    fonts-dejavu-core \
  && locale-gen en_US.UTF-8 \
  && printf 'LANG=en_US.UTF-8\nLC_ALL=en_US.UTF-8\n' > /etc/default/locale \
  && if existing_user="$(id -un 1000 2>/dev/null)"; then userdel -r "$existing_user" 2>/dev/null || userdel "$existing_user"; fi \
  && if existing_group="$(getent group 1000 | cut -d: -f1)"; then [ -n "$existing_group" ] && groupdel "$existing_group" 2>/dev/null || true; fi \
  && groupadd -g 1000 openscidesk \
  && useradd -m -u 1000 -g 1000 -s /bin/bash openscidesk \
  && printf '[user]\ndefault=openscidesk\n\n[interop]\nenabled=true\nappendWindowsPath=true\n' > /etc/wsl.conf \
  && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/* /var/cache/apt/archives/*.deb
DOCKERFILE

echo "== Building minimal Ubuntu 24.04 WSL2 rootfs ($ARCH) =="
docker build --platform "$DOCKER_PLATFORM" -t "$IMAGE_TAG" "$TMP_CTX"

if [ -n "$PAYLOAD" ]; then
  if [ ! -f "$PAYLOAD" ]; then
    echo "error: PAYLOAD not found: $PAYLOAD" >&2
    exit 1
  fi
  echo "-- Verifying OpenSciDesk Linux payload inside rootfs image --"
  docker run --rm --platform "$DOCKER_PLATFORM" \
    -v "$PAYLOAD:/tmp/payload.tar.gz:ro" \
    "$IMAGE_TAG" sh -c '
      set -eu
      test "$(id -u openscidesk)" = "1000"
      grep -q "default=openscidesk" /etc/wsl.conf
      BWRAP_VER="$(bwrap --version | awk "{print \$NF}")"
      echo "container bwrap=$BWRAP_VER"
      ssh -V 2>&1 | head -n 1
      su -s /bin/sh openscidesk -c "
        set -eu
        mkdir -p /tmp/osd-smoke
        tar -xzf /tmp/payload.tar.gz --no-same-owner -C /tmp/osd-smoke
        APP_DIR=\"\$(echo /tmp/osd-smoke/OpenSciDesk-*)\"
        \"\$APP_DIR/bin/openscidesk\" --version
        PYTHONPATH=\"\$APP_DIR/src\" \"\$APP_DIR/runtime/bin/python3\" -P -c \"
import openscidesk, openscidesk.v1_app, openscidesk.cli, msgspec, starlette, uvicorn, websockets, truststore, jwt, cryptography, requests, httpx, openpyxl, pypdf, PIL, yaml
from jwt.algorithms import has_crypto
assert has_crypto
print(\\\"ROOTFS_IMPORTS_OK\\\", openscidesk.__version__)
\"
        rm -rf /tmp/osd-smoke
      "
    '
fi

echo "-- Exporting clean rootfs tarball --"
CID="$(docker create --platform "$DOCKER_PLATFORM" "$IMAGE_TAG" /bin/true)"
RAW_TAR="$OUT_DIR/.rootfs-$ARCH.tar"
docker export "$CID" > "$RAW_TAR"
tar --delete -f "$RAW_TAR" .dockerenv 2>/dev/null || true
gzip -6 -c "$RAW_TAR" > "$OUT_TAR.tmp"
mv -f "$OUT_TAR.tmp" "$OUT_TAR"
rm -f "$RAW_TAR"
RAW_TAR=""

if command -v sha256sum >/dev/null 2>&1; then
  (cd "$OUT_DIR" && sha256sum "$(basename "$OUT_TAR")" > "$(basename "$OUT_TAR").sha256")
else
  (cd "$OUT_DIR" && shasum -a 256 "$(basename "$OUT_TAR")" > "$(basename "$OUT_TAR").sha256")
fi

ls -lh "$OUT_TAR" "$OUT_TAR.sha256"
cat "$OUT_TAR.sha256"
echo "WSL_ROOTFS_OK"
