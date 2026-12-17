"""Per-document exclusion and atomic publication for the filesystem store.

The R3 conditional write (thread T-prismind-conditional-write-and-sources-
index) needs the revision comparison and the write in one exclusive section
(acceptance condition (b)). Two layers make that section:

- a process-local ``threading.Lock`` per path, so threads of one server do
  not race each other;
- an OS file lock on a lock file per path (``fcntl.flock`` on POSIX,
  ``msvcrt.locking`` on Windows), so separate processes -- the MCP server and
  the sync job, two servers -- do not either.

Lock files live in ``<tempdir>/spirrow-prismind-locks/<sha256(path)>.lock``,
never in the docs tree or a Git work tree. No dependency is added.

The lock only excludes writers that take it. An editor saving the file
directly does not; what the store guarantees against such writers is stated
in :meth:`FilesystemDocumentStore.write`'s docstring.
"""

import contextlib
import hashlib
import os
import secrets
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Iterator, Optional, Union

__all__ = [
    "doc_lock",
    "lock_dir",
    "mode_of",
    "read_bytes",
    "replace_file",
    "revision_of",
    "sweep_stale_temps",
    "write_temp",
]

_IS_WINDOWS = sys.platform == "win32"

if _IS_WINDOWS:  # pragma: no cover - platform branch
    import msvcrt
else:  # pragma: no cover - platform branch
    import fcntl

_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()

# Windows refuses to open, rename over or read a file another handle holds
# without FILE_SHARE_DELETE, which CPython's ``open`` does not pass. Readers
# are short-lived, so a bounded retry rides that out; POSIX never needs it.
_WIN_RETRIES = 200
_WIN_RETRY_SLEEP = 0.005

PathLike = Union[str, os.PathLike]


def revision_of(raw: bytes) -> str:
    """``"sha256:" + hex`` of the raw bytes: frontmatter, body and newlines."""
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def lock_dir() -> Path:
    """Where lock files live: outside the docs tree and any Git work tree."""
    return Path(tempfile.gettempdir()) / "spirrow-prismind-locks"


def _key(path: PathLike) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _thread_lock(key: str) -> threading.Lock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def _file_lock(key: str) -> Iterator[None]:
    directory = lock_dir()
    directory.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(key.encode("utf-8")).hexdigest() + ".lock"
    fd = os.open(str(directory / name), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if _IS_WINDOWS:  # pragma: no cover - platform branch
            while True:
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    # LK_LOCK itself retries for ~10 s before raising.
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    continue
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:  # pragma: no cover - platform branch
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def doc_lock(*paths: PathLike) -> Iterator[None]:
    """Hold the exclusive section for every path given.

    Paths are locked in ascending key order, whatever order they are passed
    in, so two callers locking the same pair (a ``move``'s source and
    destination) take the locks in the same order.
    """
    keys = sorted({_key(p) for p in paths})
    with contextlib.ExitStack() as stack:
        for key in keys:
            stack.enter_context(_thread_lock(key))
            stack.enter_context(_file_lock(key))
        yield


def read_bytes(path: Path) -> bytes:
    """``path.read_bytes()``, riding out Windows' transient sharing errors.

    Only ``PermissionError`` on Windows is retried; a missing file is an
    answer and propagates at once.
    """
    attempt = 0
    while True:
        try:
            return path.read_bytes()
        except PermissionError:
            attempt += 1
            if not _IS_WINDOWS or attempt >= _WIN_RETRIES:
                raise
            time.sleep(_WIN_RETRY_SLEEP)


def mode_of(path: Path) -> int:
    """Permission bits of ``path`` (``stat.S_IMODE`` of its ``st_mode``)."""
    return stat.S_IMODE(path.stat().st_mode)


def write_temp(
    directory: Path,
    target_name: str,
    data: bytes,
    mode: Optional[int] = None,
) -> Path:
    """Write ``data`` to a fresh ``.<target_name>.<rand>.tmp`` and fsync it.

    The name does not end in ``.md``, so no scan picks it up. On failure the
    partial temp file is removed and the error re-raised.

    ``mode=None`` creates the file the way ``open(..., "w")`` would (0o666
    less the umask), which is what the store did before it published through
    a temp file. Pass ``mode`` (from :func:`mode_of` on the file being
    replaced) so that ``os.replace`` keeps the replaced file's permission
    bits -- a 0o600 document stays 0o600 (pinned by ``tests/
    test_filesystem_document_store.py::TestConditionalWrite::
    test_write_keeps_restricted_mode``).

    With ``mode`` given, the temp file is created with ``mode`` as its
    creation mode, so the umask can only take bits away from it: at no
    point is it more open than ``mode``. Any permission bits the umask
    removed are put back with ``os.fchmod`` on the open descriptor before
    the first byte is written, so the content is only ever written into a
    file whose rwx bits are already the final ones (pinned by ``tests/
    test_filesystem_document_store.py::TestTempFilePermissions``). The full
    ``mode``, setuid/setgid/sticky included, is applied again through the
    descriptor after the last write and before fsync (pinned by ``tests/
    test_filesystem_document_store.py::TestTempFilePermissions::
    test_setuid_bit_survives_the_write``). ``mode``
    is applied on POSIX only; on Windows it is ignored.
    """
    tmp = directory / f".{target_name}.{secrets.token_hex(8)}.tmp"
    # O_BINARY: without it Windows opens the fd in text mode and rewrites
    # every LF as CRLF, so the bytes on disk -- and their revision -- would
    # not be the bytes the caller passed.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    posix_mode = mode is not None and not _IS_WINDOWS
    fd = os.open(str(tmp), flags, (mode & 0o777) if posix_mode else 0o666)
    try:
        try:
            if posix_mode:
                # Before any write: restore the permission bits the umask
                # took away, so the content only ever lands in a file whose
                # rwx bits are already the final ones.
                os.fchmod(fd, mode & 0o777)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            if posix_mode:
                # After the last write: the full mode, setuid/setgid/sticky
                # included. A write by a process without CAP_FSETID may
                # clear setuid/setgid, so they are applied only now.
                os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return tmp


def replace_file(tmp: Path, target: Path) -> None:
    """``os.replace(tmp, target)``: an atomic swap of the whole file."""
    attempt = 0
    while True:
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            attempt += 1
            if not _IS_WINDOWS or attempt >= _WIN_RETRIES:
                raise
            time.sleep(_WIN_RETRY_SLEEP)


def sweep_stale_temps(directory: Path, target_name: str, max_age: float) -> None:
    """Remove ``.<target_name>.*.tmp`` older than ``max_age`` seconds.

    Leftovers from a writer that stopped between writing its temp file and
    publishing it. The store calls it while holding the document's lock,
    after its own temp file has been published.
    """
    now = time.time()
    try:
        candidates = list(directory.glob(f".{target_name}.*.tmp"))
    except OSError:
        return
    for candidate in candidates:
        try:
            if now - candidate.stat().st_mtime > max_age:
                candidate.unlink()
        except OSError:
            continue
