"""Who a tool call acts for (T-prismind-session-user-from-authenticated-principal).

PR-1a of that thread (design r3 msg-520, amended by r4 msg-522, r5 msg-524,
r6 msg-526, r7 msg-529 and r8 msg-531). It ships no credential (ruling B,
msg-499). It builds the one place where a later phase closes the
cross-user window:

- Every registered tool is classified ``user_scoped`` or ``unscoped`` next to
  its ``Tool(...)`` (``server.TOOLS``). A ``user_scoped`` tool selects a user
  per call; an ``unscoped`` one never reads ``user`` from its arguments.
- Each call carries a :class:`CallAuth` as an explicit argument (no
  contextvar: tool bodies run on a worker thread). ``server._dispatch_tool``
  is the one place a missing one is built, from the transport the server
  answers on (``server._call_auth``); the layers below require it.
- ``server._effective_user`` is the only code that reads ``user`` from the
  arguments. It handles three states:
  - stdio with a principal (the configured ``user_name``): one uniform rule
    for every ``user_scoped`` tool;
  - stdio with no usable ``user_name``: every ``user_scoped`` call is
    refused with ``principal_required``;
  - the network app (``unauthenticated-legacy``): :data:`LEGACY_USER`, frozen
    per tool from the base revision ``d3688d5`` (``origin/develop``), so the
    user each network call acts for is the base's. The network behaviours
    that do change are the PR-1b exception below and the restored
    ``delete_knowledge`` (see :data:`LEGACY_USER`).

PR-1b (design r10 msg-600, r11 msg-602) adds :data:`NETWORK_REFUSED_TOOLS`:
the network app refuses ``upsert_identity`` outright, before the resolver.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional

from mcp.types import Tool

USER_SCOPED = "user_scoped"
UNSCOPED = "unscoped"

@dataclass(frozen=True)
class ClassifiedTool:
    """A ``Tool`` with its declared classification, before the inventory is built."""

    scope: str
    tool: Tool


def user_scoped(tool: Tool) -> ClassifiedTool:
    """Declare that ``tool`` selects a user per call."""
    return ClassifiedTool(USER_SCOPED, tool)


def unscoped(tool: Tool) -> ClassifiedTool:
    """Declare that ``tool`` never reads ``user`` from its arguments."""
    return ClassifiedTool(UNSCOPED, tool)


def build_inventory(
    classified: Iterable[ClassifiedTool],
) -> tuple[list[Tool], dict[str, str]]:
    """Return ``(tools, tool name -> scope)`` for one tool list.

    Nothing is kept between calls, so building the list again (for example
    on a module reload) starts from empty. A name declared twice in the same
    list raises ``ValueError``. Pinned by
    ``tests/test_call_auth.py::TestClassificationCoverage::test_inventory_rejects_duplicates_and_rebuilds``.
    """
    tools: list[Tool] = []
    scopes: dict[str, str] = {}
    for entry in classified:
        if entry.tool.name in scopes:
            raise ValueError(f"tool {entry.tool.name!r} classified twice")
        scopes[entry.tool.name] = entry.scope
        tools.append(entry.tool)
    return tools, scopes


MODE_STDIO = "stdio"
MODE_LEGACY = "unauthenticated-legacy"
#: Phase 2a: a call on the principal socket, whose peer uid the kernel
#: reported as Magickit's (``principal_socket.peer_checked_protocol``).
MODE_PRINCIPAL = "uds-principal"

#: Modes that arrive over the network rather than the local operator's stdio.
#: ``NETWORK_REFUSED_TOOLS`` applies to every one of them (r4 A10: identity
#: writes are refused on the principal socket too, Magickit's uid included).
NETWORK_MODES = frozenset({MODE_LEGACY, MODE_PRINCIPAL})

#: Modes whose principal, when present, the uniform resolver applies to.
AUTHENTICATED_MODES = frozenset({MODE_STDIO, MODE_PRINCIPAL})


@dataclass(frozen=True)
class CallAuth:
    """The caller of one tool call. Built fresh for every MCP message.

    ``principal`` is the user the call acts for when the transport vouches
    for one; ``None`` on the network app until it can (Phase 2). A stdio
    CallAuth whose ``principal`` is ``None`` means no usable ``user_name``
    is configured: its ``user_scoped`` calls are refused with
    ``principal_required`` (``server._effective_user``).
    """

    principal: Optional[str]
    mode: str

    def __post_init__(self) -> None:
        if self.mode in AUTHENTICATED_MODES:
            # One definition of a usable principal for every mode that can
            # carry one (stdio's user_name, the principal socket's _meta).
            if self.principal is not None and not _usable(self.principal):
                raise ValueError(
                    f"a {self.mode} principal must be a non-blank string or None"
                )
        elif self.mode == MODE_LEGACY:
            if self.principal is not None:
                raise ValueError("an unauthenticated-legacy CallAuth has no principal")
        else:
            raise ValueError(f"unknown CallAuth mode {self.mode!r}")

    @classmethod
    def stdio(cls, user_name: Optional[str]) -> "CallAuth":
        """The local operator interface: its principal is the configured user.

        A missing, empty or whitespace-only ``user_name`` gives no principal.
        """
        return cls(
            principal=user_name if _usable(user_name) else None, mode=MODE_STDIO
        )

    @classmethod
    def uds(cls, asserted: object) -> "CallAuth":
        """A call on the principal socket, with the principal Magickit asserted.

        ``asserted`` is the raw ``_meta["prismind/principal_user"]`` value.
        Anything but a non-blank string gives no principal, so every
        ``user_scoped`` call is refused with ``principal_required``
        (``tests/test_principal_auth.py::TestDispatchOnPrincipalSocket``).
        """
        return cls(
            principal=asserted if _usable(asserted) else None, mode=MODE_PRINCIPAL
        )

    @classmethod
    def legacy(cls) -> "CallAuth":
        """The network app before Phase 2: no principal, legacy table applies."""
        return cls(principal=None, mode=MODE_LEGACY)


def _usable(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


# Legacy behaviour, frozen per tool from d3688d5 (design r4 B13, r8 A14 table).
LEGACY_CONSUMES_USER = "consumes_user"  # base passes the caller's ``user`` on
LEGACY_IGNORES_USER = "ignores_user"  # base never reads ``user``: the default applies
# F1 (T-prismind-forward-caller-user, PR #49), merged on top of this table.
# The follow-up's "base with #49" rule (its msg-524, Obj-4-1) copies F1's
# selection and refusal rules unchanged into the legacy column:
LEGACY_F1_SELECTS_USER = "f1_selects_user"  # start_session: the caller's ``user`` selects the partition read
LEGACY_F1_REQUIRES_USER = "f1_requires_user"  # session writes: ``user`` is checked, never selects

#: Every ``user_scoped`` tool has exactly one entry
#: (tests/test_call_auth.py::TestClassificationCoverage::test_legacy_table_covers_every_user_scoped_tool).
#: Network compatibility with the base is pinned by tests/test_legacy_user_frozen.py.
LEGACY_USER: dict[str, str] = {
    "list_sessions": LEGACY_CONSUMES_USER,
    "delete_session": LEGACY_CONSUMES_USER,
    "get_identity": LEGACY_CONSUMES_USER,
    # Unreached on the network since PR-1b: NETWORK_REFUSED_TOOLS refuses
    # upsert_identity before the resolver. Kept so the table stays the
    # frozen base record and the coverage test stays one rule.
    "upsert_identity": LEGACY_CONSUMES_USER,
    "update_task_status": LEGACY_CONSUMES_USER,
    "add_task": LEGACY_CONSUMES_USER,
    "get_task": LEGACY_CONSUMES_USER,
    "delete_task": LEGACY_CONSUMES_USER,
    "update_task": LEGACY_CONSUMES_USER,
    # d3688d5 ignored ``user`` on these four; F1 (#49) changed them, and the
    # follow-up's "base with #49" rule (msg-524) keeps F1's rules here.
    "start_session": LEGACY_F1_SELECTS_USER,
    "end_session": LEGACY_F1_REQUIRES_USER,
    "save_session": LEGACY_F1_REQUIRES_USER,
    "update_session_progress": LEGACY_F1_REQUIRES_USER,
    "list_context_authors": LEGACY_IGNORES_USER,
    # Deliberate exception to the d3688d5 freeze: delete_knowledge failed on
    # every MCP call there (its dispatch branch named an undefined ``user``),
    # so there is no base behaviour to freeze. It is restored by
    # spirrow-prismind/T-prismind-delete-knowledge-restoration (ruling A
    # msg-829, mapped onto the transport modes by msg-898 / msg-901): on the
    # legacy TCP/SSE app a call without a principal deletes by ID only and
    # the caller's ``user`` is never passed on. This entry goes away with the
    # legacy mode in Phase 2b (completion condition recorded in
    # T-prismind-session-user-from-authenticated-principal msg-864). That it
    # is the only exception is pinned by
    # tests/test_delete_knowledge_restoration.py::test_legacy_freeze_exceptions_are_only_delete_knowledge.
    "delete_knowledge": LEGACY_IGNORES_USER,
}

#: Tools refused on the network transports (``NETWORK_MODES``: the legacy TCP
#: app and, from Phase 2a, the principal socket) only,
#: before any user is resolved: tool name -> (error code, message). PR-1b
#: (design r10 B32 msg-600, contract r11 msg-602): the network app does not
#: write identities at all -- no creation, no update, whatever the
#: arguments. stdio is not affected. A call that reaches dispatch gets the
#: code below; one that the MCP schema refuses first is refused there, and
#: in both cases nothing is stored. Pinned by
#: tests/test_identity_network_refusal.py::TestNetworkDispatchRefusal::test_refused_and_store_unchanged.
NETWORK_REFUSED_TOOLS: dict[str, tuple[str, str]] = {
    "upsert_identity": (
        "identity_write_not_available_on_network",
        "upsert_identity is not available on the network transport; "
        "registering or updating an identity through it is refused and "
        "nothing is written",
    ),
}


class UserAuthError(Exception):
    """A call refused for who it acts for, before any store access."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def response(self) -> dict[str, Any]:
        return {"success": False, "error": self.code, "message": self.message}


def is_producer(auth: Optional["CallAuth"]) -> bool:
    """Decision 1 of ``update_wiki_page``: is this call the Magickit producer?

    Always ``False`` for now, so the operation is refused with
    ``unauthorized`` before any input check or store access. Prismind cannot
    yet tell a call the authenticated Magickit service makes as the producer
    from one it relays for a normal request: ``CallAuth`` carries no such
    distinction, and a missing ``principal`` is not evidence of the producer
    (thread T-prismind-idempotent-atomic-update msg-869 §0, msg-871 R8). A
    call that cannot be classified is refused. PR-B replaces this once the
    session-user thread supplies that distinction; until then
    ``update_wiki_page`` is in no transport's tool list either. Pinned by
    tests/test_wiki_update.py::TestUnauthorized::test_refused_without_store_access.
    """
    return False
