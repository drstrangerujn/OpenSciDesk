"""OpenSciDesk commands and launch defaults."""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from collections.abc import Callable
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from urllib.parse import urlsplit

from openscidesk import PRODUCT_NAME, __version__

_LAUNCH_DEFAULTS = {
    "OPENSCIDESK_PRODUCT_NAME": PRODUCT_NAME,
    "OPENSCIDESK_CLI_NAME": "openscidesk",
    "OPENSCIDESK_LOCAL_NO_AUTH": "1",
    "OPENSCIDESK_REVIEW_SLOTS": "1",
    "OPENSCIDESK_SLIM_RUNTIME": "1",
    "OPENAI4S_STAGE1_TRUSTED_DELIVERY": "1",
    "OPENAI4S_STAGE2_AUTO_RUN_STORAGE": "1",
    "OPENAI4S_STAGE3_SCIENTIFIC_REVIEW_SHADOW": "0",
    "OPENAI4S_STAGE4_REVIEW_COMPLETION_GATE": "0",
    "OPENAI4S_STAGE5_AUTO_REPAIR": "0",
    "OPENAI4S_STAGE8_LIVE_NOTEBOOK_LINEAGE": "1",
    "OPENAI4S_STAGE9_ARTIFACT_WORKBENCH": "1",
    "OPENAI4S_STAGE10_SCIENTIFIC_CONNECTORS": "1",
    "OPENAI4S_STAGE11_DURABLE_REMOTE_COMPUTE": "1",
    "OPENAI4S_RESULT_REVIEW_MODE": "off",
}
_RUNTIME_COMMANDS = ("serve", "url", "status", "stop", "doctor", "run")


def _apply_default_data_dir() -> None:
    """Default runtime data directory to ~/.openscidesk unless overridden or legacy DB exists."""
    if os.environ.get("OPENAI4S_DATA_DIR"):
        return
    custom = os.environ.get("OPENSCIDESK_DATA_DIR")
    if custom:
        os.environ["OPENAI4S_DATA_DIR"] = custom
        return
    preferred = Path.home() / ".openscidesk"
    legacy = Path.home() / ".openai4s"
    has_preferred = (
        (preferred / "openai4s.db").is_file()
        or (preferred / "access-token").is_file()
        or (preferred / "daemon.json").is_file()
    )
    if has_preferred or not (legacy / "openai4s.db").is_file():
        os.environ["OPENAI4S_DATA_DIR"] = str(preferred)


def _apply_product_llm_defaults() -> None:
    """Preserve an explicitly configured provider or use the API-key default."""
    for name, value in _LAUNCH_DEFAULTS.items():
        os.environ.setdefault(name, value)
    if not os.environ.get("OPENAI4S_LLM_PROVIDER"):
        os.environ["OPENAI4S_LLM_PROVIDER"] = "chatgpt"
        os.environ.setdefault("OPENAI4S_LLM_MODEL", "gpt-5")


def _url(argv: list[str], runtime_main: Callable[[list[str]], int]) -> int:
    from openai4s.config import _canonical_http_origin

    parser = argparse.ArgumentParser(prog="openscidesk url", add_help=False)
    parser.add_argument("--public-url", metavar="ORIGIN")
    args, runtime_args = parser.parse_known_args(argv)
    if args.public_url is None:
        return runtime_main(["url", *argv])
    try:
        public = urlsplit(_canonical_http_origin(args.public_url))
    except ValueError:
        parser.error("--public-url must be an absolute HTTP or HTTPS origin")

    output = io.StringIO()
    with redirect_stdout(output):
        status = runtime_main(["url", *runtime_args])
    if status:
        return status
    local = urlsplit(output.getvalue().strip())
    print(local._replace(scheme=public.scheme, netloc=public.netloc).geturl())
    return 0


