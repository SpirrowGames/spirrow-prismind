"""get_knowledge, the category check on delete_knowledge, and the voxel category.

Chatroom spirrow-magickit T-knowledge-category-voxel-mesh-inspection
(msg-2417): Magickit will expose knowledge add / search / delete to the
claude.ai connector. Its delete reads the entry first (get_knowledge), keeps
a copy, and only then deletes with a category check, so an id alone cannot
reach a catalog row or a machine-written record.
"""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from spirrow_prismind.call_auth import CallAuth
from spirrow_prismind.integrations.rag_client import RAGDocument, RAGLookupResult
from spirrow_prismind.models import DeleteKnowledgeResult
from spirrow_prismind.server import TOOLS, PrismindServer
from spirrow_prismind.tools.knowledge_tools import knowledge_eligibility

VOXEL = "voxel-mesh-inspection"


def _setup(project_tools, project="spirrow-voxelworld"):
    project_tools.setup_project(
        project=project,
        name=project,
        spreadsheet_id="sheet1",
        root_folder_id="folder1",
        create_sheets=False,
        create_folders=False,
    )


class TestVoxelCategory:
    def test_add_with_voxel_category_is_accepted(self, knowledge_tools, project_tools):
        _setup(project_tools)
        result = knowledge_tools.add_knowledge(
            content="rule 3: fold below 2 degrees on bg_floor is harmless",
            category=VOXEL,
            project="spirrow-voxelworld",
            tags=["fold"],
            source="ledger:rule-3",
        )
        assert result.success is True

    def test_voxel_category_is_listed(self, knowledge_tools):
        assert VOXEL in knowledge_tools.get_categories()


class TestGetKnowledge:
    def test_found_returns_the_stored_fields(self, knowledge_tools, project_tools):
        _setup(project_tools)
        added = knowledge_tools.add_knowledge(
            content="rule 3 body",
            category=VOXEL,
            project="spirrow-voxelworld",
            tags=["fold", "reg0"],
            source="ledger:rule-3",
        )

        result = knowledge_tools.get_knowledge(added.knowledge_id)

        assert result.success is True
        assert result.found is True
        entry = result.knowledge
        assert entry.knowledge_id == added.knowledge_id
        assert entry.content == "rule 3 body"
        assert entry.category == VOXEL
        assert entry.project == "spirrow-voxelworld"
        assert entry.tags == ["fold", "reg0"]
        assert entry.source == "ledger:rule-3"
        assert result.doc_type == "knowledge"

    def test_missing_id_is_found_false_not_a_failure(self, knowledge_tools):
        result = knowledge_tools.get_knowledge("knowledge:nope")
        assert result.success is True
        assert result.found is False
        assert result.knowledge is None

    def test_unreadable_store_is_a_failure(self, knowledge_tools, mock_rag_client):
        with patch.object(
            mock_rag_client,
            "lookup_document",
            return_value=RAGLookupResult(success=False, message="boom"),
        ):
            result = knowledge_tools.get_knowledge("knowledge:any")
        assert result.success is False
        assert result.found is False
        assert "boom" in result.message

    def test_rag_unavailable_is_a_failure(self, knowledge_tools, mock_rag_client):
        mock_rag_client._available = False
        result = knowledge_tools.get_knowledge("knowledge:any")
        assert result.success is False

    @pytest.mark.parametrize("doc_type", ["project_config", "catalog", "other"])
    def test_other_record_types_are_not_found(
        self, knowledge_tools, mock_rag_client, doc_type
    ):
        row = RAGDocument(
            doc_id="project:secret", content="config body",
            metadata={"type": doc_type, "category": "x"},
        )
        with patch.object(
            mock_rag_client, "lookup_document",
            return_value=RAGLookupResult(success=True, document=row),
        ):
            result = knowledge_tools.get_knowledge("project:secret")
        assert result.success is True
        assert result.found is False
        assert result.knowledge is None
        assert "config body" not in result.message

    @pytest.mark.parametrize("meta", [{}, {"type": ""}, {"category": "x"}])
    def test_untyped_row_under_another_id_is_not_found(
        self, knowledge_tools, mock_rag_client, meta
    ):
        row = RAGDocument(doc_id="project:secret", content="config body", metadata=meta)
        with patch.object(
            mock_rag_client, "lookup_document",
            return_value=RAGLookupResult(success=True, document=row),
        ):
            result = knowledge_tools.get_knowledge("project:secret")
        assert result.found is False
        assert result.knowledge is None
        assert "config body" not in result.message

    @pytest.mark.parametrize("bad_type", [[], {}, 3, ["knowledge"]])
    def test_malformed_type_is_a_failure_without_content(
        self, knowledge_tools, mock_rag_client, bad_type
    ):
        row = RAGDocument(
            doc_id="knowledge:abc", content="secret body", metadata={"type": bad_type}
        )
        with patch.object(
            mock_rag_client, "lookup_document",
            return_value=RAGLookupResult(success=True, document=row),
        ):
            result = knowledge_tools.get_knowledge("knowledge:abc")
        assert result.success is False
        assert result.found is False
        assert result.knowledge is None
        assert "secret body" not in result.message

    @pytest.mark.parametrize("meta", [{"type": "knowledge"}, {"type": ""}, {}])
    def test_knowledge_and_legacy_untyped_rows_are_found(
        self, knowledge_tools, mock_rag_client, meta
    ):
        row = RAGDocument(doc_id="knowledge:old", content="old body", metadata=meta)
        with patch.object(
            mock_rag_client, "lookup_document",
            return_value=RAGLookupResult(success=True, document=row),
        ):
            result = knowledge_tools.get_knowledge("knowledge:old")
        assert result.found is True
        assert result.knowledge.content == "old body"


