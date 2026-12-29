"""Thread dimension of the session key (T-prismind-session-thread-partition).

Real ``MemoryClient`` / ``SessionTools`` code runs against an in-memory store
(``RecordingStore``) that records every primitive store call, so the tests can
compare the key a call actually read or wrote with what its response echoes.

Test ids T1-T7 and T10-T12 are the acceptance rows of the design (A5); T13 and
T14 were added in design revision 1 (dispatch forwarding / rejected inputs);
T15-T20 and the extended T10 come from design revisions 3/4 (msg-199, msg-201:
ADR-2026-05-29-11 author resolution on the thread namespace).
"""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from spirrow_prismind.integrations.memory_client import (
    Identity,
    MemoryClient,
    SessionState,
)
from spirrow_prismind.server import PrismindServer
from spirrow_prismind.tools.session_tools import (
    SessionPartitionError,
    SessionTools,
)
from tests.mocks import MockMemoryClient, MockRAGClient

PROJECT = "proj"
DEFAULT_USER = "sgadmin"  # the configured user_name the dispatch falls back to
AUTHOR = "Heisenberg"

LEGACY_PREFIX = "prismind:session:"
THREAD_PREFIX = "prismind:thread_session:"
IDENTITY_PREFIX = "prismind:identity:"

# Identities registered under DEFAULT_USER in the default store fixture, so a
# threaded call by one of these authors resolves (ADR-2026-05-29-11).
REGISTERED = ("Heisenberg", "Bohr")

SESSION_TOOLS = (
    "start_session",
    "save_session",
    "end_session",
    "update_session_progress",
    "delete_session",
)


class RecordingStore(MockMemoryClient):
    """The mock store, recording each primitive call as ``(op, key)``."""

    def __init__(self):
        super().__init__()
        self.calls: list[tuple[str, str]] = []

    def get(self, key):
        self.calls.append(("get", key))
        return super().get(key)

    def set(self, key, value):
        self.calls.append(("set", key))
        return super().set(key, value)

    def delete(self, key):
        self.calls.append(("delete", key))
        return super().delete(key)

    def list_keys(self, prefix=None):
        self.calls.append(("list_keys", prefix or ""))
        return super().list_keys(prefix)

    def session_keys(self, op: str) -> list[str]:
        return [
            k for o, k in self.calls
            if o == op and (k.startswith(LEGACY_PREFIX) or k.startswith(THREAD_PREFIX))
        ]

    def partition_calls(self) -> list[tuple[str, str]]:
        """Every call on an identity or session key (any op)."""
        return [
            (o, k) for o, k in self.calls
            if k.startswith((IDENTITY_PREFIX, LEGACY_PREFIX, THREAD_PREFIX))
        ]

    def register(self, *names: str, user: str = DEFAULT_USER) -> None:
        for name in names:
            self.save_identity(Identity(
                identity_name=name, user=user, independence_class="main-chain",
            ))


class FakeProjectTools:
    """Only the project config lookup start_session needs."""

    def __init__(self, registered=(PROJECT,)):
        self.registered = set(registered)

    def get_project_config(self, project, user=None):
        if project in self.registered:
            return SimpleNamespace(name=f"{project} name")
        return None


def _split_thread_key(key: str) -> dict[str, str]:
    assert key.startswith(THREAD_PREFIX), key
    project, user, author, thread = key[len(THREAD_PREFIX):].split(":")
    return {"project": project, "user": user, "author": author, "thread": thread}


@pytest.fixture
def store():
    s = RecordingStore()
    s.register(*REGISTERED)
    s.calls.clear()
    return s


@pytest.fixture
def tools(store):
    return SessionTools(
        rag_client=MockRAGClient(),
        memory_client=store,
        sheets_client=MagicMock(),
        project_tools=FakeProjectTools(),
        user_name=DEFAULT_USER,
    )


@pytest.fixture
def server(tools):
    srv = PrismindServer()
    srv._initialized = True
    srv._project_tools = tools.project_tools
    srv._session_tools = tools
    return srv


def call(srv: PrismindServer, name: str, args: dict) -> dict:
    """Run a tool through the MCP call_tool path (JSON in, JSON out)."""
    out = asyncio.run(srv._handle_tool_call(name, args))
    return json.loads(out[0].text)


# --------------------------------------------------------------------------
# T1 — pins the defect the thread dimension exists for
# --------------------------------------------------------------------------


class TestT1NoThreadMixesFields:
    def test_two_writers_on_one_author_mix_field_by_field(self, tools):
        tools.save_session(
            project=PROJECT, author=AUTHOR, current_phase="P-A",
            current_task="task-A", summary="sum-A", next_action="next-A",
            blockers=["blk-A"],
        )
        tools.save_session(
            project=PROJECT, author=AUTHOR, summary="sum-B",
            next_action="next-B", blockers=["blk-B"],
        )

        ctx = tools.start_session(project=PROJECT, author=AUTHOR)

        assert ctx.last_summary == "sum-B"
        assert ctx.next_action == "next-B"
        assert ctx.blockers == ["blk-B"]
        assert ctx.current_phase == "P-A"
        assert ctx.current_task == "task-A"


# --------------------------------------------------------------------------
# T2 / T3 — threads are kept apart; an unwritten thread answers "none"
# --------------------------------------------------------------------------


def _write_a_and_b(tools):
    tools.save_session(
        project=PROJECT, author=AUTHOR, thread="A", current_phase="P-A",
        current_task="task-A", summary="sum-A", next_action="next-A",
        blockers=["blk-A"], notes="notes-A",
    )
    tools.save_session(
        project=PROJECT, author=AUTHOR, thread="B", summary="sum-B",
        next_action="next-B", blockers=["blk-B"],
    )


class TestT2ThreadsKeptApart:
    def test_each_thread_returns_only_its_own_values(self, tools):
        _write_a_and_b(tools)

        a = tools.start_session(project=PROJECT, author=AUTHOR, thread="A")
        b = tools.start_session(project=PROJECT, author=AUTHOR, thread="B")

        assert (a.current_phase, a.current_task) == ("P-A", "task-A")
        assert (a.last_summary, a.next_action, a.blockers) == ("sum-A", "next-A", ["blk-A"])
        assert a.thread_state == "found"

        assert b.current_phase == ""
        assert b.current_task == ""
        assert (b.last_summary, b.next_action, b.blockers) == ("sum-B", "next-B", ["blk-B"])
        assert b.thread_state == "found"


