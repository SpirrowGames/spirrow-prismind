"""Prismind's principal socket: Phase 2a of T-prismind-session-user-from-authenticated-principal.

Ruling B (msg-499) puts the authenticated path from Magickit to Prismind on a
Unix socket whose peer is identified by the kernel (``SO_PEERCRED``), not on
a shared secret. This module holds the parts of that listener that decide
who may connect and how the socket comes to exist. Serving MCP on it lives
in :mod:`spirrow_prismind.transport`; building a ``CallAuth`` from the
asserted principal lives in :mod:`spirrow_prismind.server`.

The design is r12 (msg-777 §2) as amended by r13 (msg-839), r14 (msg-841),
r15 (msg-843) and r16 (msg-845), reviewed by Einstein through round 18
(msg-846):

- **One activation mechanism, one fixed path.** The directory
  ``/run/spirrow-prismind`` is created by root through ``tmpfiles.d``
  (``deploy/spirrow-prismind-principal.tmpfiles.conf``) as
  ``spirrow-prismind:prismind-principal`` mode ``2750``. Prismind binds the
  socket itself; there is no ``.socket`` unit and no configurable path.
- **Prismind keeps its private effective group** (r14 Obj-15-1). The socket
  gets the group ``prismind-principal`` from the setgid directory, so
  Prismind never calls ``chown``.
- **Startup order** (r14): the directory is checked with ``lstat``; an
  existing entry at the socket path is removed only if it is a socket owned
  by Prismind's own uid; the socket is bound under umask ``0117``; the bound
  socket is checked with ``lstat`` (owner, group, mode ``0660``); only then
  does the caller ``listen``. Any difference refuses to start.
- **Who may connect is set by file permissions; who may assert a principal
  is set only by the peer uid** (r13 Obj-14-1). Every accepted connection
  whose ``SO_PEERCRED`` uid is not the configured Magickit uid is closed
  before any HTTP or MCP processing (see :func:`peer_checked_protocol`).
- **The allowed uid is validated before the listener starts** (r12): unset,
  ``0``, Prismind's own uid or ``sgadmin``'s uid refuse to start.

Asserting a principal grants no right to administer identities (ADR-10,
ADR-25, ADR-27 as cited in the thread): ``upsert_identity`` stays refused on
this transport (``call_auth.NETWORK_REFUSED_TOOLS``).
"""

from __future__ import annotations

import logging
import os
import socket
import stat
import struct
from dataclasses import dataclass
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

#: Fixed by design (r12 Obj-13-1): no configuration names another path.
PRINCIPAL_SOCKET_DIR = "/run/spirrow-prismind"
PRINCIPAL_SOCKET_PATH = PRINCIPAL_SOCKET_DIR + "/principal.sock"

#: The group whose members may connect. Its only member is Magickit's account
#: (r12 Tier-C line); membership evidence is thread P's acceptance.
PRINCIPAL_GROUP = "prismind-principal"

#: The account that may never be the asserting peer (ruling B: Magickit runs
#: as a dedicated non-sgadmin user).
SGADMIN_ACCOUNT = "sgadmin"

#: Directory: owner rwx, group r-x, setgid so the socket inherits the group.
DIR_MODE = 0o2750
#: Socket: owner and group read/write, nothing for others.
SOCKET_MODE = 0o660
#: The umask in force while binding, so the socket is born ``0660``.
BIND_UMASK = 0o117

#: The ``_meta`` key under which Magickit asserts the principal (r3 msg-520).
PRINCIPAL_META_KEY = "prismind/principal_user"

_UCRED = struct.Struct("3i")  # struct ucred: pid, uid, gid


class PrincipalSocketError(RuntimeError):
    """The principal socket refuses to start. Nothing is listening."""


@dataclass(frozen=True)
class ListenerIdentity:
    """Who owns the endpoint and who may assert a principal through it."""

    owner_uid: int
    group_gid: int
    allowed_uid: int