class TestEligibility:
    @pytest.mark.parametrize("doc_id, meta, expected", [
        ("knowledge:a", {"type": "knowledge"}, "eligible"),
        ("other:a", {"type": "knowledge"}, "eligible"),
        ("knowledge:a", None, "eligible"),
        ("knowledge:a", {}, "eligible"),
        ("knowledge:a", {"type": ""}, "eligible"),
        ("knowledge:a", {"type": None}, "eligible"),
        ("project:a", None, "not_knowledge"),
        ("project:a", {}, "not_knowledge"),
        ("project:a", {"type": ""}, "not_knowledge"),
        ("knowledge:a", {"type": "catalog"}, "not_knowledge"),
        ("knowledge:a", {"type": "project_config"}, "not_knowledge"),
        ("knowledge:a", {"type": []}, "malformed"),
        ("knowledge:a", {"type": {}}, "malformed"),
        ("knowledge:a", {"type": 1}, "malformed"),
        ("knowledge:a", ["not a mapping"], "malformed"),
    ])
    def test_rule(self, doc_id, meta, expected):
        assert knowledge_eligibility(doc_id, meta) == expected


class TestDeleteKnowledgeResultFields:
    def test_positional_fields_keep_their_order(self):
        r = DeleteKnowledgeResult(True, "k", "p", True, True, "done")
        assert (r.success, r.knowledge_id, r.project) == (True, "k", "p")
        assert (r.rag_deleted, r.cache_cleared, r.message) == (True, True, "done")
        assert r.category == ""