class TestT3UnwrittenThread:
    def test_unwritten_thread_is_none_and_carries_no_other_values(self, tools):
        _write_a_and_b(tools)
        # An author-level record exists too; it must not be used as a fallback.
        tools.save_session(
            project=PROJECT, author=AUTHOR, current_phase="P-legacy",
            summary="sum-legacy",
        )

        c = tools.start_session(project=PROJECT, author=AUTHOR, thread="C")

        assert c.thread_state == "none"
        assert c.current_phase == ""
        assert c.current_task == ""
        assert c.last_completed == ""
        assert c.blockers == []
        assert c.last_summary == ""
        assert c.next_action == ""
        seen = {c.current_phase, c.current_task, c.last_summary, c.next_action, c.notes}
        for value in ("P-A", "task-A", "sum-A", "next-A", "notes-A",
                      "sum-B", "next-B", "P-legacy", "sum-legacy"):
            assert value not in seen


# --------------------------------------------------------------------------
# T4 — legacy behaviour without a thread
# --------------------------------------------------------------------------


class TestT4Legacy:
    def test_key_strings_are_unchanged_without_thread(self):
        mc = MockMemoryClient()
        assert mc._session_key("p", "u") == "prismind:session:p:u"
        assert mc._session_key("p", "u", "a") == "prismind:session:p:u:a"
        assert mc._session_key("p", "u", "a", "") == "prismind:session:p:u:a"
        assert mc._session_key("p", "u", "", "") == "prismind:session:p:u"

    def test_save_without_thread_writes_the_legacy_key_with_todays_fields(self, tools, store):
        tools.save_session(
            project=PROJECT, author=AUTHOR, current_phase="P1", summary="s",
        )
        key = f"prismind:session:{PROJECT}:{DEFAULT_USER}:{AUTHOR}"
        assert store.session_keys("set") == [key]
        stored = store.get_all_entries()[key].value
        assert stored["project"] == PROJECT
        assert stored["user"] == DEFAULT_USER
        assert stored["author"] == AUTHOR
        assert stored["current_phase"] == "P1"
        assert stored["last_summary"] == "s"
        assert stored["thread"] == ""  # the added field
        assert not any(k.startswith(THREAD_PREFIX) for k in store.get_all_entries())

    def test_stored_dict_without_thread_reads_as_empty(self):
        state = SessionState.from_dict({"project": "p", "user": "u"})
        assert state.thread == ""

    def test_responses_without_thread_have_no_thread_fields(self, server):
        # Since rev3 §4 (msg-554) a legacy call echoes its partition too, with
        # an empty thread; the thread-only fields stay absent.
        legacy_partition = {"user": DEFAULT_USER, "author": AUTHOR, "thread": ""}
        saved = call(server, "save_session", {"project": PROJECT, "author": AUTHOR})
        assert saved["success"] is True
        assert saved["partition"] == legacy_partition

        started = call(server, "start_session", {"project": PROJECT, "author": AUTHOR})
        assert "thread_state" not in started
        assert "reason" not in started
        assert started["partition"] == legacy_partition

        unread = call(server, "start_session", {"project": "unregistered"})
        assert unread["success"] is True
        assert unread["project"] == "unregistered"
        assert "thread_state" not in unread
        assert "resolved" not in unread


# --------------------------------------------------------------------------
# T5 — every field survives a write and a re-read
# --------------------------------------------------------------------------


class TestT5RoundTrip:
    def test_all_fields_roundtrip_including_thread(self, store):
        state = SessionState(
            project=PROJECT, user="u1", author=AUTHOR, thread="T-5",
            current_phase="ph", current_task="tk", last_completed="lc",
            blockers=["b1", "b2"], notes="n", last_summary="ls",
            next_action="na", embodiment="terminal_coding_agent",
        )
        assert store.save_session_state(state).success

        back = store.get_session_state(PROJECT, "u1", AUTHOR, "T-5")
        assert back is not None
        assert back.to_dict() == state.to_dict()
        assert back.thread == "T-5"
        assert isinstance(back.updated_at, str) and back.updated_at
        datetime.fromisoformat(back.updated_at)


# --------------------------------------------------------------------------
# T6 — listing and deleting across both namespaces
# --------------------------------------------------------------------------