def _slot_diagnostics(store, cfg) -> dict:
    from openscidesk.dual_slot.profiles import (
        ModelSlotConfig,
        resolve_reviewer_selection,
    )
    from openscidesk.dual_slot.routes import default_author, load_profiles

    try:
        slots = ModelSlotConfig.load(store) if store is not None else ModelSlotConfig()
        profiles = load_profiles(store, cfg) if store is not None else {}
    except (TypeError, ValueError):
        return {"anti_self_review": {"ok": False, "status": "invalid_settings"}}
    author = default_author(slots, profiles, store, cfg)
    resolved = resolve_reviewer_selection(slots, profiles, author_profile=author)
    reviewer = resolved["profile"]
    selection = resolved["selection"]
    if selection == "off":
        status = {"ok": True, "status": "off"}
    elif selection in {
        "explicit",
        "explicit_same_identity",
        "automatic",
        "automatic_same_identity",
    }:
        # Same identity is an accepted, separate reviewer call. Report it
        # truthfully instead of treating it as a configuration failure.
        status = {
            "ok": True,
            "status": selection,
            "independent": not resolved["same_identity"],
        }
    elif selection == "missing":
        status = {"ok": False, "status": "missing_profile"}
    elif selection == "unavailable" and not slots.reviewer_profile_id and not profiles:
        # Nothing is configured yet; that is not a broken binding.
        status = {"ok": True, "status": "unconfigured"}
    else:
        status = {"ok": False, "status": "unavailable"}
    return {
        "slots": asdict(slots),
        "author_model": author.model if author else None,
        "reviewer_model": reviewer.model if reviewer else None,
        "requested_reviewer_profile_id": resolved["requested_profile_id"],
        "effective_reviewer_profile_id": resolved["profile_id"],
        "reviewer_selection": selection,
        "reviewer_same_identity": resolved["same_identity"],
        "anti_self_review": status,
    }


def _doctor(argv: list[str]) -> int:
    from openai4s import doctor
    from openai4s.config import get_config
    from openai4s.server.local_auth import COOKIE_MAX_AGE_S
    from openai4s.telemetry import sender
    from openscidesk.compute.bionemo_nim import catalog
    from openscidesk.conda_isolation import discover_conda_exe, managed_conda_envs_dir
    from openscidesk.connectors.unified_search import UnifiedScienceConnector
    from openscidesk.domain_packs.builtin_packs import iter_builtin_packs

    _apply_product_llm_defaults()
    parser = argparse.ArgumentParser(prog="openscidesk doctor")
    parser.add_argument("--json", action="store_true", help="print JSON diagnostics")
    parser.add_argument("--data-dir", type=Path, help="check this data directory")
    parser.add_argument("--osd-only", action="store_true", help="allow core warnings")
    args = parser.parse_args(argv)
    cfg = get_config(initialize_dirs=False)
    if args.data_dir is not None:
        cfg = replace(cfg, data_dir=args.data_dir.expanduser())

    result = doctor.report(cfg)
    conda_exe, conda_flavor = discover_conda_exe(cfg.data_dir)
    store = doctor._store_for(cfg)
    mcp_summary: dict = {
        "servers_count": 0,
        "enabled_count": 0,
        "tooluniverse": {
            "registered": False,
            "enabled": False,
            "runtime_status": "not_installed",
            "ready": False,
            "mode": "compact",
        },
    }
    try:
        from openscidesk.mcp_registry.manager import MCPRegistryManager
        from openscidesk.mcp_registry.presets import (
            TOOLUNIVERSE_PRESET_ID,
            detect_tooluniverse_runtime,
        )

        tu_runtime = detect_tooluniverse_runtime(cfg.data_dir)
        mcp_servers = MCPRegistryManager(store).list_servers() if store is not None else []
        tu_server = next(
            (row for row in mcp_servers if row.get("id") == TOOLUNIVERSE_PRESET_ID), None
        )
        mcp_summary = {
            "servers_count": len(mcp_servers),
            "enabled_count": sum(1 for row in mcp_servers if row.get("enabled")),
            "tooluniverse": {
                "registered": tu_server is not None,
                "enabled": bool(tu_server and tu_server.get("enabled")),
                "runtime_status": tu_runtime["status"],
                "ready": bool(tu_runtime["ready"]),
                "mode": tu_runtime["mode"],
            },
        }
    except Exception:  # noqa: BLE001 - informational doctor block only
        pass
    summary = {
        "product": PRODUCT_NAME,
        "version": __version__,
        "telemetry_disabled": sender.endpoint() is None,
        "cookie_max_age_days": COOKIE_MAX_AGE_S // 86400,
        "connectors_count": UnifiedScienceConnector().list_databases()["count"],
        "bionemo_models_count": len(catalog()),
        "domain_packs_count": len(iter_builtin_packs()),
        "conda_isolation": {
            "available": conda_exe is not None,
            "executable": conda_exe,
            "flavor": conda_flavor,
            "managed_envs_dir": str(managed_conda_envs_dir(cfg.data_dir)),
        },
        "mcp": mcp_summary,
        "dual_slot": _slot_diagnostics(store, cfg),
    }
    result["openscidesk"] = summary
    slot_status = summary["dual_slot"]["anti_self_review"]
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"{PRODUCT_NAME} {__version__}")
        telemetry = "disabled" if summary["telemetry_disabled"] else "enabled"
        print(f"Telemetry {telemetry}. Session cookie lasts {summary['cookie_max_age_days']} days.")
        print(
            f"{summary['connectors_count']} scientific databases, "
            f"{summary['bionemo_models_count']} BioNeMo models, "
            f"{summary['domain_packs_count']} domain packs."
        )
        print(f"Dual-slot review is {slot_status['status'].replace('_', ' ')}.\n")
        print(doctor.render(result))
    failing = {
        row.get("name")
        for row in (result.get("checks") or [])
        if row.get("status") == doctor.FAIL
    }
    if args.osd_only and failing <= {"model"} and summary["telemetry_disabled"]:
        return 0 if slot_status["ok"] else 1
    if args.osd_only and result["status"] != doctor.FAIL:
        return 0 if slot_status["ok"] else 1
    return {doctor.OK: 0, doctor.WARN: 1, doctor.FAIL: 2}[result["status"]]


