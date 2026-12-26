"""The session tools' ``user`` on the principal paths.

F1 (T-prismind-forward-caller-user, PR #49) made the legacy network app
read under the caller's ``user`` on ``start_session`` and refuse a
mismatching ``user`` on the three session writes. The ruling msg-1123
(Takahito, 2026-12-25) withdrew it: on the legacy app the four tools ignore
``user`` again, as on ``d3688d5`` (pinned by
``tests/test_legacy_user_frozen.py`` and, in the shape Magickit sends,
``tests/test_session_magickit_user_shape.py``).

What stays here is the principal rule (stdio, principal socket), and the
schema check that the four session tools declare no ``user``. The store and
fixtures are the ones of ``tests/test_session_thread_partition.py``.
"""

import asyncio
import json

import pytest

from spirrow_prismind.call_auth import CallAuth
from spirrow_prismind.server import TOOLS
from tests.test_session_thread_partition import (  # noqa: F401  (fixtures)
    DEFAULT_USER,
    LEGACY_PREFIX,
    PROJECT,
    THREAD_PREFIX,
    _split_thread_key,
    server,
    store,
    tools,
)

OTHER_USER = "takahito"
WRITE_TOOLS = ("end_session", "save_session", "update_session_progress")
ALL_FOUR = ("start_session",) + WRITE_TOOLS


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


@pytest.mark.parametrize("name", ALL_FOUR)
def test_session_tools_do_not_declare_user(name):
    assert "user" not in _tool_schema(name)["properties"]


# --------------------------------------------------------------------------
# Principal paths: the four session tools follow the principal rule
# --------------------------------------------------------------------------


PRINCIPAL = "alice"  # differs from DEFAULT_USER, the configured user_name


def _call_as(srv, name: str, args: dict, auth) -> dict:
    """Like ``call`` but with an injected CallAuth (stdio / principal socket)."""
    out = asyncio.run(srv._handle_tool_call(name, args, auth))
    return json.loads(out[0].text)


class TestPrincipalPathsSessionUser:
    """With a principal (stdio, principal socket) the uniform rule of
    T-prismind-session-user-from-authenticated-principal applies to the four
    session tools. F1's legacy handling was removed (ruling msg-1123); these
    tests keep the principal rule pinned."""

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
        """Omitted or ``null`` ``user`` means the principal."""
        out = _call_as(server, "start_session",
                       {"project": PROJECT, **args}, CallAuth.uds(PRINCIPAL))
        assert out["success"] is True
        assert _session_keys_users(store) == {PRINCIPAL}

    @pytest.mark.parametrize("auth_kind", ["stdio", "uds"])
    @pytest.mark.parametrize("name", ALL_FOUR)
    def test_no_principal_refused(self, server, store, name, auth_kind):
        """A call with no usable principal is refused before any store access."""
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


# --------------------------------------------------------------------------
# start_session returns its own timestamp under an interleaved call
# --------------------------------------------------------------------------


def test_start_session_returns_its_own_started_at_when_interleaved(tools, monkeypatch):
    """A second start_session on the same instance, run while the first is
    inside ``memory.set_current_project``, must not swap its timestamp into
    the first call's returned context (PR #78 gate round 1)."""
    from datetime import datetime

    inner = {}
    real = tools.memory.set_current_project

    def interleave(user, project):
        real(user, project)
        if not inner:
            inner["first"] = tools._session_start
            inner["ctx"] = tools.start_session(project=PROJECT)
            # Stand-in for the second call's timestamp, distinct from the
            # first even at a coarse clock resolution.
            tools._session_start = datetime(2000, 1, 1)

    monkeypatch.setattr(tools.memory, "set_current_project", interleave)
    ctx = tools.start_session(project=PROJECT)
    assert ctx.started_at == inner["first"]
    assert ctx.started_at != datetime(2000, 1, 1)