class TestT6ListingAndDelete:
    def _seed(self, tools):
        tools.save_session(project=PROJECT, author=AUTHOR, summary="legacy-X")
        tools.save_session(project=PROJECT, author=AUTHOR, thread="T1", summary="t1")
        tools.save_session(project=PROJECT, author=AUTHOR, thread="T2", summary="t2")
        tools.save_session(project=PROJECT, author="Bohr", summary="legacy-Y")
        tools.save_session(project="other", author=AUTHOR, thread="T9", summary="o")

    def test_project_listing_covers_both_namespaces(self, tools, store):
        self._seed(tools)
        states = store.get_all_sessions_for_project(PROJECT)
        got = sorted((s.author, s.thread) for s in states)
        assert got == [("Bohr", ""), (AUTHOR, ""), (AUTHOR, "T1"), (AUTHOR, "T2")]

    def test_user_listing_covers_both_namespaces(self, tools, store):
        self._seed(tools)
        states = store.get_all_sessions_for_user(DEFAULT_USER)
        got = sorted((s.project, s.author, s.thread) for s in states)
        assert got == [
            ("other", AUTHOR, "T9"),
            (PROJECT, "Bohr", ""),
            (PROJECT, AUTHOR, ""),
            (PROJECT, AUTHOR, "T1"),
            (PROJECT, AUTHOR, "T2"),
        ]

    def test_list_sessions_reports_thread(self, tools, server):
        self._seed(tools)
        listed = call(server, "list_sessions", {"project": PROJECT, "user": DEFAULT_USER})
        assert listed["success"] is True
        threads = sorted((s["author"], s["thread"]) for s in listed["sessions"])
        assert threads == [("Bohr", ""), (AUTHOR, ""), (AUTHOR, "T1"), (AUTHOR, "T2")]

    def test_context_authors_are_one_row_per_user_author(self, tools, store):
        self._seed(tools)
        rows = store.list_context_authors(PROJECT)
        assert sorted((r["user"], r["author"]) for r in rows) == [
            (DEFAULT_USER, "Bohr"),
            (DEFAULT_USER, AUTHOR),
        ]

    def test_delete_with_thread_removes_only_that_thread(self, tools, store):
        self._seed(tools)
        result = tools.delete_session(project=PROJECT, author=AUTHOR, thread="T1")
        assert result.success is True
        keys = set(store.get_all_entries())
        assert f"{THREAD_PREFIX}{PROJECT}:{DEFAULT_USER}:{AUTHOR}:T1" not in keys
        assert f"{THREAD_PREFIX}{PROJECT}:{DEFAULT_USER}:{AUTHOR}:T2" in keys
        assert f"{LEGACY_PREFIX}{PROJECT}:{DEFAULT_USER}:{AUTHOR}" in keys

    def test_delete_without_thread_removes_only_the_legacy_key(self, tools, store):
        self._seed(tools)
        result = tools.delete_session(project=PROJECT, author=AUTHOR)
        assert result.success is True
        keys = set(store.get_all_entries())
        assert f"{LEGACY_PREFIX}{PROJECT}:{DEFAULT_USER}:{AUTHOR}" not in keys
        assert f"{THREAD_PREFIX}{PROJECT}:{DEFAULT_USER}:{AUTHOR}:T1" in keys
        assert f"{THREAD_PREFIX}{PROJECT}:{DEFAULT_USER}:{AUTHOR}:T2" in keys

    def test_delete_of_unwritten_thread_fails_and_deletes_nothing(self, tools, store):
        self._seed(tools)
        before = set(store.get_all_entries())
        result = tools.delete_session(project=PROJECT, author=AUTHOR, thread="nope")
        assert result.success is False
        assert set(store.get_all_entries()) == before


# --------------------------------------------------------------------------
# T7 — the mock inherits the real session code
# --------------------------------------------------------------------------


class TestT7MockInheritsSessionCode:
    @pytest.mark.parametrize("name", [
        "_session_key",
        "get_session_state",
        "save_session_state",
        "delete_session_state",
        "get_all_sessions_for_project",
        "get_all_sessions_for_user",
        "list_context_authors",
        "_current_project_key",
        "get_current_project",
        "set_current_project",
        "clear_current_project",
    ])
    def test_mock_does_not_override(self, name):
        assert name not in vars(MockMemoryClient)
        assert getattr(MockMemoryClient, name) is getattr(MemoryClient, name)


# --------------------------------------------------------------------------
# T10 — unregistered project with a thread: unread, nothing more claimed
# --------------------------------------------------------------------------


class TestT10UnreadOnMissingConfig:
    def test_unregistered_project_with_thread_is_unread(self, server, store):
        resp = call(server, "start_session", {
            "project": "unregistered", "author": AUTHOR, "thread": "T-10",
        })
        assert resp["thread_state"] == "unread"
        assert "partition" not in resp
        assert resp["resolved"] == {"project": "unregistered"}
        assert resp["reason"]
        assert store.session_keys("get") == []

    # msg-201 §3: known / unknown / alias author x both early exits. The early
    # exit comes before author resolution, so none of them is
    # partition_not_found and no identity or session key is touched.
    @pytest.mark.parametrize("author", ["Bohr", "nobody", "bohr_main"])
    @pytest.mark.parametrize("args,reason,resolved", [
        pytest.param({}, "no_project", {}, id="no_project"),
        pytest.param({"project": "unregistered"}, "project_config_not_found",
                     {"project": "unregistered"}, id="project_config_not_found"),
    ])
    def test_unread_precedes_author_resolution(
        self, server, store, author, args, reason, resolved,
    ):
        resp = call(server, "start_session", {**args, "author": author, "thread": "T-10"})
        assert resp["success"] is True
        assert resp["thread_state"] == "unread"
        assert resp["reason"] == reason
        assert resp["resolved"] == resolved
        assert "partition" not in resp
        assert "error_kind" not in resp
        assert store.partition_calls() == []


# --------------------------------------------------------------------------
# T11 — the echoed partition is the key actually used
# --------------------------------------------------------------------------


class TestT11PartitionMatchesKey:
    def test_found_partition_is_the_key_read(self, server, store):
        call(server, "save_session", {
            "project": PROJECT, "author": AUTHOR, "thread": "A", "summary": "s",
        })
        store.calls.clear()

        resp = call(server, "start_session", {
            "project": PROJECT, "author": AUTHOR, "thread": "A",
        })

        assert resp["thread_state"] == "found"
        gets = store.session_keys("get")
        assert len(gets) == 1
        parts = _split_thread_key(gets[0])
        assert parts["project"] == PROJECT
        assert resp["partition"] == {
            "user": parts["user"], "author": parts["author"], "thread": parts["thread"],
        }

    def test_none_partition_is_the_key_read_and_no_fallback(self, server, store):
        call(server, "save_session", {"project": PROJECT, "author": AUTHOR, "summary": "legacy"})
        store.calls.clear()

        resp = call(server, "start_session", {
            "project": PROJECT, "author": AUTHOR, "thread": "C",
        })

        assert resp["thread_state"] == "none"
        gets = store.session_keys("get")
        assert len(gets) == 1
        assert not any(k.startswith(LEGACY_PREFIX) for k in gets)
        parts = _split_thread_key(gets[0])
        assert resp["partition"] == {
            "user": parts["user"], "author": parts["author"], "thread": parts["thread"],
        }
        assert resp["last_summary"] == ""

    @pytest.mark.parametrize("tool,extra", [
        ("save_session", {"summary": "s"}),
        ("end_session", {"summary": "s"}),
        ("update_session_progress", {"current_phase": "p"}),
    ])
    def test_save_partition_is_the_key_written_and_the_stored_state(
        self, server, store, tool, extra,
    ):
        resp = call(server, tool, {
            "project": PROJECT, "author": AUTHOR, "thread": "W", **extra,
        })
        assert resp["success"] is True

        sets = store.session_keys("set")
        assert len(sets) == 1
        parts = _split_thread_key(sets[0])
        stored = store.get_session_state(
            parts["project"], parts["user"], parts["author"], parts["thread"],
        )
        assert stored is not None
        from_key = {"user": parts["user"], "author": parts["author"], "thread": parts["thread"]}
        from_state = {"user": stored.user, "author": stored.author, "thread": stored.thread}
        assert resp["partition"] == from_key == from_state