def _import_claude_science(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="openscidesk import-claude-science")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--json", action="store_true", help="print the JSON import summary")
    args = parser.parse_args(argv)
    try:
        from openscidesk.migration.cli import run_import
    except ModuleNotFoundError as exc:
        if exc.name != "openscidesk.migration.cli":
            raise
        print("Claude Science import is unavailable until the migration module is installed.", file=sys.stderr)
        return 2
    # The folder `openscidesk serve` will open, not the core's own default.
    _apply_default_data_dir()
    return run_import(db=args.db, data_dir=args.data_dir)


def _loopback_port_available(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _chatgpt_plan(argv: list[str]) -> int:
    import getpass
    import webbrowser

    from openai4s.config import get_config
    from openscidesk.chatgpt_plan_auth import (
        PlanAuthError,
        disconnect_plan,
        login_plan,
        plan_status,
    )

    _apply_default_data_dir()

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
    data_dir = args.data_dir or get_config(initialize_dirs=False).data_dir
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
                "forward loopback port {p} first:\n"
                "  ssh -N -L 127.0.0.1:{p}:127.0.0.1:{p} <user>@<your-server>\n"
                "Then open the http://127.0.0.1:{p}/start/... link above in that local browser.\n"
                "Or re-run with `--manual` (no SSH tunnel needed):\n"
                "  openscidesk chatgpt-plan login --data-dir {d} --manual".format(
                    p=port, d=data_dir
                ),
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
    return int(args.action == "login" and not result["available"])


def _set_password(argv: list[str]) -> int:
    import getpass

    from openai4s.config import get_config
    from openai4s.server import local_auth

    _apply_default_data_dir()
    parser = argparse.ArgumentParser(prog="openscidesk set-password")
    parser.add_argument("--data-dir", type=Path, help="use this data directory")
    parser.add_argument("--password", help="set the access password non-interactively")
    parser.add_argument(
        "--clear", action="store_true", help="remove the saved access password"
    )
    args = parser.parse_args(argv)
    data_dir = args.data_dir or get_config(initialize_dirs=False).data_dir
    if args.clear:
        removed = local_auth.clear_local_password(data_dir)
        print("Access password cleared." if removed else "No saved access password.")
        return 0
    password = args.password
    if password is None:
        if not sys.stdin.isatty():
            password = sys.stdin.readline().strip()
        else:
            first = getpass.getpass("New OpenSciDesk password (min 4 chars): ")
            second = getpass.getpass("Confirm password: ")
            if first != second:
                print("Passwords do not match.", file=sys.stderr)
                return 1
            password = first
    try:
        local_auth.set_local_password(data_dir, password)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Access password saved under {data_dir}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv in (["--version"], ["-V"]):
        print(f"{PRODUCT_NAME} {__version__}")
        return 0

    parser = argparse.ArgumentParser(prog="openscidesk", description=PRODUCT_NAME)
    parser.add_argument(
        "-V", "--version", action="version", version=f"{PRODUCT_NAME} {__version__}"
    )
    parser.add_argument(
        "command",
        choices=(*_RUNTIME_COMMANDS, "import-claude-science", "chatgpt-plan", "set-password"),
    )
    parser.add_argument("args", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.command == "import-claude-science":
        return _import_claude_science(args.args)
    if args.command == "chatgpt-plan":
        return _chatgpt_plan(args.args)
    if args.command == "set-password":
        return _set_password(args.args)
    _apply_default_data_dir()
    if args.command == "doctor":
        return _doctor(args.args)
    from openai4s.cli.main import main as runtime_main

    if args.command == "url":
        return _url(args.args, runtime_main)

    if args.command in ("serve", "run"):
        _apply_product_llm_defaults()

    return runtime_main([args.command, *args.args])
