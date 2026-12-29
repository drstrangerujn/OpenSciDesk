"""Tests for on-demand host directory access and zero-restart hot package overlays."""

from __future__ import annotations

import base64
import hashlib
import shutil
import sys
import tempfile
import threading
import zipfile
from pathlib import Path

import pytest

from openai4s.artifact_paths import ignored_artifact_path
from openai4s.config import Config, LLMConfig
from openai4s.permissions import broker
from openai4s.project_folders import ProjectFolderError
from openai4s.server import gateway as gateway_mod


class _Hub:
    def emitter(self, _rid):
        return lambda _event: None

    def broadcast(self, _rid, _event):
        return None


def _build_offline_wheel(target_dir: Path, name: str = "osd_hot_demo", version: str = "0.2.0") -> Path:
    whl_path = target_dir / f"{name}-{version}-py3-none-any.whl"
    dist_info = f"{name}-{version}.dist-info"
    files = {
        f"{name}/__init__.py": f'VERSION = "{version}"\ndef greet(x):\n    return f"hi:{{x}}"\n'.encode("utf-8"),
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {name.replace('_', '-')}\nVersion: {version}\n".encode("utf-8")
        ),
        f"{dist_info}/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: osd-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
    }
    record_lines = []
    for rel, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii").rstrip("=")
        record_lines.append(f"{rel},sha256={digest},{len(data)}")
    record_lines.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = ("\n".join(record_lines) + "\n").encode("utf-8")
    with zipfile.ZipFile(whl_path, "w") as zf:
        for rel, data in files.items():
            zf.writestr(rel, data)
    return whl_path


