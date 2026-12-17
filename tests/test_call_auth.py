"""PR-1a of T-prismind-session-user-from-authenticated-principal.

Design r3 (msg-520) as amended by r4 (msg-522), r5 (msg-524), r6 (msg-526),
r7 (msg-529) and r8 (msg-531). This module covers the classification,
``CallAuth`` plumbing, the stdio resolver, the dispatch-level conflict test,
and the ``delete_knowledge`` refusal. Network (legacy) compatibility with the
base revision is in ``tests/test_legacy_user_frozen.py``.
"""

import ast
import asyncio
import copy
import inspect
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.types import Tool

import spirrow_prismind.server as server_mod
from spirrow_prismind.call_auth import (
    LEGACY_USER,
    MODE_LEGACY,
    MODE_STDIO,
    REFUSED_TOOLS,
    UNSCOPED,
    USER_SCOPED,
    CallAuth,
    build_inventory,
    unscoped,
    user_scoped,
)
from spirrow_prismind.integrations.memory_client import Identity, SessionState
from spirrow_prismind.server import TOOL_USER_SCOPE, TOOLS, PrismindServer
from spirrow_prismind.tools.session_tools import SessionTools
from tests.mocks import MockMemoryClient, MockRAGClient
from tests.test_session_thread_partition import FakeProjectTools

ALICE = "Alice"

# r2 fact 1 as it holds on the base d3688d5 (no get_knowledge there), plus the
# session tools and list_context_authors (r2 §1, r7 §3, r8 A14).
EXPECTED_USER_SCOPED = {
    "start_session", "end_session", "save_session", "update_session_progress",
    "list_sessions", "delete_session", "list_context_authors",
    "get_identity", "upsert_identity", "delete_knowledge",
    "update_task_status", "add_task", "get_task", "delete_task", "update_task",
}


# --------------------------------------------------------------------------
# Classification and coverage (a regression guard only, r3 A6 / r8 B26)
# --------------------------------------------------------------------------


class TestClassificationCoverage:
    def test_every_tool_is_classified_once(self):
        names = [t.name for t in TOOLS]
        assert len(names) == len(set(names))
        assert set(TOOL_USER_SCOPE) == set(names)
        assert set(TOOL_USER_SCOPE.values()) <= {USER_SCOPED, UNSCOPED}

    def test_user_scoped_set_is_the_reviewed_inventory(self):
        scoped = {n for n, s in TOOL_USER_SCOPE.items() if s == USER_SCOPED}
        assert scoped == EXPECTED_USER_SCOPED
        assert len(scoped) == 15

    def test_every_tool_declaring_user_is_user_scoped(self):
        for tool in TOOLS:
            if "user" in tool.inputSchema.get("properties", {}):
                assert TOOL_USER_SCOPE[tool.name] == USER_SCOPED, tool.name

    def test_legacy_table_covers_every_user_scoped_tool(self):
        scoped = {n for n, s in TOOL_USER_SCOPE.items() if s == USER_SCOPED}
        assert set(LEGACY_USER) == scoped - set(REFUSED_TOOLS)
        assert set(REFUSED_TOOLS) <= scoped

    def test_inventory_rejects_duplicates_and_rebuilds(self):
        a = Tool(name="a", description="", inputSchema={"type": "object"})
        with pytest.raises(ValueError):
            build_inventory([unscoped(a), user_scoped(a)])
        tools, scopes = build_inventory([user_scoped(a)])
        again, scopes2 = build_inventory([unscoped(a)])
        assert tools == again == [a]
        assert scopes == {"a": USER_SCOPED} and scopes2 == {"a": UNSCOPED}

    def test_delete_knowledge_is_described_as_unavailable(self):
        (tool,) = [t for t in TOOLS if t.name == "delete_knowledge"]
        assert "unavailable" in tool.description
        assert "tool_not_available" in tool.description

    def test_only_effective_user_reads_user_argument(self):
        """No code in server.py but ``_effective_user`` reads ``args["user"]``."""
        tree = ast.parse(inspect.getsource(server_mod))
        readers: set[str] = set()

        def reads_user(node: ast.AST) -> bool:
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.slice, ast.Constant)
                and node.slice.value == "user"
                and isinstance(node.value, ast.Name)
            ):
                return True
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("get", "pop", "setdefault")
                and isinstance(node.func.value, ast.Name)
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "user"
            ):
                return True
            return False

        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(fn):
                    if reads_user(node):
                        readers.add(fn.name)
        assert readers == {"_effective_user"}


# --------------------------------------------------------------------------
# CallAuth construction
# --------------------------------------------------------------------------


