"""The network app's ``user`` behaviour is frozen to the base revision.

T-prismind-session-user-from-authenticated-principal, PR-1a (design r4 B13,
r5 B17, r6 A12, r8 A14). Base: ``origin/develop`` at ``d3688d5``, which does
not contain #49 (F1), so ``start_session`` and the three session writes
ignore ``user`` there.

Every call here goes through ``_handle_tool_call`` (JSON in, JSON out) on a
server that was never started on stdio, i.e. the ``unauthenticated-legacy``
CallAuth the SSE app gets. The session and identity cases run against a real
``SessionTools`` and store; the task-tool cases use a mocked ``ProgressTools``
and check the ``user`` it receives. This module imports nothing PR-1a added, so it runs unchanged against
the base revision too; the expected values were checked there (see the PR
body).

Exception since PR-1b (r10 B32): ``upsert_identity`` is refused on the
network, so ``test_upsert_identity_refused_on_network`` does not hold on the
base.

Exception since F1 (#49, T-prismind-forward-caller-user), merged after
PR-1a: per the follow-up's "base with #49" rule (its msg-524, Obj-4-1) the
four session tools follow F1 on the legacy app, so
``TestStartSessionF1SelectsUser`` and ``TestSessionWritesF1RefuseMismatch``
hold on the base with #49, not on ``d3688d5``.

Exception since T-prismind-delete-knowledge-restoration (ruling A msg-829,
mapped onto the modes by msg-898 / msg-901): at the base every MCP
``delete_knowledge`` failed, and on the network it now deletes by ID only,
so ``TestDeleteKnowledgeRestoredOnNetwork`` does not hold on the base either.
"""

import asyncio
import copy
import json
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from spirrow_prismind.integrations.memory_client import Identity, SessionState
from spirrow_prismind.server import PrismindServer
from spirrow_prismind.tools.session_tools import SessionTools
from tests.mocks import MockMemoryClient, MockRAGClient
from tests.test_session_thread_partition import FakeProjectTools

PROJECT = "proj"
DEFAULT_USER = "sgadmin"
BOB = "Bob"
AUTHOR = "Heisenberg"
SESSION_PREFIXES = ("prismind:session:", "prismind:thread_session:")


def _seed(store: MockMemoryClient, user: str, marker: str) -> None:
    store.save_session_state(SessionState(
        project=PROJECT, user=user, author=AUTHOR, thread="",
        current_phase=f"phase-{marker}", current_task=f"task-{marker}",
        last_completed="", blockers=[], notes=f"notes-{marker}",
        last_summary=marker, next_action=f"next-{marker}",
    ))


def _session_snapshot(store: MockMemoryClient) -> dict:
    return {
        k: copy.deepcopy(e.value)
        for k, e in store._storage.items()
        if k.startswith(SESSION_PREFIXES)
    }


def _key(user: str) -> str:
    return f"prismind:session:{PROJECT}:{user}:{AUTHOR}"


@pytest.fixture
def store():
    s = MockMemoryClient()
    _seed(s, DEFAULT_USER, "DEFAULT-MARKER")
    _seed(s, BOB, "BOB-MARKER")
    s.set_current_project(DEFAULT_USER, PROJECT)
    # AUTHOR is a registered identity of both users, so the legacy session
    # tools resolve it (ADR-11 resolver on legacy keys, thread
    # T-prismind-adr11-resolver-remaining-paths rev3 §1). Registering it is
    # harmless on the base revision too.
    for user in (DEFAULT_USER, BOB):
        s.save_identity(Identity(
            identity_name=AUTHOR, user=user, independence_class="main-chain",
        ))
    return s


@pytest.fixture
def server(store):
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
    return srv


def call(srv: PrismindServer, name: str, args: dict) -> dict:
    out = asyncio.run(srv._handle_tool_call(name, args))
    return json.loads(out[0].text)


class TestStartSessionF1SelectsUser:
    """A12: a read, so which marker comes back shows the partition used.

    Changed by F1 (#49, T-prismind-forward-caller-user), per the follow-up's
    "base with #49" rule (msg-524): on ``d3688d5`` this returned
    ``DEFAULT-MARKER``; the legacy app now reads Bob's partition, the window
    rulings msg-338 / msg-396 accept, and still changes no session record.
    """

    def test_returns_bobs_partition_marker_and_changes_no_session(self, server, store):
        before = _session_snapshot(store)

        out = call(server, "start_session", {
            "project": PROJECT, "author": AUTHOR, "user": BOB,
        })

        assert out["success"] is True
        assert out["last_summary"] == "BOB-MARKER"
        assert _session_snapshot(store) == before