def test_request_host_access_blocks_secrets_team_mode_and_enforces_inode_pin(
    tmp_path: Path, monkeypatch
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    outside = tmp_path / "host_study"
    outside.mkdir()
    (outside / "cohort.tsv").write_text("id\tscore\ns1\t1.5\n", encoding="utf-8")
    (outside / "sub").mkdir()
    (outside / "sub" / "notes.txt").write_text("ok\n", encoding="utf-8")

    monkeypatch.setenv("OPENAI4S_PROJECT_ROOTS", str(tmp_path))

    cfg = Config(
        host="127.0.0.1",
        data_dir=data_dir,
        llm=LLMConfig(provider="deepseek", api_key="test-key"),
    )
    runner = gateway_mod.SessionRunner(cfg, _Hub())
    try:
        project = runner.store.create_project(name="p", description="", context="")
        pid = project["project_id"] if isinstance(project, dict) else project
        fid = runner.create_session(pid)
        st = runner._state(fid, pid)
        disp = runner._ensure_runtime(st)

        # 1. Secret directory is blocked BEFORE even opening a human prompt
        prompts_seen: list[dict] = []

        def channel(payload):
            if payload.get("type") == "await_permission":
                prompts_seen.append(payload)
                threading.Timer(
                    0.01,
                    lambda: broker().resolve(payload["decision_id"], allow=True, scope="once"),
                ).start()

        broker().register_channel(fid, channel, store=runner.store)
        try:
            secret_res = disp("request_host_access", [{"path": str(tmp_path / ".ssh"), "reason": "bad"}])
            assert "error" in secret_res and "Permission denied" in secret_res["error"]
            assert prompts_seen == []

            # 2. Unapproved directory cannot be imported
            with disp.bind_artifact_receipt_scope():
                with pytest.raises(PermissionError, match="has not been approved"):
                    disp(
                        "host_import_file",
                        [{"directory": str(outside), "source_path": "cohort.tsv"}],
                    )

            # 3. Valid directory prompts with dangerous=True, approves, and imports safely
            granted = disp("request_host_access", [{"path": str(outside), "reason": "read cohort"}])
            assert granted["ok"] is True
            assert len(prompts_seen) == 1
            assert prompts_seen[0]["dangerous"] is True

            with disp.bind_artifact_receipt_scope() as receipts:
                imported = disp(
                    "host_import_file",
                    [{"directory": str(outside), "source_path": "cohort.tsv"}],
                )
            assert imported["path"] == "host-inputs/cohort.tsv"
            assert imported["bytes"] == len("id\tscore\ns1\t1.5\n")
            assert len(receipts) == 1
            assert (st.workspace / "host-inputs" / "cohort.tsv").read_text(encoding="utf-8") == "id\tscore\ns1\t1.5\n"

            # 4. Symlink pointing to approved directory is refused
            link_dir = tmp_path / "link_study"
            link_dir.symlink_to(outside)
            with disp.bind_artifact_receipt_scope():
                with pytest.raises(PermissionError, match="symlinks"):
                    disp(
                        "host_import_file",
                        [{"directory": str(link_dir), "source_path": "cohort.tsv"}],
                    )

            # 5. Recreating the granted directory (changing inode) invalidates the grant
            recreated = tmp_path / "host_study_old"
            outside.rename(recreated)
            outside.mkdir()
            (outside / "cohort.tsv").write_text("swapped\n", encoding="utf-8")
            with disp.bind_artifact_receipt_scope():
                with pytest.raises(PermissionError, match="identity changed"):
                    disp(
                        "host_import_file",
                        [{"directory": str(outside), "source_path": "cohort.tsv"}],
                    )
        finally:
            broker().unregister_channel(fid)

        # 6. Team mode and non-loopback binds refuse arbitrary host directory access,
        # while single-owner loopback behind trusted_proxy_origins stays allowed
        disp.cfg = Config(host="127.0.0.1", data_dir=data_dir, team_mode=True)
        with pytest.raises(ProjectFolderError):
            disp._m_request_host_access({"path": str(outside)})

        disp.cfg = Config(host="0.0.0.0", data_dir=data_dir, team_mode=False)
        with pytest.raises(ProjectFolderError):
            disp._m_request_host_access({"path": str(outside)})

        disp.cfg = Config(
            host="127.0.0.1",
            data_dir=data_dir,
            team_mode=False,
            trusted_proxy_origins=("https://bench.example",),
        )
        proxied_grant = disp._m_request_host_access({"path": str(outside), "reason": "single-owner tunnel"})
        assert proxied_grant["ok"] is True
        with disp.bind_artifact_receipt_scope():
            proxied_import = disp(
                "host_import_file",
                [{"directory": str(outside), "source_path": "cohort.tsv"}],
            )
        assert proxied_import["path"].startswith("host-inputs/")
    finally:
        runner.close()


def test_hot_package_install_preserves_kernel_pid_variables_and_rolls_back(tmp_path: Path):
    from openscidesk.conda_isolation import install_hot_overlay

    short_dir = Path(tempfile.mkdtemp(prefix="osdwhl-", dir="/tmp"))
    whl_path = _build_offline_wheel(short_dir)

    data_dir = tmp_path / "data"
    cfg = Config(
        host="127.0.0.1",
        data_dir=data_dir,
        llm=LLMConfig(provider="deepseek", api_key="test-key"),
    )
    runner = gateway_mod.SessionRunner(cfg, _Hub())
    try:
        project = runner.store.create_project(name="p", description="", context="")
        pid = project["project_id"] if isinstance(project, dict) else project
        fid = runner.create_session(pid)
        st = runner._state(fid, pid)

        # Start live Python kernel with sentinel variable and PID
        runner._ensure_kernel(st)
        py_kernel = st.kernels.kernel("python")
        assert py_kernel is not None
        first = py_kernel.execute(
            'import os\nKEEP_ME = "sentinel-ok"\nPID0 = os.getpid()\nprint(PID0)',
            origin="agent",
        )
        assert not first.get("error"), first
        pid0 = first["stdout"].strip()

        # Hot-install wheel WITHOUT restarting kernel or hitting network;
        # mutating manage_packages(op="install") now requires approval while
        # read-only op="list" proceeds with zero prompts.
        disp = runner._ensure_runtime(st)
        pkg_prompts: list[dict] = []

        def _approve_pkg(payload):
            if payload.get("type") == "await_permission":
                pkg_prompts.append(payload)
                threading.Timer(
                    0.01,
                    lambda: broker().resolve(payload["decision_id"], allow=True, scope="once"),
                ).start()

        broker().register_channel(fid, _approve_pkg, store=runner.store)
        try:
            res = disp(
                "manage_packages",
                [{"op": "install", "packages": [f"file://{whl_path}"], "mode": "hot", "language": "python"}],
            )
            assert len(pkg_prompts) == 1
            assert res["ok"] is True, res
            assert res["restarted"] is False
            assert res["hot_reloaded"] is True

            # Verify live kernel kept exact PID, variable, and can import new package
            second = py_kernel.execute(
                'import os, osd_hot_demo\n'
                'print(f"{os.getpid()==int(PID0)}|{KEEP_ME}|{osd_hot_demo.VERSION}|{osd_hot_demo.greet(42)}")',
                origin="agent",
            )
            assert not second.get("error"), second
            assert second["stdout"].strip() == "True|sentinel-ok|0.2.0|hi:42"

            # Verify manage_packages(op="list") sees it without prompting & artifact capture ignores .osd_pylibs
            listed = disp("manage_packages", [{"op": "list", "language": "python"}])
            assert len(pkg_prompts) == 1
        finally:
            broker().unregister_channel(fid)
        assert listed["ok"] is True
        assert any("osd_hot_demo" in name for name in listed["packages"])
        assert ignored_artifact_path(Path(".osd_pylibs/osd_hot_demo/__init__.py"))
        snap = runner.artifacts.snapshot(st.workspace)
        assert not any(".osd_pylibs" in str(path) for path in snap)

        # Verify failed hot install cleans staging and preserves existing overlay files
        marker = st.workspace / ".osd_pylibs" / "existing_marker.txt"
        marker.write_text("keep-me", encoding="utf-8")
        failed = install_hot_overlay(
            st.workspace,
            ["file:///tmp/osd-missing-0.0.1-py3-none-any.whl"],
            language="python",
            python_exe=sys.executable,
            timeout=15,
        )
        assert failed["ok"] is False
        assert marker.read_text(encoding="utf-8") == "keep-me"
        assert not list(st.workspace.glob(".osd_pylibs.staging.*"))
    finally:
        runner.close()
        shutil.rmtree(short_dir, ignore_errors=True)
