"""PostgreSQL memory backend (``memory_server_type = "postgres"``).

Design: spirrow-prismind/T-prismind-memory-server-url-hits-mcp-proxy
msg-1114 §3-1 / §3-3, revised by msg-1116 and msg-1157.

There is no fallback store: this backend never opens the local JSON file,
and a database it cannot reach makes the operation raise
:class:`MemoryBackendError`.

The password lives in one owner-only file (``memory_pg_password_file``);
the config carries only its path. Its format is one line ending in a
newline; exactly one trailing newline is removed when it is read.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .memory_client import (
    MemoryBackend,
    MemoryBackendError,
    MemoryEntry,
    MemoryOperationResult,
)

logger = logging.getLogger(__name__)

TABLE = "public.memory_kv"


class PgPasswordFileError(MemoryBackendError):
    """The password file is missing or fails a check; the DB is not opened."""


PG_DEFAULTS: dict[str, Any] = {
    "memory_pg_host": "127.0.0.1",
    "memory_pg_port": 5432,
    "memory_pg_db": "prismind",
    "memory_pg_user": "prismind_app",
    "memory_pg_password_file": "",
}
"""The one owner of the postgres setting defaults (config, diagnostics)."""


@dataclass(frozen=True)
class PgSettings:
    """Connection settings. None of these fields is secret."""

    host: str = PG_DEFAULTS["memory_pg_host"]
    port: int = PG_DEFAULTS["memory_pg_port"]
    dbname: str = PG_DEFAULTS["memory_pg_db"]
    user: str = PG_DEFAULTS["memory_pg_user"]
    password_file: str = PG_DEFAULTS["memory_pg_password_file"]


class PgSettingsError(MemoryBackendError):
    """A ``memory_pg_*`` setting is present but not usable."""


def pg_settings_from_services(services: dict) -> PgSettings:
    """Parse the ``memory_pg_*`` keys of a ``[services]`` table.

    The one parser shared by the server (``Config.memory_pg_settings``) and
    the setup diagnostics. An absent key (or ``None``) takes the default
    from :data:`PG_DEFAULTS`; an explicitly empty or wrongly typed host,
    port, db or user raises :class:`PgSettingsError` instead of falling
    back. ``memory_pg_password_file`` is only type-checked here (a string,
    possibly empty). Its mandatory checks (absolute path, regular file
    owned by the service user with no permission bits outside 0600, one
    line) are made by :func:`read_password_file` while
    :class:`PostgresMemoryBackend` is being constructed, before any
    connection, whichever path constructs it (server, setup diagnostics,
    migration; ``tests/test_postgres_backend.py::TestPasswordFile::
    test_backend_does_not_open_with_a_bad_password_file``).
    ``Config.validate`` checks the path earlier too, but only when
    ``memory_server_type`` is ``"postgres"``; it is not what every path
    relies on (``tests/test_postgres_backend.py::TestSettingsParser``,
    ``tests/test_postgres_backend.py::TestPasswordFile``).
    """

    def get(name: str) -> Any:
        v = services.get(name)
        return PG_DEFAULTS[name] if v is None else v

    def text(name: str) -> str:
        v = get(name)
        if not isinstance(v, str) or not v.strip():
            raise PgSettingsError(f"{name} must be a non-empty string")
        return v

    port = get("memory_pg_port")
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise PgSettingsError("memory_pg_port must be an integer from 1 to 65535")
    pw = get("memory_pg_password_file")
    if not isinstance(pw, str):
        raise PgSettingsError("memory_pg_password_file must be a string")
    return PgSettings(
        host=text("memory_pg_host"),
        port=port,
        dbname=text("memory_pg_db"),
        user=text("memory_pg_user"),
        password_file=pw,
    )


def read_password_file(path: str) -> str:
    """Read the password from ``path`` after checking the opened file.

    The file is opened with ``O_NOFOLLOW`` and ``O_NONBLOCK`` where the
    platform has them, and the checks run on the opened descriptor
    (``fstat``), so the object checked is the object read: an absolute
    path to a regular file (not a symlink, not a FIFO), owned by the
    current user (POSIX), with no permission bits outside 0600, holding one
    line that ends in a newline. Anything else raises
    :class:`PgPasswordFileError`; the message never carries the content
    (``tests/test_postgres_backend.py::TestPasswordFile``).
    """
    if not path or not Path(path).is_absolute():
        raise PgPasswordFileError(
            f"memory_pg_password_file must be an absolute path, got {path!r}"
        )
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow:
        # No O_NOFOLLOW (Windows): best effort only; production is POSIX.
        try:
            if stat.S_ISLNK(os.lstat(path).st_mode):
                raise PgPasswordFileError(
                    f"password file must be a regular file, not a symlink: {path}"
                )
        except OSError:
            pass
    try:
        fd = os.open(
            path,
            os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0),
        )
    except FileNotFoundError:
        raise PgPasswordFileError(f"password file does not exist: {path}") from None
    except OSError as e:
        raise PgPasswordFileError(
            f"password file cannot be opened (a symlink is refused): {path} "
            f"({type(e).__name__})"
        ) from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PgPasswordFileError(f"password file must be a regular file: {path}")
        if os.name == "posix":
            if st.st_uid != os.geteuid():
                raise PgPasswordFileError(
                    f"password file must be owned by the service user: {path}"
                )
            if stat.S_IMODE(st.st_mode) & ~0o600:
                raise PgPasswordFileError(
                    "password file must be owner-only (mode 0600 or stricter), "
                    f"got {oct(stat.S_IMODE(st.st_mode))}: {path}"
                )
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
    except OSError as e:
        raise PgPasswordFileError(
            f"password file unreadable: {path} ({type(e).__name__})"
        ) from None
    finally:
        os.close(fd)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PgPasswordFileError(f"password file is not UTF-8: {path}") from None
    if not text.endswith("\n"):
        raise PgPasswordFileError(
            f"password file must be one line ending in a newline: {path}"
        )
    password = text[:-1]
    if not password or "\n" in password or "\r" in password:
        raise PgPasswordFileError(
            f"password file must be one non-empty line ending in a newline: {path}"
        )
    return password


def _iso(value: Any) -> str:
    return value.isoformat() if value is not None else ""


class PostgresMemoryBackend(MemoryBackend):
    """One table ``memory_kv(key, value jsonb, created_at, updated_at)``.

    One connection, used under a ``threading.Lock``; every statement runs
    in autocommit. A connection that breaks is dropped, and the next call
    opens a new one; the failed call itself raises and is not retried
    (``tests/test_postgres_backend.py::TestExecuteFailures::test_failure_during_execute_is_not_retried_and_next_call_reconnects``).
    All values are passed as query parameters.
    """

    def __init__(self, settings: PgSettings, connect_timeout: float = 3.0):
        self._settings = settings
        self._connect_timeout = connect_timeout
        # Read (and check) the password before anything else: a bad file
        # stops the backend from opening at all.
        self._password = read_password_file(settings.password_file)
        self._lock = threading.Lock()
        self._conn: Any = None

    # -- connection -------------------------------------------------------

    def connect(self) -> Any:
        """Open a new autocommit connection (also used by the copy script)."""
        import psycopg

        try:
            return psycopg.connect(
                host=self._settings.host,
                port=self._settings.port,
                dbname=self._settings.dbname,
                user=self._settings.user,
                password=self._password,
                connect_timeout=max(1, int(self._connect_timeout)),
                autocommit=True,
            )
        except psycopg.Error as e:
            raise MemoryBackendError(
                f"cannot connect to postgres at {self.location} ({type(e).__name__})"
            ) from None

    def _drop(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - closing a broken connection
                pass

    def _execute(self, sql: str, params: tuple = (), fetch: str = "none") -> Any:
        import psycopg

        with self._lock:
            if self._conn is None or self._conn.closed:
                self._conn = self.connect()
            try:
                with self._conn.cursor() as cur:
                    cur.execute(sql, params)
                    if fetch == "one":
                        return cur.fetchone()
                    if fetch == "all":
                        return cur.fetchall()
                    return cur.rowcount
            except (psycopg.OperationalError, psycopg.InterfaceError) as e:
                self._drop()
                raise MemoryBackendError(
                    f"postgres connection failed during the operation "
                    f"({type(e).__name__}); not retried"
                ) from None
            except psycopg.Error as e:
                if self._conn is not None and self._conn.closed:
                    self._drop()
                raise MemoryBackendError(
                    f"postgres operation failed ({type(e).__name__})"
                ) from None

    # -- MemoryBackend ----------------------------------------------------

    @property
    def is_available(self) -> bool:
        """Whether the memory table can be read now, not just the database
        reached (``tests/test_postgres_backend.py::TestExecuteFailures::test_table_error_makes_backend_unavailable``)."""
        try:
            self._execute(f"SELECT 1 FROM {TABLE} LIMIT 0")
            return True
        except MemoryBackendError:
            return False

    @property
    def kind(self) -> str:
        return "postgres"

    @property
    def location(self) -> str:
        s = self._settings
        return f"postgresql://{s.user}@{s.host}:{s.port}/{s.dbname}"

    def close(self) -> None:
        with self._lock:
            self._drop()

    def get(self, key: str) -> Optional[MemoryEntry]:
        row = self._execute(
            f"SELECT value, created_at, updated_at FROM {TABLE} WHERE key = %s",
            (key,),
            fetch="one",
        )
        if row is None:
            return None
        value, created_at, updated_at = row
        return MemoryEntry(
            key=key, value=value, created_at=_iso(created_at), updated_at=_iso(updated_at)
        )

    def set(self, key: str, value: Any) -> MemoryOperationResult:
        try:
            payload = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError, RecursionError) as e:
            raise MemoryBackendError(
                f"value is not JSON-serialisable ({type(e).__name__})"
            ) from None
        self._execute(
            f"INSERT INTO {TABLE} (key, value, created_at, updated_at) "
            "VALUES (%s, %s::jsonb, now(), now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
            (key, payload),
        )
        return MemoryOperationResult(success=True, key=key, message="Value set (postgres)")

    def delete(self, key: str) -> MemoryOperationResult:
        self._execute(f"DELETE FROM {TABLE} WHERE key = %s", (key,))
        return MemoryOperationResult(
            success=True, key=key, message="Key deleted (postgres)"
        )

    def count_keys(self) -> int:
        """Number of keys, as one scalar (used by the setup diagnostics)."""
        return int(self._execute(f"SELECT count(*) FROM {TABLE}", fetch="one")[0])

    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        if prefix is None:
            rows = self._execute(f"SELECT key FROM {TABLE} ORDER BY key COLLATE \"C\"", fetch="all")
        else:
            rows = self._execute(
                f"SELECT key FROM {TABLE} WHERE starts_with(key, %s) ORDER BY key COLLATE \"C\"",
                (prefix,),
                fetch="all",
            )
        return [r[0] for r in rows]

    # -- identity writes (T-prismind-identity-create-atomic rev6) ---------

    IDENTITY_LOCK_CLASS = "prismind-identity"

    def _after_identity_upsert(self) -> None:
        """Test seam: runs after the identity upsert, before commit. No-op."""

    def write_identity_serialized(
        self,
        owner: str,
        prefix: str,
        key: str,
        decide: Any,
    ) -> Any:
        """Check-and-write one identity record of ``owner`` as one transaction.

        Design: T-prismind-identity-create-atomic rev6 (msg-1225) D-1. Under
        ``self._lock`` (taken once; the public ``get`` / ``set`` /
        ``list_keys`` are not called inside), on the one connection, in one
        transaction whose isolation level is set to ``READ COMMITTED`` here
        (not taken from the connection default), these run as separate
        statements, in this order:

        1. ``pg_advisory_xact_lock(hashtext('prismind-identity'),
           hashtext(owner))`` -- held until the transaction ends;
        2. the records under ``prefix`` are listed (a statement after the
           lock, so a writer that committed while this one waited is seen);
        3. the current value at ``key`` is read;
        4. ``decide(records, existing)`` is called -- ``records`` is the list
           of listed ``(key, value)`` pairs (the key is kept so the caller can
           check each record against the key it is stored at), ``existing``
           the value at ``key`` or ``None``.
           It returns the value to write, or ``None`` to write nothing, and
           returns whatever second element the caller wants back as
           ``(value, outcome)``. ``decide`` must be pure: it must not touch
           the database or call any method of this backend (the lock is not
           re-entrant);
        5. if a value was returned, it is upserted at ``key``;
        6. commit.

        Any failure (including an exception raised by ``decide``) rolls the
        whole transaction back and raises; a connection error raises
        :class:`MemoryBackendError`. Returns ``outcome``.

        Pinned by ``tests/test_identity_serialized_write.py``.
        """
        import psycopg

        with self._lock:
            if self._conn is None or self._conn.closed:
                self._conn = self.connect()
            conn = self._conn
            try:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                        cur.execute(
                            "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                            (self.IDENTITY_LOCK_CLASS, owner),
                        )
                        cur.execute(
                            f"SELECT key, value FROM {TABLE} WHERE starts_with(key, %s) "
                            "ORDER BY key COLLATE \"C\"",
                            (prefix,),
                        )
                        records = [(r[0], r[1]) for r in cur.fetchall()]
                        cur.execute(
                            f"SELECT value FROM {TABLE} WHERE key = %s", (key,)
                        )
                        row = cur.fetchone()
                        existing = row[0] if row is not None else None
                        value, outcome = decide(records, existing)
                        if value is not None:
                            try:
                                payload = json.dumps(value, ensure_ascii=False)
                            except (TypeError, ValueError, RecursionError) as e:
                                raise MemoryBackendError(
                                    f"value is not JSON-serialisable ({type(e).__name__})"
                                ) from None
                            cur.execute(
                                f"INSERT INTO {TABLE} (key, value, created_at, updated_at) "
                                "VALUES (%s, %s::jsonb, now(), now()) "
                                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, "
                                "updated_at = now()",
                                (key, payload),
                            )
                            self._after_identity_upsert()
                return outcome
            except (psycopg.OperationalError, psycopg.InterfaceError) as e:
                self._drop()
                raise MemoryBackendError(
                    f"postgres connection failed during the identity write "
                    f"({type(e).__name__}); commit state unknown, not retried"
                ) from None
            except psycopg.Error as e:
                if self._conn is not None and self._conn.closed:
                    self._drop()
                raise MemoryBackendError(
                    f"postgres identity write failed ({type(e).__name__})"
                ) from None
