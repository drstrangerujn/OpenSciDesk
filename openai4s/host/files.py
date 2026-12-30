"""Workspace path boundary and read budgets shared by class-based file tools.

This service owns session-root resolution and confinement, plus the two
primitives that keep a bounded question from costing unbounded work: a line
reader with a byte budget, and a top-N selector with a memory bound. Concrete
read/write/edit/search behaviour still lives beside its schema in
``openai4s.tools``; the tools import these two lazily, so ``openai4s.tools``
-- which is on the CLI's startup path -- stays off the ~40 ms
``openai4s.host`` package import.
"""

from __future__ import annotations

import bisect
import codecs
import errno
import fnmatch
import os
import re
import secrets
import stat
import time
import unicodedata
import weakref
from collections import OrderedDict, deque
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterator

from openai4s.security.fsprobe import lstat_is_symlink

#: Basenames that carry a credential wherever they appear, matched
#: case-insensitively against the last path segment.
_SECRET_BASENAMES = (
    "*.env",
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    ".netrc",
    ".pgpass",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
    ".htpasswd",
)

#: Directories whose *contents* are credentials whatever the file is called.
#:
#: A basename-only denylist is not a fence around credentials, it is a fence
#: around credential-shaped *names*: `~/.aws/credentials`, `~/.ssh/known_hosts`
#: and `~/.ssh/authorized_keys` all passed it, because the secret lives in the
#: directory rather than in the name. The rest of this codebase already knows
#: that -- the kernel OS sandbox denies the whole `~/.ssh` subtree to a cell
#: (`security/sandbox._default_secret_read_denials`), the export boundary
#: matches every path segment (`server/session_package._is_secret_path`), and
#: the code classifier flags `~/.aws/credentials` in a cell. The host tool
#: plane was the one surface still matching only the last segment, so this
#: aligns it with three existing policies rather than inventing a fourth.
#:
#: Matched on any segment, the last one included: naming the directory itself
#: is the same request as naming a file in it.
#:
#: Measured before widening, over 182,494 files across real project trees and
#: 52,876 under `$HOME`: 2 and 10 additional denials respectively, every one of
#: them a genuine credential file (`.npmrc` auth tokens, `~/.ssh/*`,
#: `~/.config/gh/hosts.yml`). Zero additional denials in this repository. The
#: interactive cost of directory awareness is not the reason to keep a
#: basename-only denylist; there is no such cost to speak of.
_SECRET_DIR_SEGMENTS = frozenset(
    {".ssh", ".aws", ".gnupg", ".docker", ".kube", ".azure"}
)

#: Credential directories that only bear credentials under a specific parent,
#: matched as an adjacent run of segments: `gcloud` and `gh` on their own are
#: ordinary words, and a substring test over the joined path would also match
#: `notes/.config/gcloud-migration-plan.md`.
_SECRET_DIR_SEQUENCES = ((".config", "gcloud"), (".config", "gh"))

#: Private directories inside this app's own state roots. Every sequence built
#: from them ends in one of these names, already in normalized spelling.
_INSTANCE_SECRET_DIRS = (
    "chatgpt-plan",
    "backups",
    "updates",
    "private-domain-packs",
    "user-skills",
    "imported_skills",
)
_INSTANCE_SECRET_DIR_NAMES = frozenset(_INSTANCE_SECRET_DIRS)

#: Names credential-bearing often enough to refuse when *no human will ever
#: see the path*, and not often enough to refuse when one will.
#:
#: This is the second tier, and it exists because the same table cannot serve
#: both call sites. `config.json` is the whole argument: it is the Docker
#: registry auth file and it is also an utterly ordinary filename -- 7 of the 8
#: paths this tier adds over `is_secret_path` under `$HOME`, and 2 of 2 under
#: `~/Documents`, were ordinary `config.json` files. Refusing those in
#: `is_secret_path` would deny an interactive read with no approval path (the
#: denylist is a hard pre-gate, not a prompt), to buy nothing: under `.docker/`
#: the directory rule already catches it.
#:
#: For automatic approval the trade runs the other way. A match is promoted to
#: an audited `ask`: an attached human can review the false positive, while a
#: headless run refuses it instead of guessing. Use this one from that review
#: policy; use `is_secret_path` for the unconditional tool pre-gate.
_UNATTENDED_SECRET_BASENAMES = frozenset(
    {
        "credentials",
        "credentials.json",
        "service-account.json",
        "service_account.json",
        "known_hosts",
        "authorized_keys",
        "hosts.yml",
        "hosts.json",
        "token.json",
        "access-token",
        "config.json",
    }
)


#: The same patterns as one expression: a workspace scan tries every name.
_SECRET_BASENAME = re.compile("|".join(map(fnmatch.translate, _SECRET_BASENAMES)))

#: The last name of every credential directory or sequence. A path that holds
#: none of them is not inside one.
_SECRET_DIR_ENDINGS = (
    _SECRET_DIR_SEGMENTS
    | _INSTANCE_SECRET_DIR_NAMES
    | {sequence[-1] for sequence in _SECRET_DIR_SEQUENCES}
)

#: A background job may write into the workspace while a file tool inspects it.
_MAX_DIRECTORY_SCANS = 50
_MAX_WORKSPACE_SCANS = 5
#: Linux before 6.13 stamps file times once per timer tick: 10 ms at the
#: slowest common setting (CONFIG_HZ=100).
_CTIME_TICK_NS = 10_000_000


def _normalize_policy_segment(value: str) -> str:
    """Filesystem-compatible case normalization shared by every policy path.

    Default macOS filesystems treat spellings such as ``.Kube`` and ``.kube``,
    or NFC/NFD forms such as ``Café`` and ``Café``, as the same object.
    Case-folding plus NFC keeps the raw gate, complete directory inventory, and
    prospective-path matching aligned with that identity; an incomplete
    inventory fails closed instead of weakening this normalization.
    """

    return unicodedata.normalize("NFC", value.casefold())


def _path_segments(path: str) -> tuple[str, ...]:
    """Case-folded path segments with both separators normalized."""
    normalized = (path or "").replace("\\", "/").strip()
    return tuple(
        _normalize_policy_segment(part)
        for part in normalized.split("/")
        if part and part != "."
    )


def _secret_directory_sequences() -> tuple[tuple[str, ...], ...]:
    """Include instance state without classifying unrelated backup folders."""
    roots = [Path.home() / ".openai4s", Path.home() / ".openscidesk"]
    configured = os.environ.get("OPENAI4S_DATA_DIR")
    if configured:
        roots.append(Path(configured).expanduser())
    sequences = list(_SECRET_DIR_SEQUENCES)
    for root in roots:
        for spelling in (root, root.resolve()):
            for name in _INSTANCE_SECRET_DIRS:
                sequences.append(_path_segments(str(spelling / name)))
    return tuple(sequences)


def _sequences_possible_in(
    segments: tuple[str, ...],
) -> tuple[tuple[str, ...], ...]:
    """The credential sequences that could occur in normalized ``segments``.

    An instance sequence ends in one of six fixed names, so a path without any
    of them cannot contain one. Resolving the state roots to find that out used
    to be nearly the whole cost of classifying a file, and a workspace scan
    classifies every segment of every file. Nothing is cached: a path that does
    hold such a name is still checked against freshly resolved roots.
    """
    if _INSTANCE_SECRET_DIR_NAMES.isdisjoint(segments):
        return _SECRET_DIR_SEQUENCES
    return _secret_directory_sequences()


def _has_secret_directory(segments: tuple[str, ...]) -> bool:
    """Whether any segment (or adjacent run) names a credential directory."""
    if any(segment in _SECRET_DIR_SEGMENTS for segment in segments):
        return True
    for sequence in _sequences_possible_in(segments):
        span = len(sequence)
        for start in range(len(segments) - span + 1):
            if segments[start : start + span] == sequence:
                return True
    return False


def is_secret_path(path: str) -> bool:
    """Return whether a path is on the host tool secret denylist.

    Directory-aware: a credential-bearing parent segment refuses the read even
    when the basename is generic. Callers pass a workspace-*relative* path, so
    a workspace that itself sits inside a credential directory stays readable
    -- the same carve-out `_default_secret_read_denials` makes for the kernel,
    and for the same reason: a boundary that denies its own root is unusable
    rather than strict.
    """
    segments = _path_segments(path)
    if not segments:
        return False
    if _SECRET_BASENAME.match(segments[-1]):
        return True
    return _has_secret_directory(segments)


def splits_secret_directory(path: str) -> bool:
    """Whether a root ends partway through a credential directory sequence.

    Paths under a root are classified relative to it, so a root such as
    ``~/.config`` would turn ``.config/gcloud`` into a bare ``gcloud`` that no
    sequence matches. Such a root cannot be granted as a whole.
    """
    segments = _path_segments(path)
    return any(
        segments[-size:] == sequence[:size]
        for sequence in _SECRET_DIR_SEQUENCES
        for size in range(1, len(sequence))
    )


