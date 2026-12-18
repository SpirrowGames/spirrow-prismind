"""Phase 2a principal socket (T-prismind-session-user-from-authenticated-principal).

- ``TestValidateAllowedUid``: the allowed-uid startup rule (r12 Obj-13-1).
  Runs on every platform.
- ``TestRuntimeDir`` / ``TestStaleSocket`` / ``TestBind``: the startup
  sequence of r14 Obj-15-1 on real files. POSIX only.
- ``TestRealListener``: B18 (r5 msg-524, r6 msg-526). The production
  listener code -- the socket from ``open_principal_listener`` served by
  ``build_principal_uvicorn_server`` -- with the real ``SO_PEERCRED`` and no
  mocks. The negative case configures an allowed uid other than the test
  process's own, so the kernel-reported uid is refused although the file
  permissions let the caller connect. Linux only, and on Linux it must
  run: a root uid FAILS the test (B20) instead of skipping it.

The positive case configures the process's own uid as the allowed peer.
Production forbids that (``validate_allowed_uid``), which is why the
listener tests build ``ListenerIdentity`` directly: the uid rule and the
connection gate are separate functions, each pinned here.
"""

from __future__ import annotations

import os
import socket
import stat
import sys
import tempfile
import threading
import time

import pytest

from spirrow_prismind.principal_socket import (
    DIR_MODE,
    SOCKET_MODE,
    ListenerIdentity,
    PrincipalSocketError,
    bind_principal_socket,
    check_runtime_dir,
    clear_stale_socket,
    open_principal_listener,
    validate_allowed_uid,
)

POSIX = hasattr(os, "getuid") and sys.platform != "win32"
LINUX = sys.platform.startswith("linux")

posix_only = pytest.mark.skipif(not POSIX, reason="needs POSIX ownership and modes")


class TestValidateAllowedUid:
    @pytest.mark.parametrize("value", [None, "1001", 1001.0, True, False])
    def test_non_integer_refused(self, value):
        with pytest.raises(PrincipalSocketError):
            validate_allowed_uid(value, self_uid=500)

    @pytest.mark.parametrize("value", [0, -1])
    def test_root_or_negative_refused(self, value):
        with pytest.raises(PrincipalSocketError):
            validate_allowed_uid(value, self_uid=500)

    def test_own_uid_refused(self):
        with pytest.raises(PrincipalSocketError, match="own uid"):
            validate_allowed_uid(500, self_uid=500)

    def test_forbidden_uid_refused(self):
        with pytest.raises(PrincipalSocketError, match="forbidden"):
            validate_allowed_uid(1000, self_uid=500, forbidden_uids=[1000])

    def test_other_uid_accepted(self):
        assert validate_allowed_uid(1001, self_uid=500, forbidden_uids=[1000]) == 1001


def _short_dir() -> str:
    # AF_UNIX paths are limited to ~108 bytes; pytest's tmp_path can exceed it.
    base = "/tmp" if os.path.isdir("/tmp") else None
    return tempfile.mkdtemp(prefix="pp-", dir=base)


@pytest.fixture
def runtime_dir():
    path = _short_dir()
    os.chmod(path, DIR_MODE)
    try:
        yield path
    finally:
        for name in os.listdir(path):
            os.unlink(os.path.join(path, name))
        os.rmdir(path)


@posix_only
class TestRuntimeDir:
    def test_provisioned_dir_accepted(self, runtime_dir):
        check_runtime_dir(runtime_dir, owner_uid=os.getuid(), group_gid=os.getgid())

    def test_wrong_mode_refused(self, runtime_dir):
        os.chmod(runtime_dir, 0o750)  # setgid missing
        with pytest.raises(PrincipalSocketError, match="mode"):
            check_runtime_dir(
                runtime_dir, owner_uid=os.getuid(), group_gid=os.getgid()
            )

    def test_wrong_owner_or_group_refused(self, runtime_dir):
        with pytest.raises(PrincipalSocketError, match="owner"):
            check_runtime_dir(
                runtime_dir, owner_uid=os.getuid() + 1, group_gid=os.getgid()
            )
        with pytest.raises(PrincipalSocketError, match="group"):
            check_runtime_dir(
                runtime_dir, owner_uid=os.getuid(), group_gid=os.getgid() + 1
            )

    def test_symlink_refused(self, runtime_dir):
        link = runtime_dir + "-link"
        os.symlink(runtime_dir, link)
        try:
            with pytest.raises(PrincipalSocketError, match="not a directory"):
                check_runtime_dir(link, owner_uid=os.getuid(), group_gid=os.getgid())
        finally:
            os.unlink(link)

    def test_missing_refused(self, runtime_dir):
        with pytest.raises(PrincipalSocketError, match="unavailable"):
            check_runtime_dir(
                os.path.join(runtime_dir, "absent"),
                owner_uid=os.getuid(),
                group_gid=os.getgid(),
            )


