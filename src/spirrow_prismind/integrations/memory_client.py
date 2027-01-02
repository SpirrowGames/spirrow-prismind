"""Memory client for session state, identity and other small records.

One backend holds the data: a local JSON file (``file``), a REST memory
server (``rest``) or an MCP/SSE memory server (``mcp``). There is no
fallback between them.
"""

import asyncio
import json
import logging
import os
import stat
import tempfile
import threading
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal, Optional, TypeVar

import httpx

from .retry import RETRYABLE_EXCEPTIONS, with_retry

logger = logging.getLogger(__name__)

T = TypeVar("T")


# ===================
# Data Classes
# ===================


@dataclass
class MemoryEntry:
    """An entry in the memory server."""
    key: str
    value: Any
    created_at: str = ""
    updated_at: str = ""


@dataclass
class MemoryOperationResult:
    """Result of a memory operation."""
    success: bool
    key: str = ""
    message: str = ""


@dataclass
class SessionState:
    """Session state stored in memory.

    ``embodiment`` (ADR-2026-05-29-12) is the self-declared runtime form of
    the calling agent at the moment of the latest checkpoint / resume. It
    is per-session-meta (overwritten on each checkpoint), not a per-call
    history; the history of declared embodiments lives on chatroom msgs
    (Conclair side, also per ADR-12). ``None`` means the field was not
    declared on the latest checkpoint.
    """
    project: str
    user: str
    author: str = ""
    current_phase: str = ""
    current_task: str = ""
    last_completed: str = ""
    blockers: list[str] = field(default_factory=list)
    notes: str = ""
    last_summary: str = ""
    next_action: str = ""
    updated_at: str = ""
    embodiment: Optional[str] = None  # ADR-2026-05-29-12 self-declared
    # Thread partition ("" = the author-level / legacy record). A non-empty
    # value selects the ``prismind:thread_session:`` key namespace.
    thread: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SessionState":
        """Create from dictionary."""
        return cls(
            project=data.get("project", ""),
            user=data.get("user", ""),
            author=data.get("author", ""),
            current_phase=data.get("current_phase", ""),
            current_task=data.get("current_task", ""),
            last_completed=data.get("last_completed", ""),
            blockers=data.get("blockers", []),
            notes=data.get("notes", ""),
            last_summary=data.get("last_summary", ""),
            next_action=data.get("next_action", ""),
            updated_at=data.get("updated_at", ""),
            embodiment=data.get("embodiment"),
            thread=data.get("thread") or "",
        )


SESSION_KEY_PREFIX = "prismind:session:"
THREAD_SESSION_KEY_PREFIX = "prismind:thread_session:"


def validate_session_partition(author: str, thread: str) -> None:
    """Reject an ``(author, thread)`` pair that cannot name a thread record.

    ``thread == ""`` is the legacy (author-level) partition and is always
    accepted. A non-empty ``thread`` is rejected with ``ValueError`` when
    ``author`` is empty, when it is only whitespace, or when it contains
    ``:`` (the key separator). Pinned by
    ``tests/test_session_thread_partition.py::TestT14RejectedThreadInputs``.
    """
    if not thread:
        return
    if not author:
        raise ValueError("thread requires a non-empty author")
    if not thread.strip():
        raise ValueError("thread must not be whitespace only")
    if ":" in thread:
        raise ValueError("thread must not contain ':'")


@dataclass
class CurrentProject:
    """Current project information stored in memory."""
    project_id: str
    switched_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CurrentProject":
        """Create from dictionary."""
        return cls(
            project_id=data.get("project_id", ""),
            switched_at=data.get("switched_at", ""),
        )


# The one source of the self-declared runtime forms a SessionState may carry
# (ADR-2026-05-29-12). The MCP inputSchema enums of the four session tools are
# built from it (server.py, ``[*EMBODIMENT_VALUES, None]``), and mindwire's own
# EMBODIMENT_VALUES must stay a subset of it. ``duet_app`` was added for
# spirrow-prismind T-prismind-embodiment-duet-app (R-1 of
# spirrow-mindwire T-noether-duet-background-identity, msg-11815 D-3).
EMBODIMENT_VALUES = ("web_ai_chat", "terminal_coding_agent", "duet_app", "unknown")


class EmbodimentValueError(ValueError):
    """A session call declared an ``embodiment`` outside ``EMBODIMENT_VALUES``.

    Raised by ``validate_embodiment``. ``SessionTools`` lets it propagate to a
    direct caller; the server dispatch turns it into ``success: False`` with
    ``error``. Pinned by
    ``tests/test_session_embodiment_values.py::TestUnknownValuesRefused``.
    """


def validate_embodiment(value: Any) -> None:
    """Reject a declared ``embodiment`` that is not one of ``EMBODIMENT_VALUES``.

    ``None`` (not declared) is accepted. Any other value not in
    ``EMBODIMENT_VALUES`` -- the empty string and case variants such as
    ``"Duet_App"`` included -- raises ``EmbodimentValueError``. Pinned by
    ``tests/test_session_embodiment_values.py::TestValidateEmbodiment``.

    Compatibility: through an MCP SDK that validates the inputSchema nothing
    changes, since these values never passed the schema enum. On a direct
    call, or through an SDK that does not validate the schema, values such as
    ``""`` or ``"Duet_App"`` that used to be stored are now refused. That is
    intended: the public schema's constraint is now also held at run time.
    Records already stored are not checked on read (``SessionState.from_dict``
    does not call this), so they stay readable.
    """
    if value is None:
        return
    if not isinstance(value, str) or value not in EMBODIMENT_VALUES:
        raise EmbodimentValueError(
            f"embodiment must be one of {list(EMBODIMENT_VALUES)} or null; "
            f"got {value!r}"
        )
INDEPENDENCE_CLASS_VALUES = ("main-chain", "independent", "human", "machine")

# Identity_names of human actors. Before G1 (spirrow-prismind
# T-adr12-g1-identity-embodiment-removal) this drove the human-only omit of
# ``embodiment`` from identity responses (ADR-2026-05-29-12 §3 "case 3").
# The identity record no longer has that field, so the key is absent for
# every identity; the constant stays exported for existing importers.
HUMAN_IDENTITY_NAMES = ("human",)