class TestCallAuth:
    def test_stdio_and_legacy(self):
        assert CallAuth.stdio("Carol") == CallAuth("Carol", MODE_STDIO)
        assert CallAuth.legacy() == CallAuth(None, MODE_LEGACY)

    @pytest.mark.parametrize("user_name", [None, "", "   ", 5])
    def test_stdio_without_usable_user_name_has_no_principal(self, user_name):
        assert CallAuth.stdio(user_name) == CallAuth(None, MODE_STDIO)

    @pytest.mark.parametrize("principal, mode", [
        ("", MODE_STDIO), ("  ", MODE_STDIO), ("Bob", MODE_LEGACY), ("Bob", "uds"),
    ])
    def test_inconsistent_auth_is_refused(self, principal, mode):
        with pytest.raises(ValueError):
            CallAuth(principal, mode)


@asynccontextmanager
async def _fake_stdio():
    yield (None, None)


class TestStdioConstructor:
    """A8: stdio's principal is the configured user_name."""

    def test_stdio_server_builds_principal_from_user_name(self):
        srv = PrismindServer()
        srv.config = SimpleNamespace(user_name="Carol")
        srv.server.run = AsyncMock()
        with patch.object(server_mod, "stdio_server", _fake_stdio):
            asyncio.run(srv.run())
        assert srv._call_auth() == CallAuth.stdio("Carol")

    def test_sse_server_is_legacy(self):
        srv = PrismindServer()
        srv.config = SimpleNamespace(user_name="Carol")
        with patch.object(server_mod, "serve_sse", AsyncMock()):
            asyncio.run(srv.run_sse("127.0.0.1", 0))
        assert srv._call_auth() == CallAuth.legacy()

    @pytest.mark.parametrize("config", [
        None, SimpleNamespace(user_name=""), SimpleNamespace(user_name="  "),
    ], ids=["missing", "empty", "blank"])
    def test_stdio_without_user_name_has_no_principal(self, config):
        srv = PrismindServer()
        srv.config = config
        srv._transport = "stdio"
        assert srv._call_auth() == CallAuth(None, MODE_STDIO)

    def test_unstarted_server_is_legacy(self):
        srv = PrismindServer()
        srv.config = SimpleNamespace(user_name="Carol")
        assert srv._call_auth() == CallAuth.legacy()

    def test_handle_tool_call_builds_auth_per_message(self):
        srv = PrismindServer()
        srv._initialized = True
        srv.config = SimpleNamespace(user_name="Carol")
        srv._transport = "stdio"
        seen = []

        def spy(name, args, auth=None):
            seen.append(auth)
            return {"success": True}

        srv._dispatch_tool_sync = spy
        asyncio.run(srv._handle_tool_call("list_sessions", {}))
        srv.config = SimpleNamespace(user_name="Dave")
        asyncio.run(srv._handle_tool_call("list_sessions", {}))
        assert seen == [CallAuth.stdio("Carol"), CallAuth.stdio("Dave")]


# --------------------------------------------------------------------------
# The stdio resolver, at dispatch level, over every user_scoped tool
# --------------------------------------------------------------------------

# tool -> (owner attribute, method, minimal args, whether the method gets user)
DISPATCH = {
    "start_session": ("_session_tools", "start_session", {}, True),
    "end_session": ("_session_tools", "end_session", {}, True),
    "save_session": ("_session_tools", "save_session", {}, True),
    "update_session_progress": ("_session_tools", "update_progress", {}, True),
    "list_sessions": ("_session_tools", "list_sessions", {}, True),
    "delete_session": ("_session_tools", "delete_session", {"project": "p"}, True),
    "list_context_authors": ("_session_tools", "list_context_authors", {"project": "p"}, False),
    "get_identity": ("_session_tools", "get_identity", {"identity_name": "X"}, True),
    "upsert_identity": ("_session_tools", "upsert_identity", {"identity_name": "X"}, True),
    "update_task_status": ("_progress_tools", "update_task_status", {"task_id": "T", "status": "done"}, True),
    "add_task": ("_progress_tools", "add_task", {"phase": "P", "task_id": "T", "name": "n"}, True),
    "get_task": ("_progress_tools", "get_task", {"task_id": "T"}, True),
    "delete_task": ("_progress_tools", "delete_task", {"task_id": "T"}, True),
    "update_task": ("_progress_tools", "update_task", {"task_id": "T"}, True),
}


def test_dispatch_table_covers_resolved_tools():
    assert set(DISPATCH) == set(LEGACY_USER)


def _spy_server():
    srv = PrismindServer()
    srv._initialized = True
    srv._project_tools = MagicMock()
    srv._session_tools = MagicMock()
    srv._progress_tools = MagicMock()
    return srv


