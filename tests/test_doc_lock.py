"""Lock keys and the shared acquire/release path of ``doc_lock``.

Thread T-prismind-conditional-write-and-sources-index, msg-314 (Obj-6-2,
Obj-6-4) and msg-316 (Obj-7-2).
"""

import os

import pytest

from spirrow_prismind.integrations import doc_lock as dl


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
        other = dl._thread_lock(dl._path_key(alias / "docs" / "a.md"))
        assert not other.acquire(blocking=False)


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
        assert not dl._thread_lock(dl._id_key("p:doc")).acquire(blocking=False)
        other = dl._thread_lock(dl._id_key("p:other"))
        assert other.acquire(blocking=False)
        other.release()
    probe = dl._thread_lock(dl._id_key("p:doc"))
    assert probe.acquire(blocking=False)
    probe.release()


def test_hold_releases_every_key_on_an_exception(tmp_path):
    paths = [tmp_path / "a.md", tmp_path / "b.md"]
    with pytest.raises(RuntimeError):
        with dl.doc_lock(*paths), dl.id_lock("p:doc"):
            raise RuntimeError("boom")
    for key in [dl._path_key(p) for p in paths] + [dl._id_key("p:doc")]:
        lock = dl._thread_lock(key)
        assert lock.acquire(blocking=False), key
        lock.release()
