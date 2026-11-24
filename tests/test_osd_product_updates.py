"""Local product release selection and update admission."""
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk import product_updates as updates


def git(path, *args):
    return subprocess.check_output(['git', '-C', str(path), *args], text=True).strip()


@pytest.fixture
def release(tmp_path, monkeypatch):
    install = tmp_path / 'install'
    install.mkdir()
    git(install, 'init', '-q')
    git(install, 'config', 'user.email', 'fixture@example.test')
    git(install, 'config', 'user.name', 'Fixture')
    (install / 'openscidesk').mkdir()
    identity = install / 'openscidesk/__init__.py'
    identity.write_text('__version__ = "0.0.1"\n')
    git(install, 'add', '.')
    git(install, 'commit', '-qm', 'installed')
    old = git(install, 'rev-parse', 'HEAD')
    identity.write_text('__version__ = "0.0.2"\n')
    git(install, 'commit', '-qam', 'release')
    git(install, 'tag', 'openscidesk-v0.0.2')
    source = tmp_path / 'source.git'
    subprocess.run(['git', 'clone', '-q', '--bare', str(install), str(source)], check=True)
    git(install, 'reset', '--hard', old)
    data = tmp_path / 'data'
    data.mkdir()
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'install_repo': str(install), 'source_repo': str(source),
                                 'data_dir': str(data), 'unit': 'openscidesk.service',
                                 'health_url': 'http://127.0.0.1:8000/api/v1/osd/health'}))
    monkeypatch.setattr(updates, 'CONFIG_PATH', config)
    monkeypatch.setattr(updates, '__version__', '0.0.1')
    updates._CACHE.clear()
    return SimpleNamespace(data_dir=data), install, source, config


def test_local_release_status_has_only_public_metadata(release):
    cfg, _, _, _ = release
    result = updates.status(cfg)
    assert result['running_version'] == '0.0.1'
    assert result['latest_version'] == '0.0.2'
    assert result['status'] == 'update_available'
    assert result['can_apply']
    assert result['source_url'] is None
    assert str(cfg.data_dir.parent) not in json.dumps(result)


def test_dirty_tree_cannot_apply(release):
    cfg, install, _, _ = release
    (install / 'uncommitted.txt').write_text('local change')
    result = updates.status(cfg, refresh=True)
    assert result['reason'] == 'working_tree_changed'
    assert not result['can_apply']


def test_product_tag_metadata_is_verified(release):
    cfg, _, source, _ = release
    git(source, 'tag', 'openscidesk-v0.0.3', 'openscidesk-v0.0.2')
    assert updates.status(cfg, refresh=True)['status'] == 'unknown'


def test_apply_freezes_exact_release_and_refuses_duplicate(release, monkeypatch):
    cfg, _, source, _ = release
    commands = []
    real_run = subprocess.run

    def run(args, **kwargs):
        if args[0] == 'systemctl':
            commands.append(args)
            return SimpleNamespace(returncode=0)
        return real_run(args, **kwargs)

    monkeypatch.setattr(updates.subprocess, 'run', run)
    result = updates.apply(cfg)
    assert result['status'] == 'applying'
    request = cfg.data_dir / 'updates/product-request.json'
    assert json.loads(request.read_text()) == {
        'version': '0.0.2', 'commit': git(source, 'rev-parse', 'openscidesk-v0.0.2^{commit}')}
    assert request.stat().st_mode & 0o777 == 0o600
    assert commands == [['systemctl', '--no-block', 'start', 'openscidesk-update.service']]
    with pytest.raises(updates.UpdateError):
        updates.apply(cfg)
    assert len(commands) == 1


def test_failure_to_launch_allows_retry(release, monkeypatch):
    cfg, _, _, _ = release
    real_run = subprocess.run

    def run(args, **kwargs):
        if args[0] == 'systemctl':
            raise subprocess.CalledProcessError(1, args)
        return real_run(args, **kwargs)

    monkeypatch.setattr(updates.subprocess, 'run', run)
    with pytest.raises(updates.UpdateError, match='update_service_unavailable'):
        updates.apply(cfg)
    assert not (cfg.data_dir / 'updates/product-request.json').exists()


def test_unconfigured_install_does_not_contact_any_source(tmp_path, monkeypatch):
    monkeypatch.setattr(updates, 'CONFIG_PATH', tmp_path / 'missing')
    monkeypatch.setattr(updates, '_git', lambda *a: pytest.fail('unexpected git lookup'))
    assert updates.status(SimpleNamespace(data_dir=tmp_path), refresh=True)['status'] == 'unconfigured'


def test_member_can_read_status_and_cannot_apply(release, monkeypatch):
    cfg, _, _, _ = release
    response = []
    handler = SimpleNamespace(_team_identity=SimpleNamespace(is_admin=False),
                              _body=lambda: {}, _json=lambda data, code: response.append((data, code)))
    monkeypatch.setattr(updates.team_policy, 'may_change_instance_config', lambda h: False)
    assert updates.handle(handler, 'GET', '/status', {}, cfg, None, None)
    assert response[-1][1] == 200
    assert updates.handle(handler, 'POST', '/apply', {}, cfg, None, None)
    assert response[-1][1] == 403


@pytest.mark.parametrize('old_status', ['updated', 'failed'])
def test_previous_receipt_does_not_hide_new_release(release, old_status):
    cfg, _, _, _ = release
    folder = cfg.data_dir / 'updates'
    folder.mkdir()
    (folder / 'product-result.json').write_text(json.dumps({'status': old_status, 'version': '0.0.1', 'code': 'old_failure'}))
    result = updates.status(cfg, refresh=True)
    assert result['status'] == 'update_available'
    assert result['can_apply']


def test_same_version_different_commit_is_development_checkout(release):
    cfg, install, source, _ = release
    git(source, 'tag', '-d', 'openscidesk-v0.0.2')
    git(source, 'tag', 'openscidesk-v0.0.1', git(install, 'rev-parse', 'HEAD'))
    (install / 'local').write_text('development')
    git(install, 'add', '.')
    git(install, 'commit', '-qm', 'local development')
    result = updates.status(cfg, refresh=True)
    assert result['status'] == 'unknown'
    assert result['reason'] == 'development_checkout'
    assert not result['can_apply']


def test_active_work_refuses_update_before_request(release):
    import sqlite3
    cfg, _, _, _ = release
    with sqlite3.connect(cfg.data_dir / 'openai4s.db') as conn:
        conn.execute('CREATE TABLE frames(status TEXT)')
        conn.execute("INSERT INTO frames VALUES ('running')")
    with pytest.raises(updates.UpdateError, match='work_in_progress'):
        updates.apply(cfg)
    assert not (cfg.data_dir / 'updates/product-request.json').exists()


def test_completed_interrupted_request_can_be_retried(release, monkeypatch):
    cfg, _, _, _ = release
    folder = cfg.data_dir / 'updates'
    folder.mkdir()
    (folder / 'product-request.json').write_text(json.dumps({'version': '0.0.2', 'commit': 'old'}))
    (folder / 'product-result.json').write_text(json.dumps({'version': '0.0.2', 'status': 'failed', 'code': 'health_failed'}))
    assert updates.status(cfg, refresh=True)['status'] == 'update_available'
    real_run = subprocess.run
    def run(args, **kwargs):
        return SimpleNamespace(returncode=0) if args[0] == 'systemctl' else real_run(args, **kwargs)
    monkeypatch.setattr(updates.subprocess, 'run', run)
    assert updates.apply(cfg)['status'] == 'applying'
    assert json.loads((folder / 'product-request.json').read_text())['commit'] != 'old'
