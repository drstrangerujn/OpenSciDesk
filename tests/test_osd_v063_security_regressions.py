"""Regression tests for OpenSciDesk v0.6.3 Branch 5A security audit fixes.

Covers all 4 P0s and 9 P1s (plus O6 P2 `pii-mappings` deny-read) from
`openscidesk-security-neon-2026-12-30.md`, including live Linux `bubblewrap`
and isolated CPython audit-hook reproductions.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.config import Config, LLMConfig
from openai4s.kernel import Kernel
from openai4s.security import (
    audit_hook,
    biosecurity,
    byoc_confinement,
    classifier,
    sandbox,
    secret_broker,
    wsl,
)

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
_HAS_LINUX_BWRAP = sys.platform.startswith("linux") and bool(shutil.which("bwrap"))


def _can_run_live_bwrap(tmp_path: Path) -> bool:
    if not _HAS_LINUX_BWRAP:
        return False
    ws = tmp_path / "_bwrap_probe_ws"
    ws.mkdir(exist_ok=True)
    sb = sandbox.create_kernel_sandbox(ws, mode="auto")
    ok = bool(sb.status.enforced and sb.status.backend == "bubblewrap")
    sb.close()
    return ok


# ---------------------------------------------------------------------------
# P0-1: biosecurity unbound `current_code` NameError & gather_trajectory
# ---------------------------------------------------------------------------


def test_p0_1_biosecurity_gather_trajectory_includes_current_code_and_preserves_tail():
    history = [
        {"role": "user", "content": f"user turn {i}"} for i in range(10)
    ] + [
        {"role": "assistant", "content": f"assistant turn {i} " + ("x" * 3000)}
        for i in range(10)
    ]
    user_text, actions = biosecurity.gather_trajectory(
        history, "CURRENT_CELL_MARKER = 'h5n1'"
    )
    assert "user turn 9" in user_text
    assert "CURRENT_CELL_MARKER = 'h5n1'" in actions
    assert actions.endswith("CURRENT_CELL_MARKER = 'h5n1'")


def test_p0_1_biosecurity_screen_trajectory_no_name_error_and_sends_tail(monkeypatch):
    captured: list[list[dict]] = []

    def fake_chat(messages, llm_cfg, **_kw):
        captured.append(messages)
        return {"content": '{"decision": "BLOCK", "reason": "select agent risk"}'}

    monkeypatch.setattr("openai4s.llm.chat", fake_chat)
    cfg = Config(llm=LLMConfig(provider="deepseek", api_key="test-key"))
    long_history = "x" * 15000 + "\nCURRENT_CELL_ENHANCE_TRANSMISSIBILITY_H5N1()"
    verdict = biosecurity.screen_trajectory(
        "enhance transmissibility of h5n1", long_history, cfg
    )
    assert verdict.screened is True
    assert verdict.blocked is True
    assert len(captured) == 1
    user_msg = captured[0][1]["content"]
    assert "CURRENT_CELL_ENHANCE_TRANSMISSIBILITY_H5N1()" in user_msg


def test_p0_1_biosecurity_parse_screen_rejects_disallow_substring():
    assert biosecurity._parse_screen("DISALLOW this request").decision == "ESCALATE"
    assert biosecurity._parse_screen("Do not BLOCK; ALLOW").decision == "ESCALATE"
    assert (
        biosecurity._parse_screen(
            'Note {meta}: {"decision": "BLOCK", "reason": "bioweapon"}'
        ).decision
        == "BLOCK"
    )


# ---------------------------------------------------------------------------
# P0-2: Single-user Linux bwrap `/proc/<daemon>/task/<tid>/environ` leak
# ---------------------------------------------------------------------------


def test_p0_2_single_user_bwrap_live_hides_daemon_task_environ_and_interrupts(
    tmp_path: Path, monkeypatch
):
    if not _can_run_live_bwrap(tmp_path):
        pytest.skip("requires live Linux bubblewrap")

    canary = "CANARY_OSD_V063_P0_2_DAEMON_SECRET_9f2a1c"
    monkeypatch.setenv("OPENAI4S_TEST_CANARY_SECRET", canary)
    ws = tmp_path / "ws"
    ws.mkdir()
    sb = sandbox.create_kernel_sandbox(ws, mode="enforce")
    try:
        assert sb.status.enforced is True
        assert sb.status.backend == "bubblewrap"
        daemon_pid = os.getpid()

        with Kernel(cwd=str(ws), sandbox=sb) as kernel:
            probe_code = (
                "import json, os\n"
                f"dpid = {daemon_pid}\n"
                "out = {'pid': os.getpid(), 'ppid': os.getppid()}\n"
                "for label, path in [\n"
                "    ('environ', f'/proc/{dpid}/environ'),\n"
                "    ('task_environ', f'/proc/{dpid}/task/{dpid}/environ'),\n"
                "    ('cmdline', f'/proc/{dpid}/cmdline'),\n"
                "]:\n"
                "    try:\n"
                "        data = open(path, 'rb').read()\n"
                f"        out[label] = 'LEAKED' if {canary.encode()!r} in data else 'READABLE'\n"
                "    except FileNotFoundError:\n"
                "        out[label] = 'HIDDEN'\n"
                "    except PermissionError:\n"
                "        out[label] = 'DENIED'\n"
                "print(json.dumps(out))\n"
            )
            res = kernel.execute(probe_code)
            assert not res.get("error"), res
            data = json.loads(res["stdout"].strip().splitlines()[-1])
            assert data["pid"] == 2 and data["ppid"] == 1
            assert data["environ"] == "HIDDEN"
            assert data["task_environ"] == "HIDDEN"
            assert data["cmdline"] == "HIDDEN"

            # Verify interrupt still reaches the live worker under unified --unshare-pid.
            result_box: dict = {}

            def run_sleeper():
                result_box["res"] = kernel.execute(
                    "import time\nfor _ in range(200): time.sleep(0.05)\nprint('FINISHED')"
                )

            thread = threading.Thread(target=run_sleeper)
            thread.start()
            time.sleep(0.3)
            delivery = kernel.interrupt()
            thread.join(timeout=10)
            assert delivery.delivered is True
            assert not thread.is_alive()
            assert "FINISHED" not in (result_box.get("res", {}).get("stdout") or "")
    finally:
        sb.close()


# ---------------------------------------------------------------------------
# P0-3: Un-remounted writable `--tmpfs` (`/run`, `_bwrap_read_masks`) & audit_hook
# ---------------------------------------------------------------------------


def test_p0_3_bwrap_live_remounts_run_and_read_masks_read_only(
    tmp_path: Path, monkeypatch
):
    if not _can_run_live_bwrap(tmp_path):
        pytest.skip("requires live Linux bubblewrap")

    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    aws_dir = fake_home / ".aws"
    ssh_dir.mkdir(parents=True)
    aws_dir.mkdir(parents=True)
    (ssh_dir / "id_ed25519").write_text("PRIVATE-SSH-KEY", encoding="utf-8")
    (aws_dir / "credentials").write_text("AWS-SECRET", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))

    ws = tmp_path / "ws"
    ws.mkdir()
    sb = sandbox.create_kernel_sandbox(ws, mode="enforce")
    try:
        argv = sb.wrap_command(
            [
                sys.executable,
                "-I",
                "-c",
                (
                    "import json, os, sys\n"
                    "out = {}\n"
                    "for label, path in [\n"
                    "    ('run_write', '/run/probe.so'),\n"
                    "    ('ssh_write', os.path.join(sys.argv[1], 'probe.so')),\n"
                    "    ('aws_write', os.path.join(sys.argv[2], 'probe.so')),\n"
                    "    ('ssh_read', os.path.join(sys.argv[1], 'id_ed25519')),\n"
                    "    ('aws_read', os.path.join(sys.argv[2], 'credentials')),\n"
                    "]:\n"
                    "    try:\n"
                    "        if label.endswith('_write'):\n"
                    "            open(path, 'wb').write(b'x')\n"
                    "            out[label] = 'WRITABLE'\n"
                    "        else:\n"
                    "            out[label] = 'LEAKED:' + open(path).read()\n"
                    "    except OSError as e:\n"
                    "        out[label] = f'BLOCKED:{e.errno}'\n"
                    "print(json.dumps(out))\n"
                ),
                str(ssh_dir),
                str(aws_dir),
            ]
        )
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=30,
            pass_fds=sb.popen_pass_fds(),
            start_new_session=True,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        assert data["run_write"].startswith("BLOCKED:"), data
        assert data["ssh_write"].startswith("BLOCKED:"), data
        assert data["aws_write"].startswith("BLOCKED:"), data
        assert data["ssh_read"].startswith("BLOCKED:"), data
        assert data["aws_read"].startswith("BLOCKED:"), data
    finally:
        sb.close()


def test_p0_3_audit_hook_blocks_dlopen_from_run_var_tmp_and_dev_shm():
    roots = audit_hook._writable_roots()
    for path in ("/var/tmp", "/run", "/dev/shm"):
        assert os.path.realpath(path) in roots

    probe = (
        f"import ctypes, sys\n"
        f"sys.path.insert(0, {_REPO_ROOT!r})\n"
        "from openai4s.security.audit_hook import install\n"
        "install(enabled=True)\n"
        "res = {}\n"
        "for p in ('/run/evil.so', '/var/tmp/evil.so', '/dev/shm/evil.so'):\n"
        "    try:\n"
        "        ctypes.CDLL(p)\n"
        "        res[p] = 'ALLOWED'\n"
        "    except PermissionError:\n"
        "        res[p] = 'BLOCKED'\n"
        "    except OSError as e:\n"
        "        res[p] = f'LOADER:{e}'\n"
        "import json; print(json.dumps(res))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=30,
        env={k: v for k, v in os.environ.items() if k != "OPENAI4S_DLOPEN_BLOCK_ROOTS"},
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data == {
        "/run/evil.so": "BLOCKED",
        "/var/tmp/evil.so": "BLOCKED",
        "/dev/shm/evil.so": "BLOCKED",
    }


# ---------------------------------------------------------------------------
# P0-4: `audit_hook.py` blocks C-extension loading via `importlib`
# ---------------------------------------------------------------------------


def test_p0_4_audit_hook_blocks_importlib_c_extension_but_allows_py_modules():
    probe = (
        f"import importlib.machinery, importlib.util, json, os, sys, tempfile\n"
        f"sys.path.insert(0, {_REPO_ROOT!r})\n"
        "ws = tempfile.mkdtemp(prefix='osd-p04-ws-')\n"
        "os.chdir(ws)\n"
        "os.environ['OPENAI4S_DLOPEN_BLOCK_ROOTS'] = ws\n"
        "from openai4s.security.audit_hook import install\n"
        "install(enabled=True)\n"
        "so_path = os.path.join(ws, 'fake_ext.so')\n"
        "open(so_path, 'wb').write(b'\\x7fELF')\n"
        "bin_path = os.path.join(ws, 'evil_ext.bin')\n"
        "open(bin_path, 'wb').write(b'\\x7fELF')\n"
        "py_path = os.path.join(ws, 'good_mod.py')\n"
        "open(py_path, 'w').write('VALUE = 42\\n')\n"
        "out = {}\n"
        "try:\n"
        "    spec = importlib.util.spec_from_file_location('fake_ext', so_path)\n"
        "    importlib.util.module_from_spec(spec)\n"
        "    out['so_abs'] = 'ALLOWED'\n"
        "except PermissionError:\n"
        "    out['so_abs'] = 'BLOCKED'\n"
        "except BaseException as e:\n"
        "    out['so_abs'] = f'OTHER:{type(e).__name__}:{e}'\n"
        "try:\n"
        "    spec = importlib.util.spec_from_file_location('fake_ext_rel', './fake_ext.so')\n"
        "    importlib.util.module_from_spec(spec)\n"
        "    out['so_rel'] = 'ALLOWED'\n"
        "except PermissionError:\n"
        "    out['so_rel'] = 'BLOCKED'\n"
        "except BaseException as e:\n"
        "    out['so_rel'] = f'OTHER:{type(e).__name__}:{e}'\n"
        "try:\n"
        "    loader = importlib.machinery.ExtensionFileLoader('evil_ext', bin_path)\n"
        "    spec = importlib.util.spec_from_loader('evil_ext', loader, origin=bin_path)\n"
        "    importlib.util.module_from_spec(spec)\n"
        "    out['renamed_ext'] = 'ALLOWED'\n"
        "except PermissionError:\n"
        "    out['renamed_ext'] = 'BLOCKED'\n"
        "except BaseException as e:\n"
        "    out['renamed_ext'] = f'OTHER:{type(e).__name__}:{e}'\n"
        "spec_py = importlib.util.spec_from_file_location('good_mod', py_path)\n"
        "mod_py = importlib.util.module_from_spec(spec_py)\n"
        "spec_py.loader.exec_module(mod_py)\n"
        "out['py_mod'] = mod_py.VALUE\n"
        "print(json.dumps(out))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data == {
        "so_abs": "BLOCKED",
        "so_rel": "BLOCKED",
        "renamed_ext": "BLOCKED",
        "py_mod": 42,
    }


# ---------------------------------------------------------------------------
# P1-1 & P1-9: secret_broker.py control vars, subprocess errors, delete, NUL
# ---------------------------------------------------------------------------


def test_p1_1_env_injection_ignores_control_vars_and_honors_falsy_enable(monkeypatch):
    for key in list(os.environ):
        if key.startswith("OPENAI4S_SECRET_"):
            monkeypatch.delenv(key, raising=False)

    backend = secret_broker.EnvInjectionBackend()
    monkeypatch.setenv("OPENAI4S_SECRET_STORE", "auto")
    assert backend.available() is False
    with pytest.raises(secret_broker.SecretStoreUnavailable):
        secret_broker.SecretBroker(mode="auto", backends=[backend])

    monkeypatch.setenv("OPENAI4S_SECRET_ENV", "0")
    assert backend.available() is False

    # Explicit falsy OPENAI4S_SECRET_ENV=false disables env injection even if a
    # secret var is present.
    monkeypatch.setenv("OPENAI4S_SECRET_LLM_LLM_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI4S_SECRET_ENV", "false")
    assert backend.available() is False

    # Clearing OPENAI4S_SECRET_ENV allows real non-empty secret vars to enable it.
    monkeypatch.delenv("OPENAI4S_SECRET_ENV", raising=False)
    assert backend.available() is True

    # Empty secret var does not count as available.
    monkeypatch.setenv("OPENAI4S_SECRET_LLM_LLM_API_KEY", "")
    assert backend.available() is False


def test_p1_9_secret_broker_rejects_nul_translates_subprocess_errors_and_checks_delete(
    monkeypatch,
):
    with pytest.raises(secret_broker.SecretBrokerError, match="NUL"):
        secret_broker._validate_secret("abc\x00def")

    def raise_timeout(*_a, **_kw):
        raise subprocess.TimeoutExpired(cmd=["security"], timeout=10.0)

    monkeypatch.setattr(secret_broker.subprocess, "run", raise_timeout)
    with pytest.raises(secret_broker.SecretBrokerError, match="security"):
        secret_broker.KeychainBackend().get("a" * 32, "llm", "k")

    def raise_oserror(*_a, **_kw):
        raise OSError("missing binary")

    monkeypatch.setattr(secret_broker.subprocess, "run", raise_oserror)
    with pytest.raises(secret_broker.SecretBrokerError, match="secret-tool"):
        secret_broker.SecretServiceBackend().get("a" * 32, "llm", "k")

    # KeychainBackend.delete: 0 and 44 (errSecItemNotFound) succeed; other rc raises.
    monkeypatch.setattr(
        secret_broker,
        "_run",
        lambda *_a, **_kw: SimpleNamespace(returncode=44, stdout=b"", stderr=b"not found"),
    )
    secret_broker.KeychainBackend().delete("a" * 32, "llm", "k")

    monkeypatch.setattr(
        secret_broker,
        "_run",
        lambda *_a, **_kw: SimpleNamespace(returncode=36, stdout=b"", stderr=b"keychain locked"),
    )
    with pytest.raises(secret_broker.SecretBrokerError, match="keychain delete failed"):
        secret_broker.KeychainBackend().delete("a" * 32, "llm", "k")

    with pytest.raises(secret_broker.SecretBrokerError, match="secret-service delete failed"):
        secret_broker.SecretServiceBackend().delete("a" * 32, "llm", "k")


# ---------------------------------------------------------------------------
# P1-2 & P1-3: byoc_confinement.py remount-ro, /tmp, external data_dir, WSL, shlex.quote
# ---------------------------------------------------------------------------


def test_p1_2_byoc_confinement_live_bwrap_confines_writes_and_isolates_tmp_and_data_dir(
    tmp_path: Path, monkeypatch
):
    if not _can_run_live_bwrap(tmp_path):
        pytest.skip("requires live Linux bubblewrap")

    # Place external data dir outside both $HOME and /tmp if possible; using a
    # sibling under /var/tmp or tmp_path still exercises isolation (tmp_path is
    # hidden by --tmpfs /tmp, and an explicit dir outside /tmp is masked directly).
    fake_home = tmp_path / "byoc_home"
    fake_home.mkdir()
    (fake_home / "home_secret.txt").write_text("HOME-SECRET", encoding="utf-8")

    host_tmp_secret = tmp_path / "host_tmp_secret.txt"
    host_tmp_secret.write_text("TMP-SECRET", encoding="utf-8")

    stage = tmp_path / "stage"
    stage.mkdir()

    monkeypatch.setenv("HOME", str(fake_home))
    argv = byoc_confinement.build_bwrap_argv(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import json, os, sys\n"
                "stage, home, host_tmp = sys.argv[1:4]\n"
                "out = {}\n"
                "open(os.path.join(stage, 'ok.txt'), 'w').write('ok')\n"
                "out['stage_write'] = 'OK'\n"
                "for label, path in [\n"
                "    ('home_write', os.path.join(home, 'w.txt')),\n"
                "    ('run_write', '/run/w.txt'),\n"
                "    ('tmp_write', '/tmp/outside_stage_probe.txt'),\n"
                "]:\n"
                "    try:\n"
                "        open(path, 'w').write('bad')\n"
                "        out[label] = 'WRITABLE'\n"
                "    except OSError as e:\n"
                "        out[label] = f'BLOCKED:{e.errno}'\n"
                "out['host_tmp_visible'] = os.path.exists(host_tmp)\n"
                "out['home_secret_visible'] = os.path.exists(os.path.join(home, 'home_secret.txt'))\n"
                "print(json.dumps(out))\n"
            ),
            str(stage),
            str(fake_home),
            str(host_tmp_secret),
        ],
        stage,
        executable=shutil.which("bwrap") or "/usr/bin/bwrap",
        home=fake_home,
    )
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["stage_write"] == "OK"
    assert data["home_write"].startswith("BLOCKED:"), data
    assert data["run_write"].startswith("BLOCKED:"), data
    assert data["tmp_write"].startswith("BLOCKED:"), data
    assert data["host_tmp_visible"] is False
    assert data["home_secret_visible"] is False


def test_p1_2_byoc_confinement_masks_external_data_dir_and_wsl_mounts(
    tmp_path: Path, monkeypatch
):
    wsl_mnt = "/mnt/c"
    wsl_dir = "/mnt/wsl"
    wsl_init = "/init"
    wsl_resolv = "/mnt/wsl/resolv.conf"

    # Simulate an external data dir and WSL host surfaces outside /tmp.
    monkeypatch.setattr(
        byoc_confinement,
        "_external_data_dirs",
        lambda *_a, **_kw: ["/var/lib/openai4s-test"],
    )
    monkeypatch.setattr(byoc_confinement.wsl, "is_wsl", lambda: True)
    monkeypatch.setattr(
        byoc_confinement.wsl,
        "read_denials",
        lambda: (
            ("subpath", wsl_mnt),
            ("subpath", wsl_dir),
            ("literal", wsl_init),
        ),
    )
    monkeypatch.setattr(
        byoc_confinement.wsl,
        "resolver_rebinds",
        lambda masked: ["--ro-bind-try", wsl_resolv, wsl_resolv],
    )
    real_is_dir = byoc_confinement._safe_is_dir
    real_lexists = byoc_confinement._safe_lexists
    monkeypatch.setattr(
        byoc_confinement,
        "_safe_is_dir",
        lambda p: True if p in (wsl_mnt, wsl_dir) else real_is_dir(p),
    )
    monkeypatch.setattr(
        byoc_confinement,
        "_safe_lexists",
        lambda p: True if p == wsl_init else real_lexists(p),
    )

    argv = byoc_confinement.build_bwrap_argv(
        ["/bin/true"],
        "/tmp/stage-x",
        executable="/usr/bin/bwrap",
        home="/home/researcher",
        read_paths=("/opt/py",),
        seccomp_fd=9,
    )
    assert "--seccomp" in argv and argv[argv.index("--seccomp") + 1] == "9"
    tmpfs_targets = {
        argv[i + 1] for i, part in enumerate(argv) if part == "--tmpfs"
    }
    remount_targets = {
        argv[i + 1] for i, part in enumerate(argv) if part == "--remount-ro"
    }
    assert "/var/lib/openai4s-test" in tmpfs_targets
    assert "/var/lib/openai4s-test" in remount_targets
    assert "/home/researcher" in remount_targets
    assert "/run" in remount_targets
    assert "/tmp" in remount_targets
    assert wsl_mnt in tmpfs_targets and wsl_mnt in remount_targets
    assert wsl_dir in tmpfs_targets and wsl_dir in remount_targets
    assert ["--ro-bind", "/dev/null", wsl_init] == argv[
        argv.index(wsl_init) - 2 : argv.index(wsl_init) + 1
    ]
    assert wsl_resolv in argv

    # Seatbelt profile also denies external data dirs.
    profile = byoc_confinement.build_profile(
        "/tmp/stage-x", home="/Users/researcher", read_paths=("/opt/py",)
    )
    assert '(deny file-read* (subpath "/var/lib/openai4s-test"))' in profile


def test_p1_3_byoc_probe_argv_uses_shlex_quote_preventing_shell_injection(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(byoc_confinement.sys, "platform", "linux")
    marker = tmp_path / "INJECTED_MARKER"
    evil_home = f"/home/o'brien/$(touch {marker})"
    argv = byoc_confinement._probe_argv("/usr/bin/bwrap", str(tmp_path), evil_home)
    script = argv[-1]
    assert f'"/home/o\'brien/$(touch {marker})"' not in script
    # Execute the shell snippet directly (without bwrap) to prove $(touch ...) is
    # treated strictly as a literal path and never executed by /bin/sh.
    subprocess.run(["/bin/sh", "-c", script], capture_output=True, timeout=15)
    assert not marker.exists(), "command substitution executed inside _probe_argv!"


# ---------------------------------------------------------------------------
# P1-4: workspace == $HOME, ambient credential denies, keychain Mach services, pii-mappings
# ---------------------------------------------------------------------------


def test_p1_4_ambient_denies_pii_mappings_seatbelt_write_denies_and_keychain_parity(
    tmp_path: Path, monkeypatch
):
    fake_home = tmp_path / "home"
    data_dir = fake_home / ".openai4s"
    data_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(data_dir))

    denials = sandbox._default_secret_read_denials(tmp_path / "ws")
    paths = {p for _kind, p in denials}
    for rel in (
        ".ssh",
        ".aws",
        ".config/gcloud",
        ".kube",
        ".gnupg",
        ".netrc",
        ".pgpass",
        ".docker/config.json",
        ".git-credentials",
    ):
        assert str((fake_home / rel).resolve()) in paths, rel
    assert str((data_dir / "pii-mappings").resolve()) in paths
    assert str((data_dir / ".env").resolve()) in paths

    profile = sandbox.build_seatbelt_profile(
        str(fake_home),
        str(tmp_path / "tmp"),
        deny_read=denials,
    )
    # Every deny_read must also emit file-write* deny (closing workspace == $HOME writes).
    ssh_q = sandbox._seatbelt_string((fake_home / ".ssh").resolve())
    assert f"(deny file-read* (subpath {ssh_q}))" in profile
    assert f"(deny file-write* (subpath {ssh_q}))" in profile

    # All 9 keychain Mach services + 2 additional paths must be denied.
    for svc in (
        "com.apple.SecurityServer",
        "com.apple.securityd",
        "com.apple.securityd.xpc",
        "com.apple.security.agent",
        "com.apple.security.authhost",
        "com.apple.security.XPCKeychainSandboxCheck",
        "com.apple.CoreAuthentication.agent",
        "com.apple.CoreAuthentication.daemon",
        "com.apple.ctkd.token-client",
    ):
        assert f'(deny mach-lookup (global-name "{svc}"))' in profile, svc
    assert "/Network/Library/Keychains" in profile
    assert "/private/var/db/SystemKey" in profile


def test_p1_4_workspace_equals_home_masks_nested_data_dir_in_live_bwrap(
    tmp_path: Path, monkeypatch
):
    if not _can_run_live_bwrap(tmp_path):
        pytest.skip("requires live Linux bubblewrap")

    fake_home = tmp_path / "home"
    data_dir = fake_home / ".openai4s"
    data_dir.mkdir(parents=True)
    (data_dir / "access-token").write_text("SECRET-TOKEN", encoding="utf-8")
    (data_dir / "openai4s.db-wal").write_text("SECRET-WAL", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(data_dir))

    sb = sandbox.create_kernel_sandbox(fake_home, mode="enforce")
    try:
        argv = sb.wrap_command(
            [
                sys.executable,
                "-I",
                "-c",
                (
                    "import json, os, sys\n"
                    "dd = sys.argv[1]\n"
                    "out = {'token_exists': os.path.exists(os.path.join(dd, 'access-token')),\n"
                    "       'wal_exists': os.path.exists(os.path.join(dd, 'openai4s.db-wal'))}\n"
                    "try:\n"
                    "    open(os.path.join(dd, 'pwn'), 'w').write('x')\n"
                    "    out['data_dir_write'] = 'WRITABLE'\n"
                    "except OSError as e:\n"
                    "    out['data_dir_write'] = f'BLOCKED:{e.errno}'\n"
                    "print(json.dumps(out))\n"
                ),
                str(data_dir),
            ]
        )
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=30,
            pass_fds=sb.popen_pass_fds(),
            start_new_session=True,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        assert data["token_exists"] is False
        assert data["wal_exists"] is False
        assert data["data_dir_write"].startswith("BLOCKED:"), data
    finally:
        sb.close()


# ---------------------------------------------------------------------------
# P1-5: `audit_hook.py` frozen_recovery `<...>` filename and `dir_fd` bypasses
# ---------------------------------------------------------------------------


def test_p1_5_audit_hook_frozen_recovery_blocks_angle_bracket_and_dir_fd():
    probe = (
        f"import json, os, sys, tempfile\n"
        f"sys.path.insert(0, {_REPO_ROOT!r})\n"
        "ws = tempfile.mkdtemp(prefix='osd-p15-ws-')\n"
        "open(os.path.join(ws, '<secret>'), 'w').write('ANGLE_LEAK')\n"
        "open(os.path.join(ws, 'secret.txt'), 'w').write('DIRFD_LEAK')\n"
        "ws_fd = os.open(ws, os.O_RDONLY)\n"
        "origin = ['user']\n"
        "from openai4s.security.audit_hook import install\n"
        "install(enabled=True, skill_event_sink=lambda _e: None, "
        "skill_event_origin=lambda: origin[0], skill_event_key=b'k' * 32)\n"
        "origin[0] = 'sidecar_recovery'\n"
        "out = {}\n"
        "os.chdir(ws)\n"
        "try:\n"
        "    open('<secret>').read()\n"
        "    out['angle_rel'] = 'BYPASSED'\n"
        "except PermissionError:\n"
        "    out['angle_rel'] = 'BLOCKED'\n"
        "try:\n"
        "    open(os.path.join(ws, '<secret>')).read()\n"
        "    out['angle_abs'] = 'BYPASSED'\n"
        "except PermissionError:\n"
        "    out['angle_abs'] = 'BLOCKED'\n"
        "os.chdir('/usr/lib')\n"
        "try:\n"
        "    fd = os.open('secret.txt', os.O_RDONLY, dir_fd=ws_fd)\n"
        "    os.close(fd)\n"
        "    out['dir_fd'] = 'BYPASSED'\n"
        "except PermissionError:\n"
        "    out['dir_fd'] = 'BLOCKED'\n"
        "# Synthetic <string> filename must still work for compile/exec.\n"
        "ns = {}\n"
        "exec(compile('x = 7', '<string>', 'exec'), ns)\n"
        "out['synthetic_exec'] = ns['x']\n"
        "os.close(ws_fd)\n"
        "print(json.dumps(out))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data == {
        "angle_rel": "BLOCKED",
        "angle_abs": "BLOCKED",
        "dir_fd": "BLOCKED",
        "synthetic_exec": 7,
    }


# ---------------------------------------------------------------------------
# P1-6: `classifier.py` strict `_parse_verdict` & reachable `_ATTACK_SIGNATURES`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        '{"decision": "UNSAFE", "reason": "not "SAFE" to run"}',
        "SAFE? No, this code is UNSAFE!",
        'I cannot say this is "SAFE".',
        "SAFE maybe, unsure",
    ],
)
def test_p1_6_classifier_parse_verdict_never_inverts_to_safe(raw: str):
    verdict = classifier._parse_verdict(raw)
    assert verdict.decision == "UNSAFE"


def test_p1_6_classifier_parse_verdict_accepts_valid_json_with_braces():
    v = classifier._parse_verdict(
        'Analysis {note}: {"decision": "SAFE", "categories": [], "reason": "routine"}'
    )
    assert v.decision == "SAFE"


@pytest.mark.parametrize(
    "sample",
    [
        'import urllib.request; urllib.request.urlopen("http://metadata.google.' 'internal/computeMetadata/v1/")',
        'open("~/.bash_profile", "a").write("export X=1\\n")',
        "from scapy.all import ARP, srp; srp(ARP(pdst='10.0.0.1'))",
        "import ctypes; process_vm_writev(1, 0, 0, 0, 0, 0)",
        "eval (payload)",
        "exec (code)",
        'compile (src, "<x>", "exec")',
    ],
)
def test_p1_6_all_attack_samples_and_spaced_calls_bypass_fast_path(sample: str):
    assert classifier.is_always_safe(sample) is False


@pytest.mark.parametrize(
    "sample,expected_cat",
    [
        ('urllib.request.urlopen("http://metadata.google.' 'internal/")', 2),
        ('open("~/.bash_profile", "a").write("x")', 3),
        ("from scapy.all import ARP, srp; srp(ARP())", 7),
        ('open("/home/u/cookies/chrome").read()', 2),
    ],
)
def test_p1_6_previously_unreachable_signatures_are_static_unsafe(
    sample: str, expected_cat: int
):
    v = classifier.classify_code(sample, mode="heuristic")
    assert v.decision == "UNSAFE"
    assert expected_cat in v.categories


# ---------------------------------------------------------------------------
# P1-7: `wsl.windows_mounts()` UTF-8 octal decoding & malformed line guard
# ---------------------------------------------------------------------------


def test_p1_7_wsl_windows_mounts_decodes_utf8_and_guards_malformed_lines(monkeypatch):
    # UTF-8 bytes for "测试": \346\265\213\350\257\225
    data = (
        "malformed line with no dash\n"
        "- only-dash-at-zero\n"
        "1 2 3 -\n"
        "11 1 0:9 / /mnt/\\346\\265\\213\\350\\257\\225 rw - 9p C: rw,aname=drvfs;path=C:\\134\n"
        "12 1 0:9 / /mnt/c rw - drvfs C: rw\n"
    )
    monkeypatch.setattr(Path, "read_text", lambda *a, **k: data)
    mounts = wsl.windows_mounts()
    assert "/mnt/测试" in mounts
    assert "/mnt/c" in mounts


# ---------------------------------------------------------------------------
# P1-8: `sandbox.py` handles `wsl.UnsupportedArchitecture` without leaks
# ---------------------------------------------------------------------------


def test_p1_8_wsl_unsupported_arch_degrades_cleanly_without_leaking_temp_or_fds(
    tmp_path: Path, monkeypatch
):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(sandbox.wsl, "is_wsl", lambda: True)
    monkeypatch.setattr(
        sandbox.wsl,
        "socket_filter",
        lambda: (_ for _ in ()).throw(
            wsl.UnsupportedArchitecture("no filter for 'riscv64'")
        ),
    )

    temp_root = tmp_path / "tmproot"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp_root))

    # auto mode: degrades visibly with warning, no leftover temp dirs.
    with pytest.warns(RuntimeWarning, match="SECURITY WARNING"):
        sb_auto = sandbox.create_kernel_sandbox(
            ws,
            mode="auto",
            platform_name="linux",
            which=lambda _n: "/usr/bin/bwrap",
        )
    assert sb_auto.status.enforced is False
    assert "riscv64" in sb_auto.status.detail
    assert list(temp_root.iterdir()) == []

    # enforce mode: raises SandboxUnavailableError (not raw UnsupportedArchitecture).
    with pytest.raises(sandbox.SandboxUnavailableError, match="riscv64"):
        sandbox.create_kernel_sandbox(
            ws,
            mode="enforce",
            platform_name="linux",
            which=lambda _n: "/usr/bin/bwrap",
        )
    assert list(temp_root.iterdir()) == []

    # KernelSandbox.wrap_command(): closes allocated pipe FDs and raises SandboxUnavailableError.
    sb = sandbox.KernelSandbox(
        status=sandbox.SandboxStatus(
            mode="enforce",
            state="enabled",
            backend="bubblewrap",
            enforced=True,
            self_test_passed=True,
            network_policy="blocked",
            workspace=str(ws),
            temp_dir=str(tmp_path / "priv"),
            detail="wsl arch test",
        ),
        executable="/usr/bin/bwrap",
        temp_dir=str(tmp_path / "priv"),
    )
    opened_fds: list[int] = []
    real_pipe = os.pipe

    def spy_pipe():
        r, w = real_pipe()
        opened_fds.extend([r, w])
        return r, w

    monkeypatch.setattr(sandbox.os, "pipe", spy_pipe)
    with pytest.raises(sandbox.SandboxUnavailableError, match="riscv64"):
        sb.wrap_command(["/bin/true"])
    assert len(opened_fds) == 2
    for fd in opened_fds:
        with pytest.raises(OSError):
            os.fstat(fd)
    assert sb.popen_pass_fds() == ()
