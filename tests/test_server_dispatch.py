"""Regression tests for MCP tool dispatch in PrismindServer.

Background: The dispatch handler in server.py was dropping extended fields
(priority, category, blocked_by, user) when forwarding `add_task` and
`update_task_status` calls to the underlying ProgressTools. This led to
silent data loss — the magickit caller saw the field in the response
(because the response is built in magickit), but Google Sheets never
received the value.

These tests pin the contract: the dispatch must pass every documented
field through to the implementation, and the input schemas must declare
the fields so MCP validation does not silently strip them.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from spirrow_prismind.server import PrismindServer, TOOLS


def _make_server_with_mock_progress() -> tuple[PrismindServer, MagicMock]:
    """Return a PrismindServer wired to a mocked ProgressTools.

    Skips real initialization by setting _initialized = True.
    """
    server = PrismindServer()
    server._initialized = True

    # The dispatcher checks `not self._project_tools` for tools that require
    # Google auth and bails early; satisfy that with a sentinel mock.
    server._project_tools = MagicMock()

    progress = MagicMock()
    server._progress_tools = progress

    # Default return values that satisfy the response-building code paths.
    progress.add_task.return_value = MagicMock(
        success=True,
        project="test",
        task_id="T01",
        updated_fields=["phase", "task_id", "name", "status"],
        message="ok",
    )
    progress.update_task_status.return_value = MagicMock(
        success=True,
        project="test",
        task_id="T01",
        updated_fields=["status"],
        message="ok",
    )
    return server, progress


def _tool_schema(tool_name: str) -> dict:
    """Look up the inputSchema dict for a Tool by name."""
    for tool in TOOLS:
        if tool.name == tool_name:
            return tool.inputSchema
    raise AssertionError(f"Tool {tool_name!r} not declared in TOOLS")



def _make_server_with_mock_catalog() -> tuple[PrismindServer, MagicMock]:
    """Return a PrismindServer wired to a mocked CatalogTools."""
    server = PrismindServer()
    server._initialized = True
    server._project_tools = MagicMock()

    catalog = MagicMock()
    server._catalog_tools = catalog
    catalog.search_catalog.return_value = MagicMock(
        success=True, total_count=0, documents=[], message="ok"
    )
    return server, catalog


class TestAddTaskDispatch:
    """Verify add_task dispatch forwards all extended fields."""

    def test_dispatch_forwards_priority_category_blocked_by_user(self):
        server, progress = _make_server_with_mock_progress()

        asyncio.run(
            server._dispatch_tool(
                "add_task",
                {
                    "phase": "design",
                    "task_id": "T99",
                    "name": "Test Task",
                    "description": "desc",
                    "priority": "high",
                    "category": "feature",
                    "blocked_by": ["T01", "T02"],
                    "project": "p1",
                    "user": "u1",
                },
            )
        )

        progress.add_task.assert_called_once()
        kwargs = progress.add_task.call_args.kwargs
        assert kwargs["phase"] == "design"
        assert kwargs["task_id"] == "T99"
        assert kwargs["name"] == "Test Task"
        assert kwargs["description"] == "desc"
        assert kwargs["priority"] == "high"
        assert kwargs["category"] == "feature"
        assert kwargs["blocked_by"] == ["T01", "T02"]
        assert kwargs["project"] == "p1"
        assert kwargs["user"] == "u1"

    def test_dispatch_omits_unspecified_fields_as_none(self):
        """When caller does not supply optional fields, dispatch must pass
        None / default rather than fabricating values."""
        server, progress = _make_server_with_mock_progress()

        asyncio.run(
            server._dispatch_tool(
                "add_task",
                {
                    "phase": "design",
                    "task_id": "T99",
                    "name": "Minimal Task",
                },
            )
        )

        progress.add_task.assert_called_once()
        kwargs = progress.add_task.call_args.kwargs
        # Optional fields should not silently coerce to wrong defaults
        # (e.g. priority must not be hard-coded to "medium" at dispatch).
        assert kwargs.get("priority") in (None, "medium")
        assert kwargs.get("category") in (None, "")
        assert kwargs.get("blocked_by") in (None, [])
        assert kwargs.get("user") is None


class TestAddTaskInputSchema:
    """Verify the MCP input schema declares all fields the dispatch handles."""

    def test_schema_declares_extended_fields(self):
        schema = _tool_schema("add_task")
        properties = schema.get("properties", {})
        for field in ("priority", "category", "blocked_by", "user"):
            assert field in properties, (
                f"add_task input schema must declare {field!r} so MCP "
                f"validators do not strip it. Current schema lists "
                f"{sorted(properties.keys())}."
            )


class TestUpdateTaskStatusDispatch:
    """Verify update_task_status dispatch forwards all extended fields.

    update_task_status is the underlying call for start_task / complete_task /
    block_task convenience wrappers; the wrappers do not currently pass these
    fields, but if a future caller does, dispatch must not drop them.
    """

    def test_dispatch_forwards_priority_category_blocked_by_user(self):
        server, progress = _make_server_with_mock_progress()

        asyncio.run(
            server._dispatch_tool(
                "update_task_status",
                {
                    "task_id": "T01",
                    "status": "in_progress",
                    "phase": "design",
                    "blockers": ["b1"],
                    "notes": "n",
                    "priority": "high",
                    "category": "bug",
                    "blocked_by": ["T00"],
                    "project": "p1",
                    "user": "u1",
                },
            )
        )

        progress.update_task_status.assert_called_once()
        kwargs = progress.update_task_status.call_args.kwargs
        assert kwargs["task_id"] == "T01"
        assert kwargs["status"] == "in_progress"
        assert kwargs["blockers"] == ["b1"]
        assert kwargs["notes"] == "n"
        assert kwargs["priority"] == "high"
        assert kwargs["category"] == "bug"
        assert kwargs["blocked_by"] == ["T00"]
        assert kwargs["user"] == "u1"


class TestUpdateTaskStatusInputSchema:
    def test_schema_declares_extended_fields(self):
        schema = _tool_schema("update_task_status")
        properties = schema.get("properties", {})
        for field in ("priority", "category", "blocked_by", "user"):
            assert field in properties, (
                f"update_task_status input schema must declare {field!r}. "
                f"Current schema lists {sorted(properties.keys())}."
            )


def _stdio_identity_server() -> PrismindServer:
    """A server answering on stdio whose principal is ``test_user``."""
    server = PrismindServer()
    server._transport = "stdio"
    server.config = SimpleNamespace(user_name="test_user")
    return server


class TestUpsertIdentityDispatch:
    """Verify upsert_identity dispatch forwards all fields and shapes the response.

    Shape locked by msg-002 §1.1 / msg-005 D-5 (α): independence_class is
    required (enum-validated), allowed_roles is required unless
    keep_allowed_roles=True. ``embodiment`` was removed in G1
    (T-adr12-g1-identity-embodiment-removal): non-null is refused before any
    write, absent / null are accepted.

    These tests run on stdio: since PR-1b (T-prismind-session-user-from-
    authenticated-principal r10 B32) the network transport refuses
    ``upsert_identity`` before this branch, which
    ``tests/test_identity_network_refusal.py`` covers.
    """

    def test_dispatch_forwards_fields_and_returns_identity(self):
        from spirrow_prismind.models import IdentityInfo, UpsertIdentityResult

        server = _stdio_identity_server()
        server._initialized = True
        server._project_tools = MagicMock()
        session = MagicMock()
        server._session_tools = session

        identity = IdentityInfo(
            identity_name="Heisenberg",
            user="test_user",
            allowed_roles=["proposer", "reviewer", "implementer"],
            independence_class="main-chain",
            persona_description="Heisenberg",
            created_at="2026-05-28T00:00:00",
            updated_at="2026-05-28T00:00:01",
        )
        session.upsert_identity.return_value = UpsertIdentityResult(
            success=True, identity=identity, created=True, message="ok",
        )

        result = asyncio.run(
            server._dispatch_tool(
                "upsert_identity",
                {
                    "identity_name": "Heisenberg",
                    "independence_class": "main-chain",
                    "allowed_roles": ["proposer", "reviewer", "implementer"],
                    "persona_description": "Heisenberg",
                    "user": "test_user",
                },
            )
        )

        session.upsert_identity.assert_called_once()
        kwargs = session.upsert_identity.call_args.kwargs
        for field in (
            "identity_name", "independence_class",
            "allowed_roles", "keep_allowed_roles", "persona_description", "user",
        ):
            assert field in kwargs, f"upsert_identity dispatch dropped {field!r}"
        assert "embodiment" not in kwargs

        assert result["success"] is True
        assert result["created"] is True
        assert result["identity"]["identity_name"] == "Heisenberg"
        # G1: the identity payload carries no embodiment key at all.
        assert "embodiment" not in result["identity"]
        assert result["identity"]["independence_class"] == "main-chain"
        assert result["identity"]["allowed_roles"] == ["proposer", "reviewer", "implementer"]

    def test_dispatch_defaults_keep_allowed_roles_to_false(self):
        """keep_allowed_roles is forwarded as False when omitted from args."""
        from spirrow_prismind.models import UpsertIdentityResult

        server = _stdio_identity_server()
        server._initialized = True
        server._project_tools = MagicMock()
        session = MagicMock()
        server._session_tools = session
        session.upsert_identity.return_value = UpsertIdentityResult(
            success=True, identity=None, created=True, message="ok",
        )

        asyncio.run(
            server._dispatch_tool(
                "upsert_identity",
                {
                    "identity_name": "Heisenberg",
                    "independence_class": "main-chain",
                    "allowed_roles": ["proposer"],
                },
            )
        )
        assert session.upsert_identity.call_args.kwargs["keep_allowed_roles"] is False

    @pytest.mark.parametrize(
        "value",
        ["terminal_coding_agent", "web_ai_chat", "duet_app", "unknown", "", False, 0, [], {}],
        ids=["terminal", "web", "duet-app", "unknown", "empty-str", "false", "zero", "list", "dict"],
    )
    def test_upsert_identity_refuses_non_null_embodiment(self, value):
        """Any non-null embodiment -- falsy ones included -- is refused and
        no write path (session tools / memory) is reached."""
        server = _stdio_identity_server()
        server._initialized = True
        server._project_tools = MagicMock()
        session = MagicMock()
        server._session_tools = session

        result = asyncio.run(
            server._dispatch_tool(
                "upsert_identity",
                {
                    "identity_name": "Heisenberg",
                    "independence_class": "main-chain",
                    "allowed_roles": ["proposer"],
                    "embodiment": value,
                },
            )
        )

        assert result["success"] is False
        assert result["identity"] is None
        assert result["created"] is False
        assert "embodiment" in result["message"]
        session.upsert_identity.assert_not_called()
        session.memory.save_identity.assert_not_called()
        assert session.mock_calls == []

    @pytest.mark.parametrize("with_key", [False, True], ids=["absent", "null"])
    def test_upsert_identity_accepts_absent_or_null_embodiment(self, with_key):
        from spirrow_prismind.models import UpsertIdentityResult

        server = _stdio_identity_server()
        server._initialized = True
        server._project_tools = MagicMock()
        session = MagicMock()
        server._session_tools = session
        session.upsert_identity.return_value = UpsertIdentityResult(
            success=True, identity=None, created=True, message="ok",
        )
        args = {
            "identity_name": "Heisenberg",
            "independence_class": "main-chain",
            "allowed_roles": ["proposer"],
        }
        if with_key:
            args["embodiment"] = None

        result = asyncio.run(server._dispatch_tool("upsert_identity", args))

        assert result["success"] is True
        session.upsert_identity.assert_called_once()
        assert "embodiment" not in session.upsert_identity.call_args.kwargs

    def test_input_schema_declares_required_and_optional_fields(self):
        """``identity_name`` + ``independence_class`` are required; G1 removed
        ``embodiment`` from the schema entirely."""
        schema = _tool_schema("upsert_identity")
        properties = schema.get("properties", {})
        assert "embodiment" not in properties
        for field in (
            "identity_name", "independence_class",
            "allowed_roles", "keep_allowed_roles", "persona_description", "user",
        ):
            assert field in properties, (
                f"upsert_identity input schema must declare {field!r}. "
                f"Current schema lists {sorted(properties.keys())}."
            )
        assert schema.get("required") == [
            "identity_name", "independence_class",
        ]
        assert properties["independence_class"]["enum"] == [
            "main-chain", "independent", "human", "machine",
        ]


class TestListContextAuthorsDispatchIdentity:
    """list_context_authors response must surface the joined identity field."""

    def test_response_includes_identity_field(self):
        from datetime import datetime

        from spirrow_prismind.models import (
            ContextAuthor,
            ContextAuthorsResult,
            IdentityInfo,
        )

        server = PrismindServer()
        server._initialized = True
        server._project_tools = MagicMock()
        session = MagicMock()
        server._session_tools = session

        identity = IdentityInfo(
            identity_name="ident-1",
            user="u",
            allowed_roles=["proposer"],
            independence_class="main-chain",
            persona_description="Disp",
        )
        session.list_context_authors.return_value = ContextAuthorsResult(
            success=True,
            project="p1",
            authors=[
                ContextAuthor(
                    author="ident-1",
                    user="u",
                    current_phase="P1",
                    current_task="T1",
                    updated_at=datetime(2026, 5, 28, 0, 0, 0),
                    identity=identity,
                ),
                ContextAuthor(
                    author="other",
                    user="u",
                    updated_at=datetime(2026, 5, 27, 0, 0, 0),
                    identity=None,
                ),
            ],
            total_count=2,
            message="",
        )

        result = asyncio.run(
            server._dispatch_tool("list_context_authors", {"project": "p1"})
        )

        assert result["success"] is True
        assert len(result["authors"]) == 2
        with_ident = result["authors"][0]
        assert with_ident["identity"] is not None
        assert with_ident["identity"]["allowed_roles"] == ["proposer"]
        # G1: no embodiment key on the identity payload.
        assert "embodiment" not in with_ident["identity"]
        assert with_ident["identity"]["independence_class"] == "main-chain"

        without_ident = result["authors"][1]
        assert without_ident["identity"] is None


class TestUpdateTaskDispatchUnaffected:
    """Sanity: update_task dispatch was already correct — pin the behavior."""

    def test_dispatch_forwards_all_fields(self):
        server, progress = _make_server_with_mock_progress()
        progress.update_task.return_value = MagicMock(
            success=True,
            project="test",
            task_id="T01",
            updated_fields=["category"],
            phase_moved=False,
            old_phase="design",
            new_phase="design",
            message="ok",
        )

        asyncio.run(
            server._dispatch_tool(
                "update_task",
                {
                    "task_id": "T01",
                    "phase": "design",
                    "name": "n",
                    "description": "d",
                    "status": "in_progress",
                    "priority": "low",
                    "category": "test",
                    "blocked_by": ["T00"],
                    "blockers": ["x"],
                    "new_phase": "implementation",
                    "project": "p1",
                    "user": "u1",
                },
            )
        )

        progress.update_task.assert_called_once()
        kwargs = progress.update_task.call_args.kwargs
        for field in (
            "task_id", "phase", "name", "description", "status",
            "priority", "category", "blocked_by", "blockers", "new_phase",
            "project", "user",
        ):
            assert field in kwargs, f"update_task dispatch dropped {field!r}"


class TestGetIdentityDispatch:
    """Verify the get_identity tool is declared and dispatched correctly.

    Magickit's role x allowed_roles gate (T-magickit-identity-extension
    msg-017 I-2) calls this tool; the fields pinned here are the ones the
    gate branches on.
    """

    @staticmethod
    def _server_with_session() -> tuple[PrismindServer, MagicMock]:
        server = PrismindServer()
        server._initialized = True
        server._project_tools = MagicMock()
        session = MagicMock()
        server._session_tools = session
        return server, session

    def test_tool_is_declared(self):
        schema = _tool_schema("get_identity")
        assert schema.get("required") == ["identity_name"]
        assert set(schema.get("properties", {})) == {"identity_name", "user"}

    def test_dispatch_threads_user_and_shapes_response(self):
        from spirrow_prismind.models import GetIdentityResult, IdentityInfo

        server, session = self._server_with_session()
        session.get_identity.return_value = GetIdentityResult(
            success=True,
            found=True,
            identity=IdentityInfo(
                identity_name="Einstein",
                user="sgadmin",
                allowed_roles=["naysayer"],
                independence_class="independent",
            ),
            message="ok",
        )

        result = asyncio.run(
            server._dispatch_tool(
                "get_identity",
                {"identity_name": "Einstein", "user": "sgadmin"},
            )
        )

        # user must be threaded: identity records are keyed by
        # (user, identity_name) and upsert_identity threads it too.
        kwargs = session.get_identity.call_args.kwargs
        assert kwargs["identity_name"] == "Einstein"
        assert kwargs["user"] == "sgadmin"

        assert result["success"] is True
        assert result["found"] is True
        assert result["identity"]["allowed_roles"] == ["naysayer"]

    def test_dispatch_reports_not_found_without_failing(self):
        from spirrow_prismind.models import GetIdentityResult

        server, session = self._server_with_session()
        session.get_identity.return_value = GetIdentityResult(
            success=True, found=False, identity=None, message="unregistered",
        )

        result = asyncio.run(
            server._dispatch_tool("get_identity", {"identity_name": "Nobody"})
        )

        assert result["success"] is True
        assert result["found"] is False
        assert result["identity"] is None


class TestSearchCatalogDispatch:
    """`project` must reach CatalogTools.

    CatalogTools.search_catalog has always accepted `project` and uses it
    purely as a RAG filter — it never validates that the project is
    registered. The dispatch dropped it and the schema never declared it, so
    the only way to search another project was `switch_project`: a mutation
    of session state performed to accomplish a read.

    Same failure this module was written for (see the module docstring):
    a documented field silently not forwarded.
    """

    def test_dispatch_forwards_project(self):
        server, catalog = _make_server_with_mock_catalog()

        asyncio.run(
            server._dispatch_tool(
                "search_catalog",
                {"query": "design", "project": "spirrow-docs", "limit": 5},
            )
        )

        kwargs = catalog.search_catalog.call_args.kwargs
        assert kwargs["project"] == "spirrow-docs"
        assert kwargs["query"] == "design"
        assert kwargs["limit"] == 5

    def test_omitted_project_is_none_so_current_project_applies(self):
        """The default must not change: None lets CatalogTools fall back."""
        server, catalog = _make_server_with_mock_catalog()

        asyncio.run(server._dispatch_tool("search_catalog", {"query": "x"}))

        assert catalog.search_catalog.call_args.kwargs["project"] is None

    def test_schema_declares_project(self):
        schema = _tool_schema("search_catalog")
        assert "project" in schema["properties"]


class TestProgressUserForwarding:
    """get_task / delete_task advertise `user` and must forward it.

    add_task, update_task and update_task_status already do. These two did
    not, so a caller-supplied user was accepted and dropped.

    list_context_authors is deliberately excluded: it carries a comment
    explaining that session state is keyed under Prismind's default user, so
    threading a Magickit-supplied user there would never match.
    """

    def test_get_task_forwards_user(self):
        server, progress = _make_server_with_mock_progress()

        asyncio.run(
            server._dispatch_tool(
                "get_task", {"task_id": "T01", "project": "p1", "user": "u1"}
            )
        )

        assert progress.get_task.call_args.kwargs["user"] == "u1"

    def test_delete_task_forwards_user(self):
        server, progress = _make_server_with_mock_progress()

        asyncio.run(
            server._dispatch_tool(
                "delete_task", {"task_id": "T01", "project": "p1", "user": "u1"}
            )
        )

        assert progress.delete_task.call_args.kwargs["user"] == "u1"


class TestSearchCatalogStatusDispatch:
    """`status` must reach CatalogTools, like `project` before it."""

    def test_dispatch_forwards_status(self):
        server, catalog = _make_server_with_mock_catalog()

        asyncio.run(
            server._dispatch_tool(
                "search_catalog", {"query": "x", "status": "all"}
            )
        )

        assert catalog.search_catalog.call_args.kwargs["status"] == "all"

    def test_omitted_status_is_none_so_the_default_applies(self):
        server, catalog = _make_server_with_mock_catalog()

        asyncio.run(server._dispatch_tool("search_catalog", {"query": "x"}))

        assert catalog.search_catalog.call_args.kwargs["status"] is None

    def test_schema_declares_status(self):
        assert "status" in _tool_schema("search_catalog")["properties"]


class TestCheckDocumentLinksDispatch:
    """T9: arguments reach CatalogTools; the schema enum is ALL_CHECKS."""

    def test_dispatch_forwards_arguments_and_returns_dict(self):
        server, catalog = _make_server_with_mock_catalog()
        catalog.check_document_links.return_value = {
            "success": True,
            "findings": [{"check": "orphan", "doc_id": "a:b", "path": "x.md"}],
        }

        result = asyncio.run(
            server._dispatch_tool(
                "check_document_links",
                {
                    "project": "p",
                    "doc_type": "wiki",
                    "checks": ["orphan"],
                    "stale_after_days": 30,
                },
            )
        )

        kwargs = catalog.check_document_links.call_args.kwargs
        assert kwargs == {
            "project": "p",
            "doc_type": "wiki",
            "checks": ["orphan"],
            "stale_after_days": 30,
        }
        assert result["findings"][0] == {
            "check": "orphan",
            "doc_id": "a:b",
            "path": "x.md",
        }

    def test_omitted_arguments_take_defaults(self):
        server, catalog = _make_server_with_mock_catalog()
        catalog.check_document_links.return_value = {"success": True}

        asyncio.run(server._dispatch_tool("check_document_links", {}))

        kwargs = catalog.check_document_links.call_args.kwargs
        assert kwargs["project"] is None
        assert kwargs["checks"] is None
        assert kwargs["stale_after_days"] == 180

    def test_through_call_tool_with_real_catalog_tools(self, tmp_path):
        """End to end through the MCP handler with a real filesystem store."""
        from spirrow_prismind.integrations.filesystem_document_store import (
            FilesystemDocumentStore,
        )
        from spirrow_prismind.tools.catalog_tools import CatalogTools

        docs = tmp_path / "r" / "docs"
        docs.mkdir(parents=True)
        (docs / "a.md").write_text(
            "---\nid: r:a\nlast_verified: 2026-12-01\n---\n[[r:missing]]\n",
            encoding="utf-8",
        )
        (tmp_path / "repos.toml").write_text('[repos]\nr = "r"\n', encoding="utf-8")

        server = PrismindServer()
        server._initialized = True
        server._project_tools = MagicMock()
        server._catalog_tools = CatalogTools(
            rag_client=MagicMock(),
            sheets_client=MagicMock(),
            project_tools=MagicMock(),
            store=FilesystemDocumentStore(root=str(tmp_path)),
        )

        out = asyncio.run(
            server._handle_tool_call(
                "check_document_links",
                {"project": "r", "checks": ["broken_link"]},
            )
        )
        payload = json.loads(out[0].text)
        assert payload["success"] is True
        assert payload["counts"] == {"broken_link": 1}
        assert payload["findings"] == [
            {
                "check": "broken_link",
                "doc_id": "r:a",
                "path": "r/docs/a.md",
                "target": "r:missing",
            }
        ]

    def test_schema_enum_matches_all_checks(self):
        from spirrow_prismind.integrations.doc_links import ALL_CHECKS

        schema = _tool_schema("check_document_links")
        assert schema["properties"]["checks"]["items"]["enum"] == list(ALL_CHECKS)
        assert set(schema["properties"]) == {
            "project",
            "doc_type",
            "checks",
            "stale_after_days",
        }


class TestFindWikiBySourceDispatch:
    """R1: find_wiki_by_source reaches CatalogTools; handler-to-filesystem
    integration through ``_handle_tool_call`` (MCP transport and
    protocol-level request validation are not exercised)."""

    def test_dispatch_forwards_arguments(self):
        server, catalog = _make_server_with_mock_catalog()
        catalog.find_wiki_by_source.return_value = {"success": True}

        asyncio.run(
            server._dispatch_tool(
                "find_wiki_by_source",
                {
                    "kind": "thread",
                    "project": "spirrow-magickit",
                    "thread_id": "T-a",
                    "msg_id": "msg-20",
                    "include_dead": True,
                },
            )
        )
        assert catalog.find_wiki_by_source.call_args.kwargs == {
            "kind": "thread",
            "project": "spirrow-magickit",
            "thread_id": "T-a",
            "id": None,
            "msg_id": "msg-20",
            "include_dead": True,
        }

    def test_omitted_arguments(self):
        server, catalog = _make_server_with_mock_catalog()
        catalog.find_wiki_by_source.return_value = {"success": True}

        asyncio.run(
            server._dispatch_tool("find_wiki_by_source", {"kind": "knowledge"})
        )
        kwargs = catalog.find_wiki_by_source.call_args.kwargs
        assert kwargs["msg_id"] is None
        assert kwargs["include_dead"] is False

    def test_schema(self):
        from spirrow_prismind.integrations.doc_links import SOURCE_KINDS

        schema = _tool_schema("find_wiki_by_source")
        assert schema["required"] == ["kind"]
        assert schema["properties"]["kind"]["enum"] == list(SOURCE_KINDS)
        assert set(schema["properties"]) == {
            "kind",
            "project",
            "thread_id",
            "id",
            "msg_id",
            "include_dead",
        }

    @pytest.fixture
    def server(self, tmp_path):
        from spirrow_prismind.integrations.filesystem_document_store import (
            FilesystemDocumentStore,
        )
        from spirrow_prismind.tools.catalog_tools import CatalogTools

        docs = tmp_path / "r" / "docs"
        docs.mkdir(parents=True)
        for name, msg in (("x", "msg-10"), ("y", "msg-20")):
            (docs / f"wiki-{name}.md").write_text(
                f"---\nid: r:wiki-{name}\ntype: wiki\nsources:\n"
                "  - {key: s1, kind: thread, project: P, thread_id: T, "
                "last_msg_id: msg-30, ingested: 2026-12-06}\n"
                f"---\nClaim. (src: s1#{msg})\n",
                encoding="utf-8",
            )
        (tmp_path / "repos.toml").write_text('[repos]\nr = "r"\n', encoding="utf-8")

        server = PrismindServer()
        server._initialized = True
        server._project_tools = MagicMock()
        server._catalog_tools = CatalogTools(
            rag_client=MagicMock(),
            sheets_client=MagicMock(),
            project_tools=MagicMock(),
            store=FilesystemDocumentStore(
                root=str(tmp_path), work_root=str(tmp_path / "_work")
            ),
        )
        return server

    def _call(self, server, args):
        out = asyncio.run(server._handle_tool_call("find_wiki_by_source", args))
        return json.loads(out[0].text)

    def test_msg_id_given_and_omitted_through_call_tool(self, server):
        base = {"kind": "thread", "project": "P", "thread_id": "T"}

        payload = self._call(server, base)
        assert payload["success"] is True
        assert [m["doc_id"] for m in payload["matches"]] == ["r:wiki-x", "r:wiki-y"]
        assert all(m["matched_by"] == [] for m in payload["matches"])

        payload = self._call(server, {**base, "msg_id": "msg-20"})
        assert payload["matches"] == [
            {
                "doc_id": "r:wiki-y",
                "status": "active",
                "key": "s1",
                "kind": "thread",
                "last_msg_id": "msg-30",
                "ingested": "2026-12-06",
                "matched_by": ["citation"],
            }
        ]

    @pytest.mark.parametrize(
        "args",
        [
            {"kind": "knowledge", "id": "42", "msg_id": "msg-20"},
            {"kind": "thread", "project": "P", "thread_id": "T", "msg_id": ""},
        ],
    )
    def test_msg_id_input_errors_through_call_tool(self, server, args):
        payload = self._call(server, args)
        assert payload["success"] is False
        assert "msg_id" in payload["message"]
