"""Per-document exclusion and atomic publication for the filesystem store.

The R3 conditional write (thread T-prismind-conditional-write-and-sources-
index) needs the revision comparison and the write in one exclusive section
(acceptance condition (b)). Two layers make that section:

- a process-local ``threading.Lock`` per path, so threads of one server do
  not race each other;
- an OS file lock on a lock file per path (``fcntl.flock`` on POSIX,
  ``msvcrt.locking`` on Windows), so separate processes -- the MCP server and
  the sync job, two servers -- do not either.

Lock files live in ``<lock dir>/<sha256(key)>.lock``. No dependency is
added. ``<lock dir>`` is ``$SPIRROW_PRISMIND_LOCK_DIR`` when that is set
(it must be an absolute path; set but empty or relative raises
:class:`LockDirUnsafe`), else ``<tempdir>/spirrow-prismind-locks``. That a
configured directory lies outside the docs tree and every Git work tree is
an operator requirement: this module has no way to check it, and it will
narrow the directory it is given to ``0o700``.

Exclusion between processes holds only between processes that resolve the
same lock directory on the same filesystem and see the documents under the
same paths. Two writers with different ``TMPDIR`` values, or with separate
private ``/tmp`` mounts (systemd ``PrivateTmp=``), would lock different
files and could both publish from one revision. Every process that
writes one docs tree -- the MCP server, the sync job -- must therefore set ``SPIRROW_PRISMIND_LOCK_DIR`` to the same
directory, unless they are known to share ``<tempdir>`` (pinned by
``tests/test_filesystem_document_store.py::TestConditionalWrite::
test_shared_lock_dir_excludes_writers_with_distinct_tmpdirs``).

On POSIX that directory must be private to the service identity, because
the exclusion is only as good as every writer opening the same inode. It
is created ``0o700``; an existing one must
be a real directory (not a symlink) owned by the effective uid, and is
narrowed to ``0o700`` if it is wider. Anything else raises
:class:`LockDirUnsafe` and the write does not happen. Each lock file is
opened without following a symlink and must be a regular file owned by the
effective uid, and is opened relative to a descriptor of the directory
just checked, so a directory swapped in afterwards is not used (pinned by
``tests/test_doc_lock_safety.py::TestPrivateLockDir``). The directories
above the lock directory must not be renamable by other users -- ``/tmp``
itself is sticky, so this holds for the default -- since the directory
is found by path when it is checked. Every process that writes one docs tree must
therefore run as the same user. On Windows ``<tempdir>`` is already the
user's own profile directory, and these checks are not made.

Two kinds of key share that machinery (:func:`_hold`):

- :func:`doc_lock` keys a path. The key is the path with its parent
  directory resolved to the real path and its own name kept
  (``normcase(join(realpath(parent), name))``), so one working tree opened
  under two spellings -- a real path and a path through a symlinked
  directory -- gets one lock, and a document that is itself a symlink keeps
  the same key before and after ``os.replace`` swaps its directory entry
  (pinned by ``tests/test_doc_lock.py``).
- :func:`id_lock` keys a document id (``"id\\0" + doc_id``), whatever
  repository or path it is under. A path does not identify a document
  whose working copy is being moved; the id does (thread
  T-prismind-conditional-write-and-sources-index, msg-312 / msg-314).

Order rule: a caller takes its path locks first, then the id lock, and
never takes a path lock while holding an id lock. Both kinds are taken in
that one order by every caller, so they cannot deadlock each other.

Deployment note: the path key changed from ``abspath`` to the form above
and the id lock is new (msg-314). For a path whose spelling is already
resolved the old and new keys are the same, but for an aliased spelling
they differ, and an old process never takes the id lock. Mixed old and
new processes therefore cannot guarantee mutual exclusion; replace every
process together.

The lock only excludes writers that take it. An editor saving the file
directly does not; what the store guarantees against such writers is stated
in ``docs/DESIGN.md``, section 「条件付き書き込み（filesystem store, R3）」,
「保証の範囲」.
"""

import contextlib
import errno
import hashlib
import os
import re
import secrets
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Iterator, Optional, Union

__all__ = [
    "LockDirUnsafe",
    "doc_lock",
    "id_lock",
    "lock_dir",
    "mode_of",
    "read_bytes",
    "replace_file",
    "revision_of",
    "sweep_stale_temps",
    "write_temp",
]

_IS_WINDOWS = sys.platform == "win32"

