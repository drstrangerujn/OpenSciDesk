"""Lazy HTTP routes for the offline zero-token biomedical research toolkit.

The module wraps five deterministic, standard-library-only biomedical helpers:

* ``openscidesk.documents.journal_specs``
* ``openscidesk.stat_advisor``
* ``openscidesk.review.reporting_checklists``
* ``openscidesk.documents.bib_audit``
* ``openscidesk.sample_size``

It intentionally uses only Python's standard library so it can be imported in
isolated ``python -I -S`` environments.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path, PureWindowsPath
from typing import Any, Callable

from openscidesk.documents.bib_audit import (
    audit_bibliography,
    deduplicate_entries,
    parse_bibtex,
    parse_ris,
)
from openscidesk.documents.journal_specs import (
    JOURNAL_SPECS,
    audit_figure_for_journal,
    generate_matplotlib_rc_snippet,
    get_journal_spec,
)
from openscidesk.repro_audit import audit_script
from openscidesk.review.reporting_checklists import (
    audit_manuscript_checklist,
    list_reporting_checklists,
    render_checklist_markdown,
)
from openscidesk.sample_size import (
    format_grant_justification,
    sample_size_paired_means,
    sample_size_single_proportion_ci,
    sample_size_survival_logrank,
    sample_size_two_means,
    sample_size_two_proportions,
)
from openscidesk.stat_advisor import (
    format_table1_footnote,
    recommend_stat_test,
)

__all__ = ["handle"]

_VALID_LANGS = frozenset({"zh", "en"})
_JOURNAL_LAYOUTS = frozenset({"single_column", "double_column"})
_FIGURE_KINDS = frozenset({"lineart", "combo", "photo"})
_BIB_FORMATS = frozenset({"bibtex", "ris"})
_MAX_REPRO_SOURCE_CHARS = 2_000_000

_SAMPLE_SIZE_CALCULATORS: dict[str, Callable[..., dict[str, Any]]] = {
    "two_means": sample_size_two_means,
    "two_proportions": sample_size_two_proportions,
    "paired_means": sample_size_paired_means,
    "survival_logrank": sample_size_survival_logrank,
    "single_proportion_ci": sample_size_single_proportion_ci,
}

_WORKSPACE_HANDLER_ATTRS = (
    "workspace",
    "_workspace",
    "workspace_dir",
    "_workspace_dir",
    "_workspace_root",
)
_WORKSPACE_CFG_ATTRS = (
    "workspace_dir",
    "workspace",
    "agent_workspaces_dir",
    "_workspace",
)


def _json(handler: Any, payload: Any, status: int = 200) -> None:
    handler._json(payload, status)


def _error(
    handler: Any,
    message: str,
    status: int = 400,
    code: str = "invalid_request",
) -> None:
    _json(
        handler,
        {"ok": False, "error": str(message), "code": code},
        status,
    )


def _read_json_body(handler: Any) -> Any:
    reader = getattr(handler, "_body", None)
    if not callable(reader):
        return {}
    try:
        value = reader()
    except Exception:  # noqa: BLE001 — malformed request bodies are a 400
        return None
    if isinstance(value, (bytes, bytearray)):
        try:
            return json.loads(bytes(value).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _require_body(handler: Any) -> dict[str, Any] | None:
    body = _read_json_body(handler)
    if not isinstance(body, dict):
        _error(
            handler,
            "request body must be a JSON object",
            400,
            "invalid_body",
        )
        return None
    return body


def _path_like_text(value: Any) -> str | None:
    try:
        raw = os.fspath(value)
    except TypeError:
        return None
    if isinstance(raw, bytes):
        return None
    if not isinstance(raw, str) or not raw:
        return None
    return raw


def _workspace_roots(handler: Any, cfg: Any, store: Any = None) -> list[Path]:
    raw_roots: list[Path] = []

    def add(value: Any) -> None:
        text = _path_like_text(value)
        if text is None or text.startswith("v063://") or "://" in text:
            return
        try:
            raw_roots.append(Path(text).expanduser())
        except (OSError, RuntimeError):
            return

    if handler is not None:
        for attr in _WORKSPACE_HANDLER_ATTRS:
            add(getattr(handler, attr, None))
    if cfg is not None:
        for attr in _WORKSPACE_CFG_ATTRS:
            add(getattr(cfg, attr, None))
        data_dir = _path_like_text(getattr(cfg, "data_dir", None))
        if data_dir is not None:
            add(Path(data_dir) / "agent-workspaces")
        artifacts_dir = _path_like_text(getattr(cfg, "artifacts_dir", None))
        if artifacts_dir is not None:
            add(artifacts_dir)
    if store is not None:
        raw_store = getattr(store, "raw_store", store)
        fetchall = getattr(raw_store, "fetchall", None)
        if callable(fetchall):
            try:
                for row in fetchall(
                    "SELECT root_path FROM project WHERE archived_at IS NULL"
                ):
                    rp = row["root_path"] if hasattr(row, "keys") else row[0]
                    add(rp)
            except Exception:  # noqa: BLE001
                pass

    roots: list[Path] = []
    seen: set[Path] = set()
    for raw_root in raw_roots:
        try:
            resolved = raw_root.resolve(strict=False)
        except (OSError, RuntimeError):
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        roots.append(resolved)
    return roots


def _validate_workspace_path(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("a non-empty workspace-relative path is required")
    if "\0" in raw:
        raise ValueError("null bytes are not allowed in file paths")
    try:
        absolute = (
            Path(raw).is_absolute()
            or PureWindowsPath(raw).is_absolute()
            or raw.startswith(("/", "\\"))
            or bool(PureWindowsPath(raw).drive)
        )
    except (OSError, ValueError):
        absolute = True
    if absolute:
        raise ValueError("absolute file paths are not allowed")
    normalized = raw.replace("\\", "/")
    if ".." in normalized.split("/"):
        raise ValueError("path traversal is not allowed")
    return raw


def _session_root(handler: Any, session_id: Any, store: Any, runner: Any) -> Path:
    """The workspace of a session (single-owner v1.0)."""
    del handler
    if not isinstance(session_id, str) or not re.fullmatch(
        r"[A-Za-z0-9_-]+", session_id
    ):
        raise ValueError("invalid session_id")
    if store is None or runner is None:
        raise FileNotFoundError("session not found")
    frame = store.get_frame(session_id)
    if not frame or frame.get("root_frame_id") not in (None, session_id):
        raise FileNotFoundError("session not found")
    return Path(runner.active_workspace_for(session_id)).resolve()


def _resolve_workspace_file(
    handler: Any,
    cfg: Any,
    raw: Any,
    session_id: Any = None,
    store: Any = None,
    runner: Any = None,
) -> Path:
    relative = _validate_workspace_path(raw)
    if session_id is not None:
        roots = [_session_root(handler, session_id, store, runner)]
    elif getattr(handler, "_team_identity", None) is not None:
        # The shared roots below hold every member's session files.
        raise ValueError("session_id is required in team mode")
    else:
        roots = _workspace_roots(handler, cfg, store=store)
    if not roots:
        raise ValueError("workspace directory is not configured")
    missing = False
    for root in roots:
        if root.exists() and not root.is_dir():
            raise ValueError("workspace directory is not a directory")
        candidate = root / relative
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise ValueError("could not resolve workspace file path") from exc
        try:
            inside = resolved.is_relative_to(root)
        except (AttributeError, ValueError):
            inside = False
        if not inside or resolved == root:
            raise ValueError("file path escapes the workspace")
        if resolved.exists():
            if not resolved.is_file():
                raise ValueError("workspace path is not a regular file")
            return resolved
        missing = True
    if missing:
        raise FileNotFoundError("file not found in workspace")
    raise FileNotFoundError("file not found in workspace")


def _handle_journals(handler: Any) -> None:
    journals = [
        {"id": journal_id, **get_journal_spec(journal_id)}
        for journal_id in JOURNAL_SPECS
    ]
    _json(handler, {"ok": True, "journals": journals}, 200)


def _handle_journal_audit(
    handler: Any, body: dict[str, Any], cfg: Any, store: Any, runner: Any
) -> None:
    journal_id = body.get("journal_id")
    if journal_id is None:
        journal_id = "general_sci"
    layout = body.get("layout")
    if layout is None:
        layout = "single_column"
    kind = body.get("kind")
    if kind is None:
        kind = "combo"
    if not all(isinstance(value, str) for value in (journal_id, layout, kind)):
        _error(
            handler,
            "journal_id, layout and kind must be strings",
            400,
            "invalid_request",
        )
        return
    if journal_id not in JOURNAL_SPECS:
        _error(
            handler,
            f"unknown journal_id: {journal_id!r}",
            404,
            "journal_not_found",
        )
        return
    if layout not in _JOURNAL_LAYOUTS:
        _error(
            handler,
            f"unsupported layout: {layout!r}",
            400,
            "invalid_layout",
        )
        return
    if kind not in _FIGURE_KINDS:
        _error(
            handler,
            f"unsupported kind: {kind!r}",
            400,
            "invalid_kind",
        )
        return
    try:
        resolved = _resolve_workspace_file(
            handler, cfg, body.get("path"), body.get("session_id"), store, runner
        )
    except FileNotFoundError:
        _error(handler, "file not found in workspace", 404, "file_not_found")
        return
    except ValueError as exc:
        _error(handler, str(exc), 400, "invalid_path")
        return
    except (OSError, TypeError) as exc:
        _error(handler, str(exc), 400, "invalid_path")
        return
    try:
        audit_result = audit_figure_for_journal(
            str(resolved),
            journal_id,
            layout=layout,
            kind=kind,
        )
    except KeyError:
        _error(
            handler,
            f"unknown journal_id: {journal_id!r}",
            404,
            "journal_not_found",
        )
        return
    except (ValueError, TypeError) as exc:
        _error(handler, str(exc), 400, "invalid_request")
        return
    _json(handler, {"ok": True, "audit": audit_result}, 200)


def _handle_matplotlib_rc(handler: Any, body: dict[str, Any]) -> None:
    journal_id = body.get("journal_id")
    if journal_id is None:
        journal_id = "general_sci"
    layout = body.get("layout")
    if layout is None:
        layout = "single_column"
    include_cjk = body.get("include_cjk", False)
    if include_cjk is None:
        include_cjk = False
    if not isinstance(journal_id, str) or not isinstance(layout, str):
        _error(
            handler,
            "journal_id and layout must be strings",
            400,
            "invalid_request",
        )
        return
    if not isinstance(include_cjk, bool):
        _error(
            handler,
            "include_cjk must be a boolean",
            400,
            "invalid_request",
        )
        return
    try:
        snippet = generate_matplotlib_rc_snippet(
            journal_id,
            layout=layout,
            include_cjk=include_cjk,
        )
    except KeyError:
        _error(
            handler,
            f"unknown journal_id: {journal_id!r}",
            404,
            "journal_not_found",
        )
        return
    except (ValueError, TypeError) as exc:
        _error(handler, str(exc), 400, "invalid_request")
        return
    _json(
        handler,
        {
            "ok": True,
            "journal_id": journal_id,
            "layout": layout,
            "snippet": snippet,
        },
        200,
    )


def _handle_stat_advisor(handler: Any, body: dict[str, Any]) -> None:
    kwargs: dict[str, Any] = {}
    for key in (
        "paired",
        "normal",
        "equal_variance",
        "min_group_n",
        "min_expected_cell",
        "study_design",
        "multiple_comparisons",
    ):
        if key in body:
            kwargs[key] = body[key]
    # The advisor validates these itself; a missing one is a 400, not a crash.
    outcome_type: Any = body.get("outcome_type")
    group_count: Any = body.get("group_count")
    try:
        result = recommend_stat_test(
            outcome_type,
            group_count,
            **kwargs,
        )
    except (ValueError, TypeError) as exc:
        _error(handler, str(exc), 400, "invalid_request")
        return
    _json(handler, {"ok": True, **result}, 200)


def _handle_table1_footnote(handler: Any, body: dict[str, Any]) -> None:
    kwargs: dict[str, Any] = {}
    for key in ("alpha", "two_sided", "fdr_method", "lang", "multiple_comparisons"):
        if key in body:
            kwargs[key] = body[key]
    tests_used: Any = body.get("tests_used")
    try:
        footnote = format_table1_footnote(tests_used, **kwargs)
    except (ValueError, TypeError) as exc:
        _error(handler, str(exc), 400, "invalid_request")
        return
    _json(handler, {"ok": True, "footnote": footnote}, 200)


def _handle_checklists(handler: Any) -> None:
    _json(
        handler,
        {"ok": True, "checklists": list_reporting_checklists()},
        200,
    )


def _handle_checklist_audit(handler: Any, body: dict[str, Any]) -> None:
    text = body.get("text")
    checklist_id = body.get("checklist_id")
    lang = body.get("lang", "zh")
    if not isinstance(text, str):
        _error(handler, "text must be a string", 400, "invalid_request")
        return
    if not isinstance(checklist_id, str) or not checklist_id.strip():
        _error(
            handler,
            "checklist_id must be a non-empty string",
            400,
            "invalid_request",
        )
        return
    if not isinstance(lang, str) or lang not in _VALID_LANGS:
        _error(handler, "lang must be 'zh' or 'en'", 400, "invalid_lang")
        return
    try:
        audit_result = audit_manuscript_checklist(
            text,
            checklist_id,
            lang=lang,
        )
        markdown = render_checklist_markdown(audit_result, lang=lang)
    except KeyError:
        _error(
            handler,
            f"unknown checklist_id: {checklist_id!r}",
            404,
            "checklist_not_found",
        )
        return
    except (ValueError, TypeError) as exc:
        _error(handler, str(exc), 400, "invalid_request")
        return
    _json(
        handler,
        {"ok": True, **audit_result, "markdown": markdown},
        200,
    )


def _parse_bibliography(body: dict[str, Any]) -> list[dict[str, Any]]:
    fmt = body.get("format")
    if not isinstance(fmt, str) or fmt not in _BIB_FORMATS:
        raise ValueError("format must be 'bibtex' or 'ris'")
    content = body.get("content")
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    parser = parse_bibtex if fmt == "bibtex" else parse_ris
    entries = parser(content)
    if not isinstance(entries, list):
        raise ValueError("bibliography parser returned an invalid result")
    return entries


def _handle_bib_audit(handler: Any, body: dict[str, Any]) -> None:
    manuscript_text = body.get("manuscript_text")
    if manuscript_text is not None and not isinstance(manuscript_text, str):
        _error(
            handler,
            "manuscript_text must be a string or null",
            400,
            "invalid_request",
        )
        return
    try:
        entries = _parse_bibliography(body)
        audit_result = audit_bibliography(
            entries,
            manuscript_text=manuscript_text,
        )
    except (ValueError, TypeError) as exc:
        _error(handler, str(exc), 400, "invalid_request")
        return
    _json(handler, {"ok": True, **audit_result}, 200)


def _handle_bib_deduplicate(handler: Any, body: dict[str, Any]) -> None:
    try:
        entries = _parse_bibliography(body)
        result = deduplicate_entries(entries)
    except (ValueError, TypeError) as exc:
        _error(handler, str(exc), 400, "invalid_request")
        return
    _json(handler, {"ok": True, **result}, 200)


def _handle_sample_size(handler: Any, body: dict[str, Any]) -> None:
    method = body.get("method")
    if not isinstance(method, str) or method not in _SAMPLE_SIZE_CALCULATORS:
        _error(
            handler,
            "method must be one of: "
            + ", ".join(sorted(_SAMPLE_SIZE_CALCULATORS)),
            400,
            "invalid_method",
        )
        return
    calculator = _SAMPLE_SIZE_CALCULATORS[method]
    params = {key: value for key, value in body.items() if key != "method"}
    try:
        result = calculator(**params)
        justification_zh = format_grant_justification(result, lang="zh")
        justification_en = format_grant_justification(result, lang="en")
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        _error(handler, str(exc), 400, "invalid_request")
        return
    _json(
        handler,
        {
            "ok": True,
            **result,
            "justification_zh": justification_zh,
            "justification_en": justification_en,
        },
        200,
    )


def _has_control_chars(value: str) -> bool:
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


def _handle_repro_audit(handler: Any, body: dict[str, Any]) -> None:
    source = body.get("source")
    if not isinstance(source, str):
        _error(handler, "source must be a string", 400, "invalid_request")
        return
    if len(source) > _MAX_REPRO_SOURCE_CHARS:
        _error(
            handler,
            f"source exceeds the {_MAX_REPRO_SOURCE_CHARS} character limit",
            400,
            "source_too_large",
        )
        return
    filename = body.get("filename", "analysis.py")
    if filename is None:
        filename = "analysis.py"
    if (
        not isinstance(filename, str)
        or not filename
        or _has_control_chars(filename)
    ):
        _error(
            handler,
            "filename must be a non-empty string without control characters",
            400,
            "invalid_request",
        )
        return
    language = body.get("language")
    if language is not None and not isinstance(language, str):
        _error(
            handler,
            "language must be a string or null",
            400,
            "invalid_request",
        )
        return
    try:
        result = audit_script(
            source,
            filename=filename,
            language=language,
        )
    except (ValueError, TypeError) as exc:
        _error(handler, str(exc), 400, "invalid_request")
        return
    payload = {
        "ok": True,
        "passed": bool(result.get("ok")),
        **{key: value for key, value in result.items() if key != "ok"},
    }
    _json(handler, payload, 200)


def handle(
    handler: Any,
    method: str,
    sub: str,
    query: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    """Dispatch ``/osd/toolkit/*`` routes; return ``False`` when unmatched."""
    normalized_method = str(method or "").upper()
    if not isinstance(sub, str):
        return False

    if normalized_method == "GET" and sub == "/journals":
        _handle_journals(handler)
        return True

    if normalized_method == "POST" and sub == "/journals/audit":
        body = _require_body(handler)
        if body is None:
            return True
        _handle_journal_audit(handler, body, cfg, store, runner)
        return True

    if normalized_method == "POST" and sub == "/journals/matplotlib-rc":
        body = _require_body(handler)
        if body is None:
            return True
        _handle_matplotlib_rc(handler, body)
        return True

    if normalized_method == "POST" and sub == "/stat-advisor":
        body = _require_body(handler)
        if body is None:
            return True
        _handle_stat_advisor(handler, body)
        return True

    if normalized_method == "POST" and sub == "/stat-advisor/footnote":
        body = _require_body(handler)
        if body is None:
            return True
        _handle_table1_footnote(handler, body)
        return True

    if normalized_method == "GET" and sub == "/checklists":
        _handle_checklists(handler)
        return True

    if normalized_method == "POST" and sub == "/checklists/audit":
        body = _require_body(handler)
        if body is None:
            return True
        _handle_checklist_audit(handler, body)
        return True

    if normalized_method == "POST" and sub == "/bib-audit":
        body = _require_body(handler)
        if body is None:
            return True
        _handle_bib_audit(handler, body)
        return True

    if normalized_method == "POST" and sub == "/bib-audit/deduplicate":
        body = _require_body(handler)
        if body is None:
            return True
        _handle_bib_deduplicate(handler, body)
        return True

    if normalized_method == "POST" and sub == "/sample-size":
        body = _require_body(handler)
        if body is None:
            return True
        _handle_sample_size(handler, body)
        return True

    if normalized_method == "POST" and sub == "/repro-audit":
        body = _require_body(handler)
        if body is None:
            return True
        _handle_repro_audit(handler, body)
        return True

    return False
