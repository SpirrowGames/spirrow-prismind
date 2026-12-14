"""SessionState ``embodiment`` values (spirrow-prismind T-prismind-embodiment-duet-app).

R-1 of spirrow-mindwire T-noether-duet-background-identity (msg-11815 D-3):
``duet_app`` is a self-declared runtime form a SessionState may carry. The
three done-conditions are pinned here:

1. ``duet_app`` passes validation (``TestValidateEmbodiment``,
   ``TestSchemaEnumsFromOneSource``);
2. it is stored and read back as ``duet_app`` (``TestDuetAppRoundTrip``);
3. unknown values are still refused, without relying on the MCP SDK's schema
   validation (``TestUnknownValuesRefused``, ``TestStartSessionRefusesUnknown``).

Every dispatch test calls ``PrismindServer._handle_tool_call`` directly, so no
SDK schema validation runs in front of it.
"""

import asyncio
import json
from unittest.mock import MagicMock

import pytest

from spirrow_prismind.integrations import EMBODIMENT_VALUES as REEXPORTED_VALUES
from spirrow_prismind.integrations.memory_client import (
    EMBODIMENT_VALUES,
    EmbodimentValueError,
    SessionState,
    validate_embodiment,
)
from spirrow_prismind.server import TOOLS, PrismindServer
from spirrow_prismind.tools.session_tools import SessionTools
from tests.mocks import MockRAGClient
from tests.test_session_thread_partition import (
    DEFAULT_USER,
    PROJECT,
    REGISTERED,
    FakeProjectTools,
    RecordingStore,
)

AUTHOR = "Heisenberg"

EMBODIMENT_TOOLS = (
    "start_session",
    "end_session",
    "save_session",
    "update_session_progress",
)

# dispatch tool name -> SessionTools method name, for the three write paths
WRITE_TOOLS = {
    "end_session": "end_session",
    "save_session": "save_session",
    "update_session_progress": "update_progress",
}

UNKNOWN_VALUES = ["cli_robot", "Duet_App", ""]
UNKNOWN_IDS = ["unknown-word", "case-variant", "empty-str"]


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
    out = asyncio.run(srv._handle_tool_call(name, args))
    return json.loads(out[0].text)


def direct_write(tools: SessionTools, method: str, **kwargs):
    return getattr(tools, method)(project=PROJECT, author=AUTHOR, **kwargs)


def stored_state(store, thread: str = "") -> SessionState:
    state = store.get_session_state(PROJECT, DEFAULT_USER, AUTHOR, thread)
    assert state is not None
    return state


def session_sets(store) -> list[str]:
    return store.session_keys("set")


# --------------------------------------------------------------------------
# 1 — duet_app passes validation
# --------------------------------------------------------------------------


class TestValidateEmbodiment:
    def test_duet_app_is_a_declared_value(self):
        assert "duet_app" in EMBODIMENT_VALUES
        assert REEXPORTED_VALUES is EMBODIMENT_VALUES

    @pytest.mark.parametrize("value", [*EMBODIMENT_VALUES, None])
    def test_every_declared_value_and_none_pass(self, value):
        validate_embodiment(value)

    @pytest.mark.parametrize(
        "value",
        [*UNKNOWN_VALUES, " duet_app", "DUET_APP", 0, False, [], {}],
        ids=[*UNKNOWN_IDS, "leading-space", "upper", "zero", "false", "list", "dict"],
    )
    def test_anything_else_raises(self, value):
        with pytest.raises(EmbodimentValueError):
            validate_embodiment(value)

    def test_error_names_the_allowed_values(self):
        with pytest.raises(EmbodimentValueError) as exc:
            validate_embodiment("cli_robot")
        for v in EMBODIMENT_VALUES:
            assert v in str(exc.value)

    def test_error_is_a_value_error(self):
        assert issubclass(EmbodimentValueError, ValueError)


class TestSchemaEnumsFromOneSource:
    @pytest.mark.parametrize("tool_name", EMBODIMENT_TOOLS)
    def test_schema_enum_matches_embodiment_values(self, tool_name):
        tool = next(t for t in TOOLS if t.name == tool_name)
        enum = tool.inputSchema["properties"]["embodiment"]["enum"]
        assert enum == [*EMBODIMENT_VALUES, None]
        assert "duet_app" in enum


# --------------------------------------------------------------------------
# 2 — duet_app is stored and read back as duet_app
# --------------------------------------------------------------------------


