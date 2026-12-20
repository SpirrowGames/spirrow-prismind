"""The knowledge search must keep its category filter when a project is given.

Regression for chatroom spirrow-magickit
T-knowledge-category-voxel-mesh-inspection (2026-12-10): ``search_knowledge``
sent ``{"category": ..., "$or": [...]}``. The RAG server returns the ``$or``
branch alone when it sees ``$or`` (ChromaDB itself allows only one top-level
operator), so the category was dropped and a search for ``task`` returned the
project's ``decision`` and ``catalog`` entries.
"""

from typing import Any
from unittest.mock import patch

import pytest

from spirrow_prismind.integrations.rag_client import (
    RAGClient,
    RAGSearchResult,
    _knowledge_where,
)

PROJECT_CLAUSE = {
    "$or": [
        {"project": {"$eq": "spirrow-voxelworld"}},
        {"project": {"$eq": ""}},
    ]
}


def _single_operator_everywhere(where: Any) -> bool:
    """True when every dict in the clause has exactly one top-level key.

    This is ChromaDB's rule for a where clause, and the one the RAG server's
    translation silently relies on: a dict with ``$or`` and a sibling key
    loses the sibling.
    """
    if isinstance(where, dict):
        if len(where) != 1:
            return False
        return all(_single_operator_everywhere(v) for v in where.values())
    if isinstance(where, list):
        return all(_single_operator_everywhere(v) for v in where)
    return True


def test_category_and_project_are_joined_with_and():
    assert _knowledge_where("task", "spirrow-voxelworld") == {
        "$and": [{"category": {"$eq": "task"}}, PROJECT_CLAUSE]
    }


def test_category_alone():
    assert _knowledge_where("task", None) == {"category": {"$eq": "task"}}


def test_project_alone():
    assert _knowledge_where(None, "spirrow-voxelworld") == PROJECT_CLAUSE


@pytest.mark.parametrize("category", [None, ""])
@pytest.mark.parametrize("project", [None, ""])
def test_nothing_to_filter_is_none(category, project):
    assert _knowledge_where(category, project) is None


@pytest.mark.parametrize("category", [None, "", "task"])
@pytest.mark.parametrize("project", [None, "", "spirrow-voxelworld"])
def test_every_clause_has_one_operator_per_level(category, project):
    assert _single_operator_everywhere(_knowledge_where(category, project))


def test_search_knowledge_sends_the_joined_clause():
    client = RAGClient(base_url="http://rag.invalid")
    with patch.object(
        RAGClient, "search", return_value=RAGSearchResult(success=True)
    ) as search:
        client.search_knowledge(
            query="fold", category="task", project="spirrow-voxelworld"
        )

    where = search.call_args.kwargs["where"]
    assert where == {"$and": [{"category": {"$eq": "task"}}, PROJECT_CLAUSE]}
    assert _single_operator_everywhere(where)


def test_search_knowledge_without_filters_sends_no_clause():
    client = RAGClient(base_url="http://rag.invalid")
    with patch.object(
        RAGClient, "search", return_value=RAGSearchResult(success=True)
    ) as search:
        client.search_knowledge(query="fold")

    assert search.call_args.kwargs["where"] is None


# ---------------------------------------------------------------------------
# exclude_categories (chatroom spirrow-prismind
# T-prismind-search-knowledge-exclude-categories, msg-429 / 431)
# ---------------------------------------------------------------------------

from spirrow_prismind.integrations.rag_client import (  # noqa: E402
    RAGDocument,
    _normalize_excludes,
)


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, ()),
        ([], ()),
        ([""], ()),
        (["", "   "], ()),
        ([" X ", "X", "Y"], ("X", "Y")),
        (["Y", "X", "Y"], ("Y", "X")),
    ],
)
def test_normalize_excludes(raw, expected):
    assert _normalize_excludes(raw) == expected


@pytest.mark.parametrize("raw", [None, [], [""], ()])
def test_empty_excludes_add_no_clause(raw):
    """No exclusion means no clause at all: never an empty ``$nin``.

    ``_knowledge_where`` takes a normalized tuple (PR #56 gate round 1,
    advisory 10), so the raw argument is normalized first, as every caller
    does.
    """
    excludes = _normalize_excludes(raw)
    assert _knowledge_where(None, None, excludes) is None
    assert _knowledge_where("task", None, excludes) == {
        "category": {"$eq": "task"}
    }
    assert _knowledge_where(None, "spirrow-voxelworld", excludes) == (
        PROJECT_CLAUSE
    )


def test_one_exclude_is_a_single_nin():
    assert _knowledge_where(None, None, ("X",)) == {"category": {"$nin": ["X"]}}


