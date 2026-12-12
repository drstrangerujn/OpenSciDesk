"""Regression coverage for the slim desktop runtime and compute setup."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import sysconfig
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s import doctor
from openai4s.compute import registry
from openai4s.kernel import environments, preinstall, r_kernel, readiness
from openai4s.security import sandbox
from openai4s.server import gateway, response_schema
from openai4s.server.response_capture import load as load_response_schemas
from openai4s.store import Store
from openscidesk import cli
from openscidesk.compute import routes, ssh_setup
from scripts.export_public_release import export_public_release


@pytest.fixture
def slim_runtime(monkeypatch):
    monkeypatch.setenv("OPENSCIDESK_SLIM_RUNTIME", "1")
    monkeypatch.setattr(environments, "discover_environments", lambda: [])
    monkeypatch.setattr(r_kernel, "resolve_r_interpreter", lambda *_: None)


def test_slim_runtime_without_conda_or_r_matches_frozen_schema(slim_runtime):
    result = readiness.standard_profile_readiness(enabled=True)
    assert result["ready"] is True
    assert result["requirements_digest"].startswith("sha256:")
    python, r = result["environments"]
    assert python["present"] and python["state"] == "ready"
    assert not r["present"] and r["issue"] == "optional_r_not_installed"
    schema = load_response_schemas()["routes"]["GET /environments/status [ok]"][
        "schema"
    ]
    assert (
        response_schema.validate(
            result, schema["properties"]["standard_profile_readiness"]
        )
        == []
    )
    with pytest.raises(RuntimeError, match=r"openscidesk setup.*Rscript is on PATH"):
        r_kernel.spawn_r_kernel()


def test_slim_runtime_prefers_ready_full_profile(monkeypatch, tmp_path, slim_runtime):
    required = readiness.load_standard_profile_requirements()
    monkeypatch.setattr(
        environments, "standard_generation_layout_is_safe", lambda: True
    )
    monkeypatch.setattr(
        environments,
        "discover_environments",
        lambda: [
            SimpleNamespace(
                name="python", language="python", python=sys.executable, root=tmp_path
            ),
            SimpleNamespace(name="r", language="r", rscript="Rscript", root=tmp_path),
        ],
    )
    monkeypatch.setattr(
        readiness.pkgscan,
        "collect_packages",
        lambda _, language: required[language],
    )
    full = readiness.standard_profile_readiness(enabled=True)
    assert full["ready"] is True
    assert [row["required_package_count"] for row in full["environments"]] == [
        len(required["python"]),
        len(required["r"]),
    ]


def test_slim_runtime_preserves_injected_strict_checks(slim_runtime):
    assert not readiness.standard_profile_readiness(enabled=True, discover=lambda: [])[
        "ready"
    ]
    assert not readiness.standard_profile_readiness(
        enabled=True,
        scan_packages=lambda *args, **kwargs: set(),
    )["ready"]


def test_slim_runtime_fails_closed_for_manifest_or_python(
    monkeypatch, tmp_path, slim_runtime
):
    missing = readiness.standard_profile_readiness(enabled=True, specs_dir=tmp_path)
    assert missing["reason"] == "manifest_unavailable"
    monkeypatch.setattr(sys, "executable", str(tmp_path / "missing-python"))
    no_python = readiness.standard_profile_readiness(enabled=True)
    assert no_python["reason"] == "python_runtime_unavailable"
    assert no_python["ready"] is False


@pytest.mark.parametrize("runtime_fails", [False, True])
def test_osd_only_doctor_requires_the_runtime(
    monkeypatch,
    tmp_path,
    capsys,
    slim_runtime,
    runtime_fails,
):
    for key, default in cli._LAUNCH_DEFAULTS.items():
        monkeypatch.setenv(key, os.environ.get(key, default))
    if runtime_fails:
        monkeypatch.setattr(
            doctor, "_runtime", lambda _: doctor.Check("runtime", doctor.FAIL, "broken")
        )
    monkeypatch.setattr(
        doctor,
        "_CHECKS",
        (
            ("model", lambda _: doctor.Check("model", doctor.FAIL, "unconfigured")),
            ("runtime", doctor._runtime),
        ),
    )
    assert cli.main(["doctor", "--osd-only", "--data-dir", str(tmp_path)]) == (
        2 if runtime_fails else 0
    )
    assert ("[FAIL] runtime" in capsys.readouterr().out) is runtime_fails


def _user_site(base: Path) -> Path:
    return Path(
        sysconfig.get_path(
            "purelib",
            scheme=sysconfig.get_preferred_scheme("user"),
            vars={"userbase": str(base)},
        )
    )


def test_real_bubblewrap_reads_desktop_runtime_and_hides_secrets(monkeypatch, tmp_path):
    bwrap = shutil.which("bwrap")
    if sys.platform != "linux" or not bwrap:
        pytest.skip("bubblewrap is unavailable")
    namespaces = subprocess.run(
        [
            bwrap,
            "--unshare-ipc",
            "--unshare-uts",
            "--unshare-net",
            "--ro-bind",
            "/",
            "/",
            "/bin/true",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if namespaces.returncode and sandbox._globally_unavailable(namespaces.stderr):
        pytest.skip(namespaces.stderr.strip())
    assert namespaces.returncode == 0, namespaces.stderr

    data = tmp_path / "data"
    app = data / "app" / "OpenSciDesk-test" / "src"
    pysite = data / "pysite"
    user_site = _user_site(pysite)
    workspace = data / "workspaces" / "session"
    for path in (
        app,
        user_site,
        workspace,
        data / "logs",
        data / ".ssh",
        data / "chatgpt-plan",
    ):
        path.mkdir(parents=True)
    for name in (
        "access-token",
        "bootstrap-secret",
        "openai4s.db",
        "logs/app.log",
        ".ssh/id_ed25519",
        "chatgpt-plan/auth.json",
    ):
        (data / name).write_text("private test fixture", encoding="utf-8")
    (app / "app_mod.py").write_text("VALUE = 'app'\n", encoding="utf-8")
    (user_site / "pysite_mod.py").write_text("VALUE = 'pysite'\n", encoding="utf-8")
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(data))
    monkeypatch.setenv("PYTHONUSERBASE", str(pysite))
    code = """
