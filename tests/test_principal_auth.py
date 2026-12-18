"""Phase 2a: who a call on the principal socket acts for.

T-prismind-session-user-from-authenticated-principal, design r3 (msg-520)
through r16 (msg-845):

- the principal comes only from ``_meta["prismind/principal_user"]``, which
  Magickit builds from its own authentication (``principal_call_auth``);
- with a principal, the uniform resolver applies (r4 B13): an argument
  ``user`` that disagrees is refused with ``user_mismatch``;
- with none, every ``user_scoped`` call is refused with ``principal_required``;
- ``upsert_identity`` stays refused on this transport, Magickit's uid
  included (r4 A10, r5 A11);
- the TCP app keeps ``unauthenticated-legacy`` until 2b.

``TestOverRealSocket`` runs a full MCP session over the real principal
socket (Linux, non-root, like B18).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time

import pytest
from mcp import types
from mcp.server.lowlevel.server import request_ctx
from mcp.shared.context import RequestContext

from spirrow_prismind.call_auth import MODE_PRINCIPAL, CallAuth
from spirrow_prismind.principal_socket import PRINCIPAL_META_KEY
from spirrow_prismind.server import principal_call_auth
from spirrow_prismind.transport import parse_args
from tests.test_identity_network_refusal import (
    BOB,
    DEFAULT_USER,
    IDENTITY_PREFIX,
    NAME,
    NETWORK_CODE,
    _raw,
    _server,
)
from tests.mocks import MockMemoryClient

ALICE = "Alice"


def _meta(**extra) -> types.RequestParams.Meta:
    return types.RequestParams.Meta(**extra)


@pytest.fixture
def store():
    s = MockMemoryClient()
    for user in (DEFAULT_USER, ALICE, BOB):
        s.set(f"{IDENTITY_PREFIX}{user}:{NAME}", _raw(NAME, user, ["implementer"]))
    return s


def _dispatch(srv, name, args, auth):
    out = asyncio.run(srv._handle_tool_call(name, args, auth))
    return json.loads(out[0].text)


class TestPrincipalCallAuth:
    def test_principal_from_meta(self):
        auth = principal_call_auth(_meta(**{PRINCIPAL_META_KEY: ALICE}))
        assert auth == CallAuth(principal=ALICE, mode=MODE_PRINCIPAL)

    @pytest.mark.parametrize(
        "meta",
        [None, _meta(), _meta(other="x"), _meta(**{PRINCIPAL_META_KEY: ""}),
         _meta(**{PRINCIPAL_META_KEY: "  "}), _meta(**{PRINCIPAL_META_KEY: 7}),
         _meta(**{PRINCIPAL_META_KEY: [ALICE]})],
        ids=["no-meta", "empty", "other-key", "blank", "spaces", "int", "list"],
    )
    def test_no_usable_principal(self, meta):
        auth = principal_call_auth(meta)
        assert auth.principal is None
        assert auth.mode == MODE_PRINCIPAL


class TestDispatchOnPrincipalSocket:
    def test_principal_selects_partition(self, store):
        out = _dispatch(_server(store), "get_identity",
                        {"identity_name": NAME}, CallAuth.uds(ALICE))
        assert out["success"] is True
        # Alice's record, not the default partition's (DEFAULT_USER).
        assert out["identity"]["user"] == ALICE
        assert out["identity"]["persona_description"] == f"persona-{ALICE}"

    def test_matching_user_argument_accepted(self, store):
        out = _dispatch(_server(store), "get_identity",
                        {"identity_name": NAME, "user": ALICE}, CallAuth.uds(ALICE))
        assert out["identity"]["user"] == ALICE

    def test_mismatching_user_argument_refused(self, store):
        out = _dispatch(_server(store), "get_identity",
                        {"identity_name": NAME, "user": BOB}, CallAuth.uds(ALICE))
        assert out["success"] is False
        assert out["error"] == "user_mismatch"

    @pytest.mark.parametrize("args", [{}, {"user": BOB}], ids=["no-user", "user-arg"])
    def test_no_principal_refused(self, store, args):
        out = _dispatch(_server(store), "get_identity",
                        {"identity_name": NAME, **args}, CallAuth.uds(None))
        assert out["success"] is False
        assert out["error"] == "principal_required"

    def test_upsert_identity_refused_with_principal(self, store):
        before = store.identity_snapshot()
        out = _dispatch(_server(store), "upsert_identity",
                        {"identity_name": NAME, "independence_class": "main-chain",
                         "allowed_roles": ["implementer", "proposer"]},
                        CallAuth.uds(ALICE))
        assert out["success"] is False
        assert out["error"] == NETWORK_CODE
        assert store.identity_snapshot() == before

    def test_tcp_app_still_legacy(self, store):
        # 2a changes nothing on TCP: the caller's user is still passed on.
        srv = _server(store)
        assert srv._call_auth() == CallAuth.legacy()
        out = _dispatch(srv, "get_identity", {"identity_name": NAME, "user": BOB}, None)
        assert out["identity"]["user"] == BOB


class TestPrincipalMcpHandler:
    """The principal server's call handler reads _meta, not the arguments."""

    def _call(self, srv, args, meta):
        handler = srv.principal_server.request_handlers[types.CallToolRequest]
        req = types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name="get_identity", arguments=args),
        )
        token = request_ctx.set(
            RequestContext(request_id=1, meta=meta, session=None, lifespan_context=None)
        )
        try:
            res = asyncio.run(handler(req)).root
        finally:
            request_ctx.reset(token)
        return json.loads(res.content[0].text)

    def test_meta_principal_used(self, store):
        out = self._call(_server(store), {"identity_name": NAME},
                         _meta(**{PRINCIPAL_META_KEY: ALICE}))
        assert out["identity"]["user"] == ALICE

    def test_argument_cannot_supply_principal(self, store):
        out = self._call(_server(store), {"identity_name": NAME, "user": BOB}, None)
        assert out["error"] == "principal_required"

    def test_tcp_handler_ignores_meta_principal(self, store):
        # The TCP app never builds CallAuth from _meta (it stays legacy).
        srv = _server(store)
        handler = srv.server.request_handlers[types.CallToolRequest]
        req = types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(
                name="get_identity",
                arguments={"identity_name": NAME},
                _meta={PRINCIPAL_META_KEY: ALICE},
            ),
        )
        out = json.loads(asyncio.run(handler(req)).root.content[0].text)
        assert out["identity"]["user"] == DEFAULT_USER