class TestDeleteCategoryCheck:
    def _add(self, knowledge_tools, project_tools, category):
        _setup(project_tools)
        added = knowledge_tools.add_knowledge(
            content=f"entry in {category}",
            category=category,
            project="spirrow-voxelworld",
        )
        assert added.success is True
        return added.knowledge_id

    def test_mismatch_refuses_and_keeps_the_entry(
        self, knowledge_tools, project_tools, mock_rag_client
    ):
        kid = self._add(knowledge_tools, project_tools, "decision")

        result = knowledge_tools.delete_knowledge(
            kid, project="spirrow-voxelworld", category=VOXEL
        )

        assert result.success is False
        assert result.rag_deleted is False
        assert result.category == "decision"
        assert "カテゴリが一致しません" in result.message
        assert mock_rag_client.get_document(kid) is not None

    def test_match_deletes_and_reports_the_category(
        self, knowledge_tools, project_tools, mock_rag_client
    ):
        kid = self._add(knowledge_tools, project_tools, VOXEL)

        result = knowledge_tools.delete_knowledge(
            kid, project="spirrow-voxelworld", category=VOXEL
        )

        assert result.success is True
        assert result.rag_deleted is True
        assert result.category == VOXEL
        assert mock_rag_client.get_document(kid) is None

    def test_entry_without_category_does_not_pass_the_check(
        self, knowledge_tools, mock_rag_client
    ):
        # A row written straight to the RAG server can lack the key entirely.
        # Eligible (typed knowledge, and a knowledge id), so the category
        # check itself is what refuses it.
        for kid, meta in (
            ("doc_1", {"type": "knowledge", "tags": "a,b"}),
            ("knowledge:doc_2", {"tags": "a,b"}),
        ):
            mock_rag_client.add_document(kid, "raw row", meta)

            result = knowledge_tools.delete_knowledge(kid, category=VOXEL)

            assert result.success is False
            assert result.rag_deleted is False
            assert "カテゴリが一致しません" in result.message
            assert mock_rag_client.get_document(kid) is not None

    @pytest.mark.parametrize("meta", [["not a mapping"], "text", 3])
    def test_malformed_metadata_is_refused_without_an_exception(
        self, knowledge_tools, mock_rag_client, meta
    ):
        mock_rag_client.add_document("knowledge:bad", "row", {})
        mock_rag_client.get_document("knowledge:bad").metadata = meta

        result = knowledge_tools.delete_knowledge("knowledge:bad", category=VOXEL)

        assert result.success is False
        assert result.rag_deleted is False
        assert mock_rag_client.get_document("knowledge:bad") is not None

    @pytest.mark.parametrize("meta", [["not a mapping"], "text", 3])
    @pytest.mark.parametrize("kwargs", [{"project": "project-a"}, {}])
    def test_project_only_delete_refuses_malformed_metadata(
        self, knowledge_tools, mock_rag_client, meta, kwargs
    ):
        mock_rag_client.add_document("knowledge:bad", "row", {})
        mock_rag_client.get_document("knowledge:bad").metadata = meta

        result = knowledge_tools.delete_knowledge("knowledge:bad", **kwargs)

        assert result.success is False
        assert result.rag_deleted is False
        assert mock_rag_client.get_document("knowledge:bad") is not None

    def test_project_only_delete_keeps_absent_metadata_handling(
        self, knowledge_tools, mock_rag_client
    ):
        mock_rag_client.add_document("knowledge:none", "row", {})
        mock_rag_client.get_document("knowledge:none").metadata = None

        result = knowledge_tools.delete_knowledge("knowledge:none", project="project-a")

        assert result.success is True
        assert mock_rag_client.get_document("knowledge:none") is None

    @pytest.mark.parametrize("doc_type", ["catalog", "project_config"])
    def test_non_knowledge_row_with_matching_category_and_project_is_kept(
        self, knowledge_tools, mock_rag_client, doc_type
    ):
        mock_rag_client.add_document(
            "catalog:p:doc", "row",
            {"type": doc_type, "category": "decision", "project": "p"},
        )
        result = knowledge_tools.delete_knowledge(
            "catalog:p:doc", project="p", category="decision"
        )
        assert result.success is False
        assert result.rag_deleted is False
        assert mock_rag_client.get_document("catalog:p:doc") is not None

    def test_untyped_row_outside_knowledge_ids_is_kept(
        self, knowledge_tools, mock_rag_client
    ):
        mock_rag_client.add_document("doc_2", "raw", {"category": VOXEL})
        result = knowledge_tools.delete_knowledge("doc_2", category=VOXEL)
        assert result.success is False
        assert mock_rag_client.get_document("doc_2") is not None

    def test_empty_category_is_refused_even_for_an_uncategorised_entry(
        self, knowledge_tools, mock_rag_client
    ):
        mock_rag_client.add_document("knowledge:legacy", "raw", {"tags": ""})
        result = knowledge_tools.delete_knowledge("knowledge:legacy", category="")
        assert result.success is False
        assert result.rag_deleted is False
        assert mock_rag_client.get_document("knowledge:legacy") is not None

    def test_without_category_behaves_as_before(
        self, knowledge_tools, project_tools, mock_rag_client
    ):
        kid = self._add(knowledge_tools, project_tools, "decision")

        result = knowledge_tools.delete_knowledge(kid, project="spirrow-voxelworld")

        assert result.success is True
        assert mock_rag_client.get_document(kid) is None


def _server_with_mock_knowledge() -> tuple[PrismindServer, MagicMock]:
    server = PrismindServer()
    server._initialized = True
    server._project_tools = MagicMock()
    knowledge = MagicMock()
    server._knowledge_tools = knowledge
    return server, knowledge


def _schema(name: str) -> dict:
    for tool in TOOLS:
        if tool.name == name:
            return tool.inputSchema
    raise AssertionError(f"{name} is not declared")


