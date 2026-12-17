"""PR-1b of T-prismind-session-user-from-authenticated-principal.

Design r9 (msg-598) as revised by r10 (msg-600) and r11 (msg-602); go in
Einstein's round 12.

- B32: the network transport (``unauthenticated-legacy``) refuses every
  ``upsert_identity``. For every input the call is refused and the stored
  identity records are unchanged, compared as raw stored values (before
  ``from_dict``), so a lost unknown key or legacy ``embodiment`` would show.
  A call that reaches dispatch gets ``identity_write_not_available_on_network``;
  one the MCP schema refuses first is refused there (r11 §1).
- B31 (ADR-25 D-6) on every transport: role ``human`` is granted only to the
  identity whose ADR-11 key is ``human``.
- r11 §2: a supplied ``allowed_roles`` must be a list of strings; omitted and
  ``null`` keep the existing branch (preserve with keep, refused without).
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from mcp import types

import spirrow_prismind.server as server_mod
from spirrow_prismind.call_auth import CallAuth
from spirrow_prismind.server import PrismindServer
from spirrow_prismind.tools.session_tools import SessionTools
from tests.mocks import MockMemoryClient, MockRAGClient
from tests.test_session_thread_partition import FakeProjectTools

DEFAULT_USER = "sgadmin"
BOB = "Bob"
NAME = "Heisenberg"
NETWORK_CODE = "identity_write_not_available_on_network"
IDENTITY_PREFIX = "prismind:identity:"


def _raw(name: str, user: str, roles: list[str]) -> dict:
    """A stored record as written before G1, with a key Prismind does not know."""
    return {
        "identity_name": name,
        "user": user,
        "allowed_roles": list(roles),
        "independence_class": "main-chain",
        "persona_description": f"persona-{user}",
        "created_at": "2026-01-01T00:00:00",
        "updated_at": "2026-01-01T00:00:00",
        "embodiment": "terminal_coding_agent",
        "x_unknown": {"kept": True},
    }


@pytest.fixture
def store():
    s = MockMemoryClient()
    for user in (DEFAULT_USER, BOB):
        s.set(f"{IDENTITY_PREFIX}{user}:{NAME}", _raw(NAME, user, ["implementer"]))
    return s


def _server(store, transport=None) -> PrismindServer:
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
    if transport == "stdio":
        srv._transport = "stdio"
        srv.config = SimpleNamespace(user_name=DEFAULT_USER)
    return srv


def call(srv: PrismindServer, args: dict) -> dict:
    out = asyncio.run(srv._handle_tool_call("upsert_identity", args))
    return json.loads(out[0].text)


# r10 §3 network inputs. Some fail the published schema (no
# independence_class, a non-list allowed_roles); at dispatch they are refused
# with the dedicated code all the same.
NETWORK_INPUTS = {
    "create": {"identity_name": "Newcomer", "independence_class": "main-chain",
               "allowed_roles": []},
    "update-unchanged": {"identity_name": NAME, "independence_class": "main-chain",
                         "allowed_roles": ["implementer"]},
    "change-independence-class": {"identity_name": NAME, "independence_class": "human",
                                  "allowed_roles": ["implementer"]},
    "clear-roles": {"identity_name": NAME, "independence_class": "main-chain",
                    "allowed_roles": []},
    "add-role": {"identity_name": NAME, "independence_class": "main-chain",
                 "allowed_roles": ["implementer", "proposer"]},
    "grant-human": {"identity_name": NAME, "independence_class": "main-chain",
                    "allowed_roles": ["human"]},
    "keep": {"identity_name": NAME, "independence_class": "main-chain",
             "keep_allowed_roles": True},
    "description-only": {"identity_name": NAME, "persona_description": "new"},
    "keep-with-list": {"identity_name": NAME, "independence_class": "main-chain",
                       "keep_allowed_roles": True, "allowed_roles": ["human"]},
    "bare-string-roles": {"identity_name": NAME, "independence_class": "main-chain",
                          "allowed_roles": "human"},
    "embodiment": {"identity_name": NAME, "independence_class": "main-chain",
                   "allowed_roles": ["implementer"], "embodiment": "web_ai_chat"},
    "empty": {},
}


class TestNetworkDispatchRefusal:
    @pytest.mark.parametrize("user", [None, DEFAULT_USER, BOB], ids=["omitted", "default", "bob"])
    @pytest.mark.parametrize("case", sorted(NETWORK_INPUTS))
    def test_refused_and_store_unchanged(self, store, case, user):
        srv = _server(store)
        spy = MagicMock(wraps=srv._session_tools.upsert_identity)
        srv._session_tools.upsert_identity = spy
        args = dict(NETWORK_INPUTS[case])
        if user is not None:
            args["user"] = user
        before = store.identity_snapshot()

        out = call(srv, args)

        assert out["success"] is False
        assert out["error"] == NETWORK_CODE
        assert store.identity_snapshot() == before
        spy.assert_not_called()

    def test_refused_before_user_resolution(self, store, monkeypatch):
        """The guard runs before ``_effective_user``: the network never
        resolves a user for an identity write (``call_auth.NETWORK_REFUSED_TOOLS``)."""
        def must_not_run(*a, **k):
            raise AssertionError("_effective_user ran for a network upsert_identity")

        monkeypatch.setattr(server_mod, "_effective_user", must_not_run)
        srv = _server(store)
        before = store.identity_snapshot()
        out = srv._dispatch_tool_sync(
            "upsert_identity", {**NETWORK_INPUTS["update-unchanged"], "user": BOB},
            CallAuth.legacy(),
        )
        assert out["success"] is False
        assert out["error"] == NETWORK_CODE
        assert store.identity_snapshot() == before

    def test_stdio_is_not_refused(self, store):
        """The same call that the network refuses succeeds on stdio."""
        srv = _server(store, "stdio")
        out = call(srv, NETWORK_INPUTS["update-unchanged"])
        assert out["success"] is True
        assert "error" not in out


def _mcp_call(srv: PrismindServer, args: dict) -> types.CallToolResult:
    handler = srv.server.request_handlers[types.CallToolRequest]
    req = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name="upsert_identity", arguments=args),
    )
    return asyncio.run(handler(req)).root


class TestNetworkThroughMcp:
    """r11 §3: through the low-level server, with its schema validation."""

    def test_schema_valid_call_reaches_b32(self, store):
        srv = _server(store)
        before = store.identity_snapshot()
        res = _mcp_call(srv, {
            "identity_name": NAME, "independence_class": "main-chain",
            "allowed_roles": ["implementer", "proposer"],
        })
        out = json.loads(res.content[0].text)
        assert out["success"] is False
        assert out["error"] == NETWORK_CODE
        assert store.identity_snapshot() == before

    def test_schema_invalid_call_refused_before_dispatch(self, store):
        srv = _server(store)
        before = store.identity_snapshot()
        res = _mcp_call(srv, {"identity_name": NAME, "persona_description": "new"})
        assert res.isError is True
        assert "validation" in res.content[0].text.lower()
        assert store.identity_snapshot() == before


# --------------------------------------------------------------------------
# stdio: r11 §2 input table and B31
# --------------------------------------------------------------------------

EXISTING = {"identity_name": NAME, "independence_class": "main-chain"}


class TestStdioAllowedRolesInput:
    @pytest.mark.parametrize("roles_arg", [{}, {"allowed_roles": None}], ids=["omitted", "null"])
    def test_keep_preserves_existing_roles(self, store, roles_arg):
        srv = _server(store, "stdio")
        out = call(srv, {**EXISTING, **roles_arg, "keep_allowed_roles": True})
        assert out["success"] is True
        assert out["identity"]["allowed_roles"] == ["implementer"]
        assert store.get_identity(DEFAULT_USER, NAME).allowed_roles == ["implementer"]

    @pytest.mark.parametrize("roles_arg", [{}, {"allowed_roles": None}], ids=["omitted", "null"])
    @pytest.mark.parametrize("keep_arg", [{}, {"keep_allowed_roles": False}], ids=["keep-missing", "keep-false"])
    def test_not_supplied_without_keep_refused(self, store, roles_arg, keep_arg):
        srv = _server(store, "stdio")
        before = store.identity_snapshot()
        out = call(srv, {**EXISTING, **roles_arg, **keep_arg})
        assert out["success"] is False
        assert store.identity_snapshot() == before

    def test_supplied_with_keep_refused(self, store):
        srv = _server(store, "stdio")
        before = store.identity_snapshot()
        out = call(srv, {**EXISTING, "allowed_roles": ["proposer"], "keep_allowed_roles": True})
        assert out["success"] is False
        assert store.identity_snapshot() == before

    def test_list_of_strings_saved(self, store):
        srv = _server(store, "stdio")
        out = call(srv, {**EXISTING, "allowed_roles": ["implementer", "proposer"]})
        assert out["success"] is True
        assert store.get_identity(DEFAULT_USER, NAME).allowed_roles == ["implementer", "proposer"]

    @pytest.mark.parametrize("roles", [
        "human", "proposer", ("proposer",), {"proposer": 1}, 1, [1], ["proposer", None],
    ], ids=["str-human", "str", "tuple", "dict", "int", "int-element", "none-element"])
    def test_malformed_roles_refused(self, store, roles):
        srv = _server(store, "stdio")
        before = store.identity_snapshot()
        out = call(srv, {**EXISTING, "allowed_roles": roles})
        assert out["success"] is False
        assert out["error"] == "invalid_allowed_roles"
        assert store.identity_snapshot() == before


class TestHumanRoleGrant:
    @pytest.mark.parametrize("name, roles", [
        ("Fermi", ["human"]),
        (NAME, ["implementer", "human"]),
        ("human-ish", ["human"]),
    ])
    def test_non_human_identity_refused_on_stdio(self, store, name, roles):
        srv = _server(store, "stdio")
        before = store.identity_snapshot()
        out = call(srv, {"identity_name": name, "independence_class": "human",
                         "allowed_roles": roles})
        assert out["success"] is False
        assert out["error"] == "human_role_grant_not_allowed"
        assert store.identity_snapshot() == before

    def test_non_human_identity_refused_at_tool_layer(self, store):
        """B31 is in ``SessionTools.upsert_identity``, below any transport."""
        tools = _server(store)._session_tools
        before = store.identity_snapshot()
        result = tools.upsert_identity(
            identity_name="Fermi", independence_class="human",
            allowed_roles=["human"], user=BOB,
        )
        assert result.success is False
        assert result.error == "human_role_grant_not_allowed"
        assert store.identity_snapshot() == before

    @pytest.mark.parametrize("name", ["human", "Human", "HUMAN", " human "])
    def test_human_identity_and_key_spellings_allowed(self, name):
        store = MockMemoryClient()
        srv = _server(store, "stdio")
        out = call(srv, {"identity_name": name, "independence_class": "human",
                         "allowed_roles": ["human"]})
        assert out["success"] is True
        assert out["identity"]["allowed_roles"] == ["human"]
