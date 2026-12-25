"""Spirrow-Prismind MCP Server."""

import asyncio
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple, Optional

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolResult,
    ListToolsResult,
    TextContent,
    Tool,
)

from .config import load_config
from .integrations import (
    DocumentStore,
    FilesystemDocumentStore,
    GoogleDocsClient,
    GoogleDocumentStore,
    GoogleDriveClient,
    GoogleSheetsClient,
    MemoryClient,
    RAGClient,
)
from .integrations.doc_links import ALL_CHECKS, DEFAULT_STALE_AFTER_DAYS
from .integrations.lexora_rerank import LexoraReranker
from .tools import (
    CatalogTools,
    DocumentTools,
    KnowledgeTools,
    ProgressTools,
    ProjectTools,
    SessionTools,
    SetupTools,
)
from .call_auth import (
    LEGACY_CONSUMES_USER,
    LEGACY_REQUIRES_USER,
    LEGACY_SELECTS_USER,
    LEGACY_IGNORES_USER,
    LEGACY_USER,
    MODE_LEGACY,
    MODE_STDIO,
    USER_SCOPED,
    PRODUCER_ID,
    CallAuth,
    UserAuthError,
    build_inventory,
    unscoped,
    user_scoped,
)
from .partition_resolver import PartitionNotFoundError, normalize_author
from .integrations.memory_client import (
    EMBODIMENT_VALUES,
    EmbodimentValueError,
    validate_embodiment,
)
from .tools.session_tools import SessionPartitionError, validate_explicit_user
from .principal_socket import (
    PRINCIPAL_META_KEY,
    PRINCIPAL_SOCKET_DIR,
    PRINCIPAL_SOCKET_PATH,
    open_principal_listener,
    resolve_production_identity,
)
from .transport import ToolWorkerMonitor, parse_args, serve_sse

logger = logging.getLogger(__name__)


def _partition_error_response(e: Exception) -> dict:
    """Turn a refused session partition into the tool's error response.

    Both kinds are raised before any session key is read or written. A bad
    ``(author, thread)`` shape (``SessionPartitionError``) answers
    ``success: False`` with ``error``. An author that does not resolve to one
    registered identity (``PartitionNotFoundError``, ADR-2026-05-29-11) also
    carries ``error_kind: "partition_not_found"`` and ``candidates``, plus
    ``collisions`` when the input was ambiguous. Neither carries
    ``thread_state`` or ``partition``. A declared ``embodiment`` outside
    ``EMBODIMENT_VALUES`` (``EmbodimentValueError``) answers the same
    ``success: False`` / ``error`` shape, pinned by
    ``tests/test_session_embodiment_values.py::TestUnknownValuesRefused``.
    Pinned by
    ``tests/test_session_thread_partition.py::TestT14RejectedThreadInputs``
    (store untouched) and ``::TestT16UnknownAuthorRejected`` /
    ``::TestT17NormalisationCollisionRejected`` /
    ``::TestT20AliasCollisionAndMissingTarget`` (no session key touched).
    """
    response: dict[str, Any] = {"success": False, "error": str(e)}
    if isinstance(e, PartitionNotFoundError):
        response["error_kind"] = "partition_not_found"
        response["candidates"] = list(e.candidates)
        if e.collisions:
            response["collisions"] = list(e.collisions)
    return response


def principal_call_auth(meta: Any) -> CallAuth:
    """The CallAuth of one call on the principal socket, from its ``_meta``.

    The principal is ``_meta["prismind/principal_user"]``, which Magickit
    builds from its own authentication of the caller. Tool arguments never
    supply it. A missing ``_meta``, a missing key or a value that is not a
    non-blank string gives a CallAuth with no principal, and every
    ``user_scoped`` call is then refused with ``principal_required``.
    Pinned by ``tests/test_principal_auth.py::TestPrincipalCallAuth``.
    """
    extra = getattr(meta, "model_extra", None) or {}
    return CallAuth.uds(extra.get(PRINCIPAL_META_KEY))


class UserSelection(NamedTuple):
    """What ``_effective_user`` decided for one ``user_scoped`` call.

    ``user`` is the user the handler acts for (``None``: the handler's
    default). ``require_user`` and ``user_from_caller`` are set only on the
    legacy network app for the four F1 session tools
    (T-prismind-forward-caller-user, PR #49): ``require_user`` is the
    caller's ``user`` that a session write checks but never selects, and
    ``user_from_caller`` tells ``SessionTools.start_session`` that ``user``
    came from an MCP caller.
    """

    user: Optional[str]
    require_user: Optional[str] = None
    user_from_caller: bool = False


def _effective_user(tool: str, args: dict, auth: CallAuth) -> UserSelection:
    """The user a ``user_scoped`` call acts for. The only reader of ``args["user"]``.

    That this is the only reader is pinned by
    ``tests/test_call_auth.py::TestClassificationCoverage::test_only_effective_user_reads_user_argument``.

    With a principal (stdio: the configured ``user_name``; the principal
    socket: the principal Magickit asserted, ``principal_call_auth``) one rule
    applies
    to every ``user_scoped`` tool: an absent or ``null`` ``user`` means the
    principal; a non-string, ``""`` or whitespace-only value raises
    ``invalid_user``; a value whose ADR-11 normalised form
    (``normalize_author``) differs from the principal's raises
    ``user_mismatch``; an alias with the same form acts as the principal.
    Pinned by ``tests/test_call_auth.py::TestStdioResolver``.

    On stdio with no usable configured ``user_name`` (``principal`` is
    ``None``) every ``user_scoped`` call raises ``principal_required``.
    Pinned by ``tests/test_call_auth.py::TestStdioWithoutPrincipal``.
    On the principal socket with no usable asserted principal every
    ``user_scoped`` call raises ``principal_required`` too. Pinned by
    ``tests/test_principal_auth.py::TestDispatchOnPrincipalSocket``.

    On the network app (``unauthenticated-legacy``) the tool's frozen base
    behaviour applies (``LEGACY_USER``): the caller's ``user`` is passed on,
    or ``None`` so the handler's default applies. Pinned against the base
    revision by ``tests/test_legacy_user_frozen.py``. The four F1 session
    tools follow F1's rules there instead (the follow-up thread's "base with
    #49" rule, msg-524): ``start_session`` reads the partition of the
    caller's ``user`` (``LEGACY_SELECTS_USER``), and the three session
    writes keep the default partition and refuse a ``user`` that differs
    from it (``LEGACY_REQUIRES_USER``). An explicit JSON ``null`` raises
    ``SessionPartitionError`` for both. Pinned by
    ``tests/test_session_forward_user.py`` (legacy CallAuth throughout).
    With a principal, F1 does not apply: those four tools follow the
    uniform rule above like every other ``user_scoped`` tool. Pinned by
    ``tests/test_session_forward_user.py::TestPrincipalPathsIgnoreF1``.

    A legacy ``delete_knowledge`` (the one deliberate exception to the
    ``LEGACY_USER`` freeze) writes one WARNING record, ``delete_knowledge.unauthenticated-legacy``,
    on this module's logger before the deletion runs. It lives in this legacy
    branch so it goes away with the legacy mode in Phase 2b. Pinned by
    ``tests/test_delete_knowledge_restoration.py::TestLegacyNoPrincipal::test_deletes_by_id_and_logs``.
    """
    if auth.mode == MODE_LEGACY:
        kind = LEGACY_USER.get(tool)
        if tool == "delete_knowledge":
            logger.warning(
                "delete_knowledge.unauthenticated-legacy: no principal on the "
                "legacy TCP/SSE app; deleting knowledge_id=%r by ID only",
                args.get("knowledge_id"),
            )
        if kind == LEGACY_CONSUMES_USER:
            return UserSelection(args.get("user"))
        if kind == LEGACY_IGNORES_USER:
            return UserSelection(None)
        if kind in (LEGACY_SELECTS_USER, LEGACY_REQUIRES_USER):
            # F1 tells omission from JSON null: a missing field is None (the
            # server resolves the user as before); an explicit null is
            # refused, not collapsed into omission. Any other value is passed
            # as sent and validated by the session tools before any store
            # access (validate_explicit_user). Pinned by
            # tests/test_session_forward_user.py::TestU3StartSessionRejectsInvalidUser.
            explicit = None
            if "user" in args:
                explicit = args["user"]
                if explicit is None:
                    validate_explicit_user(None)  # always raises
            if kind == LEGACY_SELECTS_USER:
                return UserSelection(explicit, user_from_caller=True)
            return UserSelection(None, require_user=explicit)
        raise UserAuthError(
            "principal_required", f"{tool} has no legacy behaviour recorded"
        )
    if auth.principal is None:
        raise UserAuthError(
            "principal_required",
            (
                f"{tool} needs a caller, and no user_name is configured"
                if auth.mode == MODE_STDIO
                else f"{tool} needs a caller, and this call asserts no principal"
            ),
        )

    if args.get("user") is None:
        return UserSelection(auth.principal)
    value = args["user"]
    if not isinstance(value, str) or not value.strip():
        raise UserAuthError(
            "invalid_user", f"user must be a non-empty string (got {value!r})"
        )
    if normalize_author(value) != normalize_author(auth.principal):
        raise UserAuthError(
            "user_mismatch",
            f"user {value!r} is not the caller this call is authenticated as",
        )
    return UserSelection(auth.principal)


def _with_partition(result: Any, response: dict) -> dict:
    """Add ``partition`` to a save-type response.

    The echo is the ``SessionPartition`` the tool resolved and built its store
    key from (``result.partition``), never the raw tool arguments. It is set
    for legacy and threaded calls alike once the key was built; an early
    exit leaves it unset.
    """
    if result.partition is not None:
        response["partition"] = result.partition.to_dict()
    return response

# Tools that must never overlap a catalog rebuild. A rebuild deletes a
# project's whole RAG catalog and re-adds it one document at a time, which
# takes minutes, so in that window:
# - a search or a read sees only part of the catalog;
# - a create or delete is undone, because the rebuild scanned the store
#   before it and its delete/re-add lands after it;
# - project configs, which the rebuild reads to map a project to its
#   repository, must not change under it (the document type tools rewrite
#   them too).
# Everything else may run while a rebuild is in progress. The one catalog
# reader left out on purpose is start_session: its recommended documents may
# be incomplete during a rebuild, which is better than holding it for minutes.
_CATALOG_TOOLS = frozenset({
    "sync_catalog",
    "search_catalog",
    "get_document",
    "list_documents",
    "create_document",
    "update_document",
    "delete_document",
    "register_document_type",
    "delete_document_type",
    "setup_project",
    "update_project",
    "delete_project",
    "sync_projects_from_drive",
})

