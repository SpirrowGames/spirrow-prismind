"""Document storage backend interface.

Phase 1 of the Spirrow documentation infrastructure (see
``platform:docs-infrastructure-design`` §6.1) puts a seam between
``DocumentTools`` and the place documents physically live, so the backend
can move from Google Drive/Docs to a Git-synced filesystem on
sg-ai-server-01 without touching the catalog, Sheets, or RAG paths.

Two implementations sit behind this interface:

- :class:`~.google_document_store.GoogleDocumentStore` -- the existing
  Drive/Docs behaviour, moved here unchanged. This is the rollback path.
- :class:`~.filesystem_document_store.FilesystemDocumentStore` -- Markdown
  files with YAML frontmatter under ``/srv/docs/<repo>/docs/...``.

The style follows ``MemoryBackend`` in :mod:`.memory_client`: an ABC with
``@abstractmethod``, not a ``typing.Protocol``. The design sketch wrote
``Protocol``/``BaseModel``; the codebase has no pydantic models and uses
ABCs for its one existing backend seam, so the handoff brief's "same
style as MemoryBackend" wins over the sketch's pseudo-code.
"""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from .wiki_update import MISSING

__all__ = [
    "DocumentStore",
    "DocumentStoreError",
    "DocumentNotFound",
    "DocumentAlreadyExists",
    "RevisionMismatch",
    "ConditionalWriteUnsupported",
    "UnsupportedDocumentFormat",
    "InternalFieldProtected",
    "ConcurrentExternalEdit",
    "StoredDoc",
    "WikiUpdateResult",
    "slugify",
]


class DocumentStoreError(Exception):
    """Base class for document store failures."""


class DocumentNotFound(DocumentStoreError):
    """No document exists for the given ``doc_id``."""

    def __init__(self, doc_id: str):
        self.doc_id = doc_id
        super().__init__(f"Document not found: {doc_id}")


class DocumentAlreadyExists(DocumentStoreError):
    """``create`` found the name taken: nothing was created or overwritten."""

    def __init__(self, path: str):
        self.path = path
        super().__init__(f"Document already exists: {path}")


class RevisionMismatch(DocumentStoreError):
    """A conditional write saw a revision other than ``expected_revision``.

    Nothing was written. ``current_revision`` is the revision the store
    observed at the comparison that failed; ``None`` if the store could not
    compute one.
    """

    def __init__(
        self,
        doc_id: str,
        expected_revision: str,
        current_revision: Optional[str],
    ):
        self.doc_id = doc_id
        self.expected_revision = expected_revision
        self.current_revision = current_revision
        super().__init__(
            f"Revision mismatch for '{doc_id}': expected "
            f"{expected_revision}, found {current_revision}"
        )


class ConditionalWriteUnsupported(DocumentStoreError):
    """The store cannot honour ``expected_revision`` / ``frontmatter``.

    Raised before anything is written. ``GoogleDocumentStore`` raises it:
    it has no revision over the bytes it stores and no frontmatter.
    """

    def __init__(self, doc_id: str, what: str):
        self.doc_id = doc_id
        self.what = what
        super().__init__(
            f"Document '{doc_id}': this store does not support {what}"
        )


class UnsupportedDocumentFormat(DocumentStoreError):
    """The stored document is not text this store can rewrite.

    Raised instead of performing a partial write. ``GoogleDocumentStore``
    raises it for Google-native non-Doc types (Sheets, Slides, ...), which
    the Docs API rejects with HTTP 400. Callers turn it into a user-facing
    message; the important property is that nothing was written.
    """

    def __init__(self, doc_id: str, mime_type: str):
        self.doc_id = doc_id
        self.mime_type = mime_type
        super().__init__(
            f"Document '{doc_id}' has unsupported mimeType '{mime_type}'"
        )


class InternalFieldProtected(DocumentStoreError):
    """A normal save tried to set, change or remove a Prismind-only field.

    The fields are ``sources``, ``ingested`` and ``prismind_idempotency``
    (``wiki_update.INTERNAL_FIELDS``). Only ``update_wiki_page`` changes
    them; a normal save that omits them keeps them, and one that repeats
    the stored value exactly (type included) is accepted and keeps the
    stored value. Nothing was written (thread
    T-prismind-idempotent-atomic-update, msg-869 §5 / msg-871 R7; pinned
    by ``tests/test_wiki_update.py::TestNormalSaveKeepsInternalFields``).
    """

    def __init__(self, doc_id: str, field_name: str, why: str):
        self.doc_id = doc_id
        self.field_name = field_name
        super().__init__(
            f"Document '{doc_id}': '{field_name}' is kept by Prismind and "
            f"cannot be {why} by a normal save"
        )


class ConcurrentExternalEdit(DocumentStoreError):
    """An unconditional write saw the bytes change between its two reads.

    Raised only for a document that carries a ``current`` idempotency
    record, whose materialisation must come from the bytes actually being
    replaced (msg-875 R4'''). Nothing was written (pinned by
    ``tests/test_wiki_update.py::TestConcurrentExternalEdit``).
    """

    def __init__(self, doc_id: str):
        self.doc_id = doc_id
        super().__init__(
            f"Document '{doc_id}' changed on disk while it was being written; "
            "nothing was written, retry"
        )


@dataclass
class WikiUpdateResult:
    """The outcome of decisions 3-6 of ``update_wiki_page`` (msg-867).

    ``status`` is one of ``applied``, ``already_applied``,
    ``idempotency_conflict``, ``prior_producer_write_exists``,
    ``prior_sources_exist``, ``revision_mismatch``.

    - ``applied``: ``revision`` is the revision after the write.
    - ``already_applied``: ``revision`` is the revision the key was applied
      at, or ``None`` with ``applied_revision_status ==
      "unknown_after_unmanaged_edit"`` when an unmanaged edit made it
      unknowable (msg-873 R5').
    - ``revision_mismatch``: ``current_revision`` is what the store saw.
    """

    status: str
    revision: Optional[str] = None
    applied_revision_status: Optional[str] = None
    current_revision: Optional[str] = None


