"""PostgresMemoryBackend (memory_server_type = "postgres").

Unit tests need no database. The tests in ``TestAgainstPostgres`` run only
when ``PRISMIND_TEST_PG_HOST`` is set (CI provides a postgres service and
creates the app role and table from ``scripts/pg/001_init.sql``); they
connect as the app role, never as the superuser, so a permission mistake
in the SQL shows up here.
"""

import os
import socket
import uuid
from pathlib import Path

import pytest

from spirrow_prismind.config import Config
from spirrow_prismind.integrations.memory_client import (
    MemoryBackendError,
    MemoryClient,
)
from spirrow_prismind.integrations.postgres_backend import (
    PgPasswordFileError,
    PgSettings,
    PostgresMemoryBackend,
    read_password_file,
)

POSIX = os.name == "posix"
FALLBACK_NAME = ".prismind_memory_cache.json"


def _pw_file(tmp_path: Path, content: bytes = b"s3cret\n", mode: int = 0o600) -> Path:
    p = tmp_path / "pg_password"
    p.write_bytes(content)
    if POSIX:
        os.chmod(p, mode)
    return p


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class TestPasswordFile:
    def test_one_line_with_newline_is_read_without_it(self, tmp_path):
        assert read_password_file(str(_pw_file(tmp_path))) == "s3cret"

    @pytest.mark.parametrize(
        "content", [b"s3cret", b"\n", b"", b"a\nb\n", b"s3cret\r\n", b"\xff\n"]
    )
    def test_bad_format_is_refused(self, tmp_path, content):
        with pytest.raises(PgPasswordFileError) as e:
            read_password_file(str(_pw_file(tmp_path, content)))
        assert "s3cret" not in str(e.value)

    def test_relative_or_missing_path_is_refused(self, tmp_path):
        with pytest.raises(PgPasswordFileError):
            read_password_file("pg_password")
        with pytest.raises(PgPasswordFileError):
            read_password_file("")
        with pytest.raises(PgPasswordFileError):
            read_password_file(str(tmp_path / "absent"))

    def test_directory_is_refused(self, tmp_path):
        with pytest.raises(PgPasswordFileError):
            read_password_file(str(tmp_path))

    @pytest.mark.skipif(not POSIX, reason="symlinks and modes are POSIX here")
    def test_symlink_is_refused(self, tmp_path):
        real = _pw_file(tmp_path)
        link = tmp_path / "link"
        link.symlink_to(real)
        with pytest.raises(PgPasswordFileError):
            read_password_file(str(link))

    @pytest.mark.skipif(not POSIX, reason="file modes are POSIX here")
    @pytest.mark.parametrize("mode", [0o640, 0o644, 0o700, 0o604])
    def test_mode_outside_0600_is_refused(self, tmp_path, mode):
        with pytest.raises(PgPasswordFileError):
            read_password_file(str(_pw_file(tmp_path, mode=mode)))

    def test_backend_does_not_open_with_a_bad_password_file(self, tmp_path):
        with pytest.raises(PgPasswordFileError):
            PostgresMemoryBackend(PgSettings(password_file=str(tmp_path / "absent")))


class TestConfig:
    def test_pg_settings_are_read_from_services(self, tmp_path):
        cfg = Config._from_dict({"services": {
            "memory_server_type": "postgres",
            "memory_pg_host": "db.local",
            "memory_pg_port": "6543",
            "memory_pg_db": "pm",
            "memory_pg_user": "app",
            "memory_pg_password_file": "/srv/pw",
        }})
        assert cfg.memory_type == "postgres"
        assert cfg.memory_pg_settings == PgSettings(
            host="db.local", port=6543, dbname="pm", user="app", password_file="/srv/pw"
        )

    def test_defaults(self):
        s = Config._from_dict({}).memory_pg_settings
        assert (s.host, s.port, s.dbname, s.user, s.password_file) == (
            "127.0.0.1", 5432, "prismind", "prismind_app", ""
        )


class TestNoFileFallback:
    def test_unreachable_db_fails_and_never_touches_a_local_file(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        cache = tmp_path / FALLBACK_NAME
        cache.write_text('{"k": {"value": "from-file"}}', encoding="utf-8")
        before = cache.read_bytes()
        pw = _pw_file(tmp_path)
        client = MemoryClient(
            protocol="postgres",
            connect_timeout=1.0,
            pg_settings=PgSettings(port=_free_port(), password_file=str(pw)),
        )
        assert not client.is_available
        assert client.storage_status()["kind"] == "postgres"
        for call in (lambda: client.get("k"), lambda: client.set("k", 1),
                     lambda: client.delete("k"), lambda: client.list_keys()):
            with pytest.raises(MemoryBackendError):
                call()
        client.close()
        assert cache.read_bytes() == before
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
            [FALLBACK_NAME, pw.name]
        )

    def test_location_carries_no_password(self, tmp_path):
        b = PostgresMemoryBackend(PgSettings(password_file=str(_pw_file(tmp_path))))
        assert "s3cret" not in b.location


