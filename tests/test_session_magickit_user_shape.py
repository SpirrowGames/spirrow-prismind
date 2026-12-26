"""Session save / resume in the shape Magickit sends (ruling msg-1123).

Magickit fills ``user`` with ``get_current_user()`` of its own host (an
e-mail address, not the caller), and passes ``author``. With F1 (PR #49) the
legacy network app refused those session writes ("does not match the user
this write acts for") and ``start_session(author=Bohr)`` read an empty
partition (``partition_not_found``). The ruling withdrew F1: on the legacy
app the four session tools ignore the supplied ``user`` and act for the
server-resolved user, as before F1 (a write resolves ``self._current_user``
first, then the configured ``user_name``). In these fixtures no other
session is current, so the expected partition is the configured default.

Every call goes through ``PrismindServer._handle_tool_call`` with the
legacy ``CallAuth`` (the default), so the dispatcher line is exercised. The
storage location is checked independently of the read path: in the store
itself and through a read that omits ``user``.
"""

import asyncio
import json
from unittest.mock import MagicMock

import pytest

from spirrow_prismind.integrations.memory_client import Identity, SessionState
from spirrow_prismind.server import PrismindServer
from spirrow_prismind.tools.session_tools import SessionTools
from tests.mocks import MockMemoryClient, MockRAGClient
from tests.test_session_thread_partition import FakeProjectTools

PROJECT = "proj"
DEFAULT_USER = "configured-default"  # the configured user_name; no literal sgadmin
MAGICKIT_USER = "someone@example.com"
AUTHOR = "Bohr"


def _key(user: str) -> str:
    return f"prismind:session:{PROJECT}:{user}:{AUTHOR}"


def _stored(store: MockMemoryClient, user: str):
    entry = store._storage.get(_key(user))
    return None if entry is None else entry.value


@pytest.fixture
def store():
    s = MockMemoryClient()
    s.set_current_project(DEFAULT_USER, PROJECT)
    s.save_identity(Identity(
        identity_name=AUTHOR, user=DEFAULT_USER, independence_class="main-chain",
    ))
    return s


@pytest.fixture
def server(store):
    tools = SessionTools(
        rag_client=MockRAGClient(),
        memory_client=store,
        sheets_client=MagicMock(),
        project_tools=FakeProjectTools(),
        user_name=DEFAULT_USER,
    )
    srv = PrismindServer()
    srv._initialized = True
    srv._project_tools = tools.project_tools
    srv._session_tools = tools
    return srv


def call(srv: PrismindServer, name: str, args: dict) -> dict:
    out = asyncio.run(srv._handle_tool_call(name, args))
    return json.loads(out[0].text)


def _magickit(args: dict) -> dict:
    return {"project": PROJECT, "author": AUTHOR, "user": MAGICKIT_USER, **args}


class TestSaveThenResume:
    """(a) save → resume reads the same summary, and it is in the default partition."""

    def test_saved_summary_is_read_back_with_and_without_user(self, server, store):
        saved = call(server, "save_session", _magickit({"summary": "UNIQUE-SUMMARY-A"}))
        assert saved["success"] is True

        assert _stored(store, DEFAULT_USER) is not None
        assert _stored(store, DEFAULT_USER)["last_summary"] == "UNIQUE-SUMMARY-A"
        assert _stored(store, MAGICKIT_USER) is None

        with_user = call(server, "start_session", _magickit({}))
        assert with_user["success"] is True
        assert with_user["last_summary"] == "UNIQUE-SUMMARY-A"

        without_user = call(server, "start_session", {"project": PROJECT, "author": AUTHOR})
        assert without_user["success"] is True
        assert without_user["last_summary"] == "UNIQUE-SUMMARY-A"


class TestProgressThenEnd:
    """(b) update_session_progress lands in the default partition, then end_session too."""

    def test_progress_then_end_land_in_default_partition(self, server, store):
        progress = call(server, "update_session_progress",
                        _magickit({"current_task": "UNIQUE-TASK-B"}))
        assert progress["success"] is True
        assert _stored(store, DEFAULT_USER)["current_task"] == "UNIQUE-TASK-B"
        assert _stored(store, MAGICKIT_USER) is None

        ended = call(server, "end_session", _magickit({"summary": "UNIQUE-END-B"}))
        assert ended["success"] is True
        assert _stored(store, DEFAULT_USER)["last_summary"] == "UNIQUE-END-B"
        assert _stored(store, MAGICKIT_USER) is None


class TestExistingDefaultRecord:
    """(c) a record already in the default partition is read with Magickit's ``user``."""

    def test_existing_default_record_is_read(self, server, store):
        store.save_session_state(SessionState(
            project=PROJECT, user=DEFAULT_USER, author=AUTHOR, thread="",
            current_phase="p", current_task="t", last_completed="", blockers=[],
            notes="", last_summary="PRE-EXISTING", next_action="n",
        ))

        out = call(server, "start_session", _magickit({}))

        assert out["success"] is True
        assert out["last_summary"] == "PRE-EXISTING"


class TestResumeFindsAuthor:
    """(d) resume (start_session author=Bohr) is not partition_not_found."""

    def test_resume_with_magickit_user_finds_the_partition(self, server):
        out = call(server, "start_session", _magickit({}))

        assert out["success"] is True
        assert out.get("error_kind") != "partition_not_found"
