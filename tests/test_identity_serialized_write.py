"""Serialized identity writes (T-prismind-identity-create-atomic rev6, msg-1225).

The unit tests need no database. ``TestAgainstPostgres`` runs only when
``PRISMIND_TEST_PG_HOST`` is set (CI provides the postgres service), like
``tests/test_postgres_backend.py::TestAgainstPostgres``.
"""

import json
import os
import threading
import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from spirrow_prismind.integrations.memory_client import Identity, MemoryClient
from spirrow_prismind.tools import session_tools as st
from spirrow_prismind.tools.session_tools import SessionTools
from tests.mocks import MockRAGClient

PG_HOST = os.environ.get("PRISMIND_TEST_PG_HOST")
needs_pg = pytest.mark.skipif(not PG_HOST, reason="PRISMIND_TEST_PG_HOST not set")


class _Projects:
    def get_project_config(self, project, user=None):
        return SimpleNamespace(name=project)


def _tools(memory, user="sgadmin"):
    return SessionTools(
        rag_client=MockRAGClient(), memory_client=memory,
        sheets_client=MagicMock(), project_tools=_Projects(), user_name=user,
    )


def _upsert(tools, name, user, roles=("proposer",)):
    return tools.upsert_identity(
        identity_name=name, independence_class="main-chain",
        allowed_roles=list(roles) if roles is not None else None, user=user,
    )


# ---------------------------------------------------------------- unit


class TestDecideIsPureAndSeesRequest:
    """Obj-6-1: the judgement gets the requested attributes, so two requests
    with the same name, set and existing record can be judged differently."""

    def _decide(self, allowed_roles):
        return st._decide_identity_write(
            owner="u", identity_name="Bohr", registered=[], existing=None,
            independence_class="main-chain", allowed_roles=allowed_roles,
            keep_allowed_roles=False, persona_description=None,
        )

    def test_full_request_is_written(self):
        identity, refusal = self._decide(["proposer"])
        assert refusal is None
        assert identity.identity_name == "Bohr" and identity.allowed_roles == ["proposer"]

    def test_missing_required_field_is_refused(self):
        identity, refusal = self._decide(None)
        assert identity is None
        assert refusal.success is False and "allowed_roles" in refusal.message

    def test_collision_is_refused(self):
        identity, refusal = st._decide_identity_write(
            owner="u", identity_name=" bohr ", registered=["Bohr"], existing=None,
            independence_class="main-chain", allowed_roles=["proposer"],
            keep_allowed_roles=False, persona_description=None,
        )
        assert identity is None and "Bohr" in refusal.message


class _FakeSerialBackend:
    """Records that the listing, the judgement and the write are one call."""

    kind = "postgres"
    is_available = True

    def __init__(self):
        self.data: dict = {}
        self.in_serial = False
        self.decided_inside = []

    def ensure_available(self):
        pass

    def write_identity_serialized(self, owner, prefix, key, decide):
        self.in_serial = True
        try:
            records = [v for k, v in sorted(self.data.items()) if k.startswith(prefix)]
            value, outcome = decide(records, self.data.get(key))
            self.decided_inside.append(True)
            if value is not None:
                self.data[key] = json.loads(json.dumps(value))
            return outcome
        finally:
            self.in_serial = False

    def get(self, key):  # pragma: no cover - must not be reached
        raise AssertionError("public get called during a serialized identity write")

    set = list_keys = get


def _client_with(backend):
    c = MemoryClient.__new__(MemoryClient)
    c._protocol = "postgres"
    c._backend = backend
    return c


class TestUpsertUsesSerializedPath:
    def test_write_and_refusal_go_through_one_serialized_call(self):
        b = _FakeSerialBackend()
        tools = _tools(_client_with(b))
        assert _upsert(tools, "Bohr", "u").success is True
        assert list(b.data) == ["prismind:identity:u:Bohr"]
        refused = _upsert(tools, " bohr ", "u")
        assert refused.success is False and "Bohr" in refused.message
        assert list(b.data) == ["prismind:identity:u:Bohr"]
        assert b.decided_inside == [True, True]

    def test_update_keeps_created_at(self):
        b = _FakeSerialBackend()
        tools = _tools(_client_with(b))
        first = _upsert(tools, "Bohr", "u")
        again = _upsert(tools, "Bohr", "u", roles=("naysayer",))
        assert again.success is True and again.created is False
        assert again.identity.created_at == first.identity.created_at
        assert b.data["prismind:identity:u:Bohr"]["allowed_roles"] == ["naysayer"]


# ---------------------------------------------------------------- postgres


@pytest.fixture
def pg_settings(tmp_path):
    from spirrow_prismind.integrations.postgres_backend import PgSettings

    pw = tmp_path / "pg_password"
    pw.write_bytes((os.environ.get("PRISMIND_TEST_PG_PASSWORD", "") + "\n").encode())
    if os.name == "posix":
        os.chmod(pw, 0o600)
    return PgSettings(
        host=PG_HOST or "127.0.0.1",
        port=int(os.environ.get("PRISMIND_TEST_PG_PORT", "5432")),
        dbname=os.environ.get("PRISMIND_TEST_PG_DB", "prismind"),
        user=os.environ.get("PRISMIND_TEST_PG_USER", "prismind_app"),
        password_file=str(pw),
    )


