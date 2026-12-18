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
from pathlib import Path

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

    def test_directory_swapped_after_the_check_is_not_used(
        self, private_tmp, monkeypatch
    ):
        """The lock file is opened relative to the checked directory's
        descriptor, so a directory renamed in after the check is unused."""
        real = dl._ensure_private_dir
        moved = private_tmp.with_name("moved")

        def check_then_swap(directory):
            fd = real(directory)
            os.rename(directory, moved)
            os.mkdir(directory, 0o700)
            return fd

        monkeypatch.setattr(dl, "_ensure_private_dir", check_then_swap)
        with dl.doc_lock(private_tmp.parent / "a.md"):
            pass
        assert len(list(moved.iterdir())) == 1
        assert list(private_tmp.iterdir()) == []

    def test_undecodable_path_bytes_are_lockable(self, private_tmp, tmp_path):
        name = os.fsdecode(b"report-\xff.md")
        with dl.doc_lock(tmp_path / name):
            pass
        tmp = dl.write_temp(tmp_path, name, b"x")
        assert dl._is_temp_of(tmp.name, name)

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


def _temp(target, suffix):
    return f".{dl._name_digest(target)}.{suffix}.tmp"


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
        own = self._make(tmp_path, _temp("report.md", "0123456789abcdef"), self.OLD)
        backup = self._make(tmp_path, ".report.md.backup.tmp", self.OLD)
        legacy = self._make(tmp_path, ".report.md.0123456789abcdef.tmp", self.OLD)
        short = self._make(tmp_path, _temp("report.md", "0123"), self.OLD)
        upper = self._make(tmp_path, _temp("report.md", "FEDCBA9876543210"), self.OLD)
        dl.sweep_stale_temps(tmp_path, "report.md", 3600.0)
        assert not own.exists()
        assert backup.exists() and legacy.exists()
        assert short.exists() and upper.exists()

    def test_glob_metacharacters_do_not_widen_the_match(self, tmp_path):
        other = self._make(tmp_path, _temp("report1.md", "0123456789abcdef"), self.OLD)
        own = self._make(tmp_path, _temp("report[1].md", "0123456789abcdef"), self.OLD)
        dl.sweep_stale_temps(tmp_path, "report[1].md", 3600.0)
        assert other.exists()
        assert not own.exists()

    def test_recent_temp_is_kept(self, tmp_path):
        fresh = self._make(tmp_path, _temp("report.md", "0123456789abcdef"), 10.0)
        dl.sweep_stale_temps(tmp_path, "report.md", 3600.0)
        assert fresh.exists()

    def test_write_temp_names_are_recognised(self, tmp_path):
        tmp = dl.write_temp(tmp_path, "report.md", b"data")
        assert dl._is_temp_of(tmp.name, "report.md")
        assert not dl._is_temp_of(tmp.name, "other.md")