PG_HOST = os.environ.get("PRISMIND_TEST_PG_HOST")
needs_pg = pytest.mark.skipif(not PG_HOST, reason="PRISMIND_TEST_PG_HOST not set")


@pytest.fixture
def pg_settings(tmp_path):
    pw = _pw_file(tmp_path, (os.environ.get("PRISMIND_TEST_PG_PASSWORD", "") + "\n").encode())
    return PgSettings(
        host=PG_HOST or "127.0.0.1",
        port=int(os.environ.get("PRISMIND_TEST_PG_PORT", "5432")),
        dbname=os.environ.get("PRISMIND_TEST_PG_DB", "prismind"),
        user=os.environ.get("PRISMIND_TEST_PG_USER", "prismind_app"),
        password_file=str(pw),
    )


@pytest.fixture
def backend(pg_settings):
    b = PostgresMemoryBackend(pg_settings)
    prefix = f"test:{uuid.uuid4().hex}:"
    yield b, prefix
    for k in b.list_keys(prefix):
        b.delete(k)
    b.close()


@needs_pg
class TestAgainstPostgres:
    def test_set_get_roundtrip_keeps_created_at(self, backend):
        b, p = backend
        assert b.get(p + "a") is None
        b.set(p + "a", {"x": 1, "名前": "値"})
        first = b.get(p + "a")
        assert first.value == {"x": 1, "名前": "値"}
        b.set(p + "a", [1, 2])
        second = b.get(p + "a")
        assert second.value == [1, 2]
        assert second.created_at == first.created_at
        assert second.updated_at >= first.updated_at

    def test_json_null_and_non_ascii_key(self, backend):
        b, p = backend
        b.set(p + "ü/キー", None)
        e = b.get(p + "ü/キー")
        assert e is not None and e.value is None

    def test_delete_absent_key_succeeds(self, backend):
        b, p = backend
        assert b.delete(p + "absent").success

    def test_list_keys_prefix_and_empty_prefix(self, backend):
        b, p = backend
        for k in ("b", "a", "a%", "a_"):
            b.set(p + k, 1)
        assert b.list_keys(p + "a") == sorted([p + "a", p + "a%", p + "a_"])
        assert b.list_keys(p + "a%") == [p + "a%"]
        assert set(b.list_keys("")) >= {p + "a", p + "b"}
        assert b.list_keys(p + "zz") == []

    def test_reconnects_on_the_next_call_after_the_connection_breaks(self, backend):
        b, p = backend
        b.set(p + "k", 1)
        b._conn.close()
        assert b.get(p + "k").value == 1

    def test_app_role_cannot_run_ddl(self, backend):
        b, _ = backend
        with pytest.raises(MemoryBackendError):
            b._execute("CREATE TABLE public.should_not_exist (x int)")
        with pytest.raises(MemoryBackendError):
            b._execute("DROP TABLE public.memory_kv")


# ---- scripts/memory_copy_to_pg.py ---------------------------------------

import importlib.util  # noqa: E402
import json  # noqa: E402

_COPY = Path(__file__).resolve().parent.parent / "scripts" / "memory_copy_to_pg.py"
_spec = importlib.util.spec_from_file_location("memory_copy_to_pg", _COPY)
copy_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(copy_script)


def _store(tmp_path: Path, data: dict) -> Path:
    p = tmp_path / "store.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    if POSIX:
        os.chmod(p, 0o600)
    return p


def _config(tmp_path: Path, s: PgSettings) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(
        "[services]\n"
        'memory_server_type = "file"\n'
        f'memory_pg_host = "{s.host}"\n'
        f"memory_pg_port = {s.port}\n"
        f'memory_pg_db = "{s.dbname}"\n'
        f'memory_pg_user = "{s.user}"\n'
        f"memory_pg_password_file = {json.dumps(s.password_file)}\n",
        encoding="utf-8",
    )
    return p


SAMPLE = {
    "prismind:identity:u:alice": {"value": {"identity_name": "alice", "n": 1.0},
                                  "created_at": "2026-01-02T03:04:05",
                                  "updated_at": "2026-01-03T03:04:05"},
    "prismind:session:u:p": {"value": None},
    "prismind:thread_session:a:t": {"value": [1, "キー", True]},
    "other": {"value": "x", "created_at": "", "updated_at": ""},
}