@dataclass
class Identity:
    """Stable, cross-project identity record for an actor (e.g. an AI role).

    Identity is a separate key space from SessionState so that the actor's
    static attributes (allowed_roles / independence_class /
    persona_description) travel with the actor rather than per-context, and
    the same identity can hold contexts under multiple projects without
    duplicating these declarations on each save.

    Shape locked by msg-002 §1.1 / msg-005 D-5 (α) on
    T-magickit-identity-extension, and revised by ADR-2026-05-29-12 on
    T-embodiment-self-declared (mindwire). The remaining schema fields
    realize ADR-2026-05-27-09 D-3's persona-continuity gate at the
    API level:

    - ``allowed_roles`` -- which roles this actor may assume; enforced by
      Magickit on chatroom posts (P2 / P3). An empty list (``[]``) is a
      legal explicit declaration meaning "this actor may assume no roles"
      -- distinct from "preserve existing" (see ``keep_allowed_roles`` on
      ``upsert_identity``). It is an unusual but legal state; with role
      checks live, the actor will be rejected by every role-bearing post.
    - ``independence_class`` -- main-chain / independent / human / machine.
      Required on every upsert ("書き忘れ不能" guarantee from msg-001 §C-4).
      ``human`` and ``machine`` are non-scale kinds (the actor is outside the
      main-chain/independent scale entirely) -- ``human`` for humans, ``machine``
      for harness code that carries someone else's utterance without producing
      its own judgment (spirrow-mindwire T-role-null-must-become-impossible
      msg-1706 §2). Semantic enforcement of "machine ⟹ allowed_roles==[]"
      lives at the client (mindwire) because Prismind does not own the role
      vocabulary (ADR-2026-05-29-10).
    - ``persona_description`` -- optional human-readable persona note.
    ``embodiment`` was **removed** from the identity record in G1 of
    ADR-2026-05-29-12 step (iii) (spirrow-prismind
    T-adr12-g1-identity-embodiment-removal). The runtime form is
    self-declared per operation (``SessionState.embodiment`` and the
    Magickit chatroom APIs), never stored on the identity. Persisted
    records written before G1 may still carry an ``embodiment`` key;
    ``from_dict`` skips it (see there). Stored data is not rewritten: a
    stale ``"embodiment": null`` disappears on the record's next save
    (``tests/test_session_tools.py::TestIdentityEmbodimentRemoved::test_next_save_drops_stale_null_embodiment_key``).

    The persisted key is ``prismind:identity:{user}:{identity_name}``.
    ``identity_name`` is the same string that ``SessionState.author`` uses,
    which lets ``list_context_authors`` join identity onto each author entry.
    """

    identity_name: str
    user: str
    allowed_roles: list[str] = field(default_factory=list)
    independence_class: str = ""
    persona_description: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Identity":
        """Create from dictionary. Unknown keys are ignored.

        The legacy ``embodiment`` key (removed in G1) is skipped. If its
        value is anything other than ``None`` a warning names the
        identity and the value's type -- never the value itself -- because
        that value is dropped from the in-memory record and would vanish
        from storage on the record's next upsert. Pinned by
        ``tests/test_session_tools.py::TestIdentityEmbodimentRemoved::test_from_dict_warns_on_non_null_legacy_embodiment``
        and ``...::test_from_dict_skips_null_legacy_embodiment_silently``.
        """
        if "embodiment" in data and data["embodiment"] is not None:
            logger.warning(
                "identity %r: skipping removed field 'embodiment' with a "
                "non-null value of type %s (ADR-2026-05-29-12 G1); the value "
                "is not loaded",
                data.get("identity_name", ""),
                type(data["embodiment"]).__name__,
            )
        roles = data.get("allowed_roles") or []
        if isinstance(roles, str):
            roles = [r.strip() for r in roles.split(",") if r.strip()]
        return cls(
            identity_name=data.get("identity_name", ""),
            user=data.get("user", ""),
            allowed_roles=list(roles),
            independence_class=data.get("independence_class", ""),
            persona_description=data.get("persona_description", ""),
            created_at=data.get("created_at", ""),
            updated_at=data.get("updated_at", ""),
        )


def _identity_to_response_dict(identity: "Identity") -> dict[str, Any]:
    """Serialize an Identity record for outbound API responses.

    Since G1 the record has no ``embodiment`` field, so the payload carries
    no ``embodiment`` key for any identity, human or AI (the former
    human-only omit of ADR-2026-05-29-12 §3 "case 3" is now structural).
    Kept as the single response boundary for identity payloads.
    """
    return identity.to_dict()


# ===================
# Errors
# ===================


class MemoryBackendError(RuntimeError):
    """A memory operation did not complete.

    Every backend raises it for a read or write it could not carry out, and
    ``MemoryClient`` raises it when its backend is unavailable. There is no
    fallback store: ``MemoryClient`` lets the error propagate, and the server
    dispatch turns it into ``success: False``
    (``tests/test_memory_backends.py::TestToolDispatchSurfacesFailure``).
    """


class MemoryStoreError(MemoryBackendError):
    """The file store is missing, unreadable, or not the expected structure."""


class IdentityListingError(MemoryBackendError):
    """The identity listing found a record it cannot report as a name.

    Raised by :meth:`MemoryClient.list_identities_strict` for a listed key
    that reads as absent, or a record that is not an object or whose
    ``identity_name`` is missing, ``null``, not a string or blank. The
    message never carries the record's content or its key.
    """


class MemoryWriteIndeterminateError(MemoryBackendError):
    """A file-store write replaced the file but could not sync its directory.

    The new content may already be visible to readers, and it may or may not
    survive a power loss. Nothing retries it automatically; a caller should
    read the key back before repeating an append-style update.
    """


# ===================
# Backend Interface
# ===================


class MemoryBackend(ABC):
    """Abstract base class for memory storage backends.

    Contract: ``get`` returns ``None`` only for a key the backend can tell is
    absent; every other failure raises :class:`MemoryBackendError`. ``set`` /
    ``delete`` / ``list_keys`` raise instead of answering an empty or
    successful-looking result.
    """

    @property
    @abstractmethod
    def is_available(self) -> bool:
        """Check if the backend is available."""
        ...

    def ensure_available(self) -> None:
        """Raise :class:`MemoryBackendError` if the backend cannot be used."""
        if not self.is_available:
            raise MemoryBackendError(
                f"memory backend ({self.kind}) at {self.location} is not available"
            )

    @property
    @abstractmethod
    def kind(self) -> str:
        """Storage kind: ``file`` / ``rest`` / ``mcp``."""
        ...

    @property
    @abstractmethod
    def location(self) -> str:
        """Where the data lives (file path or server URL)."""
        ...

    @abstractmethod
    def get(self, key: str) -> Optional[MemoryEntry]:
        """Get a value by key."""
        ...

    @abstractmethod
    def set(self, key: str, value: Any) -> MemoryOperationResult:
        """Set a value."""
        ...

    @abstractmethod
    def delete(self, key: str) -> MemoryOperationResult:
        """Delete a key."""
        ...

    @abstractmethod
    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        """List keys with optional prefix filter."""
        ...

    @abstractmethod
    def close(self) -> None:
        """Clean up resources."""
        ...


# ===================
# File Backend
# ===================