# --------------------------------------------------------------------------
# T12 — dispatch drops ``user``: the echo shows the resolved user (F1 reverted, msg-1123)
# --------------------------------------------------------------------------


class TestT12EchoShowsResolvedUser:
    def test_sent_user_is_dropped_and_echo_shows_resolved_user(self, server, store):
        saved = call(server, "save_session", {
            "project": PROJECT, "author": AUTHOR, "thread": "T-12",
            "user": "someone-else", "summary": "s",
        })
        assert saved["partition"]["user"] == DEFAULT_USER

        started = call(server, "start_session", {
            "project": PROJECT, "author": AUTHOR, "thread": "T-12",
            "user": "someone-else",
        })
        assert started["thread_state"] == "found"
        assert started["partition"]["user"] == DEFAULT_USER
        assert all(f":{DEFAULT_USER}:" in k for k in store.session_keys("set"))
        assert not any("someone-else" in k for _, k in store.calls)


# --------------------------------------------------------------------------
# T13 — every session tool forwards ``thread`` through the dispatch
# --------------------------------------------------------------------------


class TestT13DispatchForwardsThread:
    THREAD = "T-x"

    def _thread_key(self):
        return f"{THREAD_PREFIX}{PROJECT}:{DEFAULT_USER}:{AUTHOR}:{self.THREAD}"

    def test_schemas_declare_thread(self):
        from spirrow_prismind.server import TOOLS
        by_name = {t.name: t for t in TOOLS}
        for name in SESSION_TOOLS:
            assert by_name[name].inputSchema["properties"]["thread"]["type"] == "string"

    @pytest.mark.parametrize("tool,extra", [
        ("save_session", {"summary": "s"}),
        ("end_session", {"summary": "s"}),
        ("update_session_progress", {"current_task": "t"}),
    ])
    def test_save_type_tools_write_the_thread_key(self, server, store, tool, extra):
        resp = call(server, tool, {
            "project": PROJECT, "author": AUTHOR, "thread": self.THREAD, **extra,
        })
        assert resp["success"] is True
        assert store.session_keys("set") == [self._thread_key()]
        assert store.session_keys("get") == [self._thread_key()]

    def test_start_session_reads_the_thread_key_and_finds_the_saved_record(self, server, store):
        call(server, "save_session", {
            "project": PROJECT, "author": AUTHOR, "thread": self.THREAD,
            "summary": "saved-before",
        })
        store.calls.clear()
        resp = call(server, "start_session", {
            "project": PROJECT, "author": AUTHOR, "thread": self.THREAD,
        })
        assert resp["success"] is True
        assert resp["thread_state"] == "found"
        assert resp["last_summary"] == "saved-before"
        assert store.session_keys("get") == [self._thread_key()]

    def test_delete_session_deletes_the_thread_key(self, server, store):
        call(server, "save_session", {
            "project": PROJECT, "author": AUTHOR, "thread": self.THREAD, "summary": "s",
        })
        store.calls.clear()
        resp = call(server, "delete_session", {
            "project": PROJECT, "author": AUTHOR, "thread": self.THREAD,
        })
        assert resp["success"] is True
        assert store.session_keys("delete") == [self._thread_key()]
        assert self._thread_key() not in store.get_all_entries()


# --------------------------------------------------------------------------
# T14 — rejected thread inputs fail before the store is touched
# --------------------------------------------------------------------------

REJECTED = [
    pytest.param({"thread": "T-x"}, id="thread-without-author"),
    pytest.param({"author": AUTHOR, "thread": "   "}, id="whitespace-thread"),
    pytest.param({"author": AUTHOR, "thread": "a:b"}, id="colon-in-thread"),
]


class TestT14RejectedThreadInputs:
    @pytest.mark.parametrize("tool", SESSION_TOOLS)
    @pytest.mark.parametrize("bad", REJECTED)
    def test_dispatch_rejects_without_touching_the_store(self, server, store, tool, bad):
        resp = call(server, tool, {"project": PROJECT, **bad})
        assert resp["success"] is False
        assert resp["error"]
        assert "thread_state" not in resp
        assert "partition" not in resp
        assert store.calls == []

    @pytest.mark.parametrize("bad", REJECTED)
    def test_rejected_without_project_too(self, tools, store, bad):
        # No project: start_session would otherwise read the current project.
        with pytest.raises(SessionPartitionError):
            tools.start_session(author=bad.get("author"), thread=bad["thread"])
        assert store.calls == []

    @pytest.mark.parametrize("author,thread", [
        ("", "T-x"),
        (AUTHOR, "   "),
        (AUTHOR, "a:b"),
    ])
    def test_session_key_rejects(self, author, thread):
        with pytest.raises(ValueError):
            MockMemoryClient()._session_key(PROJECT, DEFAULT_USER, author, thread)


# --------------------------------------------------------------------------
# T15-T20 — ADR-2026-05-29-11 author resolution on the thread namespace
# (design revisions 3/4: msg-199 §2, msg-201 §3)
# --------------------------------------------------------------------------

SAVE_ARGS = {
    "start_session": {},
    "save_session": {"summary": "s"},
    "end_session": {"summary": "s"},
    "update_session_progress": {"current_task": "t"},
    "delete_session": {},
}


def _bohr_key(thread="A", user=DEFAULT_USER):
    return f"{THREAD_PREFIX}{PROJECT}:{user}:Bohr:{thread}"


