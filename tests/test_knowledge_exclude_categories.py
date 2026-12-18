"""search_knowledge's ``exclude_categories`` across KnowledgeTools and the MCP
surface.

Chatroom spirrow-prismind T-prismind-search-knowledge-exclude-categories
(design msg-429, revised msg-431 / 433 / 435 / 437). Rows of four kinds must
behave as follows: a row without a ``category`` key, a row with
``category=""`` and a row of a normal category stay; only rows of an excluded
category go. This holds on the RAG path and on both cache paths (the recent
cache merged into RAG results, and ``_search_from_cache`` when RAG is down).
"""

import asyncio
from unittest.mock import MagicMock

import pytest

from spirrow_prismind.integrations.rag_client import RAGSearchResult
from spirrow_prismind.server import PrismindServer, TOOLS
from spirrow_prismind.tools.knowledge_tools import KnowledgeTools

QUERY = "voxel mesh"


def _seed_rag(rag) -> None:
    """Add the four kinds of row (excluded split into X and Y) to the mock."""
    rows = {
        "knowledge:a": {"type": "knowledge", "project": ""},
        "knowledge:b": {"type": "knowledge", "project": "", "category": ""},
        "knowledge:c": {"type": "knowledge", "project": "", "category": "技術Tips"},
        "knowledge:d1": {"type": "knowledge", "project": "", "category": "X"},
        "knowledge:d2": {"type": "knowledge", "project": "", "category": "Y"},
    }
    for doc_id, meta in rows.items():
        rag.add_document(doc_id, f"{QUERY} {doc_id}", meta)


def _cache_entries() -> list[dict]:
    def entry(kid: str, meta: dict) -> dict:
        return {
            "knowledge_id": kid,
            "content": f"{QUERY} {kid}",
            "project": "",
            "metadata": meta,
            "cached_at": "2026-12-16T00:00:00",
        }

    return [
        entry("cache:a", {}),
        entry("cache:b", {"category": ""}),
        entry("cache:c", {"category": "技術Tips"}),
        entry("cache:d1", {"category": "X"}),
        entry("cache:d2", {"category": "Y"}),
    ]


def _memory() -> MagicMock:
    memory = MagicMock()
    memory.is_available = True
    memory.get.return_value = None  # no pending queue
    memory.get_recent_knowledge.return_value = _cache_entries()
    return memory


def _ids(result) -> set[str]:
    return {k.knowledge_id for k in result.knowledge}


class TestKnowledgeToolsRagPath:
    def test_excluded_rows_go_and_the_rest_stay(self, knowledge_tools, mock_rag_client):
        _seed_rag(mock_rag_client)

        result = knowledge_tools.search_knowledge(
            query=QUERY, project="", limit=10, exclude_categories=["X", "Y"]
        )

        assert result.success
        assert _ids(result) == {"knowledge:a", "knowledge:b", "knowledge:c"}

    @pytest.mark.parametrize("excludes", [None, [], [""]])
    def test_no_exclusion_keeps_everything(
        self, knowledge_tools, mock_rag_client, excludes
    ):
        _seed_rag(mock_rag_client)

        result = knowledge_tools.search_knowledge(
            query=QUERY, project="", limit=10, exclude_categories=excludes
        )

        assert _ids(result) == {
            "knowledge:a", "knowledge:b", "knowledge:c",
            "knowledge:d1", "knowledge:d2",
        }

    def test_normalized_excludes_reach_the_rag_client(
        self, knowledge_tools, mock_rag_client
    ):
        spy = MagicMock(wraps=mock_rag_client.search_knowledge)
        mock_rag_client.search_knowledge = spy

        knowledge_tools.search_knowledge(
            query=QUERY, project="", exclude_categories=[" X ", "", "X", "Y"]
        )

        assert spy.call_args.kwargs["exclude_categories"] == ("X", "Y")

    def test_bare_string_excludes_one_category(
        self, knowledge_tools, mock_rag_client
    ):
        """PR #56 gate round 1, finding 1: ``"技術Tips"`` is the category
        ``技術Tips``, not its characters, on the KnowledgeTools entry point
        too."""
        _seed_rag(mock_rag_client)

        result = knowledge_tools.search_knowledge(
            query=QUERY, project="", limit=10, exclude_categories="技術Tips"
        )

        assert _ids(result) == {
            "knowledge:a", "knowledge:b", "knowledge:d1", "knowledge:d2",
        }


