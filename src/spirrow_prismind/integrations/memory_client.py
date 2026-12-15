"""Memory Server client for session state management.

Supports both REST API and MCP/SSE protocols.
"""

import asyncio
import json
import logging
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Literal, Optional

import httpx

from .retry import RETRYABLE_EXCEPTIONS, with_retry

logger = logging.getLogger(__name__)


# ===================
# Data Classes
# ===================


@dataclass
class MemoryEntry:
    """An entry in the memory server."""
    key: str
    value: Any
    created_at: str = ""
    updated_at: str = ""


@dataclass
class MemoryOperationResult:
    """Result of a memory operation."""
    success: bool
    key: str = ""
    message: str = ""


@dataclass
class SessionState:
    """Session state stored in memory.

    ``embodiment`` (ADR-2026-05-29-12) is the self-declared runtime form of
    the calling agent at the moment of the latest checkpoint / resume. It
    is per-session-meta (overwritten on each checkpoint), not a per-call
    history; the history of declared embodiments lives on chatroom msgs
    (Conclair side, also per ADR-12). ``None`` means the field was not
    declared on the latest checkpoint.
    """
    project: str
    user: str
    author: str = ""
    current_phase: str = ""
    current_task: str = ""
    last_completed: str = ""
    blockers: list[str] = field(default_factory=list)
    notes: str = ""
    last_summary: str = ""
    next_action: str = ""
    updated_at: str = ""
    embodiment: Optional[str] = None  # ADR-2026-05-29-12 self-declared
    # Thread partition ("" = the author-level / legacy record). A non-empty
    # value selects the ``prismind:thread_session:`` key namespace.
    thread: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SessionState":
        """Create from dictionary."""
        return cls(
            project=data.get("project", ""),
            user=data.get("user", ""),
            author=data.get("author", ""),
            current_phase=data.get("current_phase", ""),
            current_task=data.get("current_task", ""),
            last_completed=data.get("last_completed", ""),
            blockers=data.get("blockers", []),
            notes=data.get("notes", ""),
            last_summary=data.get("last_summary", ""),
            next_action=data.get("next_action", ""),
            updated_at=data.get("updated_at", ""),
            embodiment=data.get("embodiment"),
            thread=data.get("thread") or "",
        )


SESSION_KEY_PREFIX = "prismind:session:"
THREAD_SESSION_KEY_PREFIX = "prismind:thread_session:"


def validate_session_partition(author: str, thread: str) -> None:
    """Reject an ``(author, thread)`` pair that cannot name a thread record.

    ``thread == ""`` is the legacy (author-level) partition and is always
    accepted. A non-empty ``thread`` is rejected with ``ValueError`` when
    ``author`` is empty, when it is only whitespace, or when it contains
    ``:`` (the key separator). Pinned by
    ``tests/test_session_thread_partition.py::TestT14RejectedThreadInputs``.
    """
    if not thread:
        return
    if not author:
        raise ValueError("thread requires a non-empty author")
    if not thread.strip():
        raise ValueError("thread must not be whitespace only")
    if ":" in thread:
        raise ValueError("thread must not contain ':'")


@dataclass
class CurrentProject:
    """Current project information stored in memory."""
    project_id: str
    switched_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CurrentProject":
        """Create from dictionary."""
        return cls(
            project_id=data.get("project_id", ""),
            switched_at=data.get("switched_at", ""),
        )


# The one source of the self-declared runtime forms a SessionState may carry
# (ADR-2026-05-29-12). The MCP inputSchema enums of the four session tools are
# built from it (server.py, ``[*EMBODIMENT_VALUES, None]``), and mindwire's own
# EMBODIMENT_VALUES must stay a subset of it. ``duet_app`` was added for
# spirrow-prismind T-prismind-embodiment-duet-app (R-1 of
# spirrow-mindwire T-noether-duet-background-identity, msg-11815 D-3).
EMBODIMENT_VALUES = ("web_ai_chat", "terminal_coding_agent", "duet_app", "unknown")


class EmbodimentValueError(ValueError):
    """A session call declared an ``embodiment`` outside ``EMBODIMENT_VALUES``.

    Raised by ``validate_embodiment``. ``SessionTools`` lets it propagate to a
    direct caller; the server dispatch turns it into ``success: False`` with
    ``error``. Pinned by
    ``tests/test_session_embodiment_values.py::TestUnknownValuesRefused``.
    """


