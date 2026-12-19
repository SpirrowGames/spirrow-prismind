"""delete_knowledge restored, and get_knowledge's user handling.

spirrow-prismind/T-prismind-delete-knowledge-restoration: ruling A
(msg-829), mapped onto the transport modes by Takahito (msg-898) and the
r6 final design (msg-901, §4 amended by msg-903).

msg-829's "enforce_principal off / on" is not a flag; it is these modes:

- stdio (``MODE_STDIO``): the configured ``user_name`` is the principal.
- legacy TCP/SSE (``MODE_LEGACY``) is "off": a call without a principal
  deletes by ID only and logs. It goes away with the legacy mode in Phase 2b.
- the principal socket (``MODE_PRINCIPAL``) is "on": a call without a
  principal is refused with ``principal_required``.

The no-principal ``MODE_PRINCIPAL`` refusal below checks the principal
socket only. It is not the Phase 2b acceptance check: that one (no
principal-less delete on any SSE/HTTP path) is registered in
T-prismind-session-user-from-authenticated-principal msg-864.

The store-level boundary of what a delete may remove is tested once, in
``tests/test_knowledge_get_and_delete_guard.py``; the classification table
once, in ``tests/test_call_auth.py``.
"""

import asyncio
import logging
from unittest.mock import MagicMock

import pytest

from spirrow_prismind.call_auth import (
    LEGACY_FREEZE_EXCEPTIONS,
    LEGACY_IGNORES_USER,
    LEGACY_USER,
    CallAuth,
)
from spirrow_prismind.server import PrismindServer

ALICE = "Alice"
BOB = "Bob"

# LEGACY_USER's keys as frozen from d3688d5 (PR-1a r8 A14).
FROZEN_BASE_TOOLS = {
    "list_sessions", "delete_session", "get_identity", "upsert_identity",
    "update_task_status", "add_task", "get_task", "delete_task", "update_task",
    "start_session", "end_session", "save_session", "update_session_progress",
    "list_context_authors",
}


def test_legacy_freeze_exceptions_are_only_delete_knowledge():
    assert LEGACY_FREEZE_EXCEPTIONS == {"delete_knowledge"}
    assert set(LEGACY_USER) - LEGACY_FREEZE_EXCEPTIONS == FROZEN_BASE_TOOLS
    assert LEGACY_USER["delete_knowledge"] == LEGACY_IGNORES_USER


@pytest.fixture
def setup(knowledge_tools, mock_rag_client):
    """A server over a real KnowledgeTools, one stored row, and spies."""
    added = knowledge_tools.add_knowledge(content="shared", category="その他")
    assert added.success is True
    kid = added.knowledge_id
    delete_spy = MagicMock(wraps=knowledge_tools.delete_knowledge)
    get_spy = MagicMock(wraps=knowledge_tools.get_knowledge)
    knowledge_tools.delete_knowledge = delete_spy
    knowledge_tools.get_knowledge = get_spy
    srv = PrismindServer()
    srv._initialized = True
    srv._project_tools = MagicMock()
    srv._knowledge_tools = knowledge_tools
    return srv, kid, delete_spy, get_spy, mock_rag_client


def _call(srv, name, args, auth):
    return asyncio.run(srv._dispatch_tool(name, args, auth))


class TestStdio:
    def test_user_name_is_principal_and_delete_reaches_store(self, setup):
        srv, kid, delete_spy, _, rag = setup
        out = _call(srv, "delete_knowledge", {"knowledge_id": kid}, CallAuth.stdio(ALICE))
        assert out["success"] is True
        assert out["rag_deleted"] is True
        delete_spy.assert_called_once()
        assert rag.get_document(kid) is None


