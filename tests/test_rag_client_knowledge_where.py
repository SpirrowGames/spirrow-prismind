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