def validate_embodiment(value: Any) -> None:
    """Reject a declared ``embodiment`` that is not one of ``EMBODIMENT_VALUES``.

    ``None`` (not declared) is accepted. Any other value not in
    ``EMBODIMENT_VALUES`` -- the empty string and case variants such as
    ``"Duet_App"`` included -- raises ``EmbodimentValueError``. Pinned by
    ``tests/test_session_embodiment_values.py::TestValidateEmbodiment``.

    Compatibility: through an MCP SDK that validates the inputSchema nothing
    changes, since these values never passed the schema enum. On a direct
    call, or through an SDK that does not validate the schema, values such as
    ``""`` or ``"Duet_App"`` that used to be stored are now refused. That is
    intended: the public schema's constraint is now also held at run time.
    Records already stored are not checked on read (``SessionState.from_dict``
    does not call this), so they stay readable.
    """
    if value is None:
        return
    if not isinstance(value, str) or value not in EMBODIMENT_VALUES:
        raise EmbodimentValueError(
            f"embodiment must be one of {list(EMBODIMENT_VALUES)} or null; "
            f"got {value!r}"
        )
INDEPENDENCE_CLASS_VALUES = ("main-chain", "independent", "human", "machine")

# Identity_names of human actors. Before G1 (spirrow-prismind
# T-adr12-g1-identity-embodiment-removal) this drove the human-only omit of
# ``embodiment`` from identity responses (ADR-2026-05-29-12 §3 "case 3").
# The identity record no longer has that field, so the key is absent for
# every identity; the constant stays exported for existing importers.
HUMAN_IDENTITY_NAMES = ("human",)


@dataclass
class Identity:
    """Stable, cross-project identity record for an actor (e.g. an AI role).

    Identity is a separate key space from SessionState so that the actor's
    static attributes (allowed_roles / independence_class /
    persona_description) travel with the actor rather than per-context, and
    the same identity can hold contexts under multiple projects without
    duplicating these declarations on each save.

    Shape locked by msg-002 §1.1 / msg-005 D-5 (α) on
    T-magickit-identity-extension, and revised by ADR-2026-05-29-12 on
    T-embodiment-self-declared (mindwire). The remaining schema fields
    realize ADR-2026-05-27-09 D-3's persona-continuity gate at the
    API level:

    - ``allowed_roles`` -- which roles this actor may assume; enforced by
      Magickit on chatroom posts (P2 / P3). An empty list (``[]``) is a
      legal explicit declaration meaning "this actor may assume no roles"
      -- distinct from "preserve existing" (see ``keep_allowed_roles`` on
      ``upsert_identity``). It is an unusual but legal state; with role
      checks live, the actor will be rejected by every role-bearing post.
    - ``independence_class`` -- main-chain / independent / human / machine.
      Required on every upsert ("書き忘れ不能" guarantee from msg-001 §C-4).
      ``human`` and ``machine`` are non-scale kinds (the actor is outside the
      main-chain/independent scale entirely) -- ``human`` for humans, ``machine``
      for harness code that carries someone else's utterance without producing
      its own judgment (spirrow-mindwire T-role-null-must-become-impossible
      msg-1706 §2). Semantic enforcement of "machine ⟹ allowed_roles==[]"
      lives at the client (mindwire) because Prismind does not own the role
      vocabulary (ADR-2026-05-29-10).
    - ``persona_description`` -- optional human-readable persona note.
    ``embodiment`` was **removed** from the identity record in G1 of
    ADR-2026-05-29-12 step (iii) (spirrow-prismind
    T-adr12-g1-identity-embodiment-removal). The runtime form is
    self-declared per operation (``SessionState.embodiment`` and the
    Magickit chatroom APIs), never stored on the identity. Persisted
    records written before G1 may still carry an ``embodiment`` key;
    ``from_dict`` skips it (see there). Stored data is not rewritten: a
    stale ``"embodiment": null`` disappears on the record's next save
    (``tests/test_session_tools.py::TestIdentityEmbodimentRemoved::test_next_save_drops_stale_null_embodiment_key``).

    The persisted key is ``prismind:identity:{user}:{identity_name}``.
    ``identity_name`` is the same string that ``SessionState.author`` uses,
    which lets ``list_context_authors`` join identity onto each author entry.
    """

    identity_name: str
    user: str
    allowed_roles: list[str] = field(default_factory=list)
    independence_class: str = ""
    persona_description: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Identity":
        """Create from dictionary. Unknown keys are ignored.

        The legacy ``embodiment`` key (removed in G1) is skipped. If its
        value is anything other than ``None`` a warning names the
        identity and the value's type -- never the value itself -- because
        that value is dropped from the in-memory record and would vanish
        from storage on the record's next upsert. Pinned by
        ``tests/test_session_tools.py::TestIdentityEmbodimentRemoved::test_from_dict_warns_on_non_null_legacy_embodiment``
        and ``...::test_from_dict_skips_null_legacy_embodiment_silently``.
        """
        if "embodiment" in data and data["embodiment"] is not None:
            logger.warning(
                "identity %r: skipping removed field 'embodiment' with a "
                "non-null value of type %s (ADR-2026-05-29-12 G1); the value "
                "is not loaded",
                data.get("identity_name", ""),
                type(data["embodiment"]).__name__,
            )
        roles = data.get("allowed_roles") or []
        if isinstance(roles, str):
            roles = [r.strip() for r in roles.split(",") if r.strip()]
        return cls(
            identity_name=data.get("identity_name", ""),
            user=data.get("user", ""),
            allowed_roles=list(roles),
            independence_class=data.get("independence_class", ""),
            persona_description=data.get("persona_description", ""),
            created_at=data.get("created_at", ""),
            updated_at=data.get("updated_at", ""),
        )