@pytest.mark.parametrize(
    "auth", [CallAuth.stdio(ALICE), CallAuth.uds(ALICE)],
    ids=["stdio-user_name", "principal-socket-injected"],
)
class TestMismatch:
    """On both paths: user_mismatch, the tool is not called, the row stays."""

    def test_delete_mismatch_refused_before_tool(self, setup, auth):
        srv, kid, delete_spy, _, rag = setup
        out = _call(srv, "delete_knowledge", {"knowledge_id": kid, "user": BOB}, auth)
        assert out["success"] is False
        assert out["error"] == "user_mismatch"
        delete_spy.assert_not_called()
        assert rag.get_document(kid) is not None

    def test_principal_deletes(self, setup, auth):
        srv, kid, delete_spy, _, rag = setup
        out = _call(srv, "delete_knowledge", {"knowledge_id": kid, "user": ALICE}, auth)
        assert out["success"] is True
        delete_spy.assert_called_once()
        assert rag.get_document(kid) is None


class TestLegacyNoPrincipal:
    """msg-829 "off": the legacy TCP/SSE app, until Phase 2b removes it."""

    @pytest.mark.parametrize("extra", [{}, {"user": BOB}], ids=["no-user", "user-arg"])
    def test_deletes_by_id_and_logs(self, setup, caplog, extra):
        srv, kid, delete_spy, _, rag = setup
        caplog.set_level(logging.WARNING, logger="spirrow_prismind.server")
        out = _call(srv, "delete_knowledge", {"knowledge_id": kid, **extra}, CallAuth.legacy())
        assert out["success"] is True
        assert rag.get_document(kid) is None
        delete_spy.assert_called_once()
        records = [
            r for r in caplog.records
            if "delete_knowledge" in r.getMessage()
            and "unauthenticated-legacy" in r.getMessage()
        ]
        assert len(records) == 1
        assert kid in records[0].getMessage()


class TestPrincipalSocketNoPrincipal:
    """msg-829 "on": the principal socket refuses a call without a principal.

    This checks the principal socket only; it is not the Phase 2b acceptance
    check (msg-864), which covers every SSE/HTTP path."""

    @pytest.mark.parametrize("extra", [{}, {"user": ALICE}], ids=["no-user", "user-arg"])
    def test_refused_and_row_kept(self, setup, extra):
        srv, kid, delete_spy, _, rag = setup
        out = _call(srv, "delete_knowledge", {"knowledge_id": kid, **extra}, CallAuth.uds(None))
        assert out["success"] is False
        assert out["error"] == "principal_required"
        delete_spy.assert_not_called()
        assert rag.get_document(kid) is not None


NOT_FORWARDED = {
    "omitted": ({}, CallAuth.stdio(ALICE)),
    "same-as-principal": ({"user": ALICE}, CallAuth.uds(ALICE)),
    "legacy-with-user": ({"user": BOB}, CallAuth.legacy()),
}


@pytest.mark.parametrize("case", sorted(NOT_FORWARDED))
class TestUserNeverForwarded:
    """D3: ``user`` never reaches knowledge_tools, on any success path."""

    def test_delete(self, setup, case):
        srv, kid, delete_spy, _, _ = setup
        extra, auth = NOT_FORWARDED[case]
        out = _call(srv, "delete_knowledge", {"knowledge_id": kid, **extra}, auth)
        assert out["success"] is True
        assert "user" not in delete_spy.call_args.kwargs

    def test_get(self, setup, case):
        srv, kid, _, get_spy, _ = setup
        extra, auth = NOT_FORWARDED[case]
        out = _call(srv, "get_knowledge", {"knowledge_id": kid, **extra}, auth)
        assert out["success"] is True and out["found"] is True
        assert "user" not in get_spy.call_args.kwargs


@pytest.mark.parametrize(
    "auth", [CallAuth.stdio(ALICE), CallAuth.uds(ALICE), CallAuth.legacy()],
    ids=["stdio", "principal-socket", "legacy"],
)
def test_get_knowledge_reads_with_a_different_user(setup, auth):
    """get_knowledge is unscoped: a different user is neither checked nor passed on."""
    srv, kid, _, get_spy, _ = setup
    out = _call(srv, "get_knowledge", {"knowledge_id": kid, "user": BOB}, auth)
    assert out["success"] is True and out["found"] is True
    assert "user" not in get_spy.call_args.kwargs