import site
import sys
from pathlib import Path

# The test venv can disable automatic user-site loading. The desktop Python
# enables it, and both must be able to read the same PYTHONUSERBASE path.
if site.ENABLE_USER_SITE is False:
    sys.path.append(site.getusersitepackages())
import app_mod
import pysite_mod
assert (app_mod.VALUE, pysite_mod.VALUE) == ('app', 'pysite')
private = ('access-token', 'bootstrap-secret', 'openai4s.db',
           'logs', '.ssh', 'chatgpt-plan')
for name in private:
    assert not (Path(sys.argv[1]) / name).exists(), name
for name in ('access-token', 'openai4s.db'):
    try:
        (Path(sys.argv[1]) / name).read_bytes()
    except FileNotFoundError:
        pass
    else:
        raise AssertionError(name)
for mod in (app_mod, pysite_mod):
    try:
        Path(mod.__file__).write_text('overwrite')
    except OSError:
        pass
    else:
        raise AssertionError(mod.__file__)
"""
    worker = sandbox.create_kernel_sandbox(workspace, mode="enforce")
    try:
        assert worker.status.backend == "bubblewrap" and worker.status.enforced
        argv = worker.wrap_command([sys.executable, "-c", code, str(data)])
        result = subprocess.run(
            argv,
            env={**os.environ, "PYTHONPATH": str(app)},
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=15,
            pass_fds=worker.popen_pass_fds(),
        )
        assert result.returncode == 0, result.stderr
    finally:
        worker.close()


def test_seatbelt_profile_reads_desktop_runtime_under_read_isolation(
    monkeypatch, tmp_path
):
    data = tmp_path / "data"
    workspace = data / "workspace"
    app = data / "app"
    custom_site = data / "custom-python-site"
    for path in (workspace, app, custom_site):
        path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(data))
    monkeypatch.setenv("PYTHONUSERBASE", str(custom_site))
    profile = sandbox.build_seatbelt_profile(
        workspace,
        tmp_path / "temp",
        read_isolation=sandbox.KernelReadIsolation((data,)),
        deny_read=sandbox._default_secret_read_denials(workspace),
    )
    for path in (app, custom_site):
        assert f'(allow file-read* (literal "{path}") (subpath "{path}"))' in profile
        assert f'(subpath "{path}")' not in profile.split("(deny file-read*")[0]
    for name in ("access-token", "openai4s.db", "chatgpt-plan", "logs", ".ssh"):
        assert str(data / name) in profile


def test_data_mask_keeps_custom_runtime_paths_and_rejects_private_paths(
    monkeypatch, tmp_path
):
    data = tmp_path / "data"
    workspace = data / "workspace"
    source = data / "custom-app"
    site_dir = data / "custom-site"
    private = data / "logs"
    for path in (workspace, source, site_dir, private):
        path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(data))
    monkeypatch.setenv("PYTHONUSERBASE", str(site_dir))
    monkeypatch.setattr(
        sandbox, "__file__", str(source / "openai4s/security/sandbox.py")
    )
    _, allowed = sandbox._masked_data_dir_isolation(workspace)
    assert {str(source), str(site_dir)} <= set(allowed)
    monkeypatch.setenv("PYTHONUSERBASE", str(private))
    _, allowed = sandbox._masked_data_dir_isolation(workspace)
    assert str(private) not in allowed


def test_installed_report_detects_new_user_site_and_all_presets(monkeypatch, tmp_path):
    from site import getusersitepackages

    # Prime site before changing PYTHONUSERBASE, as happens in a live process.
    getusersitepackages()
    pysite = tmp_path / "pysite"
    monkeypatch.setenv("PYTHONUSERBASE", str(pysite))
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(
        preinstall,
        "OPTIONAL_PACKAGES",
        [
            *preinstall.OPTIONAL_PACKAGES,
            {"name": "osd-slim-test-package", "import": "osd_slim_test_package"},
        ],
    )
    user_site = _user_site(pysite)
    preinstall._ensure_user_site_on_path()
    assert str(user_site) not in sys.path
    user_site.mkdir(parents=True)
    (user_site / "osd_slim_test_package.py").write_text("VALUE = 1\n", encoding="utf-8")
    dist = user_site / "osd_slim_test_package-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Name: osd-slim-test-package\nVersion: 1.0\n", encoding="utf-8"
    )

    report = {row["name"]: row for row in preinstall.installed_report()}
    assert {
        "numpy",
        "pandas",
        "scipy",
        "matplotlib",
        "seaborn",
        "statsmodels",
        "scanpy",
        "anndata",
        "leidenalg",
        "igraph",
        "pydeseq2",
        "umap-learn",
        "scikit-learn",
        "plotly",
        "networkx",
        "rdkit",
        "biopython",
    } <= report.keys()
    assert report["osd-slim-test-package"]["installed"] is True
    assert report["osd-slim-test-package"]["version"] == "1.0"
    preinstall._ensure_user_site_on_path()
    assert sys.path.count(str(user_site)) == 1


@pytest.mark.parametrize(
    "malformed_tail",
    [
        "",
        "# >>> OpenSciDesk managed: second\n# <<< OpenSciDesk managed: second\n",
        "# <<< OpenSciDesk managed: second\n",
    ],
)
def test_malformed_ssh_block_preserves_manual_config(tmp_path, malformed_tail):
    config = tmp_path / "config"
    original = (
        "# >>> OpenSciDesk managed: broken\nHost broken\n"
        "Host manual\n  HostName manual.example\n" + malformed_tail
    )
    config.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError, match="OpenSciDesk SSH config"):
        ssh_setup.upsert_ssh_host(
            alias="new", hostname="server.example", user="u", ssh_dir=tmp_path
        )
    with pytest.raises(ValueError, match="OpenSciDesk SSH config"):
        ssh_setup.remove_managed_ssh_host("broken", ssh_dir=tmp_path)
    assert config.read_text("utf-8") == original
    assert not (tmp_path / "config.openscidesk.bak").exists()


def test_ssh_config_backup_and_quoted_identity(tmp_path):
    config = tmp_path / "config"
    original = b"Host Manual\r\n  HostName manual.example\r\n"
    config.write_bytes(original)
    with pytest.raises(ValueError, match="manual ~/.ssh/config"):
        ssh_setup.upsert_ssh_host(
            alias="manual", hostname="server.example", user="u", ssh_dir=tmp_path
        )
    ssh_setup.upsert_ssh_host(
        alias="custom",
        hostname="server.example",
        user="u",
        ssh_dir=tmp_path,
        identity_file="~/.ssh/keys with spaces/lab",
    )
    assert 'IdentityFile "~/.ssh/keys with spaces/lab"' in config.read_text("utf-8")
    backup = tmp_path / "config.openscidesk.bak"
    assert backup.read_bytes() == original
    if os.name == "posix":
        assert backup.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "public_contents",
    [
        b"unknown dGVzdA==\n",
        b"ssh-ed25519\n",
        b"ssh-ed25519 not*base64\n",
        b"ssh-ed25519 dGVzdA== can't-use\n",
        b"ssh-ed25519 dGVzdA==\x00\n",
        b"ssh-ed25519 dGVzdA==\nssh-rsa dGVzdA==\n",
        b"ssh-ed25519\tdGVzdA==\n",
    ],
)
def test_invalid_public_key_is_ignored(tmp_path, public_contents):
    (tmp_path / "id_ed25519.pub").write_bytes(public_contents)
    result = ssh_setup.read_or_create_ssh_key(tmp_path)
    assert result["has_key"] is False and result["install_command"] is None


def test_custom_ssh_identity_never_falls_back_to_default(tmp_path):
    (tmp_path / "id_ed25519.pub").write_text(
        "ssh-ed25519 dGVzdA== default\n", encoding="utf-8"
    )
    custom = "custom key"
    pub = tmp_path / f"{custom}.pub"

    def assert_missing():
        result = ssh_setup.read_or_create_ssh_key(
            tmp_path, create=True, identity_file=custom
        )
        assert result["has_key"] is False and result["missing_public_key"] is True
        assert result["custom_identity_file"] == str(tmp_path / custom)

    assert_missing()
    pub.mkdir()
    assert_missing()
    pub.rmdir()
    pub.symlink_to(pub)
    assert_missing()
    pub.unlink()
    pub.write_text("ssh-rsa dGVzdA== custom\n", encoding="utf-8")
    result = ssh_setup.read_or_create_ssh_key(tmp_path, identity_file=custom)
    assert result["has_key"] is True
    assert result["public_key"] == "ssh-rsa dGVzdA== custom"
    assert result["fingerprint"].startswith("SHA256:")
    assert result["public_key"] in result["install_command"]


@pytest.fixture
def compute_route(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        routes.team_policy, "may_change_instance_config", lambda _: True
    )
    monkeypatch.setattr(gateway, "_REMOTE_COMPUTE_CACHE", {})
    cfg = SimpleNamespace(data_dir=tmp_path / "data")
    store = Store(cfg.data_dir / "openai4s.db")

    def call(method, path, *, query=None, body=None):
        responses = []
        handler = SimpleNamespace(
            _json=lambda payload, status: responses.append((status, payload)),
            _body=lambda: body or {},
        )
        assert routes.handle(handler, method, path, query or {}, cfg, store, None)
        [(status, payload)] = responses
        assert status == 200, payload
        return payload

    yield call, cfg, store
    store.close()


@pytest.mark.stubbed_backend
def test_ssh_routes_clear_cache_and_delete_runbook(monkeypatch, compute_route):
    call, cfg, store = compute_route
    cache = gateway._REMOTE_COMPUTE_CACHE
    alias = "lab"
    provider = f"ssh:{alias}"
    cache[alias] = {"reachable": True}
    call(
        "POST",
        "/ssh-hosts",
        body={
            "alias": alias,
            "hostname": "lab.example",
            "user": "alice",
            "test": False,
        },
    )
    assert alias not in cache
    cache[alias] = {"reachable": True}
    monkeypatch.setattr(routes, "test_ssh_host", lambda *_a, **_kw: {"ok": True})
    call("POST", "/ssh-hosts/test", body={"alias": alias})
    assert alias not in cache

    routes.compute_details(store, provider, mode="update", memory_md="persistent notes")
    registry.add_host(alias, data_dir=cfg.data_dir)
    cache[alias] = {"reachable": True}
    assert [row["alias"] for row in call("GET", "/ssh-hosts")["hosts"]] == [alias]
    deleted = call("DELETE", "/ssh-hosts", query={"alias": [alias]})
    assert (
        deleted["removed_config"]
        and deleted["removed_registry"]
        and deleted["removed_runbook"]
    )
    assert alias not in cache
    assert deleted["hosts"] == deleted["runbooks"] == []
    assert call("GET", "/ssh-hosts") == {"hosts": [], "runbooks": []}
    assert not call("DELETE", "/ssh-hosts", query={"alias": [alias]})["removed_runbook"]


def test_get_ssh_key_uses_custom_identity(compute_route, tmp_path):
    call, _, _ = compute_route
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "custom.pub").write_text("ssh-rsa dGVzdA== chosen\n", encoding="utf-8")
    payload = call("GET", "/ssh-key", query={"identity_file": ["custom"]})
    assert payload["public_key"].endswith(" chosen")
    assert payload["custom_identity_file"] == str(ssh_dir / "custom")


def test_gpu_count_zero_clears_previous_registry_metadata(tmp_path):
    registry.add_host("lab", gpus="2× GPU", gpu_count=2, data_dir=tmp_path)
    registry.add_host("lab", label="Lab", data_dir=tmp_path)
    assert registry.get_host("lab", tmp_path)["gpu_count"] == 2
    registry.add_host("lab", gpus=None, gpu_count=0, data_dir=tmp_path)
    row = registry.get_host("lab", tmp_path)
    assert row["gpu_count"] == 0 and row["gpus"] is None


@pytest.mark.parametrize(
    "gpu_lines, expected", [("", None), ("GPU One\n\nGPU Two\n", "2× GPU One")]
)
def test_probe_remote_gpu_ignores_ssh_banners(monkeypatch, gpu_lines, expected):
    def run(cmd, **_kwargs):
        assert "printf '__OSD_GPU_BEGIN__\\n'" in cmd[-1]
        assert "printf '__OSD_GPU_END__\\n'" in cmd[-1]
        return SimpleNamespace(
            returncode=0,
            stdout=f"Welcome!\n__OSD_GPU_BEGIN__\n{gpu_lines}__OSD_GPU_END__\nGoodbye!\n",
        )

    monkeypatch.setattr(subprocess, "run", run)
    assert gateway._probe_remote_gpu("lab") == {
        "reachable": True,
        "gpu_count": 2 if expected else 0,
        "gpus": expected,
    }


def test_remote_compute_view_uses_current_cpu_only_probe(monkeypatch, tmp_path):
    registry.add_host("lab", gpus="2× GPU", gpu_count=2, data_dir=tmp_path)
    monkeypatch.setattr(gateway, "_REMOTE_COMPUTE_CACHE", {})
    monkeypatch.setattr(gateway, "_ssh_config_aliases", lambda: [])
    monkeypatch.setattr(
        gateway,
        "_probe_remote_gpu",
        lambda _: {
            "reachable": True,
            "gpu_count": 0,
            "gpus": None,
        },
    )
    [row] = gateway._remote_compute_info(tmp_path)["hosts"]
    assert row["reachable"] is True and row["gpus"] is None and row["gpu_count"] == 0


@pytest.mark.parametrize(
    "target", ["root", "home", "source", "ancestor", "inside", "symlink"]
)
def test_public_export_rejects_unsafe_dir_before_any_deletion(
    monkeypatch, tmp_path, target
):
    root = tmp_path / "projects" / "source"
    root.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(root, target_is_directory=True)
    out = {
        "root": Path("/"),
        "home": Path.home(),
        "source": root,
        "ancestor": root.parent,
        "inside": root / "export",
        "symlink": link,
    }[target]
    monkeypatch.setattr(
        shutil, "rmtree", lambda *_: pytest.fail("attempted to delete unsafe output")
    )
    with pytest.raises(ValueError, match="Unsafe public release output directory"):
        export_public_release(
            source_root=root,
            out_dir=out,
            version="test",
            author_name="Test",
            author_email="test@example.com",
        )


@pytest.mark.parametrize("launcher_kind", ["shell", "elf", "elf-with-home-path"])
def test_verify_linux_scans_only_text_launchers(monkeypatch, tmp_path, launcher_kind):
    from scripts.desktop import verify_bundles as verify

    if not shutil.which("file") or (
        launcher_kind != "shell" and sys.platform != "linux"
    ):
        pytest.skip("requires file(1) and a native ELF fixture for the binary cases")
    app = tmp_path / "OpenSciDesk-0.0.0-linux-x86_64"
    launcher = app / "OpenSciDesk"
    for path in (
        "runtime/bin/python3",
        "bin/openscidesk",
        "install.sh",
        "uninstall.sh",
    ):
        script = app / path
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    if launcher_kind == "shell":
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    else:
        data = Path(sys.executable).read_bytes()
        if launcher_kind == "elf-with-home-path":
            data += b"\x00/root/private/build/desktop.rs\x00"
        launcher.write_bytes(data)
    launcher.chmod(0o755)
    bundle = tmp_path / f"{app.name}.tar.gz"
    with tarfile.open(bundle, "w:gz") as archive:
        archive.add(app, arcname=app.name)

    monkeypatch.setattr(verify, "openscidesk_version", lambda _: "0.0.0")
    for name in (
        "check_osd_sources",
        "check_python_scripts",
        "check_bytecode",
        "verify_runtime",
    ):
        monkeypatch.setattr(verify, name, lambda *_: None)
    scanned = []
    monkeypatch.setattr(
        verify, "check_no_secrets", lambda _root, _src, paths: scanned.extend(paths)
    )
    if launcher_kind == "elf-with-home-path":
        with pytest.raises(
            verify.BundleCheckError, match="embeds a build machine home path"
        ):
            verify.verify_linux(bundle)
    else:
        verify.verify_linux(bundle)
        names = {path.name for path in scanned}
        assert names == {"openscidesk", "install.sh"} | (
            {"OpenSciDesk"} if launcher_kind == "shell" else set()
        )


@pytest.mark.parametrize(
    "prefix", ["/Users/", "/root/", "/opt/homebrew/", "/usr/local/"]
)
def test_macos_library_validation_flags_build_machine_paths(
    monkeypatch, tmp_path, prefix
):
    from scripts.desktop import verify_bundles as verify

    binary = tmp_path / "extension.so"
    output = (
        f"{binary}:\n\t@rpath/libexample.dylib (compatibility version 1.0.0)\n"
        "\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0)\n"
    )

    def run(command, **_kwargs):
        assert command == ["otool", "-L", str(binary)]
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr(verify.subprocess, "run", run)
    verify._check_macos_library_paths(binary)
    output += f"\t{prefix}build path/libexample.dylib (compatibility version 1.0.0)\n"
    with pytest.raises(
        verify.BundleCheckError, match="links to a build machine library"
    ):
        verify._check_macos_library_paths(binary)