class TestT15AuthorSpellingsResolveToCanonical:
    @pytest.mark.parametrize("spelling", ["bohr", "BOHR", " Bohr ", "Bohr"])
    def test_spelling_writes_and_reads_the_canonical_key(self, server, store, spelling):
        saved = call(server, "save_session", {
            "project": PROJECT, "author": spelling, "thread": "A", "summary": spelling,
        })
        assert saved["success"] is True
        assert saved["partition"]["author"] == "Bohr"
        assert store.session_keys("set") == [_bohr_key()]

        started = call(server, "start_session", {
            "project": PROJECT, "author": spelling, "thread": "A",
        })
        assert started["thread_state"] == "found"
        assert started["partition"]["author"] == "Bohr"
        assert started["author"] == "Bohr"

    def test_four_spellings_share_one_key(self, tools, store):
        for spelling in ("bohr", "BOHR", " Bohr ", "Bohr"):
            tools.save_session(project=PROJECT, author=spelling, thread="A", summary=spelling)
        assert set(store.session_keys("set")) == {_bohr_key()}
        threaded = [k for k in store.get_all_entries() if k.startswith(THREAD_PREFIX)]
        assert threaded == [_bohr_key()]


class TestT16UnknownAuthorRejected:
    @pytest.mark.parametrize("tool", SESSION_TOOLS)
    def test_unknown_author_is_partition_not_found(self, server, store, tool):
        resp = call(server, tool, {
            "project": PROJECT, "author": "nobody", "thread": "A", **SAVE_ARGS[tool],
        })
        assert resp["success"] is False
        assert resp["error"]
        assert resp["error_kind"] == "partition_not_found"
        assert resp["candidates"] == sorted(REGISTERED)
        assert "collisions" not in resp
        assert "thread_state" not in resp
        assert "partition" not in resp
        assert [c for c in store.calls if c[1].startswith((LEGACY_PREFIX, THREAD_PREFIX))] == []


class TestT17NormalisationCollisionRejected:
    @pytest.mark.parametrize("tool", SESSION_TOOLS)
    def test_two_identities_with_one_normal_form_are_refused(self, server, store, tool):
        store.register("bohr")  # "Bohr" is already registered
        store.calls.clear()
        resp = call(server, tool, {
            "project": PROJECT, "author": "BOHR", "thread": "A", **SAVE_ARGS[tool],
        })
        assert resp["success"] is False
        assert resp["error_kind"] == "partition_not_found"
        assert resp["collisions"] == ["Bohr", "bohr"]
        assert store.session_keys("get") == []
        assert store.session_keys("set") == []
        assert store.session_keys("delete") == []


class TestLegacyAuthorResolution:
    """Legacy keys resolve the author too (thread
    T-prismind-adr11-resolver-remaining-paths rev3 §1, msg-554; replaces
    T18). No fallback to a key built from the raw author."""

    @pytest.mark.parametrize("spelling", ["bohr", "BOHR", " Bohr ", "bohr_main"])
    def test_spelling_writes_and_reads_the_canonical_legacy_key(self, tools, store, spelling):
        key = f"{LEGACY_PREFIX}{PROJECT}:{DEFAULT_USER}:Bohr"
        saved = tools.save_session(project=PROJECT, author=spelling, summary=spelling)
        assert saved.partition.author == "Bohr"
        assert store.session_keys("set") == [key]
        store.calls.clear()

        ctx = tools.start_session(project=PROJECT, author=spelling)
        assert ctx.author == "Bohr"
        assert ctx.last_summary == spelling
        assert store.session_keys("get") == [key]

    def test_no_raw_key_fallback(self, tools, store):
        # A record stored under a non-canonical spelling (pre-existing data)
        # is not read through a resolved spelling: the key is canonical only.
        store.save_session_state(SessionState(
            project=PROJECT, user=DEFAULT_USER, author="bohr", last_summary="old",
        ))
        store.calls.clear()
        ctx = tools.start_session(project=PROJECT, author="bohr")
        assert ctx.last_summary == ""
        assert store.session_keys("get") == [f"{LEGACY_PREFIX}{PROJECT}:{DEFAULT_USER}:Bohr"]
        # the old record stays where it was
        assert f"{LEGACY_PREFIX}{PROJECT}:{DEFAULT_USER}:bohr" in store.get_all_entries()

    @pytest.mark.parametrize("tool", SESSION_TOOLS)
    @pytest.mark.parametrize("author", ["main", "naysayer", "claude.ai", "nobody"])
    def test_unknown_legacy_author_is_refused_before_any_session_key(
        self, server, store, tool, author,
    ):
        # A pre-existing legacy record under that author is left untouched.
        store.save_session_state(SessionState(
            project=PROJECT, user=DEFAULT_USER, author=author, last_summary="kept",
        ))
        before = dict(store.get_all_entries())
        store.calls.clear()
        resp = call(server, tool, {"project": PROJECT, "author": author, **SAVE_ARGS[tool]})
        assert resp["success"] is False
        assert resp["error_kind"] == "partition_not_found"
        assert resp["candidates"] == sorted(REGISTERED)
        assert "partition" not in resp
        assert store.session_keys("get") == []
        assert store.session_keys("set") == []
        assert store.session_keys("delete") == []
        assert dict(store.get_all_entries()) == before

    @pytest.mark.parametrize("tool", SESSION_TOOLS)
    def test_legacy_normalisation_collision_is_refused(self, server, store, tool):
        store.register("bohr")
        store.calls.clear()
        resp = call(server, tool, {"project": PROJECT, "author": "BOHR", **SAVE_ARGS[tool]})
        assert resp["success"] is False
        assert resp["collisions"] == ["Bohr", "bohr"]
        assert store.session_keys("get") == []
        assert store.session_keys("set") == []
        assert store.session_keys("delete") == []

    @pytest.mark.parametrize("tool", SESSION_TOOLS)
    def test_legacy_alias_collision_is_refused(self, server, store, tool):
        store.register("bohr-main")
        store.calls.clear()
        resp = call(server, tool, {"project": PROJECT, "author": "bohr_main", **SAVE_ARGS[tool]})
        assert resp["success"] is False
        assert resp["collisions"] == ["Bohr", "bohr-main"]
        assert store.session_keys("get") == []
        assert store.session_keys("set") == []
        assert store.session_keys("delete") == []