# fcntl is imported where it is used (_file_lock), not here: importing the
# package -- which imports this module through filesystem_document_store --
# must work where fcntl is unavailable, so the rest / mcp memory backends
# still load there. Pinned by tests/test_memory_backends.py::
# TestFileModeNeedsPosix::test_rest_and_mcp_load_and_start_without_fcntl.
if _IS_WINDOWS:  # pragma: no cover - platform branch
    import msvcrt

# key -> [lock, number of callers holding or waiting for it]. An entry is
# removed when its count drops to zero, so the map holds only keys in use
# (pinned by tests/test_doc_lock_safety.py::
# TestThreadLockRegistry).
_THREAD_LOCKS: dict[str, list] = {}
_THREAD_LOCKS_GUARD = threading.Lock()

LOCK_DIR_ENV = "SPIRROW_PRISMIND_LOCK_DIR"

# Windows refuses to open, rename over or read a file another handle holds
# without FILE_SHARE_DELETE, which CPython's ``open`` does not pass. Readers
# are short-lived, so a bounded retry rides that out; POSIX never needs it.
_WIN_RETRIES = 200
_WIN_RETRY_SLEEP = 0.005

# ``msvcrt.locking(LK_LOCK)`` tries for about 10 s and then raises
# ``OSError`` with errno EDEADLOCK: that, and only that, means "another
# holder". It is retried this many times (about 5 minutes) and then raised
# as a TimeoutError; any other OSError is permanent and raised at once
# (pinned by tests/test_doc_lock_safety.py::
# TestWindowsLockRetry).
_WIN_LOCK_ATTEMPTS = 30
_WIN_CONTENTION_ERRNOS = frozenset(
    e for e in (getattr(errno, "EDEADLOCK", None), getattr(errno, "EDEADLK", None))
    if e is not None
)

# write_temp's random part, between the name digest and ".tmp".
_TEMP_SUFFIX = re.compile(r"[0-9a-f]{16}")

PathLike = Union[str, os.PathLike]


def revision_of(raw: bytes) -> str:
    """``"sha256:" + hex`` of the raw bytes: frontmatter, body and newlines."""
    return "sha256:" + hashlib.sha256(raw).hexdigest()


class LockDirUnsafe(OSError):
    """The lock directory or a lock file is not private to this user."""


def lock_dir() -> Path:
    """Where lock files live: outside the docs tree and any Git work tree.

    ``$SPIRROW_PRISMIND_LOCK_DIR`` if set, else
    ``<tempdir>/spirrow-prismind-locks``; see the module docstring for why
    every writer of a tree must resolve the same one.
    """
    configured = os.environ.get(LOCK_DIR_ENV)
    if configured is not None:  # set but empty is an error, not "unset"
        if not os.path.isabs(configured):
            raise LockDirUnsafe(
                f"{LOCK_DIR_ENV} must be an absolute path, got {configured!r}"
            )
        return Path(configured)
    return Path(tempfile.gettempdir()) / "spirrow-prismind-locks"


