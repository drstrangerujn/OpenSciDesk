#!/bin/sh
# OpenSciDesk - the WSL2 half of the Windows desktop app launcher.
# MUST stay LF-only.
set -eu

ACTION="${1:-}"
if [ -z "$ACTION" ]; then
  echo "usage: bootstrap.sh <preflight|install|prepare-launch|fast-url|probe-local|serve|cli> ..." >&2
  exit 2
fi
shift

DATA_DIR="${OPENAI4S_DATA_DIR:-${OPENSCIDESK_DATA_DIR:-$HOME/.openscidesk}}"
APP_ROOT="$DATA_DIR/app"
NETWORK_DIR="$DATA_DIR/network"
MIN_BWRAP_VERSION="0.8.0"

version_at_least() {
  awk -v have="$1" -v need="$2" 'BEGIN {
    split(have, h, "."); split(need, n, ".")
    for (i = 1; i <= 3; i++) {
      hv = h[i] + 0; nv = n[i] + 0
      if (hv > nv) exit 0
      if (hv < nv) exit 1
    }
    exit 0
  }'
}

run_preflight() {
  if ! grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; then
    echo "this Windows package must run inside WSL2" >&2
    exit 1
  fi

  if [ "$(id -u)" = 0 ]; then
    echo "OpenSciDesk must run as your ordinary WSL user, not root" >&2
    exit 1
  fi

  for tool in awk grep tar flock; do
    if ! command -v "$tool" >/dev/null 2>&1; then
      echo "required WSL tool is missing: $tool" >&2
      echo "use Ubuntu 24.04 or newer (wsl --install -d Ubuntu-24.04)" >&2
      exit 1
    fi
  done

  if ! command -v bwrap >/dev/null 2>&1; then
    echo "bubblewrap $MIN_BWRAP_VERSION or newer is required for isolated cells" >&2
    echo "inside Ubuntu 24.04, run: sudo apt update && sudo apt install -y bubblewrap" >&2
    exit 10
  fi
  BWRAP_VERSION="$(bwrap --version 2>/dev/null | awk '{print $NF}')"
  if [ -z "$BWRAP_VERSION" ] || ! version_at_least "$BWRAP_VERSION" "$MIN_BWRAP_VERSION"; then
    echo "bubblewrap $BWRAP_VERSION is too old; $MIN_BWRAP_VERSION or newer is required" >&2
    echo "install Ubuntu 24.04: wsl --install -d Ubuntu-24.04" >&2
    exit 1
  fi

  if ! bwrap --die-with-parent --new-session \
      --unshare-ipc --unshare-uts --unshare-net --unshare-pid \
      --ro-bind / / --dev /dev --proc /proc -- /bin/true >/dev/null 2>&1; then
    echo "bubblewrap $BWRAP_VERSION is installed but cannot create the WSL2 sandbox" >&2
    echo "confirm this distribution is WSL2 with: wsl -l -v" >&2
    exit 1
  fi
  echo "preflight-ok WSL2 bubblewrap-$BWRAP_VERSION"
}

MANAGED_MARK="managed-by-openscidesk-windows-launcher"