# Tool definitions
# Every tool is wrapped in ``user_scoped(...)`` or ``unscoped(...)``
# (call_auth.py): a ``user_scoped`` tool selects a user per call through
# ``_effective_user``; an ``unscoped`` one never reads ``user``.
# ``TOOL_USER_SCOPE`` maps each tool name to its classification.
TOOLS, TOOL_USER_SCOPE = build_inventory([
    # Setup Wizard
    unscoped(Tool(
        name="get_setup_status",
        description="Get the configuration status of Spirrow-Prismind. Shows required and optional settings with their configured/unconfigured state.",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    )),
    unscoped(Tool(
        name="configure",
        description="Update Spirrow-Prismind configuration. Writes settings to config.toml.",
        inputSchema={
            "type": "object",
            "properties": {
                "setting": {
                    "type": "string",
                    "description": "Setting name (e.g., google.credentials_path, services.memory_server_url, session.user_name)",
                },
                "value": {
                    "type": "string",
                    "description": "Setting value",
                },
            },
            "required": ["setting", "value"],
        },
    )),
    unscoped(Tool(
        name="check_services_status",
        description="Check connection status of RAG and Memory servers. Verifies server availability and collection/schema auto-creation status. Use detailed=true for protocol, latency, and other detailed info.",
        inputSchema={
            "type": "object",
            "properties": {
                "detailed": {
                    "type": "boolean",
                    "description": "Get detailed info (protocol, latency_ms, last_checked)",
                    "default": False,
                },
            },
        },
    )),
    unscoped(Tool(
        name="get_connection_info",
        description="Get current connection information. Shows connection status, latency, and version info for Memory Server, RAG Server, and Google services.",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    )),
    unscoped(Tool(
        name="export_server_config",
        description="Export server configuration for team sharing. Outputs in TOML format excluding sensitive information (paths).",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    )),
    unscoped(Tool(
        name="import_server_config",
        description="Import shared server configuration. Validates settings and reports any errors.",
        inputSchema={
            "type": "object",
            "properties": {
                "config": {
                    "type": "string",
                    "description": "Configuration content in TOML format",
                },
            },
            "required": ["config"],
        },
    )),
    # Session Management
    user_scoped(Tool(
        name="start_session",
        description="Start a session and load saved state. Uses current project if project is not specified. Specify 'author' to restore a specific context-author/role partition. Optionally declare 'embodiment' (ADR-2026-05-29-12 self-declared runtime form); it is validated against the allowed values but not recorded by start_session (declare it on end_session / save_session / update_session_progress to record it).",
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
                "author": {
                    "type": "string",
                    "description": "Context author/role partition to restore (omit for the default context)",
                },
                "thread": {
                    "type": "string",
                    "description": "Thread partition under 'author' (omit for the author-level context). Requires 'author'; must not be whitespace only or contain ':'.",
                },
                "embodiment": {
                    "type": ["string", "null"],
                    "enum": [*EMBODIMENT_VALUES, None],
                    "description": "Self-declared runtime form (ADR-2026-05-29-12). Optional; validated but not recorded by start_session.",
                },
                "user": {
                    "type": "string",
                    "description": "On the network app without a principal: user partition to read (omit for the server default); affects this call only and is not remembered for later save/end/progress calls, which always write under the server-resolved user; must be a non-empty string that is not whitespace only and does not contain ':'. With a principal (stdio, principal socket): must name the principal or is refused with user_mismatch.",
                },
            },
        },
    )),
    user_scoped(Tool(
        name="end_session",
        description="End the session and save state. Uses current project if project is not specified. Optionally declare 'embodiment' to record on the saved SessionState.",
        inputSchema={
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "Work summary for this session",
                },
                "next_action": {
                    "type": "string",
                    "description": "Next action to take",
                },
                "blockers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of blockers (obstacles)",
                },
                "notes": {
                    "type": "string",
                    "description": "Notes for the next session",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
                "author": {
                    "type": "string",
                    "description": "Context author/role partition (omit for the default context)",
                },
                "thread": {
                    "type": "string",
                    "description": "Thread partition under 'author' (omit for the author-level context). Requires 'author'; must not be whitespace only or contain ':'.",
                },
                "embodiment": {
                    "type": ["string", "null"],
                    "enum": [*EMBODIMENT_VALUES, None],
                    "description": "Self-declared runtime form (ADR-2026-05-29-12). Optional.",
                },
            },
        },
    )),
    user_scoped(Tool(
        name="save_session",
        description="Save session state without ending the session. Uses current project if project is not specified. Optionally declare 'embodiment' to record on SessionState.",
        inputSchema={
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "Work summary",
                },
                "next_action": {
                    "type": "string",
                    "description": "Next action to take",
                },
                "blockers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of blockers",
                },
                "notes": {
                    "type": "string",
                    "description": "Notes",
                },
                "current_phase": {
                    "type": "string",
                    "description": "Current phase",
                },
                "current_task": {
                    "type": "string",
                    "description": "Current task",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
                "author": {
                    "type": "string",
                    "description": "Context author/role partition (omit for the default context)",
                },
                "thread": {
                    "type": "string",
                    "description": "Thread partition under 'author' (omit for the author-level context). Requires 'author'; must not be whitespace only or contain ':'.",
                },
                "embodiment": {
                    "type": ["string", "null"],
                    "enum": [*EMBODIMENT_VALUES, None],
                    "description": "Self-declared runtime form (ADR-2026-05-29-12). Optional.",
                },
            },
        },
    )),
    user_scoped(Tool(
        name="update_session_progress",
        description="Update session progress (phase, task, blockers). Uses current project if project is not specified. Optionally declare 'embodiment' to record on SessionState.",
        inputSchema={
            "type": "object",
            "properties": {
                "current_phase": {
                    "type": "string",
                    "description": "Current phase",
                },
                "current_task": {
                    "type": "string",
                    "description": "Current task",
                },
                "completed_task": {
                    "type": "string",
                    "description": "Just completed task",
                },
                "blockers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of blockers",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
                "author": {
                    "type": "string",
                    "description": "Context author/role partition (omit for the default context)",
                },
                "thread": {
                    "type": "string",
                    "description": "Thread partition under 'author' (omit for the author-level context). Requires 'author'; must not be whitespace only or contain ':'.",
                },
                "embodiment": {
                    "type": ["string", "null"],
                    "enum": [*EMBODIMENT_VALUES, None],
                    "description": "Self-declared runtime form (ADR-2026-05-29-12). Optional.",
                },
            },
        },
    )),
    user_scoped(Tool(
        name="list_sessions",
        description="List all saved sessions. Can filter by project or user.",
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Filter by project ID (omit for all projects)",
                },
                "user": {
                    "type": "string",
                    "description": "Filter by user ID (uses current user if omitted)",
                },
            },
        },
    )),
    user_scoped(Tool(
        name="delete_session",
        description="Delete a saved session state for a project.",
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Project ID of the session to delete",
                },
                "user": {
                    "type": "string",
                    "description": "User ID (uses current user if omitted)",
                },
                "author": {
                    "type": "string",
                    "description": "Context author/role partition to delete (omit for the default context)",
                },
                "thread": {
                    "type": "string",
                    "description": "Thread partition under 'author' (omit for the author-level context). Requires 'author'; must not be whitespace only or contain ':'.",
                },
            },
            "required": ["project"],
        },
    )),
    user_scoped(Tool(
        # The reachability note in this description is pinned by
        # tests/test_session_thread_partition.py::TestListContextAuthorsResolution::test_listed_variant_is_not_reachable_through_its_canonical_name.
        name="list_context_authors",
        description="List the distinct context authors/roles that have saved session state for a project. Use this to avoid creating duplicate contexts from naming variations and to check whether your own author's context already exists. Each entry carries an 'identity' object (or null) joined from the cross-project identity record (see upsert_identity), so callers see allowed_roles without a second lookup. The author is resolved to its registered identity (ADR-2026-05-29-11: normalised spelling or explicit alias); 'canonical_author' is that name (null when unresolved), the identity is joined on it, and 'unresolved_reason' is null, 'not_found' or 'collision'. Spelling variants stay separate entries. A resolved canonical_author does not mean the listed state is reachable under that name: session tools read only the key built from the canonical name, so an entry stored under another spelling (e.g. 'bohr' when 'Bohr' is registered) is listed with canonical_author 'Bohr' but is not returned by start_session for either spelling.",
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Project ID to inspect",
                },
                "user": {
                    "type": "string",
                    "description": "Optional user filter (omit for all users on the project)",
                },
            },
            "required": ["project"],
        },
    )),
    user_scoped(Tool(
        name="get_identity",
        description=(
            "Look up ONE identity record by name (cross-project, read-only). "
            "Use this -- not list_context_authors -- when you need a specific actor's "
            "allowed_roles / independence_class. list_context_authors is project-scoped "
            "and enumerates saved session state, so an identity that is registered but "
            "has never checkpointed in that project is absent from its output; treating "
            "that absence as 'unregistered' would silently skip Magickit's role x "
            "allowed_roles check. Response distinguishes 'not registered' "
            "(success=true, found=false) from 'lookup failed' (success=false) so callers "
            "can fail closed on the latter."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "identity_name": {
                    "type": "string",
                    "description": "Stable identity slug (e.g. 'Einstein'). Same value as SessionState.author / upsert_identity.",
                },
                "user": {
                    "type": "string",
                    "description": "Owning user. Omit to use the configured user_name -- the same fallback upsert_identity applies, so a record written without an explicit user is readable without one.",
                },
            },
            "required": ["identity_name"],
        },
    )),
    # unscoped: the owner is always the configured user_name and the tool
    # never reads ``user``. A call that carries a ``user`` key at all (any
    # value, "" and null included) is refused in dispatch before the store is
    # read (tests/test_list_identities.py::TestListIdentitiesDispatch::test_user_key_is_refused_before_any_read).
    unscoped(Tool(
        name="list_identities",
        description=(
            "List the names of the identity records saved under the configured "
            "user_name (read-only, cross-project). Returns "
            "{success: true, identities: [{identity_name}, ...]}: names only, sorted, "
            "each once -- use get_identity for a record's fields. Takes no "
            "arguments; passing `user` is refused. success=false (no identities "
            "key) means a failure was detected (listing, a record read, an "
            "invalid record or a key of another owner); no partial list is "
            "returned for a detected failure. Completeness depends on the "
            "memory backend's listing: a successful but truncated listing, or "
            "a write during the listing, is not detected. success=true with an "
            "empty list means the backend lists none."
        ),
        inputSchema={
            "type": "object",
            "properties": {},
        },
    )),
    user_scoped(Tool(
        name="upsert_identity",
        description=(
            "Create or update an identity record (cross-project actor declaration). "
            "Identity records persist allowed_roles / independence_class / "
            "persona_description in a key space separate from session state "
            "(prismind:identity:{user}:{identity_name}), realizing ADR-2026-05-27-09 D-3's "
            "persona-continuity gate at the API level. identity_name is the same string "
            "SessionState.author uses; list_context_authors joins the identity record onto "
            "each author entry so callers see allowed_roles in one round-trip. "
            "independence_class is required on every upsert (re-declared, not preserved) -- "
            "this is the '書き忘れ不能' guarantee. allowed_roles is required unless "
            "keep_allowed_roles=True. persona_description defaults to preserve-on-omit. "
            "Before writing, the name is checked against the user's identity set as read "
            "at that moment: a name that would collide with a registered identity after "
            "normalisation (case / whitespace / '_' / '-') or through an explicit alias is "
            "refused (success=false, nothing written), and a different spelling never "
            "updates the existing record. This check is best-effort, not atomic: two "
            "concurrent registrations of colliding names can both pass it and both be "
            "written (atomic creation is tracked separately); the resolver then refuses "
            "the ambiguous name rather than picking one. "
            "The identity record has no embodiment field (removed in ADR-2026-05-29-12 "
            "step (iii) G1); the runtime form is self-declared on session state. A "
            "non-null embodiment argument is refused and nothing is written. "
            "Available on every transport, the network one included. "
            "Granting the role 'human' to an identity whose ADR-11 normalized name "
            "is not 'human' (so 'Human' or ' HUMAN ' count as 'human') is always "
            "refused; a call that reaches role validation gets "
            "human_role_grant_not_allowed, and one refused by an earlier check "
            "(embodiment, allowed_roles type, keep_allowed_roles conflict) gets "
            "that check's refusal instead."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "identity_name": {
                    "type": "string",
                    "description": "Stable identity slug (e.g. 'Heisenberg'). Same value as SessionState.author.",
                },
                "independence_class": {
                    "type": "string",
                    "enum": ["main-chain", "independent", "human", "machine"],
                    "description": "Actor's gating class for ADR-09 D-3. Required on every upsert. 'machine' = non-scale kind for harness code that carries an utterance rather than producing judgment (spirrow-mindwire T-role-null-must-become-impossible msg-1706 §2); semantic pairing with allowed_roles is a client-side rule (Prismind does not own the role vocabulary).",
                },
                "allowed_roles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Roles this identity may assume (e.g. ['proposer', 'reviewer']). Required unless keep_allowed_roles=True. An empty list [] is a legal explicit declaration of 'no allowed roles' (distinct from preserve -- use keep_allowed_roles=True for that). Magickit enforces; Prismind only persists.",
                },
                "keep_allowed_roles": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, preserve the existing allowed_roles list. Mutually exclusive with allowed_roles. Only valid when the identity already exists.",
                },
                "persona_description": {
                    "type": "string",
                    "description": "Optional human-readable persona note. Omit to preserve the existing value.",
                },
                "user": {
                    "type": "string",
                    "description": "Owning user (defaults to the configured user_name).",
                },
            },
            "required": ["identity_name", "independence_class"],
        },
    )),
    # Project Management
    unscoped(Tool(
        name="setup_project",
        description="Set up a new project. If spreadsheet_id and root_folder_id are omitted, automatically creates them under the projects_folder_id configured in config.toml.",
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Project ID (alphanumeric)",
                },
                "name": {
                    "type": "string",
                    "description": "Project display name",
                },
                "spreadsheet_id": {
                    "type": "string",
                    "description": "Google Sheets ID (auto-created if omitted)",
                },
                "root_folder_id": {
                    "type": "string",
                    "description": "Google Drive root folder ID (auto-created if omitted)",
                },
                "description": {
                    "type": "string",
                    "description": "Project description",
                },
                "create_sheets": {
                    "type": "boolean",
                    "description": "Auto-create sheets",
                    "default": True,
                },
                "create_folders": {
                    "type": "boolean",
                    "description": "Auto-create folders",
                    "default": True,
                },
                "force": {
                    "type": "boolean",
                    "description": "Skip confirmation and force create",
                    "default": False,
                },
            },
            "required": ["project", "name"],
        },
    )),
    unscoped(Tool(
        name="switch_project",
        description="Switch to a different project.",
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Target project ID to switch to",
                },
            },
            "required": ["project"],
        },
    )),
    unscoped(Tool(
        name="list_projects",
        description="Get a list of registered projects.",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    )),
    unscoped(Tool(
        name="update_project",
        description="Update project settings.",
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Project ID",
                },
                "name": {
                    "type": "string",
                    "description": "New display name",
                },
                "description": {
                    "type": "string",
                    "description": "New description",
                },
                "spreadsheet_id": {
                    "type": "string",
                    "description": "New Spreadsheet ID",
                },
                "root_folder_id": {
                    "type": "string",
                    "description": "New root folder ID",
                },
                "status": {
                    "type": "string",
                    "description": "Project status (active, archived, etc.)",
                },
                "categories": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Project categories list",
                },
                "phases": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Project phases list",
                },
                "template": {
                    "type": "string",
                    "description": "Template type (game, mcp-server, web-app, etc.)",
                },
            },
            "required": ["project"],
        },
    )),
    unscoped(Tool(
        name="delete_project",
        description="Delete project settings. Optionally delete the Google Drive folder as well.",
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Project ID",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "Delete confirmation (true to execute deletion)",
                    "default": False,
                },
                "delete_drive_folder": {
                    "type": "boolean",
                    "description": "If true, permanently delete the Google Drive folder (cannot be undone)",
                    "default": False,
                },
            },
            "required": ["project"],
        },
    )),
    unscoped(Tool(
        name="sync_projects_from_drive",
        description="Sync folder list under projects_folder_id in Google Drive with RAG. Uses Drive as master to add/remove projects.",
        inputSchema={
            "type": "object",
            "properties": {
                "dry_run": {
                    "type": "boolean",
                    "description": "If true, only report differences without making actual changes",
                    "default": False,
                },
            },
        },
    )),
    # Document Operations
    unscoped(Tool(
        name="get_document",
        description="Search and retrieve a document.",
        inputSchema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query",
                },
                "doc_id": {
                    "type": "string",
                    "description": "Document ID (direct specification)",
                },
                "doc_type": {
                    "type": "string",
                    "description": "Document type filter",
                },
                "phase_task": {
                    "type": "string",
                    "description": "Phase-task filter (e.g., P4-T01)",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
            },
        },
    )),
    unscoped(Tool(
        name="create_document",
        description="Create a new document and register it in the catalog.",
        inputSchema={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Document name",
                },
                "doc_type": {
                    "type": "string",
                    "description": "Document type (design_doc/implementation_guide/etc.)",
                },
                "content": {
                    "type": "string",
                    "description": "Document content",
                },
                "phase_task": {
                    "type": "string",
                    "description": "Phase-task (e.g., P4-T01)",
                },
                "feature": {
                    "type": "string",
                    "description": "Feature name",
                },
                "keywords": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Search keywords",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
            },
            "required": ["name", "doc_type", "content", "phase_task"],
        },
    )),
    unscoped(Tool(
        name="update_document",
        description="Update a document.",
        inputSchema={
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "Document ID",
                },
                "content": {
                    "type": "string",
                    "description": "New content",
                },
                "append": {
                    "type": "boolean",
                    "description": "Append mode (false to replace)",
                    "default": False,
                },
                "doc_type": {
                    "type": "string",
                    "description": "New document type (moves to corresponding folder)",
                },
                "phase_task": {
                    "type": "string",
                    "description": "New phase-task value",
                },
                "feature": {
                    "type": "string",
                    "description": "New feature value",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
                "expected_revision": {
                    "type": "string",
                    "description": (
                        "Conditional write: the revision from get_document. "
                        "If the document's revision differs, nothing is "
                        "written and conflict=true is returned. Requires "
                        "content or frontmatter (a metadata-only request is "
                        "rejected), and cannot be combined with doc_type "
                        "(a move)."
                    ),
                },
                "frontmatter": {
                    "type": "object",
                    "description": (
                        "Replace the document's frontmatter wholesale "
                        "(filesystem store). The id cannot be changed."
                    ),
                },
            },
            "required": ["doc_id"],
        },
    )),
    # update_wiki_page (thread T-prismind-idempotent-atomic-update, PR-B
    # msg-1103). No property is typed and none is required, so the
    # low-level server's schema validation lets every call through to the
    # handler: decision 1 (``unauthorized``) is answered before any input
    # check, a missing ``producer`` or a wrongly typed argument included,
    # and ``content: null`` reaches decision 2 (pinned by
    # tests/test_wiki_update.py::TestPublished).
    unscoped(Tool(
        name="update_wiki_page",
        description=(
            "Magickit producer only: write a wiki page's body and sources "
            "in one atomic conditional update with an idempotency key. "
            "Answers status applied / already_applied / idempotency_conflict "
            "/ prior_producer_write_exists / prior_sources_exist / "
            "revision_mismatch / unauthorized / invalid_input / unsupported. "
            "producer is self-declared and must be exactly "
            f"\"{PRODUCER_ID}\"; it does not prove who the caller is."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "producer": {
                    "description": (
                        f"Must be exactly \"{PRODUCER_ID}\". Anything else "
                        "(or nothing) gets status unauthorized."
                    ),
                },
                "doc_id": {"description": "Document ID (non-empty string)"},
                "expected_revision": {
                    "description": "The revision from get_document (non-empty string)",
                },
                "idempotency_key": {
                    "description": "Idempotency key, scoped to doc_id (non-empty string)",
                },
                "content": {
                    "description": (
                        "New body (string). Omit the key to keep the body; "
                        "null is an input error, never 'delete the body'."
                    ),
                },
                "sources_upsert": {
                    "description": (
                        "Sources to add or change (list of mappings with "
                        "key and kind). Do not send ingested."
                    ),
                },
                "expect_no_prior_producer_write": {
                    "description": "Optional boolean; send true on the first write only",
                },
            },
        },
    )),
    unscoped(Tool(
        name="delete_document",
        description="Delete a document and its catalog entries. Requires project name to prevent accidental deletion.",
        inputSchema={
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "Document ID to delete",
                },
                "project": {
                    "type": "string",
                    "description": "Project name (required for safety)",
                },
                "delete_drive_file": {
                    "type": "boolean",
                    "description": "If true, also delete the Google Drive file",
                    "default": False,
                },
                "soft_delete": {
                    "type": "boolean",
                    "description": "If true, move to trash. If false, permanently delete.",
                    "default": True,
                },
            },
            "required": ["doc_id", "project"],
        },
    )),
    unscoped(Tool(
        name="list_documents",
        description="List documents in a project with filtering and pagination.",
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
                "doc_type": {
                    "type": "string",
                    "description": "Filter by document type",
                },
                "phase_task": {
                    "type": "string",
                    "description": "Filter by phase-task",
                },
                "feature": {
                    "type": "string",
                    "description": "Filter by feature",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of results",
                    "default": 50,
                },
                "offset": {
                    "type": "integer",
                    "description": "Skip first N results",
                    "default": 0,
                },
                "sort_by": {
                    "type": "string",
                    "description": "Field to sort by (updated_at, name)",
                    "default": "updated_at",
                },
                "sort_order": {
                    "type": "string",
                    "description": "Sort order (asc, desc)",
                    "default": "desc",
                },
            },
        },
    )),
    # Document Type Management
    unscoped(Tool(
        name="list_document_types",
        description="Get a list of available document types. Returns both global types (shared across projects) and project-specific types. When same type_id exists in both, project type takes precedence.",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    )),
    unscoped(Tool(
        name="register_document_type",
        description="Register a new document type. Use scope='global' for types shared across all projects, or scope='project' for project-specific types.",
        inputSchema={
            "type": "object",
            "properties": {
                "type_id": {
                    "type": "string",
                    "description": "Type ID (alphanumeric and underscore, e.g., meeting_notes)",
                },
                "name": {
                    "type": "string",
                    "description": "Display name (e.g., Meeting Notes)",
                },
                "folder_name": {
                    "type": "string",
                    "description": "Folder name in Google Drive",
                },
                "scope": {
                    "type": "string",
                    "enum": ["global", "project"],
                    "description": "Type scope: 'global' for shared across projects, 'project' for current project only",
                    "default": "global",
                },
                "template_doc_id": {
                    "type": "string",
                    "description": "Google Docs template ID (optional)",
                },
                "description": {
                    "type": "string",
                    "description": "Document type description",
                },
                "fields": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Custom metadata fields",
                },
                "create_folder": {
                    "type": "boolean",
                    "description": "Auto-create folder (only applies to project scope)",
                    "default": True,
                },
            },
            "required": ["type_id", "name", "folder_name"],
        },
    )),
    unscoped(Tool(
        name="delete_document_type",
        description="Delete a document type. Use scope='global' for global types, or scope='project' for project-specific types.",
        inputSchema={
            "type": "object",
            "properties": {
                "type_id": {
                    "type": "string",
                    "description": "Type ID to delete",
                },
                "scope": {
                    "type": "string",
                    "enum": ["global", "project"],
                    "description": "Type scope to delete from: 'global' or 'project'",
                    "default": "global",
                },
            },
            "required": ["type_id"],
        },
    )),
    unscoped(Tool(
        name="find_similar_document_type",
        description="Find a document type semantically similar to the query. Uses RAG-based semantic search (BGE-M3 embeddings) for multilingual matching. For example, 'api仕様' can match 'api_spec'.",
        inputSchema={
            "type": "object",
            "properties": {
                "type_query": {
                    "type": "string",
                    "description": "Search query (type name, ID, or description in any language)",
                },
                "threshold": {
                    "type": "number",
                    "description": "Minimum similarity score (0.0-1.0)",
                    "default": 0.75,
                },
            },
            "required": ["type_query"],
        },
    )),
    # Catalog Operations
    unscoped(Tool(
        name="search_catalog",
        description="Search the document catalog. Uses current project if project is not specified.",
        inputSchema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
                "doc_type": {
                    "type": "string",
                    "description": "Document type filter",
                },
                "phase_task": {
                    "type": "string",
                    "description": "Phase-task filter",
                },
                "feature": {
                    "type": "string",
                    "description": "Feature filter",
                },
                "status": {
                    "type": "string",
                    "description": (
                        "Exact status to match. Omit to get everything except "
                        "archived and superseded; 'all' includes those too."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of results",
                    "default": 10,
                },
            },
        },
    )),
    unscoped(Tool(
        name="sync_catalog",
        description="Sync the catalog from Google Sheets to RAG cache.",
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
            },
        },
    )),
    unscoped(Tool(
        name="check_document_links",
        description=(
            "Read-only lint of links between documents (filesystem backend "
            "only). Reads the files directly, so no sync_catalog is needed; "
            "links resolve across every repository. The links/backlinks in "
            "the catalog are a cache: another project's backlinks stay as of "
            "that project's last sync, while this tool is always current. "
            "It checks link syntax (conventions v1.4 §3.3), link relations "
            "and freshness. On the kind: thread source items of a type: wiki "
            "document that carry decides, and only there, it checks exactly "
            "(invalid_decides / decide_citation_missing): decides is a list "
            "and each element a mapping; each element's msg exists and is a "
            "string; context, when present, is a list (element types are not "
            "checked); the key combination (an element with sha has context "
            "and context_sha, one without sha has neither); sha and "
            "context_sha are exactly sha256: plus 64 lowercase hex digits; "
            "each sN#msg-n in a body (src: ...) is in that item's "
            "decides[].msg or decides[].context (string elements only). Not "
            "checked: any other shape of decides (context element types or "
            "form, the form of a msg value, ...), any other part of sources "
            "(except that, in a type: wiki document, duplicate_source_key "
            "checks whether the string key of mapping items is repeated "
            "within the page; the form of key is not checked), §6.4 (a)/(b)/(d), type values and other frontmatter rules, and "
            "conventions v1.5 as a whole. Zero findings do not guarantee "
            "conformance to §6.2.1 nor to the conventions as a whole."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
                "doc_type": {
                    "type": "string",
                    "description": "Only check documents of this type (exact match)",
                },
                "checks": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(ALL_CHECKS)},
                    "description": (
                        "Checks to run (all if omitted): broken_link = target "
                        "does not exist; dead_link = target archived/superseded; "
                        "orphan = no live document links here; stale = "
                        "last_verified older than stale_after_days; unverified "
                        "= last_verified missing (allowed on a draft wiki page) "
                        "or not a date; "
                        "superseded_active = listed in some supersedes but "
                        "still live; invalid_link = [[...]] in the body, or a "
                        "related/supersedes value, that is not a bare "
                        "conventions v1.4 id; invalid_decides = a decides[] "
                        "structure, key-combination or fingerprint error "
                        "(type: wiki, kind: thread items with decides only); "
                        "decide_citation_missing = a body (src: sN#msg-n) "
                        "whose msg is not in that item's decides[].msg or "
                        "decides[].context; duplicate_source_key = a string "
                        "key used by more than one mapping item of sources "
                        "in a type: wiki page."
                    ),
                },
                "stale_after_days": {
                    "type": "integer",
                    "minimum": 0,
                    "default": DEFAULT_STALE_AFTER_DAYS,
                    "description": "Threshold for the stale check, in days",
                },
            },
        },
    )),
    # Knowledge Operations
    unscoped(Tool(
        name="add_knowledge",
        description="Add a knowledge entry to RAG. Store insights, tips, best practices, and lessons learned.",
        inputSchema={
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "Knowledge content",
                },
                "category": {
                    "type": "string",
                    "description": "Category (problem_solving/tech_tips/best_practices/pitfalls/design_patterns/other)",
                },
                "project": {
                    "type": "string",
                    "description": "Related project (omit for general knowledge)",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Search tags",
                },
                "source": {
                    "type": "string",
                    "description": "Information source",
                },
            },
            "required": ["content", "category"],
        },
    )),
    unscoped(Tool(
        name="search_knowledge",
        description="Search knowledge entries. Find relevant insights, tips, and lessons learned.",
        inputSchema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query",
                },
                "category": {
                    "type": "string",
                    "description": "Category filter",
                },
                "project": {
                    "type": "string",
                    "description": "Project filter",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Tag filter (AND condition)",
                },
                # "never returned" is pinned by
                # tests/test_rag_client_knowledge_where.py::test_post_filter_drops_excluded_even_if_server_ignores_nin
                # and tests/test_knowledge_exclude_categories.py::TestKnowledgeToolsCachePaths.
                "exclude_categories": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Categories to leave out. Each name is matched after "
                        "trimming surrounding whitespace, and blank names are "
                        "ignored. Omitted or empty excludes "
                        "nothing; entries without a category are never "
                        "excluded. The exclusion is sent to the RAG server "
                        "with the search, and results are filtered again "
                        "afterwards, so excluded categories are never "
                        "returned; if the RAG server ignores the filter, "
                        "fewer than `limit` results may come back."
                    ),
                },
                "include_general": {
                    "type": "boolean",
                    "description": "Include general (non-project) knowledge",
                    "default": True,
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of results",
                    "default": 5,
                },
            },
            "required": ["query"],
        },
    )),
    unscoped(Tool(
        name="update_knowledge",
        description="Update an existing knowledge entry.",
        inputSchema={
            "type": "object",
            "properties": {
                "knowledge_id": {
                    "type": "string",
                    "description": "Knowledge entry ID to update",
                },
                "content": {
                    "type": "string",
                    "description": "New content (omit to keep unchanged)",
                },
                "category": {
                    "type": "string",
                    "description": "New category (omit to keep unchanged)",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "New tags (omit to keep unchanged)",
                },
                "source": {
                    "type": "string",
                    "description": "New source (omit to keep unchanged)",
                },
            },
            "required": ["knowledge_id"],
        },
    )),
    user_scoped(Tool(
        name="delete_knowledge",
        description="Delete a knowledge entry from RAG.",
        inputSchema={
            "type": "object",
            "properties": {
                "knowledge_id": {
                    "type": "string",
                    "description": "ID of the knowledge entry to delete",
                },
                "project": {
                    "type": "string",
                    "description": "Project name for verification (optional safety check)",
                },
                "category": {
                    "type": "string",
                    "description": (
                        "Category for verification (optional safety check). "
                        "When given, an entry whose category differs is not "
                        "deleted. Omitted or empty: no category check."
                    ),
                },
            },
            "required": ["knowledge_id"],
        },
    )),
    unscoped(Tool(
        name="get_knowledge",
        description=(
            "Read one knowledge entry by ID. Tells 'not found' "
            "(success=true, found=false) apart from 'could not read' "
            "(success=false)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "knowledge_id": {
                    "type": "string",
                    "description": "ID of the knowledge entry to read",
                },
            },
            "required": ["knowledge_id"],
        },
    )),
    # Progress Management
    unscoped(Tool(
        name="get_progress",
        description="Get project progress from Google Sheets.",
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
                "phase": {
                    "type": "string",
                    "description": "Phase filter (omit for all phases)",
                },
            },
        },
    )),
    user_scoped(Tool(
        name="update_task_status",
        description="Update task status in Google Sheets.",
        inputSchema={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task ID (e.g., T01)",
                },
                "status": {
                    "type": "string",
                    "description": "New status (not_started/in_progress/completed/blocked)",
                },
                "phase": {
                    "type": "string",
                    "description": "Phase name (empty string for auto-resolve from unique match)",
                },
                "blockers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Blocker list",
                },
                "notes": {
                    "type": "string",
                    "description": "Notes",
                },
                "priority": {
                    "type": "string",
                    "description": "New priority (high/medium/low)",
                },
                "category": {
                    "type": "string",
                    "description": "New category (bug/feature/refactor/design/test)",
                },
                "blocked_by": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "New blocked_by task IDs",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID",
                },
                "user": {
                    "type": "string",
                    "description": "User ID for multi-user support",
                },
            },
            "required": ["task_id", "status", "phase"],
        },
    )),
    user_scoped(Tool(
        name="add_task",
        description="Add a new task to the progress sheet.",
        inputSchema={
            "type": "object",
            "properties": {
                "phase": {
                    "type": "string",
                    "description": "Phase name (e.g., Phase 4)",
                },
                "task_id": {
                    "type": "string",
                    "description": "Task ID (e.g., T01)",
                },
                "name": {
                    "type": "string",
                    "description": "Task name",
                },
                "description": {
                    "type": "string",
                    "description": "Task description",
                },
                "priority": {
                    "type": "string",
                    "description": "Task priority (high/medium/low, default: medium)",
                },
                "category": {
                    "type": "string",
                    "description": "Task category (bug/feature/refactor/design/test)",
                },
                "blocked_by": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Task IDs this task depends on",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID",
                },
                "user": {
                    "type": "string",
                    "description": "User ID for multi-user support",
                },
            },
            "required": ["phase", "task_id", "name"],
        },
    )),
    unscoped(Tool(
        name="complete_task",
        description="Mark a task as completed. Convenience method that sets status to 'completed'.",
        inputSchema={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task ID (e.g., T01)",
                },
                "phase": {
                    "type": "string",
                    "description": "Phase name (empty string for auto-resolve from unique match)",
                },
                "notes": {
                    "type": "string",
                    "description": "Completion notes",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID",
                },
            },
            "required": ["task_id", "phase"],
        },
    )),
    unscoped(Tool(
        name="start_task",
        description="Mark a task as in progress. Convenience method that sets status to 'in_progress'.",
        inputSchema={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task ID (e.g., T01)",
                },
                "phase": {
                    "type": "string",
                    "description": "Phase name (empty string for auto-resolve from unique match)",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID",
                },
            },
            "required": ["task_id", "phase"],
        },
    )),
    unscoped(Tool(
        name="block_task",
        description="Mark a task as blocked with blockers list.",
        inputSchema={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task ID (e.g., T01)",
                },
                "blockers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of blockers",
                },
                "phase": {
                    "type": "string",
                    "description": "Phase name (empty string for auto-resolve from unique match)",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID",
                },
            },
            "required": ["task_id", "blockers", "phase"],
        },
    )),
    user_scoped(Tool(
        name="get_task",
        description="Get a single task by ID.",
        inputSchema={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task ID (e.g., T01)",
                },
                "phase": {
                    "type": "string",
                    "description": "Phase name (empty string for auto-resolve from unique match)",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID",
                },
                "user": {
                    "type": "string",
                    "description": "User ID for multi-user support",
                },
            },
            "required": ["task_id", "phase"],
        },
    )),
    user_scoped(Tool(
        name="delete_task",
        description="Delete a task from the progress sheet. Also cleans up blocked_by references in other tasks.",
        inputSchema={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task ID (e.g., T01)",
                },
                "phase": {
                    "type": "string",
                    "description": "Phase name (empty string for auto-resolve from unique match)",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID",
                },
                "user": {
                    "type": "string",
                    "description": "User ID for multi-user support",
                },
            },
            "required": ["task_id", "phase"],
        },
    )),
    user_scoped(Tool(
        name="update_task",
        description="Update a task with any combination of fields. Supports updating name, description, status, priority, category, blocked_by, blockers, and moving to a new phase.",
        inputSchema={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task ID (e.g., T01)",
                },
                "phase": {
                    "type": "string",
                    "description": "Current phase name (empty string for auto-resolve from unique match)",
                },
                "name": {
                    "type": "string",
                    "description": "New task name",
                },
                "description": {
                    "type": "string",
                    "description": "New description (stored in notes column)",
                },
                "status": {
                    "type": "string",
                    "description": "New status (not_started/in_progress/completed/blocked)",
                },
                "priority": {
                    "type": "string",
                    "description": "New priority (high/medium/low)",
                },
                "category": {
                    "type": "string",
                    "description": "New category",
                },
                "blocked_by": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "New blocked_by task IDs",
                },
                "blockers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "New blockers list",
                },
                "new_phase": {
                    "type": "string",
                    "description": "Target phase for moving the task",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID",
                },
                "user": {
                    "type": "string",
                    "description": "User ID for multi-user support",
                },
            },
            "required": ["task_id", "phase"],
        },
    )),
    # Summary Operations
    unscoped(Tool(
        name="update_summary",
        description="Update the project summary sheet with information like description, current phase, and task counts.",
        inputSchema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Project ID (uses current project if omitted)",
                },
                "description": {
                    "type": "string",
                    "description": "Project description",
                },
                "current_phase": {
                    "type": "string",
                    "description": "Current phase name",
                },
                "completed_tasks": {
                    "type": "integer",
                    "description": "Number of completed tasks",
                },
                "total_tasks": {
                    "type": "integer",
                    "description": "Total number of tasks",
                },
                "custom_fields": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Custom key-value pairs to add/update",
                },
            },
        },
    )),
])