def _identity_to_response_dict(identity: "Identity") -> dict[str, Any]:
    """Serialize an Identity record for outbound API responses.

    Since G1 the record has no ``embodiment`` field, so the payload carries
    no ``embodiment`` key for any identity, human or AI (the former
    human-only omit of ADR-2026-05-29-12 §3 "case 3" is now structural).
    Kept as the single response boundary for identity payloads.
    """
    return identity.to_dict()


# ===================
# Backend Interface
# ===================


class MemoryBackend(ABC):
    """Abstract base class for memory storage backends."""

    @property
    @abstractmethod
    def is_available(self) -> bool:
        """Check if the backend is available."""
        ...

    @abstractmethod
    def get(self, key: str) -> Optional[MemoryEntry]:
        """Get a value by key."""
        ...

    @abstractmethod
    def set(self, key: str, value: Any) -> MemoryOperationResult:
        """Set a value."""
        ...

    @abstractmethod
    def delete(self, key: str) -> MemoryOperationResult:
        """Delete a key."""
        ...

    @abstractmethod
    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        """List keys with optional prefix filter."""
        ...

    @abstractmethod
    def close(self) -> None:
        """Clean up resources."""
        ...


# ===================
# REST Backend
# ===================


class RestMemoryBackend(MemoryBackend):
    """REST API-based memory backend using httpx."""

    def __init__(
        self,
        base_url: str = "http://localhost:8080",
        timeout: float = 10.0,
        connect_timeout: float = 3.0,
    ):
        """Initialize the REST memory backend.

        Args:
            base_url: Memory server URL
            timeout: Request timeout in seconds
            connect_timeout: Connection check timeout in seconds
        """
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._client = httpx.Client(timeout=timeout)
        self._available = self._check_connection(connect_timeout)

    def _check_connection(self, timeout: float) -> bool:
        """Check if the Memory server is available."""
        try:
            httpx.get(
                f"{self.base_url}/health",
                timeout=timeout,
            )
            logger.info(f"REST Memory server connected: {self.base_url}")
            return True
        except Exception as e:
            logger.info(
                f"REST Memory server not available at {self.base_url}: {e} "
                "(Memory server is optional)"
            )
            return False

    @property
    def is_available(self) -> bool:
        """Check if the Memory server is available."""
        return self._available

    def close(self):
        """Close the HTTP client."""
        self._client.close()

    def _make_request(
        self,
        method: str,
        endpoint: str,
        json_data: Optional[dict] = None,
        params: Optional[dict] = None,
    ) -> Optional[dict]:
        """Make an HTTP request to the memory server with retry."""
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

        if response.status_code == 404:
            return None

        response.raise_for_status()

        if response.content:
            return response.json()
        return {}

    def get(self, key: str) -> Optional[MemoryEntry]:
        """Get a value by key."""
        try:
            result = self._make_request("GET", f"/memory/{key}")

            if result is None:
                return None

            return MemoryEntry(
                key=key,
                value=result.get("value"),
                created_at=result.get("created_at", ""),
                updated_at=result.get("updated_at", ""),
            )
        except httpx.HTTPError as e:
            logger.error(f"Failed to get memory key '{key}': {e}")
            return None

    def set(self, key: str, value: Any) -> MemoryOperationResult:
        """Set a value."""
        try:
            self._make_request(
                "POST",
                f"/memory/{key}",
                json_data={"value": value},
            )

            return MemoryOperationResult(
                success=True,
                key=key,
                message="Value set successfully",
            )
        except httpx.HTTPError as e:
            logger.error(f"Failed to set memory key '{key}': {e}")
            return MemoryOperationResult(
                success=False,
                key=key,
                message=str(e),
            )

    def delete(self, key: str) -> MemoryOperationResult:
        """Delete a key."""
        try:
            self._make_request("DELETE", f"/memory/{key}")

            return MemoryOperationResult(
                success=True,
                key=key,
                message="Key deleted successfully",
            )
        except httpx.HTTPError as e:
            logger.error(f"Failed to delete memory key '{key}': {e}")
            return MemoryOperationResult(
                success=False,
                key=key,
                message=str(e),
            )

    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        """List all keys, optionally filtered by prefix."""
        try:
            params = {}
            if prefix:
                params["prefix"] = prefix

            result = self._make_request("GET", "/memory", params=params)

            if result is None:
                return []

            return result.get("keys", [])
        except httpx.HTTPError as e:
            logger.error(f"Failed to list memory keys: {e}")
            return []


# ===================
# MCP/SSE Backend
# ===================