@posix_only
class TestStaleSocket:
    def test_absent_is_fine(self, runtime_dir):
        clear_stale_socket(os.path.join(runtime_dir, "p.sock"), owner_uid=os.getuid())

    def test_own_socket_removed(self, runtime_dir):
        path = os.path.join(runtime_dir, "p.sock")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)
        s.close()
        clear_stale_socket(path, owner_uid=os.getuid())
        assert not os.path.lexists(path)

    def test_foreign_owner_socket_kept_and_refused(self, runtime_dir):
        path = os.path.join(runtime_dir, "p.sock")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)
        s.close()
        with pytest.raises(PrincipalSocketError):
            clear_stale_socket(path, owner_uid=os.getuid() + 1)
        assert os.path.lexists(path)

    def test_regular_file_kept_and_refused(self, runtime_dir):
        path = os.path.join(runtime_dir, "p.sock")
        with open(path, "w") as f:
            f.write("not a socket")
        with pytest.raises(PrincipalSocketError):
            clear_stale_socket(path, owner_uid=os.getuid())
        assert os.path.isfile(path)

    def test_symlink_kept_and_refused(self, runtime_dir):
        target = os.path.join(runtime_dir, "target")
        open(target, "w").close()
        path = os.path.join(runtime_dir, "p.sock")
        os.symlink(target, path)
        with pytest.raises(PrincipalSocketError):
            clear_stale_socket(path, owner_uid=os.getuid())
        assert os.path.islink(path)


@posix_only
class TestBind:
    def test_socket_born_0660_with_dir_group(self, runtime_dir):
        path = os.path.join(runtime_dir, "p.sock")
        sock = bind_principal_socket(
            path, owner_uid=os.getuid(), group_gid=os.getgid()
        )
        try:
            st = os.lstat(path)
            assert stat.S_ISSOCK(st.st_mode)
            assert stat.S_IMODE(st.st_mode) == SOCKET_MODE
            assert st.st_uid == os.getuid()
            assert st.st_gid == os.getgid()
        finally:
            sock.close()

    def test_umask_restored(self, runtime_dir):
        before = os.umask(0o022)
        try:
            sock = bind_principal_socket(
                os.path.join(runtime_dir, "p.sock"),
                owner_uid=os.getuid(),
                group_gid=os.getgid(),
            )
            sock.close()
            assert os.umask(0o022) == 0o022
        finally:
            os.umask(before)

    def test_mismatch_unlinks_and_refuses(self, runtime_dir):
        path = os.path.join(runtime_dir, "p.sock")
        with pytest.raises(PrincipalSocketError, match="group"):
            bind_principal_socket(
                path, owner_uid=os.getuid(), group_gid=os.getgid() + 1
            )
        assert not os.path.lexists(path)

    def test_open_listener_refuses_foreign_file(self, runtime_dir):
        path = os.path.join(runtime_dir, "p.sock")
        open(path, "w").close()
        identity = ListenerIdentity(os.getuid(), os.getgid(), os.getuid() + 1)
        with pytest.raises(PrincipalSocketError):
            open_principal_listener(runtime_dir, path, identity)
        assert os.path.isfile(path)


# === B18: the real listener ===


def _require_linux_non_root() -> None:
    if not LINUX:
        pytest.skip("SO_PEERCRED listener test runs on Linux (mandatory in Linux CI)")
    # B20 (r6 msg-526): never skip on Linux; a root uid is a failure.
    assert os.getuid() != 0, "integration test requires a non-root uid"


class _Spy:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        self.calls += 1
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"reached"})


class _Running:
    """Serve one principal listener on a background thread."""

    def __init__(self, app, sock, allowed_uid):
        import asyncio

        from spirrow_prismind.transport import build_principal_uvicorn_server

        self.server = build_principal_uvicorn_server(app, allowed_uid=allowed_uid)
        self._thread = threading.Thread(
            target=lambda: asyncio.run(self.server.serve(sockets=[sock])),
            daemon=True,
        )

    def __enter__(self):
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline:
                raise AssertionError("principal listener did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self._thread.join(timeout=10)


def _get(path: str) -> bytes:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
        c.settimeout(5)
        c.connect(path)
        try:
            c.sendall(b"GET /probe HTTP/1.1\r\nHost: prismind\r\nConnection: close\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            return b""
        chunks = []
        while True:
            try:
                chunk = c.recv(4096)
            except ConnectionResetError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)


class TestRealListener:
    def _listener(self, runtime_dir, allowed_uid):
        path = os.path.join(runtime_dir, "principal.sock")
        identity = ListenerIdentity(os.getuid(), os.getgid(), allowed_uid)
        return path, open_principal_listener(runtime_dir, path, identity)

    def test_allowed_uid_reaches_handler(self, runtime_dir):
        _require_linux_non_root()
        spy = _Spy()
        path, sock = self._listener(runtime_dir, os.getuid())
        with _Running(spy, sock, os.getuid()):
            reply = _get(path)
        assert reply.startswith(b"HTTP/1.1 200")
        assert b"reached" in reply  # body is chunk-encoded
        assert spy.calls == 1

    def test_other_uid_is_closed_before_http(self, runtime_dir):
        _require_linux_non_root()
        spy = _Spy()
        other = os.getuid() + 1
        path, sock = self._listener(runtime_dir, other)
        with _Running(spy, sock, other):
            reply = _get(path)
        # Connected (the file mode allows it), but the kernel uid is not the
        # allowed one: nothing answered at the HTTP level, handler never run.
        assert reply == b""
        assert spy.calls == 0
