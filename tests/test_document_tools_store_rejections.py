"""The tools on top of the real filesystem store, for every refusal 2b adds.

Thread T-prismind-memory-server-url-hits-mcp-proxy, msg-665 step 2: the
store's new refusals (PR #60 gate round 3, findings 1-5) are reached through
the tools callers use. For each one the tool must not answer success, and
the documents must be left as the case requires. Findings 1-4 are reached
from ``update_document`` / ``delete_document`` (findings 3-4 are the
stage 2b-2 move's refusals), and the move is also checked against the
document locks of write and archive (msg-676 / msg-678, kept by stage 2b-2
per msg-690). Finding 5 (a frontmatter
write that would change a provisional id) is not: ``DocumentTools`` calls
``store.write(doc_id, content, append=append)`` only and never passes
``frontmatter``, so that refusal is covered by the store tests
(``tests/test_filesystem_document_store.py::TestFrontmatterWrite``).
The MCP surface for conditional writes (``expected_revision``,
``frontmatter``, revision fields) arrives with stage 2c (PR #60).
"""

import contextlib
import os
import stat
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from spirrow_prismind.integrations import doc_lock as doc_lock_mod
from spirrow_prismind.integrations import filesystem_document_store as fsds
from spirrow_prismind.integrations.doc_lock import _key as _lock_key
from spirrow_prismind.integrations.document_store import DocumentStoreError
from spirrow_prismind.integrations.filesystem_document_store import (
    FilesystemDocumentStore,
)
from spirrow_prismind.tools.document_tools import DocumentTools

DESIGN_ID = "platform:docs-infrastructure-design"
PROJECT = "spirrow-docs"

DESIGN_DOC = """---
id: platform:docs-infrastructure-design
title: Design
product: platform
---

# Design

body
"""

OTHER_DOC = """---
id: platform:someone-else
title: Someone else
---

B's body.
"""


@pytest.fixture
def root(tmp_path):
    docs = tmp_path / "spirrow-docs" / "docs" / "platform"
    docs.mkdir(parents=True)
    (docs / "docs-infrastructure-design.md").write_text(DESIGN_DOC, encoding="utf-8")
    (tmp_path / "repos.toml").write_text(
        '[repos]\nspirrow-docs = "spirrow-docs"\n', encoding="utf-8"
    )
    return tmp_path


@pytest.fixture
def store(root):
    return FilesystemDocumentStore(
        root=str(root), work_root=str(root / "_work"), user_name="test_user"
    )


@pytest.fixture
def tools(store, monkeypatch):
    rag = MagicMock()
    rag.search_by_metadata.return_value = SimpleNamespace(success=False, documents=[])
    rag.get_catalog_entry.return_value = SimpleNamespace(metadata={"project": PROJECT})
    project_tools = MagicMock()
    project_tools.get_project_config.return_value = SimpleNamespace(
        project_id=PROJECT, spreadsheet_id=None
    )
    t = DocumentTools(
        store=store,
        sheets_client=MagicMock(),
        rag_client=rag,
        project_tools=project_tools,
        user_name="test_user",
    )
    monkeypatch.setattr(
        t,
        "get_document_type",
        lambda name, user=None: SimpleNamespace(name=name, folder_name="moved"),
    )
    return t


def _working(store, root):
    """Put the design doc in the working tier; return its path."""
    store.write(DESIGN_ID, "v0\n")
    return root / "_work/spirrow-docs/docs/platform/docs-infrastructure-design.md"


def _moved(root):
    return root / "_work/spirrow-docs/docs/moved/docs-infrastructure-design.md"


def _after_prepare(monkeypatch, action):
    real_write_temp = fsds.write_temp

    def write_temp_then(directory, name, data, mode=None, **kw):
        tmp = real_write_temp(directory, name, data, mode, **kw)
        action()
        return tmp

    monkeypatch.setattr(fsds, "write_temp", write_temp_then)


