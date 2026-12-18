"""RAG (Retrieval-Augmented Generation) server client for knowledge management."""

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

import httpx

from .retry import RETRYABLE_EXCEPTIONS, with_retry

logger = logging.getLogger(__name__)

# Collection name for document types (separate from main knowledge collection)
DOCUMENT_TYPES_COLLECTION = "document_types"

# Default similarity threshold for document type matching
# BGE-M3 embeddings typically return scores in 0.5-0.7 range for semantic matches
DEFAULT_SIMILARITY_THRESHOLD = 0.45


# Every knowledge id, new (``_new_knowledge_id``) or legacy
# (``knowledge:{timestamp}``), starts with this. KnowledgeTools'
# knowledge_eligibility reads it to recognise legacy untyped rows.
KNOWLEDGE_ID_PREFIX = "knowledge:"


def _new_knowledge_id() -> str:
    """Return a fresh knowledge document id.

    Format: ``knowledge:{YYYYmmddHHMMSSffffff}-{rand8}``, with the timestamp
    in UTC.

    The timestamp alone is not unique: on hosts with a coarse clock
    (Windows' ``datetime.now()`` can repeat across many calls) two adds in a
    row would get the same id, and ``add_knowledge`` sends a plain ``add``
    (not an upsert), so the second entry could be silently lost. The 32-bit
    random suffix makes ids distinct without any per-process state, so it
    also holds across processes writing to the same RAG collection.

    The timestamp prefix is UTC so that writers in different time zones put
    the same instant at the same prefix. Sorting ids therefore follows
    creation time up to the writers' clock skew; ids created within one
    clock tick sort in arbitrary order. No code relies on id ordering.

    Existing ``knowledge:{timestamp}`` ids (local-time, no suffix) are left
    as they are: every reader uses the id as an exact-match key, so old and
    new forms coexist.
    """
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')
    return f"{KNOWLEDGE_ID_PREFIX}{stamp}-{uuid.uuid4().hex[:8]}"


def _normalize_excludes(
    exclude_categories: Optional[Iterable[str]],
) -> tuple[str, ...]:
    """Normalize an ``exclude_categories`` argument to a tuple.

    Each element is stripped; empty and whitespace-only elements are dropped;
    duplicates are dropped keeping the first occurrence. ``None``, ``[]`` and
    ``[""]`` all give ``()``, which means "exclude nothing", so callers can
    branch on ``if excludes:`` and test ``x in excludes`` without a None
    check.

    ``""`` is never an excluded category: an entry whose category is empty
    (or missing) cannot be excluded by this argument (chatroom
    spirrow-prismind T-prismind-search-knowledge-exclude-categories, msg-429
    §1).

    A bare string is one category, not an iterable of characters:
    ``"task"`` gives ``("task",)``, never ``("t", "a", "s", "k")`` (PR #56
    gate round 1, finding 1; pinned by
    ``tests/test_rag_client_knowledge_where.py::test_bare_string_is_one_category``
    and ``::test_bare_string_excludes_that_category_only``).

    Pinned by ``tests/test_rag_client_knowledge_where.py::test_normalize_excludes``.
    """
    if not exclude_categories:
        return ()
    if isinstance(exclude_categories, str):
        exclude_categories = (exclude_categories,)
    seen: dict[str, None] = {}
    for raw in exclude_categories:
        if not isinstance(raw, str):
            continue
        value = raw.strip()
        if value and value not in seen:
            seen[value] = None
    return tuple(seen)


def _knowledge_where(
    category: Optional[str],
    project: Optional[str],
    excludes: tuple[str, ...] = (),
) -> Optional[dict[str, Any]]:
    """Build the where clause for a knowledge search.

    Each condition is its own clause, and two or more are joined with
    ``$and``, so the dict never has more than one top-level key.

    The category and the project condition used to share one dict:
    ``{"category": ..., "$or": [project clauses]}``. ChromaDB allows exactly
    one top-level operator, and the RAG server's translation
    (``_build_chroma_where``) returns the ``$or`` branch alone as soon as it
    sees ``$or``, dropping every sibling key. Since ``search_knowledge``
    resolves the current project when none is given, nearly every search
    sends a project, so the category filter was silently ignored: searching
    category ``task`` in a project returned that project's ``decision`` and
    ``catalog`` entries (measured 2026-12-10, chatroom spirrow-magickit
    T-knowledge-category-voxel-mesh-inspection).

    Args:
        category: Category to match exactly, or None/empty for any.
        project: Project to match; general knowledge (empty project) is
            included too. None/empty for any.
        excludes: Categories to leave out, already normalized by the
            caller with ``_normalize_excludes`` (the public entry points,
            ``RAGClient.search_knowledge`` and
            ``KnowledgeTools.search_knowledge``, normalize; this private
            builder does not normalize again, PR #56 gate round 1,
            advisory 10). A non-empty tuple adds one
            ``{"category": {"$nin": [...]}}`` clause, an empty one adds
            nothing (no empty ``$nin``; pinned by
            ``tests/test_rag_client_knowledge_where.py::test_empty_excludes_add_no_clause``).
            The clause sits in the same where as ``n_results``; whether the
            RAG server applies it before the count is cut is a server
            property, measured on a non-production RAG (thread msg-437 §5),
            not pinned by a unit test.

    Returns:
        The where clause, or None when there is nothing to filter on.
    """
    clauses: list[dict[str, Any]] = []
    if category:
        clauses.append({"category": {"$eq": category}})
    if project:
        # Include both project-specific and general knowledge
        clauses.append({
            "$or": [
                {"project": {"$eq": project}},
                {"project": {"$eq": ""}},
            ]
        })
    if excludes:
        clauses.append({"category": {"$nin": list(excludes)}})
    if not clauses:
        return None
    if len(clauses) == 1:
        return clauses[0]
    return {"$and": clauses}


