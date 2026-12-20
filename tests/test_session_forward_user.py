"""Forwarding the caller's ``user`` (T-prismind-forward-caller-user, F1).

Scope B (human ruling msg-338, design msg-360 / msg-362):

- ``start_session`` reads under the ``user`` the caller passes. The value
  affects that one call only: it is not remembered as the server's current
  user, and the caller's choice never redirects a later write.
- ``end_session`` / ``save_session`` / ``update_session_progress`` keep
  writing under the server-resolved user. A ``user`` argument on them can
  only make the call fail: a value different from the resolved user is
  refused before any store access.
- A ``user`` field that is present but cannot name a partition (JSON null,
  non-string, ``""``, whitespace only, containing ``:``) is refused, never
  replaced by the default.

These rules hold on the legacy network app (``unauthenticated-legacy``),
which is the CallAuth ``call`` gets. With a principal (stdio, principal
socket) the follow-up's uniform rule applies instead
(``TestPrincipalPathsIgnoreF1``).

The behavioural tests run through ``PrismindServer._handle_tool_call`` so a
missing dispatcher line fails them. The exceptions are the method-level tests
(``test_method_level_none_still_means_omitted``,
``TestU4bMatchingUserKeepsTracking::test_direct_method_caller_keeps_tracking``
and ``test_u8f_mismatch_stops_at_the_single_resolution``), which call
``SessionTools`` directly, and the U6 schema tests, which inspect ``TOOLS``.
The store and fixtures are the ones of
``tests/test_session_thread_partition.py``.
"""

import asyncio
import json
from unittest.mock import patch

import pytest

from spirrow_prismind.call_auth import CallAuth
from spirrow_prismind.server import TOOLS
from spirrow_prismind.tools.session_tools import SessionPartitionError
from tests.test_session_thread_partition import (  # noqa: F401  (fixtures)
    AUTHOR,
    DEFAULT_USER,
    LEGACY_PREFIX,
    PROJECT,
    THREAD_PREFIX,
    _split_thread_key,
    call,
    server,
    store,
    tools,
)

OTHER_USER = "takahito"
WRITE_TOOLS = ("end_session", "save_session", "update_session_progress")
ALL_FOUR = ("start_session",) + WRITE_TOOLS
INVALID_USERS = (None, "", "  ", "a:b", 123, ["x"])


def _legacy_key(user: str, author: str = "") -> str:
    return f"{LEGACY_PREFIX}{PROJECT}:{user}" + (f":{author}" if author else "")


def _session_keys_users(store) -> set[str]:
    users = set()
    for _, key in store.partition_calls():
        if key.startswith(THREAD_PREFIX):
            users.add(_split_thread_key(key)["user"])
        elif key.startswith(LEGACY_PREFIX):
            users.add(key[len(LEGACY_PREFIX):].split(":")[1])
    return users


def _write_args(name: str) -> dict:
    args = {"project": PROJECT}
    if name == "update_session_progress":
        args["current_task"] = "t"
    else:
        args["summary"] = "s"
    return args


def _tool_schema(name: str) -> dict:
    for tool in TOOLS:
        if tool.name == name:
            return tool.inputSchema
    raise AssertionError(name)


# --------------------------------------------------------------------------
# U1 — start_session reads under the explicit user (key and partition echo)
# --------------------------------------------------------------------------


class TestU1StartSessionForwardsUser:
    def test_unthreaded_read_uses_the_explicit_user_key(self, server, store):
        out = call(server, "start_session", {"project": PROJECT, "user": OTHER_USER})

        assert out["success"] is True
        assert _session_keys_users(store) == {OTHER_USER}
        assert ("get", _legacy_key(OTHER_USER)) in store.calls

    def test_threaded_read_key_and_partition_echo_are_the_explicit_user(
        self, server, store
    ):
        store.register(AUTHOR, user=OTHER_USER)
        store.calls.clear()

        out = call(server, "start_session", {
            "project": PROJECT, "user": OTHER_USER, "author": AUTHOR, "thread": "T1",
        })

        assert out["success"] is True
        assert out["partition"]["user"] == OTHER_USER
        read = store.session_keys("get")
        assert read and all(_split_thread_key(k)["user"] == OTHER_USER for k in read)