class IdentityReadForbiddenStore(RecordingStore):
    """Any identity read raises (rev3.1 Obj-3-3, msg-556)."""

    def list_identities(self, user=""):
        raise AssertionError("identity store read")

    def get_identity(self, user, identity_name):
        raise AssertionError("identity store read")


class TestLegacyDefaultPartition:
    """An empty author keeps the default partition with no identity read
    (rev3.1 Obj-3-3, msg-556)."""

    def test_empty_author_save_and_resume_without_identity_reads(self):
        store = IdentityReadForbiddenStore()
        tools = SessionTools(
            rag_client=MockRAGClient(), memory_client=store,
            sheets_client=MagicMock(), project_tools=FakeProjectTools(),
            user_name=DEFAULT_USER,
        )
        srv = PrismindServer()
        srv._initialized = True
        srv._project_tools = tools.project_tools
        srv._session_tools = tools
        default_key = f"{LEGACY_PREFIX}{PROJECT}:{DEFAULT_USER}"
        assert store._session_key(PROJECT, DEFAULT_USER) == default_key
        echo = {"user": DEFAULT_USER, "author": "", "thread": ""}

        for tool in ("save_session", "update_session_progress", "end_session"):
            resp = call(srv, tool, {"project": PROJECT, **SAVE_ARGS[tool]})
            assert resp["success"] is True, (tool, resp)
            assert resp["partition"] == echo
        assert set(store.session_keys("set")) == {default_key}

        store.calls.clear()
        started = call(srv, "start_session", {"project": PROJECT})
        assert started["success"] is True
        assert started["partition"] == echo
        assert started["last_summary"] == "s"
        assert store.session_keys("get") == [default_key]

        resp = call(srv, "delete_session", {"project": PROJECT})
        assert resp["success"] is True
        assert store.session_keys("delete") == [default_key]
        assert not any(k.startswith(IDENTITY_PREFIX) for _, k in store.calls)


class TestCanonicalPartitionEcho:
    """The carried-over gate advisory: each tool whose result model has
    ``partition`` echoes the canonical author, legacy and threaded, and the
    store key uses the same value (rev3 §4 msg-554, rev3.1 Obj-3-5 msg-556).
    ``delete_session`` has no ``partition`` in its result and is checked on
    the store side."""

    @staticmethod
    def _key(thread):
        if thread:
            return f"{THREAD_PREFIX}{PROJECT}:{DEFAULT_USER}:Bohr:{thread}"
        return f"{LEGACY_PREFIX}{PROJECT}:{DEFAULT_USER}:Bohr"

    @pytest.mark.parametrize("thread", ["", "A"], ids=["legacy", "threaded"])
    @pytest.mark.parametrize("spelling", ["bohr_main", "BOHR"])
    @pytest.mark.parametrize("tool", [
        "start_session", "end_session", "save_session", "update_session_progress",
    ])
    def test_echo_is_canonical_and_is_the_key(self, server, store, tool, spelling, thread):
        args = {"project": PROJECT, "author": spelling, **SAVE_ARGS[tool]}
        if thread:
            args["thread"] = thread
        resp = call(server, tool, args)
        assert resp["success"] is True, resp
        assert resp["partition"] == {"user": DEFAULT_USER, "author": "Bohr", "thread": thread}
        op = "get" if tool == "start_session" else "set"
        assert store.session_keys(op) == [self._key(thread)]

    @pytest.mark.parametrize("thread", ["", "A"], ids=["legacy", "threaded"])
    @pytest.mark.parametrize("spelling", ["bohr_main", "BOHR"])
    def test_delete_session_deletes_the_canonical_key(self, server, store, spelling, thread):
        extra = {"thread": thread} if thread else {}
        call(server, "save_session", {"project": PROJECT, "author": "Bohr", "summary": "s", **extra})
        assert self._key(thread) in store.get_all_entries()
        store.calls.clear()
        resp = call(server, "delete_session", {"project": PROJECT, "author": spelling, **extra})
        assert resp["success"] is True
        assert store.session_keys("delete") == [self._key(thread)]
        assert self._key(thread) not in store.get_all_entries()


def _upsert(tools, name, user=None):
    return tools.upsert_identity(
        identity_name=name, independence_class="main-chain",
        allowed_roles=["proposer"], user=user,
    )


class TestUpsertIdentityInjectivity:
    """``upsert_identity`` judges the identity set as it would be after the
    write (rev3 §2 msg-554 as amended by rev3.1 Obj-3-1 msg-556)."""

    @pytest.fixture
    def empty(self):
        s = RecordingStore()
        tools = SessionTools(
            rag_client=MockRAGClient(), memory_client=s,
            sheets_client=MagicMock(), project_tools=FakeProjectTools(),
            user_name=DEFAULT_USER,
        )
        return s, tools

    @pytest.mark.parametrize("first,second,collision", [
        pytest.param("bohr_main", "Bohr", ["Bohr", "bohr_main"], id="reverse-order"),
        pytest.param("Bohr", "bohr_main", ["Bohr", "bohr_main"], id="forward-order"),
        pytest.param("Bohr", "bohr", ["Bohr", "bohr"], id="other-spelling"),
    ])
    def test_second_registration_is_refused_and_store_unchanged(
        self, empty, first, second, collision,
    ):
        store, tools = empty
        assert _upsert(tools, first).success is True
        before = dict(store.get_all_entries())
        store.calls.clear()

        result = _upsert(tools, second)

        assert result.success is False
        assert result.identity is None
        for name in collision:
            assert name in result.message
        assert dict(store.get_all_entries()) == before
        assert not any(op == "set" for op, _ in store.calls)

    def test_same_name_update_is_allowed(self, empty):
        store, tools = empty
        assert _upsert(tools, "Bohr").success is True
        again = _upsert(tools, "Bohr")
        assert again.success is True
        assert again.created is False

    def test_alias_target_of_other_user_does_not_collide(self, empty):
        store, tools = empty
        assert _upsert(tools, "Bohr", user="someone-else").success is True
        assert _upsert(tools, "bohr_main").success is True

    def test_unrelated_existing_collision_does_not_block(self, empty):
        # Pre-existing data that already collides (written past the check)
        # does not block a write that is not part of that collision.
        store, tools = empty
        store.register("Bohr", "bohr")
        assert _upsert(tools, "Heisenberg").success is True
        refused = _upsert(tools, "BOHR")
        assert refused.success is False

    def test_unreadable_identity_set_refuses_without_writing(self):
        class Failing(RecordingStore):
            def list_identities(self, user=""):
                raise RuntimeError("backend down")

        store = Failing()
        tools = SessionTools(
            rag_client=MockRAGClient(), memory_client=store,
            sheets_client=MagicMock(), project_tools=FakeProjectTools(),
            user_name=DEFAULT_USER,
        )
        result = _upsert(tools, "Bohr")
        assert result.success is False
        assert "backend down" in result.message
        assert not any(op == "set" for op, _ in store.calls)
        assert store.get_all_entries() == {}