@dataclass
class RAGDocument:
    """A document stored in RAG."""
    doc_id: str
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)
    score: float = 0.0  # Relevance score from search


@dataclass
class RAGSearchResult:
    """Result of a RAG search."""
    success: bool
    documents: list[RAGDocument] = field(default_factory=list)
    total_count: int = 0
    message: str = ""


@dataclass
class RAGOperationResult:
    """Result of a RAG operation (add/update/delete)."""
    success: bool
    doc_id: str = ""
    message: str = ""


@dataclass
class RAGLookupResult:
    """Result of reading one document by id.

    ``success`` says whether the RAG server answered; ``document`` is None
    when it answered that no such id exists. ``get_document`` folds both
    into None, which is fine for callers that only skip, but not for one
    that must refuse to act when it cannot tell.
    """
    success: bool
    document: Optional[RAGDocument] = None
    message: str = ""


class RAGClient:
    """Client for RAG server operations.

    Assumes a ChromaDB-compatible REST API.
    """

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        collection_name: str = "prismind",
        timeout: float = 30.0,
        connect_timeout: float = 3.0,
    ):
        """Initialize the RAG client.

        Args:
            base_url: RAG server URL
            collection_name: Default collection name
            timeout: Request timeout in seconds
            connect_timeout: Connection check timeout in seconds
        """
        self.base_url = base_url.rstrip("/")
        self.collection_name = collection_name
        self.timeout = timeout
        self._client = httpx.Client(timeout=timeout)
        self._available = self._check_connection(connect_timeout)

    def _check_connection(self, timeout: float) -> bool:
        """Check if the RAG server is available.

        Args:
            timeout: Connection timeout in seconds

        Returns:
            True if server is available, False otherwise
        """
        try:
            response = httpx.get(
                f"{self.base_url}/api/v1/heartbeat",
                timeout=timeout,
            )
            if response.status_code == 200:
                logger.info(f"RAG server connected: {self.base_url}")
                # Try to verify collection exists
                self._ensure_collection_exists()
                return True
            else:
                logger.warning(f"RAG server returned status {response.status_code}")
                return False
        except Exception as e:
            logger.warning(f"RAG server not available at {self.base_url}: {e}")
            return False

    def _ensure_collection_exists(self):
        """Ensure the default collection exists, create if needed."""
        try:
            # Try to get collection info
            response = self._client.get(
                f"{self.base_url}/api/v1/collections/{self.collection_name}",
            )
            if response.status_code == 200:
                logger.debug(f"Collection '{self.collection_name}' exists")
            elif response.status_code == 404:
                # Try to create the collection
                logger.info(f"Creating collection '{self.collection_name}'")
                create_response = self._client.post(
                    f"{self.base_url}/api/v1/collections",
                    json={"name": self.collection_name},
                )
                if create_response.status_code in (200, 201):
                    logger.info(f"Created collection '{self.collection_name}'")
                else:
                    logger.warning(
                        f"Failed to create collection: {create_response.status_code} - {create_response.text}"
                    )
        except Exception as e:
            logger.warning(f"Could not verify/create collection: {e}")

    @property
    def is_available(self) -> bool:
        """Check if the RAG server is available."""
        return self._available

    def close(self):
        """Close the HTTP client."""
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def _make_request(
        self,
        method: str,
        endpoint: str,
        json_data: Optional[dict] = None,
        params: Optional[dict] = None,
    ) -> dict:
        """Make an HTTP request to the RAG server with retry.

        Args:
            method: HTTP method (GET, POST, PUT, DELETE)
            endpoint: API endpoint
            json_data: JSON body data
            params: Query parameters

        Returns:
            Response JSON

        Raises:
            httpx.HTTPError: If the request fails after retries
        """
        url = f"{self.base_url}{endpoint}"

        # Use retry wrapper for transient network errors
        @with_retry(
            max_retries=3,
            base_delay=0.5,
            max_delay=10.0,
            retryable_exceptions=RETRYABLE_EXCEPTIONS,
        )
        def do_request() -> httpx.Response:
            return self._client.request(
                method=method,
                url=url,
                json=json_data,
                params=params,
            )

        response = do_request()
        response.raise_for_status()

        return response.json()

    # ===================
    # Document Operations
    # ===================

    def add_document(
        self,
        doc_id: str,
        content: str,
        metadata: Optional[dict[str, Any]] = None,
        collection: Optional[str] = None,
    ) -> RAGOperationResult:
        """Add a document to the RAG store.

        Args:
            doc_id: Unique document ID
            content: Document content (used for embedding)
            metadata: Additional metadata
            collection: Collection name (uses default if None)

        Returns:
            RAGOperationResult
        """
        try:
            data = {
                "ids": [doc_id],
                "documents": [content],
                "metadatas": [metadata or {}],
            }

            collection_name = collection or self.collection_name
            logger.debug(f"Adding document to RAG: id={doc_id}, collection={collection_name}")
            self._make_request(
                "POST",
                f"/api/v1/collections/{collection_name}/add",
                json_data=data,
            )

            return RAGOperationResult(
                success=True,
                doc_id=doc_id,
                message="Document added successfully",
            )
        except httpx.HTTPStatusError as e:
            # Log detailed error for HTTP status errors
            response_text = ""
            try:
                response_text = e.response.text
            except Exception:
                pass
            logger.error(
                f"Failed to add document '{doc_id}': HTTP {e.response.status_code} - {response_text}"
            )
            return RAGOperationResult(
                success=False,
                doc_id=doc_id,
                message=f"HTTP {e.response.status_code}: {response_text or str(e)}",
            )
        except httpx.HTTPError as e:
            logger.error(f"Failed to add document '{doc_id}': {e}")
            return RAGOperationResult(
                success=False,
                doc_id=doc_id,
                message=str(e),
            )

    def update_document(
        self,
        doc_id: str,
        content: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        collection: Optional[str] = None,
    ) -> RAGOperationResult:
        """Update a document in the RAG store.
        
        Args:
            doc_id: Document ID to update
            content: New content (None to keep existing)
            metadata: New metadata (None to keep existing)
            collection: Collection name (uses default if None)
            
        Returns:
            RAGOperationResult
        """
        try:
            data = {"ids": [doc_id]}
            
            if content is not None:
                data["documents"] = [content]
            
            if metadata is not None:
                data["metadatas"] = [metadata]
            
            collection_name = collection or self.collection_name
            self._make_request(
                "POST",
                f"/api/v1/collections/{collection_name}/update",
                json_data=data,
            )
            
            return RAGOperationResult(
                success=True,
                doc_id=doc_id,
                message="Document updated successfully",
            )
        except httpx.HTTPError as e:
            logger.error(f"Failed to update document '{doc_id}': {e}")
            return RAGOperationResult(
                success=False,
                doc_id=doc_id,
                message=str(e),
            )

    def upsert_document(
        self,
        doc_id: str,
        content: str,
        metadata: Optional[dict[str, Any]] = None,
        collection: Optional[str] = None,
    ) -> RAGOperationResult:
        """Insert or update a document in the RAG store.

        If the document exists, it will be updated. Otherwise, it will be added.

        Args:
            doc_id: Document ID
            content: Document content
            metadata: Document metadata
            collection: Collection name (uses default if None)

        Returns:
            RAGOperationResult
        """
        # Check if document exists
        existing = self.get_document(doc_id, collection)

        if existing:
            # Update existing document
            logger.debug(f"Document exists, updating: id={doc_id}")
            return self.update_document(doc_id, content, metadata, collection)
        else:
            # Add new document
            logger.debug(f"Document does not exist, adding: id={doc_id}")
            return self.add_document(doc_id, content, metadata, collection)

    def delete_document(
        self,
        doc_id: str,
        collection: Optional[str] = None,
    ) -> RAGOperationResult:
        """Delete a document from the RAG store.
        
        Args:
            doc_id: Document ID to delete
            collection: Collection name (uses default if None)
            
        Returns:
            RAGOperationResult
        """
        try:
            collection_name = collection or self.collection_name
            self._make_request(
                "POST",
                f"/api/v1/collections/{collection_name}/delete",
                json_data={"ids": [doc_id]},
            )
            
            return RAGOperationResult(
                success=True,
                doc_id=doc_id,
                message="Document deleted successfully",
            )
        except httpx.HTTPError as e:
            logger.error(f"Failed to delete document '{doc_id}': {e}")
            return RAGOperationResult(
                success=False,
                doc_id=doc_id,
                message=str(e),
            )

    def get_document(
        self,
        doc_id: str,
        collection: Optional[str] = None,
    ) -> Optional[RAGDocument]:
        """Get a document by ID.
        
        Args:
            doc_id: Document ID
            collection: Collection name (uses default if None)
            
        Returns:
            RAGDocument if found, None otherwise
        """
        try:
            collection_name = collection or self.collection_name
            result = self._make_request(
                "POST",
                f"/api/v1/collections/{collection_name}/get",
                json_data={"ids": [doc_id]},
            )
            
            ids = result.get("ids", [])
            if not ids:
                return None
            
            documents = result.get("documents", [])
            metadatas = result.get("metadatas", [])
            
            return RAGDocument(
                doc_id=ids[0] if ids else doc_id,
                content=documents[0] if documents else "",
                metadata=metadatas[0] if metadatas else {},
            )
        except httpx.HTTPError as e:
            logger.error(f"Failed to get document '{doc_id}': {e}")
            return None

    def lookup_document(
        self,
        doc_id: str,
        collection: Optional[str] = None,
    ) -> RAGLookupResult:
        """Read a document by id, telling "not found" apart from a failure.

        Args:
            doc_id: Document ID
            collection: Collection name (uses default if None)

        Returns:
            RAGLookupResult: success=False when the server could not be
            read or its reply does not say; success=True with
            document=None only when the reply is a well-formed empty result.

        "Not found" is an answer, so it is given only when the server
        answered it: a reply without an id list, an id other than the one
        asked for, or a document without its text is a failure, never
        "not found" (a caller deletes on found, and archives the text first).
        The reply's shape is checked whole: an empty ``ids`` with a non-empty
        ``documents`` or ``metadatas``, more than one id, or a ``documents``
        / ``metadatas`` list whose length is not that of ``ids`` is a
        failure too. Pinned by tests/test_rag_client_lookup_document.py::
        test_malformed_reply_is_a_failure_not_not_found.
        """
        if not isinstance(doc_id, str) or not doc_id:
            return RAGLookupResult(success=False, message="document id is empty")
        collection_name = collection or self.collection_name
        try:
            result = self._make_request(
                "POST",
                f"/api/v1/collections/{collection_name}/get",
                json_data={"ids": [doc_id]},
            )
        except httpx.HTTPError as e:
            logger.error(f"Failed to look up document '{doc_id}': {e}")
            return RAGLookupResult(success=False, message=str(e))
        except ValueError as e:  # the body is not JSON
            logger.error(f"Unreadable reply looking up document '{doc_id}': {e}")
            return RAGLookupResult(success=False, message=f"reply is not JSON: {e}")

        ids = result.get("ids") if isinstance(result, dict) else None
        if not isinstance(ids, list):
            return RAGLookupResult(
                # fixed text: the reply may carry a document's content
                success=False, message="reply has no id list"
            )
        documents = result.get("documents")
        metadatas = result.get("metadatas")
        if not ids:
            for name, value in (("documents", documents), ("metadatas", metadatas)):
                if value is not None and value != []:
                    return RAGLookupResult(
                        success=False,
                        message=f"reply has no id but a non-empty {name} list",
                    )
            return RAGLookupResult(success=True, document=None)
        if len(ids) != 1:
            return RAGLookupResult(
                success=False, message=f"asked for one id, reply has {len(ids)}"
            )
        if ids[0] != doc_id:
            return RAGLookupResult(
                success=False, message=f"asked for {doc_id!r}, reply is for another id"
            )
        if (
            not isinstance(documents, list)
            or len(documents) != 1
            or not isinstance(documents[0], str)
        ):
            return RAGLookupResult(
                success=False, message=f"reply has no text for {doc_id!r}"
            )
        if metadatas is None:
            metadata = None
        elif isinstance(metadatas, list) and len(metadatas) == 1 and (
            metadatas[0] is None or isinstance(metadatas[0], dict)
        ):
            metadata = metadatas[0]
        else:
            return RAGLookupResult(
                success=False, message=f"reply has malformed metadata for {doc_id!r}"
            )
        return RAGLookupResult(
            success=True,
            document=RAGDocument(
                doc_id=doc_id,
                content=documents[0],
                metadata=metadata if isinstance(metadata, dict) else {},
            ),
        )

    # ===================
    # Search Operations
    # ===================

    def search(
        self,
        query: str,
        n_results: int = 10,
        where: Optional[dict[str, Any]] = None,
        collection: Optional[str] = None,
    ) -> RAGSearchResult:
        """Search for documents using semantic similarity.
        
        Args:
            query: Search query (will be embedded)
            n_results: Maximum number of results
            where: Metadata filter (ChromaDB where clause)
            collection: Collection name (uses default if None)
            
        Returns:
            RAGSearchResult
        """
        try:
            data = {
                "query_texts": [query],
                "n_results": n_results,
            }
            
            if where:
                data["where"] = where
            
            collection_name = collection or self.collection_name
            result = self._make_request(
                "POST",
                f"/api/v1/collections/{collection_name}/query",
                json_data=data,
            )
            
            # Parse results
            documents = []
            ids = result.get("ids", [[]])[0]
            contents = result.get("documents", [[]])[0]
            metadatas = result.get("metadatas", [[]])[0]
            distances = result.get("distances", [[]])[0]
            
            for i, doc_id in enumerate(ids):
                # Convert distance to similarity score (assuming L2 distance)
                # Lower distance = higher similarity
                distance = distances[i] if i < len(distances) else 0
                score = 1.0 / (1.0 + distance)  # Convert to 0-1 range
                
                documents.append(RAGDocument(
                    doc_id=doc_id,
                    content=contents[i] if i < len(contents) else "",
                    metadata=metadatas[i] if i < len(metadatas) else {},
                    score=score,
                ))
            
            return RAGSearchResult(
                success=True,
                documents=documents,
                total_count=len(documents),
                message="Search completed successfully",
            )
        except httpx.HTTPError as e:
            logger.error(f"Failed to search: {e}")
            return RAGSearchResult(
                success=False,
                message=str(e),
            )

    def search_by_metadata(
        self,
        where: dict[str, Any],
        n_results: int = 100,
        collection: Optional[str] = None,
    ) -> RAGSearchResult:
        """Search for documents by metadata filter only.
        
        Args:
            where: Metadata filter (ChromaDB where clause)
            n_results: Maximum number of results
            collection: Collection name (uses default if None)
            
        Returns:
            RAGSearchResult
        """
        try:
            collection_name = collection or self.collection_name
            result = self._make_request(
                "POST",
                f"/api/v1/collections/{collection_name}/get",
                json_data={
                    "where": where,
                    "limit": n_results,
                },
            )
            
            documents = []
            ids = result.get("ids", [])
            contents = result.get("documents", [])
            metadatas = result.get("metadatas", [])
            
            for i, doc_id in enumerate(ids):
                documents.append(RAGDocument(
                    doc_id=doc_id,
                    content=contents[i] if i < len(contents) else "",
                    metadata=metadatas[i] if i < len(metadatas) else {},
                    score=1.0,  # No semantic search, all matches are equal
                ))
            
            return RAGSearchResult(
                success=True,
                documents=documents,
                total_count=len(documents),
                message="Search completed successfully",
            )
        except httpx.HTTPError as e:
            logger.error(f"Failed to search by metadata: {e}")
            return RAGSearchResult(
                success=False,
                message=str(e),
            )

    # ===========================
    # Project Config Operations
    # ===========================

    def save_project_config(
        self,
        project_id: str,
        name: str,
        description: str,
        config_data: dict[str, Any],
    ) -> RAGOperationResult:
        """Save a project configuration.
        
        Args:
            project_id: Project identifier
            name: Project display name
            description: Project description
            config_data: Full configuration data
            
        Returns:
            RAGOperationResult
        """
        doc_id = f"project:{project_id}"
        content = f"{name} - {description}"
        
        metadata = {
            "type": "project_config",
            "project_id": project_id,
            "name": name,
            "description": description,
            "updated_at": datetime.now().isoformat(),
            **config_data,
        }

        # Use upsert to handle both new and existing projects
        return self.upsert_document(doc_id, content, metadata)

    def get_project_config(self, project_id: str) -> Optional[RAGDocument]:
        """Get a project configuration.
        
        Args:
            project_id: Project identifier
            
        Returns:
            RAGDocument if found, None otherwise
        """
        return self.get_document(f"project:{project_id}")

    def list_projects(self) -> list[RAGDocument]:
        """List all project configurations.
        
        Returns:
            List of project config documents
        """
        result = self.search_by_metadata(
            where={"type": {"$eq": "project_config"}},
            n_results=100,
        )
        
        return result.documents if result.success else []

    def find_similar_projects(
        self,
        name: str,
        description: str,
        threshold: float = 0.7,
        exclude_project_id: Optional[str] = None,
    ) -> list[RAGDocument]:
        """Find projects similar to the given name/description.
        
        Args:
            name: Project name
            description: Project description
            threshold: Minimum similarity score (0.0-1.0)
            exclude_project_id: Project ID to exclude from results
            
        Returns:
            List of similar project documents
        """
        query = f"{name} {description}".strip()
        
        result = self.search(
            query=query,
            n_results=10,
            where={"type": {"$eq": "project_config"}},
        )
        
        if not result.success:
            return []
        
        # Filter by threshold and exclude self
        similar = []
        for doc in result.documents:
            if doc.score < threshold:
                continue
            
            doc_project_id = doc.metadata.get("project_id", "")
            if exclude_project_id and doc_project_id == exclude_project_id:
                continue
            
            similar.append(doc)
        
        return similar

    def delete_project_config(self, project_id: str) -> RAGOperationResult:
        """Delete a project configuration.
        
        Args:
            project_id: Project identifier
            
        Returns:
            RAGOperationResult
        """
        return self.delete_document(f"project:{project_id}")

    # =======================
    # Knowledge Operations
    # =======================

    def add_knowledge(
        self,
        content: str,
        category: str,
        tags: list[str],
        project: Optional[str] = None,
        source: Optional[str] = None,
    ) -> RAGOperationResult:
        """Add a knowledge entry.
        
        Args:
            content: Knowledge content
            category: Category (問題解決/技術Tips/etc.)
            tags: Search tags
            project: Related project (None for general knowledge)
            source: Information source
            
        Returns:
            RAGOperationResult
        """
        doc_id = _new_knowledge_id()
        
        metadata = {
            "type": "knowledge",
            "category": category,
            "tags": tags,
            "project": project or "",
            "source": source or "",
            "created_at": datetime.now().isoformat(),
        }
        
        return self.add_document(doc_id, content, metadata)

    def search_knowledge(
        self,
        query: str,
        category: Optional[str] = None,
        project: Optional[str] = None,
        tags: Optional[list[str]] = None,
        n_results: int = 5,
        exclude_categories: Optional[Iterable[str]] = None,
    ) -> RAGSearchResult:
        """Search for knowledge entries.

        Args:
            query: Search query
            category: Filter by category
            project: Filter by project (None includes general)
            tags: Filter by tags (AND condition)
            n_results: Maximum results
            exclude_categories: Categories to leave out (see
                ``_normalize_excludes``). Applied in the where clause, and
                again after the search in case the RAG server drops the
                ``$nin`` clause; the second pass keeps excluded entries out
                but cannot restore the result count (pinned by
                ``tests/test_rag_client_knowledge_where.py::test_post_filter_drops_excluded_even_if_server_ignores_nin``).

        Returns:
            RAGSearchResult
        """
        # Note: We don't filter by type="knowledge" because older data
        # added directly to RAG server may not have the type field.
        # Instead, we exclude project_config in post-filtering.
        # Normalized here as well as in KnowledgeTools: RAGClient is an
        # entry point of its own (called directly by measurement scripts).
        # When KnowledgeTools calls, this second pass builds an equal tuple
        # again; _knowledge_where takes the result as it is.
        excludes = _normalize_excludes(exclude_categories)
        where = _knowledge_where(category, project, excludes)

        # Note: Tag filtering with AND condition is complex in ChromaDB
        # We'll filter in Python after the search
        # Request more results to account for post-filtering
        needs_post_filter = tags is not None
        multiplier = 3 if needs_post_filter else 2  # Extra buffer for project_config exclusion

        result = self.search(
            query=query,
            n_results=n_results * multiplier,
            where=where,
        )

        if not result.success:
            return result

        # Post-filter: exclude project_config documents
        result.documents = [
            doc for doc in result.documents
            if doc.metadata.get("type") != "project_config"
        ]

        # Post-filter: the same exclusion as the where clause. A missing or
        # empty category never matches, since "" is never in ``excludes``
        # (tests/test_rag_client_knowledge_where.py::
        # test_post_filter_drops_excluded_even_if_server_ignores_nin).
        if excludes:
            result.documents = [
                doc for doc in result.documents
                if doc.metadata.get("category") not in excludes
            ]

        # Filter by tags if specified
        if tags:
            filtered = []
            for doc in result.documents:
                doc_tags = doc.metadata.get("tags", [])
                if all(tag in doc_tags for tag in tags):
                    filtered.append(doc)
                    if len(filtered) >= n_results:
                        break

            result.documents = filtered
        else:
            # Limit to n_results
            result.documents = result.documents[:n_results]

        result.total_count = len(result.documents)

        return result

    # =======================
    # Catalog Operations
    # =======================

    def add_catalog_entry(
        self,
        doc_id: str,
        name: str,
        doc_type: str,
        project: str,
        phase_task: str,
        metadata: dict[str, Any],
        content: str = "",
    ) -> RAGOperationResult:
        """Add a catalog entry.

        Args:
            doc_id: Document ID
            name: Document name
            doc_type: Document type (設計書/実装手順書/etc.)
            project: Project ID
            phase_task: Phase-Task identifier
            metadata: Additional metadata
            content: Document body text for RAG indexing

        Returns:
            RAGOperationResult
        """
        catalog_id = f"catalog:{project}:{doc_id}"
        content = content if content else f"{name} {doc_type} {phase_task}"
        
        full_metadata = {
            "type": "catalog",
            "doc_id": doc_id,
            "name": name,
            "doc_type": doc_type,
            "project": project,
            "phase_task": phase_task,
            "updated_at": datetime.now().isoformat(),
            **metadata,
        }
        
        return self.add_document(catalog_id, content, full_metadata)

    def search_catalog(
        self,
        query: str,
        project: Optional[str] = None,
        doc_type: Optional[str] = None,
        phase_task: Optional[str] = None,
        n_results: int = 10,
    ) -> RAGSearchResult:
        """Search the catalog.
        
        Args:
            query: Search query
            project: Filter by project
            doc_type: Filter by document type
            phase_task: Filter by phase-task
            n_results: Maximum results
            
        Returns:
            RAGSearchResult
        """
        where: dict[str, Any] = {"type": {"$eq": "catalog"}}
        
        if project:
            where["project"] = {"$eq": project}
        
        if doc_type:
            where["doc_type"] = {"$eq": doc_type}
        
        if phase_task:
            where["phase_task"] = {"$eq": phase_task}
        
        return self.search(
            query=query,
            n_results=n_results,
            where=where,
        )

    def delete_catalog_entries_by_project(self, project: str) -> int:
        """Delete all catalog entries for a project.

        Args:
            project: Project ID

        Returns:
            Number of entries deleted
        """
        result = self.search_by_metadata(
            where={
                "type": {"$eq": "catalog"},
                "project": {"$eq": project},
            },
            n_results=1000,
        )

        count = 0
        for doc in result.documents:
            if self.delete_document(doc.doc_id).success:
                count += 1

        return count

    def get_catalog_entry(
        self,
        doc_id: str,
        project: str,
    ) -> Optional[RAGDocument]:
        """Get a catalog entry by document ID and project.

        Args:
            doc_id: Document ID
            project: Project ID

        Returns:
            RAGDocument if found, None otherwise
        """
        catalog_id = f"catalog:{project}:{doc_id}"
        return self.get_document(catalog_id)

    def delete_catalog_entry(
        self,
        doc_id: str,
        project: str,
    ) -> RAGOperationResult:
        """Delete a catalog entry by document ID and project.

        Args:
            doc_id: Document ID
            project: Project ID

        Returns:
            RAGOperationResult
        """
        catalog_id = f"catalog:{project}:{doc_id}"
        return self.delete_document(catalog_id)

    def delete_knowledge_by_doc_id(
        self,
        doc_id: str,
        project: Optional[str] = None,
    ) -> int:
        """Delete knowledge entries associated with a document ID.

        Args:
            doc_id: Document ID to find related knowledge
            project: Optional project filter

        Returns:
            Number of knowledge entries deleted
        """
        # Build where clause
        where: dict[str, Any] = {
            "type": {"$eq": "knowledge"},
            "doc_id": {"$eq": doc_id},
        }
        if project:
            where["project"] = {"$eq": project}

        result = self.search_by_metadata(
            where=where,
            n_results=1000,
        )

        count = 0
        for doc in result.documents:
            if self.delete_document(doc.doc_id).success:
                count += 1

        return count

    # ===========================
    # Document Type Operations
    # ===========================

    def _ensure_document_types_collection(self) -> bool:
        """Ensure the document types collection exists.

        Returns:
            True if collection exists or was created, False on error.
        """
        try:
            response = self._client.get(
                f"{self.base_url}/api/v1/collections/{DOCUMENT_TYPES_COLLECTION}",
            )
            if response.status_code == 200:
                return True
            elif response.status_code == 404:
                # Create the collection
                create_response = self._client.post(
                    f"{self.base_url}/api/v1/collections",
                    json={"name": DOCUMENT_TYPES_COLLECTION},
                )
                if create_response.status_code in (200, 201):
                    logger.info(f"Created collection '{DOCUMENT_TYPES_COLLECTION}'")
                    return True
                logger.warning(
                    f"Failed to create {DOCUMENT_TYPES_COLLECTION} collection: "
                    f"{create_response.status_code}"
                )
                return False
            return False
        except Exception as e:
            logger.warning(f"Could not verify/create document types collection: {e}")
            return False

    def save_document_type(
        self,
        type_id: str,
        name: str,
        description: str,
        folder_name: str,
        folder_ids: Optional[dict[str, str]] = None,
    ) -> RAGOperationResult:
        """Save a document type to RAG for semantic search.

        The content is constructed from type_id, name, and description to enable
        semantic matching across languages (e.g., "api_spec" matches "API仕様").

        Args:
            type_id: Unique document type ID (e.g., "api_spec")
            name: Display name (e.g., "API仕様書")
            description: Description of the document type
            folder_name: Folder name in Google Drive
            folder_ids: Mapping of project_id to folder_id for cached folder IDs

        Returns:
            RAGOperationResult
        """
        if not self._ensure_document_types_collection():
            return RAGOperationResult(
                success=False,
                doc_id=f"doctype:{type_id}",
                message="Document types collection not available",
            )

        doc_id = f"doctype:{type_id}"
        # Combine all searchable text for embedding
        content = f"{type_id} {name} {description}".strip()

        metadata = {
            "type_id": type_id,
            "name": name,
            "description": description,
            "folder_name": folder_name,
            "folder_ids": folder_ids or {},
            "updated_at": datetime.now().isoformat(),
        }

        return self.upsert_document(
            doc_id=doc_id,
            content=content,
            metadata=metadata,
            collection=DOCUMENT_TYPES_COLLECTION,
        )

    def find_similar_document_types(
        self,
        query: str,
        threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
        limit: int = 5,
    ) -> list[RAGDocument]:
        """Find document types semantically similar to the query.

        Uses BGE-M3 embeddings for multilingual semantic matching.
        For example, "api仕様" can match "api_spec".

        Args:
            query: Search query (can be type_id, name, or description in any language)
            threshold: Minimum similarity score (0.0-1.0), default 0.75
            limit: Maximum number of results

        Returns:
            List of matching RAGDocument objects, sorted by similarity (highest first).
            Each document's metadata contains: type_id, name, description, folder_name.
        """
        if not self._available:
            logger.warning("RAG not available, cannot search document types")
            return []

        if not self._ensure_document_types_collection():
            return []

        result = self.search(
            query=query,
            n_results=limit,
            collection=DOCUMENT_TYPES_COLLECTION,
        )

        if not result.success:
            logger.warning(f"Document type search failed: {result.message}")
            return []

        # Filter by threshold AND valid type_id metadata
        # Only include documents that have a type_id in their metadata
        # This filters out regular documents that may have been accidentally
        # added to the document_types collection
        matches = [
            doc for doc in result.documents
            if doc.score >= threshold and doc.metadata.get("type_id")
        ]

        logger.debug(
            f"Document type search for '{query}': "
            f"{len(matches)} matches above threshold {threshold}"
        )

        return matches

    def delete_document_type_from_rag(self, type_id: str) -> RAGOperationResult:
        """Delete a document type from RAG.

        Args:
            type_id: Document type ID to delete

        Returns:
            RAGOperationResult
        """
        doc_id = f"doctype:{type_id}"
        return self.delete_document(doc_id, collection=DOCUMENT_TYPES_COLLECTION)

    def sync_document_types(
        self,
        types: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Sync document types from JSON storage to RAG.

        This is typically called on startup to ensure RAG has all registered types.

        Args:
            types: List of document type dicts with keys:
                   type_id, name, description, folder_name

        Returns:
            Dict with sync statistics:
            - synced: Number successfully synced
            - failed: Number that failed
            - errors: List of error messages
        """
        if not self._available:
            return {
                "synced": 0,
                "failed": len(types),
                "errors": ["RAG server not available"],
            }

        if not self._ensure_document_types_collection():
            return {
                "synced": 0,
                "failed": len(types),
                "errors": ["Could not create document types collection"],
            }

        synced = 0
        failed = 0
        errors = []

        for type_data in types:
            type_id = type_data.get("type_id", "")
            if not type_id:
                errors.append("Missing type_id in document type data")
                failed += 1
                continue

            result = self.save_document_type(
                type_id=type_id,
                name=type_data.get("name", type_id),
                description=type_data.get("description", ""),
                folder_name=type_data.get("folder_name", ""),
            )

            if result.success:
                synced += 1
            else:
                failed += 1
                errors.append(f"{type_id}: {result.message}")

        logger.info(f"Synced document types to RAG: {synced} succeeded, {failed} failed")

        return {
            "synced": synced,
            "failed": failed,
            "errors": errors,
        }