class TestCli:
    def test_default_off(self, monkeypatch):
        monkeypatch.delenv("PRISMIND_PRINCIPAL_PEER_UID", raising=False)
        assert parse_args(["--transport", "sse"]).principal_peer_uid is None

    def test_flag_and_env(self, monkeypatch):
        monkeypatch.delenv("PRISMIND_PRINCIPAL_PEER_UID", raising=False)
        args = parse_args(["--transport", "sse", "--principal-peer-uid", "1234"])
        assert args.principal_peer_uid == 1234
        monkeypatch.setenv("PRISMIND_PRINCIPAL_PEER_UID", "4321")
        assert parse_args(["--transport", "sse"]).principal_peer_uid == 4321

    def test_requires_sse(self, monkeypatch):
        monkeypatch.delenv("PRISMIND_PRINCIPAL_PEER_UID", raising=False)
        with pytest.raises(SystemExit):
            parse_args(["--transport", "stdio", "--principal-peer-uid", "1234"])


# === a full MCP session over the real principal socket ===


class TestOverRealSocket:
    def test_meta_principal_over_socket(self, store):
        if not sys.platform.startswith("linux"):
            pytest.skip("principal socket runs on Linux (mandatory in Linux CI)")
        assert os.getuid() != 0, "integration test requires a non-root uid"

        import httpx
        from mcp.client.session import ClientSession
        from mcp.client.sse import sse_client

        from spirrow_prismind.principal_socket import (
            DIR_MODE,
            ListenerIdentity,
            open_principal_listener,
        )
        from spirrow_prismind.transport import (
            build_principal_uvicorn_server,
            build_sse_app,
        )
        from tests.test_principal_socket import _short_dir

        srv = _server(store)
        runtime_dir = _short_dir()
        os.chmod(runtime_dir, DIR_MODE)
        path = os.path.join(runtime_dir, "principal.sock")
        sock = open_principal_listener(
            runtime_dir, path, ListenerIdentity(os.getuid(), os.getgid(), os.getuid())
        )
        uds = build_principal_uvicorn_server(
            build_sse_app(srv.principal_server, tool_count=1), allowed_uid=os.getuid()
        )
        thread = threading.Thread(
            target=lambda: asyncio.run(uds.serve(sockets=[sock])), daemon=True
        )
        thread.start()
        deadline = time.monotonic() + 10
        while not uds.started:
            assert time.monotonic() < deadline, "principal listener did not start"
            time.sleep(0.02)

        def factory(headers=None, timeout=None, auth=None):
            return httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=path),
                headers=headers, timeout=timeout, auth=auth,
            )

        async def session():
            async with sse_client("http://prismind/sse", httpx_client_factory=factory) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    ok = await s.call_tool(
                        "get_identity", {"identity_name": NAME},
                        meta={PRINCIPAL_META_KEY: ALICE},
                    )
                    forged = await s.call_tool(
                        "get_identity", {"identity_name": NAME, "user": BOB},
                        meta={PRINCIPAL_META_KEY: ALICE},
                    )
                    bare = await s.call_tool(
                        "get_identity", {"identity_name": NAME, "user": BOB}
                    )
                    return [json.loads(x.content[0].text) for x in (ok, forged, bare)]

        try:
            ok, forged, bare = asyncio.run(asyncio.wait_for(session(), 30))
        finally:
            uds.should_exit = True
            thread.join(timeout=10)
            for name in os.listdir(runtime_dir):
                os.unlink(os.path.join(runtime_dir, name))
            os.rmdir(runtime_dir)
        assert ok["identity"]["user"] == ALICE
        assert forged["error"] == "user_mismatch"
        assert bare["error"] == "principal_required"


