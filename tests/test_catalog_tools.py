"""Tests for CatalogTools."""

import pytest
from datetime import datetime


class TestSearchCatalog:
    """Tests for search_catalog method."""

    def test_search_catalog_empty(self, catalog_tools, project_tools):
        """Test search on empty catalog."""
        project_tools.setup_project(
            project="empty_cat",
            name="Empty Catalog",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        result = catalog_tools.search_catalog(query="anything")

        assert result.success is True
        assert result.total_count == 0
        assert len(result.documents) == 0

    def test_search_catalog_by_query(self, catalog_tools, mock_rag_client, project_tools):
        """Test search catalog by query."""
        project_tools.setup_project(
            project="search_proj",
            name="Search Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        # Add catalog entries
        mock_rag_client.add_catalog_entry(
            doc_id="design1",
            name="API Design Document",
            doc_type="設計書",
            project="search_proj",
            phase_task="P1-T01",
            metadata={"feature": "API", "status": "active"},
        )
        mock_rag_client.add_catalog_entry(
            doc_id="impl1",
            name="Implementation Guide",
            doc_type="実装手順書",
            project="search_proj",
            phase_task="P1-T02",
            metadata={"feature": "API", "status": "active"},
        )

        result = catalog_tools.search_catalog(query="API")

        assert result.success is True
        assert result.total_count >= 1

    def test_search_catalog_by_doc_type(self, catalog_tools, mock_rag_client, project_tools):
        """Test search catalog filtered by doc_type."""
        project_tools.setup_project(
            project="type_proj",
            name="Type Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        mock_rag_client.add_catalog_entry(
            doc_id="design2",
            name="Design Doc",
            doc_type="設計書",
            project="type_proj",
            phase_task="P1-T01",
            metadata={"status": "active"},
        )
        mock_rag_client.add_catalog_entry(
            doc_id="impl2",
            name="Impl Doc",
            doc_type="実装手順書",
            project="type_proj",
            phase_task="P1-T01",
            metadata={"status": "active"},
        )

        result = catalog_tools.search_catalog(doc_type="設計書")

        assert result.success is True
        for doc in result.documents:
            assert doc.doc_type == "設計書"

    def test_search_catalog_by_phase_task(self, catalog_tools, mock_rag_client, project_tools):
        """Test search catalog filtered by phase_task."""
        project_tools.setup_project(
            project="phase_proj",
            name="Phase Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        mock_rag_client.add_catalog_entry(
            doc_id="p1t1",
            name="Phase 1 Task 1",
            doc_type="設計書",
            project="phase_proj",
            phase_task="P1-T01",
            metadata={"status": "active"},
        )
        mock_rag_client.add_catalog_entry(
            doc_id="p2t1",
            name="Phase 2 Task 1",
            doc_type="設計書",
            project="phase_proj",
            phase_task="P2-T01",
            metadata={"status": "active"},
        )

        result = catalog_tools.search_catalog(phase_task="P1-T01")

        assert result.success is True
        for doc in result.documents:
            assert doc.phase_task == "P1-T01"

    def test_search_catalog_filter_by_status(self, catalog_tools, mock_rag_client, project_tools):
        """Test search catalog respects status filter."""
        project_tools.setup_project(
            project="status_proj",
            name="Status Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        mock_rag_client.add_catalog_entry(
            doc_id="active_doc",
            name="Active Document",
            doc_type="設計書",
            project="status_proj",
            phase_task="P1-T01",
            metadata={"status": "active"},
        )
        mock_rag_client.add_catalog_entry(
            doc_id="archived_doc",
            name="Archived Document",
            doc_type="設計書",
            project="status_proj",
            phase_task="P1-T02",
            metadata={"status": "archived"},
        )

        # Search only active
        result = catalog_tools.search_catalog(status="active")

        assert result.success is True
        for doc in result.documents:
            # All should be from status_proj and active
            if doc.project == "status_proj":
                assert doc.doc_id == "active_doc"


class TestSyncCatalog:
    """Tests for sync_catalog method."""

    def test_sync_catalog_no_project(self, catalog_tools):
        """Test sync fails without project."""
        result = catalog_tools.sync_catalog()

        assert result.success is False
        assert "プロジェクトが選択されていません" in result.message

    def test_sync_catalog_project_not_found(self, catalog_tools):
        """Test sync fails for non-existent project."""
        result = catalog_tools.sync_catalog(project="nonexistent")

        assert result.success is False
        assert "設定が見つかりません" in result.message

    def test_sync_catalog_empty_sheet(self, catalog_tools, mock_sheets_client, project_tools):
        """Test sync with empty sheet."""
        project_tools.setup_project(
            project="sync_empty",
            name="Sync Empty",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        mock_sheets_client.read_range.return_value = {"values": []}

        result = catalog_tools.sync_catalog(project="sync_empty")

        assert result.success is True
        assert result.synced_count == 0

    def test_sync_catalog_with_data(self, catalog_tools, mock_sheets_client, mock_rag_client, project_tools):
        """Test sync with actual data."""
        project_tools.setup_project(
            project="sync_data",
            name="Sync Data",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        # Mock sheet data
        mock_sheets_client.read_range.return_value = {
            "values": [
                ["ドキュメント名", "保存先", "ID", "種別", "プロジェクト", "フェーズタスク"],  # Header
                ["Doc 1", "Google Docs", "doc1", "設計書", "sync_data", "P1-T01"],
                ["Doc 2", "Google Docs", "doc2", "実装手順書", "sync_data", "P1-T02"],
            ]
        }

        result = catalog_tools.sync_catalog(project="sync_data")

        assert result.success is True
        assert result.synced_count == 2


class TestGetDocumentByPhaseTask:
    """Tests for get_document_by_phase_task method."""

    def test_get_document_by_phase_task(self, catalog_tools, mock_rag_client, project_tools):
        """Test getting documents by phase_task."""
        project_tools.setup_project(
            project="pt_proj",
            name="PT Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        mock_rag_client.add_catalog_entry(
            doc_id="pt_doc1",
            name="PT Doc 1",
            doc_type="設計書",
            project="pt_proj",
            phase_task="P3-T05",
            metadata={"status": "active"},
        )

        documents = catalog_tools.get_document_by_phase_task("P3-T05")

        assert len(documents) >= 1
        assert all(d.phase_task == "P3-T05" for d in documents)

    def test_get_document_by_phase_task_with_type(self, catalog_tools, mock_rag_client, project_tools):
        """Test getting documents by phase_task and type."""
        project_tools.setup_project(
            project="ptt_proj",
            name="PTT Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        mock_rag_client.add_catalog_entry(
            doc_id="ptt_design",
            name="Design Doc",
            doc_type="設計書",
            project="ptt_proj",
            phase_task="P4-T01",
            metadata={"status": "active"},
        )
        mock_rag_client.add_catalog_entry(
            doc_id="ptt_impl",
            name="Impl Doc",
            doc_type="実装手順書",
            project="ptt_proj",
            phase_task="P4-T01",
            metadata={"status": "active"},
        )

        documents = catalog_tools.get_document_by_phase_task("P4-T01", doc_type="設計書")

        assert all(d.doc_type == "設計書" for d in documents)


class TestGetDocumentsByFeature:
    """Tests for get_documents_by_feature method."""

    def test_get_documents_by_feature(self, catalog_tools, mock_rag_client, project_tools):
        """Test getting documents by feature."""
        project_tools.setup_project(
            project="feat_proj",
            name="Feature Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )

        mock_rag_client.add_catalog_entry(
            doc_id="feat_doc1",
            name="Feature Doc 1",
            doc_type="設計書",
            project="feat_proj",
            phase_task="P1-T01",
            metadata={"feature": "Authentication", "status": "active"},
        )
        mock_rag_client.add_catalog_entry(
            doc_id="feat_doc2",
            name="Feature Doc 2",
            doc_type="実装手順書",
            project="feat_proj",
            phase_task="P1-T02",
            metadata={"feature": "Authentication", "status": "active"},
        )

        documents = catalog_tools.get_documents_by_feature("Authentication")

        assert len(documents) >= 1
        for doc in documents:
            assert doc.feature == "Authentication"


class TestSyncCatalogIndexesBodies:
    """The body must reach the vector index, not just the title.

    Before Phase 1, sync_catalog called add_catalog_entry without
    ``content=``, so the entry fell back to the stub
    ``"<name> <doc_type> <phase_task>"`` and every sync wiped the document
    text out of the index.
    """

    def _entry(self, mock_rag_client, project, doc_id):
        storage = mock_rag_client._storage[mock_rag_client.collection_name]
        return storage[f"catalog:{project}:{doc_id}"]

    def test_google_sync_indexes_body_from_store(
        self, catalog_tools, mock_sheets_client, mock_rag_client,
        mock_document_store, project_tools
    ):
        from spirrow_prismind.integrations.document_store import StoredDoc

        project_tools.setup_project(
            project="body_proj",
            name="Body Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )
        mock_document_store.docs["doc1"] = StoredDoc(
            doc_id="doc1",
            title="Doc 1",
            body="実際の本文がここにある",
            url="u",
            mime_type="text/markdown",
        )
        mock_sheets_client.read_range.return_value = {
            "values": [
                ["ドキュメント名", "保存先", "ID", "種別", "プロジェクト", "フェーズタスク"],
                ["Doc 1", "Google Docs", "doc1", "設計書", "body_proj", "P1-T01"],
            ]
        }

        result = catalog_tools.sync_catalog(project="body_proj")

        assert result.success is True
        entry = self._entry(mock_rag_client, "body_proj", "doc1")
        assert entry.content == "実際の本文がここにある"

    def test_google_sync_survives_unreadable_body(
        self, catalog_tools, mock_sheets_client, mock_rag_client, project_tools
    ):
        """A document the store cannot read still gets its metadata row."""
        project_tools.setup_project(
            project="gone_proj",
            name="Gone Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )
        mock_sheets_client.read_range.return_value = {
            "values": [
                ["ドキュメント名", "保存先", "ID", "種別", "プロジェクト", "フェーズタスク"],
                ["Missing", "Google Docs", "gone", "設計書", "gone_proj", "P1-T01"],
            ]
        }

        result = catalog_tools.sync_catalog(project="gone_proj")

        assert result.success is True
        assert result.synced_count == 1


class TestSyncCatalogFromFilesystem:
    """With a FilesystemDocumentStore, scan() is the sync source."""

    @pytest.fixture
    def fs_catalog_tools(self, tmp_path, mock_rag_client, mock_sheets_client, project_tools):
        from spirrow_prismind.integrations.filesystem_document_store import (
            FilesystemDocumentStore,
        )
        from spirrow_prismind.tools.catalog_tools import CatalogTools

        docs = tmp_path / "spirrow-docs" / "docs" / "platform"
        docs.mkdir(parents=True)
        (docs / "design.md").write_text(
            "---\n"
            "id: platform:design\n"
            "title: 設計書\n"
            "type: design\n"
            "status: active\n"
            "keywords: [prismind, store]\n"
            "---\n\n"
            "本文が索引に載る必要がある。\n",
            encoding="utf-8",
        )
        (tmp_path / "repos.toml").write_text(
            '[repos]\nspirrow-docs = "spirrow-docs"\n', encoding="utf-8"
        )

        return CatalogTools(
            rag_client=mock_rag_client,
            sheets_client=mock_sheets_client,
            project_tools=project_tools,
            user_name="test_user",
            store=FilesystemDocumentStore(root=str(tmp_path)),
        )

    def test_sync_reads_markdown_not_sheets(
        self, fs_catalog_tools, mock_sheets_client, mock_rag_client
    ):
        result = fs_catalog_tools.sync_catalog(project="spirrow-docs")

        assert result.success is True
        assert result.synced_count == 1
        mock_sheets_client.read_range.assert_not_called()

        storage = mock_rag_client._storage[mock_rag_client.collection_name]
        entry = storage["catalog:spirrow-docs:platform:design"]
        assert "本文が索引に載る必要がある" in entry.content
        assert entry.metadata["name"] == "設計書"
        assert entry.metadata["doc_type"] == "design"
        assert entry.metadata["source"] == "Filesystem"
        assert entry.metadata["status"] == "active"
        assert entry.metadata["keywords"] == ["prismind", "store"]


class TestSearchCatalogStatusDefault:
    """Drafts are live work and must be findable; the dead must not be.

    The `status="active"` default was a no-op for as long as the catalog
    came from Sheets — sync_catalog defaults a missing status column to
    "active", so every row matched. Phase 1 brought real frontmatter values
    in, and the filter started hiding things: the docs-infrastructure design
    document itself carries `status: draft` and vanished from search while
    get_document still returned it.

    `archived` is what DocumentStore.delete() writes as its reversible
    delete (design §6.3), so it has to stay hidden. `superseded` likewise.
    """

    def _seed(self, mock_rag_client, project_tools):
        project_tools.setup_project(
            project="st_proj",
            name="Status Project",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )
        for doc_id, status in [
            ("active_doc", "active"),
            ("draft_doc", "draft"),
            ("archived_doc", "archived"),
            ("superseded_doc", "superseded"),
        ]:
            mock_rag_client.add_catalog_entry(
                doc_id=doc_id,
                name=doc_id,
                doc_type="設計書",
                project="st_proj",
                phase_task="P1-T01",
                metadata={"status": status},
            )

    def _ids(self, result):
        return {d.doc_id for d in result.documents if d.project == "st_proj"}

    def test_default_keeps_drafts_and_hides_the_dead(
        self, catalog_tools, mock_rag_client, project_tools
    ):
        self._seed(mock_rag_client, project_tools)

        result = catalog_tools.search_catalog(project="st_proj", limit=50)

        assert self._ids(result) == {"active_doc", "draft_doc"}

    def test_all_includes_archived_and_superseded(
        self, catalog_tools, mock_rag_client, project_tools
    ):
        self._seed(mock_rag_client, project_tools)

        result = catalog_tools.search_catalog(
            project="st_proj", status="all", limit=50
        )

        assert self._ids(result) == {
            "active_doc",
            "draft_doc",
            "archived_doc",
            "superseded_doc",
        }

    def test_an_explicit_status_is_still_an_exact_match(
        self, catalog_tools, mock_rag_client, project_tools
    ):
        self._seed(mock_rag_client, project_tools)

        assert self._ids(
            catalog_tools.search_catalog(
                project="st_proj", status="draft", limit=50
            )
        ) == {"draft_doc"}
        assert self._ids(
            catalog_tools.search_catalog(
                project="st_proj", status="archived", limit=50
            )
        ) == {"archived_doc"}

    def test_entries_without_a_status_are_treated_as_active(
        self, catalog_tools, mock_rag_client, project_tools
    ):
        """Sheets rows lacking the column default to active; keep that."""
        project_tools.setup_project(
            project="nostatus_proj",
            name="No Status",
            spreadsheet_id="sheet1",
            root_folder_id="folder1",
            create_sheets=False,
            create_folders=False,
        )
        mock_rag_client.add_catalog_entry(
            doc_id="bare_doc",
            name="Bare",
            doc_type="設計書",
            project="nostatus_proj",
            phase_task="P1-T01",
            metadata={},
        )

        result = catalog_tools.search_catalog(project="nostatus_proj", limit=50)

        assert "bare_doc" in {d.doc_id for d in result.documents}


class TestDocumentLinksFilesystem:
    """check_document_links and the link graph in sync_catalog.

    T-llm-wiki-links-and-lint P1: T4, T7, T8 and the tool's argument checks.
    Two repositories, so cross-repository links are exercised.
    """

    @pytest.fixture
    def store(self, tmp_path):
        from spirrow_prismind.integrations.filesystem_document_store import (
            FilesystemDocumentStore,
        )

        a = tmp_path / "spirrow-docs" / "docs"
        b = tmp_path / "spirrow-prismind" / "docs"
        a.mkdir(parents=True)
        b.mkdir(parents=True)
        # Unquoted YAML: `related: [[...]]` is a nested list and
        # `last_verified` a date -- both have to be read as such.
        (a / "hub.md").write_text(
            "---\n"
            "id: platform:hub\n"
            "title: Hub\n"
            "type: design\n"
            "last_verified: 2026-12-01\n"
            "related: [[prismind:design]]\n"
            "---\n\n"
            "See [[prismind:design#links]] and [[platform:gone]].\n"
            "```sh\n[[ -n \"$x\" ]] && echo [[platform:in-fence]]\n```\n",
            encoding="utf-8",
        )
        (b / "design.md").write_text(
            "---\n"
            "id: prismind:design\n"
            "title: Design\n"
            "type: design\n"
            "last_verified: 2026-12-01\n"
            "supersedes: []\n"
            "---\n\n"
            "Back to [[platform:hub|the hub]].\n",
            encoding="utf-8",
        )
        (tmp_path / "repos.toml").write_text(
            "[repos]\n"
            'spirrow-docs = "spirrow-docs"\n'
            'spirrow-prismind = "spirrow-prismind"\n',
            encoding="utf-8",
        )
        return FilesystemDocumentStore(root=str(tmp_path))

    @pytest.fixture
    def tools(self, store, mock_rag_client, mock_sheets_client, project_tools):
        from spirrow_prismind.tools.catalog_tools import CatalogTools

        return CatalogTools(
            rag_client=mock_rag_client,
            sheets_client=mock_sheets_client,
            project_tools=project_tools,
            user_name="test_user",
            store=store,
        )

    def _check(self, tools, **kwargs):
        from datetime import date

        kwargs.setdefault("project", "spirrow-docs")
        return tools.check_document_links(today=date(2026, 12, 5), **kwargs)

    def test_cross_repo_link_is_not_broken(self, tools):
        # T4: platform:hub (spirrow-docs) -> prismind:design (spirrow-prismind)
        r = self._check(tools, checks=["broken_link", "orphan"])

        assert r["success"] is True
        assert r["checked_count"] == 1
        assert [(f["check"], f.get("target")) for f in r["findings"]] == [
            ("broken_link", "platform:gone")
        ]
        assert r["counts"] == {"broken_link": 1, "orphan": 0}

    def test_all_checks_and_response_shape(self, tools):
        r = self._check(tools)

        from spirrow_prismind.integrations.doc_links import ALL_CHECKS

        assert r["checks"] == list(ALL_CHECKS)
        assert r["stale_after_days"] == 180
        assert r["project"] == "spirrow-docs"
        assert r["doc_type"] is None
        assert set(r["counts"]) == set(r["checks"])
        assert all(isinstance(f, dict) for f in r["findings"])

    def test_doc_type_filter(self, tools):
        r = self._check(tools, doc_type="wiki")
        assert r["checked_count"] == 0
        assert r["findings"] == []

    @pytest.mark.parametrize("checks", [[], ["broken_link", "nope"]])
    def test_bad_checks_are_refused(self, tools, checks):
        r = self._check(tools, checks=checks)
        assert r["success"] is False
        assert "broken_link" in r["message"]

    @pytest.mark.parametrize("days", [-1, "180", 1.5, True])
    def test_bad_stale_after_days_is_refused(self, tools, days):
        r = self._check(tools, stale_after_days=days)
        assert r["success"] is False

    def test_full_scan_failure_fails_the_lint(self, tools, store, monkeypatch):
        real_scan = store.scan

        def scan(project_id=None):
            if project_id is None:
                raise OSError("disk gone")
            return real_scan(project_id)

        monkeypatch.setattr(store, "scan", scan)
        r = self._check(tools)
        assert r["success"] is False
        assert "disk gone" in r["message"]

    def test_google_backend_refuses(self, catalog_tools):
        # T8: the default fixture's store is not a FilesystemDocumentStore.
        r = catalog_tools.check_document_links(project="test")
        assert r["success"] is False
        assert "filesystem" in r["message"]

    def test_sync_puts_cross_repo_backlinks_in_metadata(
        self, tools, mock_rag_client
    ):
        # T7: sync spirrow-prismind; its design doc is linked from
        # spirrow-docs' hub.
        result = tools.sync_catalog(project="spirrow-prismind")
        assert result.success is True
        assert "プロジェクト内のみ" not in result.message

        storage = mock_rag_client._storage[mock_rag_client.collection_name]
        meta = storage["catalog:spirrow-prismind:prismind:design"].metadata
        assert meta["backlinks"] == ["platform:hub"]
        assert meta["links"] == ["platform:hub"]
        assert meta["supersedes"] == []
        assert meta["superseded_by"] == []

    def test_sync_survives_full_scan_failure(
        self, tools, store, mock_rag_client, monkeypatch
    ):
        real_scan = store.scan

        def scan(project_id=None):
            if project_id is None:
                raise OSError("disk gone")
            return real_scan(project_id)

        monkeypatch.setattr(store, "scan", scan)
        result = tools.sync_catalog(project="spirrow-prismind")

        assert result.success is True
        assert result.synced_count == 1
        assert "リンクグラフはプロジェクト内のみ" in result.message
        storage = mock_rag_client._storage[mock_rag_client.collection_name]
        meta = storage["catalog:spirrow-prismind:prismind:design"].metadata
        assert meta["backlinks"] == []
        assert meta["links"] == ["platform:hub"]


class TestFindWikiBySource:
    """R1 tool: find_wiki_by_source over a real filesystem store.

    Design: T-prismind-conditional-write-and-sources-index msg-368 as
    amended by msg-370 / msg-372 / msg-374. The pure matching rules are in
    test_doc_links_sources.py.
    """

    PAGE = (
        "---\n"
        "id: {doc_id}\n"
        "type: wiki\n"
        "status: {status}\n"
        "sources:\n"
        "  - {{key: s1, kind: thread, project: spirrow-magickit, "
        "thread_id: {thread}, last_msg_id: msg-30, ingested: 2026-12-06}}\n"
        "  - {{key: s2, kind: knowledge, id: \"42\", ingested: 2026-12-06}}\n"
        "---\n\n"
        "{body}\n"
    )

    @pytest.fixture
    def store(self, tmp_path):
        from spirrow_prismind.integrations.filesystem_document_store import (
            FilesystemDocumentStore,
        )

        def page(path, doc_id, thread="T-a", body="", status="draft"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                self.PAGE.format(
                    doc_id=doc_id, thread=thread, body=body, status=status
                ),
                encoding="utf-8",
            )

        a = tmp_path / "root" / "spirrow-docs" / "docs"
        b = tmp_path / "root" / "spirrow-prismind" / "docs"
        work = tmp_path / "work" / "spirrow-docs" / "docs"
        # msg-372 case 1, split across two repositories
        page(a / "wiki-x.md", "platform:wiki-x", body="A. (src: s1#msg-10)")
        page(b / "wiki-y.md", "prismind:wiki-y", body="B. (src: s1#msg-20)")
        # canonical cites T-old; its working copy has moved on to T-a
        page(a / "wiki-w.md", "platform:wiki-w", thread="T-old")
        page(work / "wiki-w.md", "platform:wiki-w", body="C. (src: s1#msg-40)")
        page(a / "wiki-dead.md", "platform:wiki-dead", status="archived")
        (a / "design.md").write_text(
            "---\nid: platform:design\ntype: design\n"
            "sources:\n  - {key: s1, kind: thread, project: spirrow-magickit, "
            "thread_id: T-a}\n---\n",
            encoding="utf-8",
        )
        (tmp_path / "root" / "repos.toml").write_text(
            "[repos]\n"
            'spirrow-docs = "spirrow-docs"\n'
            'spirrow-prismind = "spirrow-prismind"\n',
            encoding="utf-8",
        )
        return FilesystemDocumentStore(
            root=str(tmp_path / "root"), work_root=str(tmp_path / "work")
        )

    @pytest.fixture
    def tools(self, store, mock_rag_client, mock_sheets_client, project_tools):
        from spirrow_prismind.tools.catalog_tools import CatalogTools

        return CatalogTools(
            rag_client=mock_rag_client,
            sheets_client=mock_sheets_client,
            project_tools=project_tools,
            user_name="test_user",
            store=store,
        )

    @staticmethod
    def _ids(r):
        return [m["doc_id"] for m in r["matches"]]

    def test_thread_candidates_across_repositories_and_tiers(self, tools):
        r = tools.find_wiki_by_source(
            kind="thread", project="spirrow-magickit", thread_id="T-a"
        )
        assert r["success"] is True
        # wiki-w answers from its working copy; the design doc and the
        # archived page are not returned.
        assert self._ids(r) == [
            "platform:wiki-w",
            "platform:wiki-x",
            "prismind:wiki-y",
        ]
        assert r["matches"][0] == {
            "doc_id": "platform:wiki-w",
            "status": "draft",
            "key": "s1",
            "kind": "thread",
            "last_msg_id": "msg-30",
            "ingested": "2026-12-06",
            "matched_by": [],
        }
        assert r["skipped"] == []

    def test_message_counts_diagnostics_not_unindexed_items(
        self, tools, tmp_path
    ):
        # gate round 1, objection 1: a repeated key keeps both items
        # indexed, so the message must not call it an unindexed item.
        # One match and two diagnostics, so the two counts differ (round 2).
        (tmp_path / "root" / "spirrow-docs" / "docs" / "wiki-dup.md").write_text(
            "---\nid: platform:wiki-dup\ntype: wiki\nsources:\n"
            "  - {key: s1, kind: thread, project: spirrow-magickit, "
            "thread_id: T-dup}\n"
            "  - {key: s1, kind: thread, project: spirrow-magickit, "
            "thread_id: T-dup2}\n"
            "  - not-a-mapping\n---\n",
            encoding="utf-8",
        )
        r = tools.find_wiki_by_source(
            kind="thread", project="spirrow-magickit", thread_id="T-dup"
        )
        assert self._ids(r) == ["platform:wiki-dup"]
        assert [s["reason"] for s in r["skipped"]] == [
            "duplicate_key_citation_disabled",
            "not_mapping",
        ]
        assert "1 件の出典が一致しました" in r["message"]
        assert "出典に関する報告 2 件" in r["message"]
        assert "索引に入れなかった" not in r["message"]

    def test_working_copy_shadows_canonical(self, tools):
        r = tools.find_wiki_by_source(
            kind="thread", project="spirrow-magickit", thread_id="T-old"
        )
        assert r["success"] is True
        assert r["matches"] == []

    def test_msg_id_given_and_omitted_differ(self, tools):
        def q(**kw):
            return tools.find_wiki_by_source(
                kind="thread", project="spirrow-magickit", thread_id="T-a", **kw
            )

        assert len(q()["matches"]) == 3
        r = q(msg_id="msg-20")
        assert self._ids(r) == ["prismind:wiki-y"]
        assert r["matches"][0]["matched_by"] == ["citation"]
        assert r["msg_id"] == "msg-20"
        assert self._ids(q(msg_id="msg-10")) == ["platform:wiki-x"]
        # the working copy's citation, not the canonical one's
        assert self._ids(q(msg_id="msg-40")) == ["platform:wiki-w"]

    def test_include_dead(self, tools):
        r = tools.find_wiki_by_source(
            kind="thread",
            project="spirrow-magickit",
            thread_id="T-a",
            include_dead=True,
        )
        assert "platform:wiki-dead" in self._ids(r)

    def test_knowledge(self, tools):
        r = tools.find_wiki_by_source(kind="knowledge", id="42")
        assert r["success"] is True
        assert len(r["matches"]) == 3
        assert all(m["key"] == "s2" for m in r["matches"])
        assert all(m["matched_by"] == [] for m in r["matches"])

    @pytest.mark.parametrize(
        "kwargs, needle",
        [
            ({}, "kind"),
            ({"kind": "code"}, "kind"),
            ({"kind": "thread", "project": "spirrow-magickit"}, "thread_id"),
            ({"kind": "knowledge"}, "id"),
            ({"kind": "knowledge", "id": "42", "msg_id": "msg-20"}, "msg_id"),
            (
                {"kind": "thread", "project": "spirrow-magickit",
                 "thread_id": "T-a", "msg_id": ""},
                "msg_id",
            ),
            ({"kind": "knowledge", "id": "42", "project": "spirrow-magickit",
              "thread_id": "T-a"}, "kind: thread"),
            ({"kind": "thread", "project": "spirrow-magickit",
              "thread_id": "T-a", "id": "42"}, "kind: knowledge"),
        ],
    )
    def test_bad_query_is_refused_before_scanning(
        self, tools, store, monkeypatch, kwargs, needle
    ):
        def scan(project_id=None):
            raise AssertionError("scanned on a bad query")

        monkeypatch.setattr(store, "scan", scan)
        r = tools.find_wiki_by_source(**kwargs)
        assert r["success"] is False
        assert needle in r["message"]

    def test_scan_failure(self, tools, store, monkeypatch):
        def scan(project_id=None):
            raise OSError("disk gone")

        monkeypatch.setattr(store, "scan", scan)
        r = tools.find_wiki_by_source(kind="knowledge", id="42")
        assert r["success"] is False
        assert "disk gone" in r["message"]

    def test_google_backend_refuses(self, catalog_tools):
        r = catalog_tools.find_wiki_by_source(kind="knowledge", id="42")
        assert r["success"] is False
        assert "filesystem" in r["message"]
