"""An export or share must recognise every credential the app has stored."""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from openai4s.server import session_package as package
from openai4s.server.session_domain import SessionDomainService
from openai4s.store import Store


def _value(name: str) -> str:
    """A made-up credential without the shape of any real one."""
    return "-".join(["made", "up", name, "value"])


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI4S_SECRET_STORE", "plaintext")
    opened = Store(tmp_path / "store.db")
    yield opened
    opened.close()


def _tavily(store: Store, secret: str) -> None:
    store.set_secret_setting("tavily_api_key", secret, scope="search")


def _bionemo(store: Store, secret: str) -> None:
    store.set_secret_setting("NVIDIA_API_KEY", secret, scope="bionemo")


def _search_pool(store: Store, secret: str) -> None:
    from openscidesk.connectors.web_pool import save_pool

    save_pool(
        store,
        {"providers": [{"name": "tavily", "enabled": True, "keys": [secret]}]},
    )


def _model_profile(store: Store, secret: str) -> None:
    ref = store.secrets.put("model_profile", "p1", secret)
    store.set_setting("model_profiles", json.dumps([{"id": "p1", "api_key": ref}]))


def _member_key(store: Store, secret: str) -> None:
    ref = store.secrets.put("user_llm", "u1.openai", secret)
    store.user_keys.set_ref("u1", "openai", ref)


def _connector_env(store: Store, secret: str) -> None:
    store.upsert_connector(
        connector_id="c1", name="lab", command="run", env={"LAB_TOKEN": secret}
    )


def _connector_header(store: Store, secret: str) -> None:
    remote = {"url": "https://x.invalid", "headers": {"Authorization": f"Bearer {secret}"}}
    store.upsert_connector(
        connector_id="c2",
        name="remote",
        command="run",
        env={"HTTP_CONFIG": json.dumps(remote)},
    )


def _registry(store: Store, secret: str) -> None:
    ref = store.secrets.put(
        "mcp", "r1", json.dumps({"srv": {"headers": {"X-Auth-Key": secret}}})
    )
    record = {"servers": [{"id": "srv"}], "credentials": ref}
    store.set_setting("osd.mcp_servers", json.dumps(record))


@pytest.mark.parametrize(
    "save",
    [
        _tavily,
        _bionemo,
        _search_pool,
        _model_profile,
        _member_key,
        _connector_env,
        _connector_header,
        _registry,
    ],
)
def test_a_stored_credential_is_recognised(store, save) -> None:
    secret = _value(save.__name__.strip("_"))
    save(store, secret)
    known = package.known_secret_bytes(store)
    assert secret.encode() in known


def test_ordinary_configuration_is_not_taken_for_a_credential(store) -> None:
    _search_pool(store, _value("pool"))
    remote = {
        "url": "https://service.invalid/mcp",
        "headers": {"Content-Type": "application/json"},
    }
    store.upsert_connector(
        connector_id="c3",
        name="plain",
        command="run",
        env={"HTTP_CONFIG": json.dumps(remote), "LANGUAGE": "en_US.UTF-8"},
    )
    known = b"\n".join(package.known_secret_bytes(store))
    for text in (b"tavily", b"application/json", b"service.invalid", b"en_US"):
        assert text not in known


def test_an_export_leaves_out_a_file_holding_a_search_key(store, tmp_path) -> None:
    secret = _value("export")
    _tavily(store, secret)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text(f"call it with {secret} please\n")
    (workspace / "result.txt").write_text("mean 4.2\n")
    project = store.create_project(name="Lab", description="", context="")["project_id"]
    frame = store.new_frame(project_id=project, kind="turn")
    packages = SessionDomainService(
        store, data_dir=tmp_path, workspace=lambda _root, _branch: workspace
    ).packages
    archive = zipfile.ZipFile(io.BytesIO(packages.export(frame)["data"]))
    contents = [archive.read(name) for name in archive.namelist()]
    assert any(b"mean 4.2" in content for content in contents)
    assert not any(secret.encode() in content for content in contents)