def _has_surrogate(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _strings_ok(node: Any) -> bool:
    """False if any key or string in ``node`` holds a lone surrogate."""
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _has_surrogate(item):
                return False
        elif isinstance(item, dict):
            for k, v in item.items():
                if _has_surrogate(k):
                    return False
                stack.append(v)
        elif isinstance(item, list):
            stack.extend(item)
    return True


def validate_store_data(data: Any) -> dict[str, dict[str, Any]]:
    """Check that ``data`` is the file store's structure and return it.

    The structure is one JSON object mapping each key to an object that
    carries ``value`` (and optionally ``created_at`` / ``updated_at``) -- the
    format of the former fallback cache, so an existing cache file is a valid
    store as is. Anything else (``null``, a list, an entry that is not an
    object or lacks ``value``) raises :class:`MemoryStoreError`, and so does
    a key or string holding a lone surrogate (``"\\ud800"``), which JSON
    accepts but UTF-8 cannot write back. The message never quotes a key or a
    value. Pinned by ``tests/test_memory_backends.py::TestFileStoreValidation``.
    """
    if not isinstance(data, dict):
        raise MemoryStoreError(
            f"memory store top level is {type(data).__name__}, not a JSON object"
        )
    bad = sum(
        1 for entry in data.values()
        if not isinstance(entry, dict) or "value" not in entry
    )
    if bad:
        raise MemoryStoreError(
            f"memory store has {bad} entr{'y' if bad == 1 else 'ies'} that are "
            "not an object with a 'value' field"
        )
    if not _strings_ok(data):
        raise MemoryStoreError(
            "memory store holds a string with a lone surrogate, which cannot "
            "be written back as UTF-8"
        )
    return data


def load_store_file(path: Path) -> tuple[bytes, dict[str, dict[str, Any]]]:
    """Read one store file; return its bytes and the validated data.

    A symlink, a missing file, a read failure or an invalid structure raises
    :class:`MemoryStoreError`.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise MemoryStoreError(f"memory store file does not exist: {path}") from None
    except OSError as e:
        raise MemoryStoreError(
            f"memory store file unreadable: {path} ({type(e).__name__})"
        ) from None
    if stat.S_ISLNK(st.st_mode):
        raise MemoryStoreError(
            f"memory store path is a symlink: {path}; configure the real file"
        )
    if not stat.S_ISREG(st.st_mode):
        raise MemoryStoreError(f"memory store path is not a regular file: {path}")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise MemoryStoreError(f"memory store file does not exist: {path}") from None
    except OSError as e:
        raise MemoryStoreError(
            f"memory store file unreadable: {path} ({type(e).__name__})"
        ) from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise MemoryStoreError(
            f"memory store file is not JSON this reader can load: {path} "
            f"({type(e).__name__})"
        ) from None
    return raw, validate_store_data(data)


def check_owner_only(path: Path, st: os.stat_result) -> None:
    """Refuse a store with any permission bit outside owner read/write (0600).

    Group and other bits, owner execute, and setuid / setgid / sticky are all
    refused. The replacement file is created owner-only and then given the
    store's mode; with an owner-only mode the ACL mask stays empty, so a
    default ACL the directory passes to the new file grants nobody else
    access. A mode with group or other bits could widen that mask and expose
    the store; special bits are refused so the copied mode is exactly the one
    the store had. Checked on POSIX only, where file mode can run at all.
    Pinned by
    ``tests/test_memory_backends.py::TestFileStorePosix::test_mode_outside_0600_is_refused``.
    """
    if os.name == "posix" and stat.S_IMODE(st.st_mode) & ~0o600:
        raise MemoryStoreError(
            f"memory store file must be owner-only (mode 0600 or stricter), "
            f"got {oct(stat.S_IMODE(st.st_mode))}: {path}"
        )


def read_store_file(path: Path) -> dict[str, dict[str, Any]]:
    """Read and validate one store file; raise :class:`MemoryStoreError`."""
    return load_store_file(path)[1]


def open_store_file(path: Path) -> dict[str, dict[str, Any]]:
    """Validate the store and its permissions; return its data.

    The one open-time check shared by ``FileMemoryBackend.__init__`` and
    :func:`check_file_store`: :func:`load_store_file`, then a fresh ``stat``
    for :func:`check_owner_only`. Any failure, including the store vanishing
    or ``stat`` failing between the two, raises :class:`MemoryStoreError`.
    Pinned by
    ``tests/test_memory_backends.py::test_open_translates_metadata_failure_after_validation``.
    """
    _, data = load_store_file(path)
    try:
        st = os.stat(path)
    except FileNotFoundError:
        raise MemoryStoreError(f"memory store file does not exist: {path}") from None
    except OSError as e:
        raise MemoryStoreError(
            f"memory store file unreadable: {path} ({type(e).__name__})"
        ) from None
    check_owner_only(path, st)
    return data


def check_file_store(path: str) -> tuple[Optional[str], int]:
    """Whether the file store at ``path`` can be used now.

    Returns ``(problem, key_count)``: ``problem`` is ``None`` when usable,
    otherwise why not (``key_count`` is then 0). The one check behind both
    ``FileMemoryBackend.is_available`` and the setup diagnostics
    (``SetupTools._check_memory_file``): an absolute path, a platform with
    ``fcntl``, an owner-only regular file :func:`load_store_file` accepts.
    Pinned by ``tests/test_memory_backends.py::TestFileAvailabilityIsLive``.
    """
    if not path or not Path(path).is_absolute():
        return f"memory_file_path must be an absolute path, got {path!r}", 0
    try:
        import fcntl  # noqa: F401
    except ImportError:
        return (
            "memory_server_type 'file' needs POSIX file locking (fcntl), "
            "which this platform does not have"
        ), 0
    try:
        data = open_store_file(Path(path))
    except MemoryStoreError as e:
        return str(e), 0
    return None, len(data)


def file_store_problem(path: str) -> Optional[str]:
    """Why the file store at ``path`` cannot be used now, or ``None``."""
    return check_file_store(path)[0]


class FileMemoryBackend(MemoryBackend):
    """The JSON file store, selected by ``memory_server_type = "file"``.

    The file must already exist as an owner-only (0600 or stricter) regular
    file, not a symlink; this backend never creates it. Its absence, a read failure, or a structure
    :func:`validate_store_data` refuses raises :class:`MemoryStoreError` when
    the backend is opened and on every later read and write
    (``tests/test_memory_backends.py::TestFileStoreValidation``). If the file
    disappears between a write's re-read and its replace, the write raises
    and does not recreate it
    (``tests/test_memory_backends.py::TestFileStorePosix::test_store_moved_during_write_is_not_recreated``).
    That narrows, but cannot close, the window before the final rename: an
    operator who moves or replaces the store must stop every process that
    has it open first.

    Reads take no lock and read the file every time; nothing is kept in
    memory. A reader sees the old or the new complete JSON object, because
    the file is only ever swapped with ``os.replace``. That is a visibility
    guarantee, not a durability one: after a
    :class:`MemoryWriteIndeterminateError` the new value may already be
    visible (``tests/test_memory_backends.py::TestFileStorePosix::test_dir_sync_failure_is_indeterminate_and_visible``).

    Writes go through :meth:`_locked_update`: an exclusive ``flock`` on
    ``<path>.lock`` -- a separate file that is never replaced, so every
    process locks the same inode -- is held from re-reading the store until
    the directory is synced. Concurrent writers in different processes keep
    each other's updates
    (``tests/test_memory_backends.py::TestFileStorePosix::test_concurrent_processes_keep_every_update``).
    A failure to open or take the lock raises :class:`MemoryBackendError`
    (``...::test_lock_failure_is_a_backend_error``).

    A write answers success only after the temporary file in the same
    directory has been given the store's owner, group and permission bits,
    written and fsynced, ``os.replace`` has put it in place and the
    directory is fsynced. If the owner or group cannot be kept, the write
    fails and the store is unchanged
    (``...::test_owner_change_failure_leaves_store_unchanged``). A failure
    before the replace raises :class:`MemoryBackendError` with the store
    unchanged; a failed directory sync after it raises
    :class:`MemoryWriteIndeterminateError`.

    POSIX only: ``fcntl`` is imported here, not at module import, so the rest
    and mcp backends load on any platform. Where ``fcntl`` is missing (Windows)
    opening this backend raises :class:`MemoryBackendError`
    (``tests/test_memory_backends.py::TestFileModeNeedsPosix``).
    """

    def __init__(self, path: str):
        if not path or not Path(path).is_absolute():
            raise MemoryStoreError(
                f"memory_file_path must be an absolute path, got {path!r}"
            )
        try:
            import fcntl
        except ImportError:
            raise MemoryBackendError(
                "memory_server_type 'file' needs POSIX file locking (fcntl), "
                "which this platform does not have"
            ) from None
        self._fcntl = fcntl
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self._thread_lock = threading.Lock()
        open_store_file(self.path)

    @property
    def is_available(self) -> bool:
        """Whether the store can be used now (re-checked on every call)."""
        return file_store_problem(str(self.path)) is None

    def ensure_available(self) -> None:
        """Each operation validates the file itself and raises the specific
        :class:`MemoryStoreError`, so nothing is checked up front."""

    @property
    def kind(self) -> str:
        return "file"

    @property
    def location(self) -> str:
        return str(self.path)

    def close(self) -> None:
        """Nothing to flush: every write is already on disk."""

    def _read(self) -> dict[str, dict[str, Any]]:
        return read_store_file(self.path)

    def snapshot(self) -> tuple[bytes, dict[str, dict[str, Any]]]:
        """The store's bytes and validated data from one read."""
        return load_store_file(self.path)

    @contextmanager
    def _exclusive(self):
        with self._thread_lock:
            try:
                fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            except OSError as e:
                raise MemoryBackendError(
                    f"cannot open memory store lock file {self.lock_path} "
                    f"({type(e).__name__})"
                ) from None
            try:
                try:
                    self._fcntl.flock(fd, self._fcntl.LOCK_EX)
                except OSError as e:
                    raise MemoryBackendError(
                        f"cannot lock memory store lock file {self.lock_path} "
                        f"({type(e).__name__}: {e.strerror or e})"
                    ) from None
                yield
            finally:
                os.close(fd)

    def _locked_update(self, fn: Callable[[dict[str, dict[str, Any]]], T]) -> T:
        """Re-read the store, apply ``fn`` to it and write it, under the lock.

        The primitive every write uses; a check-then-create that must be
        atomic belongs inside one ``fn``.
        """
        with self._exclusive():
            data = self._read()
            result = fn(data)
            self._write(data)
            return result

    @staticmethod
    def _fsync_dir(directory: Path) -> None:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _write(self, data: dict[str, dict[str, Any]]) -> None:
        directory = self.path.parent
        tmp: Optional[str] = None
        replaced = False
        try:
            payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
            try:
                st = os.lstat(self.path)
            except FileNotFoundError:
                raise MemoryStoreError(
                    f"memory store file disappeared during the write: {self.path}; "
                    "not recreated"
                ) from None
            if not stat.S_ISREG(st.st_mode):
                raise MemoryStoreError(
                    f"memory store path is no longer a regular file: {self.path}"
                )
            check_owner_only(self.path, st)
            fd, tmp = tempfile.mkstemp(
                dir=directory, prefix=f".{self.path.name}.", suffix=".tmp"
            )
            with os.fdopen(fd, "wb") as f:
                os.fchown(f.fileno(), st.st_uid, st.st_gid)
                os.fchmod(f.fileno(), stat.S_IMODE(st.st_mode))
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            replaced = True
        except MemoryStoreError:
            raise
        except (OSError, TypeError, ValueError, RecursionError) as e:
            raise MemoryBackendError(
                f"memory store write failed before the file was replaced; the "
                f"store is unchanged ({type(e).__name__}: {e})"
            ) from e
        finally:
            if tmp is not None and not replaced:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        try:
            self._fsync_dir(directory)
        except OSError as e:
            raise MemoryWriteIndeterminateError(
                f"memory store file was replaced but its directory could not "
                f"be synced ({type(e).__name__}); the new value may already be "
                "visible and may not survive a power loss. Not retried: read "
                "the key back before repeating the update."
            ) from e

    def get(self, key: str) -> Optional[MemoryEntry]:
        entry = self._read().get(key)
        if entry is None:
            return None
        return MemoryEntry(
            key=key,
            value=entry["value"],
            created_at=entry.get("created_at", ""),
            updated_at=entry.get("updated_at", ""),
        )

    def set(self, key: str, value: Any) -> MemoryOperationResult:
        now = datetime.now().isoformat()

        def apply(data: dict[str, dict[str, Any]]) -> None:
            existing = data.get(key) or {}
            data[key] = {
                "value": value,
                "created_at": existing.get("created_at", now),
                "updated_at": now,
            }

        self._locked_update(apply)
        return MemoryOperationResult(success=True, key=key, message="Value set (file)")

    def delete(self, key: str) -> MemoryOperationResult:
        def apply(data: dict[str, dict[str, Any]]) -> None:
            data.pop(key, None)

        self._locked_update(apply)
        return MemoryOperationResult(success=True, key=key, message="Key deleted (file)")

    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        return sorted(
            k for k in self._read() if prefix is None or k.startswith(prefix)
        )


# ===================
# REST Backend
# ===================


class RestMemoryBackend(MemoryBackend):
    """REST API-based memory backend using httpx.

    Fail-closed: ``/health`` must answer 2xx for the backend to count as
    available; every non-2xx answer -- 404 on ``GET /memory/{key}`` included,
    since no response the API contract marks as "key absent" has been
    confirmed -- and every transport error or non-JSON body raises
    :class:`MemoryBackendError` (``tests/test_memory_backends.py::TestRestFailClosed``).
    """

    def __init__(
        self,
        base_url: str = "http://localhost:8080",
        timeout: float = 10.0,
        connect_timeout: float = 3.0,
    ):
        """Initialize the REST memory backend.

        Args:
            base_url: Memory server URL
            timeout: Request timeout in seconds
            connect_timeout: Connection check timeout in seconds
        """
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._client = httpx.Client(timeout=timeout)
        self._available = self._check_connection(connect_timeout)

    def _check_connection(self, timeout: float) -> bool:
        """Count the server as available only if ``/health`` answers 2xx."""
        try:
            response = httpx.get(
                f"{self.base_url}/health",
                timeout=timeout,
            )
        except Exception as e:
            logger.error(
                f"REST Memory server not reachable at {self.base_url}: "
                f"{type(e).__name__}"
            )
            return False
        if not 200 <= response.status_code < 300:
            logger.error(
                f"REST Memory server at {self.base_url} answered /health with "
                f"HTTP {response.status_code}; treating it as unavailable"
            )
            return False
        logger.info(f"REST Memory server connected: {self.base_url}")
        return True

    @property
    def is_available(self) -> bool:
        """Check if the Memory server is available."""
        return self._available

    @property
    def kind(self) -> str:
        return "rest"

    @property
    def location(self) -> str:
        return self.base_url

    def close(self):
        """Close the HTTP client."""
        self._client.close()

    def _make_request(
        self,
        method: str,
        endpoint: str,
        json_data: Optional[dict] = None,
        params: Optional[dict] = None,
    ) -> Any:
        """Make an HTTP request with retry; return the parsed JSON body.

        Raises on any non-2xx status, transport error or non-JSON body. An
        empty 2xx body is returned as ``{}``: ``set`` / ``delete`` accept it
        as an acknowledgement, ``get`` / ``list_keys`` reject it because it
        carries no ``value`` / ``keys``.
        """
        if not self._available:
            raise MemoryBackendError(
                f"REST memory server at {self.base_url} is not available"
            )
        url = f"{self.base_url}{endpoint}"

        @with_retry(
            max_retries=3,
            base_delay=0.5,
            max_delay=10.0,
            retryable_exceptions=RETRYABLE_EXCEPTIONS,
        )
        def do_request() -> httpx.Response:
            return self._client.request(
                method=method,
                url=url,
                json=json_data,
                params=params,
            )

        try:
            response = do_request()
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            raise MemoryBackendError(
                f"REST memory {method} {endpoint} failed: {type(e).__name__}"
            ) from e

        if not 200 <= response.status_code < 300:
            raise MemoryBackendError(
                f"REST memory {method} {endpoint} answered HTTP {response.status_code}"
            )

        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as e:
            raise MemoryBackendError(
                f"REST memory {method} {endpoint} answered a non-JSON body"
            ) from e

    def get(self, key: str) -> Optional[MemoryEntry]:
        """Get a value by key (a 404 raises; see the class docstring)."""
        result = self._make_request("GET", f"/memory/{key}")
        if not isinstance(result, dict) or "value" not in result:
            raise MemoryBackendError(
                f"REST memory GET answered an unexpected shape for a key"
            )
        return MemoryEntry(
            key=key,
            value=result.get("value"),
            created_at=result.get("created_at", ""),
            updated_at=result.get("updated_at", ""),
        )

    @staticmethod
    def _check_write_ack(body: Any, what: str) -> None:
        """Refuse a 2xx write answer that says it failed.

        The positive acknowledgement schema of the REST API is unconfirmed,
        so an empty body or an object without ``success`` / ``error`` is
        accepted; a non-object body, ``"success"`` other than ``true``, or an
        ``"error"`` field with any value (``""`` / ``null`` / ``{}`` included)
        raises
        (``tests/test_memory_backends.py::TestRestFailClosed::test_negative_write_ack_is_an_error``).
        """
        if not isinstance(body, dict):
            raise MemoryBackendError(f"REST memory {what} answered a non-object body")
        if ("success" in body and body["success"] is not True) or "error" in body:
            raise MemoryBackendError(f"REST memory {what} answered a failure")

    def set(self, key: str, value: Any) -> MemoryOperationResult:
        """Set a value."""
        body = self._make_request("POST", f"/memory/{key}", json_data={"value": value})
        self._check_write_ack(body, "set")
        return MemoryOperationResult(
            success=True, key=key, message="Value set (rest)"
        )

    def delete(self, key: str) -> MemoryOperationResult:
        """Delete a key."""
        body = self._make_request("DELETE", f"/memory/{key}")
        self._check_write_ack(body, "delete")
        return MemoryOperationResult(
            success=True, key=key, message="Key deleted (rest)"
        )

    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        """List all keys, optionally filtered by prefix."""
        params = {"prefix": prefix} if prefix else {}
        result = self._make_request("GET", "/memory", params=params)
        keys = result.get("keys") if isinstance(result, dict) else None
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise MemoryBackendError("REST memory listing has no 'keys' list")
        return keys


# ===================
# MCP/SSE Backend
# ===================


class McpMemoryBackend(MemoryBackend):
    """MCP-based memory backend using SSE transport.

    Fail-closed: a connection failure, a tool result with ``isError``, an
    answer that is not the expected JSON, or a server without a matching tool
    raises :class:`MemoryBackendError`. Only an explicit ``"found": false``
    from the get tool means "key absent"; ``"found": true`` must come with a
    ``value`` field. The supported write acknowledgement is a JSON object
    with ``"success": true``; anything else from set / delete raises
    (``tests/test_memory_backends.py::TestMcpFailClosed``).
    """

    def __init__(
        self,
        base_url: str = "http://localhost:8201",
        connect_timeout: float = 5.0,
    ):
        """Initialize the MCP memory backend.

        Args:
            base_url: Memory server URL (will append /sse if needed)
            connect_timeout: Connection timeout in seconds
        """
        # Ensure URL points to /sse endpoint
        self.base_url = base_url.rstrip("/")
        if not self.base_url.endswith("/sse"):
            self.sse_url = f"{self.base_url}/sse"
        else:
            self.sse_url = self.base_url

        self._session = None
        self._read_stream = None
        self._write_stream = None
        self._streams_context = None
        self._session_context = None
        self._available = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._tools: dict[str, str] = {}  # tool_name -> description

        # Initialize connection
        self._initialize_sync(connect_timeout)

    def _initialize_sync(self, timeout: float):
        """Initialize MCP connection synchronously."""
        try:
            # Create event loop for MCP operations
            try:
                self._loop = asyncio.get_event_loop()
                if self._loop.is_closed():
                    self._loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(self._loop)
            except RuntimeError:
                self._loop = asyncio.new_event_loop()
                asyncio.set_event_loop(self._loop)

            # Run async initialization with timeout
            self._loop.run_until_complete(
                asyncio.wait_for(self._connect_async(), timeout=timeout)
            )
            self._available = True
        except asyncio.TimeoutError:
            logger.error(f"MCP Memory server connection timeout at {self.sse_url}")
            self._available = False
        except Exception as e:
            logger.error(
                f"MCP Memory server not available at {self.sse_url}: "
                f"{type(e).__name__}"
            )
            self._available = False

    async def _connect_async(self):
        """Establish MCP connection asynchronously."""
        from mcp import ClientSession
        from mcp.client.sse import sse_client

        # Connect via SSE
        self._streams_context = sse_client(url=self.sse_url)
        streams = await self._streams_context.__aenter__()
        self._read_stream, self._write_stream = streams

        # Create session
        self._session_context = ClientSession(self._read_stream, self._write_stream)
        self._session = await self._session_context.__aenter__()

        # Initialize and discover tools
        await self._session.initialize()

        # Get available tools
        tools_result = await self._session.list_tools()
        for tool in tools_result.tools:
            self._tools[tool.name] = tool.description or ""

        logger.info(
            f"MCP Memory server connected: {self.sse_url} "
            f"(tools: {list(self._tools.keys())})"
        )

    @property
    def is_available(self) -> bool:
        """Check if the MCP server is available."""
        return self._available

    @property
    def kind(self) -> str:
        return "mcp"

    @property
    def location(self) -> str:
        return self.sse_url

    def close(self):
        """Clean up MCP connection."""
        if self._loop and not self._loop.is_closed():
            try:
                if self._session_context:
                    self._loop.run_until_complete(
                        self._session_context.__aexit__(None, None, None)
                    )
                if self._streams_context:
                    self._loop.run_until_complete(
                        self._streams_context.__aexit__(None, None, None)
                    )
            except Exception as e:
                logger.warning(f"Error closing MCP connection: {e}")

    def _find_tool(self, candidates: tuple[str, ...], op: str) -> str:
        for name in candidates:
            if name in self._tools:
                return name
        raise MemoryBackendError(f"MCP memory server has no '{op}' tool")

    def _call_tool(self, tool_name: str, arguments: dict) -> str:
        """Call an MCP tool and return its text; raise on any failure."""
        if not self._available or not self._session:
            raise MemoryBackendError(
                f"MCP memory server at {self.sse_url} is not available"
            )
        if self._loop is None or self._loop.is_closed():
            raise MemoryBackendError("MCP memory connection is closed")
        try:
            result = self._loop.run_until_complete(
                self._session.call_tool(tool_name, arguments)
            )
        except Exception as e:
            raise MemoryBackendError(
                f"MCP tool call '{tool_name}' failed: {type(e).__name__}"
            ) from e
        if result is None:
            raise MemoryBackendError(f"MCP tool '{tool_name}' returned nothing")
        if getattr(result, "isError", False):
            raise MemoryBackendError(f"MCP tool '{tool_name}' reported an error")
        content = getattr(result, "content", None)
        text = getattr(content[0], "text", None) if content else None
        if not isinstance(text, str):
            raise MemoryBackendError(f"MCP tool '{tool_name}' returned no text")
        return text

    def _call_tool_json(self, tool_name: str, arguments: dict) -> dict:
        text = self._call_tool(tool_name, arguments)
        try:
            data = json.loads(text)
        except ValueError as e:
            raise MemoryBackendError(
                f"MCP tool '{tool_name}' returned non-JSON text"
            ) from e
        if not isinstance(data, dict):
            raise MemoryBackendError(
                f"MCP tool '{tool_name}' returned {type(data).__name__}, not an object"
            )
        return data

    def _check_write_ack(self, tool_name: str, arguments: dict) -> None:
        """Call a write tool; anything but ``{"success": true}`` raises."""
        data = self._call_tool_json(tool_name, arguments)
        if data.get("success") is not True:
            raise MemoryBackendError(
                f"MCP tool '{tool_name}' did not acknowledge the write"
            )

    def get(self, key: str) -> Optional[MemoryEntry]:
        """Get a value; ``None`` only for an explicit ``"found": false``."""
        tool_name = self._find_tool(("memory_get", "get", "read"), "get")
        data = self._call_tool_json(tool_name, {"key": key})
        found = data.get("found")
        if found is False:
            return None
        if found is not True:
            raise MemoryBackendError(
                f"MCP tool '{tool_name}' answer has no boolean 'found'"
            )
        if "value" not in data:
            raise MemoryBackendError(
                f"MCP tool '{tool_name}' answer has found=true but no 'value'"
            )
        return MemoryEntry(
            key=key,
            value=data.get("value"),
            created_at=data.get("created_at", ""),
            updated_at=data.get("updated_at", ""),
        )

    def set(self, key: str, value: Any) -> MemoryOperationResult:
        """Set a value via MCP tool call."""
        tool_name = self._find_tool(("memory_set", "set", "write", "store"), "set")
        if not isinstance(value, str):
            value = json.dumps(value)
        self._check_write_ack(tool_name, {"key": key, "value": value})
        return MemoryOperationResult(
            success=True, key=key, message=f"Value set via MCP ({tool_name})"
        )

    def delete(self, key: str) -> MemoryOperationResult:
        """Delete a key via MCP tool call."""
        tool_name = self._find_tool(("memory_delete", "delete", "remove"), "delete")
        self._check_write_ack(tool_name, {"key": key})
        return MemoryOperationResult(
            success=True, key=key, message=f"Key deleted via MCP ({tool_name})"
        )

    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        """List keys via MCP tool call."""
        tool_name = self._find_tool(
            ("memory_list", "list", "list_keys", "keys"), "list"
        )
        data = self._call_tool_json(tool_name, {"prefix": prefix} if prefix else {})
        keys = data.get("keys")
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise MemoryBackendError(f"MCP tool '{tool_name}' answer has no 'keys' list")
        return keys


# ===================
# Unified Client
# ===================


class IdentityListUnreadable(Exception):
    """The identity set could not be read reliably before an identity write.

    Raised by :meth:`MemoryClient.write_identity_checked` on both paths, so
    the caller can tell a listing failure from a write failure. On the
    best-effort (non-postgres) path ``cause`` is the exception the listing
    raised. On the serialized postgres path it is raised inside the
    transaction (which then rolls back) with ``cause`` an
    :class:`IdentityListingError` naming the validation that failed: a
    listed or existing record that is not JSON, not an object, names another
    owner, has no usable ``identity_name``, or is stored under a key that
    does not match it. Nothing was written.
    """

    def __init__(self, cause: Exception):
        super().__init__(str(cause))
        self.cause = cause


class MemoryClient:
    """Client for memory operations over one backend.

    ``protocol`` picks the one place data lives: ``file`` (the JSON file at
    ``file_path``), ``rest`` or ``mcp``. There is no fallback: rest and mcp
    never read or write a local file, and a failed operation raises
    :class:`MemoryBackendError` instead of answering from another store
    (``tests/test_memory_backends.py::TestNoImplicitFileFallback``).
    """

    def __init__(
        self,
        base_url: str = "http://localhost:8080",
        timeout: float = 10.0,
        connect_timeout: float = 3.0,
        protocol: Literal["rest", "mcp", "file", "postgres"] = "rest",
        file_path: Optional[str] = None,
        pg_settings: Optional[Any] = None,
    ):
        """Initialize the memory client.

        Args:
            base_url: Memory server URL (rest / mcp)
            timeout: Request timeout in seconds (rest)
            connect_timeout: Connection check timeout in seconds
            protocol: ``"file"``, ``"rest"`` or ``"mcp"``
            file_path: Absolute path of the store file (file)
            pg_settings: ``PgSettings`` (postgres)
        """
        self._protocol = protocol

        if protocol == "file":
            self._backend: MemoryBackend = FileMemoryBackend(file_path or "")
        elif protocol == "postgres":
            from .postgres_backend import PgSettings, PostgresMemoryBackend

            self._backend = PostgresMemoryBackend(
                pg_settings or PgSettings(), connect_timeout=connect_timeout
            )
        elif protocol == "mcp":
            self._backend = McpMemoryBackend(
                base_url=base_url,
                connect_timeout=connect_timeout,
            )
        elif protocol == "rest":
            self._backend = RestMemoryBackend(
                base_url=base_url,
                timeout=timeout,
                connect_timeout=connect_timeout,
            )
        else:
            raise ValueError(f"unknown memory protocol {protocol!r}")

        if not self._backend.is_available:
            logger.error(
                f"Memory backend ({self._backend.kind}) at "
                f"{self._backend.location} is not available; memory operations "
                "will fail (there is no fallback store)"
            )

    @property
    def is_available(self) -> bool:
        """Whether the configured backend is available."""
        return self._backend.is_available

    @property
    def is_server_available(self) -> bool:
        """Kept for existing callers; same as :attr:`is_available`."""
        return self._backend.is_available

    def storage_status(self) -> dict[str, Any]:
        """The storage actually in use: ``kind``, ``location``, ``available``."""
        return {
            "kind": self._backend.kind,
            "location": self._backend.location,
            "available": self._backend.is_available,
        }

    def close(self):
        """Close the backend. Writes nothing."""
        self._backend.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    # ===================
    # Basic Operations
    # ===================

    def _require_backend(self) -> MemoryBackend:
        self._backend.ensure_available()
        return self._backend

    def get(self, key: str) -> Optional[MemoryEntry]:
        """Get a value by key; raises :class:`MemoryBackendError` on failure."""
        return self._require_backend().get(key)

    def set(self, key: str, value: Any) -> MemoryOperationResult:
        """Set a value; raises :class:`MemoryBackendError` on failure."""
        return self._require_backend().set(key, value)

    def delete(self, key: str) -> MemoryOperationResult:
        """Delete a key; raises :class:`MemoryBackendError` on failure."""
        return self._require_backend().delete(key)

    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        """List keys, optionally filtered by prefix."""
        return sorted(self._require_backend().list_keys(prefix))

    # =======================
    # Session State Operations
    # =======================

    def _session_key(
        self, project: str, user: str, author: str = "", thread: str = ""
    ) -> str:
        """Generate session state key.

        When ``author`` is empty the legacy key format
        (``prismind:session:{project}:{user}``) is used so that sessions saved
        before context-author partitioning remain readable. When ``author`` is
        given it becomes the last key segment, allowing multiple independent
        contexts (one per author/role) under the same project+user.

        When ``thread`` is non-empty the key is
        ``prismind:thread_session:{project}:{user}:{author}:{thread}``; with
        ``thread`` empty it is the same string as before threads existed
        (``tests/test_session_thread_partition.py::TestT4Legacy``). Invalid
        ``(author, thread)`` pairs raise ``ValueError`` (see
        ``validate_session_partition``).
        """
        validate_session_partition(author, thread)
        if thread:
            return f"{THREAD_SESSION_KEY_PREFIX}{project}:{user}:{author}:{thread}"
        if author:
            return f"prismind:session:{project}:{user}:{author}"
        return f"prismind:session:{project}:{user}"

    def get_session_state(
        self,
        project: str,
        user: str,
        author: str = "",
        thread: str = "",
    ) -> Optional[SessionState]:
        """Get session state for one project/user/author/thread key.

        Reads exactly that key: a thread record that does not exist answers
        ``None`` and is not filled from the author-level record
        (``tests/test_session_thread_partition.py::TestT11PartitionMatchesKey``).
        """
        key = self._session_key(project, user, author, thread)
        entry = self.get(key)

        if entry is None or entry.value is None:
            return None

        # Handle both dict and string values
        if isinstance(entry.value, str):
            try:
                value = json.loads(entry.value)
            except json.JSONDecodeError:
                return None
        else:
            value = entry.value

        return SessionState.from_dict(value)

    def save_session_state(
        self,
        state: SessionState,
    ) -> MemoryOperationResult:
        """Save session state under the key its project/user/author/thread name."""
        key = self._session_key(
            state.project, state.user, state.author, state.thread
        )
        state.updated_at = datetime.now().isoformat()

        return self.set(key, state.to_dict())

    def delete_session_state(
        self,
        project: str,
        user: str,
        author: str = "",
        thread: str = "",
    ) -> MemoryOperationResult:
        """Delete the one session key the project/user/author/thread name."""
        key = self._session_key(project, user, author, thread)
        return self.delete(key)

    # =============================
    # Current Project Operations
    # =============================

    def _current_project_key(self, user: str) -> str:
        """Generate current project key."""
        return f"prismind:current_project:{user}"

    def get_current_project(self, user: str) -> Optional[CurrentProject]:
        """Get the current project for a user."""
        key = self._current_project_key(user)
        entry = self.get(key)

        if entry is None or entry.value is None:
            return None

        # Handle both dict and string values
        if isinstance(entry.value, str):
            try:
                value = json.loads(entry.value)
            except json.JSONDecodeError:
                return None
        else:
            value = entry.value

        return CurrentProject.from_dict(value)

    def set_current_project(
        self,
        user: str,
        project_id: str,
    ) -> MemoryOperationResult:
        """Set the current project for a user."""
        key = self._current_project_key(user)
        value = CurrentProject(
            project_id=project_id,
            switched_at=datetime.now().isoformat(),
        )

        return self.set(key, value.to_dict())

    def clear_current_project(self, user: str) -> MemoryOperationResult:
        """Clear the current project for a user."""
        key = self._current_project_key(user)
        return self.delete(key)

    # =======================
    # Utility Methods
    # =======================

    def get_all_sessions_for_project(
        self,
        project: str,
    ) -> list[SessionState]:
        """Get all session states for a project, legacy and thread keys alike."""
        sessions = []
        for prefix in (SESSION_KEY_PREFIX, THREAD_SESSION_KEY_PREFIX):
            for key in self.list_keys(f"{prefix}{project}:"):
                state = self._load_listed_session(key)
                if state is not None:
                    sessions.append(state)

        return sessions

    def _load_listed_session(self, key: str) -> Optional[SessionState]:
        """Read one listed session key; empty or undecodable values are skipped."""
        entry = self.get(key)
        if not (entry and entry.value):
            return None
        return self._load_session_entry_value(entry.value)

    @staticmethod
    def _load_session_entry_value(raw: Any) -> Optional[SessionState]:
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError:
                return None
        return SessionState.from_dict(raw)

    def get_all_sessions_for_user(
        self,
        user: str,
    ) -> list[SessionState]:
        """Get all session states for a user across projects.

        Filters on the stored ``user`` field rather than the key suffix, since
        context-author partitioning makes the key end with the author segment
        instead of the user.
        """
        sessions = []
        for prefix in (SESSION_KEY_PREFIX, THREAD_SESSION_KEY_PREFIX):
            for key in self.list_keys(prefix):
                state = self._load_listed_session(key)
                if state is not None and state.user == user:
                    sessions.append(state)

        return sessions

    # =======================
    # Identity Operations
    # =======================

    def _identity_key(self, user: str, identity_name: str) -> str:
        """Generate identity record key (project-independent)."""
        return f"prismind:identity:{user}:{identity_name}"

    def get_identity(self, user: str, identity_name: str) -> Optional[Identity]:
        """Get a saved identity record by (user, identity_name)."""
        if not user or not identity_name:
            return None
        entry = self.get(self._identity_key(user, identity_name))
        if entry is None or entry.value is None:
            return None
        value = entry.value
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                return None
        return Identity.from_dict(value)

    def save_identity(self, identity: Identity) -> MemoryOperationResult:
        """Persist an identity record. Sets timestamps on the in-memory object."""
        if not identity.user or not identity.identity_name:
            return MemoryOperationResult(
                success=False,
                key="",
                message="identity.user and identity.identity_name are required",
            )

        now = datetime.now().isoformat()
        if not identity.created_at:
            existing = self.get_identity(identity.user, identity.identity_name)
            identity.created_at = existing.created_at if existing and existing.created_at else now
        identity.updated_at = now

        key = self._identity_key(identity.user, identity.identity_name)
        return self.set(key, identity.to_dict())

    @staticmethod
    def _strict_identity(value: Any, owner: str, index: int, total: int) -> Identity:
        def bad(what: str) -> IdentityListUnreadable:
            return IdentityListUnreadable(
                IdentityListingError(f"identity record {index + 1} of {total} {what}")
            )

        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                raise bad("is not JSON") from None
        if not isinstance(value, dict):
            raise bad("is not an object")
        if "user" in value and value["user"] != owner:
            raise bad("names another owner")
        name = value.get("identity_name")
        if not isinstance(name, str) or not name.strip():
            raise bad("has no usable identity_name")
        return Identity.from_dict(value)

    def write_identity_checked(self, owner: str, identity_name: str, decide: Any) -> Any:
        """Judge and write one identity record of ``owner``.

        ``decide(registered_names, existing)`` is a pure function: it gets
        the ``identity_name`` of every record saved under ``owner`` and the
        current record of ``identity_name`` (or ``None``), and returns
        ``(identity_to_write_or_None, outcome)``. It must not touch the
        store. Timestamps are stamped here (``created_at`` kept from the
        existing record whenever it has one, whatever ``decide`` put there).
        A listed or existing record that is not a usable identity raises
        :class:`IdentityListUnreadable` and nothing is written. Returns
        ``outcome``.

        Guarantee by backend kind (T-prismind-identity-create-atomic rev5
        D-3, rev6 D-1):

        - ``postgres``: the listing, the read, ``decide`` and the write run
          in one transaction under a per-owner advisory lock
          (:meth:`PostgresMemoryBackend.write_identity_serialized`), so two
          writers of the same owner are serialised and no new normalised
          collision is created -- once every process writing identities
          does so through this path. Collisions that already exist are not
          repaired; ``decide`` refuses writes to them. A retry of the same
          name adds no collision and no duplicate record; it does not keep
          the record's contents unchanged (the later write wins).
        - ``file`` / ``rest`` / ``mcp``: best-effort -- the listing and the
          write are separate calls and are not atomic.

        Pinned by ``tests/test_identity_serialized_write.py``.
        """
        prefix = f"prismind:identity:{owner}:"
        key = self._identity_key(owner, identity_name)

        def stamp(identity: Identity, existing: Optional[Identity]) -> Identity:
            now = datetime.now().isoformat()
            if existing is not None and existing.created_at:
                identity.created_at = existing.created_at
            elif not identity.created_at:
                identity.created_at = now
            identity.updated_at = now
            return identity

        backend = getattr(self, "_backend", None)
        serial = getattr(backend, "write_identity_serialized", None)
        if serial is not None:
            self._require_backend()
            def raw_decide(records: list, existing_value: Any) -> Any:
                # Fail-closed: a listed record that is not a usable identity
                # refuses the write (nothing is skipped), so an unreadable
                # record cannot drop out of the collision check. Raised
                # inside the transaction, so it rolls back. Pinned by
                # tests/test_identity_serialized_write.py::TestSerializedRejectsUnusableRecords.
                # Each record must also be stored at the key its own
                # owner/identity_name give (PR #84 round 2 Obj-1): a record
                # naming itself "Einstein" at ...:Bohr would otherwise hide
                # "Bohr" from the collision check.
                names = []
                for index, (k, v) in enumerate(records):
                    i = self._strict_identity(v, owner, index, len(records))
                    if k != self._identity_key(owner, i.identity_name):
                        raise IdentityListUnreadable(IdentityListingError(
                            f"identity record {index + 1} of {len(records)} is "
                            "stored under a key that does not match its identity_name"
                        ))
                    names.append(i.identity_name)
                existing = None
                if existing_value is not None:
                    existing = self._strict_identity(existing_value, owner, 0, 1)
                    if existing.identity_name != identity_name:
                        raise IdentityListUnreadable(IdentityListingError(
                            "the existing identity record is stored under a key "
                            "that does not match its identity_name"
                        ))
                identity, outcome = decide(names, existing)
                if identity is None:
                    return None, outcome
                return stamp(identity, existing).to_dict(), outcome

            return serial(owner, prefix, key, raw_decide)

        try:
            names = [
                i.identity_name for i in self.list_identities(owner) if i.identity_name
            ]
        except Exception as e:
            raise IdentityListUnreadable(e) from e
        existing = self.get_identity(owner, identity_name)
        identity, outcome = decide(names, existing)
        if identity is not None:
            stamp(identity, existing)
            result = self.set(key, identity.to_dict())
            if not result.success:
                raise MemoryBackendError(result.message or "identity write failed")
        return outcome

    def delete_identity(self, user: str, identity_name: str) -> MemoryOperationResult:
        """Delete a saved identity record."""
        return self.delete(self._identity_key(user, identity_name))

    def list_identities(self, user: str = "") -> list[Identity]:
        """List saved identities, optionally filtered by user."""
        prefix = f"prismind:identity:{user}:" if user else "prismind:identity:"
        out: list[Identity] = []
        for key in self.list_keys(prefix):
            entry = self.get(key)
            if not (entry and entry.value):
                continue
            value = entry.value
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except json.JSONDecodeError:
                    continue
            out.append(Identity.from_dict(value))
        return out

    def list_identities_strict(self, user: str) -> list[str]:
        """The identity names saved under ``user``, or an exception -- never part of them.

        Used by the ``list_identities`` MCP tool, whose reader (Magickit's
        registry sender, spirrow-magickit/T-chatroom-ops-pass-identity) sends
        the list as the whole registry, so a list missing a name would remove
        that name downstream. Unlike :meth:`list_identities` (kept as it is
        for ``partition_resolver``), nothing is skipped:

        - an empty ``user`` raises ``ValueError`` (the empty prefix would
          list every user's identities);
        - a backend that is unavailable, or a listing or read that fails,
          raises :class:`MemoryBackendError` (``list_keys`` / ``get`` go to
          the one backend; there is no fallback store, see the class
          docstring);
        - a listed key that then reads as absent, or a record whose
          ``identity_name`` is not a non-blank string, raises
          :class:`IdentityListingError`;
        - a listed key outside ``prismind:identity:<user>:`` (checked before
          any read), or a record whose ``user`` field is present and is not
          ``user``, raises :class:`IdentityListingError`.

        Returns the names sorted, each once. What it guarantees is only that
        a failure it can detect is not returned as a result: a backend that
        answers a successful listing with only some of the keys, or a write
        between the listing and the reads, is not detected. The REST listing
        is one ``GET /memory?prefix=`` with no paging on this side.

        Pinned by ``tests/test_list_identities.py::TestListIdentitiesStrict``.
        """
        if not user:
            raise ValueError("list_identities_strict needs a non-empty user")
        names: set[str] = set()
        prefix = f"prismind:identity:{user}:"
        keys = self.list_keys(prefix)
        # A key outside the requested prefix is an inconsistent listing:
        # refused before anything is read (another owner's record must not
        # reach the registry).
        for index, key in enumerate(keys):
            if not isinstance(key, str) or not key.startswith(prefix):
                raise IdentityListingError(
                    f"identity key {index + 1} of {len(keys)} is outside the "
                    "requested owner"
                )
        for index, key in enumerate(keys):
            entry = self.get(key)
            if entry is None:
                raise IdentityListingError(
                    f"identity record {index + 1} of {len(keys)} was listed "
                    "but reads as absent"
                )
            value = entry.value
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except json.JSONDecodeError:
                    raise IdentityListingError(
                        f"identity record {index + 1} of {len(keys)} is not JSON"
                    ) from None
            if not isinstance(value, dict):
                raise IdentityListingError(
                    f"identity record {index + 1} of {len(keys)} is not an object"
                )
            if "user" in value and value["user"] != user:
                raise IdentityListingError(
                    f"identity record {index + 1} of {len(keys)} names another owner"
                )
            name = value.get("identity_name")
            if not isinstance(name, str) or not name.strip():
                raise IdentityListingError(
                    f"identity record {index + 1} of {len(keys)} has no usable "
                    "identity_name"
                )
            names.add(name)
        return sorted(names)

    def list_context_authors(
        self,
        project: str,
        user: str = "",
        join_identity: bool = True,
    ) -> list[dict[str, Any]]:
        """List the distinct context authors that have saved state for a project.

        Used to surface which roles/authors already have a persisted context so
        callers can avoid creating duplicates from naming variations and can
        verify whether their own author's context exists.

        Args:
            project: Project to inspect.
            user: Optional user filter (empty = all users for the project).
            join_identity: When False, ``identity`` is left None and no
                identity record is read; ``SessionTools.list_context_authors``
                passes False and joins on the resolved name itself.

        Returns:
            One dict per distinct ``(user, author)`` pair, each with
            ``author`` (empty string for legacy/default contexts), ``user``,
            ``updated_at``, ``current_task``, ``current_phase`` and
            ``thread``, sorted most-recently-updated first.
            The entry is the newest record of that ``(user, author)`` across the
            author-level and thread namespaces; ``thread`` names which one it
            is (``""`` = the author-level record).
        """
        states = self.get_all_sessions_for_project(project)
        if user:
            states = [s for s in states if s.user == user]

        # Keep the most recent state per (user, author) pair.
        by_author: dict[tuple[str, str], SessionState] = {}
        for state in states:
            ident = (state.user, state.author)
            existing = by_author.get(ident)
            if existing is None or (state.updated_at or "") > (existing.updated_at or ""):
                by_author[ident] = state

        authors: list[dict[str, Any]] = []
        for s in by_author.values():
            entry: dict[str, Any] = {
                "author": s.author,
                "user": s.user,
                "updated_at": s.updated_at,
                "current_task": s.current_task,
                "current_phase": s.current_phase,
                "thread": s.thread,
                "identity": None,
            }
            # Join identity record if present. Lookup is cheap (key-based) and
            # lets callers see allowed_roles / persona_description without a
            # second round-trip. Authors that pre-date identity records simply
            # carry identity=None.
            if join_identity and s.author and s.user:
                ident = self.get_identity(s.user, s.author)
                if ident is not None:
                    entry["identity"] = _identity_to_response_dict(ident)
            authors.append(entry)

        authors.sort(key=lambda a: a["updated_at"] or "", reverse=True)
        return authors

    # =======================
    # Recent Knowledge Cache
    # =======================

    _RECENT_KNOWLEDGE_INDEX_KEY = "prismind:recent_knowledge_index"
    _MAX_CACHED_KNOWLEDGE = 50  # Maximum entries to keep in cache

    def cache_recent_knowledge(
        self,
        knowledge_id: str,
        content: str,
        metadata: dict,
        project: Optional[str] = None,
    ) -> MemoryOperationResult:
        """Cache recently added knowledge for immediate search availability.

        Args:
            knowledge_id: Knowledge entry ID
            content: Knowledge content
            metadata: Knowledge metadata
            project: Related project

        Returns:
            MemoryOperationResult
        """
        # Save the knowledge data
        data_key = f"prismind:recent_knowledge:{knowledge_id}"
        value = {
            "knowledge_id": knowledge_id,
            "content": content,
            "metadata": metadata,
            "project": project or "",
            "cached_at": datetime.now().isoformat(),
        }
        result = self.set(data_key, value)

        if result.success:
            # Update the index (list of cached IDs)
            index_entry = self.get(self._RECENT_KNOWLEDGE_INDEX_KEY)
            if index_entry and index_entry.value:
                index = index_entry.value
                if isinstance(index, str):
                    try:
                        index = json.loads(index)
                    except json.JSONDecodeError:
                        index = []
            else:
                index = []

            # Add new ID at the beginning, remove duplicates
            if knowledge_id in index:
                index.remove(knowledge_id)
            index.insert(0, knowledge_id)

            # Trim to max size
            if len(index) > self._MAX_CACHED_KNOWLEDGE:
                # Remove oldest entries
                for old_id in index[self._MAX_CACHED_KNOWLEDGE:]:
                    self.delete(f"prismind:recent_knowledge:{old_id}")
                index = index[:self._MAX_CACHED_KNOWLEDGE]

            self.set(self._RECENT_KNOWLEDGE_INDEX_KEY, index)

        return result

    def get_recent_knowledge(
        self,
        project: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict]:
        """Get recently cached knowledge entries.

        Args:
            project: Filter by project (None for all)
            limit: Maximum entries to return

        Returns:
            List of knowledge entries
        """
        # Get the index of cached IDs
        index_entry = self.get(self._RECENT_KNOWLEDGE_INDEX_KEY)
        if not index_entry or not index_entry.value:
            return []

        index = index_entry.value
        if isinstance(index, str):
            try:
                index = json.loads(index)
            except json.JSONDecodeError:
                return []

        entries = []
        for knowledge_id in index:
            if len(entries) >= limit:
                break

            data_key = f"prismind:recent_knowledge:{knowledge_id}"
            entry = self.get(data_key)
            if entry and entry.value:
                value = entry.value
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except json.JSONDecodeError:
                        continue

                # Filter by project if specified
                if project:
                    entry_project = value.get("project", "")
                    if entry_project != project and entry_project != "":
                        continue

                entries.append(value)

        return entries

    def clear_recent_knowledge(
        self,
        knowledge_id: Optional[str] = None,
    ) -> int:
        """Clear recent knowledge cache.

        Args:
            knowledge_id: Specific ID to clear (None for all)

        Returns:
            Number of entries cleared
        """
        if knowledge_id:
            # Remove specific entry
            data_key = f"prismind:recent_knowledge:{knowledge_id}"
            result = self.delete(data_key)

            # Update index
            index_entry = self.get(self._RECENT_KNOWLEDGE_INDEX_KEY)
            if index_entry and index_entry.value:
                index = index_entry.value
                if isinstance(index, str):
                    try:
                        index = json.loads(index)
                    except json.JSONDecodeError:
                        index = []
                if knowledge_id in index:
                    index.remove(knowledge_id)
                    self.set(self._RECENT_KNOWLEDGE_INDEX_KEY, index)

            return 1 if result.success else 0

        # Clear all
        index_entry = self.get(self._RECENT_KNOWLEDGE_INDEX_KEY)
        if not index_entry or not index_entry.value:
            return 0

        index = index_entry.value
        if isinstance(index, str):
            try:
                index = json.loads(index)
            except json.JSONDecodeError:
                return 0

        count = 0
        for kid in index:
            result = self.delete(f"prismind:recent_knowledge:{kid}")
            if result.success:
                count += 1

        # Clear the index
        self.delete(self._RECENT_KNOWLEDGE_INDEX_KEY)

        return count
