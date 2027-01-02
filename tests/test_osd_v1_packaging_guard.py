"""Packaging, zero-legacy import, and built WebUI asset guards for OpenSciDesk v1.0."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from starlette.testclient import TestClient

from openscidesk import __version__
from openscidesk.v1_app import build_v1_app

_REPO_ROOT = Path(__file__).resolve().parents[1]
_OSD_PKG = _REPO_ROOT / "openscidesk"
_WEBUI_DIR = _OSD_PKG / "webui"
_FORBIDDEN_TOP_LEVEL = frozenset(
    {"openai4s", "openai4s_compute_provider", "openai4s_worker_runtime"}
)


def test_openscidesk_package_has_zero_openai4s_imports() -> None:
    """AST scan: no Python file under ``openscidesk/`` may import any legacy package."""
    offenders: list[str] = []
    for path in sorted(_OSD_PKG.rglob("*.py")):
        tree = ast.parse(path.read_text("utf-8"), filename=str(path))
        rel = path.relative_to(_REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                if name.split(".", 1)[0] in _FORBIDDEN_TOP_LEVEL:
                    offenders.append(f"{rel}:{node.lineno} imports {name}")
    assert offenders == [], "Forbidden legacy imports in openscidesk/:\n" + "\n".join(offenders)


def test_version_is_1_0_1() -> None:
    pyproject_text = (_REPO_ROOT / "pyproject.toml").read_text("utf-8")
    assert __version__ == "1.0.1"
    assert 'version = "1.0.1"' in pyproject_text


def test_webui_static_and_dist_assets_exist_and_serve_200(tmp_path: Path) -> None:
    """Bundled WebUI shell, static CSS/JS, vendored 3Dmol, and hashed assets serve HTTP 200."""
    index_html = _WEBUI_DIR / "dist" / "index.html"
    style_css = _WEBUI_DIR / "style.css"
    dmol_js = _WEBUI_DIR / "vendor" / "3Dmol-min.js"
    ketcher_html = _WEBUI_DIR / "vendor" / "ketcher" / "index.html"

    assert index_html.is_file(), f"missing {index_html}"
    assert style_css.is_file(), f"missing {style_css}"
    assert dmol_js.is_file(), f"missing {dmol_js}"
    assert list((_WEBUI_DIR / "dist").rglob("*.map")) == [], "no .map files allowed in dist/"

    html_text = index_html.read_text("utf-8")
    asset_matches = re.findall(r'(?:src|href)="(/assets/[^"]+)"', html_text)
    assert asset_matches, "expected at least one /assets/... entry in dist/index.html"

    app = build_v1_app(
        data_dir=tmp_path / "data",
        workspace=tmp_path / "ws",
        auto_drive=False,
    )
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        r_root = client.get("/")
        assert r_root.status_code == 200
        assert "/static/style.css" in r_root.text

        r_deep = client.get("/projects/p_demo/sessions/s_demo")
        assert r_deep.status_code == 200
        assert r_deep.text == r_root.text

        r_css = client.get("/static/style.css")
        assert r_css.status_code == 200
        assert len(r_css.content) > 1000

        r_dmol = client.get("/static/vendor/3Dmol-min.js")
        assert r_dmol.status_code == 200
        assert len(r_dmol.content) > 10_000

        r_asset = client.get(asset_matches[0])
        assert r_asset.status_code == 200
        assert len(r_asset.content) > 0

        if ketcher_html.is_file():
            r_ketcher = client.get("/ketcher")
            assert r_ketcher.status_code == 200
            assert r_ketcher.headers.get("x-frame-options") == "SAMEORIGIN"


def test_tmp_venv_ro_paths_only_includes_tmp_prefixes(tmp_path: Path) -> None:
    """Only existing ``/tmp`` or ``/var/tmp`` venv/worker prefixes are auto-ro-bound."""
    from openscidesk.runtime.kernel.manager import _tmp_venv_ro_paths

    fake_non_tmp = Path("/opt/example-venv/bin/python")
    fake_worker_non_tmp = Path("/opt/example-venv/lib/worker.py")
    assert _tmp_venv_ro_paths(str(fake_non_tmp), fake_worker_non_tmp) == ()

    venv_root = tmp_path / "my-venv"
    py_exe = venv_root / "bin" / "python"
    py_exe.parent.mkdir(parents=True)
    py_exe.write_text("", "utf-8")
    worker_dir = venv_root / "lib"
    worker_dir.mkdir(parents=True)
    worker_path = worker_dir / "worker.py"
    worker_path.write_text("", "utf-8")

    found = _tmp_venv_ro_paths(str(py_exe), worker_path)
    assert str(venv_root) in found
    assert "/tmp" not in found and "/var/tmp" not in found


def test_run_server_port_zero_binds_ephemeral_port_and_records_server_json(
    tmp_path: Path, monkeypatch
) -> None:
    """``run_server(..., port=0)`` records the OS-assigned port in ``server.json`` and passes sockets."""
    import json
    import uvicorn
    from openscidesk.api import app as app_mod

    captured: dict[str, object] = {}

    def _fake_serve(self, sockets=None):
        captured["sockets"] = sockets
        captured["sock_port"] = sockets[0].getsockname()[1] if sockets else None
        srv_json = tmp_path / "data" / "run" / "server.json"
        captured["server_json"] = json.loads(srv_json.read_text("utf-8"))

    monkeypatch.setattr(uvicorn.Server, "run", _fake_serve)
    app = build_v1_app(
        data_dir=tmp_path / "data",
        workspace=tmp_path / "ws",
        auto_drive=False,
    )
    app_mod.run_server(app, host="127.0.0.1", port=0, emit_token=False)

    sockets = captured.get("sockets")
    assert isinstance(sockets, list) and len(sockets) == 1
    srv_meta = captured.get("server_json")
    assert isinstance(srv_meta, dict)
    assigned = srv_meta["port"]
    assert isinstance(assigned, int) and assigned > 0
    assert assigned == captured.get("sock_port")
