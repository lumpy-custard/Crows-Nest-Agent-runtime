"""Runtime-side capture of file deliverables (ADR-43).

The runtime never takes a file on the model's word. It opens the file itself,
inside the attempt's output directory, one path component at a time without
following symbolic links, accepts only a regular file within its size limit, and
copies it to a runtime-owned evidence directory that no worker can write. Checks
and the result manifest use that copy, so later changes by the agent's worker
cannot alter what was validated.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..core.ports import FileRejected

OUT_PREFIX = PurePosixPath("/out")


def normalise_output_path(path: object) -> PurePosixPath:
    """The path *inside* ``/out`` that the agent named, or :class:`FileRejected`.

    Accepts ``/out/a/b.md`` or ``a/b.md`` (relative to ``/out``). Anything that
    leaves ``/out`` is rejected, not reinterpreted.
    """
    if not isinstance(path, str) or not path.strip():
        raise FileRejected("must be the path of a file under /out")
    if len(path) > 1_024 or any(c in path for c in "\x00\n\r"):
        raise FileRejected("is not a usable path")
    p = PurePosixPath(path.strip())
    if p.is_absolute():
        if p == OUT_PREFIX or OUT_PREFIX not in p.parents:
            raise FileRejected(f"{path!r} is not under /out")
        p = p.relative_to(OUT_PREFIX)
    parts = [part for part in p.parts if part != "."]
    if not parts or any(part == ".." for part in parts):
        raise FileRejected(f"{path!r} is not a file path inside /out")
    return PurePosixPath(*parts)


@dataclass(frozen=True)
class Captured:
    relative: PurePosixPath
    content: bytes
    sha256: str


def read_output_file(
    out_dir: Path, relative: PurePosixPath, max_bytes: int, *, shown_prefix: str = "/out"
) -> Captured:
    """Read ``out_dir/relative`` safely. Every failure is a :class:`FileRejected`."""
    shown = f"{shown_prefix}/{relative}"
    flags_dir = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fds: list[int] = []
    try:
        fds.append(os.open(out_dir, flags_dir))
        parts = relative.parts
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            flags = (
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC if last else flags_dir
            )
            try:
                fd = os.open(part, flags, dir_fd=fds[-1])
            except OSError as exc:
                raise FileRejected(_why(fds[-1], part, shown, exc)) from None
            fds.append(fd)
        fd = fds[-1]
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise FileRejected(f"{shown} is not a regular file")
        if info.st_size == 0:
            raise FileRejected(f"{shown} is empty")
        if info.st_size > max_bytes:
            raise FileRejected(f"{shown} is larger than the {max_bytes}-byte limit")
        chunks: list[bytes] = []
        total = 0
        while chunk := os.read(fd, 1 << 16):
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:  # grew while reading
                raise FileRejected(f"{shown} is larger than the {max_bytes}-byte limit")
        content = b"".join(chunks)
    finally:
        for f in reversed(fds):
            os.close(f)
    if not content:
        raise FileRejected(f"{shown} is empty")
    return Captured(relative, content, hashlib.sha256(content).hexdigest())


def _why(dir_fd: int, part: str, shown: str, exc: OSError) -> str:
    """Name the real reason a path component could not be opened."""
    try:
        mode = os.lstat(part, dir_fd=dir_fd).st_mode
    except FileNotFoundError:
        return f"{shown} does not exist"
    except OSError:
        mode = 0
    if stat.S_ISLNK(mode) or exc.errno in (errno.ELOOP, errno.EMLINK):
        return f"{shown} is or passes through a symbolic link"
    if exc.errno == errno.ENOTDIR:
        return f"{shown} does not exist"
    return f"{shown} cannot be opened ({exc.strerror})"


def store_copy(dest_dir: Path, name: str, captured: Captured) -> Path:
    """Write the runtime's copy (mode 0600) and return its path."""
    target_dir = dest_dir / name
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = target_dir / captured.relative.name
    if target.is_symlink() or target.exists():
        target.unlink()
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(captured.content)
    return target
