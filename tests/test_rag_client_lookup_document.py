"""The real RAGClient.lookup_document over a mocked HTTP transport.

prismind#45 gate round 1 (msg-2430): the other tests replace lookup_document
(the in-memory mock or a canned RAGLookupResult), so none of them exercised
the request it builds, how it decodes a reply, or how it turns a failure into
success=False. These run the production method; only the transport is fake.
"""

import json
from unittest.mock import patch

import httpx
import pytest

from spirrow_prismind.integrations import retry as retry_module
from spirrow_prismind.integrations.rag_client import RAGClient

DOC_ID = "knowledge:abc"


def _client(handler, collection_name: str = "prismind") -> tuple[RAGClient, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    with patch.object(RAGClient, "_check_connection", return_value=True):
        client = RAGClient(base_url="http://rag.invalid/", collection_name=collection_name)
    client._client = httpx.Client(transport=httpx.MockTransport(record))
    return client, requests


def _json(body) -> callable:
    return lambda request: httpx.Response(200, json=body)


def _assert_get_request(request: httpx.Request, collection: str) -> None:
    assert request.method == "POST"
    assert str(request.url) == f"http://rag.invalid/api/v1/collections/{collection}/get"
    assert json.loads(request.content) == {"ids": [DOC_ID]}


def test_found_document_is_decoded():
    client, requests = _client(_json({
        "ids": [DOC_ID],
        "documents": ["rule 3 body"],
        "metadatas": [{"category": "voxel-mesh-inspection", "project": "spirrow-voxelworld"}],
    }))

    result = client.lookup_document(DOC_ID)

    assert result.success is True
    assert result.document.doc_id == DOC_ID
    assert result.document.content == "rule 3 body"
    assert result.document.metadata == {
        "category": "voxel-mesh-inspection", "project": "spirrow-voxelworld",
    }
    [request] = requests
    _assert_get_request(request, "prismind")


def test_explicit_collection_is_used():
    client, requests = _client(_json({"ids": [], "documents": [], "metadatas": []}))
    client.lookup_document(DOC_ID, collection="other")
    [request] = requests
    _assert_get_request(request, "other")


def test_empty_result_is_not_found():
    client, requests = _client(_json({"ids": [], "documents": [], "metadatas": []}))

    result = client.lookup_document(DOC_ID)

    assert result.success is True
    assert result.document is None
    assert len(requests) == 1


def test_absent_document_and_metadata_lists_with_empty_ids_are_not_found():
    client, _ = _client(_json({"ids": []}))
    result = client.lookup_document(DOC_ID)
    assert result.success is True
    assert result.document is None


def test_missing_metadata_is_an_empty_dict():
    client, _ = _client(_json({"ids": [DOC_ID], "documents": ["body"], "metadatas": [None]}))
    result = client.lookup_document(DOC_ID)
    assert result.success is True
    assert result.document.metadata == {}


@pytest.mark.parametrize("status", [404, 500, 503])
def test_http_error_status_is_a_failure(status):
    client, requests = _client(lambda request: httpx.Response(status, json={"detail": "x"}))

    result = client.lookup_document(DOC_ID)

    assert result.success is False
    assert result.document is None
    assert str(status) in result.message
    assert len(requests) == 1  # a status error is not retried


def test_connection_failure_is_a_failure_after_retries():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client, requests = _client(refuse)
    with patch.object(retry_module.time, "sleep"):
        result = client.lookup_document(DOC_ID)

    assert result.success is False
    assert "refused" in result.message
    assert len(requests) == 4  # 1 + max_retries=3


@pytest.mark.parametrize("body", [
    {},                                                      # no id list
    {"ids": None},
    {"ids": "knowledge:abc"},
    [DOC_ID],                                                # not an object
    {"ids": ["knowledge:other"], "documents": ["x"]},        # someone else's row
    {"ids": [DOC_ID]},                                       # no text
    {"ids": [DOC_ID], "documents": []},
    {"ids": [DOC_ID], "documents": [None]},
    # contradictory or wrong-cardinality replies (prismind#56 gate round 1)
    {"ids": [], "documents": ["existing content"]},
    {"ids": [], "documents": [], "metadatas": [{"type": "knowledge"}]},
    {"ids": [], "documents": "x"},
    {"ids": [DOC_ID, "knowledge:other"], "documents": ["a", "b"]},
    {"ids": [DOC_ID], "documents": ["a", "b"]},
    {"ids": [DOC_ID], "documents": ["a"], "metadatas": [{}, {}]},
    {"ids": [DOC_ID], "documents": ["a"], "metadatas": []},
    {"ids": [DOC_ID], "documents": ["a"], "metadatas": ["not a dict"]},
    {"ids": [DOC_ID], "documents": ["a"], "metadatas": {"type": "knowledge"}},
])
def test_malformed_reply_is_a_failure_not_not_found(body):
    client, _ = _client(_json(body))
    result = client.lookup_document(DOC_ID)
    assert result.success is False
    assert result.document is None


def test_non_json_reply_is_a_failure():
    client, _ = _client(lambda request: httpx.Response(200, text="<html>proxy error</html>"))
    result = client.lookup_document(DOC_ID)
    assert result.success is False
    assert "not JSON" in result.message


@pytest.mark.parametrize("doc_id", ["", None])
def test_empty_id_is_refused_without_a_request(doc_id):
    client, requests = _client(_json({"ids": []}))
    result = client.lookup_document(doc_id)
    assert result.success is False
    assert requests == []


# --- the lookup as get_knowledge sees it (prismind#58 gate round 1) ---

SECRET = "private configuration"


@pytest.mark.parametrize("body", [
    {"documents": [SECRET], "metadatas": [{"type": "project_config"}]},
    {"ids": None, "documents": [SECRET]},
    {"ids": [], "documents": [SECRET]},
    {"ids": ["project:other"], "documents": [SECRET]},
    {"ids": [DOC_ID, "x"], "documents": [SECRET, SECRET]},
    {"ids": [DOC_ID], "documents": [SECRET], "metadatas": [SECRET]},
])
def test_malformed_reply_never_carries_its_content_to_get_knowledge(body):
    from spirrow_prismind.tools.knowledge_tools import KnowledgeTools

    client, _ = _client(_json(body))
    assert SECRET not in client.lookup_document(DOC_ID).message

    tools = KnowledgeTools(rag_client=client, project_tools=None)
    result = tools.get_knowledge(DOC_ID)
    assert result.success is False
    assert result.knowledge is None
    assert SECRET not in result.message


@pytest.mark.parametrize("reply_meta", [{}, {"metadatas": [None]}, {"metadatas": [{}]}])
def test_untyped_reply_for_a_non_knowledge_id_is_not_returned(reply_meta):
    from spirrow_prismind.tools.knowledge_tools import KnowledgeTools

    doc_id = "project:secret"
    client, _ = _client(_json({"ids": [doc_id], "documents": [SECRET], **reply_meta}))
    tools = KnowledgeTools(rag_client=client, project_tools=None)

    result = tools.get_knowledge(doc_id)

    assert result.success is True
    assert result.found is False
    assert result.knowledge is None
    assert SECRET not in result.message