def validate_allowed_uid(
    allowed_uid: Any, *, self_uid: int, forbidden_uids: Iterable[int] = ()
) -> int:
    """Return ``allowed_uid`` if it may assert principals, else raise.

    Refused: a missing or non-integer value, ``0``, Prismind's own uid, and
    any uid in ``forbidden_uids`` (production passes ``sgadmin``'s). Pinned
    by ``tests/test_principal_socket.py::TestValidateAllowedUid``.
    """
    if isinstance(allowed_uid, bool) or not isinstance(allowed_uid, int):
        raise PrincipalSocketError(
            f"principal peer uid must be an integer, got {allowed_uid!r}"
        )
    if allowed_uid <= 0:
        raise PrincipalSocketError(
            f"principal peer uid {allowed_uid} is root or invalid"
        )
    if allowed_uid == self_uid:
        raise PrincipalSocketError(
            "principal peer uid is Prismind's own uid; Prismind may not "
            "assert principals to itself"
        )
    if allowed_uid in set(forbidden_uids):
        raise PrincipalSocketError(
            f"principal peer uid {allowed_uid} is a forbidden account"
        )
    return allowed_uid


def check_runtime_dir(path: str, *, owner_uid: int, group_gid: int) -> None:
    """Refuse to start unless ``path`` is the provisioned runtime directory.

    It must be a real directory (not a symlink), owned by ``owner_uid``,
    with group ``group_gid`` and mode exactly ``2750``. Pinned by
    ``tests/test_principal_socket.py::TestRuntimeDir``.
    """
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise PrincipalSocketError(
            f"principal socket directory {path} is unavailable: {exc}"
        ) from exc
    problems = []
    if not stat.S_ISDIR(st.st_mode):
        problems.append("not a directory")
    if st.st_uid != owner_uid:
        problems.append(f"owner uid {st.st_uid} != {owner_uid}")
    if st.st_gid != group_gid:
        problems.append(f"group gid {st.st_gid} != {group_gid}")
    if stat.S_IMODE(st.st_mode) != DIR_MODE:
        problems.append(f"mode {stat.S_IMODE(st.st_mode):o} != {DIR_MODE:o}")
    if problems:
        raise PrincipalSocketError(
            f"principal socket directory {path}: " + "; ".join(problems)
        )