def test_two_excludes_are_one_nin_in_order():
    excludes = _normalize_excludes(["X", " Y ", "X"])
    assert _knowledge_where(None, None, excludes) == {
        "category": {"$nin": ["X", "Y"]}
    }


def test_excludes_with_project_join_with_and():
    assert _knowledge_where(None, "spirrow-voxelworld", ("X", "Y")) == {
        "$and": [PROJECT_CLAUSE, {"category": {"$nin": ["X", "Y"]}}]
    }


def test_excludes_with_category_and_project_join_with_and():
    """category and exclude_categories both apply; a contradiction gives 0 hits."""
    assert _knowledge_where("task", "spirrow-voxelworld", ("task",)) == {
        "$and": [
            {"category": {"$eq": "task"}},
            PROJECT_CLAUSE,
            {"category": {"$nin": ["task"]}},
        ]
    }


@pytest.mark.parametrize("category", [None, "", "task"])
@pytest.mark.parametrize("project", [None, "", "spirrow-voxelworld"])
@pytest.mark.parametrize("excludes", [(), ("X",), ("X", "Y")])
def test_every_clause_with_excludes_has_one_operator_per_level(
    category, project, excludes
):
    assert _single_operator_everywhere(
        _knowledge_where(category, project, excludes)
    )


def _doc(doc_id: str, **meta: Any) -> RAGDocument:
    return RAGDocument(doc_id=doc_id, content=doc_id, metadata=meta)


def _four_kinds() -> list[RAGDocument]:
    """The four kinds of row from msg-429 §5: no key, "", normal, excluded."""
    return [
        _doc("d1", category="X"),
        _doc("d2", category="Y"),
        _doc("a"),
        _doc("b", category=""),
        _doc("c", category="task"),
    ]


def test_search_knowledge_sends_nin_clause():
    client = RAGClient(base_url="http://rag.invalid")
    with patch.object(
        RAGClient, "search", return_value=RAGSearchResult(success=True)
    ) as search:
        client.search_knowledge(
            query="fold",
            project="spirrow-voxelworld",
            exclude_categories=["X", "", "Y"],
        )

    where = search.call_args.kwargs["where"]
    assert where == {
        "$and": [PROJECT_CLAUSE, {"category": {"$nin": ["X", "Y"]}}]
    }
    assert _single_operator_everywhere(where)


@pytest.mark.parametrize("excludes", [None, [], [""]])
def test_search_knowledge_without_excludes_keeps_every_kind(excludes):
    client = RAGClient(base_url="http://rag.invalid")
    with patch.object(
        RAGClient,
        "search",
        return_value=RAGSearchResult(success=True, documents=_four_kinds()),
    ) as search:
        result = client.search_knowledge(
            query="fold", n_results=5, exclude_categories=excludes
        )

    assert search.call_args.kwargs["where"] is None
    assert [d.doc_id for d in result.documents] == ["d1", "d2", "a", "b", "c"]


def test_post_filter_drops_excluded_even_if_server_ignores_nin():
    """The RAG server returning excluded rows anyway (``$nin`` dropped) must
    not let them through; rows without a category, or with ``""``, stay."""
    client = RAGClient(base_url="http://rag.invalid")
    with patch.object(
        RAGClient,
        "search",
        return_value=RAGSearchResult(success=True, documents=_four_kinds()),
    ):
        result = client.search_knowledge(
            query="fold", n_results=5, exclude_categories=["X", "Y"]
        )

    assert [d.doc_id for d in result.documents] == ["a", "b", "c"]
    assert result.total_count == 3


# ---------------------------------------------------------------------------
# A bare string is one category (PR #56 gate round 1, finding 1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [("task", ("task",)), (" task ", ("task",)), ("   ", ()), ("a", ("a",))],
)
def test_bare_string_is_one_category(raw, expected):
    """``Iterable[str]`` admits ``str``; iterating it would exclude each
    character instead of the category."""
    assert _normalize_excludes(raw) == expected


def test_bare_string_excludes_that_category_only():
    """``"task"`` drops the ``task`` row and keeps an unrelated ``a`` row,
    in both the ``$nin`` clause and the post-filter."""
    rows = [_doc("t", category="task"), _doc("s", category="a"), _doc("n")]
    client = RAGClient(base_url="http://rag.invalid")
    with patch.object(
        RAGClient,
        "search",
        return_value=RAGSearchResult(success=True, documents=rows),
    ) as search:
        result = client.search_knowledge(
            query="fold", n_results=5, exclude_categories="task"
        )

    assert search.call_args.kwargs["where"] == {"category": {"$nin": ["task"]}}
    assert [d.doc_id for d in result.documents] == ["s", "n"]
