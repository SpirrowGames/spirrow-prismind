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

TABLE = "memory_kv"


class PgPasswordFileError(MemoryBackendError):
    """The password file is missing or fails a check; the DB is not opened."""


@dataclass(frozen=True)
class PgSettings:
    """Connection settings. None of these fields is secret."""

    host: str = "127.0.0.1"
    port: int = 5432
    dbname: str = "prismind"
    user: str = "prismind_app"
    password_file: str = ""


def read_password_file(path: str) -> str:
    """Read the password from ``path`` after checking the file.

    The file must be an absolute path to a regular file (not a symlink),
    owned by the current user (POSIX), with no permission bits outside
    0600, holding one line that ends in a newline. Anything else raises
    :class:`PgPasswordFileError`; the message never carries the content.
    """
    if not path or not Path(path).is_absolute():
        raise PgPasswordFileError(
            f"memory_pg_password_file must be an absolute path, got {path!r}"
        )
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise PgPasswordFileError(f"password file does not exist: {path}") from None
    except OSError as e:
        raise PgPasswordFileError(
            f"password file unreadable: {path} ({type(e).__name__})"
        ) from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise PgPasswordFileError(
            f"password file must be a regular file, not a symlink: {path}"
        )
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
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as f:
            raw = f.read()
    except OSError as e:
        raise PgPasswordFileError(
            f"password file unreadable: {path} ({type(e).__name__})"
        ) from None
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
    opens a new one; the failed call itself raises and is not retried.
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
        try:
            self._execute("SELECT 1", fetch="one")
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
