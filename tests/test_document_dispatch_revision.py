"""The R3 conditional-write MCP contract, at the dispatch level.

PR #60 gate round 1, finding 8: the store and DocumentTools tests do not
show that the MCP schema declares ``expected_revision`` / ``frontmatter``,
that dispatch forwards them, or that dispatch returns ``revision``,
``conflict``, ``current_revision`` and ``already_exists``.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

from spirrow_prismind.server import TOOLS, PrismindServer


def _schema(name):
    for tool in TOOLS:
        if tool.name == name:
            return tool.inputSchema
    raise AssertionError(f"{name} not declared")


def _server():
    server = PrismindServer()
    server._initialized = True
    server._project_tools = MagicMock()
    docs = MagicMock()
    server._document_tools = docs
    return server, docs


def _dispatch(server, name, args):
    return asyncio.run(server._dispatch_tool(name, args))


def _update_result(**overrides):
    base = dict(
        success=True, doc_id="d", updated_fields=["content"], message="ok",
        revision="sha256:new", conflict=False, current_revision=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class TestSchema:
    def test_update_document_declares_revision_and_frontmatter(self):
        props = _schema("update_document")["properties"]
        assert props["expected_revision"]["type"] == "string"
        assert props["frontmatter"]["type"] == "object"
        assert "expected_revision" not in _schema("update_document").get(
            "required", []
        )


class TestGetDocument:
    def test_revision_is_returned(self):
        server, docs = _server()
        docs.get_document.return_value = SimpleNamespace(
            found=True, message="ok", candidates=[],
            document=SimpleNamespace(
                doc_id="d", name="n", doc_type="design", content="body",
                source="filesystem", metadata={}, revision="sha256:aa",
            ),
        )
        result = _dispatch(server, "get_document", {"doc_id": "d"})
        assert result["document"]["revision"] == "sha256:aa"


class TestUpdateDocument:
    def test_conditional_update_forwards_and_returns_revision(self):
        server, docs = _server()
        docs.update_document.return_value = _update_result()
        result = _dispatch(server, "update_document", {
            "doc_id": "d", "content": "new", "expected_revision": "sha256:aa",
        })
        kwargs = docs.update_document.call_args.kwargs
        assert kwargs["expected_revision"] == "sha256:aa"
        assert kwargs["frontmatter"] is None
        assert result["success"] is True
        assert result["revision"] == "sha256:new"
        assert result["conflict"] is False
        assert result["current_revision"] is None

    def test_conflict_is_returned(self):
        server, docs = _server()
        docs.update_document.return_value = _update_result(
            success=False, revision=None, conflict=True,
            current_revision="sha256:bb", message="conflict",
        )
        result = _dispatch(server, "update_document", {
            "doc_id": "d", "content": "new", "expected_revision": "sha256:aa",
        })
        assert result["success"] is False
        assert result["conflict"] is True
        assert result["current_revision"] == "sha256:bb"
        assert result["revision"] is None

    def test_frontmatter_only_update_is_forwarded(self):
        server, docs = _server()
        docs.update_document.return_value = _update_result(
            updated_fields=["frontmatter"]
        )
        fm = {"title": "T", "status": "review"}
        result = _dispatch(server, "update_document", {
            "doc_id": "d", "frontmatter": fm,
        })
        kwargs = docs.update_document.call_args.kwargs
        assert kwargs["frontmatter"] == fm
        assert kwargs["content"] is None
        assert kwargs["expected_revision"] is None
        assert result["updated_fields"] == ["frontmatter"]
        assert result["revision"] == "sha256:new"

    def test_conditional_frontmatter_update_forwards_both(self):
        """PR #60 gate round 4, finding 2: expected_revision and frontmatter
        are forwarded together when no content is given."""
        server, docs = _server()
        docs.update_document.return_value = _update_result(
            updated_fields=["frontmatter"]
        )
        fm = {"title": "T"}
        result = _dispatch(server, "update_document", {
            "doc_id": "d", "frontmatter": fm, "expected_revision": "sha256:aa",
        })
        kwargs = docs.update_document.call_args.kwargs
        assert kwargs["frontmatter"] == fm
        assert kwargs["expected_revision"] == "sha256:aa"
        assert kwargs["content"] is None
        assert result["revision"] == "sha256:new"
        assert result["updated_fields"] == ["frontmatter"]

    def test_schema_says_a_payload_is_required(self):
        """Advisory 5: the schema names the content-or-frontmatter rule."""
        desc = _schema("update_document")["properties"]["expected_revision"][
            "description"
        ]
        assert "content or frontmatter" in desc
        assert "doc_type" in desc


class TestCreateDocument:
    def test_collision_is_returned(self):
        server, docs = _server()
        docs.create_document.return_value = SimpleNamespace(
            success=False, doc_id="", name="n", doc_url="", source="filesystem",
            catalog_registered=False, message="exists",
            revision=None, already_exists=True,
        )
        result = _dispatch(server, "create_document", {
            "name": "n", "doc_type": "design", "content": "c", "phase_task": "p",
        })
        assert result["already_exists"] is True
        assert result["success"] is False
        assert result["revision"] is None

    def test_revision_of_a_new_document_is_returned(self):
        server, docs = _server()
        docs.create_document.return_value = SimpleNamespace(
            success=True, doc_id="d", name="n", doc_url="file://x",
            source="filesystem", catalog_registered=True, message="ok",
            revision="sha256:cc", already_exists=False,
        )
        result = _dispatch(server, "create_document", {
            "name": "n", "doc_type": "design", "content": "c", "phase_task": "p",
        })
        assert result["revision"] == "sha256:cc"
        assert result["already_exists"] is False