class TestKnowledgeToolsCachePaths:
    def test_recent_cache_merge_applies_exclusion(self, mock_rag_client, project_tools):
        tools = KnowledgeTools(
            rag_client=mock_rag_client,
            project_tools=project_tools,
            memory_client=_memory(),
            user_name="test_user",
        )

        result = tools.search_knowledge(
            query=QUERY, project="", limit=10, exclude_categories=["X", "Y"]
        )

        assert _ids(result) == {"cache:a", "cache:b", "cache:c"}

    def test_search_from_cache_applies_exclusion(self, mock_rag_client, project_tools):
        mock_rag_client._available = False
        tools = KnowledgeTools(
            rag_client=mock_rag_client,
            project_tools=project_tools,
            memory_client=_memory(),
            user_name="test_user",
        )

        result = tools.search_knowledge(
            query=QUERY, project="", limit=10, exclude_categories=["X", "Y"]
        )

        assert result.success
        assert _ids(result) == {"cache:a", "cache:b", "cache:c"}

    def test_failed_rag_search_falls_back_to_cache_with_exclusion(
        self, mock_rag_client, project_tools
    ):
        """An available RAG client whose search fails (e.g. the server
        rejects ``$nin``) takes the second fallback call site, not the
        unavailable-client one; it must forward the exclusion too."""
        mock_rag_client.search_knowledge = MagicMock(
            return_value=RAGSearchResult(success=False, message="bad where")
        )
        tools = KnowledgeTools(
            rag_client=mock_rag_client,
            project_tools=project_tools,
            memory_client=_memory(),
            user_name="test_user",
        )

        result = tools.search_knowledge(
            query=QUERY, project="", limit=10, exclude_categories=["X", "Y"]
        )

        assert mock_rag_client.search_knowledge.called
        assert result.success
        assert _ids(result) == {"cache:a", "cache:b", "cache:c"}

    @pytest.mark.parametrize("excludes", [None, [], [""]])
    def test_search_from_cache_without_exclusion_keeps_everything(
        self, mock_rag_client, project_tools, excludes
    ):
        mock_rag_client._available = False
        tools = KnowledgeTools(
            rag_client=mock_rag_client,
            project_tools=project_tools,
            memory_client=_memory(),
            user_name="test_user",
        )

        result = tools.search_knowledge(
            query=QUERY, project="", limit=10, exclude_categories=excludes
        )

        assert _ids(result) == {
            "cache:a", "cache:b", "cache:c", "cache:d1", "cache:d2",
        }


class TestMcpSurface:
    """The public schema and the handler: magickit #178's adapter reads the
    schema to decide whether to send the argument at all."""

    @staticmethod
    def _schema() -> dict:
        for tool in TOOLS:
            if tool.name == "search_knowledge":
                return tool.inputSchema
        raise AssertionError("search_knowledge not declared in TOOLS")

    def test_schema_declares_optional_string_array(self):
        schema = self._schema()
        prop = schema["properties"]["exclude_categories"]
        assert prop["type"] == "array"
        assert prop["items"] == {"type": "string"}
        assert "exclude_categories" not in schema.get("required", [])

    def test_schema_describes_normalization(self):
        """PR #56 gate round 1, advisory 2: the trimming and the dropping of
        blank names are visible in the published description."""
        text = self._schema()["properties"]["exclude_categories"]["description"]
        assert "trimming surrounding whitespace" in text
        assert "blank names are ignored" in text

    def test_list_tools_publishes_the_same_schema(self):
        """list_tools returns TOOLS itself, so the published schema carries
        the field (checked through the registered MCP handler)."""
        from mcp.types import ListToolsRequest

        server = PrismindServer()
        handler = server.server.request_handlers[ListToolsRequest]
        response = asyncio.run(handler(ListToolsRequest(method="tools/list")))
        tools = {t.name: t for t in response.root.tools}
        prop = tools["search_knowledge"].inputSchema["properties"][
            "exclude_categories"
        ]
        assert prop == {**prop, "type": "array", "items": {"type": "string"}}
        assert "exclude_categories" not in tools["search_knowledge"].inputSchema[
            "required"
        ]

    @staticmethod
    def _server() -> tuple[PrismindServer, MagicMock]:
        server = PrismindServer()
        server._initialized = True
        server._project_tools = MagicMock()
        knowledge = MagicMock()
        knowledge.search_knowledge.return_value = MagicMock(
            success=True, total_count=0, knowledge=[], message="ok"
        )
        server._knowledge_tools = knowledge
        return server, knowledge

    @pytest.mark.parametrize(
        "args, expected",
        [
            ({"query": "q"}, None),
            ({"query": "q", "exclude_categories": []}, []),
            ({"query": "q", "exclude_categories": ["X", "Y"]}, ["X", "Y"]),
        ],
    )
    def test_handler_forwards_value_as_is(self, args, expected):
        server, knowledge = self._server()

        asyncio.run(server._dispatch_tool("search_knowledge", args))

        assert knowledge.search_knowledge.call_args.kwargs[
            "exclude_categories"
        ] == expected