class McpMemoryBackend(MemoryBackend):
    """MCP-based memory backend using SSE transport."""

    def __init__(
        self,
        base_url: str = "http://localhost:8201",
        connect_timeout: float = 5.0,
    ):
        """Initialize the MCP memory backend.

        Args:
            base_url: Memory server URL (will append /sse if needed)
            connect_timeout: Connection timeout in seconds
        """
        # Ensure URL points to /sse endpoint
        self.base_url = base_url.rstrip("/")
        if not self.base_url.endswith("/sse"):
            self.sse_url = f"{self.base_url}/sse"
        else:
            self.sse_url = self.base_url

        self._session = None
        self._read_stream = None
        self._write_stream = None
        self._streams_context = None
        self._session_context = None
        self._available = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._tools: dict[str, str] = {}  # tool_name -> description

        # Initialize connection
        self._initialize_sync(connect_timeout)

    def _initialize_sync(self, timeout: float):
        """Initialize MCP connection synchronously."""
        try:
            # Create event loop for MCP operations
            try:
                self._loop = asyncio.get_event_loop()
                if self._loop.is_closed():
                    self._loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(self._loop)
            except RuntimeError:
                self._loop = asyncio.new_event_loop()
                asyncio.set_event_loop(self._loop)

            # Run async initialization with timeout
            self._loop.run_until_complete(
                asyncio.wait_for(self._connect_async(), timeout=timeout)
            )
            self._available = True
        except asyncio.TimeoutError:
            logger.info(
                f"MCP Memory server connection timeout at {self.sse_url} "
                "(Memory server is optional)"
            )
            self._available = False
        except Exception as e:
            logger.info(
                f"MCP Memory server not available at {self.sse_url}: {e} "
                "(Memory server is optional)"
            )
            self._available = False

    async def _connect_async(self):
        """Establish MCP connection asynchronously."""
        from mcp import ClientSession
        from mcp.client.sse import sse_client

        # Connect via SSE
        self._streams_context = sse_client(url=self.sse_url)
        streams = await self._streams_context.__aenter__()
        self._read_stream, self._write_stream = streams

        # Create session
        self._session_context = ClientSession(self._read_stream, self._write_stream)
        self._session = await self._session_context.__aenter__()

        # Initialize and discover tools
        await self._session.initialize()

        # Get available tools
        tools_result = await self._session.list_tools()
        for tool in tools_result.tools:
            self._tools[tool.name] = tool.description or ""

        logger.info(
            f"MCP Memory server connected: {self.sse_url} "
            f"(tools: {list(self._tools.keys())})"
        )

    def _run_async(self, coro):
        """Run async coroutine from sync context."""
        if self._loop is None or self._loop.is_closed():
            return None
        return self._loop.run_until_complete(coro)

    @property
    def is_available(self) -> bool:
        """Check if the MCP server is available."""
        return self._available

    def close(self):
        """Clean up MCP connection."""
        if self._loop and not self._loop.is_closed():
            try:
                if self._session_context:
                    self._loop.run_until_complete(
                        self._session_context.__aexit__(None, None, None)
                    )
                if self._streams_context:
                    self._loop.run_until_complete(
                        self._streams_context.__aexit__(None, None, None)
                    )
            except Exception as e:
                logger.warning(f"Error closing MCP connection: {e}")

    def _call_tool(self, tool_name: str, arguments: dict) -> Optional[str]:
        """Call an MCP tool and return the result text."""
        if not self._available or not self._session:
            return None

        try:
            result = self._run_async(
                self._session.call_tool(tool_name, arguments)
            )
            if result and result.content:
                # MCP tool results are typically TextContent
                return result.content[0].text
            return None
        except Exception as e:
            logger.error(f"MCP tool call '{tool_name}' failed: {e}")
            return None

    def get(self, key: str) -> Optional[MemoryEntry]:
        """Get a value by key via MCP tool call."""
        if not self._available:
            return None

        # Try common tool names for memory get
        for tool_name in ["memory_get", "get", "read"]:
            if tool_name in self._tools:
                result_text = self._call_tool(tool_name, {"key": key})
                if result_text:
                    try:
                        data = json.loads(result_text)
                        if data.get("found", True):  # Assume found if not specified
                            return MemoryEntry(
                                key=key,
                                value=data.get("value"),
                                created_at=data.get("created_at", ""),
                                updated_at=data.get("updated_at", ""),
                            )
                    except json.JSONDecodeError:
                        # If not JSON, treat as raw value
                        return MemoryEntry(key=key, value=result_text)
                return None

        logger.warning("No compatible 'get' tool found in MCP Memory server")
        return None

    def set(self, key: str, value: Any) -> MemoryOperationResult:
        """Set a value via MCP tool call."""
        if not self._available:
            return MemoryOperationResult(
                success=False, key=key, message="MCP not available"
            )

        # Serialize value to JSON if needed
        if not isinstance(value, str):
            value = json.dumps(value)

        # Try common tool names for memory set
        for tool_name in ["memory_set", "set", "write", "store"]:
            if tool_name in self._tools:
                result_text = self._call_tool(tool_name, {"key": key, "value": value})
                return MemoryOperationResult(
                    success=True,
                    key=key,
                    message=f"Value set via MCP ({tool_name})",
                )

        logger.warning("No compatible 'set' tool found in MCP Memory server")
        return MemoryOperationResult(
            success=False, key=key, message="No compatible set tool found"
        )

    def delete(self, key: str) -> MemoryOperationResult:
        """Delete a key via MCP tool call."""
        if not self._available:
            return MemoryOperationResult(
                success=False, key=key, message="MCP not available"
            )

        # Try common tool names for memory delete
        for tool_name in ["memory_delete", "delete", "remove"]:
            if tool_name in self._tools:
                self._call_tool(tool_name, {"key": key})
                return MemoryOperationResult(
                    success=True,
                    key=key,
                    message=f"Key deleted via MCP ({tool_name})",
                )

        logger.warning("No compatible 'delete' tool found in MCP Memory server")
        return MemoryOperationResult(
            success=False, key=key, message="No compatible delete tool found"
        )

    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        """List keys via MCP tool call."""
        if not self._available:
            return []

        # Try common tool names for memory list
        for tool_name in ["memory_list", "list", "list_keys", "keys"]:
            if tool_name in self._tools:
                args = {"prefix": prefix} if prefix else {}
                result_text = self._call_tool(tool_name, args)
                if result_text:
                    try:
                        data = json.loads(result_text)
                        return data.get("keys", [])
                    except json.JSONDecodeError:
                        pass
                return []

        logger.warning("No compatible 'list' tool found in MCP Memory server")
        return []


