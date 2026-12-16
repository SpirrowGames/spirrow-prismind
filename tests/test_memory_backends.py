"""Acceptance tests for the memory backends (spirrow-prismind
T-prismind-memory-server-url-hits-mcp-proxy, PR 1).

What they pin: the file store (validation, locking, atomic and durable
writes, no in-memory copy), the fail-closed REST and MCP backends, the
absence of any implicit local-file fallback, and that a memory failure
reaches the tool caller as ``success: False``.

Tests that need ``fcntl`` or a directory fsync run on POSIX only; CI runs
on Linux. Each skip says so.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from spirrow_prismind.integrations import memory_client as mc
from spirrow_prismind.integrations.memory_client import (
    FileMemoryBackend,
    McpMemoryBackend,
    MemoryBackendError,
    MemoryClient,
    MemoryStoreError,
    MemoryWriteIndeterminateError,
    RestMemoryBackend,
    read_store_file,
)

try:
    import fcntl  # noqa: F401

    HAS_FCNTL = True
except ImportError:
    HAS_FCNTL = False

posix_only = pytest.mark.skipif(
    not HAS_FCNTL,
    reason="file mode is POSIX only (needs fcntl and a directory fsync); runs in Linux CI",
)

FALLBACK_NAME = ".prismind_memory_cache.json"


def _write_store(path: Path, data) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def store(tmp_path: Path) -> Path:
    p = _write_store(
        tmp_path / "store.json",
        {"k0": {"value": {"n": 0}, "created_at": "c", "updated_at": "u"}},
    )
    p.chmod(0o600)
    return p


DEEP = "[" * 100000 + "]" * 100000


def _run_py(code: str, *args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    monkeypatch.setattr("spirrow_prismind.integrations.retry.time.sleep", lambda s: None)


# ---------------------------------------------------------------------------
# File store: validation (any platform via read_store_file; POSIX for the backend)
# ---------------------------------------------------------------------------


class TestFileStoreValidation:
    @pytest.mark.parametrize(
        "content",
        ["null", "[]", '"text"', "3", '{"k": 1}', '{"k": {"no_value": 1}}', "{not json", ""],
    )
    def test_malformed_store_is_refused(self, tmp_path, content):
        p = tmp_path / "s.json"
        p.write_text(content, encoding="utf-8")
        with pytest.raises(MemoryStoreError):
            read_store_file(p)

    def test_missing_store_is_refused(self, tmp_path):
        with pytest.raises(MemoryStoreError, match="does not exist"):
            read_store_file(tmp_path / "absent.json")

    def test_lone_surrogate_is_refused(self, tmp_path):
        for content in ('{"k": {"value": "\\ud800"}}', '{"\\udfff": {"value": 1}}'):
            p = tmp_path / "s.json"
            p.write_text(content, encoding="utf-8")
            with pytest.raises(MemoryStoreError, match="surrogate"):
                read_store_file(p)

    @posix_only
    def test_symlink_store_is_refused(self, store):
        link = store.with_name("current.json")
        link.symlink_to(store)
        with pytest.raises(MemoryStoreError, match="symlink"):
            read_store_file(link)
        with pytest.raises(MemoryStoreError, match="symlink"):
            MemoryClient(protocol="file", file_path=str(link))

    def test_deeply_nested_store_is_a_store_error(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text('{"k": {"value": %s}}' % DEEP, encoding="utf-8")
        with pytest.raises(MemoryStoreError):
            read_store_file(p)

    def test_empty_object_is_a_valid_store(self, tmp_path):
        assert read_store_file(_write_store(tmp_path / "s.json", {})) == {}

    def test_error_message_never_quotes_a_key_or_value(self, tmp_path):
        p = _write_store(tmp_path / "s.json", {"secret-key": {"oops": "secret-value"}})
        with pytest.raises(MemoryStoreError) as ei:
            read_store_file(p)
        assert "secret" not in str(ei.value)

    def test_relative_path_is_refused(self):
        with pytest.raises(MemoryStoreError, match="absolute"):
            MemoryClient(protocol="file", file_path="relative/store.json")

    def test_no_path_is_refused(self):
        with pytest.raises(MemoryStoreError):
            MemoryClient(protocol="file")

    @posix_only
    def test_open_refuses_missing_file_and_does_not_create_it(self, tmp_path):
        p = tmp_path / "absent.json"
        with pytest.raises(MemoryStoreError):
            MemoryClient(protocol="file", file_path=str(p))
        assert not p.exists()

    @posix_only
    @pytest.mark.parametrize("content", ["null", "[]", "{broken"])
    def test_open_refuses_malformed_file(self, tmp_path, content):
        p = tmp_path / "s.json"
        p.write_text(content, encoding="utf-8")
        with pytest.raises(MemoryStoreError):
            MemoryClient(protocol="file", file_path=str(p))
        assert p.read_text(encoding="utf-8") == content

    @posix_only
    def test_every_read_revalidates(self, store):
        client = MemoryClient(protocol="file", file_path=str(store))
        store.write_text("[]", encoding="utf-8")
        with pytest.raises(MemoryStoreError):
            client.get("k0")
        with pytest.raises(MemoryStoreError):
            client.list_keys()

    @posix_only
    def test_write_onto_corrupted_store_fails_and_keeps_it(self, store):
        client = MemoryClient(protocol="file", file_path=str(store))
        store.write_text("{broken", encoding="utf-8")
        with pytest.raises(MemoryStoreError):
            client.set("k1", 1)
        assert store.read_text(encoding="utf-8") == "{broken"

    @posix_only
    def test_store_vanishing_while_running_is_an_error_not_empty(self, store):
        client = MemoryClient(protocol="file", file_path=str(store))
        store.rename(store.with_name("moved.json"))
        with pytest.raises(MemoryStoreError):
            client.get("k0")
        with pytest.raises(MemoryStoreError):
            client.set("k1", 1)
        assert not store.exists()


class TestFileModeNeedsPosix:
    def test_file_mode_refused_without_fcntl(self, store, monkeypatch):
        monkeypatch.setitem(sys.modules, "fcntl", None)
        with pytest.raises(MemoryBackendError, match="fcntl"):
            MemoryClient(protocol="file", file_path=str(store))

    def test_rest_and_mcp_load_and_start_without_fcntl(self):
        r = _run_py(
            """
            import sys
            sys.modules["fcntl"] = None
            from unittest.mock import patch
            import httpx
            from spirrow_prismind.integrations.memory_client import (
                MemoryClient, McpMemoryBackend)
            with patch.object(httpx, "get", lambda url, timeout: httpx.Response(200)):
                assert MemoryClient(protocol="rest").is_available
            with patch.object(McpMemoryBackend, "_initialize_sync", lambda self, t: None):
                MemoryClient(protocol="mcp")
            print("ok")
            """
        )
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "ok"


# ---------------------------------------------------------------------------
# File store: behaviour (POSIX)
# ---------------------------------------------------------------------------


@posix_only
class TestFileStorePosix:
    def test_round_trip_and_timestamps(self, store):
        client = MemoryClient(protocol="file", file_path=str(store))
        client.set("k1", {"a": 1})
        first = client.get("k1")
        client.set("k1", {"a": 2})
        second = client.get("k1")
        assert second.value == {"a": 2}
        assert second.created_at == first.created_at
        assert client.list_keys() == ["k0", "k1"]
        assert client.list_keys("k1") == ["k1"]
        client.delete("k1")
        assert client.get("k1") is None
        assert read_store_file(store).keys() == {"k0"}

    def test_existing_reader_sees_another_process_write(self, store):
        reader = MemoryClient(protocol="file", file_path=str(store))
        assert reader.get("k1") is None
        r = _run_py(
            """
            import sys
            from spirrow_prismind.integrations.memory_client import MemoryClient
            MemoryClient(protocol="file", file_path=sys.argv[1]).set("k1", "from-child")
            """,
            str(store),
        )
        assert r.returncode == 0, r.stderr
        assert reader.get("k1").value == "from-child"
        assert "k1" in reader.list_keys()

    def test_concurrent_processes_keep_every_update(self, store):
        code = """
            import sys
            from spirrow_prismind.integrations.memory_client import MemoryClient
            c = MemoryClient(protocol="file", file_path=sys.argv[1])
            for i in range(25):
                c.set(f"p{sys.argv[2]}:{i}", i)
            """
        procs = [
            subprocess.Popen([sys.executable, "-c", textwrap.dedent(code), str(store), str(n)],
                             stderr=subprocess.PIPE, text=True)
            for n in range(4)
        ]
        for p in procs:
            _, err = p.communicate(timeout=120)
            assert p.returncode == 0, err
        keys = set(read_store_file(store))
        assert keys == {"k0"} | {f"p{n}:{i}" for n in range(4) for i in range(25)}

    def test_close_of_a_stale_client_writes_nothing(self, store):
        stale = MemoryClient(protocol="file", file_path=str(store))
        stale.get("k0")
        MemoryClient(protocol="file", file_path=str(store)).set("k1", "newer")
        before = store.read_bytes()
        stale.close()
        with stale:
            pass
        assert store.read_bytes() == before
        assert read_store_file(store)["k1"]["value"] == "newer"

    def test_lock_file_is_fixed_while_store_is_replaced(self, store):
        client = MemoryClient(protocol="file", file_path=str(store))
        client.set("k1", 1)
        lock = store.with_name(store.name + ".lock")
        lock_ino, store_ino = lock.stat().st_ino, store.stat().st_ino
        client.set("k2", 2)
        assert lock.stat().st_ino == lock_ino
        assert store.stat().st_ino != store_ino

    def test_write_failure_before_replace_leaves_store_unchanged(self, store, monkeypatch):
        client = MemoryClient(protocol="file", file_path=str(store))
        before = store.read_bytes()

        def failing_fsync(fd):
            raise OSError(5, "injected")

        monkeypatch.setattr(mc.os, "fsync", failing_fsync)
        with pytest.raises(MemoryBackendError) as ei:
            client.set("k1", 1)
        assert not isinstance(ei.value, MemoryWriteIndeterminateError)
        assert store.read_bytes() == before
        assert [p.name for p in store.parent.iterdir() if p.name.endswith(".tmp")] == []

    def test_unserialisable_value_fails_without_touching_store(self, store):
        client = MemoryClient(protocol="file", file_path=str(store))
        before = store.read_bytes()
        with pytest.raises(MemoryBackendError):
            client.set("k1", object())
        assert store.read_bytes() == before

    def test_store_moved_during_write_is_not_recreated(self, store, monkeypatch):
        client = MemoryClient(protocol="file", file_path=str(store))
        backend = client._backend
        real_read = backend._read
        moved = store.with_name("moved.json")

        def read_then_move():
            data = real_read()
            store.rename(moved)
            return data

        monkeypatch.setattr(backend, "_read", read_then_move)
        with pytest.raises(MemoryStoreError, match="disappeared"):
            client.set("k1", 1)
        assert not store.exists()
        assert read_store_file(moved).keys() == {"k0"}
        assert [p.name for p in store.parent.iterdir() if p.name.endswith(".tmp")] == []

    def test_symlink_swapped_in_after_open_is_refused_on_write(self, store, tmp_path):
        client = MemoryClient(protocol="file", file_path=str(store))
        real = tmp_path / "real.json"
        store.rename(real)
        store.symlink_to(real)
        with pytest.raises(MemoryStoreError, match="symlink"):
            client.set("k1", 1)
        assert store.is_symlink()

    def test_lock_failure_is_a_backend_error(self, store, monkeypatch):
        import errno

        client = MemoryClient(protocol="file", file_path=str(store))
        before = store.read_bytes()

        def no_locks(fd, op):
            raise OSError(errno.ENOLCK, "No locks available")

        monkeypatch.setattr(client._backend._fcntl, "flock", no_locks)
        for call in (lambda: client.set("k1", 1), lambda: client.delete("k0")):
            with pytest.raises(MemoryBackendError, match="cannot lock"):
                call()
        assert store.read_bytes() == before

    @pytest.mark.parametrize("mode", [0o600, 0o400])
    def test_owner_and_mode_are_kept(self, store, mode):
        os.chmod(store, mode)
        st = store.stat()
        client = MemoryClient(protocol="file", file_path=str(store))
        os.chmod(store, 0o600)
        client.set("k1", 1)
        os.chmod(store, mode)
        client.set("k2", 2)
        after = store.stat()
        assert (after.st_mode & 0o7777, after.st_uid, after.st_gid) == (
            mode, st.st_uid, st.st_gid)

    @pytest.mark.parametrize(
        "mode",
        [0o640, 0o604, 0o660, 0o700, 0o500, 0o4600, 0o2600, 0o1600],
    )
    def test_mode_outside_0600_is_refused(self, store, mode):
        os.chmod(store, mode)
        if store.stat().st_mode & 0o7777 != mode:
            pytest.skip(f"this filesystem does not keep mode {oct(mode)}")
        with pytest.raises(MemoryStoreError, match="owner-only"):
            MemoryClient(protocol="file", file_path=str(store))
        assert "owner-only" in mc.file_store_problem(str(store))
        os.chmod(store, 0o600)
        client = MemoryClient(protocol="file", file_path=str(store))
        os.chmod(store, mode)
        before = store.read_bytes()
        assert not client.is_available
        with pytest.raises(MemoryStoreError, match="owner-only"):
            client.set("k1", 1)
        assert store.read_bytes() == before

    def test_default_acl_grants_nothing_to_the_replacement(self, tmp_path):
        import shutil

        if not shutil.which("setfacl"):
            pytest.skip("setfacl is not installed")
        d = tmp_path / "acl"
        d.mkdir()
        r = subprocess.run(["setfacl", "-d", "-m", "u:nobody:r", str(d)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            pytest.skip(f"filesystem does not take a default ACL: {r.stderr.strip()}")
        p = _write_store(d / "store.json", {"k0": {"value": 0}})
        subprocess.run(["setfacl", "-b", str(p)], check=True)
        p.chmod(0o600)
        MemoryClient(protocol="file", file_path=str(p)).set("k1", 1)
        # The group bits of a file with an ACL are its ACL mask: zero means
        # the inherited named-user entry grants nothing.
        assert p.stat().st_mode & 0o077 == 0

    def test_deeply_nested_value_is_refused_and_store_kept(self, store):
        client = MemoryClient(protocol="file", file_path=str(store))
        before = store.read_bytes()
        deep: list = []
        for _ in range(3000):
            deep = [deep]
        with pytest.raises(MemoryBackendError):
            client.set("k1", deep)
        assert store.read_bytes() == before

    def test_owner_change_failure_leaves_store_unchanged(self, store, monkeypatch):
        client = MemoryClient(protocol="file", file_path=str(store))
        before = store.read_bytes()

        def refuse(fd, uid, gid):
            raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(mc.os, "fchown", refuse)
        with pytest.raises(MemoryBackendError) as ei:
            client.set("k1", 1)
        assert not isinstance(ei.value, MemoryWriteIndeterminateError)
        assert store.read_bytes() == before
        assert [p.name for p in store.parent.iterdir() if p.name.endswith(".tmp")] == []

    def test_surrogate_value_is_refused_and_store_kept(self, store):
        client = MemoryClient(protocol="file", file_path=str(store))
        before = store.read_bytes()
        with pytest.raises(MemoryBackendError):
            client.set("k1", "\ud800")
        assert store.read_bytes() == before

    def test_dir_sync_failure_is_indeterminate_and_visible(self, store, monkeypatch):
        client = MemoryClient(protocol="file", file_path=str(store))

        def failing_dir_sync(directory):
            raise OSError(5, "injected")

        monkeypatch.setattr(FileMemoryBackend, "_fsync_dir", staticmethod(failing_dir_sync))
        with pytest.raises(MemoryWriteIndeterminateError):
            client.set("k1", "maybe")
        r = _run_py(
            """
            import sys
            from spirrow_prismind.integrations.memory_client import MemoryClient
            print(MemoryClient(protocol="file", file_path=sys.argv[1]).get("k1").value)
            """,
            str(store),
        )
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "maybe"

    @pytest.mark.parametrize(
        "stage, expected", [("before_replace", None), ("after_replace", "new")]
    )
    def test_kill_around_replace_leaves_a_readable_store(self, store, stage, expected):
        r = _run_py(
            """
            import os, signal, sys
            from spirrow_prismind.integrations.memory_client import MemoryClient
            c = MemoryClient(protocol="file", file_path=sys.argv[1])
            real_replace = os.replace
            def replace(src, dst):
                if sys.argv[2] == "before_replace":
                    os.kill(os.getpid(), signal.SIGKILL)
                real_replace(src, dst)
                os.kill(os.getpid(), signal.SIGKILL)
            os.replace = replace
            c.set("k1", "new")
            """,
            str(store),
            stage,
        )
        assert r.returncode == -9
        client = MemoryClient(protocol="file", file_path=str(store))
        got = client.get("k1")
        assert (got.value if got else None) == expected
        assert client.get("k0").value == {"n": 0}


# ---------------------------------------------------------------------------
# REST: fail-closed
# ---------------------------------------------------------------------------


def _rest(monkeypatch, handler, health=200) -> RestMemoryBackend:
    monkeypatch.setattr(httpx, "get", lambda url, timeout: httpx.Response(health))
    backend = RestMemoryBackend(base_url="http://memory.test")
    backend._client = httpx.Client(transport=httpx.MockTransport(handler))
    return backend


class TestRestFailClosed:
    @pytest.mark.parametrize("health", [404, 500, 302])
    def test_non_2xx_health_is_unavailable(self, monkeypatch, health):
        backend = _rest(monkeypatch, lambda req: httpx.Response(200, json={}), health)
        assert not backend.is_available
        with pytest.raises(MemoryBackendError):
            backend.get("k")

    @pytest.mark.parametrize("op", ["get", "set", "delete", "list"])
    def test_404_is_an_error_for_every_operation(self, monkeypatch, op):
        backend = _rest(monkeypatch, lambda req: httpx.Response(404))
        call = {
            "get": lambda: backend.get("k"),
            "set": lambda: backend.set("k", 1),
            "delete": lambda: backend.delete("k"),
            "list": lambda: backend.list_keys("p"),
        }[op]
        with pytest.raises(MemoryBackendError, match="404"):
            call()

    @pytest.mark.parametrize(
        "exc", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")]
    )
    def test_transport_failure_is_an_error(self, monkeypatch, exc):
        def handler(req):
            raise exc

        backend = _rest(monkeypatch, handler)
        with pytest.raises(MemoryBackendError):
            backend.set("k", 1)
        with pytest.raises(MemoryBackendError):
            backend.get("k")

    def test_unreachable_health_is_unavailable(self, monkeypatch):
        def refuse(url, timeout):
            raise httpx.ConnectError("refused")

        monkeypatch.setattr(httpx, "get", refuse)
        assert not RestMemoryBackend(base_url="http://memory.test").is_available

    @pytest.mark.parametrize(
        "response",
        [httpx.Response(200, content=b"<html>"), httpx.Response(200, json=[1]),
         httpx.Response(200, json={"no": "value"})],
    )
    def test_unexpected_get_body_is_an_error(self, monkeypatch, response):
        backend = _rest(monkeypatch, lambda req: response)
        with pytest.raises(MemoryBackendError):
            backend.get("k")

    @pytest.mark.parametrize(
        "response",
        [httpx.Response(200, json={"success": False}),
         httpx.Response(200, json={"error": "write refused"}),
         httpx.Response(200, json={"error": ""}),
         httpx.Response(200, json={"error": None}),
         httpx.Response(200, json={"error": {}}),
         httpx.Response(200, json={"success": True, "error": None}),
         httpx.Response(200, json={"success": "yes"}),
         httpx.Response(200, json=[1])],
    )
    @pytest.mark.parametrize("op", ["set", "delete"])
    def test_negative_write_ack_is_an_error(self, monkeypatch, response, op):
        backend = _rest(monkeypatch, lambda req: response)
        call = (lambda: backend.set("k", 1)) if op == "set" else (lambda: backend.delete("k"))
        with pytest.raises(MemoryBackendError):
            call()

    @pytest.mark.parametrize(
        "response",
        [httpx.Response(204), httpx.Response(200, json={}),
         httpx.Response(200, json={"success": True})],
    )
    def test_empty_or_positive_write_ack_is_success(self, monkeypatch, response):
        backend = _rest(monkeypatch, lambda req: response)
        assert backend.set("k", 1).success
        assert backend.delete("k").success

    def test_listing_without_keys_is_an_error(self, monkeypatch):
        backend = _rest(monkeypatch, lambda req: httpx.Response(200, json={}))
        with pytest.raises(MemoryBackendError):
            backend.list_keys()

    def test_2xx_answers_are_read(self, monkeypatch):
        def handler(req):
            if req.url.path == "/memory":
                return httpx.Response(200, json={"keys": ["a", "b"]})
            return httpx.Response(200, json={"value": {"x": 1}, "created_at": "c"})

        backend = _rest(monkeypatch, handler)
        assert backend.get("a").value == {"x": 1}
        assert backend.list_keys() == ["a", "b"]
        assert backend.set("a", 1).success
        assert backend.delete("a").success


# ---------------------------------------------------------------------------
# MCP: fail-closed
# ---------------------------------------------------------------------------


def _mcp(tools, call_tool) -> McpMemoryBackend:
    backend = McpMemoryBackend.__new__(McpMemoryBackend)
    backend.base_url = backend.sse_url = "http://memory.test/sse"
    backend._available = True
    backend._tools = {t: "" for t in tools}
    backend._loop = asyncio.new_event_loop()
    backend._session_context = backend._streams_context = None

    async def _call(name, args):
        return call_tool(name, args)

    backend._session = SimpleNamespace(call_tool=_call)
    return backend


def _text(text, is_error=False):
    return SimpleNamespace(content=[SimpleNamespace(text=text)], isError=is_error)


ALL_TOOLS = ["memory_get", "memory_set", "memory_delete", "memory_list"]


class TestMcpFailClosed:
    def test_explicit_found_false_is_absent(self):
        backend = _mcp(ALL_TOOLS, lambda n, a: _text('{"found": false}'))
        assert backend.get("k") is None

    def test_found_true_is_read(self):
        backend = _mcp(ALL_TOOLS, lambda n, a: _text('{"found": true, "value": 3}'))
        assert backend.get("k").value == 3

    @pytest.mark.parametrize(
        "result",
        [_text('{"value": 3}'), _text("raw text"), _text("[1]"),
         _text('{"found": true}', is_error=True), SimpleNamespace(content=[], isError=False)],
    )
    def test_malformed_or_error_get_is_an_error(self, result):
        backend = _mcp(ALL_TOOLS, lambda n, a: result)
        with pytest.raises(MemoryBackendError):
            backend.get("k")

    def test_found_true_needs_value(self):
        backend = _mcp(ALL_TOOLS, lambda n, a: _text('{"found": true}'))
        with pytest.raises(MemoryBackendError, match="no 'value'"):
            backend.get("k")

    def test_found_true_with_explicit_null_is_a_stored_null(self):
        backend = _mcp(ALL_TOOLS, lambda n, a: _text('{"found": true, "value": null}'))
        assert backend.get("k").value is None

    @pytest.mark.parametrize(
        "text", ['{"success": false, "error": "write refused"}', "ok", "{}", '{"success": 1}'])
    def test_write_without_positive_ack_is_an_error(self, text):
        backend = _mcp(ALL_TOOLS, lambda n, a: _text(text))
        with pytest.raises(MemoryBackendError):
            backend.set("k", 1)
        with pytest.raises(MemoryBackendError):
            backend.delete("k")

    def test_write_with_positive_ack_is_success(self):
        backend = _mcp(ALL_TOOLS, lambda n, a: _text('{"success": true}'))
        assert backend.set("k", 1).success
        assert backend.delete("k").success

    def test_tool_error_on_write_is_an_error(self):
        backend = _mcp(ALL_TOOLS, lambda n, a: _text("boom", is_error=True))
        with pytest.raises(MemoryBackendError):
            backend.set("k", 1)
        with pytest.raises(MemoryBackendError):
            backend.delete("k")

    def test_connection_failure_is_an_error(self):
        def broken(name, args):
            raise ConnectionError("gone")

        backend = _mcp(ALL_TOOLS, broken)
        for call in (lambda: backend.get("k"), lambda: backend.set("k", 1),
                     lambda: backend.delete("k"), lambda: backend.list_keys()):
            with pytest.raises(MemoryBackendError):
                call()

    def test_unconnected_backend_is_an_error(self):
        backend = _mcp(ALL_TOOLS, lambda n, a: _text('{"found": false}'))
        backend._available = False
        with pytest.raises(MemoryBackendError):
            backend.get("k")

    def test_missing_tool_is_an_error(self):
        backend = _mcp([], lambda n, a: _text("{}"))
        for call in (lambda: backend.get("k"), lambda: backend.set("k", 1),
                     lambda: backend.delete("k"), lambda: backend.list_keys()):
            with pytest.raises(MemoryBackendError, match="no '"):
                call()

    def test_listing_without_keys_is_an_error(self):
        backend = _mcp(ALL_TOOLS, lambda n, a: _text('{"items": []}'))
        with pytest.raises(MemoryBackendError):
            backend.list_keys()


# ---------------------------------------------------------------------------
# No implicit fallback to a local file
# ---------------------------------------------------------------------------


class TestNoImplicitFileFallback:
    def _seed_cwd_cache(self, tmp_path, monkeypatch) -> Path:
        monkeypatch.chdir(tmp_path)
        return _write_store(tmp_path / FALLBACK_NAME, {"k": {"value": "from-file"}})

    def test_rest_unreachable_never_reads_or_writes_local_file(self, tmp_path, monkeypatch):
        cache = self._seed_cwd_cache(tmp_path, monkeypatch)
        before = cache.read_bytes()
        monkeypatch.setattr(httpx, "get", lambda url, timeout: httpx.Response(404))
        client = MemoryClient(protocol="rest", base_url="http://memory.test")
        assert not client.is_available
        for call in (lambda: client.get("k"), lambda: client.set("k", 1),
                     lambda: client.delete("k"), lambda: client.list_keys()):
            with pytest.raises(MemoryBackendError):
                call()
        client.close()
        assert cache.read_bytes() == before

    def test_rest_mode_creates_no_local_file(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(httpx, "get", lambda url, timeout: httpx.Response(200))
        client = MemoryClient(protocol="rest", base_url="http://memory.test")
        client._backend._client = httpx.Client(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))
        )
        client.set("k", 1)
        client.close()
        assert list(tmp_path.iterdir()) == []

    def test_mcp_unavailable_never_reads_or_writes_local_file(self, tmp_path, monkeypatch):
        cache = self._seed_cwd_cache(tmp_path, monkeypatch)
        before = cache.read_bytes()
        monkeypatch.setattr(McpMemoryBackend, "_initialize_sync", lambda self, t: None)
        client = MemoryClient(protocol="mcp", base_url="http://memory.test")
        assert not client.is_available
        for call in (lambda: client.get("k"), lambda: client.set("k", 1),
                     lambda: client.list_keys()):
            with pytest.raises(MemoryBackendError):
                call()
        client.close()
        assert cache.read_bytes() == before
        assert sorted(p.name for p in tmp_path.iterdir()) == [FALLBACK_NAME]

    def test_storage_status_names_the_backend_in_use(self, monkeypatch):
        monkeypatch.setattr(httpx, "get", lambda url, timeout: httpx.Response(404))
        status = MemoryClient(protocol="rest", base_url="http://memory.test").storage_status()
        assert status == {"kind": "rest", "location": "http://memory.test", "available": False}


# ---------------------------------------------------------------------------
# The failure reaches the tool caller
# ---------------------------------------------------------------------------


class TestToolDispatchSurfacesFailure:
    def _server(self, monkeypatch):
        from spirrow_prismind.server import PrismindServer
        from spirrow_prismind.tools.session_tools import SessionTools

        monkeypatch.setattr(httpx, "get", lambda url, timeout: httpx.Response(404))
        memory = MemoryClient(protocol="rest", base_url="http://memory.test")
        server = PrismindServer()
        server._initialized = True
        server._project_tools = MagicMock()
        server._session_tools = SessionTools(
            rag_client=MagicMock(),
            memory_client=memory,
            sheets_client=MagicMock(),
            project_tools=MagicMock(),
            user_name="u",
        )
        return server

    def _call(self, server, name, args) -> dict:
        out = asyncio.run(server._handle_tool_call(name, args))
        return json.loads(out[0].text)

    def test_get_identity_reports_failure_not_absence(self, monkeypatch):
        server = self._server(monkeypatch)
        result = self._call(server, "get_identity", {"identity_name": "Bohr"})
        assert result["success"] is False

    def test_upsert_identity_reports_failure(self, monkeypatch):
        server = self._server(monkeypatch)
        result = self._call(
            server,
            "upsert_identity",
            {"identity_name": "Bohr", "independence_class": "main-chain",
             "allowed_roles": ["proposer"]},
        )
        assert result["success"] is False


# ---------------------------------------------------------------------------
# Live availability, setup diagnostics, config and server start-up in file mode.
# These open the store but never lock it, so a stand-in fcntl lets them run
# on every platform.
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_fcntl(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "fcntl", SimpleNamespace(LOCK_EX=2, flock=lambda fd, op: None)
    )


@pytest.mark.parametrize("raised", [None, PermissionError])
def test_open_translates_metadata_failure_after_validation(
    store, fake_fcntl, monkeypatch, raised
):
    """The store vanishing (or stat failing) between validation and the
    permission check raises MemoryStoreError, not a raw OSError."""
    real_load = mc.load_store_file
    real_stat = os.stat

    def load_then_vanish(path):
        result = real_load(path)
        if raised is None:
            os.remove(path)
        return result

    def failing_stat(path, *a, **kw):
        if raised is not None and Path(path) == store:
            raise raised("injected")
        return real_stat(path, *a, **kw)

    monkeypatch.setattr(mc, "load_store_file", load_then_vanish)
    monkeypatch.setattr(mc.os, "stat", failing_stat)
    expected = "does not exist" if raised is None else "unreadable"
    with pytest.raises(MemoryStoreError, match=expected):
        mc.FileMemoryBackend(str(store))
    if raised is None:
        _write_store(store, {"k0": {"value": 0}}).chmod(0o600)
    problem, count = mc.check_file_store(str(store))
    assert count == 0 and expected in problem


def _config(tmp_path: Path, store_path: str) -> Path:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[services]\n"
        'memory_server_type = "file"\n'
        f"memory_file_path = {json.dumps(store_path)}\n"
        'memory_server_url = "http://memory.must-not-be-contacted"\n',
        encoding="utf-8",
    )
    return cfg


class TestFileAvailabilityIsLive:
    def test_availability_follows_the_file(self, store, fake_fcntl):
        client = MemoryClient(protocol="file", file_path=str(store))
        assert client.is_available
        assert client.storage_status()["available"] is True
        store.write_text("[]", encoding="utf-8")
        assert not client.is_available
        assert client.storage_status()["available"] is False
        assert mc.file_store_problem(str(store)) is not None
        store.unlink()
        assert not client.is_available
        with pytest.raises(MemoryStoreError, match="does not exist"):
            client.get("k0")

    def test_problem_is_none_for_a_good_store(self, store, fake_fcntl):
        assert mc.file_store_problem(str(store)) is None
        assert mc.check_file_store(str(store)) == (None, 1)

    def test_deeply_nested_store_is_reported_not_raised(self, store, fake_fcntl):
        client = MemoryClient(protocol="file", file_path=str(store))
        store.write_text('{"k": {"value": %s}}' % DEEP, encoding="utf-8")
        assert not client.is_available
        assert mc.check_file_store(str(store))[0] is not None
        with pytest.raises(MemoryStoreError):
            client.get("k")

    def test_problem_without_fcntl(self, store, monkeypatch):
        monkeypatch.setitem(sys.modules, "fcntl", None)
        assert "fcntl" in mc.file_store_problem(str(store))


class TestConfigFileMode:
    def test_toml_loads_file_mode(self, tmp_path):
        from spirrow_prismind.config import load_config

        path = str(tmp_path / "store.json")
        config = load_config(_config(tmp_path, path))
        assert config.memory_type == "file"
        assert config.memory_file_path == path
        assert config.validate() == []

    def test_relative_path_fails_validation(self, tmp_path):
        from spirrow_prismind.config import load_config

        config = load_config(_config(tmp_path, "store.json"))
        assert any("absolute" in e for e in config.validate())


class TestSetupDiagnosticsFileMode:
    def _tools(self, tmp_path, store_path, monkeypatch):
        from spirrow_prismind.tools import setup_tools as st

        def no_network(*a, **k):
            raise AssertionError("file mode must not contact a memory server")

        monkeypatch.setattr(st.httpx, "get", no_network)
        monkeypatch.setattr(st.httpx, "stream", no_network)
        tools = st.SetupTools(str(_config(tmp_path, store_path)))
        monkeypatch.setattr(
            tools, "_check_rag_service",
            lambda *a, **k: st.ServiceStatus(name="RAG", available=True))
        monkeypatch.setattr(
            tools, "_get_rag_connection_info",
            lambda *a, **k: st.ServiceConnectionInfo(name="RAG", url=""))
        return tools

    def test_good_store_is_reported_available(self, tmp_path, store, fake_fcntl, monkeypatch):
        tools = self._tools(tmp_path, str(store), monkeypatch)
        memory = [s for s in tools.check_services_status(detailed=True).services
                  if "Memory" in s.name]
        assert len(memory) == 1 and memory[0].available and memory[0].protocol == "file"
        info = tools.get_connection_info().memory_server
        assert (info.protocol, info.status) == ("file", "connected")

    def test_bad_store_is_reported_unavailable(self, tmp_path, fake_fcntl, monkeypatch):
        tools = self._tools(tmp_path, str(tmp_path / "absent.json"), monkeypatch)
        memory = [s for s in tools.check_services_status().services if "Memory" in s.name]
        assert len(memory) == 1 and not memory[0].available
        assert tools.get_connection_info().memory_server.status == "disconnected"


class TestServerStartupFileMode:
    def _start(self, tmp_path, store_path, monkeypatch):
        from spirrow_prismind import server as srv

        monkeypatch.setenv("PRISMIND_CONFIG", str(_config(tmp_path, store_path)))
        monkeypatch.setattr(srv, "RAGClient", MagicMock())
        monkeypatch.setattr(srv.PrismindServer, "_load_google_credentials", lambda self: None)
        server = srv.PrismindServer()
        asyncio.run(server._do_initialization())
        return server

    def test_valid_store_starts_in_file_mode(self, tmp_path, store, fake_fcntl, monkeypatch):
        server = self._start(tmp_path, str(store), monkeypatch)
        assert server._memory_client.storage_status() == {
            "kind": "file", "location": str(store), "available": True}

    @pytest.mark.parametrize("content", [None, "[]", "{broken"])
    def test_missing_or_malformed_store_stops_startup(
            self, tmp_path, fake_fcntl, monkeypatch, content):
        p = tmp_path / "store.json"
        if content is not None:
            p.write_text(content, encoding="utf-8")
        with pytest.raises(MemoryStoreError):
            self._start(tmp_path, str(p), monkeypatch)
        if content is None:
            assert not p.exists()
