"""Product updates from an operator-provisioned local release repository."""
from __future__ import annotations

import ast
import json
import tempfile
import os
from pathlib import Path
import re
import stat
import sqlite3
import subprocess
from threading import RLock
import time
from typing import Any

try:  # POSIX-only; the Windows desktop bundle imports this module too.
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

from openai4s.server import team_policy
from openscidesk import __version__

CONFIG_PATH = Path('/etc/openscidesk/local-update.json')
_TAG = re.compile(r'openscidesk-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z')
_LOCK = RLock()
_CACHE: dict = {}


class UpdateError(Exception):
    pass


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True,
                            text=True, timeout=8, env={**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_NO_REPLACE_OBJECTS': '1'})
    if result.returncode:
        raise UpdateError('release_unavailable')
    return result.stdout.strip()


def _config(cfg: Any) -> dict | None:
    if not CONFIG_PATH.exists():
        return None
    mode = CONFIG_PATH.lstat()
    if not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.geteuid() or mode.st_mode & 0o022:
        raise UpdateError('invalid_update_config')
    raw = json.loads(CONFIG_PATH.read_text())
    paths = {}
    for key in ('source_repo', 'install_repo', 'data_dir'):
        value = raw.get(key)
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise UpdateError('invalid_update_config')
        paths[key] = Path(value).resolve(strict=True)
    if paths['data_dir'] != Path(cfg.data_dir).resolve():
        raise UpdateError('invalid_update_config')
    if raw.get('unit') != 'openscidesk.service':
        raise UpdateError('invalid_update_config')
    if _git(paths['source_repo'], 'rev-parse', '--is-bare-repository') != 'true':
        raise UpdateError('invalid_release_source')
    return paths


def _selection(paths: dict) -> tuple[str, str] | None:
    source = paths['source_repo']
    choices = []
    for tag in _git(source, 'tag', '--list', 'openscidesk-v*').splitlines():
        match = _TAG.fullmatch(tag)
        if match:
            choices.append((tuple(map(int, match.groups())), tag))
    if not choices:
        return None
    numbers, tag = max(choices)
    version = '.'.join(map(str, numbers))
    commit = _git(source, 'rev-parse', '--verify', tag + '^{commit}')
    tree = ast.parse(_git(source, 'show', commit + ':openscidesk/__init__.py'))
    versions = [ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == '__version__' for t in n.targets)]
    if versions != [version]:
        raise UpdateError('release_version_mismatch')
    return version, commit


def _base() -> dict:
    return {'running_version': __version__, 'latest_version': None,
            'status': 'unconfigured', 'can_apply': False, 'source_url': None}


def status(cfg: Any, *, refresh: bool = False) -> dict:
    if fcntl is None:
        # No advisory locks (Windows): the update flow cannot be made safe
        # there, so report the unconfigured baseline instead of crashing the
        # status route that renders on every Settings page.
        return _base()
    with _LOCK:
        cache_key = (str(CONFIG_PATH), str(cfg.data_dir), __version__)
        if not refresh and _CACHE.get('key') == cache_key and time.monotonic() - _CACHE['time'] < 10:
            return dict(_CACHE['value'])
        answer = _base()
        try:
            paths = _config(cfg)
            if paths is None:
                return answer
            folder = paths['data_dir'] / 'updates'
            selected = _selection(paths)
            if selected is None:
                answer.update(status='unknown', reason='no_local_release')
            else:
                version, commit = selected
                answer['latest_version'] = version
                running = tuple(map(int, __version__.split('.')))
                latest = tuple(map(int, version.split('.')))
                answer['status'] = 'up_to_date' if latest <= running else 'update_available'
                head = _git(paths['install_repo'], 'rev-parse', 'HEAD')
                if latest == running and head != commit:
                    answer.update(status='unknown', reason='development_checkout')
                if latest > running:
                    if _git(paths['install_repo'], 'status', '--porcelain'):
                        answer['reason'] = 'working_tree_changed'
                    else:
                        head = _git(paths['install_repo'], 'rev-parse', 'HEAD')
                        try:
                            ancestor = _git(paths['source_repo'], 'merge-base', head, commit)
                        except UpdateError:
                            ancestor = ''
                        if ancestor != head:
                            answer['reason'] = 'release_diverged'
                        else:
                            answer['can_apply'] = True
            request = folder / 'product-request.json'
            if request.exists() and not _finished_request(folder):
                answer.update(status='applying', can_apply=False)
            else:
                receipt = folder / 'product-result.json'
                if receipt.exists():
                    result = json.loads(receipt.read_text())
                    if answer['status'] != 'update_available' and result.get('version') == answer['latest_version'] and result.get('status') == 'failed':
                        code = str(result.get('code', 'update_failed'))
                        answer.update(status='failed', error_code=code if re.fullmatch(r'[a-z_]{1,80}', code) else 'update_failed')
                    elif answer['status'] == 'up_to_date' and result.get('status') == 'updated' and result.get('version') == __version__:
                        answer['status'] = 'updated'
        except (OSError, ValueError, SyntaxError, UpdateError, subprocess.SubprocessError):
            answer.update(status='unknown', reason='local_release_unavailable', can_apply=False)
        _CACHE.update(key=cache_key, time=time.monotonic(), value=dict(answer))
        return answer