configure_network() {
  APP="$1"
  FRESH_INSTALL="${2:-0}"
  PYPI_INDEX="${OPENAI4S_PYPI_INDEX_URL:-}"
  CONDA_MIRROR="${OPENAI4S_CONDA_MIRROR:-}"
  PIP_CONF="$APP/runtime/pip.conf"

  PYPI_MODE="unchanged"
  if [ "$PYPI_INDEX" = "off" ]; then
    PYPI_MODE="official"
    PYPI_INDEX=""
  elif [ -n "$PYPI_INDEX" ]; then
    PYPI_MODE="mirror"
  fi

  if [ "$PYPI_MODE" = "mirror" ]; then
    case "$PYPI_INDEX" in
      http://*|https://*) ;;
      *) echo "invalid PyPI mirror URL: $PYPI_INDEX" >&2; exit 1 ;;
    esac
  fi

  if [ "$PYPI_MODE" != "unchanged" ] || [ "$FRESH_INSTALL" = "1" ]; then
    if [ -f "$PIP_CONF" ] && ! grep -q "$MANAGED_MARK" "$PIP_CONF" 2>/dev/null \
        && [ "$FRESH_INSTALL" != "1" ]; then
      echo "note: $PIP_CONF is user-managed; leaving it unchanged" >&2
    else
      {
        printf '%s\n' \
          "# $MANAGED_MARK -- rewritten on every launch." \
          '# Set OPENSCIDESK_WSL_PYPI_INDEX in Windows to change the mirror, or off.'
        if [ "$PYPI_MODE" = "mirror" ]; then
          printf '%s\n' '[global]' "index-url = $PYPI_INDEX" ''
        fi
        printf '%s\n' \
          '[install]' \
          'user = true' \
          'break-system-packages = true'
      } > "$PIP_CONF"
    fi
  fi

  if [ "$CONDA_MIRROR" = "off" ]; then
    CONDARC_FILE="$NETWORK_DIR/condarc"
    if [ -f "$CONDARC_FILE" ] && grep -q "$MANAGED_MARK" "$CONDARC_FILE" 2>/dev/null; then
      rm -f -- "$CONDARC_FILE"
    fi
  elif [ -n "$CONDA_MIRROR" ]; then
    case "$CONDA_MIRROR" in
      http://*|https://*) ;;
      *) echo "invalid Conda mirror URL: $CONDA_MIRROR" >&2; exit 1 ;;
    esac
    mkdir -p "$NETWORK_DIR"
    CONDARC_FILE="$NETWORK_DIR/condarc"
    if [ -f "$CONDARC_FILE" ] && ! grep -q "$MANAGED_MARK" "$CONDARC_FILE" 2>/dev/null; then
      echo "note: $CONDARC_FILE is user-managed; leaving it unchanged" >&2
    else
      printf '%s\n' \
        "# $MANAGED_MARK -- rewritten on every launch." \
        '# Set OPENSCIDESK_WSL_CONDA_MIRROR in Windows to change the mirror, or off.' \
        'channels:' \
        '  - conda-forge' \
        '  - defaults' \
        "channel_alias: $CONDA_MIRROR/cloud" \
        'default_channels:' \
        "  - $CONDA_MIRROR/pkgs/main" \
        "  - $CONDA_MIRROR/pkgs/r" \
        "  - $CONDA_MIRROR/pkgs/msys2" \
        'show_channel_urls: true' > "$CONDARC_FILE"
    fi
  fi
}

is_fake_ip_address() {
  case "$1" in
    198.18.*|198.19.*) return 0 ;;
    *) return 1 ;;
  esac
}

configure_fake_ip_dns() {
  MODE="${OPENAI4S_FAKE_IP_DNS_MODE:-auto}"
  case "$MODE" in
    on|1|true|yes)
      OPENAI4S_ALLOW_FAKE_IP_DNS=1
      ;;
    off|0|false|no)
      OPENAI4S_ALLOW_FAKE_IP_DNS=0
      ;;
    auto|'')
      RESOLV_CONF="${OPENAI4S_WSL_RESOLV_CONF:-/etc/resolv.conf}"
      RESOLVER=""
      PROBE=""
      if [ -r "$RESOLV_CONF" ]; then
        RESOLVER="$(awk '/^[[:space:]]*nameserver[[:space:]]+/ {print $2; exit}' "$RESOLV_CONF")"
      fi
      if is_fake_ip_address "$RESOLVER" && command -v getent >/dev/null 2>&1; then
        if command -v timeout >/dev/null 2>&1; then
          PROBE="$(timeout 2 getent ahostsv4 api.openalex.org 2>/dev/null | awk 'NR == 1 {print $1; exit}')"
        else
          PROBE="$(getent ahostsv4 api.openalex.org 2>/dev/null | awk 'NR == 1 {print $1; exit}')"
        fi
      fi
      if is_fake_ip_address "$RESOLVER" && is_fake_ip_address "$PROBE"; then
        OPENAI4S_ALLOW_FAKE_IP_DNS=1
        echo "detected trusted WSL Fake-IP DNS; enabling restricted public-domain compatibility" >&2
      else
        OPENAI4S_ALLOW_FAKE_IP_DNS=0
      fi
      ;;
    *)
      echo "invalid OPENAI4S_FAKE_IP_DNS_MODE: $MODE" >&2
      exit 2
      ;;
  esac
  export OPENAI4S_ALLOW_FAKE_IP_DNS
}

install_cli_link() {
  APP="$1"
  BIN_DIR="${XDG_BIN_HOME:-$HOME/.local/bin}"
  CLI_LINK="$BIN_DIR/openscidesk"
  mkdir -p "$BIN_DIR"
  if [ -e "$CLI_LINK" ] && [ ! -L "$CLI_LINK" ]; then
    return
  fi
  ln -sfn "$APP/bin/openscidesk" "$CLI_LINK"
}