# --------------------------------------------------------------------------
# U2 — omitting user changes nothing, on all four tools
# --------------------------------------------------------------------------


class TestU2OmittedUserUnchanged:
    @pytest.mark.parametrize("name", ALL_FOUR)
    def test_key_and_echo_are_the_default_user(self, server, store, name):
        args = {"author": AUTHOR, "thread": "T1"}
        args.update(_write_args(name) if name in WRITE_TOOLS else {"project": PROJECT})

        out = call(server, name, args)

        assert out["success"] is True
        assert out["partition"]["user"] == DEFAULT_USER
        assert _session_keys_users(store) == {DEFAULT_USER}

    def test_start_session_without_user_still_sets_current_user(self, server, tools):
        call(server, "start_session", {"project": PROJECT})

        assert tools._current_user == DEFAULT_USER


# --------------------------------------------------------------------------
# U3 — a present but invalid user on start_session is refused
# --------------------------------------------------------------------------


class TestU3StartSessionRejectsInvalidUser:
    @pytest.mark.parametrize("value", INVALID_USERS, ids=repr)
    def test_rejected_with_zero_store_calls(self, server, store, value):
        out = call(server, "start_session", {"project": PROJECT, "user": value})

        assert out["success"] is False
        assert "user" in out["error"]
        assert store.calls == []

    def test_absent_user_is_accepted(self, server):
        out = call(server, "start_session", {"project": PROJECT})

        assert out["success"] is True

    def test_method_level_none_still_means_omitted(self, tools, store):
        ctx = tools.start_session(project=PROJECT, user=None)

        assert ctx.user == DEFAULT_USER


# --------------------------------------------------------------------------
# U4 — an explicit user is not sticky
# --------------------------------------------------------------------------


class TestU4ExplicitUserNotSticky:
    def test_later_save_without_user_writes_under_default(self, server, store, tools):
        call(server, "start_session", {"project": PROJECT, "user": OTHER_USER})
        store.calls.clear()

        out = call(server, "save_session", {"project": PROJECT, "summary": "s"})

        assert out["success"] is True
        assert tools._current_user is None
        assert store.session_keys("set") == [_legacy_key(DEFAULT_USER)]

    def test_explicit_read_leaves_server_state_and_pointer_untouched(
        self, server, store, tools
    ):
        call(server, "start_session", {"project": PROJECT, "user": OTHER_USER})

        assert tools._current_user is None
        assert tools._current_project is None
        assert tools._session_start is None
        assert not [k for op, k in store.calls if op == "set"]


# --------------------------------------------------------------------------
# U4b — a caller-sent user equal to the server user keeps session tracking
# (PR #49 gate round 1, objection 2), and direct method callers are unchanged
# --------------------------------------------------------------------------

PROJECT_B = "projB"


def _key_project(key: str) -> str:
    if key.startswith(THREAD_PREFIX):
        return _split_thread_key(key)["project"]
    return key[len(LEGACY_PREFIX):].split(":")[0]


class TestU4bMatchingUserKeepsTracking:
    def test_matching_user_tracks_like_omission(self, server, store, tools):
        out = call(server, "start_session", {"project": PROJECT, "user": DEFAULT_USER})

        assert out["success"] is True
        assert tools._current_user == DEFAULT_USER
        assert tools._current_project == PROJECT
        assert tools._session_start is not None
        assert [k for op, k in store.calls if op == "set"], "pointer not written"

    def test_a_then_b_with_matching_user_then_project_omitting_write_targets_b(
        self, server, store, tools
    ):
        tools.project_tools.registered.add(PROJECT_B)
        call(server, "start_session", {"project": PROJECT})
        call(server, "start_session", {"project": PROJECT_B, "user": DEFAULT_USER})
        store.calls.clear()

        out = call(server, "save_session", {"summary": "s"})

        assert out["success"] is True
        written = store.session_keys("set")
        assert written and all(_key_project(k) == PROJECT_B for k in written)

    def test_direct_method_caller_keeps_tracking(self, tools, store):
        tools.start_session(project=PROJECT, user=OTHER_USER)

        assert tools._current_user == OTHER_USER
        assert tools._current_project == PROJECT


