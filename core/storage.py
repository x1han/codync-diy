"""Shared filesystem storage, locking, and path-safety primitives."""

from __future__ import annotations

import errno
import os
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

try:  # POSIX
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

try:  # Windows best-effort fallback
    import msvcrt  # type: ignore
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None


class StorageError(Exception):
    """A controlled storage or path-resolution failure."""


class StoragePathError(StorageError):
    """A path could not be resolved (for example a symlink loop)."""


class StorageLockTimeout(TimeoutError):
    """Timed out waiting for an exclusive file lock."""


def atomic_write_bytes(path: str | os.PathLike, data: bytes, mode: int | None = None) -> Path:
    """Write bytes atomically: temp file + fsync + optional chmod + replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
        try:
            dir_fd = os.open(str(target.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def atomic_exclusive_backup(
    path: str | os.PathLike,
    data: bytes,
    mode: int | None = None,
    stamp: str | None = None,
) -> Path:
    """Create a unique timestamped backup without overwriting an existing one.

    The bytes are written to a temporary file in the target directory, fsynced,
    and given ``mode`` (default: the existing file's mode).  The backup is then
    published with an exclusive hard link, falling back to ``O_EXCL`` on file
    systems without hard links.  Collisions add ``-1``, ``-2``, ... suffixes.
    """
    target = Path(path)
    if stamp is None:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    if mode is None:
        try:
            mode = stat.S_IMODE(target.stat().st_mode)
        except OSError:
            mode = 0o600
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    base = target.with_name(f"{target.name}.bak.{stamp}")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.bak.", suffix=".tmp", dir=str(parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        counter = 0
        while True:
            candidate = base if counter == 0 else Path(f"{base}-{counter}")
            try:
                os.link(tmp_name, candidate)
                return candidate
            except FileExistsError:
                counter += 1
                continue
            except OSError:
                # File systems without hard links: exclusive create fallback.
                try:
                    out_fd = os.open(
                        str(candidate), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode
                    )
                except FileExistsError:
                    counter += 1
                    continue
                try:
                    with os.fdopen(out_fd, "wb") as handle:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.chmod(str(candidate), mode)
                except BaseException:
                    try:
                        os.unlink(candidate)
                    except OSError:
                        pass
                    raise
                return candidate
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def resolve_path_checked(path: str | os.PathLike, label: str) -> Path:
    """Resolve a path into a controlled failure instead of a raw traceback.

    Python 3.14's Path.resolve() no longer raises on symlink loops; explicit
    ``os.path.realpath(..., strict=True)`` catches ELOOP on every supported
    Python version.  A missing leaf is resolved with strict=False after the
    ELOOP check path has been cleared.
    """
    candidate = Path(path)
    try:
        resolved = os.path.realpath(str(candidate), strict=True)
    except FileNotFoundError:
        # Normal missing output path (or dangling symlink): resolve the
        # existing portion while keeping the same lexical result.
        try:
            resolved = os.path.realpath(str(candidate), strict=False)
        except (RuntimeError, OSError) as error:
            raise StoragePathError(
                f"cannot resolve {label} path ({candidate}): {error}"
            ) from error
    except (RuntimeError, OSError) as error:
        raise StoragePathError(
            f"cannot resolve {label} path ({candidate}): {error}"
        ) from error
    return Path(resolved)


def path_is_within(path: str | os.PathLike, root: str | os.PathLike) -> bool:
    """Return True when the real path lies within the real root directory."""
    try:
        child = Path(resolve_path_checked(path, "path"))
        parent = Path(resolve_path_checked(root, "root"))
        child.relative_to(parent)
        return True
    except (StoragePathError, ValueError):
        return False


@contextmanager
def file_lock(
    lock_path: str | os.PathLike,
    *,
    timeout: float = 30.0,
    name: str | None = None,
    mode: int = 0o666,
) -> Iterator[None]:
    """Non-blocking flock/msvcrt lock with bounded retry timeout."""
    if fcntl is None and msvcrt is None:  # pragma: no cover
        raise RuntimeError("no supported file locking module available")
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    label = name if name is not None else path.name
    deadline = time.monotonic() + float(timeout)
    handle: int | None = None
    while True:
        if fcntl is not None:
            fd = os.open(str(path), os.O_RDWR | os.O_CREAT, mode)
            try:
                if mode != 0o666:
                    try:
                        os.chmod(str(path), mode)
                    except OSError:
                        pass
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                handle = fd
                break
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    os.close(fd)
                    if time.monotonic() >= deadline:
                        raise StorageLockTimeout(
                            f"timed out acquiring lock {label}"
                        ) from exc
                    time.sleep(0.01)
                    continue
                os.close(fd)
                raise
        else:  # pragma: no cover - Windows best-effort
            fd = os.open(str(path), os.O_RDWR | os.O_CREAT, mode)
            try:
                if mode != 0o666:
                    try:
                        os.chmod(str(path), mode)
                    except OSError:
                        pass
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                handle = fd
                break
            except OSError as exc:
                os.close(fd)
                if time.monotonic() >= deadline:
                    raise StorageLockTimeout(
                        f"timed out acquiring lock {label}"
                    ) from exc
                time.sleep(0.01)
    try:
        yield
    finally:
        if handle is not None:
            if fcntl is not None:
                try:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                finally:
                    os.close(handle)
            else:  # pragma: no cover
                try:
                    os.lseek(handle, 0, os.SEEK_SET)
                    msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
                finally:
                    os.close(handle)
