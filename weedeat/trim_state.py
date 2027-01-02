"""Strict, read-only snapshots of the local state a trim preview authorizes."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import subprocess


def _git(root: str, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *args], cwd=root,
        capture_output=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if result.returncode or result.stderr:
        raise ValueError(f"cannot verify git {args[0]} state")
    return result.stdout


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or _is_reparse(info):
        raise ValueError("worktree directory identity is unavailable")
    return info.st_dev, info.st_ino


def _is_reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def branch_head(root: str, branch: str) -> bytes:
    head = _git(root, "show-ref", "--hash", "--verify", f"refs/heads/{branch}").strip()
    if not head:
        raise ValueError("branch ref is unavailable")
    return head


def unpushed_matches(root: str, head: bytes, expected: int) -> bool:
    count = _git(root, "rev-list", "--count", os.fsdecode(head),
                 "--not", "--remotes=origin").strip()
    return count.isdigit() and int(count) == expected


def branch_unattached(root: str, branch: str) -> bool:
    fields = _git(root, "worktree", "list", "--porcelain", "-z").split(b"\0")
    if not any(field.startswith(b"worktree ") for field in fields):
        raise ValueError("worktree registration is unavailable")
    return b"branch " + os.fsencode(f"refs/heads/{branch}") not in fields


def _registration(root: str, path: str, branch: str) -> bytes:
    entries = _git(root, "worktree", "list", "--porcelain", "-z").split(b"\0\0")
    matches = []
    for entry in entries:
        fields = entry.split(b"\0")
        if fields[0].startswith(b"worktree ") and (
            _path_key(os.fsdecode(fields[0][9:])) == _path_key(path)
        ):
            matches.append((entry, fields[1:]))
    if len(matches) != 1:
        raise ValueError("worktree registration changed")
    entry, fields = matches[0]
    if any(f == b"locked" or f.startswith((b"locked ", b"prunable"))
           for f in fields):
        raise ValueError("worktree is locked or prunable")
    heads = [f[5:] for f in fields if f.startswith(b"HEAD ")]
    refs = [f[7:] for f in fields if f.startswith(b"branch ")]
    if len(heads) != 1 or not heads[0]:
        raise ValueError("worktree HEAD is unavailable")
    if branch:
        if refs != [os.fsencode(f"refs/heads/{branch}")] or (
            branch_head(root, branch) != heads[0]
        ):
            raise ValueError("worktree branch or HEAD changed")
    elif refs or b"detached" not in fields:
        raise ValueError("worktree is no longer detached")
    if _path_key(os.fsdecode(_git(path, "rev-parse", "--show-toplevel").rstrip(b"\r\n"))) != _path_key(path):
        raise ValueError("worktree Git root changed")
    if _git(path, "rev-parse", "--verify", "HEAD").strip() != heads[0]:
        raise ValueError("worktree HEAD changed")
    return entry


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, getattr(info, "st_file_attributes", 0),
            getattr(info, "st_birthtime_ns", 0), info.st_ctime_ns)


def _same_opened_file(path_info: os.stat_result, handle_info: os.stat_result) -> bool:
    """Compare stable identity across path and handle stat interfaces.

    Windows CPython can report creation time for lstat and change time for
    fstat (cpython#157671). Compare birth time where available, and retain
    both full stamps separately across the read and the confirmation.
    """
    if not path_info.st_ino or not handle_info.st_ino:
        return False
    if not stat.S_ISREG(handle_info.st_mode) or _is_reparse(handle_info):
        return False
    if os.name == "nt":
        birth = getattr(path_info, "st_birthtime_ns", None)
        opened_birth = getattr(handle_info, "st_birthtime_ns", None)
        if birth is not None and opened_birth is not None:
            return _stamp(path_info)[:-1] == _stamp(handle_info)[:-1] and birth == opened_birth
    return _stamp(path_info) == _stamp(handle_info)


def _ordinary_file(root: Path, name: bytes) -> tuple:
    """Hash raw bytes, never following a symlink/reparse point or directory."""
    relative = Path(os.fsdecode(name))
    if relative.is_absolute() or not relative.parts or (
        ".." in relative.parts or relative.drive
    ):
        raise ValueError("unsafe status path")
    path = root / relative
    parents = [root]
    for part in relative.parts[:-1]:
        parents.append(parents[-1] / part)
    identities = [_identity(parent) for parent in parents]
    try:
        original = path.lstat()
    except FileNotFoundError:
        return (name, "missing")
    if not stat.S_ISREG(original.st_mode) or _is_reparse(original):
        raise ValueError("changed path is not an ordinary file")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not _same_opened_file(original, opened) or (
            _stamp(path.lstat()) != _stamp(original)
        ) or [_identity(parent) for parent in parents] != identities:
            raise ValueError("changed path identity moved")
        digest = hashlib.sha256()
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
        if _stamp(os.fstat(stream.fileno())) != _stamp(opened) or (
            _stamp(path.lstat()) != _stamp(original)
        ) or [_identity(parent) for parent in parents] != identities:
            raise ValueError("file changed during state verification")
    return (name, _stamp(original), _stamp(opened), digest.digest())


def worktree_state(root: str, entry: dict) -> tuple:
    path = Path(entry["path"])
    try:
        resolved = path.resolve()
    except RuntimeError as error:
        raise ValueError("worktree path cannot be resolved") from error
    if not path.is_absolute() or _path_key(str(resolved)) != _path_key(str(path)):
        raise ValueError("worktree path is not a direct registered directory")
    branch = entry.get("branch") or ""
    registered = _registration(root, str(path), branch)
    head = next(field[5:] for field in registered.split(b"\0") if field.startswith(b"HEAD "))
    if not unpushed_matches(root, head, entry["unpushed"]):
        raise ValueError("worktree unpushed state changed")
    identity = _identity(path)
    git_dir = Path(os.fsdecode(_git(str(path), "rev-parse", "--absolute-git-dir").rstrip(b"\r\n")))
    git_identity = _identity(git_dir)
    # Git's status alone cannot detect a second edit to an already-dirty file.
    # Include raw index entries and actual ordinary changed-file bytes.
    def read_status() -> bytes:
        return _git(str(path), "status", "--porcelain=v1", "-z",
                    "--untracked-files=all", "--ignored=matching", "--no-renames",
                    "--ignore-submodules=none")

    status = read_status()
    index = _git(str(path), "ls-files", "--stage", "-z")
    paths = []
    for record in status.split(b"\0"):
        if not record:
            continue
        if len(record) < 4 or record[2:3] != b" ":
            raise ValueError("cannot parse worktree status")
        if record.startswith(b"!! "):
            # Even Git's non-force removal recursively deletes ignored files.
            # Do not read their contents (they may contain private/local data).
            raise ValueError("ignored files prevent verification")
        paths.append(_ordinary_file(path, record[3:]))
    if (status != read_status() or index != _git(str(path), "ls-files", "--stage", "-z")
        or registered != _registration(root, str(path), branch)
        or not unpushed_matches(root, head, entry["unpushed"])
        or identity != _identity(path)
        or git_identity != _identity(git_dir)
        or git_dir != Path(os.fsdecode(_git(str(path), "rev-parse", "--absolute-git-dir").rstrip(b"\r\n")))):
        raise ValueError("worktree changed during state verification")
    return registered, identity, git_dir, git_identity, status, index, tuple(paths)


def policy_state(root: str) -> tuple:
    """Detect policy changes without accepting read_tags' permissive fallback."""
    base = Path(root)
    try:
        _identity(base / ".synapse")
    except FileNotFoundError:
        return ("no policy directory",)
    return tuple(_ordinary_file(base, os.fsencode(name)) for name in (
        ".synapse/weedeat.md", ".synapse/weedeat-tags.json"
    ))
