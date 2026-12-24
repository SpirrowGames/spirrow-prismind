"""list_identities: names only, never a partial list.

spirrow-prismind/T-prismind-list-identities-for-conclair-sync (design v0.2).
The reader is Magickit's registry sender, which sends the list as the whole
registry: a list missing a name would remove that name downstream, so every
failure the listing can detect must give ``success: false``.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from spirrow_prismind.integrations.memory_client import (
    Identity,
    IdentityListingError,
    McpMemoryBackend,
    MemoryBackendError,
    MemoryClient,
    MemoryEntry,
    RestMemoryBackend,
)
from spirrow_prismind.server import PrismindServer, TOOLS
from spirrow_prismind.tools.session_tools import SessionTools

from .mocks.mock_memory import MockMemoryClient

OWNER = "sgadmin"


def _save(memory: MockMemoryClient, name: str, user: str = OWNER) -> None:
    memory.save_identity(
        Identity(
            identity_name=name,
            user=user,
            allowed_roles=["naysayer"],
            independence_class="independent",
            persona_description="secret persona",
        )
    )


def _session_tools(memory, user_name: str = OWNER) -> SessionTools:
    tools = SessionTools.__new__(SessionTools)
    tools.memory = memory
    tools.user_name = user_name
    return tools


def _server(memory, user_name: str = OWNER) -> PrismindServer:
    server = PrismindServer()
    server._initialized = True
    server._project_tools = MagicMock()
    server._session_tools = _session_tools(memory, user_name)
    return server


def _call(server, args) -> dict:
    return asyncio.run(server._dispatch_tool("list_identities", args))


# ---------------------------------------------------------------------------
# MemoryClient.list_identities_strict
# ---------------------------------------------------------------------------


class TestListIdentitiesStrict:
    def test_names_sorted_and_owner_only(self):
        memory = MockMemoryClient()
        for name in ("Heisenberg", "Bohr", "Einstein"):
            _save(memory, name)
        _save(memory, "Other", user="someone-else")
        assert memory.list_identities_strict(OWNER) == ["Bohr", "Einstein", "Heisenberg"]

    def test_duplicate_names_appear_once(self):
        memory = MockMemoryClient()
        memory.set(f"prismind:identity:{OWNER}:a", {"identity_name": "Bohr"})
        memory.set(f"prismind:identity:{OWNER}:b", {"identity_name": "Bohr"})
        assert memory.list_identities_strict(OWNER) == ["Bohr"]

    def test_json_string_value_is_read(self):
        memory = MockMemoryClient()
        memory.set(f"prismind:identity:{OWNER}:Bohr", json.dumps({"identity_name": "Bohr"}))
        assert memory.list_identities_strict(OWNER) == ["Bohr"]

    def test_empty_owner_is_refused(self):
        memory = MockMemoryClient()
        _save(memory, "Bohr")
        with pytest.raises(ValueError):
            memory.list_identities_strict("")

    @pytest.mark.parametrize(
        "value",
        [
            {"user": OWNER},  # identity_name missing
            {"identity_name": None},
            {"identity_name": 5},
            {"identity_name": ""},
            {"identity_name": "   "},
            "not json",
            ["Bohr"],
            None,
        ],
    )
    def test_one_bad_record_fails_the_whole_list(self, value):
        memory = MockMemoryClient()
        _save(memory, "Bohr")
        memory.set(f"prismind:identity:{OWNER}:Broken", value)
        with pytest.raises(IdentityListingError):
            memory.list_identities_strict(OWNER)

    def test_key_outside_owner_prefix_fails_before_any_read(self):
        memory = MockMemoryClient()
        _save(memory, "Bohr")
        _save(memory, "Other", user="someone-else")
        memory.list_keys = lambda prefix=None: [
            f"prismind:identity:{OWNER}:Bohr",
            "prismind:identity:someone-else:Other",
        ]
        reads = []
        real_get = memory.get
        memory.get = lambda key: reads.append(key) or real_get(key)
        with pytest.raises(IdentityListingError):
            memory.list_identities_strict(OWNER)
        assert reads == []

    def test_record_naming_another_owner_fails(self):
        memory = MockMemoryClient()
        _save(memory, "Bohr")
        memory.set(
            f"prismind:identity:{OWNER}:Other",
            {"identity_name": "Other", "user": "someone-else"},
        )
        with pytest.raises(IdentityListingError):
            memory.list_identities_strict(OWNER)

    def test_listed_key_that_reads_absent_fails(self):
        memory = MockMemoryClient()
        _save(memory, "Bohr")
        real_get = memory.get
        memory.get = lambda key: None if key.endswith(":Bohr") else real_get(key)
        with pytest.raises(IdentityListingError):
            memory.list_identities_strict(OWNER)


# --- the real backends: a failure the backend detects reaches the caller ---


def _rest_client(monkeypatch, handler) -> MemoryClient:
    monkeypatch.setattr(httpx, "get", lambda url, timeout: httpx.Response(200))
    client = MemoryClient(base_url="http://memory.test", protocol="rest")
    assert isinstance(client._backend, RestMemoryBackend)
    client._backend._client = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def _record(name):
    return {"value": {"identity_name": name, "user": OWNER}}


class TestRestBackend:
    def test_lists_names(self, monkeypatch):
        def handler(req):
            if req.url.path == "/memory":
                return httpx.Response(
                    200, json={"keys": [f"prismind:identity:{OWNER}:B", f"prismind:identity:{OWNER}:A"]}
                )
            return httpx.Response(200, json=_record(req.url.path.rsplit(":", 1)[1]))

        assert _rest_client(monkeypatch, handler).list_identities_strict(OWNER) == ["A", "B"]

    @pytest.mark.parametrize(
        "answer",
        [
            lambda req: httpx.Response(500),
            lambda req: httpx.Response(200, content=b"not json"),
            lambda req: httpx.Response(200, json={}),
        ],
    )
    def test_listing_failure_raises(self, monkeypatch, answer):
        def handler(req):
            if req.url.path == "/memory":
                return answer(req)
            return httpx.Response(200, json=_record("A"))

        with pytest.raises(MemoryBackendError):
            _rest_client(monkeypatch, handler).list_identities_strict(OWNER)

    def test_listing_transport_failure_raises(self, monkeypatch):
        def handler(req):
            raise httpx.ConnectError("refused")

        with pytest.raises(MemoryBackendError):
            _rest_client(monkeypatch, handler).list_identities_strict(OWNER)

    def test_one_read_failure_fails_the_whole_list(self, monkeypatch):
        def handler(req):
            if req.url.path == "/memory":
                return httpx.Response(
                    200, json={"keys": [f"prismind:identity:{OWNER}:A", f"prismind:identity:{OWNER}:B"]}
                )
            if req.url.path.endswith(":B"):
                return httpx.Response(500)
            return httpx.Response(200, json=_record("A"))

        with pytest.raises(MemoryBackendError):
            _rest_client(monkeypatch, handler).list_identities_strict(OWNER)

    def test_unavailable_backend_raises(self, monkeypatch):
        monkeypatch.setattr(httpx, "get", lambda url, timeout: httpx.Response(503))
        client = MemoryClient(base_url="http://memory.test", protocol="rest")
        with pytest.raises(MemoryBackendError):
            client.list_identities_strict(OWNER)


def _mcp_client(call_tool) -> MemoryClient:
    backend = McpMemoryBackend.__new__(McpMemoryBackend)
    backend.base_url = backend.sse_url = "http://memory.test/sse"
    backend._available = True
    backend._tools = {t: "" for t in ("memory_get", "memory_set", "memory_delete", "memory_list")}
    backend._loop = asyncio.new_event_loop()
    backend._session_context = backend._streams_context = None

    async def _call(name, args):
        return call_tool(name, args)

    backend._session = SimpleNamespace(call_tool=_call)
    client = MemoryClient.__new__(MemoryClient)
    client._protocol = "mcp"
    client._backend = backend
    return client


def _text(text, is_error=False):
    return SimpleNamespace(content=[SimpleNamespace(text=text)], isError=is_error)


class TestMcpBackend:
    KEYS = json.dumps({"keys": [f"prismind:identity:{OWNER}:A", f"prismind:identity:{OWNER}:B"]})

    def _get(self, args):
        name = args["key"].rsplit(":", 1)[1]
        return _text(json.dumps({"found": True, "value": {"identity_name": name}}))

    def test_lists_names(self):
        client = _mcp_client(lambda n, a: _text(self.KEYS) if n == "memory_list" else self._get(a))
        assert client.list_identities_strict(OWNER) == ["A", "B"]

    @pytest.mark.parametrize(
        "listing", [_text("boom", is_error=True), _text("not json"), _text("{}")]
    )
    def test_listing_failure_raises(self, listing):
        client = _mcp_client(lambda n, a: listing if n == "memory_list" else self._get(a))
        with pytest.raises(MemoryBackendError):
            client.list_identities_strict(OWNER)

    def test_one_read_failure_fails_the_whole_list(self):
        def call(n, a):
            if n == "memory_list":
                return _text(self.KEYS)
            if a["key"].endswith(":B"):
                return _text("boom", is_error=True)
            return self._get(a)

        with pytest.raises(MemoryBackendError):
            _mcp_client(call).list_identities_strict(OWNER)

    def test_listed_key_found_false_fails(self):
        def call(n, a):
            if n == "memory_list":
                return _text(self.KEYS)
            if a["key"].endswith(":B"):
                return _text('{"found": false}')
            return self._get(a)

        with pytest.raises(IdentityListingError):
            _mcp_client(call).list_identities_strict(OWNER)


# ---------------------------------------------------------------------------
# SessionTools.list_identities
# ---------------------------------------------------------------------------


class TestSessionToolsListIdentities:
    def test_lists_configured_owner(self):
        memory = MockMemoryClient()
        _save(memory, "Bohr")
        _save(memory, "Other", user="someone-else")
        result = _session_tools(memory).list_identities()
        assert result.success is True
        assert result.identity_names == ["Bohr"]

    def test_takes_no_owner_argument(self):
        with pytest.raises(TypeError):
            _session_tools(MockMemoryClient()).list_identities(user="someone-else")

    def test_failure_has_no_names(self):
        memory = MockMemoryClient()
        _save(memory, "Bohr")
        memory.set(f"prismind:identity:{OWNER}:Broken", {"identity_name": None})
        result = _session_tools(memory).list_identities()
        assert result.success is False
        assert result.identity_names == []

    def test_no_configured_user_name_fails(self):
        memory = MockMemoryClient()
        _save(memory, "Bohr", user="")
        result = _session_tools(memory, user_name="").list_identities()
        assert result.success is False


# ---------------------------------------------------------------------------
# MCP tool
# ---------------------------------------------------------------------------


class TestListIdentitiesDispatch:
    def test_tool_is_declared_without_arguments(self):
        tool = next(t for t in TOOLS if t.name == "list_identities")
        assert tool.inputSchema.get("properties") == {}
        assert not tool.inputSchema.get("required")

    def test_contract_shape_names_only(self):
        memory = MockMemoryClient()
        for name in ("Einstein", "Bohr"):
            _save(memory, name)
        result = _call(_server(memory), {})
        assert result == {
            "success": True,
            "identities": [{"identity_name": "Bohr"}, {"identity_name": "Einstein"}],
        }
        for item in result["identities"]:
            assert set(item) == {"identity_name"}
            assert isinstance(item["identity_name"], str)

    def test_none_registered_is_success_with_empty_list(self):
        assert _call(_server(MockMemoryClient()), {}) == {"success": True, "identities": []}

    @pytest.mark.parametrize("value", [OWNER, "someone-else", "", None])
    def test_user_key_is_refused_before_any_read(self, value):
        memory = MagicMock()
        result = _call(_server(memory), {"user": value})
        assert result["success"] is False
        assert result["error"] == "user_not_accepted"
        assert "identities" not in result
        assert memory.mock_calls == []

    def test_failure_has_no_identities_key(self):
        memory = MockMemoryClient()
        _save(memory, "Bohr")
        memory.set(f"prismind:identity:{OWNER}:Broken", {"identity_name": 5})
        result = _call(_server(memory), {})
        assert result["success"] is False
        assert "identities" not in result
        assert "secret persona" not in json.dumps(result)

    def test_backend_failure_is_success_false(self):
        memory = MockMemoryClient()

        def boom(prefix=None):
            raise MemoryBackendError("down")

        memory.list_keys = boom
        result = _call(_server(memory), {})
        assert result["success"] is False
        assert "identities" not in result

    @pytest.mark.parametrize(
        "error",
        [
            MemoryBackendError("failed reading SENTINEL-secret persona"),
            IdentityListingError("SENTINEL-secret persona"),
            RuntimeError("SENTINEL-secret persona"),
        ],
    )
    def test_backend_exception_text_is_not_disclosed(self, error, caplog):
        memory = MockMemoryClient()

        def boom(prefix=None):
            raise error

        memory.list_keys = boom
        with caplog.at_level("DEBUG"):
            result = _call(_server(memory), {})
        assert result["success"] is False
        assert "identities" not in result
        assert "SENTINEL" not in json.dumps(result, ensure_ascii=False)
        assert "SENTINEL" not in caplog.text