ACCEPTED = {
    "omitted": {},
    "null": {"user": None},
    "same": {"user": ALICE},
    "alias": {"user": " alice "},
}
REFUSED = {
    "mismatch": ({"user": "Bob"}, "user_mismatch"),
    "empty": ({"user": ""}, "invalid_user"),
    "blank": ({"user": "   "}, "invalid_user"),
    "int": ({"user": 123}, "invalid_user"),
    "list": ({"user": [ALICE]}, "invalid_user"),
}


@pytest.mark.parametrize("tool", sorted(DISPATCH))
class TestStdioResolver:
    @pytest.mark.parametrize("case", sorted(ACCEPTED))
    def test_accepted_values_act_as_principal(self, tool, case):
        owner, method, args, gets_user = DISPATCH[tool]
        srv = _spy_server()
        out = srv._dispatch_tool_sync(
            tool, {**args, **ACCEPTED[case]}, CallAuth.stdio(ALICE)
        )
        assert "error" not in out or out.get("error") not in (
            "user_mismatch", "invalid_user",
        )
        m = getattr(getattr(srv, owner), method)
        assert m.call_count == 1
        if gets_user:
            assert m.call_args.kwargs["user"] == ALICE

    @pytest.mark.parametrize("case", sorted(REFUSED))
    def test_refused_values_reach_no_tool(self, tool, case):
        args_extra, code = REFUSED[case]
        _, _, args, _ = DISPATCH[tool]
        srv = _spy_server()
        out = srv._dispatch_tool_sync(tool, {**args, **args_extra}, CallAuth.stdio(ALICE))
        assert out["success"] is False
        assert out["error"] == code
        assert srv._session_tools.method_calls == []
        assert srv._progress_tools.method_calls == []


@pytest.mark.parametrize("config", [
    None, SimpleNamespace(user_name=""), SimpleNamespace(user_name="  "),
], ids=["missing", "empty", "blank"])
class TestStdioWithoutPrincipal:
    """Round-1 gate Obj-1: no usable user_name -> scoped calls refused, unscoped still work."""

    @pytest.mark.parametrize("tool", sorted(DISPATCH))
    @pytest.mark.parametrize("extra", [{}, {"user": ALICE}], ids=["omitted", "given"])
    def test_user_scoped_refused(self, config, tool, extra):
        srv = _spy_server()
        srv.config = config
        srv._transport = "stdio"
        _, _, args, _ = DISPATCH[tool]
        out = json.loads(asyncio.run(
            srv._handle_tool_call(tool, {**args, **extra})
        )[0].text)
        assert out["success"] is False
        assert out["error"] == "principal_required"
        assert srv._session_tools.method_calls == []
        assert srv._progress_tools.method_calls == []

    def test_unscoped_tool_still_reached(self, config):
        srv = _spy_server()
        srv.config = config
        srv._transport = "stdio"
        srv._progress_tools.get_progress.return_value = MagicMock(phases=[])
        asyncio.run(srv._handle_tool_call("get_progress", {"project": "p"}))
        assert srv._progress_tools.get_progress.call_count == 1


# --------------------------------------------------------------------------
# A8: dispatch-level conflict test with a real session store
# --------------------------------------------------------------------------


def _seed(store, user: str) -> None:
    store.save_session_state(SessionState(
        project="proj", user=user, author="A", thread="",
        current_phase=f"phase-{user}", current_task=f"task-{user}",
        last_completed=f"done-{user}", blockers=[f"blk-{user}"],
        notes=f"notes-{user}", last_summary=f"sum-{user}",
        next_action=f"next-{user}",
    ))


def _key(user: str) -> str:
    return f"prismind:session:proj:{user}:A"


SESSION_PREFIXES = ("prismind:session:", "prismind:thread_session:")


def _sessions(store) -> dict:
    """Every ordinary and threaded session entry, by key."""
    return {
        k: copy.deepcopy(e.value)
        for k, e in store._storage.items()
        if k.startswith(SESSION_PREFIXES)
    }