def is_credential_path(path: str) -> bool:
    """``is_secret_path`` widened for automatic approval review.

    The one predicate for the allow-to-ask fence, so its automatic reviewer
    does not carry a private copy that drifts from the copy the tools enforce.
    See `_UNATTENDED_SECRET_BASENAMES` for why the two tiers are not one.
    """
    segments = _path_segments(path)
    if not segments:
        return False
    return is_secret_path(path) or segments[-1] in _UNATTENDED_SECRET_BASENAMES


class _UnsafeAliasInspection(ValueError):
    """A secret-alias check could not prove that a path is safe."""


def _traverses_secret_symlink_path(workspace: Path, path: Path) -> bool:
    """Whether a stable symlink chain names a secret path before resolving.

    ``Path.resolve()`` deliberately forgets the names used to reach a file. If
    ``.ssh`` is itself a symlink to ``vault``, resolving an innocuous alias to
    ``.ssh/known_hosts`` leaves only ``vault/known_hosts`` for the final check.
    Walk the chain lexically as well, so every intermediate destination is
    classified before its credential-bearing segment disappears.

    This complements the final canonical-path check. Secure I/O callers still
    acquire the later object through an fd-relative no-follow traversal.
    """
    if path.is_absolute():
        try:
            inside = path.relative_to(workspace)
        except ValueError:
            raise _UnsafeAliasInspection(
                "path escapes the workspace during secret alias inspection"
            ) from None
        current = workspace
        pending = deque(inside.parts)
    else:
        current = workspace
        pending = deque(path.parts)

    symlink_hops = 0
    while pending:
        segment = pending.popleft()
        if segment in ("", "."):
            continue
        if segment == "..":
            # Apply `..` to the already-resolved prefix. Calling abspath on the
            # whole candidate first is wrong for `link/..`: POSIX applies the
            # parent step to the link destination, not to the link's spelling.
            current = current.parent
            try:
                current.relative_to(workspace)
            except ValueError:
                raise _UnsafeAliasInspection(
                    "path escapes the workspace during secret alias inspection"
                ) from None
            continue

        current /= segment
        current_inside: Path | None
        try:
            current_inside = current.relative_to(workspace)
        except ValueError:
            current_inside = None
        if current_inside is not None and is_secret_path(str(current_inside)):
            return True

        try:
            is_link = lstat_is_symlink(current)
        except OSError as error:
            raise _UnsafeAliasInspection(
                "secret alias inspection could not read the path"
            ) from error
        if not is_link:
            continue

        symlink_hops += 1
        if symlink_hops > 40:
            raise _UnsafeAliasInspection("secret alias inspection exceeded link limit")
        try:
            destination = Path(os.readlink(current))
        except OSError as error:
            raise _UnsafeAliasInspection(
                "secret alias inspection could not read a link"
            ) from error
        if destination.is_absolute():
            try:
                inside_destination = destination.relative_to(workspace)
            except ValueError:
                raise _UnsafeAliasInspection(
                    "path escapes the workspace during secret alias inspection"
                ) from None
            current = workspace
            destination_parts = inside_destination.parts
        else:
            current = current.parent
            destination_parts = destination.parts
        pending.extendleft(reversed(destination_parts))
    return False