class TestDuetAppRoundTrip:
    @pytest.mark.parametrize("method", sorted(WRITE_TOOLS.values()))
    def test_direct_write_stores_duet_app(self, tools, store, method):
        direct_write(tools, method, embodiment="duet_app")

        state = stored_state(store)
        assert state.embodiment == "duet_app"
        raw = store.get(session_sets(store)[-1]).value
        assert raw["embodiment"] == "duet_app"
        assert SessionState.from_dict(raw).embodiment == "duet_app"

    @pytest.mark.parametrize("method", sorted(WRITE_TOOLS.values()))
    def test_none_keeps_duet_app(self, tools, store, method):
        direct_write(tools, method, embodiment="duet_app")
        direct_write(tools, method, embodiment=None)

        assert stored_state(store).embodiment == "duet_app"

    @pytest.mark.parametrize("tool_name", sorted(WRITE_TOOLS))
    def test_dispatch_stores_duet_app(self, server, store, tool_name):
        resp = call(server, tool_name, {
            "project": PROJECT, "author": AUTHOR, "embodiment": "duet_app",
        })

        assert resp["success"] is True
        assert stored_state(store).embodiment == "duet_app"

    def test_thread_partition_stores_duet_app(self, tools, store):
        tools.save_session(
            project=PROJECT, author=AUTHOR, thread="T-x", embodiment="duet_app",
        )

        assert stored_state(store, thread="T-x").embodiment == "duet_app"
        ctx = tools.start_session(project=PROJECT, author=AUTHOR, thread="T-x")
        assert ctx.thread_state == "found"

    @pytest.mark.parametrize("value", UNKNOWN_VALUES, ids=UNKNOWN_IDS)
    def test_legacy_record_with_refused_value_stays_readable(self, tools, store, value):
        # A record stored before run-time validation, by a direct caller,
        # may hold a value validate_embodiment now refuses. Reading it must
        # still succeed and keep the stored value as it was.
        tools.save_session(
            project=PROJECT, author=AUTHOR, embodiment="duet_app",
            blockers=["legacy-marker"],
        )
        key = session_sets(store)[-1]
        raw = dict(store.get(key).value)
        raw["embodiment"] = value
        store.set(key, raw)

        assert SessionState.from_dict(raw).embodiment == value
        assert stored_state(store).embodiment == value
        # The saved record itself is restored, not a fresh context.
        ctx = tools.start_session(project=PROJECT, author=AUTHOR)
        assert ctx.blockers == ["legacy-marker"]


# --------------------------------------------------------------------------
# 3 — unknown values are refused, before any session key is written
# --------------------------------------------------------------------------


class TestUnknownValuesRefused:
    @pytest.mark.parametrize("value", UNKNOWN_VALUES, ids=UNKNOWN_IDS)
    @pytest.mark.parametrize("method", sorted(WRITE_TOOLS.values()))
    def test_direct_call_raises_and_writes_nothing(self, tools, store, method, value):
        with pytest.raises(EmbodimentValueError):
            direct_write(tools, method, embodiment=value)

        assert session_sets(store) == []

    @pytest.mark.parametrize("value", UNKNOWN_VALUES, ids=UNKNOWN_IDS)
    @pytest.mark.parametrize("tool_name", sorted(WRITE_TOOLS))
    def test_dispatch_answers_failure_and_writes_nothing(
        self, server, store, tool_name, value,
    ):
        resp = call(server, tool_name, {
            "project": PROJECT, "author": AUTHOR, "embodiment": value,
        })

        assert resp["success"] is False
        assert "duet_app" in resp["error"]
        assert "thread_state" not in resp
        assert "partition" not in resp
        assert session_sets(store) == []

    @pytest.mark.parametrize("value", UNKNOWN_VALUES, ids=UNKNOWN_IDS)
    @pytest.mark.parametrize("method", sorted(WRITE_TOOLS.values()))
    def test_existing_record_is_unchanged(self, tools, store, method, value):
        direct_write(tools, method, embodiment="duet_app", blockers=["before"])
        before = dict(store.get(session_sets(store)[-1]).value)
        store.calls.clear()

        with pytest.raises(EmbodimentValueError):
            direct_write(tools, method, embodiment=value, blockers=["after"])

        assert session_sets(store) == []
        assert stored_state(store).embodiment == "duet_app"
        assert stored_state(store).to_dict() == SessionState.from_dict(before).to_dict()


class TestStartSessionRefusesUnknown:
    @pytest.mark.parametrize("value", UNKNOWN_VALUES, ids=UNKNOWN_IDS)
    def test_unknown_value_is_refused_before_session_tools(self, server, store, value):
        spy = MagicMock(wraps=server._session_tools.start_session)
        server._session_tools.start_session = spy

        resp = call(server, "start_session", {
            "project": PROJECT, "author": AUTHOR, "embodiment": value,
        })

        assert resp["success"] is False
        assert "duet_app" in resp["error"]
        spy.assert_not_called()
        assert store.partition_calls() == []

    @pytest.mark.parametrize("value", [*EMBODIMENT_VALUES, None])
    def test_declared_values_pass(self, server, value):
        resp = call(server, "start_session", {
            "project": PROJECT, "author": AUTHOR, "embodiment": value,
        })

        assert resp["success"] is True

    @pytest.mark.parametrize("value", [*EMBODIMENT_VALUES])
    def test_declared_value_is_validated_but_not_recorded(self, server, tools, store, value):
        tools.save_session(
            project=PROJECT, author=AUTHOR, embodiment="terminal_coding_agent",
        )
        store.calls.clear()

        resp = call(server, "start_session", {
            "project": PROJECT, "author": AUTHOR, "embodiment": value,
        })

        assert resp["success"] is True
        assert session_sets(store) == []
        assert stored_state(store).embodiment == "terminal_coding_agent"

    def test_schema_does_not_promise_recording(self):
        tool = next(t for t in TOOLS if t.name == "start_session")
        prop = tool.inputSchema["properties"]["embodiment"]["description"]
        assert "not recorded" in prop
        assert "not recorded" in tool.description