def _finished_request(folder: Path, *, locked: bool = False) -> bool:
    request = folder / 'product-request.json'
    receipt = folder / 'product-result.json'
    if not request.exists() or not receipt.exists():
        return False
    try:
        result = json.loads(receipt.read_text())
        selected = json.loads(request.read_text())
        if result.get('status') not in {'updated', 'failed'} or result.get('version') != selected.get('version'):
            return False
        if receipt.stat().st_mtime_ns < request.stat().st_mtime_ns:
            return False
        if locked or fcntl is None:
            return True
        with (folder / 'product-update.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
    except (OSError, ValueError):
        return False


_BASE_ACTIVE_STATES = (
    'running',
    'busy',
    'in_progress',
    'starting',
    'queued',
    'executing',
    'streaming',
    'reviewing',
    'repairing',
)


def _table_active_states(table: str, *, check_frame_processing: bool = True) -> tuple[str, ...]:
    states = set(_BASE_ACTIVE_STATES)
    if table == 'frames' and check_frame_processing:
        states.add('processing')
    elif table == 'compute_jobs':
        try:
            from openai4s.compute.states import LIVE_STATES
            states.update(str(s).lower() for s in LIVE_STATES)
        except Exception:  # noqa: BLE001
            states.update(('staging', 'submitted', 'unknown'))
    elif table in ('review_runs', 'repair_runs'):
        states.add('started')
    return tuple(sorted(states))


def _require_idle(data_dir: Path, runner: Any = None) -> None:
    running_frames = getattr(runner, 'running_frames', None) if runner is not None else None
    has_live_probe = callable(running_frames)
    if has_live_probe and running_frames():
        raise UpdateError('work_in_progress')
    database = data_dir / 'openai4s.db'
    if not database.exists():
        return
    try:
        with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=1) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ('frames', 'execution_log', 'compute_jobs', 'review_runs', 'repair_runs', 'auto_mode_runs'):
                if table not in tables:
                    continue
                active = _table_active_states(table, check_frame_processing=not has_live_probe)
                placeholders = ','.join('?' for _ in active)
                busy = conn.execute(
                    f"SELECT 1 FROM {table} WHERE lower(status) IN ({placeholders}) LIMIT 1",
                    active,
                ).fetchone()
                if busy:
                    raise UpdateError('work_in_progress')
    except sqlite3.Error:
        raise UpdateError('work_state_unavailable') from None


def apply(cfg: Any, *, runner: Any = None) -> dict:
    if fcntl is None:
        # The whole apply flow is serialised by an flock; without POSIX locks
        # two concurrent applies could both pass the idle check. Refuse
        # rather than approximate the lock.
        raise UpdateError('update_service_unavailable')
    with _LOCK:
        folder = Path(cfg.data_dir) / 'updates'
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.is_symlink():
            raise UpdateError('invalid_update_directory')
        with (folder / 'product-update.lock').open('a') as lock:
            os.chmod(lock.name, 0o600)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise UpdateError('update_in_progress') from None
            return _apply_locked(cfg, runner=runner)


def _apply_locked(cfg: Any, *, runner: Any = None) -> dict:
    with _LOCK:
        folder = Path(cfg.data_dir) / 'updates'
        if _finished_request(folder, locked=True):
            (folder / 'product-request.json').unlink(missing_ok=True)
        current = status(cfg, refresh=True)
        if not current['can_apply']:
            raise UpdateError(current.get('reason') or 'update_not_available')
        paths = _config(cfg)
        version, commit = _selection(paths)
        _require_idle(paths['data_dir'], runner=runner)
        folder = paths['data_dir'] / 'updates'
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.is_symlink():
            raise UpdateError('invalid_update_directory')
        request = folder / 'product-request.json'
        if _finished_request(folder):
            request.unlink(missing_ok=True)
        try:
            with tempfile.NamedTemporaryFile(mode='w', dir=folder, prefix='.product-request-', delete=False) as out:
                temporary = Path(out.name)
                os.chmod(temporary, 0o600)
                json.dump({'version': version, 'commit': commit}, out)
                out.flush()
                os.fsync(out.fileno())
            try:
                os.link(temporary, request)
            except FileExistsError:
                raise UpdateError('update_in_progress') from None
            finally:
                temporary.unlink(missing_ok=True)
        except OSError:
            raise UpdateError('request_write_failed') from None
        try:
            subprocess.run(['systemctl', '--no-block', 'start', 'openscidesk-update.service'],
                           check=True, capture_output=True, timeout=8)
        except (OSError, subprocess.SubprocessError):
            request.unlink(missing_ok=True)
            raise UpdateError('update_service_unavailable') from None
        _CACHE.clear()
        return {**current, 'status': 'applying', 'can_apply': False}


def handle(handler: Any, method: str, rest: str, query: dict, cfg: Any, store: Any, runner: Any) -> bool:
    if method == 'GET' and rest == '/status':
        result = status(cfg)
        if not team_policy.may_change_instance_config(handler):
            result['can_apply'] = False
        handler._json(result, 200)
        return True
    if method != 'POST' or rest != '/apply':
        return False
    if not team_policy.may_change_instance_config(handler):
        handler._json({'error': 'administrator permission required'}, 403)
        return True
    if handler._body() not in ({}, None):
        handler._json({'error': 'update request must be empty'}, 400)
        return True
    try:
        handler._json(apply(cfg, runner=runner), 202)
    except UpdateError as exc:
        handler._json({'error': 'local update cannot start', 'update_status': 'failed', 'error_code': str(exc)}, 409)
    except (OSError, ValueError, subprocess.SubprocessError):
        handler._json({'error': 'local update cannot start', 'update_status': 'failed', 'error_code': 'local_release_unavailable'}, 409)
    return True
