"""Session-related data models."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from .document import DocReference


@dataclass(frozen=True)
class SessionPartition:
    """The resolved ``(user, author, thread)`` a session call acts on.

    Built once per call by ``SessionTools._resolve_partition``; the store key
    and the ``partition`` echo in tool responses are both made from it, never
    from the raw tool arguments.
    """

    user: str
    author: str
    thread: str

    def to_dict(self) -> dict[str, str]:
        return {"user": self.user, "author": self.author, "thread": self.thread}


# ``thread_state`` values of a start_session called with a thread.
THREAD_STATE_FOUND = "found"
THREAD_STATE_NONE = "none"
THREAD_STATE_UNREAD = "unread"


@dataclass
class SessionContext:
    """Context returned when starting a session."""

    # Basic info
    project: str
    project_name: str
    user: str
    started_at: datetime

    # Progress state (from MCP Memory Server)
    current_phase: str
    current_task: str
    last_completed: str
    blockers: list[str] = field(default_factory=list)

    # Recommended documents
    recommended_docs: list[DocReference] = field(default_factory=list)

    # Notes from last session
    notes: str = ""

    # Handoff information from previous session
    last_summary: str = ""
    next_action: str = ""

    # Context-author partition this context belongs to ("" = default/legacy)
    author: str = ""

    # Thread partition ("" = not called with a thread). ``thread_state``,
    # ``unread_reason`` and ``resolved`` are only set when the call carried a
    # thread: ``thread_state`` is found / none / unread; ``unread_reason`` and
    # ``resolved`` are set for unread. ``partition`` is set whenever the
    # session key was read (legacy and threaded; not on an early exit).
    thread: str = ""
    thread_state: Optional[str] = None
    partition: Optional[SessionPartition] = None
    unread_reason: str = ""
    resolved: Optional[dict[str, str]] = None


@dataclass
class SessionState:
    """State saved to MCP Memory Server.

    ``embodiment`` (ADR-2026-05-29-12) is the self-declared runtime form of
    the calling agent at the moment of the latest checkpoint / resume.
    """

    project: str
    user: str
    current_phase: str
    current_task: str
    last_completed: str
    blockers: list[str] = field(default_factory=list)
    notes: str = ""
    last_summary: str = ""
    next_action: str = ""
    author: str = ""
    updated_at: datetime = field(default_factory=datetime.now)
    embodiment: Optional[str] = None

    def to_dict(self) -> dict:
        """Convert to dictionary for storage."""
        return {
            "project": self.project,
            "user": self.user,
            "author": self.author,
            "current_phase": self.current_phase,
            "current_task": self.current_task,
            "last_completed": self.last_completed,
            "blockers": self.blockers,
            "notes": self.notes,
            "last_summary": self.last_summary,
            "next_action": self.next_action,
            "updated_at": self.updated_at.isoformat(),
            "embodiment": self.embodiment,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SessionState":
        """Create from dictionary."""
        updated_at = data.get("updated_at")
        if isinstance(updated_at, str):
            updated_at = datetime.fromisoformat(updated_at)
        elif updated_at is None:
            updated_at = datetime.now()

        return cls(
            project=data.get("project", ""),
            user=data.get("user", ""),
            current_phase=data.get("current_phase", ""),
            current_task=data.get("current_task", ""),
            last_completed=data.get("last_completed", ""),
            blockers=data.get("blockers", []),
            notes=data.get("notes", ""),
            last_summary=data.get("last_summary", ""),
            next_action=data.get("next_action", ""),
            author=data.get("author", ""),
            updated_at=updated_at,
            embodiment=data.get("embodiment"),
        )


@dataclass
class EndSessionResult:
    """Result of ending a session."""

    success: bool
    session_duration: timedelta = field(default_factory=lambda: timedelta(0))
    saved_to: list[str] = field(default_factory=list)
    message: str = ""
    # Set whenever the call got as far as building its session key
    # (legacy and threaded); unset on an early exit.
    partition: Optional[SessionPartition] = None


@dataclass
class SaveSessionResult:
    """Result of saving a session."""

    success: bool
    saved_to: list[str] = field(default_factory=list)
    message: str = ""
    # Set whenever the call got as far as building its session key
    # (legacy and threaded); unset on an early exit.
    partition: Optional[SessionPartition] = None


@dataclass
class SessionInfo:
    """Summary information about a session."""

    project: str
    user: str
    author: str = ""
    current_phase: str = ""
    current_task: str = ""
    last_completed: str = ""
    blockers: list[str] = field(default_factory=list)
    last_summary: str = ""
    next_action: str = ""
    updated_at: Optional[datetime] = None
    thread: str = ""  # "" for legacy (author-level) records


@dataclass
class ListSessionsResult:
    """Result of listing sessions."""

    success: bool
    sessions: list[SessionInfo] = field(default_factory=list)
    total_count: int = 0
    message: str = ""


@dataclass
class DeleteSessionResult:
    """Result of deleting a session."""

    success: bool
    project: str = ""
    user: str = ""
    message: str = ""


@dataclass
class IdentityInfo:
    """Identity record attached to a context author when one is registered.

    Shape locked by msg-002 §1.1 / msg-005 D-5 (α) on
    T-magickit-identity-extension, revised by ADR-2026-05-29-12 on
    T-embodiment-self-declared. ``embodiment`` was removed from the
    identity in G1 (spirrow-prismind T-adr12-g1-identity-embodiment-removal);
    it is self-declared at runtime on ``SessionState`` instead.
    """

    identity_name: str = ""
    user: str = ""
    allowed_roles: list[str] = field(default_factory=list)
    independence_class: str = ""
    persona_description: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict:
        """Serialize for API response.

        Carries no ``embodiment`` key for any identity (human or AI);
        pinned by
        ``tests/test_session_tools.py::TestUpsertIdentity::test_human_identity_response_omits_embodiment``.
        """
        return {
            "identity_name": self.identity_name,
            "user": self.user,
            "allowed_roles": list(self.allowed_roles),
            "independence_class": self.independence_class,
            "persona_description": self.persona_description,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class ContextAuthor:
    """A distinct context author that has saved state for a project."""

    author: str = ""
    user: str = ""
    current_phase: str = ""
    current_task: str = ""
    updated_at: Optional[datetime] = None
    identity: Optional[IdentityInfo] = None
    # The identity name ``author`` resolves to under ``user`` (ADR-11
    # resolver), or None when it does not resolve or ``author`` is empty.
    # ``identity`` is joined on this same name.
    canonical_author: Optional[str] = None
    # None (resolved, or empty author), "not_found" or "collision".
    unresolved_reason: Optional[str] = None
    # The record this entry was taken from: "" = the author-level record,
    # anything else = the thread whose record it is (the newest save per
    # (user, author) wins, whichever namespace it is in). Pinned by
    # tests/test_session_thread_partition.py::TestListContextAuthorsThread.
    thread: str = ""


@dataclass
class ContextAuthorsResult:
    """Result of listing the context authors saved for a project."""

    success: bool
    project: str = ""
    authors: list[ContextAuthor] = field(default_factory=list)
    total_count: int = 0
    message: str = ""


@dataclass
class UpsertIdentityResult:
    """Result of upsert_identity.

    ``error`` is a machine-readable refusal code, empty unless a check in
    ``SessionTools.upsert_identity`` names one (``invalid_allowed_roles``,
    ``human_role_grant_not_allowed``).
    """

    success: bool
    identity: Optional[IdentityInfo] = None
    created: bool = False
    message: str = ""
    error: str = ""


@dataclass
class ListIdentitiesResult:
    """Result of list_identities: the names under the configured owner.

    ``success=False`` means a failure was detected, and then
    ``identity_names`` is empty; a detected failure never yields a partial
    list. Completeness depends on the backend's listing: a successful but
    truncated listing, or a write during the listing, is not detected
    (``MemoryClient.list_identities_strict``). ``success=True`` with no
    names means the backend lists none.
    """

    success: bool
    identity_names: list[str] = field(default_factory=list)
    message: str = ""


@dataclass
class GetIdentityResult:
    """Result of get_identity (single identity lookup by name).

    ``found`` is the load-bearing field and is deliberately separate from
    ``success``: Magickit's role × allowed_roles gate must distinguish
    "this identity is not registered" (``success=True, found=False`` ->
    legacy skip, the post is allowed) from "the lookup itself failed"
    (``success=False`` -> the gate could not run, so the post must not
    silently proceed as if it had). Collapsing the two into
    ``identity is None`` would make an outage indistinguishable from a
    permissive verdict.
    """

    success: bool
    found: bool = False
    identity: Optional[IdentityInfo] = None
    message: str = ""