def clear_stale_socket(path: str, *, owner_uid: int) -> None:
    """Remove a socket left at ``path`` by an earlier Prismind, or refuse.

    Nothing at ``path``: nothing to do. A socket owned by ``owner_uid``:
    unlinked. Anything else (another owner, a regular file, a symlink, a
    directory): refuse to start and leave it in place. Pinned by
    ``tests/test_principal_socket.py::TestStaleSocket``.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISSOCK(st.st_mode) and st.st_uid == owner_uid:
        os.unlink(path)
        return
    raise PrincipalSocketError(
        f"{path} exists and is not a socket owned by uid {owner_uid}; "
        "refusing to replace it"
    )


def bind_principal_socket(path: str, *, owner_uid: int, group_gid: int) -> socket.socket:
    """Bind (but do not listen on) the principal socket at ``path``.

    Binds under umask ``0117``, then requires with ``lstat`` that the socket
    is owned by ``owner_uid``, has group ``group_gid`` (inherited from the
    setgid directory) and mode ``0660``. On any difference the socket is
    unlinked and closed and startup is refused. Pinned by
    ``tests/test_principal_socket.py::TestBind``.

    ``os.umask`` is process-wide: call this during startup, before other
    threads create files.
    """
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        old = os.umask(BIND_UMASK)
        try:
            sock.bind(path)
        finally:
            os.umask(old)
        st = os.lstat(path)
        problems = []
        if not stat.S_ISSOCK(st.st_mode):
            problems.append("not a socket")
        if st.st_uid != owner_uid:
            problems.append(f"owner uid {st.st_uid} != {owner_uid}")
        if st.st_gid != group_gid:
            problems.append(f"group gid {st.st_gid} != {group_gid}")
        if stat.S_IMODE(st.st_mode) != SOCKET_MODE:
            problems.append(
                f"mode {stat.S_IMODE(st.st_mode):o} != {SOCKET_MODE:o}"
            )
        if problems:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise PrincipalSocketError(
                f"principal socket {path}: " + "; ".join(problems)
            )
    except BaseException:
        sock.close()
        raise
    return sock


def open_principal_listener(
    dir_path: str,
    socket_path: str,
    identity: ListenerIdentity,
    *,
    backlog: int = 128,
) -> socket.socket:
    """Run the startup sequence and return a listening socket.

    1. :func:`check_runtime_dir`; 2. :func:`clear_stale_socket`;
    3–4. :func:`bind_principal_socket`; 5. ``listen``. The allowed uid is
    validated separately, by :func:`validate_allowed_uid`, before this runs
    (see :func:`resolve_production_identity`).
    """
    check_runtime_dir(
        dir_path, owner_uid=identity.owner_uid, group_gid=identity.group_gid
    )
    clear_stale_socket(socket_path, owner_uid=identity.owner_uid)
    sock = bind_principal_socket(
        socket_path, owner_uid=identity.owner_uid, group_gid=identity.group_gid
    )
    try:
        sock.listen(backlog)
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


def resolve_production_identity(allowed_uid: Any) -> ListenerIdentity:
    """The production identity: own uid, ``prismind-principal``, validated peer.

    Refuses to start if the group does not exist or the allowed uid is
    forbidden (:func:`validate_allowed_uid`, with ``sgadmin``'s uid in the
    forbidden set when that account exists).
    """
    import grp
    import pwd

    self_uid = os.getuid()
    forbidden = []
    try:
        forbidden.append(pwd.getpwnam(SGADMIN_ACCOUNT).pw_uid)
    except KeyError:
        pass
    allowed = validate_allowed_uid(
        allowed_uid, self_uid=self_uid, forbidden_uids=forbidden
    )
    try:
        gid = grp.getgrnam(PRINCIPAL_GROUP).gr_gid
    except KeyError as exc:
        raise PrincipalSocketError(
            f"group {PRINCIPAL_GROUP} does not exist"
        ) from exc
    return ListenerIdentity(owner_uid=self_uid, group_gid=gid, allowed_uid=allowed)


def peer_uid(sock: socket.socket) -> int:
    """The uid the kernel reports for the peer of a connected Unix socket."""
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _UCRED.size)
    _pid, uid, _gid = _UCRED.unpack(raw)
    return uid


def peer_checked_protocol(base: type, allowed_uid: int) -> type:
    """Wrap an asyncio HTTP protocol class so only ``allowed_uid`` gets HTTP.

    ``connection_made`` reads ``SO_PEERCRED`` from the accepted socket. A
    peer whose uid is not ``allowed_uid`` (or whose uid cannot be read) is
    aborted there, before the base protocol is set up, so no byte it sends
    is parsed and nothing is answered. Pinned on a real listener by
    ``tests/test_principal_socket.py::TestRealListener::test_other_uid_is_closed_before_http``.
    """

    class PeerCheckedProtocol(base):  # type: ignore[misc, valid-type]
        _peer_rejected = False

        def connection_made(self, transport: Any) -> None:
            sock = transport.get_extra_info("socket")
            uid: Optional[int]
            try:
                uid = peer_uid(sock) if sock is not None else None
            except OSError:
                uid = None
            if uid != allowed_uid:
                self._peer_rejected = True
                logger.warning(
                    "principal socket: refused peer uid %s (allowed %s)",
                    uid,
                    allowed_uid,
                )
                transport.abort()
                return
            super().connection_made(transport)

        def data_received(self, data: bytes) -> None:
            if self._peer_rejected:
                return
            super().data_received(data)

        def eof_received(self) -> Any:
            if self._peer_rejected:
                return None
            return super().eof_received()

        def connection_lost(self, exc: Optional[BaseException]) -> None:
            if self._peer_rejected:
                return
            super().connection_lost(exc)

    PeerCheckedProtocol.__name__ = f"PeerChecked{base.__name__}"
    return PeerCheckedProtocol