def _ensure_private_dir(directory: Path) -> int:
    """Create ``directory`` 0o700, or check an existing one is ours alone.

    POSIX only; see the module docstring. Raises :class:`LockDirUnsafe`.
    Returns an open descriptor of the checked directory; the caller opens
    the lock file relative to it (``dir_fd``) and closes it, so a
    directory renamed away and replaced after the check is not the one
    used (pinned by ``tests/test_doc_lock_safety.py::TestPrivateLockDir::
    test_directory_swapped_after_the_check_is_not_used``).
    """
    directory.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    # Checked and narrowed through one descriptor opened without following
    # a symlink, so the check cannot be redirected through one (pinned by
    # tests/test_doc_lock_safety.py::TestPrivateLockDir::
    # test_symlinked_directory_is_refused).
    try:
        fd = os.open(
            str(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
    except OSError as e:
        raise LockDirUnsafe(
            f"lock directory {directory} is not a directory (a symlink or "
            f"a file is there: {e.strerror}); refusing to take locks "
            "through it"
        ) from e
    try:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid():
            raise LockDirUnsafe(
                f"lock directory {directory} is owned by uid {st.st_uid}, "
                f"not by this process (uid {os.geteuid()}); refusing to "
                "take locks through it"
            )
        if stat.S_IMODE(st.st_mode) & 0o077:
            # Ours, but open to others: narrow it.
            os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_lock_file(path: Path, dir_fd: Optional[int] = None) -> int:
    """Open (creating) one lock file, refusing anything not ours.

    On POSIX ``path`` is a bare name opened relative to ``dir_fd``.
    """
    if _IS_WINDOWS:  # pragma: no cover - platform branch
        return os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    fd = os.open(
        str(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd
    )
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            raise LockDirUnsafe(
                f"lock file {path} is not a regular file owned by this "
                "process's uid; refusing to lock through it"
            )
    except BaseException:
        os.close(fd)
        raise
    return fd


def _win_lock(fd: int) -> None:
    """Take the 1-byte ``msvcrt`` lock, retrying contention only."""
    for _ in range(_WIN_LOCK_ATTEMPTS):
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            # LK_LOCK itself retries for ~10 s before raising.
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            return
        except OSError as e:
            if e.errno not in _WIN_CONTENTION_ERRNOS:
                raise
    raise TimeoutError(
        f"lock still held by another process after {_WIN_LOCK_ATTEMPTS} "
        "attempts of msvcrt.locking"
    )


def _path_key(path: PathLike) -> str:
    """The lock key of a path: real parent directory, own name kept.

    Only the parent is resolved. ``realpath`` of the whole path would follow
    a document that is itself a symlink to its target, and ``os.replace``
    replaces the link's own directory entry -- the key would change under
    the operation. A parent that does not exist yet (a move's destination
    folder) is resolved as far as it exists, by the same rule on every
    side, so every caller still derives the same key.
    """
    # No lexical normalisation before realpath: ``abspath`` would collapse
    # ``alias/..`` before the symlink ``alias`` is resolved, so one entry
    # spelled through a symlink and ``..`` would get a second key (PR #48
    # gate round 1; pinned by tests/test_doc_lock.py::
    # test_path_key_resolves_a_symlink_before_parent_traversal).
    raw = os.fspath(path)
    if not os.path.isabs(raw):
        raw = os.path.join(os.getcwd(), raw)
    parent, name = os.path.split(raw)
    if name in ("", os.curdir, os.pardir):
        return os.path.normcase(os.path.realpath(raw))
    return os.path.normcase(os.path.join(os.path.realpath(parent), name))


def _id_key(doc_id: str) -> str:
    # "id\0" cannot begin a path key, so the two namespaces never collide.
    return "id\0" + doc_id


# The name stage 2b's same-lock-key check and its tests use (``move``
# refuses a destination whose lock key is its source's). It is the path key
# above, so that check and the lock itself always agree on what "the same
# path" is.
_key = _path_key


@contextlib.contextmanager
def _thread_lock(key: str) -> Iterator[None]:
    with _THREAD_LOCKS_GUARD:
        entry = _THREAD_LOCKS.get(key)
        if entry is None:
            entry = [threading.Lock(), 0]
            _THREAD_LOCKS[key] = entry
        entry[1] += 1
    try:
        with entry[0]:
            yield
    finally:
        with _THREAD_LOCKS_GUARD:
            entry[1] -= 1
            if entry[1] == 0:
                del _THREAD_LOCKS[key]


@contextlib.contextmanager
def _file_lock(key: str) -> Iterator[None]:
    directory = lock_dir()
    # fsencode: a POSIX path may hold bytes that are not UTF-8.
    name = hashlib.sha256(os.fsencode(key)).hexdigest() + ".lock"
    if _IS_WINDOWS:  # pragma: no cover - platform branch
        directory.mkdir(parents=True, exist_ok=True)
        fd = _open_lock_file(directory / name)
    else:  # pragma: no cover - platform branch
        dir_fd = _ensure_private_dir(directory)
        try:
            fd = _open_lock_file(Path(name), dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
    try:
        if _IS_WINDOWS:  # pragma: no cover - platform branch
            _win_lock(fd)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:  # pragma: no cover - platform branch
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _hold(keys: "set[str]") -> Iterator[None]:
    """Take the process-local lock and the OS file lock of every key.

    Keys are taken in ascending order and released in reverse through one
    ``ExitStack``, so an exception at any point releases exactly what was
    taken. :func:`doc_lock` and :func:`id_lock` differ only in the keys
    they pass here.
    """
    with contextlib.ExitStack() as stack:
        for key in sorted(keys):
            stack.enter_context(_thread_lock(key))
            stack.enter_context(_file_lock(key))
        yield


@contextlib.contextmanager
def doc_lock(*paths: PathLike) -> Iterator[None]:
    """Hold the exclusive section for every path given.

    Paths are locked in ascending key order, whatever order they are passed
    in, so two callers locking the same pair (a ``move``'s source and
    destination) take the locks in the same order.
    """
    with _hold({_path_key(p) for p in paths}):
        yield


@contextlib.contextmanager
def id_lock(doc_id: str) -> Iterator[None]:
    """Hold the exclusive section for one document id.

    Taken by ``move`` (always) and by ``write`` when the id resolved to the
    canonical document, each time inside that operation's path locks. See
    the module docstring for the order rule.
    """
    with _hold({_id_key(doc_id)}):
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


def _name_digest(target_name: str) -> str:
    """16 hex digits of sha256 of the target's name, for its temp names."""
    return hashlib.sha256(os.fsencode(target_name)).hexdigest()[:16]


def temp_name_for(target_name: str) -> str:
    """A fresh temp file name for ``target_name``.

    ``.<16-hex digest of the name>.<16 random hex>.tmp``: 38 bytes whatever
    the target is called, so a document whose own name is near the
    filesystem's component limit (255 bytes; fewer characters in Japanese)
    still gets a temp file (pinned by
    ``tests/test_doc_lock_safety.py::TestTempNames``).
    """
    return f".{_name_digest(target_name)}.{secrets.token_hex(8)}.tmp"


_ACL_UNSUPPORTED = frozenset(
    e for e in (getattr(errno, "ENOTSUP", None), getattr(errno, "EOPNOTSUPP", None))
    if e is not None
)


def _refuse_access_acl(target: Union[int, str], what: str) -> None:
    """Raise ``PermissionError`` unless ``target`` surely has no access ACL.

    ``target`` is a path or an open descriptor. Fails closed (pinned by
    ``tests/test_doc_lock_safety.py::TestOwnershipCarriedOver``): an ACL present, an enumeration error, or
    a platform without ``os.listxattr`` all refuse. Only ENOTSUP /
    EOPNOTSUPP -- a filesystem without extended attributes, which
    therefore holds no ACL -- counts as "none".
    """
    listxattr = getattr(os, "listxattr", None)
    if listxattr is None:
        raise PermissionError(
            errno.EPERM, f"cannot check the {what} for a POSIX ACL here"
        )
    try:
        names = listxattr(target)
    except OSError as e:
        if e.errno in _ACL_UNSUPPORTED:
            return
        raise PermissionError(
            errno.EPERM, f"cannot check the {what} for a POSIX ACL ({e.strerror})"
        ) from e
    if "system.posix_acl_access" in names:
        raise PermissionError(
            errno.EPERM,
            f"the {what} carries a POSIX ACL, which this store does not "
            "reproduce; refusing to replace the document",
        )


def _windows_security(path: Path) -> str:
    """Windows: ``path``'s owner and DACL as an SDDL string.

    Any failure to read them raises ``PermissionError``, so a caller that
    compares two descriptors refuses rather than proceeding on a guess.
    """
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    sd = ctypes.c_void_p()
    # SE_FILE_OBJECT = 1; OWNER_SECURITY_INFORMATION | DACL_... = 1 | 4
    err = advapi32.GetNamedSecurityInfoW(
        wintypes.LPCWSTR(str(path)), 1, 5, None, None, None, None,
        ctypes.byref(sd),
    )
    if err:
        raise PermissionError(
            errno.EPERM, f"cannot read the file's permissions (error {err})",
            str(path),
        )
    text = wintypes.LPWSTR()
    try:
        # SDDL_REVISION_1 = 1
        if not advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            sd, 1, 5, ctypes.byref(text), None
        ):
            raise PermissionError(
                errno.EPERM, "cannot read the file's permissions", str(path)
            )
        try:
            return str(text.value)
        finally:
            kernel32.LocalFree(text)
    finally:
        kernel32.LocalFree(sd)


def _exists_for_security(path: Path) -> bool:
    """Whether ``path`` exists, for a permission check that must not guess.

    Only ``FileNotFoundError`` from ``os.lstat`` means absent; any other
    failure (an access error, say) raises ``PermissionError`` instead of
    reading as "no file", so a check that depends on the answer is never
    skipped by a lookup that failed (pinned by ``tests/
    test_doc_lock_safety.py::TestWindowsSecurityStubbed::
    test_failed_lookup_refuses``).
    """
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as e:
        raise PermissionError(
            errno.EPERM,
            f"cannot tell whether the file exists ({e.strerror}); "
            "refusing to write",
            str(path),
        ) from e
    return True


def _require_same_windows_security(document: Path, tmp: Path) -> None:
    """Windows: refuse unless ``tmp`` has exactly ``document``'s permissions.

    The temp file can only take the permissions its directory hands a new
    file. Whether those equal the document's is not something the
    document's own flags can tell (an NTFS file moved in from another
    directory keeps its old, still "inherited", ACEs), so the two actual
    descriptors -- owner and DACL, protection and inheritance flags
    included -- are read and compared. Any difference, or any failure to
    read either, raises ``PermissionError`` (pinned by ``tests/
    test_doc_lock_safety.py::TestWindowsSecurityStubbed`` and, on Windows,
    ``tests/test_doc_lock_safety.py::TestWindowsDacl``).
    """
    if _windows_security(document) != _windows_security(tmp):
        raise PermissionError(
            errno.EPERM,
            "the replacement would not get the document's permissions "
            "(owner or DACL differ); refusing to replace it",
            str(document),
        )


def _reproduce_owner(fd: int, owner_of: Path) -> None:
    """Give the temp file ``owner_of``'s owner and group, or refuse.

    POSIX only. A new inode takes the creating user and the directory's
    group (a setgid directory's, say), and copying only the permission
    bits onto it could hand a ``0o640`` document of group ``restricted``
    to the members of another group. So
    the uid and gid are carried over with ``fchown`` before any content is
    written; where that is not permitted (another user's file, a group the
    service is not in) the write is refused with ``PermissionError``. A
    document with a POSIX ACL is refused too (:func:`_refuse_access_acl`),
    since the ACL is not reproduced (pinned by ``tests/
    test_doc_lock_safety.py::TestOwnershipCarriedOver``).
    """
    st = os.stat(owner_of)
    _refuse_access_acl(str(owner_of), "document")
    mine = os.fstat(fd)
    if (mine.st_uid, mine.st_gid) == (st.st_uid, st.st_gid):
        return
    try:
        os.fchown(
            fd,
            st.st_uid if mine.st_uid != st.st_uid else -1,
            st.st_gid if mine.st_gid != st.st_gid else -1,
        )
    except OSError as e:
        raise PermissionError(
            errno.EPERM,
            f"cannot give the replacement the document's owner "
            f"{st.st_uid}:{st.st_gid} ({e.strerror}); refusing to replace it",
            str(owner_of),
        ) from e


def write_temp(
    directory: Path,
    target_name: str,
    data: bytes,
    mode: Optional[int] = None,
    owner_of: Optional[Path] = None,
) -> Path:
    """Write ``data`` to a fresh temp file (:func:`temp_name_for`), fsynced.

    The name does not end in ``.md``, so no scan picks it up. On failure the
    partial temp file is removed and the error re-raised.

    ``owner_of`` (POSIX, with ``mode``) is the file being replaced: its
    owner and group are carried over before any content is written, or the
    write is refused (:func:`_reproduce_owner`).

    ``mode=None`` creates the file the way ``open(..., "w")`` would (0o666
    less the umask), which is what the store did before it published through
    a temp file. Pass ``mode`` (from :func:`mode_of` on the file being
    replaced) so that ``os.replace`` keeps the replaced file's permission
    bits -- a 0o600 document stays 0o600 (pinned by ``tests/
    test_filesystem_document_store.py::TestConditionalWrite::
    test_write_keeps_restricted_mode``).

    With ``mode`` given, the temp file is created with only ``mode``'s
    owner bits (``mode & 0o700``), and the umask can only take bits away
    from that: at no point is it more open than ``mode``, and until its
    owner and group are the document's (``owner_of``) nobody but its
    creator has any access. Any permission bits the umask
    removed are put back with ``os.fchmod`` on the open descriptor before
    the first byte is written, so the content is only ever written into a
    file whose rwx bits are already the final ones (pinned by ``tests/
    test_filesystem_document_store.py::TestTempFilePermissions``). The full
    ``mode``, sticky bit included, is applied again through the descriptor
    after the last write and before fsync. ``mode`` is applied on POSIX
    only; on Windows it is ignored.

    A ``mode`` with setuid or setgid is refused with ``PermissionError``
    before any file is created: carrying those bits onto new content would
    let whoever supplies the bytes publish a privileged executable (pinned
    by ``tests/test_doc_lock_safety.py::TestPrivilegeBits``).

    On Windows, the empty temp file's owner and DACL are compared, before
    any content is written, with those of ``directory / target_name``
    whenever it exists, and also with ``owner_of``'s whenever it is given
    (it must exist; it is checked on its own even when it names the
    destination, pinned by ``tests/test_doc_lock_safety.py::
    TestWindowsSecurityStubbed::test_case_distinct_owner_of_is_checked``);
    a difference, or a lookup that fails
    for any reason but absence, is refused with ``PermissionError``
    (:func:`_require_same_windows_security`, :func:`_exists_for_security`).
    """
    if mode is not None and not _IS_WINDOWS and mode & 0o6000:
        raise PermissionError(
            errno.EPERM,
            f"refusing to replace a setuid/setgid file (mode {mode:o})",
        )
    # Windows: every file whose permissions the replacement must equal --
    # the actual destination whenever it exists, and any ``owner_of``,
    # which must exist.
    must_match: list[Path] = []
    if _IS_WINDOWS:
        destination = directory / target_name
        if _exists_for_security(destination):
            must_match.append(destination)
        # Checked on its own even when it looks like the destination:
        # Windows path equality folds case, which a case-sensitive
        # directory does not.
        if owner_of is not None:
            if not _exists_for_security(owner_of):
                raise PermissionError(
                    errno.EPERM,
                    "the file whose permissions the replacement should "
                    "take does not exist; refusing to write",
                    str(owner_of),
                )
            must_match.append(owner_of)
    tmp = directory / temp_name_for(target_name)
    # O_BINARY: without it Windows opens the fd in text mode and rewrites
    # every LF as CRLF, so the bytes on disk -- and their revision -- would
    # not be the bytes the caller passed.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    posix_mode = mode is not None and not _IS_WINDOWS
    # Created with the owner's bits only: until the owner and group are
    # the document's, nobody else gets any access.
    fd = os.open(str(tmp), flags, (mode & 0o700) if posix_mode else 0o666)
    try:
        try:
            for existing in must_match:
                # Still empty: nothing has been written that could leak.
                _require_same_windows_security(existing, tmp)
            if posix_mode:
                # A directory's default ACL can give the new inode an access
                # ACL whose named entries fchmod below would re-enable.
                _refuse_access_acl(fd, "temp file (inherited ACL)")
            if posix_mode and owner_of is not None:
                _reproduce_owner(fd, owner_of)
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
                # After the last write: the full mode (sticky included;
                # setuid/setgid were refused above).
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
    """``os.replace(tmp, target)``: an atomic swap of the whole file.

    On Windows an existing ``target`` whose owner or DACL differ from
    ``tmp``'s is refused with ``PermissionError`` before the swap
    (:func:`_require_same_windows_security`), whoever wrote ``tmp``. The
    check is repeated before every attempt, so a retry after a sharing
    error never relies on an earlier answer, and its own refusal is not
    retried (pinned by ``tests/test_doc_lock_safety.py::
    TestWindowsSecurityStubbed::test_each_retry_checks_again``).
    """
    attempt = 0
    while True:
        if _IS_WINDOWS and _exists_for_security(target):
            _require_same_windows_security(target, tmp)
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            attempt += 1
            if not _IS_WINDOWS or attempt >= _WIN_RETRIES:
                raise
            time.sleep(_WIN_RETRY_SLEEP)


def _is_temp_of(name: str, target_name: str) -> bool:
    """Whether ``name`` is exactly a :func:`write_temp` name for the target.

    ``.<digest of target_name>.<16 lowercase hex>.tmp``, compared literally
    -- no glob, so ``[``, ``*`` or ``?`` in a document name cannot widen
    the match.
    """
    prefix = f".{_name_digest(target_name)}."
    if not (name.startswith(prefix) and name.endswith(".tmp")):
        return False
    middle = name[len(prefix):-len(".tmp")]
    return _TEMP_SUFFIX.fullmatch(middle) is not None


def sweep_stale_temps(directory: Path, target_name: str, max_age: float) -> None:
    """Remove this target's :func:`write_temp` files older than ``max_age`` s.

    Leftovers from a writer that stopped between writing its temp file and
    publishing it. The store calls it while holding the document's lock,
    after its own temp file has been published. Only names
    :func:`_is_temp_of` accepts are touched; an unrelated
    ``.report.md.backup.tmp`` or another document's temp file is left alone
    (pinned by ``tests/test_doc_lock_safety.py::TestSweepStaleTemps``).
    """
    now = time.time()
    try:
        names = [n for n in os.listdir(directory) if _is_temp_of(n, target_name)]
    except OSError:
        return
    for name in names:
        candidate = directory / name
        try:
            if now - candidate.lstat().st_mtime > max_age:
                candidate.unlink()
        except OSError:
            continue