@dataclass
class StoredDoc:
    """A document as the backing store sees it.

    ``doc_id`` is the store's own identifier: a Drive fileId for
    ``GoogleDocumentStore``, a frontmatter ``id`` (e.g.
    ``platform:docs-infrastructure-design``) for the filesystem store.
    Callers treat it as opaque.
    """

    doc_id: str
    title: str
    body: str
    url: str
    mime_type: str
    path: Optional[str] = None  # filesystem store only; None for Google
    frontmatter: dict[str, Any] = field(default_factory=dict)
    # ``"sha256:" + hex`` of the file's raw bytes on disk, computed from the
    # same bytes ``body`` and ``frontmatter`` were decoded from. Filesystem
    # store only; always None for Google.
    revision: Optional[str] = None


_SLUG_STRIP = re.compile(r"[^\w\s-]", re.UNICODE)
_SLUG_SPACES = re.compile(r"[\s_]+", re.UNICODE)


def slugify(name: str) -> str:
    """Turn a document name into a filesystem-safe slug.

    Unicode word characters are kept, so Japanese titles survive intact
    (``"設計書 v0.1"`` -> ``"設計書-v01"``) rather than collapsing to an
    empty string the way an ASCII-only slugifier would.
    """
    slug = _SLUG_STRIP.sub("", name).strip()
    slug = _SLUG_SPACES.sub("-", slug)
    slug = slug.strip("-")
    return slug or "untitled"


class DocumentStore(ABC):
    """Where document bodies are created, read, written, moved, deleted.

    Deliberately *not* in scope (these stay on their current path in
    Phase 1 and move in Phase 1.5): the RAG catalog, the Sheets catalog,
    ``list_documents``, ``search_catalog``, progress/session/knowledge
    tools, and project setup.
    """

    @abstractmethod
    def create(
        self,
        *,
        project_id: str,
        folder_path: str,
        name: str,
        content: str,
        frontmatter: Optional[dict[str, Any]] = None,
    ) -> StoredDoc:
        """Create a document and return it.

        Args:
            project_id: Project identifier. The store resolves this to its
                own container (Drive root folder / repository directory).
            folder_path: Slash-separated logical folder, e.g.
                ``"設計/詳細設計"``. Empty means the project root.
            name: Human-readable document name.
            content: Body text. May be empty.
            frontmatter: Structured metadata. Stores that have nowhere to
                put it (Google) ignore it.

        Raises:
            DocumentStoreError: creation failed; nothing was left behind.
        """
        ...

    @abstractmethod
    def read(self, doc_id: str) -> StoredDoc:
        """Fetch a document by id.

        Raises:
            DocumentNotFound: no such document.
        """
        ...

    @abstractmethod
    def write(
        self,
        doc_id: str,
        content: Optional[str],
        *,
        append: bool = False,
        expected_revision: Optional[str] = None,
        frontmatter: Optional[dict[str, Any]] = None,
    ) -> Optional[str]:
        """Replace (or append to) a document's body, keeping its id.

        Args:
            content: New body (or text to append). ``None`` keeps the body.
            expected_revision: When given, the write is conditional: it
                fails with :class:`RevisionMismatch` and writes nothing if
                the document's revision is not this value.
            frontmatter: When given, replaces the frontmatter wholesale.

        Returns:
            The revision of the bytes written, or ``None`` for a store
            without revisions.

        Raises:
            DocumentNotFound: no such document.
            UnsupportedDocumentFormat: the document is not rewritable text.
                Nothing was written.
            RevisionMismatch: conditional write lost. Nothing was written.
            ConditionalWriteUnsupported: the store cannot honour
                ``expected_revision`` / ``frontmatter``. Nothing was written.
        """
        ...

    def apply_wiki_update(
        self,
        doc_id: str,
        *,
        expected_revision: Any,
        idempotency_key: Any,
        content: Any,
        sources_upsert: Any,
        expect_no_prior_producer_write: Any,
        producer: Any = MISSING,
    ) -> WikiUpdateResult:
        """Decisions 2-6 of ``update_wiki_page`` in one atomic write.

        Only the filesystem store implements it. This default refuses with
        :class:`ConditionalWriteUnsupported` before anything is read or
        written, as the Google store refuses ``expected_revision``
        (msg-869 §2).
        """
        raise ConditionalWriteUnsupported(doc_id, "update_wiki_page")

    @abstractmethod
    def move(self, doc_id: str, *, project_id: str, folder_path: str) -> str:
        """Move a document to another logical folder.

        Returns:
            The document id after the move. Both current backends keep the
            id stable, but callers should use the returned value.
        """
        ...

    @abstractmethod
    def delete(self, doc_id: str, *, permanent: bool = False) -> None:
        """Delete a document.

        The default is the store's reversible delete (Drive trash /
        ``status: archived`` frontmatter). ``permanent=True`` destroys it.
        """
        ...

    @abstractmethod
    def scan(self, project_id: Optional[str] = None) -> list[StoredDoc]:
        """Enumerate documents, for rebuilding the catalog.

        Args:
            project_id: Restrict to one project; ``None`` means every
                project the store knows about.
        """
        ...

    @abstractmethod
    def ensure_folder(self, *, project_id: str, folder_path: str) -> bool:
        """Make sure a logical folder exists.

        Returns:
            True if this call created it, False if it already existed.
        """
        ...