@pytest.fixture
def pg(pg_settings):
    clients = []

    def make():
        c = MemoryClient(protocol="postgres", pg_settings=pg_settings)
        clients.append(c)
        return c

    owners: list[str] = []

    def owner():
        o = f"test-{uuid.uuid4().hex}"
        owners.append(o)
        return o

    yield SimpleNamespace(make=make, owner=owner)
    cleaner = make()
    for o in owners:
        for k in cleaner.list_keys(f"prismind:identity:{o}:"):
            cleaner.delete(k)
    for c in clients:
        c.close()


def _pid(client):
    assert client.is_available  # opens the connection
    return client._backend._conn.info.backend_pid


def _paused_decide(monkeypatch, thread_name, e1, e2):
    """Make ``thread_name``'s judgement hold the lock until ``e2``."""
    real = st._decide_identity_write

    def wrapper(**kw):
        if threading.current_thread().name == thread_name:
            e1.set()
            e2.wait(timeout=30)
        return real(**kw)

    monkeypatch.setattr(st, "_decide_identity_write", wrapper)


def _wait_blocked(observer, pid, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = observer._backend._execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
            "AND pid = %s AND NOT granted",
            (pid,), fetch="one",
        )
        if row[0] > 0:
            return True
        time.sleep(0.05)
    return False


@needs_pg
class TestAgainstPostgres:
    def test_a_concurrent_other_spelling_waits_then_is_refused(self, pg, monkeypatch):
        owner = pg.owner()
        mem_a, mem_b, observer = pg.make(), pg.make(), pg.make()
        pid_b = _pid(mem_b)
        e1, e2 = threading.Event(), threading.Event()
        _paused_decide(monkeypatch, "A", e1, e2)
        results = {}
        ta = threading.Thread(
            name="A", target=lambda: results.__setitem__("a", _upsert(_tools(mem_a), "Bohr", owner)))
        tb = threading.Thread(
            name="B", target=lambda: results.__setitem__("b", _upsert(_tools(mem_b), " bohr ", owner)))
        try:
            ta.start()
            assert e1.wait(timeout=10), "A never reached its judgement"
            tb.start()
            blocked = _wait_blocked(observer, pid_b)
        finally:
            e2.set()
            ta.join(timeout=30)
            tb.join(timeout=30)
        assert blocked, "B was not observed waiting on the advisory lock"
        assert results["a"].success is True
        assert results["b"].success is False and "Bohr" in results["b"].message
        assert observer.list_keys(f"prismind:identity:{owner}:") == [
            f"prismind:identity:{owner}:Bohr"
        ]

    def test_b_existing_collision_refuses_every_name(self, pg):
        owner = pg.owner()
        mem = pg.make()
        for n in ("Bohr", "bohr"):
            mem.set(f"prismind:identity:{owner}:{n}", Identity(
                identity_name=n, user=owner, independence_class="main-chain",
            ).to_dict())
        prefix = f"prismind:identity:{owner}:"
        before = {k: mem.get(k).value for k in mem.list_keys(prefix)}
        tools = _tools(mem)
        for name in ("Bohr", "bohr", " BOHR "):
            assert _upsert(tools, name, owner).success is False
        assert {k: mem.get(k).value for k in mem.list_keys(prefix)} == before

    def test_c_failure_after_upsert_before_commit_rolls_back(self, pg, monkeypatch):
        owner = pg.owner()
        mem, observer = pg.make(), pg.make()

        def boom():
            raise RuntimeError("after upsert")

        monkeypatch.setattr(mem._backend, "_after_identity_upsert", boom)
        result = _upsert(_tools(mem), "Bohr", owner)
        assert result.success is False
        assert observer.get(f"prismind:identity:{owner}:Bohr") is None
        # the connection is usable afterwards
        monkeypatch.undo()
        assert _upsert(_tools(mem), "Bohr", owner).success is True

    def test_d_other_owner_does_not_wait(self, pg, monkeypatch):
        mem_a, mem_b, observer = pg.make(), pg.make(), pg.make()
        owner_a = pg.owner()
        owner_b = pg.owner()
        same = observer._backend._execute(
            "SELECT hashtext(%s) = hashtext(%s)", (owner_a, owner_b), fetch="one")[0]
        assert not same, "advisory lock keys collide; rerun"
        e1, e2 = threading.Event(), threading.Event()
        _paused_decide(monkeypatch, "A", e1, e2)
        results = {}
        ta = threading.Thread(
            name="A", target=lambda: results.__setitem__("a", _upsert(_tools(mem_a), "Bohr", owner_a)))
        tb = threading.Thread(
            name="B", target=lambda: results.__setitem__("b", _upsert(_tools(mem_b), "Bohr", owner_b)))
        try:
            ta.start()
            assert e1.wait(timeout=10)
            tb.start()
            tb.join(timeout=10)
            b_done_while_a_held = not tb.is_alive() and ta.is_alive()
        finally:
            e2.set()
            ta.join(timeout=30)
            tb.join(timeout=30)
        assert b_done_while_a_held
        assert results["a"].success is True and results["b"].success is True