class TestConflictPrincipalWins:
    """Principal Alice, ``_current_user`` Bob, config Carol -> Alice only.

    All three users hold distinct sessions first, so the test shows which
    partition is read as well as which is written (round-1 gate Obj-2).
    """

    @pytest.fixture
    def setup(self):
        store = MockMemoryClient()
        for u in (ALICE, "Bob", "Carol"):
            _seed(store, u)
            # author "A" must be a registered identity of each user: the
            # legacy session tools resolve it (ADR-11, rev3 §1).
            store.save_identity(Identity(
                identity_name="A", user=u, independence_class="main-chain",
            ))
        tools = SessionTools(
            rag_client=MockRAGClient(), memory_client=store,
            sheets_client=MagicMock(), project_tools=FakeProjectTools(),
            user_name="Carol",
        )
        tools._current_user = "Bob"
        srv = PrismindServer()
        srv._initialized = True
        srv._project_tools = tools.project_tools
        srv._session_tools = tools
        srv.config = SimpleNamespace(user_name="Carol")
        before = _sessions(store)
        assert set(before) == {_key(u) for u in (ALICE, "Bob", "Carol")}
        return srv, store, before

    def _call(self, srv, tool, args):
        out = asyncio.run(srv._handle_tool_call(
            tool, {**args, "project": "proj", "author": "A"},
            auth=CallAuth.stdio(ALICE),
        ))
        return json.loads(out[0].text)

    def _changed_keys(self, store, before) -> set:
        """Keys added, removed or modified anywhere in the session store."""
        after = _sessions(store)
        return {k for k in set(before) | set(after) if before.get(k) != after.get(k)}

    def test_start_session_reads_alices_partition(self, setup):
        srv, store, before = setup
        out = self._call(srv, "start_session", {})
        assert out["success"] is True
        assert out["last_summary"] == f"sum-{ALICE}"
        assert out["current_phase"] == f"phase-{ALICE}"
        assert _sessions(store) == before
        assert store.get_current_project(ALICE).project_id == "proj"
        assert store.get_current_project("Bob") is None
        assert store.get_current_project("Carol") is None

    @pytest.mark.parametrize("tool, args, retained", [
        ("save_session", {"summary": "S"}, ("current_phase", "notes", "next_action")),
        ("end_session", {"summary": "S"}, ("current_phase", "current_task", "last_completed")),
        ("update_session_progress", {"current_task": "T"}, ("current_phase", "notes", "last_summary")),
    ])
    def test_write_lands_in_alice_with_alices_retained_fields(self, setup, tool, args, retained):
        srv, store, before = setup
        out = self._call(srv, tool, args)
        assert out["success"] is True
        assert self._changed_keys(store, before) == {_key(ALICE)}
        after = store.get(_key(ALICE)).value
        for field in retained:
            assert after[field] == before[_key(ALICE)][field], field
            assert after[field].endswith(ALICE), field


# --------------------------------------------------------------------------
# Each call carries its own auth
# --------------------------------------------------------------------------


class TestAuthIsPerCall:
    def test_interleaved_calls_never_share_auth(self):
        srv = _spy_server()
        seen: list[tuple[str, str]] = []

        def save(**kw):
            seen.append(("save", kw["user"]))
            if kw["user"] == ALICE:
                raise RuntimeError("boom mid-call")
            return MagicMock(partition=None)

        srv._session_tools.save_session.side_effect = save

        async def main():
            r1 = srv._dispatch_tool("save_session", {}, CallAuth.stdio(ALICE))
            r2 = srv._dispatch_tool("save_session", {}, CallAuth.stdio("Dave"))
            r3 = srv._dispatch_tool("save_session", {"user": "Bob"}, CallAuth.legacy())
            return await asyncio.gather(r1, r2, r3, return_exceptions=True)

        results = asyncio.run(main())
        assert isinstance(results[0], RuntimeError)
        assert seen == [("save", ALICE), ("save", "Dave"), ("save", None)]

    def test_absent_auth_is_built_per_call_not_inherited(self):
        srv = _spy_server()
        asyncio.run(srv._dispatch_tool("list_sessions", {}, CallAuth.stdio(ALICE)))
        asyncio.run(srv._dispatch_tool("list_sessions", {"user": "Bob"}))
        calls = srv._session_tools.list_sessions.call_args_list
        assert [c.kwargs["user"] for c in calls] == [ALICE, "Bob"]


# --------------------------------------------------------------------------
# r8 B21: delete_knowledge refused on every transport, nothing changes
# --------------------------------------------------------------------------


@pytest.mark.parametrize("auth", [CallAuth.stdio(ALICE), CallAuth.legacy()],
                         ids=["stdio", "network"])
def test_delete_knowledge_refused_pending_restoration(
    auth, knowledge_tools, mock_rag_client,
):
    """Refused until spirrow-prismind/T-prismind-delete-knowledge-restoration
    decides otherwise. Changing this refusal means changing this test."""
    added = knowledge_tools.add_knowledge(content="keep me", category="その他")
    assert added.success is True
    srv = PrismindServer()
    srv._initialized = True
    srv._project_tools = MagicMock()
    srv._knowledge_tools = knowledge_tools
    before = copy.deepcopy(mock_rag_client._storage)

    for user_arg in ({}, {"user": ALICE}):
        out = srv._dispatch_tool_sync(
            "delete_knowledge",
            {"knowledge_id": added.knowledge_id, **user_arg},
            auth,
        )
        assert out == {
            "success": False,
            "error": "tool_not_available",
            "message": REFUSED_TOOLS["delete_knowledge"],
        }
    assert mock_rag_client._storage == before
