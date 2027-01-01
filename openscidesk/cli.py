"""OpenSciDesk v1.0 command-line interface (zero ``openai4s`` imports)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import os
import signal
import socket
import sys
import time
import webbrowser
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from openscidesk import PRODUCT_NAME, __version__
from openscidesk.runtime.egress import EgressClient, format_origin, parse_loopback_origin

_COMMANDS = (
    "serve",
    "url",
    "status",
    "stop",
    "migrate",
    "doctor",
    "chatgpt-plan",
)


def _resolve_data_dir(explicit: Path | None = None) -> Path:
    """Resolve the v1 data directory: --data-dir > OPENSCIDESK_DATA_DIR > OPENAI4S_DATA_DIR > ~/.openscidesk/v1."""
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env_dir = (
        os.environ.get("OPENSCIDESK_DATA_DIR")
        or os.environ.get("OPENAI4S_DATA_DIR")
        or ""
    ).strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".openscidesk" / "v1").resolve()


def _server_json_path(data_dir: Path) -> Path:
    direct = data_dir / "run" / "server.json"
    if direct.is_file():
        return direct
    nested = data_dir / "v1" / "run" / "server.json"
    if nested.is_file():
        return nested
    return direct


def _read_server_json(data_dir: Path) -> dict[str, Any] | None:
    path = _server_json_path(data_dir)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    pid = raw.get("pid")
    port = raw.get("port")
    if (
        isinstance(pid, bool)
        or not isinstance(pid, int)
        or pid <= 0
        or isinstance(port, bool)
        or not isinstance(port, int)
        or not (1 <= port <= 65535)
    ):
        return None
    return raw


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            data = stat_path.read_text("utf-8", errors="replace")
            rparen = data.rfind(")")
            state = data[rparen + 2 :].split()[0]
            return state not in ("Z", "X")
        except (OSError, IndexError):
            return False
    return True


def _canonical_http_origin(raw: str) -> str:
    """Validate and normalize an exact http(s) origin (no path, query, fragment, or userinfo)."""
    text = str(raw or "").strip()
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError as error:
        raise ValueError("invalid HTTP origin") from error
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    if (
        scheme not in {"http", "https"}
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or "*" in host
        or "\\" in text
        or any(ch.isspace() or ord(ch) < 0x20 for ch in text)
    ):
        raise ValueError("origin must be an exact http:// or https:// origin")
    host = host.lower()
    if ":" in host:
        authority = f"[{host}]"
    else:
        try:
            authority = host.encode("idna").decode("ascii")
        except UnicodeError as error:
            raise ValueError("invalid hostname in origin") from error
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        authority += f":{port}"
    return f"{scheme}://{authority}"


def _http_json(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any]]:
    """Send a loopback HTTP request via v1 ``EgressClient`` and decode JSON."""
    origin = parse_loopback_origin(url)
    allowed = (format_origin(origin),) if origin is not None else ()

    async def _run() -> tuple[int, bytes]:
        async with EgressClient(
            allowed_loopback_origins=allowed,
            max_redirects=0,
        ) as client:
            reply = await client.fetch(
                method,
                url,
                purpose="cli_local_daemon",
                headers=dict(headers or {}),
                max_bytes=1_048_576,
                timeout_s=timeout,
            )
            return reply.status, reply.body

    status, body = asyncio.run(_run())
    try:
        data = json.loads(body.decode("utf-8", errors="replace")) if body else {}
    except ValueError:
        data = {}
    return status, data if isinstance(data, dict) else {}


def _probe_health(host: str, port: int, *, timeout: float = 3.0) -> dict[str, Any] | None:
    url = f"http://{host}:{port}/v2/health"
    try:
        status, payload = _http_json("GET", url, timeout=timeout)
    except Exception:  # noqa: BLE001
        return None
    if status != 200 or payload.get("status") != "ok":
        return None
    return payload


def _cmd_serve(argv: list[str]) -> int:
    from openscidesk.v1_app import main as v1_main

    args = list(argv)
    if "--data-dir" not in args and not any(a.startswith("--data-dir=") for a in args):
        env_dir = (
            os.environ.get("OPENSCIDESK_DATA_DIR")
            or os.environ.get("OPENAI4S_DATA_DIR")
            or ""
        ).strip()
        if env_dir:
            args = ["--data-dir", env_dir, *args]
    return int(v1_main(args))


def _cmd_status(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="openscidesk status")
    parser.add_argument("--json", action="store_true", help="print status as JSON")
    parser.add_argument("--data-dir", type=Path, help="v1 data directory")
    parser.add_argument("--host", default="127.0.0.1", help="daemon loopback host")
    args = parser.parse_args(argv)

    data_dir = _resolve_data_dir(args.data_dir)
    info = _read_server_json(data_dir)
    if info is None or not _pid_alive(int(info["pid"])):
        payload = {
            "running": False,
            "healthy": False,
            "pid": None,
            "port": None,
            "url": None,
            "version": None,
            "boot_id": None,
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print("daemon: not running")
        return 1

    pid = int(info["pid"])
    port = int(info["port"])
    version = info.get("version")
    boot_id = info.get("boot_id")
    base_url = f"http://{args.host}:{port}"
    health = _probe_health(args.host, port)

    if health is None:
        payload = {
            "running": True,
            "healthy": False,
            "pid": pid,
            "port": port,
            "url": base_url,
            "version": version,
            "boot_id": boot_id,
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(f"daemon: pid {pid} alive but /v2/health unreachable")
        return 2

    if boot_id and health.get("boot_id") and str(health["boot_id"]) != str(boot_id):
        payload = {
            "running": False,
            "healthy": False,
            "pid": None,
            "port": None,
            "url": None,
            "version": None,
            "boot_id": None,
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print("daemon: not running")
        return 1

    eff_version = str(health.get("version") or version or __version__)
    payload = {
        "running": True,
        "healthy": True,
        "pid": pid,
        "port": port,
        "url": base_url,
        "version": eff_version,
        "boot_id": health.get("boot_id") or boot_id,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"daemon: running (pid {pid}) at {base_url}")
    return 0


def _cmd_url(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="openscidesk url")
    parser.add_argument("--data-dir", type=Path, help="v1 data directory")
    parser.add_argument("--host", default="127.0.0.1", help="daemon loopback host")
    parser.add_argument("--public-url", metavar="ORIGIN", help="replace scheme and host")
    args = parser.parse_args(argv)

    public = None
    if args.public_url is not None:
        try:
            public = urlsplit(_canonical_http_origin(args.public_url))
        except ValueError:
            parser.error("--public-url must be an absolute HTTP or HTTPS origin")

    data_dir = _resolve_data_dir(args.data_dir)
    info = _read_server_json(data_dir)
    if info is None or not _pid_alive(int(info["pid"])):
        print("OpenSciDesk is not running.", file=sys.stderr)
        return 1

    bearer = str(info.get("bearer") or "").strip()
    if not bearer:
        print("Daemon bearer token is missing from server.json.", file=sys.stderr)
        return 1

    port = int(info["port"])
    endpoint = f"http://{args.host}:{port}/v2/auth/launch-token"
    try:
        status, payload = _http_json(
            "POST",
            endpoint,
            headers={"Authorization": f"Bearer {bearer}", "X-OSD": "1"},
            timeout=5.0,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to contact OpenSciDesk daemon: {exc}", file=sys.stderr)
        return 1

    if status != 200 or not payload.get("url"):
        msg = (
            (payload.get("error") or {}).get("message")
            if isinstance(payload.get("error"), dict)
            else None
        )
        print(
            msg or f"Failed to mint one-time launch URL (HTTP {status}).",
            file=sys.stderr,
        )
        return 1

    minted = str(payload["url"]).strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in minted):
        print("Daemon returned an invalid launch URL.", file=sys.stderr)
        return 1

    if public is not None:
        parsed = urlsplit(minted)
        minted = parsed._replace(scheme=public.scheme, netloc=public.netloc).geturl()

    # TTY-safe: emit the bare launch URL with no ANSI control characters or extra prose.
    sys.stdout.write(minted + "\n")
    sys.stdout.flush()
    return 0


def _cmd_stop(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="openscidesk stop")
    parser.add_argument("--data-dir", type=Path, help="v1 data directory")
    parser.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="seconds to wait for graceful shutdown",
    )
    args = parser.parse_args(argv)

    data_dir = _resolve_data_dir(args.data_dir)
    server_file = _server_json_path(data_dir)
    info = _read_server_json(data_dir)
    if info is None:
        print("OpenSciDesk is not running.", file=sys.stderr)
        return 1

    pid = int(info["pid"])
    if not _pid_alive(pid):
        with contextlib.suppress(OSError):
            server_file.unlink()
        print("OpenSciDesk is not running (removed stale server.json).", file=sys.stderr)
        return 1

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        with contextlib.suppress(OSError):
            server_file.unlink()
        return 0
    except OSError as exc:
        print(f"Failed to stop OpenSciDesk (pid {pid}): {exc}", file=sys.stderr)
        return 1

    deadline = time.monotonic() + max(0.0, float(args.timeout))
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            with contextlib.suppress(OSError):
                server_file.unlink()
            print(f"Stopped OpenSciDesk (pid {pid}).")
            return 0
        time.sleep(0.05)

    if not _pid_alive(pid):
        with contextlib.suppress(OSError):
            server_file.unlink()
        print(f"Stopped OpenSciDesk (pid {pid}).")
        return 0

    print(
        f"Sent SIGTERM to OpenSciDesk (pid {pid}), still shutting down.",
        file=sys.stderr,
    )
    return 0


def _cmd_migrate(argv: list[str]) -> int:
    from openscidesk.store.v06_migrator import main as migrator_main

    return int(migrator_main(argv))


def _cmd_doctor(argv: list[str]) -> int:
    from openscidesk.env_doctor import run_env_doctor
    from openscidesk.osd.adapter import OsdConfig, OsdStore
    from openscidesk.runtime.credentials import FileCredentialStore
    from openscidesk.store import DEFAULT_DB_FILENAME, StoreDB

    parser = argparse.ArgumentParser(prog="openscidesk doctor")
    parser.add_argument("--json", action="store_true", help="print JSON diagnostics")
    parser.add_argument("--data-dir", type=Path, help="v1 data directory")
    parser.add_argument("--osd-only", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    data_dir = _resolve_data_dir(args.data_dir)
    cfg = OsdConfig(data_dir=data_dir)

    raw_store: StoreDB | None = None
    osd_store: OsdStore | None = None
    db_file = data_dir / DEFAULT_DB_FILENAME
    creds_file = data_dir / "credentials.json"
    creds = FileCredentialStore(creds_file) if creds_file.is_file() else None
    try:
        if db_file.is_file():
            raw_store = StoreDB(db_file)
            osd_store = OsdStore(raw_store, data_dir=data_dir, credentials=creds)
        report = run_env_doctor(cfg, osd_store)
    finally:
        if raw_store is not None:
            raw_store.close()

    report["product"] = PRODUCT_NAME
    report["version"] = __version__
    report["data_dir"] = str(data_dir)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"{PRODUCT_NAME} {__version__} ({data_dir})")
        for light in report.get("lights") or ():
            status = str(light.get("status", "unknown")).upper()
            label = light.get("label_en") or light.get("id")
            detail = light.get("detail_en") or ""
            print(f"  [{status}] {label}: {detail}")
        print(f"Overall: {report.get('overall', 'unknown')}")

    overall = str(report.get("overall", "green")).lower()
    return {"green": 0, "yellow": 1, "red": 2}.get(overall, 1)


def _loopback_port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _cmd_chatgpt_plan(argv: list[str]) -> int:
    from openscidesk.chatgpt_plan_auth import (
        PlanAuthError,
        disconnect_plan,
        login_plan,
        plan_status,
    )

    parser = argparse.ArgumentParser(prog="openscidesk chatgpt-plan")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("login", "status", "disconnect"):
        command = commands.add_parser(action)
        command.add_argument(
            "--data-dir", type=Path, help="use the daemon's data directory"
        )
        if action == "login":
            selection = command.add_mutually_exclusive_group()
            selection.add_argument("--account", help="sign in to a saved account ID")
            selection.add_argument(
                "--add", action="store_true", help="add an account or workspace"
            )
            command.add_argument(
                "--port", type=int, default=0, help="loopback callback port"
            )
            command.add_argument(
                "--no-browser", action="store_true", help="print the local sign-in link"
            )
            command.add_argument(
                "--reconsent", action="store_true", help="ask again to allow plan usage"
            )
            command.add_argument(
                "--manual",
                action="store_true",
                help="authorize in a remote browser by pasting the final localhost callback URL",
            )
        elif action == "disconnect":
            command.add_argument("--account", help="disconnect a saved account ID")
    args = parser.parse_args(argv)
    data_dir = _resolve_data_dir(args.data_dir)
    is_remote_ssh = bool(
        os.environ.get("SSH_CONNECTION")
        or os.environ.get("SSH_CLIENT")
        or os.environ.get("SSH_TTY")
    )

    def open_sign_in(url: str) -> None:
        if not args.no_browser and not is_remote_ssh and webbrowser.open(url):
            print("Complete Sign in with ChatGPT in the browser.", flush=True)
            return
        print(f"Open this local link in your browser\n{url}", flush=True)
        if is_remote_ssh:
            parsed = urlsplit(url)
            port = parsed.port or 1455
            print(
                "\nRemote SSH session detected. On your local computer (running the browser),\n"
                f"forward loopback port {port} first:\n"
                f"  ssh -N -L 127.0.0.1:{port}:127.0.0.1:{port} <user>@<your-server>\n"
                f"Then open the http://127.0.0.1:{port}/start/... link above in that local browser.\n"
                "Or re-run with `--manual` (no SSH tunnel needed):\n"
                f"  openscidesk chatgpt-plan login --data-dir {data_dir} --manual",
                flush=True,
            )

    def prompt_manual_callback(auth_url: str) -> str:
        print(
            "Open this OpenAI sign-in URL in your browser (any computer):\n"
            f"{auth_url}\n\n"
            "After signing in and allowing OpenSciDesk, your browser redirects to a\n"
            "http://127.0.0.1:.../auth/callback?code=...&state=... page (if unreachable\n"
            "on a remote browser, copy the full URL from the address bar).",
            flush=True,
        )
        if sys.stdin.isatty():
            return getpass.getpass("Paste the final callback URL (input hidden): ")
        return sys.stdin.readline().strip()

    try:
        if args.action == "login":
            if not 0 <= args.port <= 65535:
                parser.error("--port must be between 0 and 65535")
            port = args.port
            if args.manual:
                port = port or 1455
            elif is_remote_ssh and port == 0 and _loopback_port_available(1455):
                port = 1455
            result = login_plan(
                data_dir,
                open_sign_in,
                account=args.account,
                add=args.add,
                port=port,
                reconsent=args.reconsent,
                manual_callback=prompt_manual_callback if args.manual else None,
            )
        elif args.action == "disconnect":
            result = disconnect_plan(data_dir, account=args.account)
        else:
            result = plan_status(data_dir)
    except PlanAuthError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError):
        print(
            "Could not open the loopback listener or read the private ChatGPT credential store.",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print("ChatGPT sign-in cancelled.", file=sys.stderr)
        return 130

    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    if result.get("revocation_confirmed") is False:
        print(
            "Local ChatGPT credentials were cleared. Remote revocation was unconfirmed. "
            "Disconnect OpenSciDesk in ChatGPT settings.",
            file=sys.stderr,
        )
        return 1
    return int(args.action == "login" and not result.get("available"))


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv in (["--version"], ["-V"]):
        print(f"{PRODUCT_NAME} {__version__}")
        return 0

    parser = argparse.ArgumentParser(prog="openscidesk", description=PRODUCT_NAME)
    parser.add_argument(
        "-V", "--version", action="version", version=f"{PRODUCT_NAME} {__version__}"
    )
    parser.add_argument("command", choices=_COMMANDS)
    parser.add_argument("args", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    dispatch = {
        "serve": _cmd_serve,
        "url": _cmd_url,
        "status": _cmd_status,
        "stop": _cmd_stop,
        "migrate": _cmd_migrate,
        "doctor": _cmd_doctor,
        "chatgpt-plan": _cmd_chatgpt_plan,
    }
    return dispatch[args.command](args.args)


if __name__ == "__main__":
    raise SystemExit(main())
