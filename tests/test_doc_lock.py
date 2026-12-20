"""Lock keys and the shared acquire/release path of ``doc_lock``.

Thread T-prismind-conditional-write-and-sources-index, msg-314 (Obj-6-2,
Obj-6-4) and msg-316 (Obj-7-2).
"""

import hashlib
import multiprocessing
import os
import sys

import pytest

from spirrow_prismind.integrations import doc_lock as dl

from . import conditional_write_workers as workers

if sys.platform == "win32":  # pragma: no cover - platform branch
    import msvcrt
else:  # pragma: no cover - platform branch
    import fcntl


def _key_is_held(key):
    """Whether some thread of this process holds ``key``'s thread lock.

    ``_thread_lock`` is a ref-counted context manager since stage 2a (an
    entry exists only while a lock is held or waited for), so a probe reads
    the entry instead of trying to acquire a ``threading.Lock``.
    """
    with dl._THREAD_LOCKS_GUARD:
        entry = dl._THREAD_LOCKS.get(key)
        return entry is not None and entry[0].locked()


def _symlink_or_skip(link, target, directory=False):
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"cannot create a symlink here: {e}")


def test_path_key_is_the_same_through_a_symlinked_directory(tmp_path):
    real = tmp_path / "real"
    (real / "docs").mkdir(parents=True)
    alias = tmp_path / "alias"
    _symlink_or_skip(alias, real, directory=True)

    existing = ("docs", "a.md")
    not_yet = ("docs", "new-folder", "b.md")  # a move's destination
    for parts in (existing, not_yet):
        assert dl._path_key(real.joinpath(*parts)) == dl._path_key(
            alias.joinpath(*parts)
        )

    with dl.doc_lock(real / "docs" / "a.md"):
        assert _key_is_held(dl._path_key(alias / "docs" / "a.md"))


def test_document_symlink_keeps_its_key_across_replace(tmp_path):
    target = tmp_path / "b.md"
    target.write_bytes(b"b\n")
    link = tmp_path / "a.md"
    _symlink_or_skip(link, target)

    before = dl._path_key(link)
    assert before != dl._path_key(target)

    tmp = tmp_path / ".a.md.x.tmp"
    tmp.write_bytes(b"new\n")
    os.replace(tmp, link)  # replaces the link's own entry
    assert not link.is_symlink()
    assert dl._path_key(link) == before


def test_id_keys_and_path_keys_do_not_collide(tmp_path):
    assert dl._id_key("x") != dl._path_key("x")
    assert dl._id_key("x") != dl._path_key(tmp_path / "x")


def test_id_lock_excludes_the_same_id_only():
    with dl.id_lock("p:doc"):
        assert _key_is_held(dl._id_key("p:doc"))
        assert not _key_is_held(dl._id_key("p:other"))
    assert not _key_is_held(dl._id_key("p:doc"))


def test_hold_releases_every_key_on_an_exception(tmp_path):
    paths = [tmp_path / "a.md", tmp_path / "b.md"]
    with pytest.raises(RuntimeError):
        with dl.doc_lock(*paths), dl.id_lock("p:doc"):
            raise RuntimeError("boom")
    for key in [dl._path_key(p) for p in paths] + [dl._id_key("p:doc")]:
        assert not _key_is_held(key), key
        assert key not in dl._THREAD_LOCKS, key


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows resolves '..' lexically before following links, so "
    "the two spellings below are different entries there",
)
def test_path_key_resolves_a_symlink_before_parent_traversal(tmp_path):
    """PR #48 gate round 1, objection 1: ``alias/..`` is the parent of the
    symlink's target, not of the alias."""
    (tmp_path / "data" / "subdir").mkdir(parents=True)
    (tmp_path / "data" / "docs").mkdir()
    (tmp_path / "repo").mkdir()
    alias = tmp_path / "repo" / "alias"
    _symlink_or_skip(alias, tmp_path / "data" / "subdir", directory=True)

    through_alias = alias / ".." / "docs" / "a.md"
    direct = tmp_path / "data" / "docs" / "a.md"
    assert dl._path_key(through_alias) == dl._path_key(direct)
    assert dl._path_key(through_alias) != dl._path_key(
        tmp_path / "repo" / "docs" / "a.md"
    )


def _os_lock_is_free(key):
    """Try the OS file lock of ``key`` without blocking; release if taken.

    Probes only the OS layer, never this process's thread locks, so a
    ``False`` here can only come from another process.
    """
    directory = dl.lock_dir()
    directory.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(key.encode("utf-8")).hexdigest() + ".lock"
    fd = os.open(str(directory / name), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if sys.platform == "win32":  # pragma: no cover - platform branch
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                return False
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return True
        try:  # pragma: no cover - platform branch
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


def test_id_lock_excludes_another_process_with_disjoint_paths(tmp_path):
    """PR #48 gate round 1, objection 2: the id lock is an OS lock too.

    A spawned child holds ``doc_lock(a)`` and ``id_lock(doc)``. This
    process, whose path is ``b``, finds ``b`` free and the id contended;
    after the child releases, it takes the id lock itself.
    """
    doc_id = f"p:cross-process-{tmp_path.name}"
    a, b = tmp_path / "moved" / "a.md", tmp_path / "canonical" / "a.md"
    ctx = multiprocessing.get_context("spawn")
    held, release = ctx.Event(), ctx.Event()
    child = ctx.Process(
        target=workers.hold_id_lock_worker,
        args=(doc_id, str(a), held, release),
    )
    child.start()
    try:
        assert held.wait(60), "child never took its locks"
        assert _os_lock_is_free(dl._path_key(b))
        assert not _os_lock_is_free(dl._path_key(a))
        assert not _os_lock_is_free(dl._id_key(doc_id))
        release.set()
        child.join(timeout=60)
        assert child.exitcode == 0
        assert _os_lock_is_free(dl._id_key(doc_id))
        with dl.id_lock(doc_id):
            pass
    finally:
        release.set()
        if child.is_alive():
            child.terminate()
        child.join(timeout=10)