# ===================
# Unified Client
# ===================


class MemoryClient:
    """Client for Memory Server operations.

    Supports both REST and MCP protocols based on configuration.
    Falls back to local file storage when server is unavailable.
    """

    _FALLBACK_FILE = ".prismind_memory_cache.json"

    def __init__(
        self,
        base_url: str = "http://localhost:8080",
        timeout: float = 10.0,
        connect_timeout: float = 3.0,
        protocol: Literal["rest", "mcp"] = "rest",
        fallback_dir: Optional[str] = None,
    ):
        """Initialize the memory client.

        Args:
            base_url: Memory server URL
            timeout: Request timeout in seconds
            connect_timeout: Connection check timeout in seconds
            protocol: Protocol to use ("rest" or "mcp")
            fallback_dir: Directory for fallback file (default: current dir)
        """
        self._protocol = protocol

        if protocol == "mcp":
            self._backend: MemoryBackend = McpMemoryBackend(
                base_url=base_url,
                connect_timeout=connect_timeout,
            )
        else:
            self._backend = RestMemoryBackend(
                base_url=base_url,
                timeout=timeout,
                connect_timeout=connect_timeout,
            )

        # Setup fallback storage
        from pathlib import Path

        if fallback_dir:
            self._fallback_file = Path(fallback_dir) / self._FALLBACK_FILE
        else:
            self._fallback_file = Path(self._FALLBACK_FILE)

        self._fallback_data: dict[str, Any] = {}
        self._load_fallback_data()

        if not self._backend.is_available:
            logger.info(
                f"Memory server unavailable - using fallback: {self._fallback_file}"
            )

    def _load_fallback_data(self) -> None:
        """Load fallback data from file."""
        try:
            if self._fallback_file.exists():
                self._fallback_data = json.loads(
                    self._fallback_file.read_text(encoding="utf-8")
                )
                logger.debug(
                    f"Loaded {len(self._fallback_data)} entries from fallback"
                )
        except Exception as e:
            logger.warning(f"Failed to load fallback data: {e}")
            self._fallback_data = {}

    def _save_fallback_data(self) -> None:
        """Save fallback data to file."""
        try:
            self._fallback_file.write_text(
                json.dumps(self._fallback_data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            logger.error(f"Failed to save fallback data: {e}")

    @property
    def is_available(self) -> bool:
        """Check if the Memory server is available.

        Note: Returns True even when using fallback storage,
        as operations will still work via local file.
        """
        return self._backend.is_available or bool(self._fallback_data) or True

    @property
    def is_server_available(self) -> bool:
        """Check if the actual Memory server is available."""
        return self._backend.is_available

    def close(self):
        """Close the client and save fallback data."""
        self._save_fallback_data()
        self._backend.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    # ===================
    # Basic Operations (with fallback)
    # ===================

    def get(self, key: str) -> Optional[MemoryEntry]:
        """Get a value by key with fallback support."""
        # Try backend first
        if self._backend.is_available:
            result = self._backend.get(key)
            if result is not None:
                return result

        # Fall back to local storage
        if key in self._fallback_data:
            data = self._fallback_data[key]
            return MemoryEntry(
                key=key,
                value=data.get("value"),
                created_at=data.get("created_at", ""),
                updated_at=data.get("updated_at", ""),
            )

        return None

    def set(self, key: str, value: Any) -> MemoryOperationResult:
        """Set a value with fallback support."""
        now = datetime.now().isoformat()

        # Try backend first
        backend_success = False
        if self._backend.is_available:
            result = self._backend.set(key, value)
            backend_success = result.success

        # Always save to fallback for resilience
        existing = self._fallback_data.get(key, {})
        self._fallback_data[key] = {
            "value": value,
            "created_at": existing.get("created_at", now),
            "updated_at": now,
        }
        self._save_fallback_data()

        if backend_success:
            return MemoryOperationResult(
                success=True,
                key=key,
                message="Value set (server + fallback)",
            )
        else:
            return MemoryOperationResult(
                success=True,
                key=key,
                message="Value set (fallback only)",
            )

    def delete(self, key: str) -> MemoryOperationResult:
        """Delete a key with fallback support."""
        # Try backend
        if self._backend.is_available:
            self._backend.delete(key)

        # Delete from fallback
        if key in self._fallback_data:
            del self._fallback_data[key]
            self._save_fallback_data()

        return MemoryOperationResult(
            success=True,
            key=key,
            message="Key deleted",
        )

    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        """List all keys, optionally filtered by prefix."""
        keys = set()

        # Get from backend
        if self._backend.is_available:
            keys.update(self._backend.list_keys(prefix))

        # Merge with fallback keys
        for key in self._fallback_data.keys():
            if prefix is None or key.startswith(prefix):
                keys.add(key)

        return sorted(keys)

    # =======================
    # Session State Operations
    # =======================

    def _session_key(
        self, project: str, user: str, author: str = "", thread: str = ""
    ) -> str:
        """Generate session state key.

        When ``author`` is empty the legacy key format
        (``prismind:session:{project}:{user}``) is used so that sessions saved
        before context-author partitioning remain readable. When ``author`` is
        given it becomes the last key segment, allowing multiple independent
        contexts (one per author/role) under the same project+user.

        When ``thread`` is non-empty the key is
        ``prismind:thread_session:{project}:{user}:{author}:{thread}``; with
        ``thread`` empty it is the same string as before threads existed
        (``tests/test_session_thread_partition.py::TestT4Legacy``). Invalid
        ``(author, thread)`` pairs raise ``ValueError`` (see
        ``validate_session_partition``).
        """
        validate_session_partition(author, thread)
        if thread:
            return f"{THREAD_SESSION_KEY_PREFIX}{project}:{user}:{author}:{thread}"
        if author:
            return f"prismind:session:{project}:{user}:{author}"
        return f"prismind:session:{project}:{user}"

    def get_session_state(
        self,
        project: str,
        user: str,
        author: str = "",
        thread: str = "",
    ) -> Optional[SessionState]:
        """Get session state for one project/user/author/thread key.

        Reads exactly that key: a thread record that does not exist answers
        ``None`` and is not filled from the author-level record
        (``tests/test_session_thread_partition.py::TestT11PartitionMatchesKey``).
        """
        key = self._session_key(project, user, author, thread)
        entry = self.get(key)

        if entry is None or entry.value is None:
            return None

        # Handle both dict and string values
        if isinstance(entry.value, str):
            try:
                value = json.loads(entry.value)
            except json.JSONDecodeError:
                return None
        else:
            value = entry.value

        return SessionState.from_dict(value)

    def save_session_state(
        self,
        state: SessionState,
    ) -> MemoryOperationResult:
        """Save session state under the key its project/user/author/thread name."""
        key = self._session_key(
            state.project, state.user, state.author, state.thread
        )
        state.updated_at = datetime.now().isoformat()

        return self.set(key, state.to_dict())

    def delete_session_state(
        self,
        project: str,
        user: str,
        author: str = "",
        thread: str = "",
    ) -> MemoryOperationResult:
        """Delete the one session key the project/user/author/thread name."""
        key = self._session_key(project, user, author, thread)
        return self.delete(key)

    # =============================
    # Current Project Operations
    # =============================

    def _current_project_key(self, user: str) -> str:
        """Generate current project key."""
        return f"prismind:current_project:{user}"

    def get_current_project(self, user: str) -> Optional[CurrentProject]:
        """Get the current project for a user."""
        key = self._current_project_key(user)
        entry = self.get(key)

        if entry is None or entry.value is None:
            return None

        # Handle both dict and string values
        if isinstance(entry.value, str):
            try:
                value = json.loads(entry.value)
            except json.JSONDecodeError:
                return None
        else:
            value = entry.value

        return CurrentProject.from_dict(value)

    def set_current_project(
        self,
        user: str,
        project_id: str,
    ) -> MemoryOperationResult:
        """Set the current project for a user."""
        key = self._current_project_key(user)
        value = CurrentProject(
            project_id=project_id,
            switched_at=datetime.now().isoformat(),
        )

        return self.set(key, value.to_dict())

    def clear_current_project(self, user: str) -> MemoryOperationResult:
        """Clear the current project for a user."""
        key = self._current_project_key(user)
        return self.delete(key)

    # =======================
    # Utility Methods
    # =======================

    def get_all_sessions_for_project(
        self,
        project: str,
    ) -> list[SessionState]:
        """Get all session states for a project, legacy and thread keys alike."""
        sessions = []
        for prefix in (SESSION_KEY_PREFIX, THREAD_SESSION_KEY_PREFIX):
            for key in self.list_keys(f"{prefix}{project}:"):
                state = self._load_listed_session(key)
                if state is not None:
                    sessions.append(state)

        return sessions

    def _load_listed_session(self, key: str) -> Optional[SessionState]:
        """Read one listed session key; empty or undecodable values are skipped."""
        entry = self.get(key)
        if not (entry and entry.value):
            return None
        return self._load_session_entry_value(entry.value)

    @staticmethod
    def _load_session_entry_value(raw: Any) -> Optional[SessionState]:
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError:
                return None
        return SessionState.from_dict(raw)

    def get_all_sessions_for_user(
        self,
        user: str,
    ) -> list[SessionState]:
        """Get all session states for a user across projects.

        Filters on the stored ``user`` field rather than the key suffix, since
        context-author partitioning makes the key end with the author segment
        instead of the user.
        """
        sessions = []
        for prefix in (SESSION_KEY_PREFIX, THREAD_SESSION_KEY_PREFIX):
            for key in self.list_keys(prefix):
                state = self._load_listed_session(key)
                if state is not None and state.user == user:
                    sessions.append(state)

        return sessions

    # =======================
    # Identity Operations
    # =======================

    def _identity_key(self, user: str, identity_name: str) -> str:
        """Generate identity record key (project-independent)."""
        return f"prismind:identity:{user}:{identity_name}"

    def get_identity(self, user: str, identity_name: str) -> Optional[Identity]:
        """Get a saved identity record by (user, identity_name)."""
        if not user or not identity_name:
            return None
        entry = self.get(self._identity_key(user, identity_name))
        if entry is None or entry.value is None:
            return None
        value = entry.value
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                return None
        return Identity.from_dict(value)

    def save_identity(self, identity: Identity) -> MemoryOperationResult:
        """Persist an identity record. Sets timestamps on the in-memory object."""
        if not identity.user or not identity.identity_name:
            return MemoryOperationResult(
                success=False,
                key="",
                message="identity.user and identity.identity_name are required",
            )

        now = datetime.now().isoformat()
        if not identity.created_at:
            existing = self.get_identity(identity.user, identity.identity_name)
            identity.created_at = existing.created_at if existing and existing.created_at else now
        identity.updated_at = now

        key = self._identity_key(identity.user, identity.identity_name)
        return self.set(key, identity.to_dict())

    def delete_identity(self, user: str, identity_name: str) -> MemoryOperationResult:
        """Delete a saved identity record."""
        return self.delete(self._identity_key(user, identity_name))

    def list_identities(self, user: str = "") -> list[Identity]:
        """List saved identities, optionally filtered by user."""
        prefix = f"prismind:identity:{user}:" if user else "prismind:identity:"
        out: list[Identity] = []
        for key in self.list_keys(prefix):
            entry = self.get(key)
            if not (entry and entry.value):
                continue
            value = entry.value
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except json.JSONDecodeError:
                    continue
            out.append(Identity.from_dict(value))
        return out

    def list_context_authors(
        self,
        project: str,
        user: str = "",
    ) -> list[dict[str, Any]]:
        """List the distinct context authors that have saved state for a project.

        Used to surface which roles/authors already have a persisted context so
        callers can avoid creating duplicates from naming variations and can
        verify whether their own author's context exists.

        Args:
            project: Project to inspect.
            user: Optional user filter (empty = all users for the project).

        Returns:
            One dict per distinct author, each with ``author`` (empty string for
            legacy/default contexts), ``user``, ``updated_at``, ``current_task``
            and ``current_phase``, sorted most-recently-updated first.
        """
        states = self.get_all_sessions_for_project(project)
        if user:
            states = [s for s in states if s.user == user]

        # Keep the most recent state per (user, author) pair.
        by_author: dict[tuple[str, str], SessionState] = {}
        for state in states:
            ident = (state.user, state.author)
            existing = by_author.get(ident)
            if existing is None or (state.updated_at or "") > (existing.updated_at or ""):
                by_author[ident] = state

        authors: list[dict[str, Any]] = []
        for s in by_author.values():
            entry: dict[str, Any] = {
                "author": s.author,
                "user": s.user,
                "updated_at": s.updated_at,
                "current_task": s.current_task,
                "current_phase": s.current_phase,
                "identity": None,
            }
            # Join identity record if present. Lookup is cheap (key-based) and
            # lets callers see allowed_roles / persona_description without a
            # second round-trip. Authors that pre-date identity records simply
            # carry identity=None.
            if s.author and s.user:
                ident = self.get_identity(s.user, s.author)
                if ident is not None:
                    entry["identity"] = _identity_to_response_dict(ident)
            authors.append(entry)

        authors.sort(key=lambda a: a["updated_at"] or "", reverse=True)
        return authors

    # =======================
    # Recent Knowledge Cache
    # =======================

    _RECENT_KNOWLEDGE_INDEX_KEY = "prismind:recent_knowledge_index"
    _MAX_CACHED_KNOWLEDGE = 50  # Maximum entries to keep in cache

    def cache_recent_knowledge(
        self,
        knowledge_id: str,
        content: str,
        metadata: dict,
        project: Optional[str] = None,
    ) -> MemoryOperationResult:
        """Cache recently added knowledge for immediate search availability.

        Args:
            knowledge_id: Knowledge entry ID
            content: Knowledge content
            metadata: Knowledge metadata
            project: Related project

        Returns:
            MemoryOperationResult
        """
        # Save the knowledge data
        data_key = f"prismind:recent_knowledge:{knowledge_id}"
        value = {
            "knowledge_id": knowledge_id,
            "content": content,
            "metadata": metadata,
            "project": project or "",
            "cached_at": datetime.now().isoformat(),
        }
        result = self.set(data_key, value)

        if result.success:
            # Update the index (list of cached IDs)
            index_entry = self.get(self._RECENT_KNOWLEDGE_INDEX_KEY)
            if index_entry and index_entry.value:
                index = index_entry.value
                if isinstance(index, str):
                    try:
                        index = json.loads(index)
                    except json.JSONDecodeError:
                        index = []
            else:
                index = []

            # Add new ID at the beginning, remove duplicates
            if knowledge_id in index:
                index.remove(knowledge_id)
            index.insert(0, knowledge_id)

            # Trim to max size
            if len(index) > self._MAX_CACHED_KNOWLEDGE:
                # Remove oldest entries
                for old_id in index[self._MAX_CACHED_KNOWLEDGE:]:
                    self.delete(f"prismind:recent_knowledge:{old_id}")
                index = index[:self._MAX_CACHED_KNOWLEDGE]

            self.set(self._RECENT_KNOWLEDGE_INDEX_KEY, index)

        return result

    def get_recent_knowledge(
        self,
        project: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict]:
        """Get recently cached knowledge entries.

        Args:
            project: Filter by project (None for all)
            limit: Maximum entries to return

        Returns:
            List of knowledge entries
        """
        # Get the index of cached IDs
        index_entry = self.get(self._RECENT_KNOWLEDGE_INDEX_KEY)
        if not index_entry or not index_entry.value:
            return []

        index = index_entry.value
        if isinstance(index, str):
            try:
                index = json.loads(index)
            except json.JSONDecodeError:
                return []

        entries = []
        for knowledge_id in index:
            if len(entries) >= limit:
                break

            data_key = f"prismind:recent_knowledge:{knowledge_id}"
            entry = self.get(data_key)
            if entry and entry.value:
                value = entry.value
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except json.JSONDecodeError:
                        continue

                # Filter by project if specified
                if project:
                    entry_project = value.get("project", "")
                    if entry_project != project and entry_project != "":
                        continue

                entries.append(value)

        return entries

    def clear_recent_knowledge(
        self,
        knowledge_id: Optional[str] = None,
    ) -> int:
        """Clear recent knowledge cache.

        Args:
            knowledge_id: Specific ID to clear (None for all)

        Returns:
            Number of entries cleared
        """
        if knowledge_id:
            # Remove specific entry
            data_key = f"prismind:recent_knowledge:{knowledge_id}"
            result = self.delete(data_key)

            # Update index
            index_entry = self.get(self._RECENT_KNOWLEDGE_INDEX_KEY)
            if index_entry and index_entry.value:
                index = index_entry.value
                if isinstance(index, str):
                    try:
                        index = json.loads(index)
                    except json.JSONDecodeError:
                        index = []
                if knowledge_id in index:
                    index.remove(knowledge_id)
                    self.set(self._RECENT_KNOWLEDGE_INDEX_KEY, index)

            return 1 if result.success else 0

        # Clear all
        index_entry = self.get(self._RECENT_KNOWLEDGE_INDEX_KEY)
        if not index_entry or not index_entry.value:
            return 0

        index = index_entry.value
        if isinstance(index, str):
            try:
                index = json.loads(index)
            except json.JSONDecodeError:
                return 0

        count = 0
        for kid in index:
            result = self.delete(f"prismind:recent_knowledge:{kid}")
            if result.success:
                count += 1

        # Clear the index
        self.delete(self._RECENT_KNOWLEDGE_INDEX_KEY)

        return count