class TestSharedLifetime:
    """serve_sse: a failed principal server stops the TCP server too."""

    def test_principal_failure_stops_tcp(self, monkeypatch):
        import uvicorn

        import spirrow_prismind.transport as transport

        class FakeTcp:
            def __init__(self, config):
                self.should_exit = False

            async def serve(self, sockets=None):
                while not self.should_exit:
                    await asyncio.sleep(0.01)

        created = {}

        class FakeUds:
            should_exit = False

            async def serve(self, sockets=None):
                await asyncio.sleep(0.05)
                raise RuntimeError("principal listener died")

        def fake_build(app, *, allowed_uid):
            created["uds"] = FakeUds()
            return created["uds"]

        monkeypatch.setattr(uvicorn, "Server", FakeTcp)
        monkeypatch.setattr(transport, "build_principal_uvicorn_server", fake_build)
        from mcp.server import Server

        with pytest.raises(RuntimeError, match="principal listener died"):
            asyncio.run(asyncio.wait_for(transport.serve_sse(
                Server("t"), host="127.0.0.1", port=0, tool_count=0,
                principal_server=Server("p"), principal_sock=object(),
                principal_peer_uid=1234,
            ), 5))


class TestStartupRefusal:
    """run_sse: a principal-socket refusal raises before the TCP app starts."""

    @pytest.mark.parametrize("stage", ["identity", "listener"])
    def test_refusal_before_tcp(self, store, monkeypatch, stage):
        import spirrow_prismind.server as server_mod
        from spirrow_prismind.principal_socket import (
            ListenerIdentity,
            PrincipalSocketError,
        )

        served = []

        async def spy_serve(*a, **k):
            served.append(k)

        def identity(uid):
            if stage == "identity":
                raise PrincipalSocketError("forbidden uid")
            return ListenerIdentity(10, 20, uid)

        def listener(*a, **k):
            raise PrincipalSocketError("bad directory")

        monkeypatch.setattr(server_mod, "serve_sse", spy_serve)
        monkeypatch.setattr(server_mod, "resolve_production_identity", identity)
        monkeypatch.setattr(server_mod, "open_principal_listener", listener)
        with pytest.raises(PrincipalSocketError):
            asyncio.run(_server(store).run_sse("127.0.0.1", 0, principal_peer_uid=1234))
        assert served == []

    def test_without_uid_no_principal_socket(self, store, monkeypatch):
        import spirrow_prismind.server as server_mod

        served = []

        async def spy_serve(*a, **k):
            served.append(k)

        def must_not_run(*a, **k):
            raise AssertionError("principal socket opened without a peer uid")

        monkeypatch.setattr(server_mod, "serve_sse", spy_serve)
        monkeypatch.setattr(server_mod, "open_principal_listener", must_not_run)
        asyncio.run(_server(store).run_sse("127.0.0.1", 0))
        assert served[0]["principal_sock"] is None
