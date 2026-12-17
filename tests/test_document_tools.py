"""Tests for DocumentTools."""

import pytest
from unittest.mock import MagicMock
from dataclasses import dataclass

from spirrow_prismind.integrations.document_store import (
    DocumentStoreError,
    StoredDoc,
)


@dataclass
class MockDocInfo:
    """Mock document info from Google Docs."""
    doc_id: str
    title: str
    url: str
    body_text: str = ""


@dataclass
class MockFileInfo:
    """Mock file info from Google Drive."""
    file_id: str
    name: str
    mime_type: str = "application/vnd.google-apps.document"
    parents: list = None
    web_view_link: str = ""
    created_time: str = ""
    modified_time: str = ""

    def __post_init__(self):
        if self.parents is None:
            self.parents = []


class TestGetDocument:
    """Tests for get_document method."""

    def test_get_document_no_query_or_id(self, document_tools):
        """Test get_document fails without query or doc_id."""
        result = document_tools.get_document()

        assert result.found is False
        assert "検索クエリまたはドキュメントID" in result.message

    def test_get_document_by_id(self, document_tools, mock_document_store):
        """Test get_document by direct ID."""
        mock_document_store.docs["doc123"] = StoredDoc(
            doc_id="doc123",
            title="Test Document",
            body="Document content here",
            url="https://docs.google.com/doc123",
            mime_type="application/vnd.google-apps.document",
        )

        result = document_tools.get_document(doc_id="doc123")

        assert result.found is True
        assert result.document is not None
        assert result.document.doc_id == "doc123"
        assert result.document.name == "Test Document"
        assert result.document.content == "Document content here"

    def test_get_document_by_query_single_result(
        self, document_tools, mock_rag_client, mock_document_store, project_tools
    ):
        """Test get_document by query with single result."""
        # Setup project
        project_tools.setup_project(
            project="doc_proj",
            name="Doc Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        # Add catalog entry
        mock_rag_client.add_catalog_entry(
            doc_id="found_doc",
            name="Found Document",
            doc_type="設計書",
            project="doc_proj",
            phase_task="P1-T01",
            metadata={"source": "Google Docs"},
        )

        # Setup the store
        mock_document_store.docs["found_doc"] = StoredDoc(
            doc_id="found_doc",
            title="Found Document",
            body="Content",
            url="https://docs.google.com/found_doc",
            mime_type="application/vnd.google-apps.document",
        )

        result = document_tools.get_document(query="Found Document")

        assert result.found is True
        assert result.document.doc_id == "found_doc"

    def test_get_document_by_query_multiple_results(
        self, document_tools, mock_rag_client, project_tools
    ):
        """Test get_document by query with multiple results."""
        # Setup project
        project_tools.setup_project(
            project="multi_proj",
            name="Multi Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        # Add multiple catalog entries
        for i in range(3):
            mock_rag_client.add_catalog_entry(
                doc_id=f"multi_doc_{i}",
                name=f"Design Document {i}",
                doc_type="設計書",
                project="multi_proj",
                phase_task=f"P1-T0{i}",
                metadata={"source": "Google Docs"},
            )

        result = document_tools.get_document(query="Design Document")

        assert result.found is False
        assert len(result.candidates) >= 2
        assert "候補" in result.message

    def test_get_document_not_found(self, document_tools, project_tools):
        """Test get_document when nothing found."""
        project_tools.setup_project(
            project="empty_proj",
            name="Empty Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        result = document_tools.get_document(query="Nonexistent")

        assert result.found is False
        assert "見つかりません" in result.message


class TestCreateDocument:
    """Tests for create_document method."""

    def test_create_document_no_project(self, document_tools):
        """Test create_document fails without active project."""
        result = document_tools.create_document(
            name="New Doc",
            doc_type="設計書",
            content="Content",
            phase_task="P1-T01",
        )

        assert result.success is False
        assert result.doc_type == "設計書"
        assert result.unknown_doc_type is False
        assert "プロジェクトが選択されていません" in result.message

    def test_create_document_unknown_doc_type(
        self, document_tools, project_tools
    ):
        """Test create_document fails with unknown doc_type."""
        # Setup project
        project_tools.setup_project(
            project="unknown_type_proj",
            name="Unknown Type Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        result = document_tools.create_document(
            name="議事録テスト",
            doc_type="議事録",  # Not registered
            content="会議の内容",
            phase_task="P1-T01",
        )

        assert result.success is False
        assert result.unknown_doc_type is True
        assert result.doc_type == "議事録"
        assert result.doc_id == ""
        assert "登録されていません" in result.message
        assert "register_document_type" in result.message

    def test_create_document_success(
        self, document_tools, mock_document_store, project_tools, setup_standard_global_types
    ):
        """Test successful document creation."""
        # Setup project
        project_tools.setup_project(
            project="create_proj",
            name="Create Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        result = document_tools.create_document(
            name="New Document",
            doc_type="設計書",
            content="# New Document\n\nContent here",
            phase_task="P1-T01",
            feature="Feature A",
            keywords=["keyword1", "keyword2"],
        )

        assert result.success is True
        assert result.name == "New Document"
        assert result.doc_type == "設計書"
        assert result.unknown_doc_type is False
        assert "作成しました" in result.message
        # The store was asked for the doc_type's folder, and it holds the body
        assert ("create_proj", "設計書") in mock_document_store.folders
        stored = mock_document_store.docs[result.doc_id]
        assert stored.title == "New Document"
        assert stored.body == "# New Document\n\nContent here"

    def test_create_document_with_nested_folder_path(
        self, document_tools, mock_document_store, mock_rag_client, project_tools
    ):
        """Test document creation with nested folder path like '設計/詳細設計'."""
        from spirrow_prismind.tools.project_tools import ProjectTools

        # Setup project with custom document type having nested folder
        result = project_tools.setup_project(
            project="nested_proj",
            name="Nested Folder Project",
            spreadsheet_id="sheet1",
            root_folder_id="root_folder",
            create_sheets=False,
            create_folders=False,
        )
        assert result.success is True, f"setup_project failed: {result.message}"

        # Add custom document type directly to fallback storage
        # The project should now exist in fallback storage
        nested_doc_type = {
            "type_id": "detailed_design",
            "name": "詳細設計書",
            "folder_name": "設計/詳細設計",
            "template_doc_id": "",
            "description": "詳細設計ドキュメント",
            "fields": [],
            "is_builtin": False,
        }

        # Get the project from fallback storage and update document_types
        if "nested_proj" in ProjectTools._fallback_projects:
            ProjectTools._fallback_projects["nested_proj"]["document_types"] = [nested_doc_type]
        else:
            # Fallback: add the project manually if setup didn't save to fallback
            ProjectTools._fallback_projects["nested_proj"] = {
                "project_id": "nested_proj",
                "name": "Nested Folder Project",
                "spreadsheet_id": "sheet1",
                "root_folder_id": "root_folder",
                "document_types": [nested_doc_type],
            }
            ProjectTools._fallback_current_project["test_user"] = "nested_proj"

        result = document_tools.create_document(
            name="Detailed Design Doc",
            doc_type="詳細設計書",
            content="詳細設計の内容",
            phase_task="P2-T01",
        )

        assert result.success is True
        assert result.doc_type == "詳細設計書"
        # The nested folder path reached the store verbatim
        assert ("nested_proj", "設計/詳細設計") in mock_document_store.folders


class TestUpdateDocument:
    """Tests for update_document method."""

    def test_update_document_content(
        self, document_tools, mock_document_store, mock_rag_client, project_tools
    ):
        """Test updating document content."""
        # Setup project and catalog entry
        project_tools.setup_project(
            project="update_proj",
            name="Update Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        mock_rag_client.add_catalog_entry(
            doc_id="update_doc",
            name="Update Doc",
            doc_type="設計書",
            project="update_proj",
            phase_task="P1-T01",
            metadata={},
        )

        result = document_tools.update_document(
            doc_id="update_doc",
            content="New content",
            append=False,
        )

        assert result.success is True
        assert "content" in result.updated_fields
        assert mock_document_store.writes == [("update_doc", "New content", False)]

    def test_update_document_append(
        self, document_tools, mock_document_store, mock_rag_client, project_tools
    ):
        """Test appending to document content."""
        project_tools.setup_project(
            project="append_proj",
            name="Append Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        mock_rag_client.add_catalog_entry(
            doc_id="append_doc",
            name="Append Doc",
            doc_type="設計書",
            project="append_proj",
            phase_task="P1-T01",
            metadata={},
        )

        result = document_tools.update_document(
            doc_id="append_doc",
            content="Appended content",
            append=True,
        )

        assert result.success is True
        assert mock_document_store.writes == [
            ("append_doc", "Appended content", True)
        ]


class TestGenerateKeywords:
    """Tests for _generate_keywords method."""

    def test_generate_keywords_from_name_and_content(self, document_tools):
        """Test keyword generation."""
        keywords = document_tools._generate_keywords(
            name="API Design Document",
            content="# Authentication\n\n## OAuth2 Flow\n\nImplementation details",
            feature="AuthFeature",
        )

        assert "API" in keywords
        assert "Design" in keywords
        assert "Document" in keywords
        assert "AuthFeature" in keywords
        assert "Authentication" in keywords
        assert "OAuth2" in keywords

    def test_generate_keywords_empty_content(self, document_tools):
        """Test keyword generation with empty content."""
        keywords = document_tools._generate_keywords(
            name="Simple Doc",
            content="",
            feature=None,
        )

        assert "Simple" in keywords
        assert "Doc" in keywords

    def test_generate_keywords_deduplication(self, document_tools):
        """Test keywords are deduplicated."""
        keywords = document_tools._generate_keywords(
            name="Test Test Test",
            content="# Test\n## Test",
            feature="Test",
        )

        # Should only have one "Test" despite appearing multiple times
        test_count = sum(1 for k in keywords if k.lower() == "test")
        assert test_count == 1


class TestDeleteDocument:
    """Tests for delete_document method."""

    def test_delete_document_not_found(self, document_tools, project_tools):
        """Test delete_document fails when document not found."""
        project_tools.setup_project(
            project="delete_proj",
            name="Delete Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        result = document_tools.delete_document(
            doc_id="nonexistent_doc",
            project="delete_proj",
        )

        assert result.success is False
        assert "見つかりません" in result.message

    def test_delete_document_wrong_project(
        self, document_tools, mock_rag_client, project_tools
    ):
        """Test delete_document fails when project doesn't match."""
        # Setup project
        project_tools.setup_project(
            project="project_a",
            name="Project A",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        # Add catalog entry for a different project
        mock_rag_client.add_catalog_entry(
            doc_id="doc_in_b",
            name="Doc in B",
            doc_type="設計書",
            project="project_b",
            phase_task="P1-T01",
            metadata={},
        )

        # Try to delete with wrong project
        result = document_tools.delete_document(
            doc_id="doc_in_b",
            project="project_a",  # Wrong project
        )

        assert result.success is False
        assert "見つかりません" in result.message

    def test_delete_document_success(
        self, document_tools, mock_rag_client, mock_sheets_client, project_tools
    ):
        """Test successful document deletion."""
        # Setup project
        project_tools.setup_project(
            project="delete_success_proj",
            name="Delete Success Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        # Add catalog entry
        mock_rag_client.add_catalog_entry(
            doc_id="delete_me",
            name="Delete Me",
            doc_type="設計書",
            project="delete_success_proj",
            phase_task="P1-T01",
            metadata={"source": "Google Docs"},
        )

        # Mock sheets operations
        mock_sheets_client.find_row_by_value.return_value = 5
        mock_sheets_client.delete_row.return_value = True

        result = document_tools.delete_document(
            doc_id="delete_me",
            project="delete_success_proj",
        )

        assert result.success is True
        assert result.catalog_deleted is True
        assert "削除しました" in result.message

    def test_delete_document_with_drive_file(
        self, document_tools, mock_rag_client, mock_document_store, project_tools
    ):
        """Test document deletion including Drive file."""
        # Setup project
        project_tools.setup_project(
            project="drive_delete_proj",
            name="Drive Delete Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        # Add catalog entry
        mock_rag_client.add_catalog_entry(
            doc_id="delete_with_drive",
            name="Delete With Drive",
            doc_type="設計書",
            project="drive_delete_proj",
            phase_task="P1-T01",
            metadata={},
        )

        result = document_tools.delete_document(
            doc_id="delete_with_drive",
            project="drive_delete_proj",
            delete_drive_file=True,
            soft_delete=False,
        )

        assert result.success is True
        assert result.drive_file_deleted is True
        assert mock_document_store.deleted == [("delete_with_drive", True)]


class TestListDocuments:
    """Tests for list_documents method."""

    def test_list_documents_no_project(self, document_tools):
        """Test list_documents fails without project."""
        result = document_tools.list_documents()

        assert result.success is False
        assert "プロジェクトが選択されていません" in result.message

    def test_list_documents_empty(self, document_tools, project_tools):
        """Test list_documents returns empty when no documents."""
        project_tools.setup_project(
            project="empty_list_proj",
            name="Empty List Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        result = document_tools.list_documents()

        assert result.success is True
        assert len(result.documents) == 0
        assert result.total_count == 0

    def test_list_documents_with_filter(
        self, document_tools, mock_rag_client, project_tools
    ):
        """Test list_documents with doc_type filter."""
        # Setup project
        project_tools.setup_project(
            project="filter_proj",
            name="Filter Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        # Add multiple catalog entries
        mock_rag_client.add_catalog_entry(
            doc_id="design_doc",
            name="Design Doc",
            doc_type="設計書",
            project="filter_proj",
            phase_task="P1-T01",
            metadata={"source": "Google Docs"},
        )
        mock_rag_client.add_catalog_entry(
            doc_id="procedure_doc",
            name="Procedure Doc",
            doc_type="実装手順書",
            project="filter_proj",
            phase_task="P2-T01",
            metadata={"source": "Google Docs"},
        )

        result = document_tools.list_documents(doc_type="設計書")

        assert result.success is True
        assert result.total_count == 1
        assert result.documents[0].doc_type == "設計書"

    def test_list_documents_pagination(
        self, document_tools, mock_rag_client, project_tools
    ):
        """Test list_documents pagination."""
        # Setup project
        project_tools.setup_project(
            project="pagination_proj",
            name="Pagination Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        # Add multiple catalog entries
        for i in range(5):
            mock_rag_client.add_catalog_entry(
                doc_id=f"doc_{i}",
                name=f"Document {i}",
                doc_type="設計書",
                project="pagination_proj",
                phase_task=f"P1-T0{i}",
                metadata={"source": "Google Docs"},
            )

        # Test limit
        result = document_tools.list_documents(limit=2, offset=0)
        assert result.success is True
        assert len(result.documents) == 2
        assert result.total_count == 5

        # Test offset
        result2 = document_tools.list_documents(limit=2, offset=2)
        assert result2.success is True
        assert len(result2.documents) == 2
        assert result2.offset == 2


class TestUpdateDocumentExtended:
    """Tests for update_document with extended fields."""

    def test_update_document_doc_type_change(
        self, document_tools, mock_rag_client, mock_document_store, project_tools, setup_standard_global_types
    ):
        """Test updating document with doc_type change moves file."""
        # Setup project
        project_tools.setup_project(
            project="update_type_proj",
            name="Update Type Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        # Add catalog entry
        mock_rag_client.add_catalog_entry(
            doc_id="change_type_doc",
            name="Change Type Doc",
            doc_type="設計書",
            project="update_type_proj",
            phase_task="P1-T01",
            metadata={"source": "Google Docs"},
        )

        result = document_tools.update_document(
            doc_id="change_type_doc",
            metadata={"doc_type": "実装手順書"},
        )

        assert result.success is True
        assert "doc_type" in result.updated_fields
        assert mock_document_store.moves == [
            ("change_type_doc", "update_type_proj", "実装手順書")
        ]

    def test_update_document_phase_task_change(
        self, document_tools, mock_rag_client, mock_sheets_client, project_tools
    ):
        """Test updating document with phase_task change."""
        # Setup project
        project_tools.setup_project(
            project="update_phase_proj",
            name="Update Phase Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        # Add catalog entry
        mock_rag_client.add_catalog_entry(
            doc_id="change_phase_doc",
            name="Change Phase Doc",
            doc_type="設計書",
            project="update_phase_proj",
            phase_task="P1-T01",
            metadata={"source": "Google Docs"},
        )

        # Mock Sheets operations
        mock_sheets_client.find_row_by_value.return_value = 3
        mock_sheets_client.get_sheet_values.return_value = [[
            "Change Phase Doc", "Google Docs", "change_phase_doc",
            "設計書", "update_phase_proj", "P1-T01", "", "", "", "", "", "", ""
        ]]
        mock_sheets_client.update_row.return_value = {}

        result = document_tools.update_document(
            doc_id="change_phase_doc",
            metadata={"phase_task": "P2-T01"},
        )

        assert result.success is True
        assert "phase_task" in result.updated_fields


class TestListDocumentTypes:
    """Tests for list_document_types method."""

    def test_list_document_types_returns_global(self, document_tools, tmp_path, monkeypatch):
        """Test that global types are returned."""
        from spirrow_prismind.tools.global_document_types import GlobalDocumentTypeStorage
        from spirrow_prismind.models.document import DocumentType

        # Reset singleton and use temp storage
        GlobalDocumentTypeStorage.reset_instance()
        storage = GlobalDocumentTypeStorage(tmp_path / ".prismind_global_doc_types.json")

        # Register test global types
        storage.register(DocumentType(
            type_id="design",
            name="Design Document",
            folder_name="Design",
            is_global=True,
        ))
        storage.register(DocumentType(
            type_id="procedure",
            name="Implementation Guide",
            folder_name="Procedures",
            is_global=True,
        ))

        result = document_tools.list_document_types()

        assert result.success is True
        assert len(result.document_types) >= 2

        type_ids = [dt.type_id for dt in result.document_types]
        assert "design" in type_ids
        assert "procedure" in type_ids

        # Cleanup
        GlobalDocumentTypeStorage.reset_instance()

    def test_list_document_types_without_project(self, document_tools, tmp_path):
        """Test list_document_types works without active project (returns global types)."""
        from spirrow_prismind.tools.global_document_types import GlobalDocumentTypeStorage

        # Reset singleton to start fresh (no global types)
        GlobalDocumentTypeStorage.reset_instance()
        storage = GlobalDocumentTypeStorage(tmp_path / ".prismind_global_doc_types.json")

        result = document_tools.list_document_types()

        assert result.success is True
        # Without project and without global types, should return empty
        assert len(result.document_types) == 0

        # Cleanup
        GlobalDocumentTypeStorage.reset_instance()

    def test_list_document_types_with_custom_types(
        self, document_tools, project_tools, mock_drive_client, mock_rag_client, tmp_path
    ):
        """Test list_document_types includes custom registered types."""
        from spirrow_prismind.tools.project_tools import ProjectTools
        from spirrow_prismind.tools.global_document_types import GlobalDocumentTypeStorage
        from spirrow_prismind.models.document import DocumentType

        # Reset singleton and use temp storage with some global types
        GlobalDocumentTypeStorage.reset_instance()
        storage = GlobalDocumentTypeStorage(tmp_path / ".prismind_global_doc_types.json")
        storage.register(DocumentType(
            type_id="design",
            name="Design Document",
            folder_name="Design",
            is_global=True,
        ))

        # Setup project
        project_tools.setup_project(
            project="custom_types_proj",
            name="Custom Types Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        # Add custom document type to project
        custom_doc_type = {
            "type_id": "meeting_notes",
            "name": "議事録",
            "folder_name": "議事録",
            "template_doc_id": "",
            "description": "会議の議事録",
            "fields": [],
            "is_global": False,
        }

        # Update the project config in RAG to include custom document type
        # This simulates what register_document_type does
        project_doc = mock_rag_client.get_project_config("custom_types_proj")
        if project_doc:
            updated_metadata = dict(project_doc.metadata)
            updated_metadata["document_types"] = [custom_doc_type]
            mock_rag_client.update_document(
                f"project:custom_types_proj",
                content=project_doc.content,
                metadata=updated_metadata,
            )

        result = document_tools.list_document_types()

        assert result.success is True
        assert len(result.document_types) >= 2  # 1 global + 1 custom

        type_ids = [dt.type_id for dt in result.document_types]
        assert "design" in type_ids  # Global type
        assert "meeting_notes" in type_ids  # Project type

        # Cleanup
        GlobalDocumentTypeStorage.reset_instance()


class TestDeleteDocumentRefusal:
    """A store that refuses must not leave the document de-indexed.

    Found on sg-ai-server-01. The filesystem store refuses to delete a
    document that exists only in the canonical clone, because that is a Git
    operation belonging in a pull request. The refusal happened after the
    RAG entry had already been removed, and was swallowed as a warning — so
    the caller got success: true, the file was still there, and the catalog
    entry was gone. Findable no more, deleted not at all.
    """

    def _setup(self, project_tools, mock_rag_client, project, doc_id):
        project_tools.setup_project(
            project=project,
            name=project,
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )
        mock_rag_client.add_catalog_entry(
            doc_id=doc_id,
            name=doc_id,
            doc_type="設計書",
            project=project,
            phase_task="P1-T01",
            metadata={},
        )

    def _catalog_has(self, mock_rag_client, project, doc_id):
        storage = mock_rag_client._storage[mock_rag_client.collection_name]
        return f"catalog:{project}:{doc_id}" in storage

    def test_a_refused_delete_reports_failure(
        self, document_tools, mock_rag_client, mock_document_store, project_tools
    ):
        self._setup(project_tools, mock_rag_client, "ref_proj", "canon_doc")

        def refuse(doc_id, *, permanent=False):
            raise DocumentStoreError(
                "'canon_doc' is canonical; deleting it has to go through a "
                "pull request, not this store."
            )

        mock_document_store.delete = refuse

        result = document_tools.delete_document(
            doc_id="canon_doc",
            project="ref_proj",
            delete_drive_file=True,
            soft_delete=False,
        )

        assert result.success is False
        assert "pull request" in result.message

    def test_a_refused_delete_leaves_the_catalog_entry_alone(
        self, document_tools, mock_rag_client, mock_document_store, project_tools
    ):
        """The important half: no silent de-indexing."""
        self._setup(project_tools, mock_rag_client, "ref2_proj", "canon2_doc")
        assert self._catalog_has(mock_rag_client, "ref2_proj", "canon2_doc")

        def refuse(doc_id, *, permanent=False):
            raise DocumentStoreError("canonical; use a pull request")

        mock_document_store.delete = refuse

        document_tools.delete_document(
            doc_id="canon2_doc",
            project="ref2_proj",
            delete_drive_file=True,
            soft_delete=False,
        )

        assert self._catalog_has(mock_rag_client, "ref2_proj", "canon2_doc"), (
            "the document still exists, so it must still be findable"
        )

    def test_a_successful_delete_still_clears_the_catalog(
        self, document_tools, mock_rag_client, mock_document_store, project_tools
    ):
        self._setup(project_tools, mock_rag_client, "ok_proj", "ok_doc")

        result = document_tools.delete_document(
            doc_id="ok_doc",
            project="ok_proj",
            delete_drive_file=True,
            soft_delete=False,
        )

        assert result.success is True
        assert result.drive_file_deleted is True
        assert mock_document_store.deleted == [("ok_doc", True)]
        assert not self._catalog_has(mock_rag_client, "ok_proj", "ok_doc")

    def test_delete_without_touching_the_store_still_de_indexes(
        self, document_tools, mock_rag_client, mock_document_store, project_tools
    ):
        """delete_drive_file=False is a de-index on purpose; keep it working."""
        self._setup(project_tools, mock_rag_client, "idx_proj", "idx_doc")

        result = document_tools.delete_document(
            doc_id="idx_doc",
            project="idx_proj",
            delete_drive_file=False,
        )

        assert result.success is True
        assert mock_document_store.deleted == []
        assert not self._catalog_has(mock_rag_client, "idx_proj", "idx_doc")


class TestConditionalUpdateDocument:
    """R3 at the tool surface: revision in, conflict / revision out."""

    def _doc(self, mock_document_store, revision="sha256:aa"):
        from spirrow_prismind.integrations.document_store import StoredDoc

        mock_document_store.docs["cw"] = StoredDoc(
            doc_id="cw", title="CW", body="old", url="mock://cw",
            mime_type="text/markdown", revision=revision,
        )

    def test_get_document_returns_revision(self, document_tools, mock_document_store):
        self._doc(mock_document_store)
        result = document_tools.get_document(doc_id="cw")
        assert result.document.revision == "sha256:aa"

    def test_matching_revision_writes(self, document_tools, mock_document_store):
        self._doc(mock_document_store)
        result = document_tools.update_document(
            doc_id="cw", content="new", expected_revision="sha256:aa"
        )
        assert result.success is True
        assert result.conflict is False
        # The store's post-write revision, not the expected one echoed back.
        assert result.revision == mock_document_store.docs["cw"].revision
        assert result.revision != "sha256:aa"
        assert mock_document_store.write_kwargs == [
            {"expected_revision": "sha256:aa", "frontmatter": None}
        ]

    def test_mismatch_reports_conflict(self, document_tools, mock_document_store):
        self._doc(mock_document_store, revision="sha256:bb")
        result = document_tools.update_document(
            doc_id="cw", content="new", expected_revision="sha256:aa"
        )
        assert result.success is False
        assert result.conflict is True
        assert result.current_revision == "sha256:bb"
        assert mock_document_store.docs["cw"].body == "old"

    def test_expected_revision_with_move_is_refused(
        self, document_tools, mock_document_store
    ):
        self._doc(mock_document_store)
        result = document_tools.update_document(
            doc_id="cw", content="new", expected_revision="sha256:aa",
            metadata={"doc_type": "設計書"},
        )
        assert result.success is False
        assert mock_document_store.writes == []
        assert mock_document_store.moves == []

    def test_frontmatter_only_update(self, document_tools, mock_document_store):
        self._doc(mock_document_store)
        result = document_tools.update_document(
            doc_id="cw", frontmatter={"title": "x"}
        )
        assert result.success is True
        assert result.updated_fields == ["frontmatter"]
        assert mock_document_store.docs["cw"].frontmatter == {"title": "x"}
        assert mock_document_store.docs["cw"].body == "old"

    # PR #60 gate round 4, finding 2: a conditional frontmatter-only write.

    def test_matching_revision_replaces_frontmatter(
        self, document_tools, mock_document_store
    ):
        self._doc(mock_document_store)
        mock_document_store.docs["cw"].frontmatter = {"title": "old"}
        result = document_tools.update_document(
            doc_id="cw", frontmatter={"title": "x"}, expected_revision="sha256:aa"
        )
        assert result.success is True
        assert result.updated_fields == ["frontmatter"]
        assert result.revision == mock_document_store.docs["cw"].revision
        assert result.revision != "sha256:aa"
        assert mock_document_store.docs["cw"].frontmatter == {"title": "x"}
        assert mock_document_store.docs["cw"].body == "old"
        assert mock_document_store.writes == [("cw", None, False)]
        assert mock_document_store.write_kwargs == [
            {"expected_revision": "sha256:aa", "frontmatter": {"title": "x"}}
        ]

    def test_stale_revision_keeps_frontmatter(
        self, document_tools, mock_document_store
    ):
        self._doc(mock_document_store, revision="sha256:bb")
        mock_document_store.docs["cw"].frontmatter = {"title": "theirs"}
        result = document_tools.update_document(
            doc_id="cw", frontmatter={"title": "x"}, expected_revision="sha256:aa"
        )
        assert result.success is False
        assert result.conflict is True
        assert result.current_revision == "sha256:bb"
        assert result.revision is None
        assert result.updated_fields == []
        assert mock_document_store.docs["cw"].frontmatter == {"title": "theirs"}
        assert mock_document_store.docs["cw"].body == "old"
        assert mock_document_store.docs["cw"].revision == "sha256:bb"

    # PR #60 gate round 4, finding 3: a conditional request needs a payload.

    def test_conditional_metadata_only_is_refused(
        self, document_tools, mock_document_store, monkeypatch
    ):
        self._doc(mock_document_store)
        rag = MagicMock()
        monkeypatch.setattr(document_tools, "rag", rag)
        result = document_tools.update_document(
            doc_id="cw", metadata={"feature": "f"}, expected_revision="sha256:aa"
        )
        assert result.success is False
        assert result.conflict is False
        assert "content" in result.message and "frontmatter" in result.message
        assert mock_document_store.writes == []
        assert rag.method_calls == []
        assert mock_document_store.docs["cw"].revision == "sha256:aa"

    def test_conditional_empty_frontmatter_is_a_payload(
        self, document_tools, mock_document_store
    ):
        self._doc(mock_document_store)
        mock_document_store.docs["cw"].frontmatter = {"title": "old"}
        result = document_tools.update_document(
            doc_id="cw", frontmatter={}, expected_revision="sha256:aa"
        )
        assert result.success is True
        assert result.updated_fields == ["frontmatter"]
        assert mock_document_store.write_kwargs == [
            {"expected_revision": "sha256:aa", "frontmatter": {}}
        ]
        assert mock_document_store.docs["cw"].frontmatter == {}

    def test_failure_after_write_without_revision_omits_it(
        self, document_tools, mock_document_store, monkeypatch
    ):
        """PR #60 gate round 5, advisory 1: a revisionless store's write
        followed by a catalog failure says the write was applied without
        printing ``revision: None``."""
        self._doc(mock_document_store, revision=None)
        rag = MagicMock()
        rag.search_by_metadata.side_effect = RuntimeError("catalog down")
        monkeypatch.setattr(document_tools, "rag", rag)
        result = document_tools.update_document(
            doc_id="cw", content="new", metadata={"feature": "f"}
        )
        assert result.success is False
        assert result.revision is None
        assert result.updated_fields == ["content"]
        assert "反映済み" in result.message
        assert "None" not in result.message
        assert "revision" not in result.message
        assert mock_document_store.docs["cw"].body == "new"

    def test_unsupported_store_reports_failure(self, document_tools, monkeypatch):
        from spirrow_prismind.integrations.document_store import (
            ConditionalWriteUnsupported,
        )

        def refuse(*args, **kwargs):
            raise ConditionalWriteUnsupported("cw", "expected_revision")

        monkeypatch.setattr(document_tools.store, "write", refuse)
        result = document_tools.update_document(
            doc_id="cw", content="new", expected_revision="sha256:aa"
        )
        assert result.success is False
        assert result.conflict is False


class TestCreateDocumentAlreadyExists:
    def test_taken_name_reports_already_exists(
        self, document_tools, mock_document_store, project_tools,
        setup_standard_global_types,
    ):
        project_tools.setup_project(
            project="ae_proj",
            name="AE",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )
        mock_document_store.taken_names.add("Taken")
        result = document_tools.create_document(
            name="Taken", doc_type="設計書", content="c", phase_task="P1-T01",
            project="ae_proj",
        )
        assert result.success is False
        assert result.already_exists is True
