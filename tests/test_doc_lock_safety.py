"""doc_lock hardening from PR #56 gate round 1 (sync stage 2).

- finding 6: the lock directory and lock files must be private (POSIX);
- finding 7: Windows lock acquisition retries contention only, and boundedly;
- finding 8: the stale-temp sweep removes exactly write_temp's own names.
"""

import errno
import os
import sys
import time
import types

import pytest

from spirrow_prismind.integrations import doc_lock as dl

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership")


@pytest.fixture
def private_tmp(tmp_path, monkeypatch):
    """Point lock_dir() at a fresh place under tmp_path."""
    directory = tmp_path / "locks"
    monkeypatch.setattr(dl, "lock_dir", lambda: directory)
    return directory


@posix_only
class TestPrivateLockDir:
    def test_new_directory_is_created_private(self, private_tmp):
        with dl.doc_lock(private_tmp.parent / "a.md"):
            pass
        assert os.stat(private_tmp).st_mode & 0o777 == 0o700
        (lock_file,) = list(private_tmp.iterdir())
        assert os.stat(lock_file).st_mode & 0o077 == 0

    def test_symlinked_directory_is_refused(self, private_tmp, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        private_tmp.symlink_to(elsewhere, target_is_directory=True)
        with pytest.raises(dl.LockDirUnsafe):
            with dl.doc_lock(tmp_path / "a.md"):
                pytest.fail("lock taken through a symlinked directory")
        assert list(elsewhere.iterdir()) == []

    def test_directory_of_another_uid_is_refused(self, private_tmp, monkeypatch):
        private_tmp.mkdir(mode=0o700)
        monkeypatch.setattr(dl.os, "geteuid", lambda: os.stat(private_tmp).st_uid + 1)
        with pytest.raises(dl.LockDirUnsafe, match="owned by uid"):
            with dl.doc_lock(private_tmp.parent / "a.md"):
                pytest.fail("lock taken in another user's directory")

    def test_own_wide_directory_is_narrowed(self, private_tmp):
        private_tmp.mkdir()
        os.chmod(private_tmp, 0o777)
        with dl.doc_lock(private_tmp.parent / "a.md"):
            pass
        assert os.stat(private_tmp).st_mode & 0o777 == 0o700

    def test_symlinked_lock_file_is_refused(self, private_tmp, tmp_path):
        target = tmp_path / "a.md"
        with dl.doc_lock(target):
            pass
        (lock_file,) = list(private_tmp.iterdir())
        lock_file.unlink()
        victim = tmp_path / "victim"
        victim.write_text("x")
        lock_file.symlink_to(victim)
        with pytest.raises(OSError):
            with dl.doc_lock(target):
                pytest.fail("lock taken through a symlinked lock file")
        assert victim.read_text() == "x"

    def test_refusal_releases_the_process_local_lock(self, private_tmp, tmp_path):
        private_tmp.symlink_to(tmp_path, target_is_directory=True)
        target = tmp_path / "a.md"
        for _ in range(2):  # a held thread lock would block the second try
            with pytest.raises(dl.LockDirUnsafe):
                with dl.doc_lock(target):
                    pass


class _FakeMsvcrt(types.SimpleNamespace):
    LK_LOCK = 1
    LK_UNLCK = 0


class TestWindowsLockRetry:
    """_win_lock, driven with a stand-in msvcrt on every platform."""

    @staticmethod
    def _fake(monkeypatch, errors):
        calls = []

        def locking(fd, mode, nbytes):
            calls.append(mode)
            if errors:
                raise errors.pop(0)

        monkeypatch.setattr(dl, "msvcrt", _FakeMsvcrt(locking=locking), raising=False)
        return calls

    def test_contention_is_retried_then_taken(self, monkeypatch, tmp_path):
        busy = OSError(errno.EDEADLK, "Resource deadlock avoided")
        calls = self._fake(monkeypatch, [busy, busy])
        fd = os.open(str(tmp_path / "f"), os.O_RDWR | os.O_CREAT)
        try:
            dl._win_lock(fd)
        finally:
            os.close(fd)
        assert len(calls) == 3

    def test_permanent_error_is_raised_at_once(self, monkeypatch, tmp_path):
        calls = self._fake(monkeypatch, [OSError(errno.EINVAL, "Invalid argument")])
        fd = os.open(str(tmp_path / "f"), os.O_RDWR | os.O_CREAT)
        try:
            with pytest.raises(OSError) as excinfo:
                dl._win_lock(fd)
        finally:
            os.close(fd)
        assert excinfo.value.errno == errno.EINVAL
        assert len(calls) == 1

    def test_contention_is_bounded(self, monkeypatch, tmp_path):
        monkeypatch.setattr(dl, "_WIN_LOCK_ATTEMPTS", 4)
        busy = [OSError(errno.EDEADLK, "busy") for _ in range(10)]
        calls = self._fake(monkeypatch, busy)
        fd = os.open(str(tmp_path / "f"), os.O_RDWR | os.O_CREAT)
        try:
            with pytest.raises(TimeoutError):
                dl._win_lock(fd)
        finally:
            os.close(fd)
        assert len(calls) == 4


class TestSweepStaleTemps:
    OLD = 7200.0

    @staticmethod
    def _make(directory, name, age):
        path = directory / name
        path.write_text("x")
        then = time.time() - age
        os.utime(path, (then, then))
        return path

    def test_only_write_temp_names_of_the_target_are_removed(self, tmp_path):
        own = self._make(tmp_path, ".report.md.0123456789abcdef.tmp", self.OLD)
        backup = self._make(tmp_path, ".report.md.backup.tmp", self.OLD)
        short = self._make(tmp_path, ".report.md.0123.tmp", self.OLD)
        upper = self._make(tmp_path, ".report.md.FEDCBA9876543210.tmp", self.OLD)
        dl.sweep_stale_temps(tmp_path, "report.md", 3600.0)
        assert not own.exists()
        assert backup.exists() and short.exists() and upper.exists()

    def test_glob_metacharacters_match_only_themselves(self, tmp_path):
        other = self._make(tmp_path, ".report1.md.0123456789abcdef.tmp", self.OLD)
        own = self._make(tmp_path, ".report[1].md.0123456789abcdef.tmp", self.OLD)
        dl.sweep_stale_temps(tmp_path, "report[1].md", 3600.0)
        assert other.exists()
        assert not own.exists()

    def test_recent_temp_is_kept(self, tmp_path):
        fresh = self._make(tmp_path, ".report.md.0123456789abcdef.tmp", 10.0)
        dl.sweep_stale_temps(tmp_path, "report.md", 3600.0)
        assert fresh.exists()

    def test_write_temp_names_are_recognised(self, tmp_path):
        tmp = dl.write_temp(tmp_path, "report.md", b"data")
        assert dl._is_temp_of(tmp.name, "report.md")
