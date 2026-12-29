"""Sandboxed local PDF page rasterization and LaTeX compilation helpers."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_MAX_PDF_INPUT_BYTES = 64 * 1024 * 1024
_MAX_PNG_BYTES = 12 * 1024 * 1024
_MAX_TEX_LOG_BYTES = 64 * 1024
_MAX_TEX_ASSET_BYTES = 32 * 1024 * 1024
_MAX_TEX_ASSET_FILES = 64
_SAFE_TEX_ASSET_EXTS = frozenset(
    {
        ".tex",
        ".bib",
        ".bst",
        ".cls",
        ".sty",
        ".png",
        ".jpg",
        ".jpeg",
        ".pdf",
        ".svg",
        ".eps",
    }
)


def _sandbox_binaries() -> tuple[str, str] | None:
    sandbox = shutil.which("bwrap")
    limits = shutil.which("prlimit")
    if not (sandbox and limits):
        return None
    return sandbox, limits


def pdf_render_available() -> bool:
    """True when sandboxed ``pdftoppm`` rendering is available on this host."""
    if _sandbox_binaries() is None:
        return False
    return shutil.which("pdftoppm") is not None


def tex_compile_command() -> tuple[str, str] | None:
    """Return ``(tool_name, path)`` for a sandboxable LaTeX compiler, if installed."""
    if _sandbox_binaries() is None:
        return None
    for name in ("tectonic", "latexmk"):
        found = shutil.which(name)
        if found:
            return name, found
    return None


def tex_compile_available() -> bool:
    """True when a sandboxable LaTeX compiler (tectonic or latexmk) is installed."""
    return tex_compile_command() is not None


def _ro_bind_existing(argv: list[str], paths: tuple[str, ...]) -> None:
    seen: set[str] = set()
    for raw in paths:
        if not raw:
            continue
        candidate = Path(raw)
        if not candidate.exists():
            continue
        key = str(candidate)
        if key not in seen:
            seen.add(key)
            argv.extend(("--ro-bind", key, key))
        resolved = candidate.resolve()
        rkey = str(resolved)
        if rkey != key and resolved.exists() and rkey not in seen:
            seen.add(rkey)
            argv.extend(("--ro-bind", rkey, rkey))


def render_pdf_page_png(pdf_bytes: bytes, page: int, dpi: int) -> bytes:
    """Render one PDF page to PNG bytes inside ``bwrap`` + ``prlimit``."""
    if not pdf_bytes or len(pdf_bytes) > _MAX_PDF_INPUT_BYTES:
        raise ValueError("PDF payload is empty or exceeds size limit")
    if page < 1 or page > 10000:
        raise ValueError("page out of range")
    if dpi < 72 or dpi > 288:
        raise ValueError("dpi out of range")
    binaries = _sandbox_binaries()
    renderer = shutil.which("pdftoppm")
    if binaries is None or not renderer:
        raise RuntimeError("pdf_render_unavailable")
    sandbox, limits = binaries

    argv = [
        limits,
        "--as=536870912",
        "--cpu=8",
        "--",
        sandbox,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    _ro_bind_existing(
        argv,
        (
            "/usr/lib",
            "/usr/lib64",
            "/lib",
            "/lib64",
            "/usr/share/poppler",
            "/usr/share/fonts",
            "/etc/fonts",
            "/etc/ld.so.cache",
            renderer,
        ),
    )
    argv.extend(
        (
            renderer,
            "-f",
            str(page),
            "-l",
            str(page),
            "-singlefile",
            "-r",
            str(dpi),
            "-png",
            "-",
        )
    )
    try:
        result = subprocess.run(
            argv,
            input=pdf_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError("pdf page render timed out") from None
    out = result.stdout or b""
    stderr_text = (result.stderr or b"").decode("utf-8", errors="replace").lower()
    if result.returncode != 0 or not out:
        if "wrong page range" in stderr_text or (result.returncode == 0 and not out):
            raise FileNotFoundError("pdf page not found")
        if "incorrect password" in stderr_text:
            raise ValueError("this PDF is protected with a password")
        if "syntax error" in stderr_text or "may not be a pdf" in stderr_text:
            raise ValueError("this PDF is damaged and cannot be shown")
        raise OSError("pdf render failed")
    if not out.startswith(_PNG_MAGIC) or len(out) > _MAX_PNG_BYTES:
        raise OSError("invalid or oversized PNG output")
    return out


def _safe_tex_filename(raw_name: str) -> str:
    base = Path(raw_name or "document.tex").name
    cleaned = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in base).strip("._")
    if not cleaned:
        cleaned = "document"
    if not cleaned.lower().endswith(".tex"):
        cleaned = f"{Path(cleaned).stem or 'document'}.tex"
    return cleaned


def _copy_bounded_assets(asset_dir: Path | None, workdir: Path) -> None:
    if asset_dir is None or not asset_dir.is_dir() or asset_dir.is_symlink():
        return
    resolved_dir = asset_dir.resolve()
    total_bytes = 0
    count = 0
    for entry in sorted(resolved_dir.iterdir(), key=lambda p: p.name):
        if count >= _MAX_TEX_ASSET_FILES:
            break
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.suffix.lower() not in _SAFE_TEX_ASSET_EXTS:
            continue
        resolved_entry = entry.resolve()
        if not resolved_entry.is_relative_to(resolved_dir):
            continue
        size = resolved_entry.stat().st_size
        if total_bytes + size > _MAX_TEX_ASSET_BYTES:
            continue
        (workdir / entry.name).write_bytes(resolved_entry.read_bytes())
        total_bytes += size
        count += 1


def compile_latex_sandboxed(
    source_text: str, tex_name: str, asset_dir: Path | None
) -> tuple[bool, bytes | None, str]:
    """Compile LaTeX source into a PDF inside ``bwrap`` + ``prlimit``."""
    cmd = tex_compile_command()
    if cmd is None:
        raise RuntimeError("tex_compile_unavailable")
    tool_name, tool_path = cmd
    binaries = _sandbox_binaries()
    assert binaries is not None
    sandbox, limits = binaries

    safe_name = _safe_tex_filename(tex_name)
    stem = Path(safe_name).stem

    with tempfile.TemporaryDirectory(prefix="osd-tex-") as tmp_str:
        workdir = Path(tmp_str)
        _copy_bounded_assets(asset_dir, workdir)
        (workdir / safe_name).write_text(source_text, encoding="utf-8")

        argv = [
            limits,
            "--as=1073741824",
            "--cpu=25",
            "--",
            sandbox,
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
        ]
        _ro_bind_existing(
            argv,
            (
                "/usr",
                "/lib",
                "/lib64",
                "/etc/fonts",
                "/etc/texmf",
                "/var/lib/texmf",
                tool_path,
            ),
        )
        argv.extend(("--bind", str(workdir), "/work", "--chdir", "/work"))
        if tool_name == "tectonic":
            argv.extend(
                (tool_path, "--chatter=minimal", "--outdir", "/work", f"/work/{safe_name}")
            )
        else:
            argv.extend(
                (
                    tool_path,
                    "-pdf",
                    "-interaction=nonstopmode",
                    "-halt-on-error",
                    "-no-shell-escape",
                    "-outdir=/work",
                    f"/work/{safe_name}",
                )
            )

        try:
            proc = subprocess.run(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
                check=False,
            )
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            proc = exc
            timed_out = True

        chunks: list[bytes] = []
        if getattr(proc, "stdout", None):
            chunks.append(proc.stdout)
        if getattr(proc, "stderr", None):
            chunks.append(proc.stderr)
        log_file = workdir / f"{stem}.log"
        if log_file.is_file():
            chunks.append(log_file.read_bytes())
        combined = b"\n".join(c for c in chunks if c)
        if timed_out:
            combined += b"\n! LaTeX compilation timed out after 30s.\n"
        log_text = combined[:_MAX_TEX_LOG_BYTES].decode("utf-8", errors="replace")

        pdf_file = workdir / f"{stem}.pdf"
        if (
            not timed_out
            and getattr(proc, "returncode", 1) == 0
            and pdf_file.is_file()
            and pdf_file.stat().st_size <= _MAX_PDF_INPUT_BYTES
        ):
            return True, pdf_file.read_bytes(), log_text
        return False, None, log_text
