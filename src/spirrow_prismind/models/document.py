"""Document-related data models."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


@dataclass
class DocumentType:
    """Custom document type definition."""

    type_id: str  # e.g., "meeting_notes"
    name: str  # e.g., "議事録"
    folder_name: str  # Folder name in Google Drive
    folder_ids: dict[str, str] = field(default_factory=dict)  # {project_id: folder_id}
    template_doc_id: str = ""  # Optional Google Docs template ID
    description: str = ""
    fields: list[str] = field(default_factory=list)  # Custom metadata fields
    is_global: bool = False  # True for global types, False for project-specific

    def get_folder_id(self, project_id: str) -> Optional[str]:
        """Get the folder ID for a project.

        Args:
            project_id: Project identifier

        Returns:
            Folder ID if found, None otherwise
        """
        return self.folder_ids.get(project_id)

    def set_folder_id(self, project_id: str, folder_id: str) -> None:
        """Set the folder ID for a project.

        Args:
            project_id: Project identifier
            folder_id: Google Drive folder ID
        """
        self.folder_ids[project_id] = folder_id

    def to_dict(self) -> dict:
        """Convert to dictionary for storage."""
        return {
            "type_id": self.type_id,
            "name": self.name,
            "folder_name": self.folder_name,
            "folder_ids": self.folder_ids,
            "template_doc_id": self.template_doc_id,
            "description": self.description,
            "fields": self.fields,
            "is_global": self.is_global,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DocumentType":
        """Create from dictionary."""
        # Support both is_global and legacy is_builtin
        is_global = data.get("is_global", data.get("is_builtin", False))
        return cls(
            type_id=data.get("type_id", ""),
            name=data.get("name", ""),
            folder_name=data.get("folder_name", ""),
            folder_ids=data.get("folder_ids", {}),
            template_doc_id=data.get("template_doc_id", ""),
            description=data.get("description", ""),
            fields=data.get("fields", []),
            is_global=is_global,
        )


@dataclass
class ListDocumentTypesResult:
    """Result of listing document types."""

    success: bool
    document_types: list[DocumentType] = field(default_factory=list)
    message: str = ""


@dataclass
class RegisterDocumentTypeResult:
    """Result of registering a document type."""

    success: bool
    type_id: str = ""
    name: str = ""
    folder_created: bool = False
    message: str = ""


@dataclass
class DeleteDocumentTypeResult:
    """Result of deleting a document type."""

    success: bool
    type_id: str = ""
    message: str = ""


@dataclass
class DocReference:
    """Reference to a document in the catalog."""

    name: str
    doc_id: str
    reason: str = ""


@dataclass
class Document:
    """Full document content."""

    doc_id: str
    name: str
    doc_type: str  # 設計書/実装手順書/etc
    content: str
    source: str  # Google Docs / RAG
    metadata: dict = field(default_factory=dict)
    # Revision of the bytes the content was read from (filesystem store);
    # None where the store has no revisions (Google).
    revision: Optional[str] = None


@dataclass
class DocumentResult:
    """Result of getting a document."""

    found: bool
    document: Optional[Document] = None
    candidates: list[DocReference] = field(default_factory=list)
    message: str = ""


@dataclass
class CreateDocumentResult:
    """Result of creating a document."""

    success: bool
    doc_id: str = ""
    name: str = ""
    doc_type: str = ""  # The specified doc_type
    doc_url: str = ""
    source: str = ""
    catalog_registered: bool = False
    unknown_doc_type: bool = False  # True if doc_type was not registered
    message: str = ""
    revision: Optional[str] = None  # revision of the bytes published
    already_exists: bool = False  # True if the name was already taken


@dataclass
class UpdateDocumentResult:
    """Result of updating a document."""

    success: bool
    doc_id: str = ""
    updated_fields: list[str] = field(default_factory=list)
    message: str = ""
    revision: Optional[str] = None  # revision after the write, if any
    conflict: bool = False  # expected_revision did not match
    current_revision: Optional[str] = None  # revision seen on conflict


@dataclass
class DeleteDocumentResult:
    """Result of deleting a document."""

    success: bool
    doc_id: str = ""
    project: str = ""
    catalog_deleted: bool = False  # RAG catalog entry deleted
    sheet_row_deleted: bool = False  # Sheets catalog row deleted
    drive_file_deleted: bool = False  # Drive file deleted
    knowledge_deleted_count: int = 0  # Number of knowledge entries deleted
    message: str = ""


@dataclass
class DocumentSummary:
    """Summary of a document for listing."""

    doc_id: str
    name: str
    doc_type: str
    phase_task: str = ""
    feature: str = ""
    source: str = ""
    url: str = ""
    updated_at: str = ""


@dataclass
class ListDocumentsResult:
    """Result of listing documents."""

    success: bool
    documents: list[DocumentSummary] = field(default_factory=list)
    total_count: int = 0
    offset: int = 0
    limit: int = 50
    message: str = ""