class PrismindServer:
    """Spirrow-Prismind MCP Server."""

    def __init__(self):
        """Initialize the server."""
        self.server = Server("spirrow-prismind")
        # Phase 2a: the MCP server behind the principal socket. Same tools,
        # same dispatch; its call handler builds CallAuth from the principal
        # Magickit asserts in _meta (principal_call_auth). Only connections
        # whose kernel-reported peer uid is Magickit's ever reach it
        # (principal_socket.peer_checked_protocol).
        self.principal_server = Server("spirrow-prismind")
        self.config = None
        self._initialized = False
        
        # Clients (initialized lazily)
        self._rag_client: Optional[RAGClient] = None
        self._memory_client: Optional[MemoryClient] = None
        self._sheets_client: Optional[GoogleSheetsClient] = None
        self._docs_client: Optional[GoogleDocsClient] = None
        self._drive_client: Optional[GoogleDriveClient] = None
        
        # Tools (initialized lazily)
        self._setup_tools: Optional[SetupTools] = None
        self._project_tools: Optional[ProjectTools] = None
        self._session_tools: Optional[SessionTools] = None
        self._document_store: Optional[DocumentStore] = None
        self._document_tools: Optional[DocumentTools] = None
        self._catalog_tools: Optional[CatalogTools] = None
        self._knowledge_tools: Optional[KnowledgeTools] = None
        self._progress_tools: Optional[ProgressTools] = None

        # The transport this server answers on, set by run() / run_sse(). It
        # decides the CallAuth every MCP message gets (_call_auth): stdio
        # vouches for the configured user_name; anything else is the
        # unauthenticated-legacy network app.
        self._transport: Optional[str] = None

        # Tool bodies are synchronous (disk, HTTP, Google APIs). Run them off
        # the event loop so a long call such as a full sync_catalog cannot
        # starve the sd_notify watchdog pinger (WatchdogSec=60 SIGABRTs the
        # process). One worker keeps the old one-call-at-a-time ordering:
        # the tool classes were never written to be called concurrently.
        self._tool_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="prismind-tool"
        )
        # What the tool worker is running and since when, for /health. A
        # call that never returns blocks everything queued behind it while
        # the event loop (and so every other liveness signal) stays fine.
        self._tool_worker = ToolWorkerMonitor()

        # A filesystem catalog rebuild takes minutes (it re-embeds every
        # document). On the tool worker it held every other call for that
        # long, get_identity and checkpoint included, so it runs on a worker
        # of its own (see _rebuild_runs_alone). _catalog_lock keeps the tools
        # in _CATALOG_TOOLS from overlapping it; it is taken on the event
        # loop, so a call waiting for it does not hold the tool worker.
        self._catalog_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="prismind-catalog"
        )
        self._catalog_lock = asyncio.Lock()

        # Register handlers
        self._register_handlers()

    def _register_handlers(self):
        """Register MCP handlers."""
        
        @self.server.list_tools()
        async def list_tools() -> list[Tool]:
            return TOOLS
        
        @self.server.call_tool()
        async def call_tool(name: str, arguments: dict) -> list[TextContent]:
            return await self._handle_tool_call(name, arguments)

        @self.principal_server.list_tools()
        async def principal_list_tools() -> list[Tool]:
            return TOOLS

        @self.principal_server.call_tool()
        async def principal_call_tool(name: str, arguments: dict) -> list[TextContent]:
            auth = principal_call_auth(self.principal_server.request_context.meta)
            return await self._handle_tool_call(name, arguments, auth)

    async def _ensure_initialized(self, timeout: float = 30.0):
        """Ensure the server is initialized.

        Args:
            timeout: Initialization timeout in seconds
        """
        if self._initialized:
            return

        import asyncio
        try:
            await asyncio.wait_for(self._do_initialization(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.error(f"Server initialization timed out after {timeout} seconds")
            self._initialized = True  # Mark as initialized to prevent retry loops
            raise RuntimeError(f"Initialization timeout after {timeout}s. Check credentials and server connections.")

    async def _do_initialization(self):
        """Perform actual initialization."""
        
        # Load config
        config_path = os.environ.get("PRISMIND_CONFIG", "config.toml")
        self.config = load_config(Path(config_path))
        
        # Initialize clients (they will check connectivity and mark themselves as unavailable if needed)
        self._rag_client = RAGClient(
            base_url=self.config.rag_url,
            collection_name=self.config.rag_collection,
            connect_timeout=3.0,
        )

        # protocol "file" raises here when the store file is missing,
        # unreadable or malformed, or the platform has no fcntl: startup
        # stops instead of running on an empty store
        # (tests/test_memory_backends.py::TestServerStartupFileMode::test_missing_or_malformed_store_stops_startup).
        self._memory_client = MemoryClient(
            base_url=self.config.memory_url,
            connect_timeout=3.0,
            protocol=self.config.memory_type,
            file_path=self.config.memory_file_path,
            pg_settings=(
                self.config.memory_pg_settings
                if self.config.memory_type == "postgres"
                else None
            ),
        )

        # Log service availability (RAG/Memory are optional)
        if not self._rag_client.is_available:
            logger.info(
                "RAG server is not available (optional). "
                "Project data will be stored locally. "
                "Knowledge/catalog search features will be limited."
            )
        if not self._memory_client.is_available:
            logger.error(
                "Memory backend is not available; session, identity and "
                "other memory operations will fail (no local fallback)."
            )
        
        # Google clients require OAuth credentials
        # For now, we'll use a placeholder - actual implementation
        # would load credentials from file or environment
        credentials = self._load_google_credentials()
        
        if credentials:
            self._sheets_client = GoogleSheetsClient(credentials)
            self._docs_client = GoogleDocsClient(credentials)
            self._drive_client = GoogleDriveClient(credentials)
        
        # Initialize tools
        if self._sheets_client and self._drive_client:
            self._project_tools = ProjectTools(
                rag_client=self._rag_client,
                memory_client=self._memory_client,
                sheets_client=self._sheets_client,
                drive_client=self._drive_client,
                user_name=self.config.user_name,
                projects_folder_id=self.config.projects_folder_id,
            )
            
            self._session_tools = SessionTools(
                rag_client=self._rag_client,
                memory_client=self._memory_client,
                sheets_client=self._sheets_client,
                project_tools=self._project_tools,
                user_name=self.config.user_name,
            )
            
            # Document storage backend (design §6.7). "google" keeps the
            # pre-Phase-1 behaviour and is the rollback path.
            if self.config.documents.backend == "filesystem":
                self._document_store = FilesystemDocumentStore(
                    root=self.config.documents.root,
                    repos_config=self.config.documents.repos_config or None,
                    project_tools=self._project_tools,
                    user_name=self.config.user_name,
                    work_root=self.config.documents.work_root,
                    stale_after_days=self.config.documents.stale_after_days,
                    infra_registry=self.config.documents.infra_registry or None,
                )
                logger.info(
                    "Document backend: filesystem "
                    f"(canonical={self.config.documents.root}, "
                    f"working={self.config.documents.work_root})"
                )
            else:
                self._document_store = GoogleDocumentStore(
                    docs_client=self._docs_client,
                    drive_client=self._drive_client,
                    project_tools=self._project_tools,
                    user_name=self.config.user_name,
                )
                logger.info("Document backend: google")

            self._document_tools = DocumentTools(
                store=self._document_store,
                sheets_client=self._sheets_client,
                rag_client=self._rag_client,
                project_tools=self._project_tools,
                user_name=self.config.user_name,
            )
            
            self._catalog_tools = CatalogTools(
                rag_client=self._rag_client,
                sheets_client=self._sheets_client,
                project_tools=self._project_tools,
                user_name=self.config.user_name,
                store=self._document_store,
            )

            self._progress_tools = ProgressTools(
                sheets_client=self._sheets_client,
                memory_client=self._memory_client,
                project_tools=self._project_tools,
                user_name=self.config.user_name,
            )

        self._knowledge_tools = KnowledgeTools(
            rag_client=self._rag_client,
            project_tools=self._project_tools,
            memory_client=self._memory_client,
            user_name=self.config.user_name,
            reranker=(
                LexoraReranker(self.config.rerank)
                if self.config.rerank.enabled
                else None
            ),
        )
        
        self._initialized = True

    def _load_google_credentials(self):
        """Load Google OAuth credentials."""
        # Use paths from config.toml, with environment variable override
        config_dir = Path(os.environ.get("PRISMIND_CONFIG", "config.toml")).parent

        # Resolve credentials path
        credentials_path = os.environ.get("GOOGLE_CREDENTIALS_PATH")
        if not credentials_path and self.config:
            cred_path = Path(self.config.google.credentials_path)
            if not cred_path.is_absolute():
                cred_path = config_dir / cred_path
            credentials_path = str(cred_path)
        if not credentials_path:
            credentials_path = str(Path.home() / ".config" / "prismind" / "credentials.json")

        # Resolve token path
        token_path = os.environ.get("GOOGLE_TOKEN_PATH")
        if not token_path and self.config:
            tok_path = Path(self.config.google.token_path)
            if not tok_path.is_absolute():
                tok_path = config_dir / tok_path
            token_path = str(tok_path)
        if not token_path:
            token_path = str(Path.home() / ".config" / "prismind" / "token.json")
        
        logger.info(f"Looking for credentials at: {credentials_path}")
        logger.info(f"Looking for token at: {token_path}")

        try:
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
            from google_auth_oauthlib.flow import InstalledAppFlow

            SCOPES = [
                "https://www.googleapis.com/auth/documents",
                "https://www.googleapis.com/auth/drive",
                "https://www.googleapis.com/auth/spreadsheets",
            ]

            creds = None

            # Load existing token
            if os.path.exists(token_path):
                logger.info(f"Found existing token at {token_path}")
                creds = Credentials.from_authorized_user_file(token_path, SCOPES)
            
            # Refresh or get new credentials
            if not creds or not creds.valid:
                if creds and creds.expired and creds.refresh_token:
                    logger.info("Refreshing expired token")
                    creds.refresh(Request())
                elif os.path.exists(credentials_path):
                    logger.info(f"Found credentials.json at {credentials_path}, starting OAuth flow")
                    logger.warning(
                        "OAuth requires browser authentication. "
                        "If running as MCP server, run 'python -c \"from spirrow_prismind.server import PrismindServer; import asyncio; asyncio.run(PrismindServer()._ensure_initialized())\"' first to authenticate."
                    )
                    flow = InstalledAppFlow.from_client_secrets_file(
                        credentials_path, SCOPES
                    )
                    # Set timeout for OAuth flow (60 seconds)
                    creds = flow.run_local_server(port=0, timeout_seconds=60)
                    logger.info("OAuth flow completed successfully")
                else:
                    logger.warning(
                        f"Google credentials not found at {credentials_path}. "
                        "Google API features will be disabled."
                    )
                    return None
                
                # Save the credentials for next run
                os.makedirs(os.path.dirname(token_path), exist_ok=True)
                with open(token_path, "w") as token:
                    token.write(creds.to_json())
            
            return creds
            
        except Exception as e:
            logger.warning(f"Failed to load Google credentials: {e}")
            return None

    def _call_auth(self) -> CallAuth:
        """The CallAuth for one MCP message, built fresh each time.

        stdio is the local operator interface, so its principal is the
        configured ``user_name``
        (``tests/test_call_auth.py::TestStdioConstructor``). Every other
        server (the SSE app, or one not started through run()/run_sse())
        is ``unauthenticated-legacy``.
        """
        if self._transport == "stdio":
            return CallAuth.stdio(self.config.user_name if self.config else None)
        return CallAuth.legacy()

    async def _handle_tool_call(
        self,
        name: str,
        arguments: dict,
        auth: Optional[CallAuth] = None,
    ) -> list[TextContent]:
        """Handle a tool call.

        ``auth`` is for tests that inject a caller; the MCP handler leaves it
        ``None`` and ``_dispatch_tool`` builds the transport's CallAuth for
        this message.
        """
        await self._ensure_initialized()
        
        try:
            result = await self._dispatch_tool(name, arguments, auth)
            return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, default=str))]
        except Exception as e:
            logger.exception(f"Tool call failed: {name}")
            return [TextContent(type="text", text=json.dumps({
                "success": False,
                "error": str(e),
            }, ensure_ascii=False))]

    async def _dispatch_tool(
        self, name: str, args: dict, auth: Optional[CallAuth] = None
    ) -> dict:
        """Dispatch a tool call on a worker thread, off the event loop.

        ``auth`` travels with the call as an argument. This is the one place
        a missing ``auth`` is filled in, and it is filled from the transport
        (``_call_auth``), never with a fixed policy; the layers below require
        it.
        """
        loop = asyncio.get_running_loop()
        if auth is None:
            auth = self._call_auth()
        if name not in _CATALOG_TOOLS:
            return await loop.run_in_executor(
                self._tool_executor, self._run_on_tool_worker, name, args, auth
            )

        executor = self._tool_executor
        if name == "sync_catalog" and self._rebuild_runs_alone(args):
            executor = self._catalog_executor

        await self._catalog_lock.acquire()
        try:
            work = (
                self._run_on_tool_worker
                if executor is self._tool_executor
                else self._dispatch_tool_sync
            )
            future = loop.run_in_executor(executor, work, name, args, auth)
        except BaseException:
            self._catalog_lock.release()
            raise

        def release(done: asyncio.Future) -> None:
            self._catalog_lock.release()
            if not done.cancelled():
                done.exception()  # retrieved here if the caller stopped waiting

        # Release when the call finishes, not when the caller stops waiting:
        # a cancelled MCP request leaves its call running on the worker, and
        # nothing in _CATALOG_TOOLS may start while it does.
        future.add_done_callback(release)
        return await asyncio.shield(future)

    def _rebuild_runs_alone(self, args: dict) -> bool:
        """Whether sync_catalog may run beside the tool worker.

        Only a filesystem rebuild of a named project: it reads files and talks
        to RAG over the thread-safe httpx client, and the project configs it
        reads cannot change under it (_CATALOG_TOOLS). Without a project it
        asks the memory client for the current one, and the Google backend
        reads Sheets and Docs; neither client is safe to share across threads,
        so those rebuilds stay on the tool worker.
        """
        return bool(args.get("project")) and isinstance(
            self._document_store, FilesystemDocumentStore
        )

    def _run_on_tool_worker(self, name: str, args: dict, auth: CallAuth) -> dict:
        """Run a tool on the tool worker, recording it for /health."""
        with self._tool_worker.running(name):
            return self._dispatch_tool_sync(name, args, auth)

    def _dispatch_tool_sync(self, name: str, args: dict, auth: CallAuth) -> dict:
        """Dispatch tool call to appropriate handler.

        ``auth`` is this call's caller. Before any branch runs, a
        ``user_scoped`` tool gets its user from ``_effective_user`` -- or is
        refused there -- before any store access.
        """
        selection = UserSelection(None)
        if TOOL_USER_SCOPE.get(name) == USER_SCOPED:
            try:
                selection = _effective_user(name, args, auth)
            except UserAuthError as e:
                return e.response()
            except SessionPartitionError as e:
                return _partition_error_response(e)
        user = selection.user

        # Setup tools - always available (before full initialization)
        if name == "get_setup_status":
            if not self._setup_tools:
                config_path = os.environ.get("PRISMIND_CONFIG", "config.toml")
                self._setup_tools = SetupTools(config_path)

            result = self._setup_tools.get_setup_status()
            return {
                "success": result.success,
                "ready": result.ready,
                "required_settings": [
                    {
                        "name": s.name,
                        "required": s.required,
                        "configured": s.configured,
                        "current_value": s.current_value,
                        "default_value": s.default_value,
                        "description": s.description,
                        "benefit": s.benefit,
                    }
                    for s in result.required_settings
                ],
                "optional_settings": [
                    {
                        "name": s.name,
                        "required": s.required,
                        "configured": s.configured,
                        "current_value": s.current_value,
                        "default_value": s.default_value,
                        "description": s.description,
                        "benefit": s.benefit,
                    }
                    for s in result.optional_settings
                ],
                "config_file_path": result.config_file_path,
                "config_file_exists": result.config_file_exists,
                "message": result.message,
            }

        elif name == "configure":
            if not self._setup_tools:
                config_path = os.environ.get("PRISMIND_CONFIG", "config.toml")
                self._setup_tools = SetupTools(config_path)

            result = self._setup_tools.configure(
                setting=args["setting"],
                value=args["value"],
            )
            return {
                "success": result.success,
                "setting_name": result.setting_name,
                "old_value": result.old_value,
                "new_value": result.new_value,
                "validation_errors": result.validation_errors,
                "message": result.message,
            }

        elif name == "check_services_status":
            if not self._setup_tools:
                config_path = os.environ.get("PRISMIND_CONFIG", "config.toml")
                self._setup_tools = SetupTools(config_path)

            detailed = args.get("detailed", False)
            result = self._setup_tools.check_services_status(detailed=detailed)
            services_data = []
            for s in result.services:
                service_dict = {
                    "name": s.name,
                    "available": s.available,
                    "url": s.url,
                    "message": s.message,
                }
                if detailed:
                    service_dict["protocol"] = s.protocol
                    service_dict["latency_ms"] = s.latency_ms
                    service_dict["version"] = s.version
                    service_dict["last_checked"] = s.last_checked
                services_data.append(service_dict)

            return {
                "success": result.success,
                "services": services_data,
                "all_available": result.all_required_available,
                "message": result.message,
            }

        elif name == "get_connection_info":
            if not self._setup_tools:
                config_path = os.environ.get("PRISMIND_CONFIG", "config.toml")
                self._setup_tools = SetupTools(config_path)

            result = self._setup_tools.get_connection_info()
            response = {
                "success": result.success,
                "message": result.message,
            }
            if result.memory_server:
                response["memory_server"] = {
                    "name": result.memory_server.name,
                    "url": result.memory_server.url,
                    "protocol": result.memory_server.protocol,
                    "status": result.memory_server.status,
                    "latency_ms": result.memory_server.latency_ms,
                    "version": result.memory_server.version,
                    "last_checked": result.memory_server.last_checked,
                }
            if result.rag_server:
                response["rag_server"] = {
                    "name": result.rag_server.name,
                    "url": result.rag_server.url,
                    "protocol": result.rag_server.protocol,
                    "status": result.rag_server.status,
                    "latency_ms": result.rag_server.latency_ms,
                    "version": result.rag_server.version,
                    "collection": result.rag_server.collection,
                    "last_checked": result.rag_server.last_checked,
                }
            if result.google:
                response["google"] = {
                    "authenticated": result.google.authenticated,
                    "user": result.google.user,
                    "scopes": result.google.scopes,
                }
            return response

        elif name == "export_server_config":
            if not self._setup_tools:
                config_path = os.environ.get("PRISMIND_CONFIG", "config.toml")
                self._setup_tools = SetupTools(config_path)

            result = self._setup_tools.export_server_config()
            return {
                "success": result.success,
                "config": result.config,
                "message": result.message,
            }

        elif name == "import_server_config":
            if not self._setup_tools:
                config_path = os.environ.get("PRISMIND_CONFIG", "config.toml")
                self._setup_tools = SetupTools(config_path)

            result = self._setup_tools.import_server_config(
                config=args["config"],
            )
            return {
                "success": result.success,
                "imported_settings": result.imported_settings,
                "skipped_settings": result.skipped_settings,
                "validation_errors": result.validation_errors,
                "message": result.message,
            }

        # Check if required tools are initialized
        google_required_tools = [
            "start_session", "end_session", "save_session", "update_session_progress",
            "list_sessions", "delete_session", "list_context_authors",
            "upsert_identity", "get_identity", "list_identities", "update_summary",
            "setup_project", "switch_project", "list_projects",
            "update_project", "delete_project", "sync_projects_from_drive",
            "get_document", "create_document", "update_document",
            "update_wiki_page", "delete_document", "list_documents",
            "list_document_types", "register_document_type", "delete_document_type",
            "find_similar_document_type",
            "search_catalog", "sync_catalog", "check_document_links",
            "get_progress", "update_task_status", "add_task",
            "get_task", "delete_task", "update_task",
        ]

        if name in google_required_tools and not self._project_tools:
            return {
                "success": False,
                "error": "Google認証が完了していません。token.jsonが存在するか確認し、サーバーを再起動してください。",
            }

        # Session Management
        if name == "start_session":
            # start_session records nothing (SessionTools.start_session takes no
            # embodiment), but an unknown value is still refused here, before
            # the session tools are reached, so the schema enum holds without
            # relying on the SDK. Pinned by
            # tests/test_session_embodiment_values.py::TestStartSessionRefusesUnknown.
            try:
                validate_embodiment(args.get("embodiment"))
            except EmbodimentValueError as e:
                return _partition_error_response(e)
            try:
                result = self._session_tools.start_session(
                    project=args.get("project"),
                    user=user,
                    author=args.get("author"),
                    thread=args.get("thread"),
                    user_from_caller=selection.user_from_caller,
                )
            except (SessionPartitionError, PartitionNotFoundError) as e:
                return _partition_error_response(e)
            response = {
                "success": True,
                "project": result.project,
                "project_name": result.project_name,
                "author": result.author,
                "current_phase": result.current_phase,
                "current_task": result.current_task,
                "last_completed": result.last_completed,
                "blockers": result.blockers,
                "recommended_docs": [
                    {"name": d.name, "doc_id": d.doc_id, "reason": d.reason}
                    for d in result.recommended_docs
                ],
                "notes": result.notes,
                "last_summary": result.last_summary,
                "next_action": result.next_action,
            }
            if result.partition is not None:
                response["partition"] = result.partition.to_dict()
            if result.thread_state is not None:
                response["thread_state"] = result.thread_state
                if result.partition is None:
                    response["reason"] = result.unread_reason
                    response["resolved"] = dict(result.resolved or {})
            return response

        elif name == "end_session":
            try:
                result = self._session_tools.end_session(
                    require_user=selection.require_user,
                    summary=args.get("summary"),
                    next_action=args.get("next_action"),
                    blockers=args.get("blockers"),
                    notes=args.get("notes"),
                    project=args.get("project"),
                    user=user,
                    author=args.get("author"),
                    thread=args.get("thread"),
                    embodiment=args.get("embodiment"),
                )
            except (
                SessionPartitionError, PartitionNotFoundError, EmbodimentValueError,
            ) as e:
                return _partition_error_response(e)
            return _with_partition(result, {
                "success": result.success,
                "session_duration": str(result.session_duration),
                "saved_to": result.saved_to,
                "message": result.message,
            })

        elif name == "save_session":
            try:
                result = self._session_tools.save_session(
                    require_user=selection.require_user,
                    summary=args.get("summary"),
                    next_action=args.get("next_action"),
                    blockers=args.get("blockers"),
                    notes=args.get("notes"),
                    current_phase=args.get("current_phase"),
                    current_task=args.get("current_task"),
                    project=args.get("project"),
                    user=user,
                    author=args.get("author"),
                    thread=args.get("thread"),
                    embodiment=args.get("embodiment"),
                )
            except (
                SessionPartitionError, PartitionNotFoundError, EmbodimentValueError,
            ) as e:
                return _partition_error_response(e)
            return _with_partition(result, {
                "success": result.success,
                "saved_to": result.saved_to,
                "message": result.message,
            })

        elif name == "update_session_progress":
            try:
                result = self._session_tools.update_progress(
                    require_user=selection.require_user,
                    current_phase=args.get("current_phase"),
                    current_task=args.get("current_task"),
                    completed_task=args.get("completed_task"),
                    blockers=args.get("blockers"),
                    project=args.get("project"),
                    user=user,
                    author=args.get("author"),
                    thread=args.get("thread"),
                    embodiment=args.get("embodiment"),
                )
            except (
                SessionPartitionError, PartitionNotFoundError, EmbodimentValueError,
            ) as e:
                return _partition_error_response(e)
            return _with_partition(result, {
                "success": result.success,
                "saved_to": result.saved_to,
                "message": result.message,
            })

        elif name == "list_sessions":
            result = self._session_tools.list_sessions(
                project=args.get("project"),
                user=user,
            )
            return {
                "success": result.success,
                "sessions": [
                    {
                        "project": s.project,
                        "user": s.user,
                        "author": s.author,
                        "current_phase": s.current_phase,
                        "current_task": s.current_task,
                        "last_completed": s.last_completed,
                        "blockers": s.blockers,
                        "last_summary": s.last_summary,
                        "next_action": s.next_action,
                        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
                        "thread": s.thread,
                    }
                    for s in result.sessions
                ],
                "total_count": result.total_count,
                "message": result.message,
            }

        elif name == "delete_session":
            try:
                result = self._session_tools.delete_session(
                    project=args["project"],
                    user=user,
                    author=args.get("author"),
                    thread=args.get("thread"),
                )
            except (SessionPartitionError, PartitionNotFoundError) as e:
                return _partition_error_response(e)
            return {
                "success": result.success,
                "project": result.project,
                "user": result.user,
                "message": result.message,
            }

        elif name == "list_context_authors":
            # The output is not filtered by user in PR-1a: without a
            # principal a filter on the caller's claim protects nothing, and
            # it would change today's output. ``user`` is still checked by
            # _effective_user (stdio mismatch rule); filtering to the
            # effective user arrives with Phase 2.
            result = self._session_tools.list_context_authors(
                project=args["project"],
            )
            return {
                "success": result.success,
                "project": result.project,
                "authors": [
                    {
                        "author": a.author,
                        "user": a.user,
                        "current_phase": a.current_phase,
                        "current_task": a.current_task,
                        "updated_at": a.updated_at.isoformat() if a.updated_at else None,
                        "identity": a.identity.to_dict() if a.identity else None,
                        "canonical_author": a.canonical_author,
                        "unresolved_reason": a.unresolved_reason,
                    }
                    for a in result.authors
                ],
                "total_count": result.total_count,
                "message": result.message,
            }

        elif name == "get_identity":
            # `user` IS threaded here (unlike list_context_authors above):
            # identity records are keyed by (user, identity_name) and
            # upsert_identity threads the caller's user, so a read that
            # dropped it could miss the record it just wrote.
            get_result = self._session_tools.get_identity(
                identity_name=args["identity_name"],
                user=user,
            )
            return {
                "success": get_result.success,
                "found": get_result.found,
                "identity": (
                    get_result.identity.to_dict() if get_result.identity else None
                ),
                "message": get_result.message,
            }

        elif name == "list_identities":
            # Key presence, not the value: {"user": ""} and {"user": null}
            # are refused too, before the store is read. Pinned by
            # tests/test_list_identities.py::TestListIdentitiesDispatch::test_user_key_is_refused_before_any_read.
            if "user" in args:
                return {
                    "success": False,
                    "error": "user_not_accepted",
                    "message": (
                        "list_identities takes no user; it lists the "
                        "configured user_name only"
                    ),
                }
            list_result = self._session_tools.list_identities()
            if not list_result.success:
                return {"success": False, "message": list_result.message}
            return {
                "success": True,
                "identities": [
                    {"identity_name": n} for n in list_result.identity_names
                ],
            }

        elif name == "upsert_identity":
            # ``embodiment`` was removed from the identity in G1
            # (spirrow-prismind T-adr12-g1-identity-embodiment-removal). The
            # low-level Server does not reject undeclared arguments, so a
            # non-null value would otherwise be dropped silently. Refuse it
            # before any write; absent and explicit null stay accepted (the
            # old description told callers to "pass null or omit"). Identity
            # test, not truthiness: False / 0 / "" are refused too. Pinned by
            # tests/test_server_dispatch.py::TestUpsertIdentityDispatch::test_upsert_identity_refuses_non_null_embodiment
            # and ::test_upsert_identity_accepts_absent_or_null_embodiment.
            if args.get("embodiment") is not None:
                return {
                    "success": False,
                    "identity": None,
                    "created": False,
                    "message": (
                        "embodiment は identity から撤去済みです "
                        "(ADR-2026-05-29-12 step (iii) G1)。null を渡すか省略してください。"
                        "実行時の形態は session 側で自己申告します。"
                    ),
                }
            result = self._session_tools.upsert_identity(
                identity_name=args["identity_name"],
                independence_class=args.get("independence_class", ""),
                allowed_roles=args.get("allowed_roles"),
                keep_allowed_roles=args.get("keep_allowed_roles", False),
                persona_description=args.get("persona_description"),
                user=user,
            )
            out = {
                "success": result.success,
                "identity": result.identity.to_dict() if result.identity else None,
                "created": result.created,
                "message": result.message,
            }
            if result.error:
                out["error"] = result.error
            return out

        # Project Management
        elif name == "setup_project":
            result = self._project_tools.setup_project(
                project=args["project"],
                name=args["name"],
                spreadsheet_id=args.get("spreadsheet_id"),
                root_folder_id=args.get("root_folder_id"),
                description=args.get("description", ""),
                create_sheets=args.get("create_sheets", True),
                create_folders=args.get("create_folders", True),
                force=args.get("force", False),
            )
            return {
                "success": result.success,
                "project_id": result.project_id,
                "name": result.name,
                "spreadsheet_id": result.spreadsheet_id,
                "root_folder_id": result.root_folder_id,
                "sheets_created": result.sheets_created,
                "folders_created": result.folders_created,
                "requires_confirmation": result.requires_confirmation,
                "duplicate_id": result.duplicate_id,
                "duplicate_name": result.duplicate_name,
                "similar_projects": [
                    {
                        "project_id": sp.project_id,
                        "name": sp.name,
                        "similarity": sp.similarity_percent,
                    }
                    for sp in result.similar_projects
                ],
                "message": result.message,
            }
        
        elif name == "switch_project":
            result = self._project_tools.switch_project(
                project=args["project"],
            )
            return {
                "success": result.success,
                "project_id": result.project_id,
                "name": result.name,
                "message": result.message,
            }
        
        elif name == "list_projects":
            result = self._project_tools.list_projects()
            return {
                "success": result.success,
                "projects": [
                    {
                        "project_id": p.project_id,
                        "name": p.name,
                        "description": p.description,
                        "created_at": p.created_at.isoformat() if p.created_at else "",
                        "updated_at": p.updated_at.isoformat(),
                        "status": p.status,
                    }
                    for p in result.projects
                ],
                "current_project": result.current_project,
                "message": result.message,
            }
        
        elif name == "update_project":
            result = self._project_tools.update_project(
                project=args["project"],
                name=args.get("name"),
                description=args.get("description"),
                spreadsheet_id=args.get("spreadsheet_id"),
                root_folder_id=args.get("root_folder_id"),
                status=args.get("status"),
                categories=args.get("categories"),
                phases=args.get("phases"),
                template=args.get("template"),
            )
            return {
                "success": result.success,
                "project_id": result.project_id,
                "updated_fields": result.updated_fields,
                "message": result.message,
            }
        
        elif name == "delete_project":
            result = self._project_tools.delete_project(
                project=args["project"],
                confirm=args.get("confirm", False),
                delete_drive_folder=args.get("delete_drive_folder", False),
            )
            return {
                "success": result.success,
                "project_id": result.project_id,
                "message": result.message,
                "drive_folder_deleted": result.drive_folder_deleted,
            }

        elif name == "sync_projects_from_drive":
            result = self._project_tools.sync_projects_from_drive(
                dry_run=args.get("dry_run", False),
            )
            return {
                "success": result.success,
                "added": result.added,
                "removed": result.removed,
                "unchanged": result.unchanged,
                "errors": result.errors,
                "message": result.message,
            }

        # Document Operations
        elif name == "get_document":
            result = self._document_tools.get_document(
                query=args.get("query"),
                doc_id=args.get("doc_id"),
                doc_type=args.get("doc_type"),
                phase_task=args.get("phase_task"),
                project=args.get("project"),
            )
            
            response = {
                "found": result.found,
                "message": result.message,
            }
            
            if result.document:
                response["document"] = {
                    "doc_id": result.document.doc_id,
                    "name": result.document.name,
                    "doc_type": result.document.doc_type,
                    "content": result.document.content,
                    "source": result.document.source,
                    "metadata": result.document.metadata,
                    "revision": result.document.revision,
                }
            
            if result.candidates:
                response["candidates"] = [
                    {"name": c.name, "doc_id": c.doc_id, "reason": c.reason}
                    for c in result.candidates
                ]
            
            return response
        
        elif name == "create_document":
            result = self._document_tools.create_document(
                name=args["name"],
                doc_type=args["doc_type"],
                content=args["content"],
                phase_task=args["phase_task"],
                feature=args.get("feature"),
                keywords=args.get("keywords"),
                project=args.get("project"),
            )
            return {
                "success": result.success,
                "doc_id": result.doc_id,
                "name": result.name,
                "doc_url": result.doc_url,
                "source": result.source,
                "catalog_registered": result.catalog_registered,
                "message": result.message,
                "revision": result.revision,
                "already_exists": result.already_exists,
            }
        
        elif name == "update_wiki_page":
            return self._document_tools.update_wiki_page(args, auth=auth)

        elif name == "update_document":
            # Build metadata dict for extended fields
            metadata = {}
            if args.get("doc_type"):
                metadata["doc_type"] = args["doc_type"]
            if args.get("phase_task"):
                metadata["phase_task"] = args["phase_task"]
            if args.get("feature"):
                metadata["feature"] = args["feature"]

            result = self._document_tools.update_document(
                doc_id=args["doc_id"],
                content=args.get("content"),
                append=args.get("append", False),
                metadata=metadata if metadata else None,
                project=args.get("project"),
                expected_revision=args.get("expected_revision"),
                frontmatter=args.get("frontmatter"),
            )
            return {
                "success": result.success,
                "doc_id": result.doc_id,
                "updated_fields": result.updated_fields,
                "message": result.message,
                "revision": result.revision,
                "conflict": result.conflict,
                "current_revision": result.current_revision,
            }

        elif name == "delete_document":
            result = self._document_tools.delete_document(
                doc_id=args["doc_id"],
                project=args["project"],
                delete_drive_file=args.get("delete_drive_file", False),
                soft_delete=args.get("soft_delete", True),
            )
            return {
                "success": result.success,
                "doc_id": result.doc_id,
                "project": result.project,
                "catalog_deleted": result.catalog_deleted,
                "sheet_row_deleted": result.sheet_row_deleted,
                "drive_file_deleted": result.drive_file_deleted,
                "knowledge_deleted_count": result.knowledge_deleted_count,
                "message": result.message,
            }

        elif name == "list_documents":
            result = self._document_tools.list_documents(
                project=args.get("project"),
                doc_type=args.get("doc_type"),
                phase_task=args.get("phase_task"),
                feature=args.get("feature"),
                limit=args.get("limit", 50),
                offset=args.get("offset", 0),
                sort_by=args.get("sort_by", "updated_at"),
                sort_order=args.get("sort_order", "desc"),
            )
            return {
                "success": result.success,
                "documents": [
                    {
                        "doc_id": d.doc_id,
                        "name": d.name,
                        "doc_type": d.doc_type,
                        "phase_task": d.phase_task,
                        "feature": d.feature,
                        "source": d.source,
                        "url": d.url,
                        "updated_at": d.updated_at,
                    }
                    for d in result.documents
                ],
                "total_count": result.total_count,
                "offset": result.offset,
                "limit": result.limit,
                "message": result.message,
            }

        # Document Type Management
        elif name == "list_document_types":
            result = self._document_tools.list_document_types()
            return {
                "success": result.success,
                "document_types": [
                    {
                        "type_id": dt.type_id,
                        "name": dt.name,
                        "folder_name": dt.folder_name,
                        "template_doc_id": dt.template_doc_id,
                        "description": dt.description,
                        "fields": dt.fields,
                        "is_global": dt.is_global,
                    }
                    for dt in result.document_types
                ],
                "message": result.message,
            }

        elif name == "register_document_type":
            result = self._document_tools.register_document_type(
                type_id=args["type_id"],
                name=args["name"],
                folder_name=args["folder_name"],
                scope=args.get("scope", "global"),
                template_doc_id=args.get("template_doc_id"),
                description=args.get("description"),
                fields=args.get("fields"),
                create_folder=args.get("create_folder", True),
            )
            return {
                "success": result.success,
                "type_id": result.type_id,
                "name": result.name,
                "folder_created": result.folder_created,
                "message": result.message,
            }

        elif name == "delete_document_type":
            result = self._document_tools.delete_document_type(
                type_id=args["type_id"],
                scope=args.get("scope", "global"),
            )
            return {
                "success": result.success,
                "type_id": result.type_id,
                "message": result.message,
            }

        elif name == "find_similar_document_type":
            result = self._document_tools.find_similar_document_type(
                type_query=args["type_query"],
                threshold=args.get("threshold", 0.75),
            )
            return result

        # Catalog Operations
        elif name == "search_catalog":
            result = self._catalog_tools.search_catalog(
                query=args.get("query"),
                project=args.get("project"),
                doc_type=args.get("doc_type"),
                phase_task=args.get("phase_task"),
                feature=args.get("feature"),
                status=args.get("status"),
                limit=args.get("limit", 10),
            )
            return {
                "success": result.success,
                "total_count": result.total_count,
                "documents": [
                    {
                        "doc_id": d.doc_id,
                        "name": d.name,
                        "doc_type": d.doc_type,
                        "phase_task": d.phase_task,
                        "feature": d.feature,
                        "source": d.source,
                    }
                    for d in result.documents
                ],
                "message": result.message,
            }
        
        elif name == "sync_catalog":
            result = self._catalog_tools.sync_catalog(
                project=args.get("project"),
            )
            return {
                "success": result.success,
                "synced_count": result.synced_count,
                "message": result.message,
            }
        
        elif name == "check_document_links":
            return self._catalog_tools.check_document_links(
                project=args.get("project"),
                doc_type=args.get("doc_type"),
                checks=args.get("checks"),
                stale_after_days=args.get(
                    "stale_after_days", DEFAULT_STALE_AFTER_DAYS
                ),
            )

        # Knowledge Operations
        elif name == "add_knowledge":
            result = self._knowledge_tools.add_knowledge(
                content=args["content"],
                category=args["category"],
                project=args.get("project"),
                tags=args.get("tags"),
                source=args.get("source"),
            )
            return {
                "success": result.success,
                "knowledge_id": result.knowledge_id,
                "tags": result.tags,
                "message": result.message,
            }
        
        elif name == "search_knowledge":
            result = self._knowledge_tools.search_knowledge(
                query=args["query"],
                category=args.get("category"),
                project=args.get("project"),
                tags=args.get("tags"),
                include_general=args.get("include_general", True),
                limit=args.get("limit", 5),
                exclude_categories=args.get("exclude_categories"),
            )
            return {
                "success": result.success,
                "total_count": result.total_count,
                "knowledge": [
                    {
                        "knowledge_id": k.knowledge_id,
                        "content": k.content,
                        "category": k.category,
                        "project": k.project,
                        "tags": k.tags,
                        "source": k.source,
                        "relevance_score": k.relevance_score,
                    }
                    for k in result.knowledge
                ],
                "message": result.message,
            }

        elif name == "update_knowledge":
            result = self._knowledge_tools.update_knowledge(
                knowledge_id=args["knowledge_id"],
                content=args.get("content"),
                category=args.get("category"),
                tags=args.get("tags"),
                source=args.get("source"),
            )
            return {
                "success": result.success,
                "knowledge_id": result.knowledge_id,
                "updated_fields": result.updated_fields,
                "message": result.message,
            }

        elif name == "delete_knowledge":
            # Shared knowledge: once _effective_user lets the call through,
            # any caller may delete any entry by ID. The caller's ``user`` is
            # never passed on (T-prismind-delete-knowledge-restoration D3).
            result = self._knowledge_tools.delete_knowledge(
                knowledge_id=args.get("knowledge_id", ""),
                project=args.get("project"),
                category=args.get("category") or None,
            )
            return {
                "success": result.success,
                "knowledge_id": result.knowledge_id,
                "project": result.project,
                "category": result.category,
                "rag_deleted": result.rag_deleted,
                "cache_cleared": result.cache_cleared,
                "message": result.message,
            }

        elif name == "get_knowledge":
            result = self._knowledge_tools.get_knowledge(
                knowledge_id=args.get("knowledge_id", ""),
            )
            entry = result.knowledge
            return {
                "success": result.success,
                "found": result.found,
                "knowledge": None if entry is None else {
                    "knowledge_id": entry.knowledge_id,
                    "content": entry.content,
                    "category": entry.category,
                    "project": entry.project or "",
                    "tags": entry.tags,
                    "source": entry.source or "",
                    "created_at": str(entry.created_at or ""),
                    "type": result.doc_type,
                },
                "message": result.message,
            }

        # Progress Management
        elif name == "get_progress":
            if not self._progress_tools:
                return {"success": False, "error": "Progress tools not initialized"}
            result = self._progress_tools.get_progress(
                project=args.get("project"),
                phase=args.get("phase"),
            )
            return {
                "success": result.success,
                "project": result.project,
                "current_phase": result.current_phase,
                "root_folder_id": result.root_folder_id,
                "phases": [
                    {
                        "phase": p.phase,
                        "status": p.status,
                        "tasks": [
                            {
                                "task_id": t.task_id,
                                "name": t.name,
                                "status": t.status,
                                "blockers": t.blockers,
                                "completed_at": t.completed_at.isoformat() if t.completed_at else None,
                                "notes": t.notes,
                                "priority": t.priority,
                                "category": t.category,
                                "blocked_by": t.blocked_by,
                            }
                            for t in p.tasks
                        ],
                    }
                    for p in result.phases
                ],
                "message": result.message,
            }

        elif name == "update_task_status":
            if not self._progress_tools:
                return {"success": False, "error": "Progress tools not initialized"}
            result = self._progress_tools.update_task_status(
                task_id=args["task_id"],
                status=args["status"],
                phase=args.get("phase"),
                blockers=args.get("blockers"),
                notes=args.get("notes"),
                priority=args.get("priority"),
                category=args.get("category"),
                blocked_by=args.get("blocked_by"),
                project=args.get("project"),
                user=user,
            )
            return {
                "success": result.success,
                "project": result.project,
                "task_id": result.task_id,
                "updated_fields": result.updated_fields,
                "message": result.message,
            }

        elif name == "add_task":
            if not self._progress_tools:
                return {"success": False, "error": "Progress tools not initialized"}
            add_task_kwargs: dict = {
                "phase": args["phase"],
                "task_id": args["task_id"],
                "name": args["name"],
                "description": args.get("description", ""),
                "project": args.get("project"),
                "blocked_by": args.get("blocked_by"),
                "user": user,
            }
            # Forward priority/category only when caller supplied them so the
            # function-level defaults ("medium" / "") still apply.
            if "priority" in args:
                add_task_kwargs["priority"] = args["priority"]
            if "category" in args:
                add_task_kwargs["category"] = args["category"]
            result = self._progress_tools.add_task(**add_task_kwargs)
            return {
                "success": result.success,
                "project": result.project,
                "task_id": result.task_id,
                "updated_fields": result.updated_fields,
                "message": result.message,
            }

        elif name == "complete_task":
            if not self._progress_tools:
                return {"success": False, "error": "Progress tools not initialized"}
            result = self._progress_tools.complete_task(
                task_id=args["task_id"],
                phase=args.get("phase"),
                notes=args.get("notes"),
                project=args.get("project"),
            )
            return {
                "success": result.success,
                "project": result.project,
                "task_id": result.task_id,
                "updated_fields": result.updated_fields,
                "message": result.message,
            }

        elif name == "start_task":
            if not self._progress_tools:
                return {"success": False, "error": "Progress tools not initialized"}
            result = self._progress_tools.start_task(
                task_id=args["task_id"],
                phase=args.get("phase"),
                project=args.get("project"),
            )
            return {
                "success": result.success,
                "project": result.project,
                "task_id": result.task_id,
                "updated_fields": result.updated_fields,
                "message": result.message,
            }

        elif name == "block_task":
            if not self._progress_tools:
                return {"success": False, "error": "Progress tools not initialized"}
            result = self._progress_tools.block_task(
                task_id=args["task_id"],
                blockers=args["blockers"],
                phase=args.get("phase"),
                project=args.get("project"),
            )
            return {
                "success": result.success,
                "project": result.project,
                "task_id": result.task_id,
                "updated_fields": result.updated_fields,
                "message": result.message,
            }

        elif name == "get_task":
            if not self._progress_tools:
                return {"success": False, "error": "Progress tools not initialized"}
            result = self._progress_tools.get_task(
                task_id=args["task_id"],
                phase=args.get("phase"),
                project=args.get("project"),
                user=user,
            )
            task_dict = None
            if result.task:
                task_dict = {
                    "task_id": result.task.task_id,
                    "name": result.task.name,
                    "status": result.task.status,
                    "blockers": result.task.blockers,
                    "completed_at": result.task.completed_at.isoformat() if result.task.completed_at else None,
                    "notes": result.task.notes,
                    "priority": result.task.priority,
                    "category": result.task.category,
                    "blocked_by": result.task.blocked_by,
                }
            return {
                "success": result.success,
                "task": task_dict,
                "phase": result.phase,
                "project": result.project,
                "message": result.message,
            }

        elif name == "delete_task":
            if not self._progress_tools:
                return {"success": False, "error": "Progress tools not initialized"}
            result = self._progress_tools.delete_task(
                task_id=args["task_id"],
                phase=args.get("phase"),
                project=args.get("project"),
                user=user,
            )
            return {
                "success": result.success,
                "task_id": result.task_id,
                "phase": result.phase,
                "project": result.project,
                "dependent_tasks_updated": result.dependent_tasks_updated,
                "message": result.message,
            }

        elif name == "update_task":
            if not self._progress_tools:
                return {"success": False, "error": "Progress tools not initialized"}
            result = self._progress_tools.update_task(
                task_id=args["task_id"],
                phase=args.get("phase"),
                name=args.get("name"),
                description=args.get("description"),
                status=args.get("status"),
                priority=args.get("priority"),
                category=args.get("category"),
                blocked_by=args.get("blocked_by"),
                blockers=args.get("blockers"),
                new_phase=args.get("new_phase"),
                project=args.get("project"),
                user=user,
            )
            return {
                "success": result.success,
                "task_id": result.task_id,
                "project": result.project,
                "updated_fields": result.updated_fields,
                "phase_moved": result.phase_moved,
                "old_phase": result.old_phase,
                "new_phase": result.new_phase,
                "message": result.message,
            }

        # Summary Operations
        elif name == "update_summary":
            if not self._session_tools:
                return {"success": False, "error": "Session tools not initialized"}
            result = self._session_tools.update_summary(
                project=args.get("project"),
                description=args.get("description"),
                current_phase=args.get("current_phase"),
                completed_tasks=args.get("completed_tasks"),
                total_tasks=args.get("total_tasks"),
                custom_fields=args.get("custom_fields"),
            )
            return {
                "success": result.success,
                "project": result.project,
                "updated_fields": result.updated_fields,
                "message": result.message,
            }

        else:
            return {"success": False, "error": f"Unknown tool: {name}"}

    async def run(self):
        """Run the server over stdio."""
        self._transport = "stdio"
        async with stdio_server() as (read_stream, write_stream):
            await self.server.run(
                read_stream,
                write_stream,
                self.server.create_initialization_options(),
            )

    async def run_sse(
        self, host: str, port: int, principal_peer_uid: Optional[int] = None
    ):
        """Run the server over HTTP/SSE, owning the listening socket itself.

        This replaces the previous deployment shape (stdio behind
        ``npx mcp-proxy``), where the process that held the socket and the
        process that answered MCP were different and only one of them was
        supervised. See ``transport.py`` for the failure that motivated it.

        With ``principal_peer_uid`` (Phase 2a) the principal socket is opened
        first -- uid rule, directory, stale socket, bind, ``listen`` -- and any
        refusal raises before the TCP app starts or tells systemd READY
        (``tests/test_principal_auth.py::TestStartupRefusal``). The
        TCP app keeps its ``unauthenticated-legacy`` mode until 2b.
        """
        self._transport = "sse"
        listener = None
        allowed_uid: Optional[int] = None
        if principal_peer_uid is not None:
            identity = resolve_production_identity(principal_peer_uid)
            allowed_uid = identity.allowed_uid
            listener = open_principal_listener(
                PRINCIPAL_SOCKET_DIR, PRINCIPAL_SOCKET_PATH, identity
            )
            logger.info(
                "principal socket listening on %s for peer uid %d",
                PRINCIPAL_SOCKET_PATH,
                allowed_uid,
            )
        try:
            await serve_sse(
                self.server,
                host=host,
                port=port,
                tool_count=len(TOOLS),
                tool_worker=self._tool_worker,
                principal_server=self.principal_server if listener else None,
                principal_sock=listener.sock if listener else None,
                principal_peer_uid=allowed_uid,
            )
        finally:
            if listener is not None:
                listener.close()


def main(argv: Optional[list[str]] = None):
    """Entry point."""
    args = parse_args(argv)

    # Load config first to setup logging correctly
    config_path = os.environ.get("PRISMIND_CONFIG", "config.toml")
    config = load_config(Path(config_path))
    config.setup_logging()

    server = PrismindServer()
    if args.transport == "sse":
        asyncio.run(
            server.run_sse(
                args.host, args.port, principal_peer_uid=args.principal_peer_uid
            )
        )
    else:
        asyncio.run(server.run())


if __name__ == "__main__":
    main()