class TestU4cForeignReadKeepsActiveSession:
    """A foreign-user read during an active session leaves that session as it
    was (PR #49 gate round 2, objection 2)."""

    def test_tracking_and_project_omitting_write_stay_on_a(
        self, server, store, tools
    ):
        tools.project_tools.registered.add(PROJECT_B)
        call(server, "start_session", {"project": PROJECT})
        before = (tools._current_user, tools._current_project, tools._session_start)
        assert before[0] == DEFAULT_USER and before[1] == PROJECT
        assert before[2] is not None

        out = call(server, "start_session", {"project": PROJECT_B, "user": OTHER_USER})
        assert out["success"] is True
        assert (
            tools._current_user, tools._current_project, tools._session_start
        ) == before
        store.calls.clear()

        saved = call(server, "save_session", {"summary": "s"})

        assert saved["success"] is True
        written = store.session_keys("set")
        assert written == [_legacy_key(DEFAULT_USER)]
        assert _key_project(written[0]) == PROJECT


# --------------------------------------------------------------------------
# U5 — identities are resolved under the explicit user only
# --------------------------------------------------------------------------


class TestU5NoFallbackToDefaultIdentities:
    def test_author_registered_only_under_default_is_not_found(self, server, store):
        out = call(server, "start_session", {
            "project": PROJECT, "user": OTHER_USER, "author": AUTHOR, "thread": "T1",
        })

        assert out["success"] is False
        assert out["error_kind"] == "partition_not_found"
        assert "partition" not in out
        assert store.session_keys("get") == []


# --------------------------------------------------------------------------
# U6 — schema: only start_session declares user
# --------------------------------------------------------------------------


class TestU6Schema:
    def test_start_session_declares_optional_string_user(self):
        schema = _tool_schema("start_session")

        assert schema["properties"]["user"]["type"] == "string"
        assert "user" not in schema.get("required", [])

    @pytest.mark.parametrize("name", WRITE_TOOLS)
    def test_write_tools_do_not_declare_user(self, name):
        assert "user" not in _tool_schema(name)["properties"]


# --------------------------------------------------------------------------
# U8 — the write tools refuse a user that differs from the resolved one
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", WRITE_TOOLS)
class TestU8WriteToolsRefuseOnlyMismatch:
    def test_a_matching_default_user_succeeds(self, server, store, name):
        out = call(server, name, {**_write_args(name), "user": DEFAULT_USER})

        assert out["success"] is True
        assert store.session_keys("set") == [_legacy_key(DEFAULT_USER)]

    def test_b_different_user_rejected_with_zero_store_calls(
        self, server, store, name
    ):
        out = call(server, name, {**_write_args(name), "user": OTHER_USER})

        assert out["success"] is False
        assert store.calls == []
        # The refusal does not name the server-resolved user (gate round 4).
        assert DEFAULT_USER not in out["error"]

    def test_c_matching_current_user_succeeds_under_it(
        self, server, store, tools, name
    ):
        tools._current_user = "Y"

        out = call(server, name, {**_write_args(name), "user": "Y"})

        assert out["success"] is True
        assert store.session_keys("set") == [_legacy_key("Y")]

    def test_d_configured_default_rejected_when_current_user_differs(
        self, server, store, tools, name
    ):
        tools._current_user = "Y"

        out = call(server, name, {**_write_args(name), "user": DEFAULT_USER})

        assert out["success"] is False
        assert store.calls == []
        # Nor the active user it resolved to (gate round 4).
        assert "'Y'" not in out["error"]

    @pytest.mark.parametrize("value", (None, "a:b"), ids=repr)
    def test_e_invalid_user_rejected(self, server, store, name, value):
        out = call(server, name, {**_write_args(name), "user": value})

        assert out["success"] is False
        assert store.calls == []


METHODS = {
    "end_session": "end_session",
    "save_session": "save_session",
    "update_session_progress": "update_progress",
}


