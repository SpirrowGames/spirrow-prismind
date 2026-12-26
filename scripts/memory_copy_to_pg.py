"""Copy the memory file store into the PostgreSQL ``memory_kv`` table, once.

Design: spirrow-prismind/T-prismind-memory-server-url-hits-mcp-proxy
msg-1114 §3-4, revised by msg-1116 (Obj-54-3, Obj-54-8, Obj-54-9) and
msg-1157 (Obj-55-3: ``--config`` instead of a DSN file).

Run with the service stopped and no other process using the store.
The target is opened from ``--config`` with the same settings and the
same password-file check as the running backend
(``Config.load`` -> ``memory_pg_settings`` -> ``PostgresMemoryBackend``),
so ``memory_server_type`` may still be ``"file"`` when this runs.

Everything happens in one transaction: lock the table, check it is empty,
insert every entry, read every row back and compare it with the source.
A mismatch rolls the transaction back, so the table stays empty and the
copy can simply be run again
(``tests/test_postgres_backend.py::TestCopyToPostgres::test_mismatch_rolls_back_and_can_be_rerun``).
A table that already has rows is left alone
(``...::test_non_empty_table_is_left_alone``).

Values are compared as sorted JSON, so a changed type is a mismatch. A
missing ``created_at`` / ``updated_at`` becomes ``now()``; a value jsonb
cannot hold (``\\u0000``) fails the insert and rolls back.

The output never contains a key or a value: only counts (identity,
session, thread session, total), the sha256 of the source file's bytes,
and the outcome.

Exit status: 0 copied and verified, 1 failed before COMMIT was sent
(nothing written), 2 the target table is not empty (nothing written),
3 COMMIT was sent but its outcome is unknown. Inspect the target before
running again: a re-run exits 2 only if the target has rows; if the
transaction was in fact discarded (or the source was empty) the target is
empty and a re-run performs the copy again.

    python scripts/memory_copy_to_pg.py --from-file /abs/store.json --config /abs/config.toml
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Optional

from spirrow_prismind.config import Config
from spirrow_prismind.integrations.memory_client import (
    MemoryBackendError,
    load_store_file,
)
from spirrow_prismind.integrations.postgres_backend import TABLE, PostgresMemoryBackend

IDENTITY_PREFIX = "prismind:identity:"
SESSION_PREFIX = "prismind:session:"
THREAD_SESSION_PREFIX = "prismind:thread_session:"


class NotEmpty(Exception):
    pass


class Mismatch(Exception):
    pass


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True)


def counts(keys) -> dict[str, int]:
    keys = list(keys)
    return {
        "identity": sum(k.startswith(IDENTITY_PREFIX) for k in keys),
        "session": sum(k.startswith(SESSION_PREFIX) for k in keys),
        "thread_session": sum(k.startswith(THREAD_SESSION_PREFIX) for k in keys),
        "total": len(keys),
    }


def read_back(cur) -> dict[str, Any]:
    cur.execute(f"SELECT key, value FROM {TABLE}")
    return {k: v for k, v in cur.fetchall()}


class Indeterminate(Exception):
    """COMMIT was sent and its outcome is not known."""


def copy(conn, data: dict[str, dict[str, Any]]) -> None:
    """Copy ``data`` in one explicit transaction on an autocommit connection.

    Raises NotEmpty / Mismatch (rolled back), any other exception from the
    body (rolled back: COMMIT was never sent), or Indeterminate when COMMIT
    itself failed and the outcome is unknown
    (``tests/test_postgres_backend.py::TestCopyCommitOutcome::test_commit_failure_is_indeterminate``).
    """
    cur = conn.cursor()
    cur.execute("BEGIN")
    try:
        cur.execute(f"LOCK TABLE {TABLE} IN EXCLUSIVE MODE")
        cur.execute(f"SELECT count(*) FROM {TABLE}")
        if cur.fetchone()[0] != 0:
            raise NotEmpty()
        for key, entry in data.items():
            cur.execute(
                f"INSERT INTO {TABLE} (key, value, created_at, updated_at) "
                "VALUES (%s, %s::jsonb, COALESCE(%s::timestamptz, now()), "
                "COALESCE(%s::timestamptz, now()))",
                (
                    key,
                    json.dumps(entry["value"], ensure_ascii=False),
                    entry.get("created_at") or None,
                    entry.get("updated_at") or None,
                ),
            )
        got = read_back(cur)
        if set(got) != set(data) or any(
            _canon(got[k]) != _canon(data[k]["value"]) for k in data
        ):
            raise Mismatch()
    except BaseException:
        # COMMIT has not been sent, so nothing can be committed: if this
        # ROLLBACK fails too, the server discards the transaction when the
        # connection ends.
        try:
            cur.execute("ROLLBACK")
        except Exception:  # noqa: BLE001
            pass
        raise
    try:
        cur.execute("COMMIT")
    except Exception as e:  # noqa: BLE001
        raise Indeterminate(type(e).__name__) from None


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--from-file", required=True, help="absolute path of the store file")
    ap.add_argument("--config", required=True, help="config.toml with memory_pg_*")
    args = ap.parse_args(argv)

    try:
        raw, data = load_store_file(Path(args.from_file))
    except MemoryBackendError as e:
        print(f"result=failed reason=source-unreadable ({type(e).__name__})")
        return 1
    print(f"source_sha256={hashlib.sha256(raw).hexdigest()}")
    print("source_counts=" + json.dumps(counts(data)))

    if not Path(args.config).is_file():
        # Config.load falls back to defaults for a missing file; refuse instead.
        print("result=failed reason=config-not-found")
        return 1
    try:
        cfg = Config.load(args.config)
    except Exception as e:  # noqa: BLE001 - a config we cannot load is a failure
        print(f"result=failed reason=config-unreadable ({type(e).__name__})")
        return 1
    try:
        backend = PostgresMemoryBackend(cfg.memory_pg_settings)
        conn = backend.connect()
    except MemoryBackendError as e:
        print(f"result=failed reason=target-unavailable ({type(e).__name__}: {e})")
        return 1
    try:
        copy(conn, data)
    except NotEmpty:
        print("result=refused reason=target-not-empty (nothing written)")
        return 2
    except Mismatch:
        print("result=failed reason=readback-mismatch (rolled back, nothing written)")
        return 1
    except Indeterminate as e:
        print(
            f"result=indeterminate reason=commit-failed ({e}): the rows may or may "
            "not have been committed. Inspect the target before running again."
        )
        return 3
    except Exception as e:  # noqa: BLE001 - report the class, never the data
        # Raised before COMMIT was sent, so the transaction was not committed.
        print(f"result=failed reason={type(e).__name__} (not committed, nothing written)")
        return 1
    finally:
        conn.close()
    print("target_counts=" + json.dumps(counts(data)))
    print("result=copied-and-verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
