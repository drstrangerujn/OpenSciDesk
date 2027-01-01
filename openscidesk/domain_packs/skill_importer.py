"""Local folder / ZIP / GitHub ``SKILL.md`` bundle importer.

Scans user directories, ``.zip`` archives or GitHub ``owner/repo[@ref]``
tarballs for ``SKILL.md`` frontmatter (``name``/``description``/``license``),
lists what it found, and imports selected skills into
``<data_dir>/imported_skills/`` with an enable/disable toggle.

Extraction is deliberately paranoid: archive members are read into memory and
rewritten by this module (never ``extractall``), relative paths are rejected
when they contain ``..``, are absolute, or carry a Windows drive prefix, and
symlink entries are skipped. A GitHub fetcher can be injected for offline
tests; the default fetches the codeload tarball over HTTPS.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import BinaryIO, Callable

SKILL_FILE_NAME = "SKILL.md"
SKILLS_DIR_NAME = "imported_skills"
USER_SKILLS_DIR_NAME = "user-skills"

_MAX_ENTRY_BYTES = 64 * 1024 * 1024
_MAX_TOTAL_BYTES = 256 * 1024 * 1024
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_TAR_MEMBERS = 10_000
_MAX_SKILLS_PER_ARCHIVE = 256
_MAX_TAR_BYTES = _MAX_TOTAL_BYTES + 16 * 1024 * 1024
_GITHUB_SPEC = re.compile(
    r"^([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})(?:@([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*))?$"
)
_GITHUB_REF = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
_KEY_VALUE = re.compile(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$")

_PERMITTED = {
    key.lower(): key for key in ("MIT", "Apache-2.0", "BSD-3-Clause", "CC0-1.0", "ISC")
}
_PERMITTED["cc0"] = "CC0-1.0"

Fetcher = Callable[[str], bytes]


@dataclass(frozen=True)
class FoundSkill:
    name: str
    description: str
    license: str
    origin: str
    source_entry: str
    read_files: Callable[[], dict[str, bytes]]

    def metadata(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "license": self.license,
            "origin": self.origin,
            "source_entry": self.source_entry,
        }


def parse_skill_md(text: str) -> dict:
    """Parse ``---`` frontmatter scalars (incl. ``|``/``>`` block scalars)."""
    match = re.match(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n?", text, re.DOTALL)
    if match is None:
        return {}
    return _parse_frontmatter_block(match.group(1))


def _parse_frontmatter_block(block: str) -> dict:
    meta: dict[str, str] = {}
    current_key: str | None = None
    buffer: list[str] = []
    for raw in block.splitlines():
        if raw[:1] in (" ", "\t"):
            if current_key is not None:
                buffer.append(raw.strip())
            continue
        if current_key is not None:
            meta[current_key] = "\n".join(buffer).strip()
            current_key, buffer = None, []
        kv = _KEY_VALUE.match(raw)
        if kv is None:
            continue
        key = kv.group(1).strip().lower()
        value = kv.group(2).strip()
        if value in ("|", ">", "|-", ">-", "|+", ">+"):
            current_key, buffer = key, []
        else:
            meta[key] = value.strip("\"'")
    if current_key is not None:
        meta[current_key] = "\n".join(buffer).strip()
    return meta


def _safe_rel(relative: str) -> str | None:
    """Normalize one archive member path; None when it is not safe to write."""
    if not relative or "\x00" in relative:
        return None
    path = PurePosixPath(relative.replace("\\", "/"))
    if path.is_absolute():
        return None
    parts = [part for part in path.parts if part not in (".",)]
    if not parts or any(part == ".." for part in parts):
        return None
    if any(":" in part for part in parts):
        return None
    return "/".join(parts)


def _sanitize_skill_name(raw: object) -> str:
    name = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(raw or "").strip()).strip("-.")
    return name or "unnamed-skill"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_fetcher(url: str) -> bytes:
    from openscidesk.osd import egress_sync
    from openscidesk.runtime.egress import EgressClient

    async def _get() -> bytes:
        async with EgressClient(max_redirects=0) as client:
            reply = await client.fetch(
                "GET",
                url,
                purpose="skill_import",
                max_bytes=_MAX_TAR_BYTES,
                timeout_s=30.0,
            )
            if reply.status >= 400:
                raise egress_sync.HttpStatusError(
                    reply.status, reply.body, reply.headers, reply.url
                )
            return reply.body

    return egress_sync._run_sync(_get())


def _read_folder_files(folder: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = sorted(
            d for d in dirnames if not os.path.islink(Path(dirpath) / d)
        )
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.is_symlink():
                continue
            rel = path.relative_to(folder).as_posix()
            if _safe_rel(rel) is None:
                continue
            files[rel] = path.read_bytes()
    return files


def _read_zip_files(zip_path: str, prefix: str) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    total = 0
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = _safe_rel(info.filename)
            if rel is None:
                raise ValueError(f"unsafe zip entry path: {info.filename!r}")
            if prefix:
                if not rel.startswith(prefix + "/"):
                    continue
                inner = rel[len(prefix) + 1 :]
            else:
                inner = rel
            if not inner:
                continue
            if info.file_size > _MAX_ENTRY_BYTES:
                raise ValueError(f"zip entry too large: {info.filename!r}")
            total += info.file_size
            if total > _MAX_TOTAL_BYTES:
                raise ValueError("skill bundle exceeds the total size limit")
            files[inner] = zf.read(info)
    return files


def _manifest_license(meta: dict) -> str:
    declared = [
        str(meta[key]).strip() for key in ("license_spdx", "license") if meta.get(key)
    ]
    if not declared:
        return ""
    license_id = _PERMITTED.get(declared[0].lower())
    if len(declared) > 1 and any(
        _PERMITTED.get(item.lower()) != license_id for item in declared[1:]
    ):
        return "conflicting license declarations"
    return license_id or declared[0]


def _skill_name_from(meta: dict, fallback: str) -> str:
    return _sanitize_skill_name(meta.get("name") or fallback)


def _scan_directory_found(root: Path, origin_label: str) -> list[FoundSkill]:
    root = Path(root).expanduser()
    if not root.is_dir():
        raise FileNotFoundError(f"skill directory not found: {root}")
    found: list[FoundSkill] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if not os.path.islink(Path(dirpath) / d)
        )
        if (
            SKILL_FILE_NAME not in filenames
            or (Path(dirpath) / SKILL_FILE_NAME).is_symlink()
        ):
            continue
        folder = Path(dirpath)
        meta = parse_skill_md((folder / SKILL_FILE_NAME).read_text(encoding="utf-8"))
        rel_folder = folder.relative_to(root).as_posix() if folder != root else ""
        prefix = f"{rel_folder}/" if rel_folder else ""
        found.append(
            FoundSkill(
                name=_skill_name_from(meta, folder.name),
                description=str(meta.get("description") or ""),
                license=_manifest_license(meta),
                origin=origin_label,
                source_entry=f"{prefix}{SKILL_FILE_NAME}",
                read_files=lambda folder=folder: _read_folder_files(folder),
            )
        )
    found.sort(key=lambda skill: skill.name)
    return found


def _scan_zip_found(path: Path, origin_label: str) -> list[FoundSkill]:
    path = Path(path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"zip archive not found: {path}")
    found: list[FoundSkill] = []
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = _safe_rel(info.filename)
            if rel is None:
                continue
            parts = PurePosixPath(rel).parts
            if parts[-1] != SKILL_FILE_NAME:
                continue
            if info.file_size > _MAX_MANIFEST_BYTES:
                raise ValueError(f"{SKILL_FILE_NAME} is too large: {info.filename!r}")
            if len(found) >= _MAX_SKILLS_PER_ARCHIVE:
                raise ValueError("zip archive contains too many skills")
            prefix = "/".join(parts[:-1])
            text = zf.read(info).decode("utf-8", errors="replace")
            meta = parse_skill_md(text)
            fallback = prefix.rsplit("/", 1)[-1] if prefix else path.stem
            found.append(
                FoundSkill(
                    name=_skill_name_from(meta, fallback),
                    description=str(meta.get("description") or ""),
                    license=_manifest_license(meta),
                    origin=origin_label,
                    source_entry=rel,
                    read_files=lambda zip_path=str(path), prefix=prefix: (
                        _read_zip_files(zip_path, prefix)
                    ),
                )
            )
    found.sort(key=lambda skill: skill.name)
    return found


class _BoundedTarReader:
    """Bound the decompressed stream, including tar headers and extensions."""

    def __init__(self, source: BinaryIO) -> None:
        self.source = source
        self.remaining = _MAX_TAR_BYTES

    def read(self, n: int) -> bytes:
        data = self.source.read(min(n, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise ValueError("GitHub archive exceeds the size limit")
        return data


def _scan_tarball_found(data: bytes, origin_label: str) -> list[FoundSkill]:
    files: dict[str, bytes] = {}
    total = 0
    compressed = io.BytesIO(data)
    stream = (
        gzip.GzipFile(fileobj=compressed)
        if data.startswith(b"\x1f\x8b")
        else compressed
    )
    with stream, tarfile.open(fileobj=_BoundedTarReader(stream), mode="r|") as tf:
        for count, member in enumerate(tf, start=1):
            if count > _MAX_TAR_MEMBERS:
                raise ValueError("GitHub archive contains too many entries")
            total += member.size
            if (
                member.size < 0
                or member.size > _MAX_ENTRY_BYTES
                or total > _MAX_TOTAL_BYTES
            ):
                raise ValueError("GitHub archive exceeds the size limit")
            if not member.isfile():
                continue
            rel = _safe_rel(member.name)
            if rel is None:
                raise ValueError("unsafe GitHub archive member path")
            if rel in files:
                raise ValueError("duplicate GitHub archive member path")
            extracted = tf.extractfile(member)
            if extracted is not None:
                files[rel] = extracted.read()
    manifests = [rel for rel in files if PurePosixPath(rel).name == SKILL_FILE_NAME]
    if len(manifests) > _MAX_SKILLS_PER_ARCHIVE:
        raise ValueError("GitHub archive contains too many skills")
    found = []
    for rel in manifests:
        prefix, _, _filename = rel.rpartition("/")
        parent = prefix + "/" if prefix else ""
        meta = parse_skill_md(files[rel].decode("utf-8", errors="replace"))
        found.append(
            FoundSkill(
                name=_skill_name_from(meta, PurePosixPath(prefix).name or "skill"),
                description=str(meta.get("description") or ""),
                license=_manifest_license(meta),
                origin=origin_label,
                source_entry=rel,
                read_files=lambda parent=parent: {
                    path[len(parent) :]: content
                    for path, content in files.items()
                    if path.startswith(parent)
                },
            )
        )
    return sorted(found, key=lambda skill: skill.name)


def _scan_github_found(
    repo: str, ref: str | None, fetcher: Fetcher | None
) -> list[FoundSkill]:
    match = _GITHUB_SPEC.match(str(repo or "").strip())
    if match is None:
        raise ValueError("repo must look like owner/repo[@ref]")
    owner, name, spec_ref = match.group(1), match.group(2), match.group(3) or ref
    ref_value = str(spec_ref or "HEAD").strip()
    if (
        ".." in owner
        or ".." in name
        or ".." in ref_value
        or _GITHUB_REF.fullmatch(ref_value) is None
    ):
        raise ValueError("invalid GitHub repository or ref")
    url = f"https://codeload.github.com/{owner}/{name}/tar.gz/{ref_value}"
    if fetcher is None:
        fetcher = _default_fetcher
    data = fetcher(url)
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("fetcher must return tarball bytes")
    return _scan_tarball_found(bytes(data), f"github:{owner}/{name}@{ref_value}")


class SkillImporter:
    """Scans and imports ``SKILL.md`` bundles into ``<data_dir>/imported_skills``."""

    def __init__(self, data_dir: Path | str) -> None:
        base = Path(data_dir).expanduser()
        self._base = base
        self._root = base / SKILLS_DIR_NAME
        self._user_skills_root = base / USER_SKILLS_DIR_NAME
        self._registry_path = self._root / "registry.json"

    def scan_directory(self, path: Path | str) -> list[dict]:
        root = Path(path).expanduser()
        return [
            skill.metadata() for skill in _scan_directory_found(root, f"dir:{root}")
        ]

    def import_directory(
        self,
        path: Path | str,
        name: str | None = None,
        *,
        skip_proprietary: bool = False,
    ) -> list[dict]:
        root = Path(path).expanduser()
        return self._import_found(
            _scan_directory_found(root, f"dir:{root}"),
            name,
            skip_proprietary=skip_proprietary,
        )

    def scan_zip(self, path: Path | str) -> list[dict]:
        archive = Path(path).expanduser()
        return [
            skill.metadata() for skill in _scan_zip_found(archive, f"zip:{archive}")
        ]

    def import_zip(
        self,
        path: Path | str,
        name: str | None = None,
        *,
        skip_proprietary: bool = False,
    ) -> list[dict]:
        archive = Path(path).expanduser()
        return self._import_found(
            _scan_zip_found(archive, f"zip:{archive}"),
            name,
            skip_proprietary=skip_proprietary,
        )

    def scan_github(
        self, repo: str, ref: str | None = None, fetcher: Fetcher | None = None
    ) -> list[dict]:
        return [skill.metadata() for skill in _scan_github_found(repo, ref, fetcher)]

    def import_github(
        self,
        repo: str,
        ref: str | None = None,
        name: str | None = None,
        fetcher: Fetcher | None = None,
        *,
        skip_proprietary: bool = False,
    ) -> list[dict]:
        return self._import_found(
            _scan_github_found(repo, ref, fetcher),
            name,
            skip_proprietary=skip_proprietary,
        )

    def _check_storage(self) -> None:
        paths = (self._base, self._root, self._user_skills_root, self._registry_path)
        if self._base.parent.name == "private-domain-packs":
            paths += (self._base.parent,)
        if any(path.is_symlink() for path in paths):
            raise ValueError("unsafe Skill storage")

    def list_skills(self) -> list[dict]:
        return [
            {**record, "path": str(self._root / name)}
            for name, record in sorted(self._load_registry()["skills"].items())
        ]

    def _assert_managed_mirror(self, name: str, record: dict | None) -> None:
        src = self._root / name
        dst = self._user_skills_root / name
        if src.is_symlink() or dst.is_symlink():
            raise ValueError("unsafe Skill package directory")
        if not dst.exists():
            return
        if record is None or not src.is_dir() or not dst.is_dir():
            raise ValueError("a saved personal Skill already uses this directory")
        original = _read_folder_files(src)
        active = _read_folder_files(dst)
        original.pop(".osd-github-origin.json", None)
        active.pop(".osd-github-origin.json", None)
        if active != original:
            raise ValueError("a saved personal Skill already uses this directory")

    def set_enabled(self, name: str, enabled: bool) -> dict:
        from openscidesk.osd.skills_versions import (
            SkillVersionService,
            _MATERIALIZE_LOCK,
        )

        with _MATERIALIZE_LOCK:
            state = self._load_registry()
            record = state["skills"].get(name)
            if record is None:
                raise KeyError(f"skill not found: {name}")
            self._assert_managed_mirror(name, record)
            src = self._root / name
            dst = self._user_skills_root / name
            self._user_skills_root.mkdir(parents=True, mode=0o700, exist_ok=True)
            with TemporaryDirectory(dir=self._base) as temp:
                staged = Path(temp) / "mirror"
                if enabled:
                    shutil.copytree(src, staged, symlinks=True)
                    _backup, rollback, finalize = SkillVersionService._swap_stage(
                        dst, staged
                    )
                elif dst.exists():
                    dst.rename(staged)

                    def rollback() -> None:
                        staged.rename(dst)

                    def finalize() -> None:
                        pass
                else:

                    def finalize() -> None:
                        pass

                    rollback = finalize
                try:
                    record["enabled"] = bool(enabled)
                    self._save_registry(state)
                except Exception:
                    rollback()
                    raise
                finalize()
            return {**record, "path": str(src)}

    def _import_found(
        self,
        found: list[FoundSkill],
        name: str | None,
        *,
        skip_proprietary: bool = False,
    ) -> list[dict]:
        filtered = []
        for skill in found:
            if name is not None and skill.name != name:
                continue
            if skill.license.lower() not in _PERMITTED:
                if skip_proprietary:
                    continue
                raise ValueError(
                    f"skill has a missing or disallowed license: {skill.name}"
                )
            filtered.append(skill)
        records = [self._install(skill) for skill in filtered]
        if name is not None and not records:
            raise KeyError(f"skill not found in bundle: {name}")
        return records

    def _install(self, skill: FoundSkill, *, overwrite: bool = True) -> dict:
        from openscidesk.osd.skills_versions import (
            SkillVersionService,
            _MATERIALIZE_LOCK,
        )

        files = skill.read_files()
        meta = parse_skill_md(files.get(SKILL_FILE_NAME, b"").decode("utf-8"))
        license_id = _PERMITTED.get(_manifest_license(meta).lower())
        if not license_id or license_id != _PERMITTED.get(skill.license.lower()):
            raise ValueError("skill license changed during import")
        # Nested recipes get their own manifest and license decision.
        nested = {
            Path(name).parent
            for name in files
            if name != SKILL_FILE_NAME and Path(name).name == SKILL_FILE_NAME
        }
        files = {
            name: data
            for name, data in files.items()
            if not any(parent in nested for parent in Path(name).parents)
        }
        if sum(map(len, files.values())) > _MAX_TOTAL_BYTES:
            raise ValueError("skill bundle exceeds the total size limit")
        name = skill.name
        if name != _sanitize_skill_name(name):
            raise ValueError("unsafe Skill name")
        dest = self._root / name
        mirror = self._user_skills_root / name
        digest = hashlib.sha256()
        for rel, data in sorted(files.items()):
            safe = _safe_rel(rel)
            if safe is None or safe != rel:
                raise ValueError("unsafe Skill package path")
            digest.update(safe.encode("utf-8") + b"\0")
            digest.update(hashlib.sha256(data).digest())
        repo, _, ref = (
            skill.origin[7:].partition("@")
            if skill.origin.startswith("github:")
            else ("", "", "")
        )
        record = {
            "name": name,
            "description": skill.description,
            "license": skill.license,
            "license_spdx": license_id,
            "source_repo": repo or meta.get("source_repo") or None,
            "imported_sha256": digest.hexdigest(),
            "source": skill.origin,
            "source_entry": skill.source_entry,
            "enabled": True,
            "imported_at": _now_iso(),
            "path": str(dest),
        }
        if repo:
            record["source_ref"] = ref
        with _MATERIALIZE_LOCK:
            state = self._load_registry()
            existing = state["skills"].get(name)
            if existing is not None and not overwrite:
                raise ValueError(
                    f"skill already installed: {name} (enable overwrite to replace)"
                )
            if existing is None and dest.exists():
                raise ValueError("a saved Skill source already uses this directory")
            self._assert_managed_mirror(name, existing)
            self._root.mkdir(parents=True, mode=0o700, exist_ok=True)
            self._user_skills_root.mkdir(parents=True, mode=0o700, exist_ok=True)
            with TemporaryDirectory(dir=self._base) as temp:
                source_stage = Path(temp) / "source"
                for rel, data in files.items():
                    target = source_stage / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                if repo:
                    (source_stage / ".osd-github-origin.json").write_text(
                        json.dumps(
                            {
                                "repo": repo,
                                "ref": ref,
                                "source_entry": skill.source_entry,
                                "imported_sha256": record["imported_sha256"],
                                "imported_at": record["imported_at"],
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                mirror_stage = Path(temp) / "mirror"
                shutil.copytree(source_stage, mirror_stage)
                _backup, undo_source, finish_source = SkillVersionService._swap_stage(
                    dest, source_stage
                )
                try:
                    _backup, undo_mirror, finish_mirror = (
                        SkillVersionService._swap_stage(mirror, mirror_stage)
                    )
                    try:
                        state["skills"][name] = record
                        self._save_registry(state)
                    except Exception:
                        undo_mirror()
                        raise
                except Exception:
                    undo_source()
                    raise
                finish_mirror()
                finish_source()
            return record

    def _load_registry(self) -> dict:
        self._check_storage()
        try:
            payload = json.loads(self._registry_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"skills": {}}
        skills = payload.get("skills") if isinstance(payload, dict) else None
        if not isinstance(skills, dict) or any(
            not isinstance(record, dict) or name != _sanitize_skill_name(name)
            for name, record in skills.items()
        ):
            raise ValueError("invalid imported Skill registry")
        return {"skills": skills}

    def _save_registry(self, state: dict) -> None:
        from openscidesk.domain_packs.registry import write_private_json

        write_private_json(self._registry_path, state)