@pytest.mark.parametrize("tool, args", [
    ("end_session", {"summary": "W"}),
    ("save_session", {"summary": "W"}),
    ("update_session_progress", {"current_task": "W"}),
])
class TestSessionWritesF1RefuseMismatch:
    """r5 B17 / Obj-4-1, "base with #49" case (msg-524): F1's write refusal is
    kept. On ``d3688d5`` a write with ``user=Bob`` landed in the default
    partition; with F1 it is refused and nothing is written, and a ``user``
    equal to the default still lands in the default partition, never Bob's."""

    def test_mismatched_user_refused_and_nothing_written(self, server, store, tool, args):
        before = _session_snapshot(store)

        out = call(server, tool, {
            **args, "project": PROJECT, "author": AUTHOR, "user": BOB,
        })

        assert out["success"] is False
        assert "does not match" in out["error"]
        assert _session_snapshot(store) == before

    def test_matching_user_lands_in_default_partition_never_bob(self, server, store, tool, args):
        before = _session_snapshot(store)

        out = call(server, tool, {
            **args, "project": PROJECT, "author": AUTHOR, "user": DEFAULT_USER,
        })

        assert out["success"] is True
        after = _session_snapshot(store)
        assert after[_key(BOB)] == before[_key(BOB)]
        changed = {k for k in after if after[k] != before.get(k)}
        assert changed == {_key(DEFAULT_USER)}


class TestConsumingToolsUseCallerUser:
    """The tools that pass the caller's ``user`` on keep doing so (the window ruling B accepts).

    ``upsert_identity`` is the exception since PR-1b: the network refuses it.
    """

    def test_list_sessions_lists_bob(self, server):
        out = call(server, "list_sessions", {"project": PROJECT, "user": BOB})
        assert out["success"] is True
        assert {s["user"] for s in out["sessions"]} == {BOB}

    def test_delete_session_deletes_bobs(self, server, store):
        out = call(server, "delete_session", {
            "project": PROJECT, "author": AUTHOR, "user": BOB,
        })
        assert out["success"] is True
        snap = _session_snapshot(store)
        assert _key(BOB) not in snap
        assert _key(DEFAULT_USER) in snap

    def test_get_identity_reads_bobs(self, server, store):
        store.save_identity(Identity(
            identity_name="Fermi", user=BOB, independence_class="main-chain",
        ))
        out = call(server, "get_identity", {"identity_name": "Fermi", "user": BOB})
        assert out["found"] is True
        assert out["identity"]["user"] == BOB

    def test_upsert_identity_refused_on_network(self, server, store):
        """Changed by PR-1b (r10 B32, msg-600): the one case in this module
        that no longer matches the base. On ``d3688d5`` this call wrote
        ``Fermi`` under Bob; the network transport now refuses every
        ``upsert_identity`` and writes nothing, under any user."""
        before = store.identity_snapshot()
        out = call(server, "upsert_identity", {
            "identity_name": "Fermi", "independence_class": "main-chain",
            "allowed_roles": ["proposer"], "user": BOB,
        })
        assert out["success"] is False
        assert out["error"] == "identity_write_not_available_on_network"
        assert store.identity_snapshot() == before

    @pytest.mark.parametrize("tool, args", [
        ("update_task_status", {"task_id": "T1", "status": "done"}),
        ("add_task", {"phase": "P", "task_id": "T1", "name": "n"}),
        ("get_task", {"task_id": "T1"}),
        ("delete_task", {"task_id": "T1"}),
        ("update_task", {"task_id": "T1"}),
    ])
    def test_task_tools_pass_bob(self, server, tool, args):
        progress = MagicMock()
        server._progress_tools = progress
        call(server, tool, {**args, "user": BOB})
        method = getattr(progress, tool)
        assert method.call_count == 1
        assert method.call_args.kwargs["user"] == BOB


class TestListContextAuthorsIgnoresUser:
    def test_output_same_with_and_without_user(self, server):
        without = call(server, "list_context_authors", {"project": PROJECT})
        with_bob = call(server, "list_context_authors", {"project": PROJECT, "user": BOB})
        for out in (without, with_bob):
            for a in out["authors"]:
                a.pop("updated_at", None)
        assert with_bob == without
        assert {a["user"] for a in without["authors"]} == {DEFAULT_USER, BOB}


class TestDeleteKnowledgeRestoredOnNetwork:
    """At d3688d5 every MCP delete_knowledge failed before reaching the tool.
    Restored: the legacy app reaches the tool and never passes ``user`` on."""

    def test_reaches_tool_without_user(self, server):
        knowledge = MagicMock()
        knowledge.delete_knowledge.return_value = MagicMock(
            success=True, knowledge_id="k1", project="", category="",
            rag_deleted=True, cache_cleared=False, message="",
        )
        server._knowledge_tools = knowledge
        out = call(server, "delete_knowledge", {"knowledge_id": "k1", "user": BOB})
        assert out["success"] is True
        knowledge.delete_knowledge.assert_called_once()
        assert "user" not in knowledge.delete_knowledge.call_args.kwargs