class TestListContextAuthorsResolution:
    """``list_context_authors`` resolves each raw ``(user, author)`` entry once
    (rev3 §3 msg-554, rev3.1 Obj-3-4 msg-556)."""

    def _seed_raw(self, store, *authors, user=DEFAULT_USER):
        for author in authors:
            store.save_session_state(SessionState(
                project=PROJECT, user=user, author=author, last_summary=author,
            ))

    def test_entries_stay_raw_and_resolve_once(self, tools, store):
        store.register("bohr-main", user="other")
        store.register("Bohr", "BOHR", user="other")  # a collision for "other"
        self._seed_raw(store, "Bohr", "bohr_main", "BOHR", "main", "")
        self._seed_raw(store, "bohr", "Nobody", user="other")
        store.calls.clear()

        result = tools.list_context_authors(project=PROJECT)

        assert result.success is True
        by = {(a.user, a.author): a for a in result.authors}
        assert set(by) == {
            (DEFAULT_USER, "Bohr"), (DEFAULT_USER, "bohr_main"), (DEFAULT_USER, "BOHR"),
            (DEFAULT_USER, "main"), (DEFAULT_USER, ""), ("other", "bohr"), ("other", "Nobody"),
        }
        for spelling in ("Bohr", "bohr_main", "BOHR"):
            entry = by[(DEFAULT_USER, spelling)]
            assert entry.canonical_author == "Bohr"
            assert entry.identity is not None
            assert entry.canonical_author == entry.identity.identity_name
            assert entry.unresolved_reason is None
        assert by[(DEFAULT_USER, "main")].canonical_author is None
        assert by[(DEFAULT_USER, "main")].identity is None
        assert by[(DEFAULT_USER, "main")].unresolved_reason == "not_found"
        assert by[(DEFAULT_USER, "")].canonical_author is None
        assert by[(DEFAULT_USER, "")].unresolved_reason is None
        assert by[("other", "bohr")].unresolved_reason == "collision"
        assert by[("other", "bohr")].identity is None
        assert by[("other", "Nobody")].unresolved_reason == "not_found"

        identity_listings = [
            k for op, k in store.calls if op == "list_keys" and k.startswith(IDENTITY_PREFIX)
        ]
        # one identity listing per user, none per entry
        assert sorted(identity_listings) == sorted([
            f"{IDENTITY_PREFIX}{DEFAULT_USER}:", f"{IDENTITY_PREFIX}other:",
        ])
        # each registered record is read once (by that listing), and no
        # identity key is read per author entry
        identity_gets = [
            k for op, k in store.calls if op == "get" and k.startswith(IDENTITY_PREFIX)
        ]
        assert sorted(identity_gets) == sorted(
            k for k in store.get_all_entries() if k.startswith(IDENTITY_PREFIX)
        )

    def test_alias_entry_carries_the_full_identity_payload(self, server, store):
        # Gate round 1 Obj-2: the joined identity of an alias entry keeps the
        # whole payload, field for field, through the dispatched JSON.
        store.save_identity(Identity(
            identity_name="Bohr", user=DEFAULT_USER,
            allowed_roles=["proposer", "reviewer"],
            independence_class="main-chain",
            persona_description="Bohr persona",
        ))
        stored = store.get_identity(DEFAULT_USER, "Bohr")
        assert stored.created_at and stored.updated_at
        self._seed_raw(store, "bohr_main")

        out = call(server, "list_context_authors", {"project": PROJECT})

        json.dumps(out)  # serializable as a whole
        (entry,) = [a for a in out["authors"] if a["author"] == "bohr_main"]
        assert entry["canonical_author"] == "Bohr"
        assert entry["unresolved_reason"] is None
        assert entry["identity"] == {
            "identity_name": "Bohr",
            "user": DEFAULT_USER,
            "allowed_roles": ["proposer", "reviewer"],
            "independence_class": "main-chain",
            "persona_description": "Bohr persona",
            "created_at": stored.created_at,
            "updated_at": stored.updated_at,
        }

    def test_listed_variant_is_not_reachable_through_its_canonical_name(
        self, server, tools, store,
    ):
        # Gate round 1 Obj-5: a record stored under another spelling is
        # listed with its canonical identity, but session tools read only the
        # canonical key, so neither spelling returns it.
        self._seed_raw(store, "bohr")
        listed = call(server, "list_context_authors", {"project": PROJECT})
        (entry,) = [a for a in listed["authors"] if a["author"] == "bohr"]
        assert entry["canonical_author"] == "Bohr"
        for spelling in ("bohr", "Bohr"):
            assert tools.start_session(project=PROJECT, author=spelling).last_summary == ""

    def test_dispatch_carries_the_resolution(self, server, store):
        self._seed_raw(store, "bohr_main", "main")
        out = call(server, "list_context_authors", {"project": PROJECT})
        assert out["success"] is True
        by = {a["author"]: a for a in out["authors"]}
        assert by["bohr_main"]["canonical_author"] == "Bohr"
        assert by["bohr_main"]["identity"]["identity_name"] == "Bohr"
        assert by["bohr_main"]["unresolved_reason"] is None
        assert by["main"]["canonical_author"] is None
        assert by["main"]["identity"] is None
        assert by["main"]["unresolved_reason"] == "not_found"