def _replace_with(path, text):
    tmp = path.with_name("editor.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _archive(tools):
    return tools.delete_document(
        DESIGN_ID, project=PROJECT, delete_drive_file=True, soft_delete=True
    )


# Finding 1: access settings changed after the temp file was prepared.


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_tightened_mode_is_not_success(tools, store, root, monkeypatch):
    path = _working(store, root)
    os.chmod(path, 0o644)
    before = path.read_bytes()
    _after_prepare(monkeypatch, lambda: os.chmod(path, 0o600))
    result = tools.update_document(DESIGN_ID, content="v1\n")
    assert result.success is False
    assert path.read_bytes() == before
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.skipif(
    sys.platform != "win32" and os.geteuid() == 0,
    reason="root may write a read-only file",
)
def test_made_read_only_is_not_success(tools, store, root, monkeypatch):
    path = _working(store, root)
    before = path.read_bytes()
    _after_prepare(monkeypatch, lambda: os.chmod(path, 0o444))
    try:
        result = tools.update_document(DESIGN_ID, content="v1\n")
        assert result.success is False
        assert path.read_bytes() == before
    finally:
        os.chmod(path, 0o644)


# Finding 2: the document was replaced by another one (write and archive).


def test_replaced_document_write_is_not_success(tools, store, root, monkeypatch):
    path = _working(store, root)
    _after_prepare(monkeypatch, lambda: _replace_with(path, OTHER_DOC))
    result = tools.update_document(DESIGN_ID, content="meant for A\n")
    assert result.success is False
    assert path.read_text(encoding="utf-8") == OTHER_DOC


def test_replaced_document_archive_is_not_success(tools, store, root, monkeypatch):
    path = _working(store, root)
    _after_prepare(monkeypatch, lambda: _replace_with(path, OTHER_DOC))
    result = _archive(tools)
    assert result.success is False
    assert path.read_text(encoding="utf-8") == OTHER_DOC


# Findings 3 and 4: move with the source or the destination replaced.


def test_move_refusal_is_not_success(tools, store, root, monkeypatch):
    """Finding 3: the editor's source is kept, the move's own destination
    is taken back."""
    source = _working(store, root)
    real_link = os.link

    def link_then_editor(src, dst, *args, **kwargs):
        real_link(src, dst, *args, **kwargs)
        _replace_with(Path(src), "editor's source\n")

    monkeypatch.setattr(os, "link", link_then_editor)
    result = tools.update_document(DESIGN_ID, metadata={"doc_type": "設計書"})
    assert result.success is False
    assert source.read_text(encoding="utf-8") == "editor's source\n"
    assert not _moved(root).exists()


def test_replaced_destination_move_is_not_success(tools, store, root, monkeypatch):
    """Finding 4: the original source and the third party's destination
    are both kept."""
    source = _working(store, root)
    before = source.read_bytes()
    real_link = os.link

    def link_then_editor(src, dst, *args, **kwargs):
        real_link(src, dst, *args, **kwargs)
        _replace_with(Path(dst), "third party\n")

    monkeypatch.setattr(os, "link", link_then_editor)
    result = tools.update_document(DESIGN_ID, metadata={"doc_type": "設計書"})
    assert result.success is False
    assert source.read_bytes() == before
    assert _moved(root).read_text(encoding="utf-8") == "third party\n"


# The move takes the same document locks as write and archive
# (msg-676 / msg-678). The publisher is held just before os.replace; the
# move must be seen trying the contested key and must not get past it until
# the publisher lets go. Every wait is bounded.

WAIT = 10.0


@pytest.fixture
def held_publish(monkeypatch):
    """Hold ``replace_file`` and record lock attempts per thread and key."""
    paused, release = threading.Event(), threading.Event()
    attempted, acquired = {}, {}
    real_replace, real_thread_lock = fsds.replace_file, doc_lock_mod._thread_lock

    def replace_file(tmp, target):
        if held.armed:
            paused.set()
            assert release.wait(WAIT)
        return real_replace(tmp, target)

    @contextlib.contextmanager
    def thread_lock(key):
        name = threading.current_thread().name
        attempted.setdefault((name, key), threading.Event()).set()
        with real_thread_lock(key):
            acquired.setdefault((name, key), threading.Event()).set()
            yield

    held = SimpleNamespace(
        armed=False, paused=paused, release=release,
        attempted=attempted, acquired=acquired,
    )
    monkeypatch.setattr(fsds, "replace_file", replace_file)
    monkeypatch.setattr(doc_lock_mod, "_thread_lock", thread_lock)
    return held


def _run(name, fn, results):
    def target():
        try:
            results[name] = ("ok", fn())
        except Exception as e:  # asserted on by the caller
            results[name] = ("error", e)

    t = threading.Thread(target=target, name=name)
    t.start()
    return t


def _race(held, publish, move, contested):
    """publish() held before os.replace; move() blocked on ``contested``.

    The publisher is always released and every started thread joined, so a
    failed assertion cannot leave threads running past the fixture's
    teardown (PR #62 gate round 2, advisory 5)."""
    results = {}
    held.attempted.clear()
    held.acquired.clear()
    held.armed = True
    started = []
    try:
        started.append(_run("publisher", publish, results))
        assert held.paused.wait(WAIT)
        started.append(_run("mover", move, results))
        key = _lock_key(contested)
        deadline = time.monotonic() + WAIT
        while ("mover", key) not in held.attempted:
            assert time.monotonic() < deadline, (
                "move never tried the contested lock"
            )
            time.sleep(0.01)
        time.sleep(0.3)
        assert not held.acquired.get(("mover", key), threading.Event()).is_set()
        assert "mover" not in results
    finally:
        held.release.set()
        for t in started:
            t.join(WAIT)
        # Checked here, not after the block, so a stalled thread is
        # reported even when an assertion above already failed; that
        # failure stays chained as __context__ (gate round 3, advisory 2).
        alive = [t.name for t in started if t.is_alive()]
        assert not alive, f"threads still running after {WAIT} s: {alive}"
    return results


@pytest.mark.parametrize("operation", ["write", "archive"])
def test_move_of_the_target_waits_for_the_publisher(
    store, root, held_publish, operation
):
    """A -> B while A is being published: B only, with the new content."""
    a = _working(store, root)
    publish = (
        (lambda: store.write(DESIGN_ID, "v1\n"))
        if operation == "write" else (lambda: store.delete(DESIGN_ID))
    )
    results = _race(
        held_publish, publish,
        lambda: store.move(DESIGN_ID, project_id=PROJECT, folder_path="moved"),
        a,
    )
    assert results["publisher"][0] == "ok" and results["mover"][0] == "ok"
    assert not a.exists()
    moved = store.read(DESIGN_ID)
    if operation == "write":
        assert moved.body == "v1\n"
    else:
        assert moved.frontmatter["status"] == "archived"
    assert _moved(root).exists()


OTHER_FOLDER_DOC = OTHER_DOC.replace("platform:someone-else", "platform:other")


@pytest.mark.parametrize("through_tools", [False, True])
def test_move_onto_the_target_waits_and_is_refused(
    tools, store, root, held_publish, monkeypatch, through_tools
):
    """B -> A while A is being published: refused, both documents kept."""
    a = _working(store, root)
    b = root / "_work/spirrow-docs/docs/other/docs-infrastructure-design.md"
    b.parent.mkdir(parents=True)
    b.write_text(OTHER_FOLDER_DOC, encoding="utf-8")
    store._index_cache = None
    monkeypatch.setattr(
        tools, "get_document_type",
        lambda name, user=None: SimpleNamespace(name=name, folder_name="platform"),
    )
    if through_tools:
        move = lambda: tools.update_document(  # noqa: E731
            "platform:other", metadata={"doc_type": "設計書"}
        )
    else:
        move = lambda: store.move(  # noqa: E731
            "platform:other", project_id=PROJECT, folder_path="platform"
        )
    results = _race(
        held_publish, lambda: store.write(DESIGN_ID, "v1\n"), move, a
    )
    assert results["publisher"][0] == "ok"
    if through_tools:
        assert results["mover"][1].success is False
    else:
        assert results["mover"][0] == "error"
        assert isinstance(results["mover"][1], DocumentStoreError)
    assert store.read(DESIGN_ID).body == "v1\n"
    assert b.read_text(encoding="utf-8") == OTHER_FOLDER_DOC


@pytest.mark.parametrize(
    "folder", ["platform", "platform/../platform"], ids=["same", "normalized"]
)
def test_move_onto_itself_is_refused_before_locking(
    tools, store, root, held_publish, monkeypatch, folder
):
    a = _working(store, root)
    before = a.read_bytes()
    held_publish.attempted.clear()
    with pytest.raises(DocumentStoreError, match="itself"):
        store.move(DESIGN_ID, project_id=PROJECT, folder_path=folder)
    monkeypatch.setattr(
        tools, "get_document_type",
        lambda name, user=None: SimpleNamespace(name=name, folder_name=folder),
    )
    assert tools.update_document(
        DESIGN_ID, metadata={"doc_type": "設計書"}
    ).success is False
    assert held_publish.attempted == {}
    assert a.read_bytes() == before


