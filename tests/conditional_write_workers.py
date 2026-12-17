"""Process entry points for the cross-process R3 tests.

They live in their own module, not in the test file, so a ``spawn`` child
(the only start method on Windows) can import them without importing pytest
fixtures. Each worker builds its own store, waits for the others, makes one
call and reports what happened.
"""

from spirrow_prismind.integrations.document_store import (
    DocumentAlreadyExists,
    DocumentNotFound,
    RevisionMismatch,
)
from spirrow_prismind.integrations.filesystem_document_store import (
    FilesystemDocumentStore,
)


def _store(root: str) -> FilesystemDocumentStore:
    return FilesystemDocumentStore(
        root=root, work_root=root + "/_work", user_name="test_user"
    )


def _ready(root, barrier, results, index):
    """Build the store and wait for the others; on failure, report and
    break the barrier so the others stop waiting too."""
    try:
        store = _store(root)
        barrier.wait()
        return store
    except Exception as e:  # pragma: no cover - reported to the parent
        barrier.abort()
        results.put(("error", f"{index}: {e!r}"))
        return None


def create_worker(root, barrier, results, index):
    store = _ready(root, barrier, results, index)
    if store is None:  # pragma: no cover - reported to the parent
        return
    try:
        store.create(
            project_id="spirrow-docs",
            folder_path="race",
            name="Same Name",
            content=f"writer {index}\n",
        )
        results.put(("ok", index))
    except DocumentAlreadyExists:
        results.put(("exists", index))
    except Exception as e:  # pragma: no cover - reported to the parent
        results.put(("error", f"{index}: {e!r}"))


def update_worker(root, doc_id, expected, barrier, results, index):
    store = _ready(root, barrier, results, index)
    if store is None:  # pragma: no cover - reported to the parent
        return
    try:
        store.write(doc_id, f"writer {index}\n", expected_revision=expected)
        results.put(("ok", index))
    except RevisionMismatch:
        results.put(("mismatch", index))
    except Exception as e:  # pragma: no cover - reported to the parent
        results.put(("error", f"{index}: {e!r}"))


def move_worker(root, doc_id, folder_path, barrier, results):
    store = _store(root)
    barrier.wait()
    try:
        store.move(doc_id, project_id="spirrow-docs", folder_path=folder_path)
        results.put(("move", "ok"))
    except Exception as e:  # pragma: no cover - reported to the parent
        results.put(("move", f"error: {e!r}"))


def write_worker(root, doc_id, expected, barrier, results):
    store = _store(root)
    barrier.wait()
    try:
        store.write(doc_id, "edit\n", expected_revision=expected)
        results.put(("write", "ok"))
    except DocumentNotFound:
        results.put(("write", "notfound"))
    except Exception as e:  # pragma: no cover - reported to the parent
        results.put(("write", f"error: {e!r}"))


def hold_id_lock_worker(doc_id, path, held, release):
    """Hold ``doc_lock(path)`` and ``id_lock(doc_id)`` until ``release``.

    Used by ``tests/test_doc_lock.py`` to show the id lock excludes another
    process whose path locks are disjoint from this one's.
    """
    from spirrow_prismind.integrations.doc_lock import doc_lock, id_lock

    with doc_lock(path), id_lock(doc_id):
        held.set()
        if not release.wait(60):  # pragma: no cover - parent gave up
            raise SystemExit(2)


def update_worker_own_tmpdir(root, doc_id, expected, tmpdir, barrier, results, index):
    """update_worker with a temp directory of its own (PR #60 finding 3).

    The lock directory comes from SPIRROW_PRISMIND_LOCK_DIR, inherited from
    the parent; only the temp directory differs between workers.
    """
    import os
    import tempfile

    os.environ["TMPDIR"] = os.environ["TEMP"] = os.environ["TMP"] = tmpdir
    tempfile.tempdir = tmpdir
    update_worker(root, doc_id, expected, barrier, results, index)