def _instance_secret_entries_for_workspace(
    workspace: Path, *, extra_data_dir: Path | None = None
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Resolved instance credential entries strictly inside ``workspace``.

    Shares the canonical denial list from ``openai4s.security.sandbox`` so the
    host file tools and the kernel OS sandbox cannot drift. Returns an empty
    tuple for ordinary project workspaces that do not contain an instance data
    directory, keeping the common path free of extra filesystem lookups.
    """
    from openai4s.security.sandbox import (
        _instance_data_dirs,
        _instance_secret_entries,
    )

    try:
        resolved_ws = workspace.resolve()
    except (OSError, RuntimeError):
        resolved_ws = workspace
    ws_segments = _path_segments(str(resolved_ws))
    if not ws_segments:
        return ()

    candidate_roots: list[Path] = list(_instance_data_dirs())
    if extra_data_dir is not None:
        try:
            resolved_extra = extra_data_dir.expanduser().resolve()
        except (OSError, RuntimeError):
            resolved_extra = extra_data_dir.expanduser()
        if resolved_extra != resolved_ws:
            candidate_roots.append(resolved_extra)

    seen_roots: set[str] = set()
    entries: list[tuple[str, tuple[str, ...]]] = []
    seen_entries: set[tuple[str, tuple[str, ...]]] = set()

    def _add(kind: str, path_text: str) -> None:
        segs = _path_segments(path_text)
        if (
            len(segs) > len(ws_segments)
            and segs[: len(ws_segments)] == ws_segments
        ):
            item = (kind, segs)
            if item not in seen_entries:
                seen_entries.add(item)
                entries.append(item)

    for root in candidate_roots:
        for spelling in (root, root.resolve() if root.exists() else root):
            key = str(spelling)
            if key in seen_roots:
                continue
            seen_roots.add(key)
            root_segs = _path_segments(key)
            if not (
                len(root_segs) > len(ws_segments)
                and root_segs[: len(ws_segments)] == ws_segments
            ):
                continue
            raw_entries = list(_instance_secret_entries(spelling))
            raw_entries.append(("literal", str(spelling / ".env")))
            for name in _INSTANCE_SECRET_DIRS:
                raw_entries.append(("subpath", str(spelling / name)))
            for kind, raw_path in raw_entries:
                _add(kind, raw_path)
                try:
                    resolved = str(Path(raw_path).resolve())
                except (OSError, RuntimeError):
                    resolved = raw_path
                if resolved != raw_path:
                    _add(kind, resolved)
    return tuple(entries)


def _segments_match_instance_secret(
    segments: tuple[str, ...],
    entries: tuple[tuple[str, tuple[str, ...]], ...],
) -> bool:
    """Whether normalized absolute ``segments`` match an instance secret rule."""
    if not entries or not segments:
        return False
    for kind, entry_segs in entries:
        n = len(entry_segs)
        if kind == "literal":
            if segments == entry_segs:
                return True
        elif kind == "subpath":
            if len(segments) >= n and segments[:n] == entry_segs:
                return True
        elif kind == "prefix":
            if (
                len(segments) >= n
                and segments[: n - 1] == entry_segs[:-1]
                and segments[n - 1].startswith(entry_segs[-1])
            ):
                return True
    return False


class _SecretAliasSnapshot:
    """One bounded tool-call inventory of credential-bearing aliases.

    Reverse symlink lookup does not exist: proving that ``vault/file`` is not
    also named ``nested/.ssh/file`` requires inspecting the workspace, not only
    the target's ancestors. The inventory therefore completes a no-follow DFS
    before answering its first candidate. It retains only canonical secret
    roots/exact files and prospective sequence parents; work is capped by the
    shared entry/time budgets, and any unreadable or incomplete walk refuses
    the operation instead of treating missing evidence as safety.

    The snapshot is deliberately operation-scoped. It remains a static policy
    inventory, so secure I/O callers pair it with descriptor-relative,
    no-follow traversal and validate the exact opened inode they consume. A
    cross-operation negative cache would turn ordinary later file creation
    into a persistent bypass and is not used.
    """

    def __init__(
        self,
        workspace: Path,
        *,
        include_unattended_basenames: bool = False,
        extra_data_dir: Path | None = None,
    ) -> None:
        self.workspace = workspace
        self._include_unattended_basenames = include_unattended_basenames
        self._workspace_segments = _path_segments(str(workspace))
        self._instance_entries = _instance_secret_entries_for_workspace(
            workspace, extra_data_dir=extra_data_dir
        )
        self._deadline = time.monotonic() + MAX_SCAN_SECONDS
        self._remaining_entries = MAX_SCAN_ENTRIES
        self._prepared = False
        self._workspace_identity: tuple[int, int] | None = None
        self._secret_roots: tuple[Path, ...] = ()
        self._secret_root_identities: frozenset[tuple[int, int]] = frozenset()
        self._secret_exact: frozenset[Path] = frozenset()
        self._secret_exact_identities: frozenset[tuple[int, int]] = frozenset()
        self._sequence_parents: tuple[
            tuple[Path, tuple[str, ...], tuple[int, int] | None], ...
        ] = ()

    def is_instance_secret(self, target: Path) -> bool:
        """Whether resolved ``target`` hits an instance credential entry."""
        if not self._instance_entries:
            return False
        return _segments_match_instance_secret(
            _path_segments(str(target)), self._instance_entries
        )

    def is_instance_secret_relative(self, relative: str) -> bool:
        """Whether workspace-relative ``relative`` hits an instance secret."""
        if not self._instance_entries:
            return False
        rel_segs = _path_segments(relative)
        if not rel_segs:
            return False
        return _segments_match_instance_secret(
            self._workspace_segments + rel_segs, self._instance_entries
        )

    def _check_time(self) -> None:
        if self._prepared:
            return
        if time.monotonic() > self._deadline:
            raise _UnsafeAliasInspection(
                f"secret alias inspection timed out after {MAX_SCAN_SECONDS}s "
                "(narrow the workspace directory if it is very large)"
            )

    def _consume_entry(self) -> None:
        self._check_time()
        if self._remaining_entries <= 0:
            raise _UnsafeAliasInspection(
                f"secret alias inspection exceeded its {MAX_SCAN_ENTRIES:,}-entry "
                "budget (narrow the workspace directory to a smaller project folder)"
            )
        self._remaining_entries -= 1

    def _signature(
        self, directory: Path, *, missing_ok: bool = False
    ) -> tuple[int, int, int, int, int] | None:
        self._check_time()
        try:
            metadata = directory.stat()
        except FileNotFoundError:
            if missing_ok:
                # A `.config` symlink may deliberately point at a directory a
                # later write would create. Its prospective canonical suffix
                # is still recorded even though there are no children to scan.
                return None
            raise _UnsafeAliasInspection(
                "secret alias inventory changed while it was scanned"
            ) from None
        except OSError as error:
            raise _UnsafeAliasInspection(
                "secret alias inspection could not stat a directory"
            ) from error
        return (
            int(metadata.st_dev),
            int(metadata.st_ino),
            int(metadata.st_mtime_ns),
            int(metadata.st_ctime_ns),
            int(metadata.st_mode),
        )

    def _resolve_candidate(self, candidate: Path) -> Path:
        self._check_time()
        try:
            return candidate.resolve()
        except (OSError, RuntimeError) as error:
            raise _UnsafeAliasInspection(
                "secret alias inspection could not resolve a candidate"
            ) from error

    def _resolve_subtree_candidate(self, candidate: Path) -> Path:
        """Resolve a directory-shaped alias without inventorying outside."""

        resolved = self._resolve_candidate(candidate)
        try:
            resolved.relative_to(self.workspace)
        except ValueError:
            # Following a credential directory outside to search for a later
            # symlink back in would cross the workspace inspection boundary.
            # Ignoring it is also unsafe, so refuse the operation instead.
            raise _UnsafeAliasInspection(
                "secret directory alias leaves the workspace"
            ) from None
        return resolved

    def _resolve_inside_candidate(self, candidate: Path, *, kind: str) -> Path:
        resolved = self._resolve_candidate(candidate)
        try:
            resolved.relative_to(self.workspace)
        except ValueError:
            raise _UnsafeAliasInspection(
                f"secret {kind} alias leaves the workspace"
            ) from None
        return resolved

    def _identity(self, candidate: Path, *, missing_ok: bool) -> tuple[int, int] | None:
        self._check_time()
        try:
            metadata = candidate.stat()
        except FileNotFoundError:
            if missing_ok:
                return None
            raise _UnsafeAliasInspection(
                "secret alias target changed during inspection"
            ) from None
        except OSError as error:
            raise _UnsafeAliasInspection(
                "secret alias inspection could not stat a target"
            ) from error
        return (int(metadata.st_dev), int(metadata.st_ino))

    @staticmethod
    def _policy_relative(path: Path, parent: Path) -> tuple[str, ...] | None:
        """Component-relative path under the policy's case-fold semantics."""

        path_parts = path.parts
        parent_parts = parent.parts
        if len(path_parts) < len(parent_parts):
            return None
        normalized_path = tuple(
            _normalize_policy_segment(part) for part in path_parts[: len(parent_parts)]
        )
        normalized_parent = tuple(
            _normalize_policy_segment(part) for part in parent_parts
        )
        if normalized_path != normalized_parent:
            return None
        return path_parts[len(parent_parts) :]

    def _target_ancestor_identities(
        self, target: Path
    ) -> tuple[tuple[Path, tuple[int, int]], ...]:
        """Existing target/ancestors, retaining target spelling for suffixes."""

        ancestors: list[tuple[Path, tuple[int, int]]] = []
        cursor = target
        while True:
            identity = self._identity(cursor, missing_ok=True)
            if identity is not None:
                ancestors.append((cursor, identity))
            if cursor == self.workspace:
                break
            parent = cursor.parent
            if parent == cursor:
                break
            cursor = parent
        return tuple(ancestors)

    @staticmethod
    def _secret_root_length(parts: tuple[str, ...]) -> int | None:
        """Length through the first credential-directory run in ``parts``."""

        normalized = tuple(_normalize_policy_segment(part) for part in parts)
        sequences = _sequences_possible_in(normalized)
        for start, segment in enumerate(normalized):
            if segment in _SECRET_DIR_SEGMENTS:
                return start + 1
            for sequence in sequences:
                span = len(sequence)
                if normalized[start : start + span] == sequence:
                    return start + span
        return None

    def _is_secret_basename(self, normalized: str) -> bool:
        return _SECRET_BASENAME.match(normalized) is not None or (
            self._include_unattended_basenames
            and normalized in _UNATTENDED_SECRET_BASENAMES
        )

    def _entry_is_dir(self, entry: os.DirEntry[str], *, follow: bool) -> bool:
        try:
            return entry.is_dir(follow_symlinks=follow)
        except OSError as error:
            raise _UnsafeAliasInspection(
                "secret alias inspection could not classify an entry"
            ) from error

    def _entry_is_symlink(self, entry: os.DirEntry[str]) -> bool:
        try:
            return entry.is_symlink()
        except OSError as error:
            raise _UnsafeAliasInspection(
                "secret alias inspection could not classify a link"
            ) from error

    def _matching_children(self, directory: Path, wanted: str) -> list[Path]:
        """Complete direct-child scan used only below a `.config` symlink."""

        before = self._signature(directory, missing_ok=True)
        if before is None or not stat.S_ISDIR(before[-1]):
            return []
        matches: list[Path] = []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    self._consume_entry()
                    if _normalize_policy_segment(entry.name) == wanted:
                        matches.append(directory / entry.name)
        except FileNotFoundError:
            return []
        except OSError as error:
            raise _UnsafeAliasInspection(
                "secret alias inspection could not scan a sequence directory"
            ) from error
        after = self._signature(directory, missing_ok=True)
        if before != after:
            raise _UnsafeAliasInspection(
                "secret alias inventory changed while it was scanned"
            )
        return matches

    def _list_directory(
        self, directory: Path, visited: set[tuple[int, int]]
    ) -> tuple[tuple[int, int], list[os.DirEntry[str]]]:
        """One complete listing of ``directory``, which must not change meanwhile.

        Only the listing itself has to be undisturbed, not the classification
        of its names, and a listing that a running job disturbed is read again.
        On kernels with coarse file timestamps (e.g. Linux before 6.13), a
        mutation within the same timer tick leaves ``st_ctime_ns`` unchanged,
        so a recent directory is accepted only after two consecutive listings
        produce the same ``(name, inode)`` set.
        """

        previous_before: tuple[int, int, int, int, int] | None = None
        previous_entries: set[tuple[str, int]] | None = None
        for _ in range(_MAX_DIRECTORY_SCANS):
            started_ns = time.time_ns()
            before = self._signature(directory, missing_ok=True)
            if before is None:
                raise FileNotFoundError(directory)
            if not stat.S_ISDIR(before[-1]):
                raise _UnsafeAliasInspection(
                    "secret alias inventory encountered a non-directory"
                )
            if (before[0], before[1]) in visited:
                return (before[0], before[1]), []
            try:
                with os.scandir(directory) as found:
                    # One more than the budget, so that the caller refuses.
                    entries = list(islice(found, self._remaining_entries + 1))
            except FileNotFoundError:
                raise
            except OSError as error:
                raise _UnsafeAliasInspection(
                    "secret alias inventory could not scan the workspace"
                ) from error
            if self._signature(directory, missing_ok=True) != before:
                previous_before = None
                previous_entries = None
                continue
            # If the listing already overflows the budget, let the caller refuse
            # without issuing a verification scan or inspecting extra entries.
            if len(entries) > self._remaining_entries:
                return (before[0], before[1]), entries
            # If st_ctime_ns was already strictly older than one coarse tick
            # when this listing began, any mutation during it must advance
            # st_ctime_ns. Otherwise (including if the clock moved backwards),
            # require two matching (name, inode) snapshots before trusting it.
            if started_ns - before[3] > _CTIME_TICK_NS:
                return (before[0], before[1]), entries
            try:
                entry_keys = {(entry.name, entry.inode()) for entry in entries}
            except OSError as error:
                raise _UnsafeAliasInspection(
                    "secret alias inventory could not classify an entry"
                ) from error
            if previous_before == before and previous_entries == entry_keys:
                return (before[0], before[1]), entries
            previous_before = before
            previous_entries = entry_keys
        raise _UnsafeAliasInspection(
            "secret alias inventory changed while it was scanned"
        )

    def _scan_workspace(
        self,
    ) -> tuple[set[Path], set[Path], dict[Path, str], set[Path]]:
        """Return subtree, exact, sequence-prefix and symlink-prefix candidates."""

        subtree_candidates: set[Path] = set()
        exact_candidates: set[Path] = set()
        sequence_candidates: dict[Path, str] = {}
        sequence_aliases: set[Path] = set()
        # With each directory, the length of its credential root (None: outside).
        stack: list[tuple[Path, int | None]] = [(self.workspace, None)]
        visited: set[tuple[int, int]] = set()
        restarts = 0

        while stack:
            directory, inside_root = stack.pop()
            try:
                identity, entries = self._list_directory(directory, visited)
            except FileNotFoundError:
                # A running job removed or moved a directory. It may now sit in
                # a directory already read, so read the workspace again. What
                # was found stays.
                restarts += 1
                if restarts >= _MAX_WORKSPACE_SCANS:
                    raise _UnsafeAliasInspection(
                        "secret alias inventory changed while it was scanned"
                    ) from None
                stack = [(self.workspace, None)]
                visited.clear()
                continue
            visited.add(identity)
            for entry in entries:
                self._consume_entry()
                normalized = _normalize_policy_segment(entry.name)
                nofollow_directory = self._entry_is_dir(entry, follow=False)

                # Nearly every name is ordinary, so a path is built only for
                # the few that are not. Outside a credential root, only a name
                # that is one or ends a sequence can start one.
                root_length = inside_root
                if root_length is None and normalized in _SECRET_DIR_ENDINGS:
                    root_length = self._secret_root_length(
                        (directory / entry.name).relative_to(self.workspace).parts
                    )
                if root_length is not None:
                    path = directory / entry.name
                    parts = path.relative_to(self.workspace).parts
                    subtree_candidates.add(
                        self.workspace.joinpath(*parts[:root_length])
                    )
                    if len(parts) > root_length:
                        if self._entry_is_dir(entry, follow=True):
                            subtree_candidates.add(path)
                        else:
                            exact_candidates.add(path)
                elif self._is_secret_basename(normalized):
                    exact_candidates.add(directory / entry.name)

                if any(item[0] == normalized for item in _SECRET_DIR_SEQUENCES):
                    path = directory / entry.name
                    sequence_candidates[path] = normalized
                    if not nofollow_directory:
                        sequence_aliases.add(path)

                if nofollow_directory:
                    stack.append((directory / entry.name, root_length))

        return (
            subtree_candidates,
            exact_candidates,
            sequence_candidates,
            sequence_aliases,
        )

    def _collect_secret_descendants(
        self, roots: set[Path]
    ) -> tuple[set[Path], set[Path], set[tuple[int, int]], set[tuple[int, int]]]:
        """Expand secret roots and collect file identities below them.

        The workspace DFS intentionally does not follow `.ssh -> vault`, so it
        sees `vault/file` before knowing that the same tree is credential data.
        This bounded second pass over only the resolved secret roots records
        file identities too, preventing a hardlink outside the tree from
        shedding that classification.
        """

        canonical_roots = set(roots)
        exact_paths: set[Path] = set()
        root_identities: set[tuple[int, int]] = set()
        exact_identities: set[tuple[int, int]] = set()
        stack = list(roots)
        visited: set[tuple[int, int]] = set()

        while stack:
            directory = stack.pop()
            before = self._signature(directory, missing_ok=True)
            if before is None:
                continue
            identity = (before[0], before[1])
            if not stat.S_ISDIR(before[-1]):
                exact_paths.add(directory)
                exact_identities.add(identity)
                continue
            root_identities.add(identity)
            if identity in visited:
                continue
            visited.add(identity)
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        self._consume_entry()
                        path = directory / entry.name
                        if self._entry_is_dir(entry, follow=False):
                            stack.append(path)
                            continue
                        if self._entry_is_symlink(entry):
                            linked_root = self._resolve_subtree_candidate(path)
                            if linked_root not in canonical_roots:
                                canonical_roots.add(linked_root)
                                stack.append(linked_root)
                            continue
                        exact_paths.add(
                            self._resolve_inside_candidate(path, kind="file")
                        )
                        file_identity = self._identity(path, missing_ok=True)
                        if file_identity is not None:
                            exact_identities.add(file_identity)
            except OSError as error:
                raise _UnsafeAliasInspection(
                    "secret alias inspection could not scan a secret root"
                ) from error
            after = self._signature(directory, missing_ok=True)
            if before != after:
                raise _UnsafeAliasInspection(
                    "secret alias inventory changed while it was scanned"
                )

        return canonical_roots, exact_paths, root_identities, exact_identities

    def _prepare(self) -> None:
        if self._prepared:
            return
        workspace_identity = self._identity(self.workspace, missing_ok=False)
        assert workspace_identity is not None
        (
            subtree_candidates,
            exact_candidates,
            sequence_candidates,
            sequence_aliases,
        ) = self._scan_workspace()

        sequence_parents: set[tuple[Path, tuple[str, ...], tuple[int, int] | None]] = (
            set()
        )
        for candidate, first in sequence_candidates.items():
            parent = self._resolve_subtree_candidate(candidate)
            parent_identity = self._identity(parent, missing_ok=True)
            for sequence in _secret_directory_sequences():
                if sequence[0] == first:
                    sequence_parents.add((parent, sequence[1:], parent_identity))

        # A real `.config` directory was already walked above. A symlink was
        # intentionally not followed by the workspace DFS, so inspect only its
        # fixed sequence children and retain no ordinary entry.
        for candidate in sequence_aliases:
            first = _normalize_policy_segment(candidate.name)
            for sequence in _secret_directory_sequences():
                if sequence[0] != first:
                    continue
                level = [candidate]
                for segment in sequence[1:]:
                    level = [
                        child
                        for directory in level
                        for child in self._matching_children(directory, segment)
                    ]
                subtree_candidates.update(level)

        canonical_roots = {
            self._resolve_subtree_candidate(path) for path in subtree_candidates
        }
        (
            canonical_roots,
            descendant_exact,
            root_identities,
            descendant_identities,
        ) = self._collect_secret_descendants(canonical_roots)
        self._secret_roots = tuple(sorted(canonical_roots, key=str))
        self._secret_root_identities = frozenset(root_identities)

        resolved_exact: set[Path] = set(descendant_exact)
        exact_identities: set[tuple[int, int]] = set(descendant_identities)
        for path in exact_candidates:
            self._check_time()
            try:
                resolved = path.resolve()
            except (OSError, RuntimeError):
                # A self-looping or broken exact-file alias (e.g. `.env -> .env`)
                # cannot resolve to an in-workspace regular file; direct access
                # is still refused by the escape/loop/basename checks.
                continue
            try:
                resolved.relative_to(self.workspace)
            except ValueError:
                # An exact-file alias pointing outside the workspace (e.g. a
                # `.env` or `*.pem` symlink to `/etc/...`) cannot alias an
                # in-workspace file; access through it is refused by the
                # workspace escape check. Ignore it so unrelated reads work.
                continue
            resolved_exact.add(resolved)
            try:
                identity = path.stat()
            except OSError:
                continue
            exact_identities.add((int(identity.st_dev), int(identity.st_ino)))
        self._secret_exact = frozenset(resolved_exact)
        self._secret_exact_identities = frozenset(exact_identities)
        self._sequence_parents = tuple(
            sorted(sequence_parents, key=lambda item: (str(item[0]), item[1]))
        )
        if self._identity(self.workspace, missing_ok=False) != workspace_identity:
            raise _UnsafeAliasInspection(
                "workspace root changed during secret alias inspection"
            )
        self._workspace_identity = workspace_identity
        self._prepared = True

    def contains(self, target: Path) -> bool:
        """Whether a named credential directory resolves over ``target``.

        The lexical walk catches ``notes -> .ssh/known_hosts``. This snapshot
        additionally catches ``notes -> vault/known_hosts`` when a separate
        case-insensitive ``.ssh -> vault`` alias names the same canonical tree.
        """

        if self.is_instance_secret(target):
            return True
        try:
            target.relative_to(self.workspace)
        except ValueError:
            return False
        self._prepare()
        if any(
            self._policy_relative(target, secret_file) == ()
            for secret_file in self._secret_exact
        ):
            return True
        ancestors = self._target_ancestor_identities(target)
        if ancestors and ancestors[0][0] == target:
            target_identity = ancestors[0][1]
        else:
            target_identity = None
        if target_identity in self._secret_exact_identities:
            return True
        for secret_root in self._secret_roots:
            if self._policy_relative(target, secret_root) is not None:
                return True
        if any(
            identity in self._secret_root_identities
            for _ancestor, identity in ancestors
        ):
            return True
        for parent, suffix, parent_identity in self._sequence_parents:
            remainder = self._policy_relative(target, parent)
            if remainder is not None:
                normalized = tuple(
                    _normalize_policy_segment(part) for part in remainder[: len(suffix)]
                )
                if normalized == suffix:
                    return True
            if parent_identity is None:
                continue
            for ancestor, identity in ancestors:
                if identity != parent_identity:
                    continue
                remainder = target.parts[len(ancestor.parts) :]
                normalized = tuple(
                    _normalize_policy_segment(part) for part in remainder[: len(suffix)]
                )
                if normalized == suffix:
                    return True
        return False

    @staticmethod
    def _metadata_identity(metadata: os.stat_result) -> tuple[int, int]:
        return (int(metadata.st_dev), int(metadata.st_ino))

    def contains_exact_identity(self, metadata: os.stat_result) -> bool:
        """Whether an already-open file is one inventoried as a secret.

        Path checks are only a prefilter.  Security-sensitive callers compare
        the metadata from the descriptor they will actually consume, so a
        rename between inventory and open cannot substitute another inode.
        """

        self._prepare()
        return self._metadata_identity(metadata) in self._secret_exact_identities

    def contains_root_identity(self, metadata: os.stat_result) -> bool:
        """Whether an already-open directory is a credential-directory root."""

        self._prepare()
        return self._metadata_identity(metadata) in self._secret_root_identities

    def matches_workspace_identity(self, metadata: os.stat_result) -> bool:
        """Whether an opened root is the one covered by this inventory."""

        self._prepare()
        return self._metadata_identity(metadata) == self._workspace_identity


class UnsafeWorkspaceCandidate(ValueError):
    """One candidate is unsafe, while the surrounding bounded scan may continue."""


def _secure_open_flags(*, directory: bool = False) -> int:
    """Flags required for an fd-relative, no-follow workspace traversal."""

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory_flag = getattr(os, "O_DIRECTORY", 0)
    if not nofollow or (directory and not directory_flag):
        raise RuntimeError(
            "secure workspace file operations are unavailable on this platform"
        )
    flags = (
        os.O_RDONLY
        | nofollow
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    if directory:
        flags |= directory_flag
    return flags


def _require_dir_fd_support() -> None:
    """Fail closed when the platform cannot express the secure operation."""

    required = (os.open, os.stat, os.mkdir, os.unlink, os.rename)
    if any(operation not in os.supports_dir_fd for operation in required):
        raise RuntimeError(
            "secure workspace file operations are unavailable on this platform"
        )
    _secure_open_flags(directory=True)


def _identity(metadata: os.stat_result) -> tuple[int, int]:
    return (int(metadata.st_dev), int(metadata.st_ino))


class VerifiedWorkspaceFile:
    """An opened regular file whose descriptor is the validated read sink."""

    def __init__(
        self,
        descriptor: int,
        *,
        relative: str,
        metadata: os.stat_result,
    ) -> None:
        self.handle = os.fdopen(descriptor, "rb", closefd=True)
        self.relative = relative
        self.metadata = metadata
        self.size_bytes = int(metadata.st_size)

    def __enter__(self) -> "VerifiedWorkspaceFile":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def close(self) -> None:
        self.handle.close()


class SecureWorkspaceDirectory:
    """A pinned workspace directory plus operation-scoped secret inventory."""

    def __init__(
        self,
        descriptor: int,
        *,
        relative: str,
        aliases: _SecretAliasSnapshot,
        predicate: Callable[[str], bool],
    ) -> None:
        self.fd = descriptor
        self.relative = relative
        self._aliases = aliases
        self._predicate = predicate

    def __enter__(self) -> "SecureWorkspaceDirectory":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def inspect_entry(self, name: str) -> os.stat_result:
        """Classify one direct child without following or reopening its path."""

        if not name or name in (".", "..") or os.sep in name:
            raise UnsafeWorkspaceCandidate("invalid workspace directory entry")
        relative = str(Path(self.relative) / name) if self.relative != "." else name
        if self._predicate(relative) or self._aliases.is_instance_secret_relative(
            relative
        ):
            raise UnsafeWorkspaceCandidate(
                "access to secret files (.env / keys / credential directories) "
                f"is blocked: {relative}"
            )
        try:
            metadata = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            raise UnsafeWorkspaceCandidate(
                f"workspace entry changed during inspection: {relative}"
            ) from None
        if stat.S_ISLNK(metadata.st_mode):
            raise UnsafeWorkspaceCandidate(
                f"workspace symlink traversal is blocked: {relative}"
            )
        if stat.S_ISREG(metadata.st_mode) and int(metadata.st_nlink) > 1:
            raise UnsafeWorkspaceCandidate(
                f"access to multiply-linked regular files is blocked: {relative}"
            )
        if self._aliases.contains_exact_identity(metadata) or (
            stat.S_ISDIR(metadata.st_mode)
            and self._aliases.contains_root_identity(metadata)
        ):
            raise UnsafeWorkspaceCandidate(
                "access to secret files (.env / keys / credential directories) "
                f"is blocked: {relative}"
            )
        return metadata


class SecureWorkspaceParent(SecureWorkspaceDirectory):
    """A pinned target parent used for atomic read/write/edit publication."""

    def __init__(
        self,
        descriptor: int,
        *,
        relative: str,
        leaf: str,
        aliases: _SecretAliasSnapshot,
        predicate: Callable[[str], bool],
    ) -> None:
        parent_relative = str(Path(relative).parent)
        super().__init__(
            descriptor,
            relative=parent_relative,
            aliases=aliases,
            predicate=predicate,
        )
        self.target_relative = relative
        self.leaf = leaf

    def __enter__(self) -> "SecureWorkspaceParent":
        return self

    def open_verified_read(self) -> VerifiedWorkspaceFile:
        """Validate and return the exact descriptor the caller will consume."""

        try:
            descriptor = os.open(
                self.leaf,
                _secure_open_flags(),
                dir_fd=self.fd,
            )
        except FileNotFoundError:
            raise FileNotFoundError(f"no such file: {self.target_relative}") from None
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.EMLINK):
                raise UnsafeWorkspaceCandidate(
                    f"workspace symlink traversal is blocked: {self.target_relative}"
                ) from None
            raise
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise UnsafeWorkspaceCandidate(
                    f"workspace path is not a regular file: {self.target_relative}"
                )
            # A hardlink can cross the workspace boundary without containing a
            # symlink or an outside path to reject.  The daemon cannot prove
            # where the other name lives, so reads of multiply-linked regular
            # files are refused rather than guessing.
            if int(metadata.st_nlink) > 1:
                raise UnsafeWorkspaceCandidate(
                    "access to multiply-linked regular files is blocked: "
                    f"{self.target_relative}"
                )
            if self._aliases.contains_exact_identity(metadata):
                raise UnsafeWorkspaceCandidate(
                    "access to secret files (.env / keys / credential directories) "
                    f"is blocked: {self.target_relative}"
                )
            return VerifiedWorkspaceFile(
                descriptor,
                relative=self.target_relative,
                metadata=metadata,
            )
        except BaseException:
            os.close(descriptor)
            raise

    def create_staged(self, *, suffix: str) -> tuple[int, str]:
        """Create a private sibling by dirfd, never by reopening the parent."""

        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        for _attempt in range(128):
            name = f".openai4s-{secrets.token_hex(12)}{suffix}"
            try:
                return os.open(name, flags, 0o600, dir_fd=self.fd), name
            except FileExistsError:
                continue
        raise FileExistsError("could not allocate a workspace staging file")

    def target_metadata(self) -> os.stat_result | None:
        """Return no-follow target metadata through the pinned parent."""

        try:
            return os.stat(self.leaf, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def publish(self, staged_name: str) -> None:
        """Atomically replace the target inside this exact parent directory."""

        os.rename(
            staged_name,
            self.leaf,
            src_dir_fd=self.fd,
            dst_dir_fd=self.fd,
        )

    def discard(self, staged_name: str) -> None:
        try:
            os.unlink(staged_name, dir_fd=self.fd)
        except FileNotFoundError:
            pass


#: How much of one file a workspace tool will pull into the daemon. Every
#: reader in this family used to be `read_bytes()`/`read_text()` followed by a
#: slice, so the cost of answering a bounded question was the size of the file
#: the agent named: measured before this, two lines of a 256 MB output peaked
#: at 768 MB of traced memory in a process that also serves every other
#: session. A budget makes a huge file answerable and partial; without one it
#: was unanswerable and fatal.
MAX_READ_BYTES = 8 * 1024 * 1024
#: Read granularity. Large enough that syscalls are not the cost, small enough
#: that the resident set stays a rounding error next to the budget.
READ_CHUNK_BYTES = 256 * 1024
#: Longest run of characters carried while waiting for a line terminator. A
#: file with no terminators at all -- a one-line JSON dump, a binary blob that
#: happens to decode -- would otherwise rebuild the whole byte budget inside a
#: single `pending` string and defeat the bound one chunk at a time, which is
#: the same single-blob case `jobs.py` guards. Such a file has no line numbers
#: to be wrong about; what matters is that the daemon does not hold it, and
#: that the split is reported rather than silent.
MAX_LINE_CHARS = 1024 * 1024
#: How many directory entries one scan visits before it stops and says so. The
#: walk is unbounded work, not just unbounded memory: bounding what is kept
#: does nothing about a tree that takes a minute to enumerate.
MAX_SCAN_ENTRIES = 100_000
#: How long one scan may spend walking before it stops and says so.
#:
#: The entry cap above bounds syscalls, not seconds, and its own comment makes
#: the point it does not finish: "the walk is unbounded work". How long 100,000
#: entries take is a property of the filesystem, not of this process -- on a
#: network mount or a directory whose entries are cold, a scan well under the
#: entry cap outlives any request timeout the caller set, and the caller has no
#: way to bound it because the walk is inside a single tool call.
#:
#: Reported through the same `scan_truncated` flag the entry cap uses, so a
#: partial answer never looks exhaustive whichever budget ran out.
MAX_SCAN_SECONDS = 10.0


def _is_terminated(piece: str) -> bool:
    """Whether a ``splitlines(keepends=True)`` piece ends with a terminator.

    Stripping it is the test, because `splitlines` recognises more than
    ``\\n`` -- ``\\x0b``, ``\\u2028`` and friends -- and this reader has to
    split on exactly what the previous whole-file `splitlines()` split on.
    """
    stripped = piece.splitlines()
    return bool(stripped) and stripped[0] != piece


class BoundedTextReader:
    """Decode a UTF-8 file into lines under a hard byte budget.

    The counters are half the point: `bytes_read` against the file size says
    the scan stopped early, and `chars_read` against what the caller kept says
    how much text it did not get. Both are only final once iteration ends.

    ``UnicodeDecodeError`` is raised rather than swallowed -- `read_file`
    answers with its binary shape and `grep` skips the file, and neither
    decision belongs in here.
    """

    def __init__(
        self,
        source: Any,
        *,
        max_bytes: int = MAX_READ_BYTES,
        chunk_bytes: int = READ_CHUNK_BYTES,
        max_line_chars: int = MAX_LINE_CHARS,
    ) -> None:
        if hasattr(source, "read"):
            self._path: Path | None = None
            self._handle = source
        else:
            self._path = Path(source)
            self._handle = None
        self._max_bytes = max(1, int(max_bytes))
        self._chunk_bytes = max(1, int(chunk_bytes))
        self._max_line_chars = max(1, int(max_line_chars))
        #: Bytes actually read from disk: the daemon-side cost of the call.
        self.bytes_read = 0
        #: Characters decoded, whether or not they completed a line or were
        #: retained. Counted before anything is dropped, because accounting
        #: that reports only what survived cannot say how much did not.
        self.chars_read = 0
        self.lines_read = 0
        #: The budget ended the scan, not the file.
        self.budget_exhausted = False
        #: At least one line was cut at `max_line_chars` and continued.
        self.long_line_split = False

    def lines(self) -> Iterator[str]:
        """Yield complete lines, terminators stripped, until the budget runs out."""
        decoder = codecs.getincrementaldecoder("utf-8")()
        pending = ""
        close_handle = self._handle is None
        if close_handle:
            assert self._path is not None
            handle = open(self._path, "rb")
        else:
            handle = self._handle
        assert handle is not None
        try:
            while True:
                remaining = self._max_bytes - self.bytes_read
                if remaining <= 0:
                    self.budget_exhausted = True
                    break
                chunk = handle.read(min(self._chunk_bytes, remaining))
                if not chunk:
                    break
                self.bytes_read += len(chunk)
                # Incremental, so a multi-byte character split across the read
                # boundary is held rather than reported as a broken file.
                decoded = decoder.decode(chunk)
                self.chars_read += len(decoded)
                pending += decoded
                pieces = pending.splitlines(keepends=True)
                pending = ""
                if pieces and not _is_terminated(pieces[-1]):
                    pending = pieces.pop()
                elif pieces and pieces[-1].endswith("\r"):
                    # A trailing lone "\r" may be the first half of a CRLF that
                    # landed on the boundary. Held back, or one line gets
                    # reported as two purely because of where the read ended.
                    pending = pieces.pop()
                for piece in pieces:
                    self.lines_read += 1
                    yield piece.splitlines()[0]
                if len(pending) > self._max_line_chars:
                    self.long_line_split = True
                    self.lines_read += 1
                    fragment, pending = pending, ""
                    yield fragment
            if not self.budget_exhausted:
                # `final=True` only at a real end of file: a character the
                # budget cut in half is a truncated read, not a decode failure,
                # and flushing here would report it as the latter.
                pending += decoder.decode(b"", True)
                if pending:
                    self.lines_read += 1
                    yield (
                        pending.splitlines()[0] if _is_terminated(pending) else pending
                    )
        finally:
            if close_handle:
                handle.close()


class BoundedSelection:
    """Keep the smallest ``limit`` keys of a stream without materialising it.

    `glob` and `list_dir` sorted the whole tree and then sliced, so a directory
    of a million files cost a million retained entries to answer a
    thousand-entry question. The bound is on what is *held*, not on what is
    *reported*: `seen` still counts everything offered, which is what lets the
    counters say how much was dropped rather than only that something was.
    """

    def __init__(self, limit: int) -> None:
        self._limit = max(1, int(limit))
        #: (key, arrival, value), kept sorted ascending. `arrival` keeps the
        #: tuple comparison from ever reaching `value`, which need not be
        #: orderable at all -- `list_dir` stores directory entries here.
        self._items: list[tuple[str, int, Any]] = []
        self.seen = 0

    def offer(self, key: str, value: Any = None) -> None:
        """Consider one candidate. A stream of bare keys is its own value."""
        self.seen += 1
        items = self._items
        if len(items) >= self._limit:
            # One comparison rejects the common case, so a long stream costs a
            # comparison per item instead of an insertion per item.
            if key >= items[-1][0]:
                return
            items.pop()
        bisect.insort(items, (key, self.seen, key if value is None else value))

    @property
    def retained(self) -> int:
        return len(self._items)

    @property
    def dropped(self) -> int:
        return max(0, self.seen - self.retained)

    def values(self) -> list[Any]:
        """Retained values, in key order."""
        return [item[2] for item in self._items]

    def items(self) -> list[tuple[str, Any]]:
        """Retained (key, value) pairs, in key order."""
        return [(item[0], item[2]) for item in self._items]

    def counters(self, *, scan_truncated: bool = False) -> dict[str, Any]:
        """The truncation accounting every workspace collection tool returns.

        `jobs.py`'s shape: what came back, what was seen, what was dropped, and
        whether anything was. `dropped` is derivable from the other two and is
        reported anyway, for the same reason `jobs.py` reports it -- a reader
        deciding whether a partial answer is enough should not have to compute
        it. `scan_truncated` says the walk itself stopped early, which makes
        `total_count` a floor rather than a total.
        """
        counters: dict[str, Any] = {
            "count": self.retained,
            "total_count": self.seen,
        }
        if self.dropped:
            counters["dropped"] = self.dropped
        if self.dropped or scan_truncated:
            counters["truncated"] = True
        if scan_truncated:
            counters["scan_truncated"] = True
        return counters


_PINNED_DIR_CACHE_MAX = 32


def _close_pinned_dir_cache(cache: OrderedDict[tuple[str, ...], tuple[int, str]]) -> None:
    while cache:
        _, (fd, _) = cache.popitem(last=False)
        try:
            os.close(fd)
        except OSError:
            pass


class _PinnedReadOpener:
    """Operation-scoped verified reader that reuses pinned no-follow parent fds.

    Each parent directory is validated once via ``_validated_parts`` and opened
    with ``O_DIRECTORY | O_NOFOLLOW`` from the verified workspace root, then
    reused from a bounded LRU cache. Regular non-symlink leaves open directly
    against the pinned ``dir_fd`` with ``O_NOFOLLOW`` and full ``fstat``/nlink/
    secret-identity checks; symlinks or unusual errors fall back to the full
    ``_secure_parent`` path so hostile trees produce identical errors.
    """

    def __init__(
        self,
        service: "WorkspaceFileService",
        workspace: Path,
        aliases: _SecretAliasSnapshot,
    ) -> None:
        self._service = service
        self._workspace = workspace
        self._workspace_str = str(workspace)
        self._workspace_prefix = (
            self._workspace_str
            if self._workspace_str.endswith(os.sep)
            else self._workspace_str + os.sep
        )
        self._aliases = aliases
        self._cache: OrderedDict[tuple[str, ...], tuple[int, str]] = OrderedDict()
        self._finalizer = weakref.finalize(self, _close_pinned_dir_cache, self._cache)

    def close(self) -> None:
        self._finalizer()

    def __enter__(self) -> "_PinnedReadOpener":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _fast_parts(self, relative: str | Path) -> tuple[str, ...] | None:
        raw = os.fspath(relative)
        if not isinstance(raw, str) or not raw:
            return None
        if os.altsep and os.altsep in raw:
            return None
        if raw.startswith(self._workspace_prefix):
            rel = raw[len(self._workspace_prefix) :]
        elif not os.path.isabs(raw):
            rel = raw
        else:
            return None
        if not rel:
            return ()
        parts: list[str] = []
        for seg in rel.split(os.sep):
            if not seg or seg == ".":
                continue
            if seg == "..":
                return None
            parts.append(seg)
        return tuple(parts)

    def _slow_open(self, relative: str | Path) -> VerifiedWorkspaceFile:
        with self._service._secure_parent(
            relative,
            aliases=self._aliases,
            predicate=is_secret_path,
            create_parents=False,
        ) as parent:
            return parent.open_verified_read()

    def _pin_parent(self, parent_parts: tuple[str, ...]) -> tuple[int, str]:
        cached = self._cache.get(parent_parts)
        if cached is not None:
            self._cache.move_to_end(parent_parts)
            return cached
        parent_target = (
            self._workspace.joinpath(*parent_parts) if parent_parts else self._workspace
        )
        self._service._validated_parts(
            parent_target,
            aliases=self._aliases,
            predicate=is_secret_path,
            allow_root=True,
        )
        dir_fd = self._service._open_directory_descriptor(
            parent_parts, aliases=self._aliases, create=False
        )
        try:
            resolved_parent = parent_target.resolve()
            rel_parent = resolved_parent.relative_to(self._workspace)
            parent_rel = "" if rel_parent == Path(".") else str(rel_parent)
        except Exception:
            os.close(dir_fd)
            raise
        if len(self._cache) >= _PINNED_DIR_CACHE_MAX:
            _, (evicted_fd, _) = self._cache.popitem(last=False)
            try:
                os.close(evicted_fd)
            except OSError:
                pass
        entry = (dir_fd, parent_rel)
        self._cache[parent_parts] = entry
        return entry

    def __call__(self, relative: str | Path) -> VerifiedWorkspaceFile:
        parts = self._fast_parts(relative)
        if parts is None:
            return self._slow_open(relative)
        if not parts:
            raise ValueError("workspace file path must name a file")
        parent_parts = parts[:-1]
        leaf = parts[-1]
        lexical = os.path.join(*parts)
        if is_secret_path(lexical) or self._aliases.is_instance_secret_relative(
            lexical
        ):
            raise UnsafeWorkspaceCandidate(
                "access to secret files (.env / keys / credential directories) "
                f"is blocked: {relative}"
            )
        dir_fd, parent_rel = self._pin_parent(parent_parts)
        resolved_inside = os.path.join(parent_rel, leaf) if parent_rel else leaf
        if resolved_inside != lexical and (
            is_secret_path(resolved_inside)
            or self._aliases.is_instance_secret_relative(resolved_inside)
        ):
            raise UnsafeWorkspaceCandidate(
                "access to secret files (.env / keys / credential directories) "
                f"is blocked: {relative}"
            )
        try:
            descriptor = os.open(leaf, _secure_open_flags(), dir_fd=dir_fd)
        except FileNotFoundError:
            raise FileNotFoundError(f"no such file: {lexical}") from None
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.EMLINK, errno.ENOTDIR):
                # Symlink or non-directory leaf: delegate to the full slow path
                # so out-of-workspace symlinks and secret symlinks preserve
                # exact exception types and error messages.
                return self._slow_open(relative)
            raise
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise UnsafeWorkspaceCandidate(
                    f"workspace path is not a regular file: {lexical}"
                )
            if self._aliases.contains_exact_identity(metadata):
                raise UnsafeWorkspaceCandidate(
                    "access to secret files (.env / keys / credential directories) "
                    f"is blocked: {lexical}"
                )
            if int(metadata.st_nlink) > 1:
                raise UnsafeWorkspaceCandidate(
                    "access to multiply-linked regular files is blocked: "
                    f"{lexical}"
                )
            return VerifiedWorkspaceFile(
                descriptor,
                relative=lexical,
                metadata=metadata,
            )
        except BaseException:
            os.close(descriptor)
            raise


class WorkspaceFileService:
    """Execute file tools inside the workspace for the current frame.

    ``frame_id`` is a provider rather than a captured value because the CLI may
    assign its root frame after constructing the dispatcher.
    """

    def __init__(
        self,
        *,
        data_dir: Path,
        frame_id: Callable[[], str | None],
        workspace: Callable[[], str | Path | None] | None = None,
    ) -> None:
        self._data_dir = data_dir
        self._frame_id = frame_id
        self._workspace = workspace
        self._resolved_cache: tuple[tuple[str | None, str | None], Path] | None = None

    def workspace(self) -> Path:
        """Return the resolved workspace, creating it on first use.

        On first use, not every use. This did a `resolve()` and a
        `mkdir(parents=True, exist_ok=True)` per call, and `relative()` calls
        it once per candidate path -- so a glob over N files paid N of each on
        top of the globbing. Measured at ~16us per call, about half the cost of
        `relative()` itself.

        The memo is keyed on the two cheap inputs rather than on nothing,
        because both are late-bound: the CLI assigns its root frame after the
        dispatcher exists, and the key changing is exactly when the directory
        must be recomputed.
        """
        explicit = self._workspace() if self._workspace is not None else None
        key = (
            str(explicit) if explicit is not None else None,
            self._frame_id(),
        )
        cached = self._resolved_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        workspace = (
            Path(explicit)
            if explicit is not None
            else self._data_dir / "agent-workspaces" / (key[1] or "default")
        ).resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        self._resolved_cache = (key, workspace)
        return workspace

    def relative(self, path: Path) -> str | None:
        """Return a confined workspace-relative path, or ``None`` on escape."""
        try:
            return str(path.resolve().relative_to(self.workspace()))
        except (ValueError, OSError):
            return None

    def _candidate_parts(self, relative: str | Path) -> tuple[str, ...]:
        """Return a lexical workspace-relative path without resolving aliases."""

        workspace = self.workspace()
        path = Path(relative)
        if path.is_absolute():
            try:
                path = path.relative_to(workspace)
            except ValueError:
                raise ValueError(
                    f"path escapes the workspace: {str(relative)!r} "
                    "(stay inside your working dir)"
                ) from None
        parts: list[str] = []
        for part in path.parts:
            if part in ("", "."):
                continue
            if part == "..":
                raise ValueError(
                    f"path escapes the workspace: {str(relative)!r} "
                    "(stay inside your working dir)"
                )
            parts.append(part)
        return tuple(parts)

    def _validated_parts(
        self,
        relative: str | Path,
        *,
        aliases: _SecretAliasSnapshot,
        predicate: Callable[[str], bool],
        allow_root: bool,
    ) -> tuple[str, ...]:
        """Apply path policy before acquiring the no-follow descriptor chain."""

        workspace = self.workspace()
        parts = self._candidate_parts(relative)
        if not parts and not allow_root:
            raise ValueError("workspace file path must name a file")
        candidate = workspace.joinpath(*parts)
        try:
            target = candidate.resolve()
            inside = target.relative_to(workspace)
        except ValueError:
            raise ValueError(
                f"path escapes the workspace: {str(relative)!r} "
                "(stay inside your working dir)"
            ) from None
        except (OSError, RuntimeError) as error:
            raise _UnsafeAliasInspection(
                "secret alias inspection could not resolve a path"
            ) from error
        traverses_secret = _traverses_secret_symlink_path(workspace, candidate)
        lexical = str(Path(*parts)) if parts else "."
        if (
            traverses_secret
            or predicate(lexical)
            or predicate(str(inside))
            or aliases.is_instance_secret_relative(lexical)
            or aliases.contains(target)
        ):
            raise UnsafeWorkspaceCandidate(
                "access to secret files (.env / keys / credential directories) "
                f"is blocked: {relative}"
            )
        return parts

    def _open_directory_descriptor(
        self,
        parts: tuple[str, ...],
        *,
        aliases: _SecretAliasSnapshot,
        create: bool,
    ) -> int:
        """Open a pinned no-follow directory chain rooted in this workspace."""

        _require_dir_fd_support()
        workspace = self.workspace()
        try:
            before = os.stat(workspace, follow_symlinks=False)
            descriptor = os.open(workspace, _secure_open_flags(directory=True))
        except OSError as error:
            raise RuntimeError(f"secure workspace root open failed: {error}") from error
        try:
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISDIR(opened.st_mode)
                or _identity(before) != _identity(opened)
                or not aliases.matches_workspace_identity(opened)
            ):
                raise RuntimeError("workspace root changed during secure open")
            for index, part in enumerate(parts):
                try:
                    try:
                        child = os.open(
                            part,
                            _secure_open_flags(directory=True),
                            dir_fd=descriptor,
                        )
                    except FileNotFoundError:
                        if not create:
                            joined = str(Path(*parts[: index + 1]))
                            raise FileNotFoundError(
                                f"no such directory: {joined}"
                            ) from None
                        try:
                            os.mkdir(part, 0o777, dir_fd=descriptor)
                        except FileExistsError:
                            # A concurrent creator is safe only if the exact
                            # entry is acquired by O_NOFOLLOW below.
                            pass
                        child = os.open(
                            part,
                            _secure_open_flags(directory=True),
                            dir_fd=descriptor,
                        )
                except OSError as error:
                    if error.errno in (errno.ELOOP, errno.EMLINK, errno.ENOTDIR):
                        joined = str(Path(*parts[: index + 1]))
                        raise UnsafeWorkspaceCandidate(
                            f"workspace symlink traversal is blocked: {joined}"
                        ) from None
                    raise
                try:
                    metadata = os.fstat(child)
                    if not stat.S_ISDIR(metadata.st_mode):
                        raise UnsafeWorkspaceCandidate(
                            "workspace path is not a directory: "
                            f"{Path(*parts[: index + 1])}"
                        )
                    if aliases.contains_root_identity(metadata):
                        raise UnsafeWorkspaceCandidate(
                            "access to secret files (.env / keys / credential "
                            "directories) is blocked: "
                            f"{Path(*parts[: index + 1])}"
                        )
                except BaseException:
                    os.close(child)
                    raise
                os.close(descriptor)
                descriptor = child
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise

    def _secure_parent(
        self,
        relative: str | Path,
        *,
        aliases: _SecretAliasSnapshot,
        predicate: Callable[[str], bool],
        create_parents: bool,
    ) -> SecureWorkspaceParent:
        parts = self._validated_parts(
            relative,
            aliases=aliases,
            predicate=predicate,
            allow_root=False,
        )
        descriptor = self._open_directory_descriptor(
            parts[:-1], aliases=aliases, create=create_parents
        )
        return SecureWorkspaceParent(
            descriptor,
            relative=str(Path(*parts)),
            leaf=parts[-1],
            aliases=aliases,
            predicate=predicate,
        )

    def _new_alias_snapshot(
        self, workspace: Path, *, include_unattended_basenames: bool = False
    ) -> _SecretAliasSnapshot:
        return _SecretAliasSnapshot(
            workspace,
            include_unattended_basenames=include_unattended_basenames,
            extra_data_dir=self._data_dir,
        )

    def secure_parent(
        self, relative: str | Path, *, create_parents: bool = False
    ) -> SecureWorkspaceParent:
        """Pin and return a validated target parent for one mutation."""

        workspace = self.workspace()
        return self._secure_parent(
            relative,
            aliases=self._new_alias_snapshot(workspace),
            predicate=is_secret_path,
            create_parents=create_parents,
        )

    def secret_alias_snapshot(self) -> _SecretAliasSnapshot:
        """Create one operation-scoped alias snapshot for multi-step tools."""
        return self._new_alias_snapshot(self.workspace())

    def verified_read_opener(
        self,
        *,
        aliases: _SecretAliasSnapshot | None = None,
    ) -> Callable[[str | Path], VerifiedWorkspaceFile]:
        """Build an operation-scoped secure opener for one or many reads."""

        workspace = self.workspace()
        snapshot = (
            aliases if aliases is not None else self._new_alias_snapshot(workspace)
        )
        if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
            return _PinnedReadOpener(self, workspace, snapshot)

        def open_file(relative: str | Path) -> VerifiedWorkspaceFile:
            with self._secure_parent(
                relative,
                aliases=snapshot,
                predicate=is_secret_path,
                create_parents=False,
            ) as parent:
                return parent.open_verified_read()

        return open_file

    def open_verified_read(self, relative: str | Path) -> VerifiedWorkspaceFile:
        """Open one regular file and return the descriptor that was validated."""

        return self.verified_read_opener()(relative)

    def open_verified_directory(self, relative: str | Path) -> SecureWorkspaceDirectory:
        """Pin a directory inside the workspace for no-follow enumeration."""

        workspace = self.workspace()
        aliases = self._new_alias_snapshot(workspace)
        parts = self._validated_parts(
            relative,
            aliases=aliases,
            predicate=is_secret_path,
            allow_root=True,
        )
        descriptor = self._open_directory_descriptor(
            parts, aliases=aliases, create=False
        )
        return SecureWorkspaceDirectory(
            descriptor,
            relative=str(Path(*parts)) if parts else ".",
            aliases=aliases,
            # Through `self` so a narrower service (read-only project folders)
            # classifies listed children with its own denylist.
            predicate=self.is_secret_path,
        )

    def _resolved_path_checker(
        self, *, include_unattended_basenames: bool
    ) -> Callable[[Path], bool]:
        """Build one operation-scoped checker for actual file candidates.

        Bulk tools reuse its alias snapshot so every file is classified by the
        same directory-aware rule without rescanning the workspace. A fresh
        checker is created for every tool execution, and its bounded inventory
        completes before the first candidate decision.
        """

        workspace = self.workspace()
        aliases = self._new_alias_snapshot(
            workspace,
            include_unattended_basenames=include_unattended_basenames,
        )
        predicate = (
            is_credential_path if include_unattended_basenames else is_secret_path
        )

        def is_secret(candidate: Path) -> bool:
            path = Path(candidate)
            if _traverses_secret_symlink_path(workspace, path):
                return True
            try:
                target = (path if path.is_absolute() else workspace / path).resolve()
                inside = target.relative_to(workspace)
            except ValueError:
                return True
            except (OSError, RuntimeError) as error:
                raise _UnsafeAliasInspection(
                    "secret alias inspection could not resolve a path"
                ) from error
            if predicate(str(inside)) or aliases.contains(target):
                return True
            try:
                metadata = target.stat()
            except FileNotFoundError:
                return False
            except OSError as error:
                raise _UnsafeAliasInspection(
                    "secret alias inspection could not stat a path"
                ) from error
            # A second hardlink can live outside the trusted workspace.  The
            # static reviewer cannot prove otherwise from this name alone.
            return stat.S_ISREG(metadata.st_mode) and int(metadata.st_nlink) > 1

        return is_secret

    def resolved_secret_checker(self) -> Callable[[Path], bool]:
        """Return the hard secret guard used by interactive file tools."""

        return self._resolved_path_checker(include_unattended_basenames=False)

    def resolved_credential_checker(self) -> Callable[[Path], bool]:
        """Return the wider alias/inode guard used only by auto-review."""

        return self._resolved_path_checker(include_unattended_basenames=True)

    def resolve(
        self,
        relative: str,
        *,
        must_exist: bool = False,
        aliases: _SecretAliasSnapshot | None = None,
    ) -> Path:
        """Resolve a path and reject parent, absolute, and symlink escapes."""
        workspace = self.workspace()
        path = Path(relative)
        traverses_secret = _traverses_secret_symlink_path(workspace, path)
        target = (path if path.is_absolute() else workspace / path).resolve()
        try:
            inside = target.relative_to(workspace)
        except ValueError:
            raise ValueError(
                f"path escapes the workspace: {relative!r} "
                "(stay inside your working dir)"
            )
        # The denylist applied to the RESOLVED path, not only to the string the
        # caller wrote. `HostDispatcher` pre-gates the raw argument, which a
        # symlink walks straight around: with the workspace at `$HOME` (what
        # the CLI does -- `agent/loop.py` sets it to the run cwd), a cell that
        # cannot read `~/.ssh/id_rsa` under the OS sandbox could link it to
        # `notes.txt` and have the unsandboxed daemon read it through
        # `read_file`. One static check here covers read, write, edit, glob,
        # grep, list_dir and web_download, which is the whole set that resolves.
        # `resolve` remains a compatibility/path-enumeration primitive. Concrete
        # file I/O uses the secure descriptor helpers above, so this static
        # classification is not its only defence against concurrent mutation.
        snapshot = (
            aliases if aliases is not None else self._new_alias_snapshot(workspace)
        )
        if (
            traverses_secret
            or is_secret_path(str(inside))
            or snapshot.contains(target)
        ):
            raise ValueError(
                "access to secret files (.env / keys / credential directories) "
                f"is blocked: {relative}"
            )
        if must_exist and not target.exists():
            raise FileNotFoundError(f"no such file: {relative}")
        return target

    @staticmethod
    def is_secret_path(path: str) -> bool:
        """Expose the shared denylist without coupling tools to this module."""
        return is_secret_path(path)

    def _execute_compat(self, host_method: str, spec: dict) -> dict:
        """Preserve the former service API while concrete tools own behaviour."""
        from openai4s.tools.registry import get_tool_by_host_method

        tool = get_tool_by_host_method(host_method)
        if tool is None:
            raise ValueError(f"no control tool registered for {host_method!r}")
        return tool.execute(self, spec)

    def read_file(self, spec: dict) -> dict:
        return self._execute_compat("read_file", spec)

    def write_file(self, spec: dict) -> dict:
        return self._execute_compat("write_file", spec)

    def edit_file(self, spec: dict) -> dict:
        return self._execute_compat("edit_file", spec)

    def glob(self, spec: dict) -> dict:
        return self._execute_compat("glob", spec)

    def grep(self, spec: dict) -> dict:
        return self._execute_compat("grep", spec)

    def list_dir(self, spec: dict) -> dict:
        return self._execute_compat("list_dir", spec)


__all__ = [
    "MAX_LINE_CHARS",
    "MAX_READ_BYTES",
    "MAX_SCAN_ENTRIES",
    "MAX_SCAN_SECONDS",
    "READ_CHUNK_BYTES",
    "BoundedSelection",
    "BoundedTextReader",
    "UnsafeWorkspaceCandidate",
    "VerifiedWorkspaceFile",
    "WorkspaceFileService",
    "is_credential_path",
    "is_secret_path",
    "splits_secret_directory",
]
