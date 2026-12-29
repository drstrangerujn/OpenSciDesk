"""The result of a long shell command is recorded, however long it ran."""

from __future__ import annotations

from openai4s.host.bash import BashAuthorizationService, command_digest

HOUR = 3600.0


def _service(tmp_path, clock):
    return BashAuthorizationService(
        workspace=lambda: tmp_path,
        frame_id=lambda: "f",
        generation=lambda: "g",
        clock=lambda: clock[0],
    )


def _start(service, tmp_path, command, **more):
    spec = {
        "command": command,
        "generation": "g",
        "challenge": "c" * 32,
        "cwd": str(tmp_path),
        **more,
    }
    issued = service.authorize(spec)
    assert "error" not in issued, issued
    taken = service.consume({**issued, "command": command})
    assert "error" not in taken, taken
    return issued


def _finish(service, issued, command):
    return service.record_result(
        {
            **issued,
            "command": command,
            "command_sha256": command_digest(command),
            "status": "completed",
            "exit_code": 0,
            "duration_ms": 1,
            "stdout": "done",
            "stderr": "",
        }
    )


def test_a_ten_hour_command_is_recorded(tmp_path) -> None:
    clock = [1_000_000.0]
    service = _service(tmp_path, clock)
    aligned = _start(service, tmp_path, "align reads", timeout=24 * HOUR)
    clock[0] += 10 * HOUR
    _start(service, tmp_path, "ls")  # any later command clears old tokens
    assert "error" not in _finish(service, aligned, "align reads")


def test_a_command_that_never_reported_is_forgotten(tmp_path) -> None:
    clock = [1_000_000.0]
    service = _service(tmp_path, clock)
    lost = _start(service, tmp_path, "sleep 1", timeout=60)
    clock[0] += 2 * HOUR
    _start(service, tmp_path, "ls")
    assert "error" in _finish(service, lost, "sleep 1")