class TestDispatch:
    def test_get_knowledge_is_declared(self):
        assert _schema("get_knowledge")["required"] == ["knowledge_id"]

    def test_delete_knowledge_advertises_category(self):
        # restored with main's schema (T-prismind-delete-knowledge-restoration)
        prop = _schema("delete_knowledge")["properties"]["category"]
        assert prop["type"] == "string"

    def test_get_knowledge_response_shape(self, knowledge_tools, project_tools):
        _setup(project_tools)
        added = knowledge_tools.add_knowledge(
            content="body", category=VOXEL, project="spirrow-voxelworld",
            tags=["fold"], source="ledger:rule-3",
        )
        server, _ = _server_with_mock_knowledge()
        server._knowledge_tools = knowledge_tools

        out = asyncio.run(server._dispatch_tool(
            "get_knowledge", {"knowledge_id": added.knowledge_id}
        ))

        assert out["success"] is True
        assert out["found"] is True
        assert out["knowledge"]["category"] == VOXEL
        assert out["knowledge"]["project"] == "spirrow-voxelworld"
        assert out["knowledge"]["tags"] == ["fold"]
        assert out["knowledge"]["source"] == "ledger:rule-3"
        assert out["knowledge"]["type"] == "knowledge"

    def test_get_knowledge_not_found_shape(self, knowledge_tools):
        server, _ = _server_with_mock_knowledge()
        server._knowledge_tools = knowledge_tools

        out = asyncio.run(server._dispatch_tool(
            "get_knowledge", {"knowledge_id": "knowledge:nope"}
        ))

        assert out == {
            "success": True,
            "found": False,
            "knowledge": None,
            "message": "知見が見つかりません: knowledge:nope",
        }


@pytest.mark.parametrize(
    "auth", [CallAuth.stdio("Alice"), CallAuth.uds("Alice")],
    ids=["stdio", "principal-socket"],
)
class TestDeleteDispatchRegression:
    """delete_knowledge's dispatch read an undefined ``user`` (since dadae15,
    2026-02-04), so every MCP call answered ``name 'user' is not defined``
    and nothing was ever deleted. Restored by
    T-prismind-delete-knowledge-restoration; these calls carry a principal.
    The category and project given to the tool must reach the store's
    checks: a mismatch keeps the row, a match deletes it."""

    def test_delete_runs_through_dispatch(
        self, auth, knowledge_tools, project_tools, mock_rag_client
    ):
        _setup(project_tools)
        added = knowledge_tools.add_knowledge(
            content="to be deleted", category=VOXEL, project="spirrow-voxelworld"
        )
        server, _ = _server_with_mock_knowledge()
        server._knowledge_tools = knowledge_tools

        out = asyncio.run(server._dispatch_tool(
            "delete_knowledge",
            {"knowledge_id": added.knowledge_id, "category": VOXEL},
            auth,
        ))

        assert "error" not in out
        assert out["success"] is True
        assert out["rag_deleted"] is True
        assert out["category"] == VOXEL
        assert mock_rag_client.get_document(added.knowledge_id) is None

    def test_category_mismatch_keeps_the_row(
        self, auth, knowledge_tools, project_tools, mock_rag_client
    ):
        _setup(project_tools)
        added = knowledge_tools.add_knowledge(
            content="kept", category=VOXEL, project="spirrow-voxelworld"
        )
        server, _ = _server_with_mock_knowledge()
        server._knowledge_tools = knowledge_tools

        out = asyncio.run(server._dispatch_tool(
            "delete_knowledge",
            {"knowledge_id": added.knowledge_id, "category": "その他"},
            auth,
        ))

        assert out["success"] is False
        assert out["rag_deleted"] is False
        assert mock_rag_client.get_document(added.knowledge_id) is not None

    def test_project_mismatch_keeps_the_row(
        self, auth, knowledge_tools, project_tools, mock_rag_client
    ):
        """The project given to the tool must reach the store's check too:
        dropping the dispatcher's ``project=`` forwarding would delete here."""
        _setup(project_tools)
        added = knowledge_tools.add_knowledge(
            content="kept", category=VOXEL, project="spirrow-voxelworld"
        )
        server, _ = _server_with_mock_knowledge()
        server._knowledge_tools = knowledge_tools

        out = asyncio.run(server._dispatch_tool(
            "delete_knowledge",
            {"knowledge_id": added.knowledge_id, "project": "another-project"},
            auth,
        ))

        assert out["success"] is False
        assert out["rag_deleted"] is False
        assert mock_rag_client.get_document(added.knowledge_id) is not None