if [ -f "$NETWORK_DIR/condarc" ]; then
  CONDARC="$NETWORK_DIR/condarc"
  export CONDARC
fi

digest_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | cut -d' ' -f1
  else
    echo "NO-DIGEST-TOOL"
  fi
}

NOT_INSTALLED=11

resolve_app() {
  REQUESTED="$1"
  if [ -L "$APP_ROOT/current" ]; then
    CURRENT="$(readlink "$APP_ROOT/current")"
    case "$CURRENT" in
      */*|''|*[!a-zA-Z0-9._-]*) echo "invalid installed application pointer" >&2; exit 1 ;;
    esac
    case "$REQUESTED:$CURRENT" in
      current:*|"$REQUESTED:$REQUESTED-"*) printf '%s\n' "$APP_ROOT/$CURRENT"; return ;;
    esac
  fi
  if [ "$REQUESTED" != current ]; then
    for CANDIDATE in "$APP_ROOT/$REQUESTED" "$APP_ROOT/$REQUESTED-"*; do
      if [ -x "$CANDIDATE/bin/openscidesk" ]; then
        printf '%s\n' "$CANDIDATE"
        return
      fi
    done
    echo "OpenSciDesk is not installed in $DATA_DIR" >&2
    exit "$NOT_INSTALLED"
  fi
  for CANDIDATE in "$APP_ROOT"/OpenSciDesk-*; do
    if [ -x "$CANDIDATE/bin/openscidesk" ]; then
      printf '%s\n' "$CANDIDATE"
      return
    fi
  done
  echo "OpenSciDesk is not installed in $DATA_DIR" >&2
  exit "$NOT_INSTALLED"
}

select_install() {
  SELECTED="$1"
  POINTER="$APP_ROOT/.current-$$"
  ln -sf "${SELECTED##*/}" "$POINTER"
  mv -Tf "$POINTER" "$APP_ROOT/current" 2>/dev/null || {
    rm -f "$APP_ROOT/current"
    mv "$POINTER" "$APP_ROOT/current"
  }
  install_cli_link "$SELECTED"
}

running_pid() {
  PIDFILE="$DATA_DIR/openai4s.pid"
  [ -r "$PIDFILE" ] || return 0
  CAND_PID="$(cat "$PIDFILE" 2>/dev/null || true)"
  case "$CAND_PID" in ''|*[!0-9]*) return 0 ;; esac
  if [ -r "/proc/$CAND_PID/cmdline" ]; then
    CMDLINE="$(tr '\0' ' ' < "/proc/$CAND_PID/cmdline" 2>/dev/null || true)"
    case "$CMDLINE" in
      *python*|*openscidesk*|*openai4s*) printf '%s\n' "$CAND_PID" ;;
    esac
  fi
}

running_app() {
  RUNNING_PID="$(running_pid)"
  [ -n "$RUNNING_PID" ] || return 0
  readlink "/proc/$RUNNING_PID/exe" 2>/dev/null || true
}

