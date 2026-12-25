"""Phase 2a: who a call on the principal socket acts for.

T-prismind-session-user-from-authenticated-principal, design r3 (msg-520)
through r16 (msg-845):

- the principal comes only from ``_meta["prismind/principal_user"]``, which
  Magickit builds from its own authentication (``principal_call_auth``);
- with a principal, the uniform resolver applies (r4 B13): an argument
  ``user`` that disagrees is refused with ``user_mismatch``;
- with none, every ``user_scoped`` call is refused with ``principal_required``;
- ``upsert_identity`` is no longer refused on this transport (PR-1b's
  refusal removed by T-prismind-idempotent-atomic-update PR-C, msg-1099);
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
from tests.test_identity_network_dispatch import (
    BOB,
    DEFAULT_USER,
    IDENTITY_PREFIX,
    NAME,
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

    def test_upsert_identity_writes_under_principal(self, store):
        out = _dispatch(_server(store), "upsert_identity",
                        {"identity_name": NAME, "independence_class": "main-chain",
                         "allowed_roles": ["implementer", "proposer"]},
                        CallAuth.uds(ALICE))
        assert out["success"] is True
        assert store.get_identity(ALICE, NAME).allowed_roles == ["implementer", "proposer"]

    def test_upsert_identity_other_user_is_user_mismatch(self, store):
        # Alice's principal naming Bob writes nothing, in either partition.
        before = store.identity_snapshot()
        out = _dispatch(_server(store), "upsert_identity",
                        {"identity_name": NAME, "independence_class": "main-chain",
                         "allowed_roles": ["implementer", "proposer"], "user": BOB},
                        CallAuth.uds(ALICE))
        assert out["success"] is False
        assert out["error"] == "user_mismatch"
        assert store.identity_snapshot() == before

    @pytest.mark.parametrize("args", [{}, {"user": BOB}], ids=["no-user", "user-arg"])
    def test_upsert_identity_without_principal_is_refused(self, store, args):
        before = store.identity_snapshot()
        out = _dispatch(_server(store), "upsert_identity",
                        {"identity_name": NAME, "independence_class": "main-chain",
                         "allowed_roles": ["implementer", "proposer"], **args},
                        CallAuth.uds(None))
        assert out["success"] is False
        assert out["error"] == "principal_required"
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


def _require_linux_non_root() -> None:
    if not sys.platform.startswith("linux"):
        pytest.skip("principal socket runs on Linux (mandatory in Linux CI)")
    assert os.getuid() != 0, "integration test requires a non-root uid"


class _Harness:
    """A real principal listener served on a background thread.

    Cleanup -- stopping the servers, joining the thread, closing the
    listener (socket and lock descriptor) and removing the directory --
    covers everything acquired from the moment the directory exists,
    including a startup that fails or times out (round 2, advisory 4).
    """

    def __init__(self):
        self.runtime_dir = None
        self.listener = None
        self.thread = None
        self.servers = []
        self.errors = []
        self.done = threading.Event()

    def __enter__(self):
        from spirrow_prismind.principal_socket import (
            DIR_MODE,
            ListenerIdentity,
            open_principal_listener,
        )
        from tests.test_principal_socket import _short_dir

        self.runtime_dir = _short_dir()
        try:
            os.chmod(self.runtime_dir, DIR_MODE)
            self.path = os.path.join(self.runtime_dir, "principal.sock")
            self.listener = open_principal_listener(
                self.runtime_dir,
                self.path,
                ListenerIdentity(os.getuid(), os.getgid(), os.getuid()),
            )
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def start(self, servers, coro_factory):
        self.servers = list(servers)

        def run():
            try:
                asyncio.run(coro_factory())
            except BaseException as exc:  # noqa: BLE001 - checked by the test
                self.errors.append(exc)
            finally:
                self.done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        # Tracked only once started: a failed start() leaves nothing to join
        # and its own exception propagates (round 3 advisory).
        self.thread = thread
        deadline = time.monotonic() + 10
        while not all(s.started for s in self.servers):
            assert not self.errors, f"server failed to start: {self.errors!r}"
            assert not self.done.is_set(), "server thread exited during startup"
            assert time.monotonic() < deadline, "servers did not start"
            time.sleep(0.02)

    def uds_factory(self, headers=None, timeout=None, auth=None):
        import httpx

        return httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=self.path),
            headers=headers, timeout=timeout, auth=auth,
        )

    def __exit__(self, exc_type, exc, tb):
        still_running = False
        try:
            for server in self.servers:
                server.should_exit = True
            if self.thread is not None:
                self.thread.join(timeout=10)
                still_running = self.thread.is_alive()
        finally:
            try:
                if self.listener is not None:
                    self.listener.close()
            finally:
                if self.runtime_dir is not None:
                    for name in os.listdir(self.runtime_dir):
                        os.unlink(os.path.join(self.runtime_dir, name))
                    os.rmdir(self.runtime_dir)
        # A server thread that outlived the join is a failure of its own,
        # reported unless the test is already failing for another reason.
        if still_running and exc_type is None:
            raise AssertionError("server thread did not stop within 10s")
        return False


class TestOverRealSocket:
    def test_meta_principal_over_socket(self, store):
        _require_linux_non_root()
        from mcp.client.session import ClientSession
        from mcp.client.sse import sse_client

        from spirrow_prismind.transport import (
            build_principal_uvicorn_server,
            build_sse_app,
        )

        srv = _server(store)
        with _Harness() as h:
            uds = build_principal_uvicorn_server(
                build_sse_app(srv.principal_server, tool_count=1),
                allowed_uid=os.getuid(),
            )
            h.start([uds], lambda: uds.serve(sockets=[h.listener.sock]))

            async def session():
                async with sse_client(
                    "http://prismind/sse", httpx_client_factory=h.uds_factory
                ) as (r, w):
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
                        return [
                            json.loads(x.content[0].text) for x in (ok, forged, bare)
                        ]

            ok, forged, bare = asyncio.run(asyncio.wait_for(session(), 30))
        assert ok["identity"]["user"] == ALICE
        assert forged["error"] == "user_mismatch"
        assert bare["error"] == "principal_required"


class TestServeSseConfiguration:
    """serve_sse refuses a partial principal configuration (round 2, finding 1)."""

    @pytest.mark.parametrize(
        "given",
        [("server",), ("sock",), ("uid",), ("server", "sock"),
         ("server", "uid"), ("sock", "uid")],
    )
    def test_partial_configuration_refused(self, monkeypatch, given):
        import spirrow_prismind.transport as transport
        from mcp.server import Server

        def must_not_build(*a, **k):
            raise AssertionError("servers built from a partial configuration")

        monkeypatch.setattr(transport, "build_servers", must_not_build)
        kwargs = {
            "principal_server": Server("p") if "server" in given else None,
            "principal_sock": object() if "sock" in given else None,
            "principal_peer_uid": 1234 if "uid" in given else None,
        }
        with pytest.raises(ValueError, match="together"):
            asyncio.run(transport.serve_sse(
                Server("t"), host="127.0.0.1", port=0, tool_count=0, **kwargs
            ))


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

    def test_resolved_uid_is_the_enforced_uid(self, store, monkeypatch):
        # round 1, finding 6: the uid that reaches the gate is the one
        # resolve_production_identity returned, not the raw argument.
        import spirrow_prismind.server as server_mod
        from spirrow_prismind.principal_socket import ListenerIdentity

        served = []
        closed = []

        async def spy_serve(*a, **k):
            served.append(k)

        class FakeListener:
            sock = object()

            def close(self):
                closed.append(True)

        monkeypatch.setattr(server_mod, "serve_sse", spy_serve)
        monkeypatch.setattr(
            server_mod, "resolve_production_identity",
            lambda uid: ListenerIdentity(10, 20, 4242),
        )
        monkeypatch.setattr(
            server_mod, "open_principal_listener", lambda *a, **k: FakeListener()
        )
        asyncio.run(_server(store).run_sse("127.0.0.1", 0, principal_peer_uid=1234))
        assert served[0]["principal_peer_uid"] == 4242
        assert served[0]["principal_sock"] is FakeListener.sock
        assert closed == [True]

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


class TestDualListener:
    """Both real uvicorn servers through build_servers/run_servers (round 1, finding 4).

    Concurrent MCP sessions on TCP and on the principal socket carry the
    same conflicting ``_meta`` principal and ``user`` argument: TCP stays
    legacy (the argument decides, ``_meta`` is ignored), the socket uses
    only ``_meta`` (the argument is refused). Stopping the principal server
    then stops the TCP server too.
    """

    def test_concurrent_sessions_and_coordinated_shutdown(self, store):
        _require_linux_non_root()
        import socket as pysocket

        from mcp.client.session import ClientSession
        from mcp.client.sse import sse_client

        from spirrow_prismind.transport import build_servers, run_servers

        srv = _server(store)
        with _Harness() as h:
            # Port 0: the kernel picks a free port when uvicorn binds it, so
            # no other process can take it in between (round 2, advisory 3).
            tcp, uds = build_servers(
                srv.server, host="127.0.0.1", port=0, tool_count=1,
                principal_server=srv.principal_server,
                principal_peer_uid=os.getuid(),
            )
            h.start([tcp, uds], lambda: run_servers(tcp, uds, h.listener.sock))
            port = tcp.servers[0].sockets[0].getsockname()[1]

            meta = {PRINCIPAL_META_KEY: ALICE}

            async def one(url, factory=None):
                kwargs = {"httpx_client_factory": factory} if factory else {}
                async with sse_client(url, **kwargs) as (r, w):
                    async with ClientSession(r, w) as s:
                        await s.initialize()
                        with_arg = await s.call_tool(
                            "get_identity", {"identity_name": NAME, "user": BOB},
                            meta=meta,
                        )
                        meta_only = await s.call_tool(
                            "get_identity", {"identity_name": NAME}, meta=meta
                        )
                        return [
                            json.loads(x.content[0].text)
                            for x in (with_arg, meta_only)
                        ]

            async def both():
                return await asyncio.gather(
                    one(f"http://127.0.0.1:{port}/sse"),
                    one("http://prismind/sse", h.uds_factory),
                )

            (tcp_arg, tcp_meta), (uds_arg, uds_meta) = asyncio.run(
                asyncio.wait_for(both(), 30)
            )

            # TCP: legacy. The argument picks Bob; _meta is ignored, so with
            # no argument the default partition is used, never Alice's.
            assert tcp_arg["identity"]["user"] == BOB
            assert tcp_meta["identity"]["user"] == DEFAULT_USER
            # Principal socket: only _meta. Bob is refused; Alice is used.
            assert uds_arg["error"] == "user_mismatch"
            assert uds_meta["identity"]["user"] == ALICE

            # Coordinated shutdown: stopping the principal server stops TCP.
            uds.should_exit = True
            assert h.done.wait(15), "run_servers did not return"
            assert h.errors == []
            with pysocket.socket() as c:
                c.settimeout(2)
                with pytest.raises(OSError):
                    c.connect(("127.0.0.1", port))
