"""Read a project's own harness configuration from the unsandboxed gateway, fenced.

A harness that acts on files a repository carries (hooks, MCP servers, settings)
is refused before it starts where such a file exists. The scan runs in the
gateway, outside any sandbox, so every read here is fenced: a link, a FIFO, a
hard-linked file, an oversized file or a path the sensitive-path keystone
protects is never opened, and the file opened must be the one inspected. A
refused read is reported as such, so a caller fails closed rather than skipping
the file.

The walk covers the directory and every parent up to its git root (the filesystem
root when there is none), the range a harness's own upward search covers.
"""

from __future__ import annotations

import os
import stat

from kiro_crew.bounded_read import bounded_read_fd
from kiro_crew.security.paths import is_sensitive_path

__all__ = ["ancestors_to_git_root", "is_git_root", "read_fenced_file"]

#: A ``gitdir:`` pointer is one short line; anything longer is not one.
_GIT_POINTER_MAX_BYTES = 4096


def read_fenced_file(path: str, max_bytes: int) -> bytes | None:
    """The bytes of the regular file at *path*, or ``None`` when it may not be read.

    ``None`` for an absent file and for every refusal alike: a symbolic link, a
    hard link, a FIFO or any other non-regular file, a file over *max_bytes*, a path
    the sensitive-path keystone protects, or one swapped between the inspection and
    the open. A caller that needs to tell absence from refusal checks
    ``os.path.lexists`` first.
    """
    try:
        seen = os.lstat(path)
    except OSError:
        return None
    # A link, a FIFO (whose open would block), a device, a hard-linked file, or one
    # too big for its purpose is never opened.
    if (
        not stat.S_ISREG(seen.st_mode)
        or seen.st_nlink != 1
        or seen.st_size > max_bytes
        or is_sensitive_path(os.path.realpath(path))
    ):
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOCTTY", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        # The file opened must be the one inspected: a swap between the two (the
        # only race left where O_NOFOLLOW is missing, as on Windows) is refused.
        if (info.st_dev, info.st_ino) != (seen.st_dev, seen.st_ino) or not stat.S_ISREG(
            info.st_mode
        ):
            return None
        data = bounded_read_fd(fd, max_bytes + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    # A file that grew past the cap after the inspection is refused like one that
    # was already too big.
    return data if len(data) <= max_bytes else None


def is_git_root(directory: str) -> bool:
    """Whether *directory* holds a ``.git`` git itself would stop at.

    A directory, or a ``gitdir:`` pointer file whose target exists. A pointer git
    rejects does not end the harness's own upward search, so it does not end this
    one. The pointer is read through :func:`read_fenced_file`, and a refused read
    answers "not a root", which only walks the search further up, so it refuses
    more, never less.
    """
    marker = os.path.join(directory, ".git")
    if os.path.isdir(marker):
        return True
    data = read_fenced_file(marker, _GIT_POINTER_MAX_BYTES)
    if data is None:
        return False
    try:
        first = data.decode("utf-8").splitlines()[0].strip()
    except (UnicodeDecodeError, IndexError):
        return False
    if not first.startswith("gitdir:"):
        return False
    target = first[len("gitdir:") :].strip()
    return bool(target) and os.path.isdir(os.path.join(directory, target))


def ancestors_to_git_root(start: str) -> list[str]:
    """*start* and its parents up to its git root, or to the filesystem root."""
    out: list[str] = []
    current = start
    while True:
        out.append(current)
        if is_git_root(current):
            return out
        parent = os.path.dirname(current)
        if parent == current:
            return out
        current = parent