run_install() {
  TARBALL="$1"
  EXPECTED="$2"
  DIRNAME="$3"
  case "$DIRNAME" in
    OpenSciDesk-*) ;;
    *) echo "invalid bundle directory name" >&2; exit 1 ;;
  esac
  case "$DIRNAME" in */*|*[!a-zA-Z0-9._-]*) echo "invalid bundle directory name" >&2; exit 1 ;; esac
  case "$EXPECTED" in ''|*[!a-f0-9]*) echo "invalid payload digest" >&2; exit 1 ;; esac
  [ "${#EXPECTED}" -eq 64 ] || { echo "invalid payload digest" >&2; exit 1; }
  mkdir -p "$APP_ROOT"
  exec 9> "$APP_ROOT/.install.lock"
  flock -w 120 9 || { echo "another installation is still in progress; retry shortly" >&2; exit 1; }
  APP="$APP_ROOT/$DIRNAME-$EXPECTED"
  MARKER="$APP/.installed"

  if [ -f "$MARKER" ] && [ "$(cat "$MARKER")" = "$EXPECTED" ] && [ -x "$APP/bin/openscidesk" ]; then
    configure_network "$APP" 0
    select_install "$APP"
    prune_installs "$APP"
    exec 9>&-
    echo "already-installed $APP"
    return 0
  fi

  if [ ! -f "$TARBALL" ]; then
    echo "the payload is not readable from inside WSL: $TARBALL" >&2
    exit 1
  fi

  ACTUAL="$(digest_of "$TARBALL")"
  if [ "$ACTUAL" = "NO-DIGEST-TOOL" ]; then
    echo "no sha256sum/shasum in this distro; cannot verify the payload" >&2
    exit 1
  fi
  if [ "$ACTUAL" != "$EXPECTED" ]; then
    echo "payload checksum mismatch: expected $EXPECTED, got $ACTUAL" >&2
    exit 1
  fi

  STAGING="$(mktemp -d "$APP_ROOT/.staging-XXXXXXXX")"
  cleanup_install() {
    case "$STAGING" in "$APP_ROOT"/.staging-*) rm -rf -- "$STAGING" ;; esac
  }
  trap cleanup_install EXIT
  trap 'exit 1' HUP INT TERM
  tar -xzf "$TARBALL" --no-same-owner -C "$STAGING"
  STAGED_APP="$STAGING/$DIRNAME"
  if [ ! -x "$STAGED_APP/bin/openscidesk" ]; then
    echo "the payload did not unpack into $STAGED_APP" >&2
    exit 1
  fi
  INSTALL_APP="$APP"
  configure_network "$STAGED_APP" 1
  APP="$INSTALL_APP"
  printf '%s\n' "$EXPECTED" > "$STAGED_APP/.installed"
  if [ -e "$APP" ]; then
    case "$(running_app)" in
      "$APP"/*)
        echo "a running OpenSciDesk is using $APP; run OpenSciDesk.cmd stop first" >&2
        exit 1
        ;;
    esac
    rm -rf -- "$APP"
  fi
  mv "$STAGED_APP" "$APP"
  cleanup_install
  STAGING=""
  trap - EXIT HUP INT TERM
  select_install "$APP"
  prune_installs "$APP"
  exec 9>&-
  echo "installed $APP"
}

is_truthy_sh() {
  case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on) return 0 ;;
    *) return 1 ;;
  esac
}

prune_installs() {
  KEEP="$1"
  IN_USE="$(running_app)"
  for CANDIDATE in "$APP_ROOT"/OpenSciDesk-*; do
    [ -d "$CANDIDATE" ] || continue
    [ "$CANDIDATE" != "$KEEP" ] || continue
    case "$IN_USE" in "$CANDIDATE"/*) continue ;; esac
    rm -rf -- "$CANDIDATE"
  done
}

case "$ACTION" in
prepare)
  if [ "$(id -u)" != 0 ] || ! command -v apt-get >/dev/null 2>&1; then
    echo "automatic preparation requires a Debian/Ubuntu WSL distribution and root" >&2
    exit 1
  fi
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y bubblewrap openssh-client
  ;;

preflight)
  if [ -n "${1:-}" ] && [ "$(uname -m)" != "$1" ]; then
    echo "this package is for $1, but the WSL distribution uses $(uname -m)" >&2
    exit 1
  fi
  run_preflight
  ;;

install)
  TARBALL="${1:?install needs the payload path}"
  EXPECTED="${2:?install needs the expected sha256}"
  DIRNAME="${3:?install needs the bundle directory name}"
  run_install "$TARBALL" "$EXPECTED" "$DIRNAME"
  ;;

prepare-launch)
  ARCH="${1:-}"
  TARBALL="${2:?prepare-launch needs the payload path}"
  EXPECTED="${3:?prepare-launch needs the expected sha256}"
  DIRNAME="${4:?prepare-launch needs the bundle directory name}"
  if [ -n "$ARCH" ] && [ "$(uname -m)" != "$ARCH" ]; then
    echo "this package is for $ARCH, but the WSL distribution uses $(uname -m)" >&2
    exit 1
  fi
  run_preflight
  run_install "$TARBALL" "$EXPECTED" "$DIRNAME"
  PID="$(running_pid)"
  if [ -n "$PID" ]; then
    echo "running-pid=$PID"
  else
    echo "running-pid=none"
  fi
  ;;

fast-url)
  DIRNAME="${1:?fast-url needs the bundle directory name}"
  HOST="${2:-127.0.0.1}"
  PORT="${3:-8760}"
  USE_FAST=1
  if is_truthy_sh "${OPENAI4S_TEAM_MODE:-}"; then
    USE_FAST=0
  fi
  if [ "$USE_FAST" = "1" ] && [ -r "$DATA_DIR/daemon.json" ]; then
    if grep -Eq '"team_mode"[[:space:]]*:[[:space:]]*true' "$DATA_DIR/daemon.json" 2>/dev/null; then
      USE_FAST=0
    fi
  fi
  case "$PORT" in
    ''|*[!0-9]*) USE_FAST=0 ;;
    *) [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || USE_FAST=0 ;;
  esac
  if [ "$USE_FAST" = "1" ] && [ -r "$DATA_DIR/access-token" ]; then
    TOKEN="$(tr -d '\r\n' < "$DATA_DIR/access-token" 2>/dev/null || true)"
    case "$TOKEN" in
      ''|*[!A-Za-z0-9._~-]*) ;;
      *)
        case "$HOST" in
          ''|0.0.0.0) URL_HOST="127.0.0.1" ;;
          ::|'[::]') URL_HOST="[::1]" ;;
          \[*\]) URL_HOST="$HOST" ;;
          *:*) URL_HOST="[$HOST]" ;;
          *) URL_HOST="$HOST" ;;
        esac
        printf 'http://%s:%s/?token=%s\n' "$URL_HOST" "$PORT" "$TOKEN"
        exit 0
        ;;
    esac
  fi
  APP="$(resolve_app "$DIRNAME")"
  if [ ! -x "$APP/bin/openscidesk" ]; then
    echo "not installed: $APP" >&2
    exit 1
  fi
  export OPENAI4S_DATA_DIR="$DATA_DIR"
  export OPENSCIDESK_DATA_DIR="$DATA_DIR"
  exec "$APP/bin/openscidesk" url
  ;;

probe-local)
  PORT="${1:?probe-local needs a port}"
  case "$PORT" in
    ''|*[!0-9]*) exit 2 ;;
  esac
  [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || exit 2
  HEX_PORT="$(printf '%04X' "$PORT")"
  FILES=""
  for F in /proc/net/tcp /proc/net/tcp6; do
    [ -r "$F" ] && FILES="$FILES $F"
  done
  [ -n "$FILES" ] || exit 1
  # shellcheck disable=SC2086
  awk -v target=":$HEX_PORT" '
    FNR > 1 && toupper($4) == "0A" {
      n = length($2)
      if (n >= length(target) && toupper(substr($2, n - length(target) + 1)) == target) {
        found = 1
        exit 0
      }
    }
    END { exit(found ? 0 : 1) }
  ' $FILES
  ;;

serve)
  DIRNAME="${1:?serve needs the bundle directory name}"
  HOST="${2:-127.0.0.1}"
  PORT="${3:-8760}"
  mkdir -p "$DATA_DIR/logs"
  exec >>"$DATA_DIR/logs/app.out" 2>&1
  APP="$(resolve_app "$DIRNAME")"
  if [ ! -x "$APP/bin/openscidesk" ]; then
    echo "not installed: $APP" >&2
    exit 1
  fi
  configure_fake_ip_dns

  OPENAI4S_DATA_DIR="$DATA_DIR"
  OPENSCIDESK_DATA_DIR="$DATA_DIR"
  OPENAI4S_HOST="$HOST"
  OPENAI4S_PORT="$PORT"
  OPENAI4S_KERNEL_SANDBOX="${OPENAI4S_KERNEL_SANDBOX:-enforce}"
  OPENAI4S_NO_OPEN=1
  export OPENAI4S_DATA_DIR OPENSCIDESK_DATA_DIR OPENAI4S_HOST OPENAI4S_PORT OPENAI4S_KERNEL_SANDBOX OPENAI4S_NO_OPEN
  OPENAI4S_BUNDLE_ID="$(cat "$APP/.installed")"
  export OPENAI4S_BUNDLE_ID

  exec "$APP/bin/openscidesk" serve \
    --host "$HOST" --port "$PORT" --no-browser
  ;;

cli)
  DIRNAME="${1:?cli needs the bundle directory name}"
  shift
  APP="$(resolve_app "$DIRNAME")"
  if [ ! -x "$APP/bin/openscidesk" ]; then
    echo "not installed: $APP" >&2
    exit 1
  fi
  case "${1:-}" in
    status|url|stop|--help|-h|help) ;;
    *) configure_fake_ip_dns ;;
  esac
  export OPENAI4S_DATA_DIR="$DATA_DIR"
  export OPENSCIDESK_DATA_DIR="$DATA_DIR"
  exec "$APP/bin/openscidesk" "$@"
  ;;

*)
  echo "unknown action: $ACTION" >&2
  exit 2
  ;;
esac