class TestTempNames:
    """PR #60 gate round 1, finding 7: temp names are bounded."""

    def test_name_length_does_not_depend_on_the_target(self):
        assert len(dl.temp_name_for("a.md").encode()) == 38
        assert len(dl.temp_name_for("x" * 250 + ".md").encode()) == 38

    def test_target_at_the_component_limit_gets_a_temp_file(self, tmp_path):
        try:
            limit = os.pathconf(str(tmp_path), "PC_NAME_MAX")
        except (AttributeError, OSError, ValueError):
            limit = 255
        # A Japanese name: 3 bytes a character, as close to the limit as fits.
        stem = "文" * ((limit - len(".md")) // 3)
        target = tmp_path / f"{stem}.md"
        try:
            target.write_bytes(b"old\n")
        except OSError:
            pytest.skip("this filesystem refuses the boundary name itself")
        tmp = dl.write_temp(tmp_path, target.name, b"new\n")
        dl.replace_file(tmp, target)
        assert target.read_bytes() == b"new\n"


class TestThreadLockRegistry:
    """PR #60 gate round 1, advisory 9: no entry outlives its users."""

    def test_entries_are_removed_after_use(self, private_tmp, tmp_path):
        before = set(dl._THREAD_LOCKS)
        for i in range(20):
            with dl.doc_lock(tmp_path / f"doc{i}.md"):
                pass
        assert set(dl._THREAD_LOCKS) == before

    def test_entry_is_kept_while_another_thread_waits(self, private_tmp, tmp_path):
        """The entry counts the waiter while it waits and goes after both."""
        import threading

        path = tmp_path / "shared.md"
        key = dl._key(path)

        def second():
            with dl.doc_lock(path):
                pass

        with dl.doc_lock(path):
            t = threading.Thread(target=second)
            t.start()
            deadline = time.time() + 10
            while dl._THREAD_LOCKS[key][1] < 2 and time.time() < deadline:
                time.sleep(0.001)
            # Both callers are registered on one entry: the holder and the
            # waiter blocked on its threading.Lock.
            assert dl._THREAD_LOCKS[key][1] == 2
        t.join(timeout=10)
        assert key not in dl._THREAD_LOCKS


class TestLockDirConfig:
    """PR #60 gate round 1, finding 3: one configured lock directory."""

    def test_env_var_wins_over_tempdir(self, tmp_path, monkeypatch):
        monkeypatch.setenv(dl.LOCK_DIR_ENV, str(tmp_path / "shared"))
        assert dl.lock_dir() == tmp_path / "shared"

    def test_empty_env_var_is_refused(self, monkeypatch):
        """Set but empty is a configuration error, not "use tempdir"."""
        monkeypatch.setenv(dl.LOCK_DIR_ENV, "")
        with pytest.raises(dl.LockDirUnsafe):
            dl.lock_dir()

    def test_relative_env_var_is_refused(self, monkeypatch):
        monkeypatch.setenv(dl.LOCK_DIR_ENV, "relative/locks")
        with pytest.raises(dl.LockDirUnsafe):
            dl.lock_dir()

    def test_unset_env_var_uses_tempdir(self, monkeypatch):
        monkeypatch.delenv(dl.LOCK_DIR_ENV, raising=False)
        assert dl.lock_dir().name == "spirrow-prismind-locks"


@posix_only
class TestOwnershipCarriedOver:
    """PR #60 gate round 1, finding 5: a replacement keeps owner and group."""

    @staticmethod
    def _pretend_owner(monkeypatch, path, gid):
        real_stat = os.stat

        def fake_stat(p, *args, **kwargs):
            st = real_stat(p, *args, **kwargs)
            if os.fspath(p) == os.fspath(path):
                fields = list(st)
                fields[5] = gid  # st_gid
                return os.stat_result(fields)
            return st

        monkeypatch.setattr(dl.os, "stat", fake_stat)

    @pytest.fixture(autouse=True)
    def _no_acls(self, monkeypatch):
        """Ownership is under test here, not ACL support: enumeration
        succeeds and finds none (tests that want an ACL override it)."""
        monkeypatch.setattr(dl.os, "listxattr", lambda t: [], raising=False)

    def test_group_that_cannot_be_given_is_refused(self, tmp_path, monkeypatch):
        if os.geteuid() == 0:
            pytest.skip("root may give any group")
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"restricted\n")
        foreign = max(os.getgroups() + [os.getgid()]) + 4242
        self._pretend_owner(monkeypatch, doc, foreign)
        with pytest.raises(PermissionError, match="owner"):
            dl.write_temp(tmp_path, doc.name, b"new\n", 0o640, owner_of=doc)
        assert sorted(p.name for p in tmp_path.iterdir()) == ["doc.md"]

    def test_group_is_carried_over(self, tmp_path):
        others = [g for g in os.getgroups() if g != os.getegid()]
        if not others:
            pytest.skip("the test user is in only one group")
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"restricted\n")
        os.chown(doc, -1, others[0])
        os.chmod(doc, 0o640)
        tmp = dl.write_temp(tmp_path, doc.name, b"new\n", 0o640, owner_of=doc)
        assert os.stat(tmp).st_gid == others[0]
        assert os.stat(tmp).st_mode & 0o777 == 0o640

    @staticmethod
    def _xattrs(monkeypatch, answer):
        """listxattr stand-in: ``answer(target)`` returns names or raises."""
        monkeypatch.setattr(dl.os, "listxattr", answer, raising=False)

    def _refused(self, tmp_path, match):
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"restricted\n")
        with pytest.raises(PermissionError, match=match):
            dl.write_temp(tmp_path, doc.name, b"new\n", 0o640, owner_of=doc)
        assert sorted(p.name for p in tmp_path.iterdir()) == ["doc.md"]

    def test_document_with_acl_is_refused(self, tmp_path, monkeypatch):
        self._xattrs(monkeypatch, lambda t: [] if isinstance(t, int) else
                     ["system.posix_acl_access"])
        self._refused(tmp_path, "document carries")

    def test_inherited_default_acl_on_the_temp_is_refused(
        self, tmp_path, monkeypatch
    ):
        """Round 2 finding 1: the temp inode's own ACL (from a directory
        default ACL) is checked, on the descriptor, before fchmod."""
        self._xattrs(monkeypatch, lambda t: ["system.posix_acl_access"]
                     if isinstance(t, int) else [])
        self._refused(tmp_path, "inherited ACL")

    def test_enumeration_failure_is_refused(self, tmp_path, monkeypatch):
        """Round 2 finding 2: an error is not "no ACL"."""
        def fail(t):
            raise OSError(errno.EIO, "I/O error")

        self._xattrs(monkeypatch, fail)
        self._refused(tmp_path, "cannot check")

    def test_platform_without_listxattr_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.delattr(dl.os, "listxattr", raising=False)
        self._refused(tmp_path, "cannot check")

    def test_filesystem_without_xattrs_counts_as_no_acl(
        self, tmp_path, monkeypatch
    ):
        def unsupported(t):
            raise OSError(errno.EOPNOTSUPP, "Operation not supported")

        self._xattrs(monkeypatch, unsupported)
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"x\n")
        tmp = dl.write_temp(tmp_path, doc.name, b"new\n", 0o640, owner_of=doc)
        assert tmp.read_bytes() == b"new\n"