class TestCopyScriptOffline:
    def test_counts(self):
        assert copy_script.counts(SAMPLE) == {
            "identity": 1, "session": 1, "thread_session": 1, "total": 4
        }

    def test_missing_config_fails_without_defaults(self, tmp_path, capsys):
        store = _store(tmp_path, SAMPLE)
        rc = copy_script.main(["--from-file", str(store), "--config", str(tmp_path / "no.toml")])
        assert rc == 1

    def test_unreachable_target_fails_and_prints_no_keys_or_values(self, tmp_path, capsys):
        store = _store(tmp_path, SAMPLE)
        s = PgSettings(port=_free_port(), password_file=str(_pw_file(tmp_path)))
        rc = copy_script.main(["--from-file", str(store), "--config", str(_config(tmp_path, s))])
        assert rc == 1
        out = capsys.readouterr().out
        for secret in ("alice", "キー", "prismind:identity", "s3cret"):
            assert secret not in out


@pytest.fixture
def empty_table(pg_settings):
    b = PostgresMemoryBackend(pg_settings)
    if b.list_keys():
        pytest.skip("memory_kv is not empty in the test database")
    yield b
    for k in b.list_keys():
        b.delete(k)
    b.close()


@needs_pg
class TestCopyToPostgres:
    def _run(self, tmp_path, pg_settings, data):
        store = _store(tmp_path, data)
        return copy_script.main(
            ["--from-file", str(store), "--config", str(_config(tmp_path, pg_settings))]
        )

    def test_copies_and_verifies(self, tmp_path, pg_settings, empty_table, capsys):
        assert self._run(tmp_path, pg_settings, SAMPLE) == 0
        assert empty_table.list_keys() == sorted(SAMPLE)
        e = empty_table.get("prismind:identity:u:alice")
        assert e.value == {"identity_name": "alice", "n": 1.0}
        assert e.created_at.startswith("2026-01-02")
        assert empty_table.get("prismind:session:u:p").value is None
        out = capsys.readouterr().out
        assert "alice" not in out and "result=copied-and-verified" in out

    def test_non_empty_table_is_left_alone(self, tmp_path, pg_settings, empty_table):
        empty_table.set("pre-existing", 1)
        assert self._run(tmp_path, pg_settings, SAMPLE) == 2
        assert empty_table.list_keys() == ["pre-existing"]

    def test_mismatch_rolls_back_and_can_be_rerun(
        self, tmp_path, pg_settings, empty_table, monkeypatch
    ):
        real = copy_script.read_back
        monkeypatch.setattr(
            copy_script, "read_back",
            lambda cur: {**real(cur), "other": "tampered"},
        )
        assert self._run(tmp_path, pg_settings, SAMPLE) == 1
        assert empty_table.list_keys() == []
        monkeypatch.setattr(copy_script, "read_back", real)
        assert self._run(tmp_path, pg_settings, SAMPLE) == 0

    def test_value_jsonb_cannot_hold_rolls_back(self, tmp_path, pg_settings, empty_table):
        bad = {**SAMPLE, "nul": {"value": "a\u0000b"}}
        assert self._run(tmp_path, pg_settings, bad) == 1
        assert empty_table.list_keys() == []


class TestSetupDiagnostics:
    def _tools(self, tmp_path, s: PgSettings, monkeypatch):
        from spirrow_prismind.tools import setup_tools as st

        cfg = _config(tmp_path, s)
        cfg.write_text(
            cfg.read_text(encoding="utf-8").replace('"file"', '"postgres"'), encoding="utf-8"
        )
        tools = st.SetupTools(str(cfg))
        monkeypatch.setattr(
            tools, "_check_rag_service",
            lambda *a, **k: st.ServiceStatus(name="RAG", available=True))
        monkeypatch.setattr(
            tools, "_get_rag_connection_info",
            lambda *a, **k: st.ServiceConnectionInfo(name="RAG", url=""))
        return tools

    def _memory(self, tools):
        return [s for s in tools.check_services_status(detailed=True).services
                if "Memory" in s.name]

    def test_unreachable_db_is_reported_unavailable(self, tmp_path, monkeypatch):
        s = PgSettings(port=_free_port(), password_file=str(_pw_file(tmp_path)))
        tools = self._tools(tmp_path, s, monkeypatch)
        memory = self._memory(tools)
        assert len(memory) == 1 and not memory[0].available
        assert memory[0].protocol == "postgres"
        assert "s3cret" not in memory[0].message + memory[0].url
        info = tools.get_connection_info().memory_server
        assert (info.protocol, info.status) == ("postgres", "disconnected")

    def test_bad_password_file_is_reported_unavailable(self, tmp_path, monkeypatch):
        s = PgSettings(password_file=str(tmp_path / "absent"))
        memory = self._memory(self._tools(tmp_path, s, monkeypatch))
        assert len(memory) == 1 and not memory[0].available

    @needs_pg
    def test_reachable_db_is_reported_available(self, tmp_path, pg_settings, monkeypatch):
        memory = self._memory(self._tools(tmp_path, pg_settings, monkeypatch))
        assert len(memory) == 1 and memory[0].available
        assert "キー" in memory[0].message