class TestListContextAuthorsThread:
    """Each ``list_context_authors`` entry names the record it was taken from
    (T-list-context-authors-entries-name-their-thread): ``thread == ""`` is the
    author-level record, anything else the thread whose record it is. Records
    are written with explicit, distinct ``updated_at`` values (gate advisory 2)
    and every case is checked through the public tool's return value."""

    def _put(self, store, updated_at, thread="", phase="", author=AUTHOR):
        # save_session_state stamps updated_at with now(); write the stored
        # dict directly so the newest record is fixed by the test, not by
        # the clock.
        state = SessionState(
            project=PROJECT, user=DEFAULT_USER, author=author, thread=thread,
            current_phase=phase,
        )
        data = state.to_dict()
        data["updated_at"] = updated_at
        store.set(store._session_key(PROJECT, DEFAULT_USER, author, thread), data)

    def _entry(self, server, author=AUTHOR):
        out = call(server, "list_context_authors", {"project": PROJECT})
        assert out["success"] is True
        rows = [a for a in out["authors"] if a["author"] == author]
        assert len(rows) == 1, rows
        return rows[0]

    def test_older_author_level_save_gives_the_thread(self, server, store):
        self._put(store, "2026-12-01T00:00:00", phase="legacy")
        self._put(store, "2026-12-02T00:00:00", thread="T1", phase="p-T1")
        entry = self._entry(server)
        assert entry["thread"] == "T1"
        assert entry["current_phase"] == "p-T1"

    def test_newer_author_level_save_gives_empty_thread(self, server, store):
        self._put(store, "2026-12-01T00:00:00", thread="T1", phase="p-T1")
        self._put(store, "2026-12-02T00:00:00", phase="legacy")
        entry = self._entry(server)
        assert "thread" in entry
        assert entry["thread"] == ""
        assert entry["current_phase"] == "legacy"

    def test_thread_only_author_is_listed_with_its_thread(self, server, store):
        self._put(store, "2026-12-01T00:00:00", thread="T7", author="Bohr")
        entry = self._entry(server, author="Bohr")
        assert entry["thread"] == "T7"

    def test_thread_and_phase_come_from_the_same_record(self, server, store):
        self._put(store, "2026-12-01T00:00:00", phase="legacy")
        self._put(store, "2026-12-02T00:00:00", thread="T1", phase="p-T1")
        self._put(store, "2026-12-03T00:00:00", thread="T2", phase="p-T2")
        entry = self._entry(server)
        assert (entry["thread"], entry["current_phase"]) == ("T2", "p-T2")
        assert entry["updated_at"].startswith("2026-12-03")


class TestT19ExplicitAlias:
    def test_bohr_main_round_trips_under_bohr(self, server, store):
        saved = call(server, "save_session", {
            "project": PROJECT, "author": "bohr_main", "thread": "A",
            "summary": "via-alias",
        })
        assert saved["success"] is True
        assert saved["partition"]["author"] == "Bohr"
        assert store.session_keys("set") == [_bohr_key()]

        stored = store.get_session_state(PROJECT, DEFAULT_USER, "Bohr", "A")
        assert stored is not None and stored.author == "Bohr"

        # the alias and the canonical name share one key
        started = call(server, "start_session", {
            "project": PROJECT, "author": "Bohr", "thread": "A",
        })
        assert started["thread_state"] == "found"
        assert started["last_summary"] == "via-alias"
        assert started["partition"]["author"] == "Bohr"


class TestT20AliasCollisionAndMissingTarget:
    @pytest.mark.parametrize("tool", SESSION_TOOLS)
    def test_alias_colliding_with_an_identity_is_refused(self, server, store, tool):
        store.register("bohr-main")
        store.calls.clear()
        resp = call(server, tool, {
            "project": PROJECT, "author": "bohr_main", "thread": "A", **SAVE_ARGS[tool],
        })
        assert resp["success"] is False
        assert resp["error_kind"] == "partition_not_found"
        assert resp["collisions"] == ["Bohr", "bohr-main"]
        assert store.session_keys("get") == []
        assert store.session_keys("set") == []
        assert store.session_keys("delete") == []

    def test_alias_target_not_registered_for_the_user_is_refused(self):
        other = RecordingStore()
        other.register("Heisenberg")  # no Bohr for this user
        other.calls.clear()
        tools = SessionTools(
            rag_client=MockRAGClient(), memory_client=other,
            sheets_client=MagicMock(), project_tools=FakeProjectTools(),
            user_name=DEFAULT_USER,
        )
        srv = PrismindServer()
        srv._initialized = True
        srv._project_tools = tools.project_tools
        srv._session_tools = tools
        resp = call(srv, "save_session", {
            "project": PROJECT, "author": "bohr_main", "thread": "A", "summary": "s",
        })
        assert resp["success"] is False
        assert resp["error_kind"] == "partition_not_found"
        assert resp["candidates"] == ["Heisenberg"]
        assert other.session_keys("set") == []
        # the alias does not create the identity it points at
        assert not any(op == "set" and k.startswith(IDENTITY_PREFIX) for op, k in other.calls)

    def test_sole_registered_bohr_main_without_bohr_resolves(self):
        # PR #38 gate round 1: with no Bohr for the user the alias is dead, so
        # the only registered identity bohr-main is reachable on all 5 tools.
        other = RecordingStore()
        other.register("bohr-main")
        other.calls.clear()
        tools = SessionTools(
            rag_client=MockRAGClient(), memory_client=other,
            sheets_client=MagicMock(), project_tools=FakeProjectTools(),
            user_name=DEFAULT_USER,
        )
        srv = PrismindServer()
        srv._initialized = True
        srv._project_tools = tools.project_tools
        srv._session_tools = tools
        key = f"{THREAD_PREFIX}{PROJECT}:{DEFAULT_USER}:bohr-main:A"
        for tool in ("save_session", "update_session_progress", "end_session",
                     "start_session", "delete_session"):
            resp = call(srv, tool, {
                "project": PROJECT, "author": "bohr_main", "thread": "A",
                **SAVE_ARGS[tool],
            })
            assert resp["success"] is True, (tool, resp)
            assert "error_kind" not in resp
        assert set(other.session_keys("set")) == {key}
        assert other.session_keys("delete") == [key]