@posix_only
class TestPrivilegeBits:
    """setuid/setgid documents are not replaced with caller bytes."""

    @pytest.mark.parametrize("mode", [0o4755, 0o2755, 0o6644])
    def test_refused_before_any_file_exists(self, tmp_path, mode):
        with pytest.raises(PermissionError, match="setuid"):
            dl.write_temp(tmp_path, "doc.md", b"#!/bin/sh\n", mode)
        assert list(tmp_path.iterdir()) == []


class TestWindowsSecurityStubbed:
    """The Windows permission comparison, with the descriptor read stubbed.

    Runs on every platform: ``_IS_WINDOWS`` is forced on and
    ``_windows_security`` returns a chosen SDDL string per file.
    """

    INHERITED = "O:S-1-5-21-1D:AI(A;ID;FA;;;SY)(A;ID;FA;;;S-1-5-21-1)"
    PROTECTED_EMPTY = "O:S-1-5-21-1D:PAI"

    @pytest.fixture
    def windows(self, monkeypatch):
        monkeypatch.setattr(dl, "_IS_WINDOWS", True)
        table = {}

        def security(path):
            path = Path(path)
            if path.name in table:
                return table[path.name]
            return self.INHERITED  # a fresh temp file: the directory's

        monkeypatch.setattr(dl, "_windows_security", security)
        return table

    def test_protected_dacl_without_any_ace_is_refused(self, tmp_path, windows):
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"old\n")
        windows["doc.md"] = self.PROTECTED_EMPTY
        with pytest.raises(PermissionError, match="permissions"):
            dl.write_temp(tmp_path, doc.name, b"new\n", 0o644, owner_of=doc)
        assert sorted(x.name for x in tmp_path.iterdir()) == ["doc.md"]

    def test_omitting_owner_of_does_not_skip_the_check(self, tmp_path, windows):
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"old\n")
        windows["doc.md"] = self.PROTECTED_EMPTY
        with pytest.raises(PermissionError, match="permissions"):
            dl.write_temp(tmp_path, doc.name, b"new\n")
        assert sorted(x.name for x in tmp_path.iterdir()) == ["doc.md"]

    def test_equal_permissions_are_replaced(self, tmp_path, windows):
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"old\n")
        tmp = dl.write_temp(tmp_path, doc.name, b"new\n")
        dl.replace_file(tmp, doc)
        assert doc.read_bytes() == b"new\n"

    def test_a_new_document_needs_no_check(self, tmp_path, windows):
        tmp = dl.write_temp(tmp_path, "new.md", b"new\n")
        dl.replace_file(tmp, tmp_path / "new.md")
        assert (tmp_path / "new.md").read_bytes() == b"new\n"

    def test_replace_file_checks_again(self, tmp_path, windows):
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"old\n")
        tmp = dl.write_temp(tmp_path, doc.name, b"new\n")
        windows["doc.md"] = self.PROTECTED_EMPTY  # changed after the write
        with pytest.raises(PermissionError, match="permissions"):
            dl.replace_file(tmp, doc)
        assert doc.read_bytes() == b"old\n"

    @staticmethod
    def _failing_lstat(monkeypatch, name):
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if Path(path).name == name:
                raise PermissionError(errno.EACCES, "Access is denied")
            return real(path, *args, **kwargs)

        monkeypatch.setattr(dl.os, "lstat", lstat)

    def test_failed_lookup_refuses(self, tmp_path, windows, monkeypatch):
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"old\n")
        windows["doc.md"] = self.PROTECTED_EMPTY
        self._failing_lstat(monkeypatch, "doc.md")
        with pytest.raises(PermissionError, match="cannot tell"):
            dl.write_temp(tmp_path, doc.name, b"new\n")
        monkeypatch.undo()
        assert sorted(x.name for x in tmp_path.iterdir()) == ["doc.md"]

    def test_failed_lookup_refuses_the_swap(self, tmp_path, windows, monkeypatch):
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"old\n")
        tmp = dl.write_temp(tmp_path, doc.name, b"new\n")
        self._failing_lstat(monkeypatch, "doc.md")
        with pytest.raises(PermissionError, match="cannot tell"):
            dl.replace_file(tmp, doc)
        monkeypatch.undo()
        assert doc.read_bytes() == b"old\n"

    def test_permissive_owner_of_does_not_hide_the_target(self, tmp_path, windows):
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"old\n")
        windows["doc.md"] = self.PROTECTED_EMPTY
        sibling = tmp_path / "open.md"
        sibling.write_bytes(b"x\n")  # the directory's permissions
        with pytest.raises(PermissionError, match="permissions"):
            dl.write_temp(tmp_path, doc.name, b"new\n", owner_of=sibling)
        assert sorted(x.name for x in tmp_path.iterdir()) == ["doc.md", "open.md"]

    def test_restricted_owner_of_is_checked_too(self, tmp_path, windows):
        source = tmp_path / "source.md"
        source.write_bytes(b"x\n")
        windows["source.md"] = self.PROTECTED_EMPTY
        with pytest.raises(PermissionError, match="permissions"):
            dl.write_temp(tmp_path, "new.md", b"new\n", owner_of=source)
        assert sorted(x.name for x in tmp_path.iterdir()) == ["source.md"]

    def test_case_distinct_owner_of_is_checked(self, tmp_path, windows):
        # A case-sensitive directory may hold a restricted ``Report.md`` and
        # a permissive ``report.md``; Windows path equality folds case, so
        # the source must not be skipped as "the destination".
        source = tmp_path / "Report.md"
        source.write_bytes(b"secret\n")
        windows["Report.md"] = self.PROTECTED_EMPTY
        windows["report.md"] = self.INHERITED
        with pytest.raises(PermissionError, match="permissions"):
            dl.write_temp(tmp_path, "report.md", b"secret\n", owner_of=source)
        assert sorted(x.name for x in tmp_path.iterdir()) == ["Report.md"]

    def test_missing_owner_of_refuses(self, tmp_path, windows):
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"old\n")
        with pytest.raises(PermissionError, match="does not exist"):
            dl.write_temp(tmp_path, doc.name, b"new\n",
                          owner_of=tmp_path / "gone.md")
        assert sorted(x.name for x in tmp_path.iterdir()) == ["doc.md"]

    def test_each_retry_checks_again(self, tmp_path, windows, monkeypatch):
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"old\n")
        tmp = dl.write_temp(tmp_path, doc.name, b"new\n")
        calls = []

        def replace(src, dst):
            calls.append(dst)
            # A sharing error, and meanwhile the target is narrowed.
            windows["doc.md"] = self.PROTECTED_EMPTY
            raise PermissionError(errno.EACCES, "sharing violation")

        monkeypatch.setattr(dl.os, "replace", replace)
        monkeypatch.setattr(dl, "_WIN_RETRY_SLEEP", 0)
        with pytest.raises(PermissionError, match="permissions"):
            dl.replace_file(tmp, doc)
        assert len(calls) == 1  # the refusal is not retried
        monkeypatch.undo()
        assert doc.read_bytes() == b"old\n"

    def test_unreadable_permissions_refuse(self, tmp_path, monkeypatch):
        monkeypatch.setattr(dl, "_IS_WINDOWS", True)

        def fail(path):
            raise PermissionError(errno.EPERM, "cannot read the file's permissions")

        monkeypatch.setattr(dl, "_windows_security", fail)
        doc = tmp_path / "doc.md"
        doc.write_bytes(b"old\n")
        with pytest.raises(PermissionError, match="cannot read"):
            dl.write_temp(tmp_path, doc.name, b"new\n")
        assert sorted(x.name for x in tmp_path.iterdir()) == ["doc.md"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DACLs")
class TestWindowsDacl:
    """Real NTFS descriptors: only a document whose permissions equal a new
    sibling's is replaced."""

    @staticmethod
    def _icacls(path, *args):
        import subprocess

        subprocess.run(["icacls", str(path), *args], check=True,
                       capture_output=True)

    def _doc(self, directory):
        doc = directory / "doc.md"
        doc.write_bytes(b"restricted\n")
        return doc

    def test_inherited_permissions_are_replaced(self, tmp_path):
        doc = self._doc(tmp_path)
        tmp = dl.write_temp(tmp_path, doc.name, b"new\n", 0o644, owner_of=doc)
        dl.replace_file(tmp, doc)
        assert doc.read_bytes() == b"new\n"

    @pytest.mark.parametrize("owner_given", [True, False])
    def test_explicit_ace_is_refused(self, tmp_path, owner_given):
        doc = self._doc(tmp_path)
        self._icacls(doc, "/grant", os.environ["USERNAME"] + ":F")
        with pytest.raises(PermissionError, match="permissions"):
            dl.write_temp(tmp_path, doc.name, b"new\n", 0o644,
                          owner_of=doc if owner_given else None)
        assert sorted(p.name for p in tmp_path.iterdir()) == ["doc.md"]

    def test_protected_dacl_without_any_ace_is_refused(self, tmp_path):
        doc = self._doc(tmp_path)
        # Drops every inherited ACE: an empty, protected DACL.
        self._icacls(doc, "/inheritance:r")
        try:
            with pytest.raises(PermissionError, match="permissions"):
                dl.write_temp(tmp_path, doc.name, b"new\n", 0o644, owner_of=doc)
            assert sorted(p.name for p in tmp_path.iterdir()) == ["doc.md"]
        finally:
            self._icacls(doc, "/reset")

    def test_inherited_aces_from_another_directory_are_refused(self, tmp_path):
        narrow = tmp_path / "narrow"
        wide = tmp_path / "wide"
        narrow.mkdir()
        wide.mkdir()
        self._icacls(narrow, "/inheritance:r", "/grant:r",
                     os.environ["USERNAME"] + ":(OI)(CI)F")
        doc = self._doc(narrow)
        moved = wide / doc.name
        os.rename(doc, moved)  # same volume: keeps its "inherited" ACEs
        with pytest.raises(PermissionError, match="permissions"):
            dl.write_temp(wide, moved.name, b"new\n", 0o644, owner_of=moved)
        assert sorted(p.name for p in wide.iterdir()) == ["doc.md"]