@pytest.mark.parametrize("name", WRITE_TOOLS)
def test_u8f_mismatch_stops_at_the_single_resolution(tools, store, name):
    method = getattr(tools, METHODS[name])
    original = tools._resolve_partition
    with patch.object(
        tools, "_resolve_partition", side_effect=original
    ) as spy:
        with pytest.raises(SessionPartitionError):
            method(project=PROJECT, require_user=OTHER_USER)

    assert spy.call_count == 1
    assert store.calls == []


# --------------------------------------------------------------------------
# Principal paths: F1 is legacy-only (merge with develop's CallAuth work)
# --------------------------------------------------------------------------


PRINCIPAL = "alice"  # differs from DEFAULT_USER, the configured user_name


def _call_as(srv, name: str, args: dict, auth) -> dict:
    """Like ``call`` but with an injected CallAuth (stdio / principal socket)."""
    out = asyncio.run(srv._handle_tool_call(name, args, auth))
    return json.loads(out[0].text)


class TestPrincipalPathsIgnoreF1:
    """With a principal, the follow-up's uniform rule applies to the four F1
    tools, not F1 (T-prismind-session-user-from-authenticated-principal,
    "base with #49" rule msg-524; this thread's C2'). F1's cross-user
    ``start_session`` read exists only on the legacy app, which every other
    test in this module uses."""

    @pytest.mark.parametrize("auth_kind", ["stdio", "uds"])
    def test_start_session_foreign_user_refused_without_store_access(
        self, server, store, auth_kind
    ):
        principal = DEFAULT_USER if auth_kind == "stdio" else PRINCIPAL
        auth = CallAuth.stdio(principal) if auth_kind == "stdio" else CallAuth.uds(principal)
        out = _call_as(server, "start_session",
                       {"project": PROJECT, "user": OTHER_USER}, auth)
        assert out["success"] is False
        assert out["error"] == "user_mismatch"
        assert store.partition_calls() == []

    @pytest.mark.parametrize("args", [{}, {"user": None}], ids=["omitted", "null"])
    def test_start_session_reads_principal_partition(self, server, store, args):
        """Omitted or ``null`` ``user`` means the principal (develop's rule;
        F1's refusal of ``null`` does not apply here)."""
        out = _call_as(server, "start_session",
                       {"project": PROJECT, **args}, CallAuth.uds(PRINCIPAL))
        assert out["success"] is True
        assert _session_keys_users(store) == {PRINCIPAL}

    @pytest.mark.parametrize("auth_kind", ["stdio", "uds"])
    @pytest.mark.parametrize("name", ALL_FOUR)
    def test_no_principal_refused_before_f1(self, server, store, name, auth_kind):
        """A call develop refuses (no usable principal) stays refused; it
        never falls through to F1's legacy handling."""
        auth = CallAuth.stdio(None) if auth_kind == "stdio" else CallAuth.uds(None)
        args = {"project": PROJECT} if name == "start_session" else _write_args(name)
        out = _call_as(server, name, {**args, "user": OTHER_USER}, auth)
        assert out["success"] is False
        assert out["error"] == "principal_required"
        assert store.partition_calls() == []

    @pytest.mark.parametrize("name", WRITE_TOOLS)
    def test_write_with_configured_user_refused_when_principal_differs(
        self, server, store, name
    ):
        """C3' / Obj-5-2: principal P, configured user D, explicit ``user`` D,
        P != D. The write partition is P, so D is refused and nothing is
        written (no comparison against the configured user lets it through)."""
        out = _call_as(server, name, {**_write_args(name), "user": DEFAULT_USER},
                       CallAuth.uds(PRINCIPAL))
        assert out["success"] is False
        assert out["error"] == "user_mismatch"
        assert store.partition_calls() == []

    @pytest.mark.parametrize("name", WRITE_TOOLS)
    def test_write_without_user_lands_under_principal(self, server, store, name):
        """The principal decides the write partition on this path."""
        out = _call_as(server, name, _write_args(name), CallAuth.uds(PRINCIPAL))
        assert out["success"] is True
        assert _session_keys_users(store) == {PRINCIPAL}
