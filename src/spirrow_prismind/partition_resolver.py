"""Author partition resolver (ADR-2026-05-29-11, Prismind side).

ADR-2026-05-29-11 makes the Prismind resolver layer the single place where an
input author is resolved to a known, canonical identity partition, strict by
default (no silent creation of a new partition on a mismatch). The text this
module follows is the one quoted in thread T-prismind-session-thread-partition
(msg-184, quoting spirrow-mindwire T-author-partition-key-normalization
msg-324); the design is that thread's revision 4 (msg-199 P6 + msg-201 §1).

Scope today: only the thread session namespace calls ``resolve_partition``
(``SessionTools._canonicalize_author``). ``check_identity_set`` is used by
the read-only census ``scripts/adr11_author_census.py``. ``upsert_identity``
and ``list_context_authors`` are wired in a later step of thread
T-prismind-adr11-resolver-remaining-paths; the legacy session keys stay
exact-match by that thread's decision (msg-300).

There is no ``create_if_missing`` here: an unknown author is always rejected.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

_SEPARATORS = re.compile(r"[\s_\-]+")

# Normalised alias -> canonical identity_name.
#
# Only aliases the ADR text names explicitly belong here; a suffix rule
# ("strip ``_main``") is deliberately not used, because ADR-11 policy A does
# not absorb near matches (wrong-partition contamination).
#   - ``bohr_main`` -> ``Bohr``: ADR-2026-05-29-11 msg-324 policy A.
# An alias resolves only when its target is a registered identity of the
# same user, and is refused when a registered identity normalises to the
# same key (see ``resolve_partition``).
EXPLICIT_ALIASES: dict[str, str] = {
    "bohr-main": "Bohr",
}


class PartitionNotFoundError(ValueError):
    """The author does not resolve to exactly one known identity partition.

    ``candidates`` lists the canonical identity names of the user.
    ``collisions`` is non-empty when the input matched more than one
    identity (or an alias and an identity) and no single one was chosen.
    """

    def __init__(
        self,
        author: str,
        candidates: Iterable[str],
        collisions: Iterable[str] = (),
    ):
        self.author = author
        self.candidates = sorted(set(candidates))
        self.collisions = sorted(set(collisions))
        if self.collisions:
            msg = (
                f"author {author!r} is ambiguous: it matches "
                f"{', '.join(self.collisions)}"
            )
        else:
            msg = (
                f"author {author!r} does not match a registered identity "
                f"(candidates: {', '.join(self.candidates) or '(none)'})"
            )
        super().__init__(msg)


def normalize_author(name: str) -> str:
    """Normalise an author for matching only (never stored).

    Strips the ends, collapses each run of whitespace / ``_`` / ``-`` into a
    single ``-``, and casefolds. Typos are not absorbed.
    """
    return _SEPARATORS.sub("-", (name or "").strip()).strip("-").casefold()


@dataclass(frozen=True)
class IdentityCollision:
    """One ambiguity inside a user's registered identity set.

    ``key`` is the normalised author that is ambiguous; ``names`` are the
    canonical names it would match (sorted). ``kind`` is ``"normalized"``
    when two or more registered identities share ``key``, or ``"alias"``
    when a live alias with key ``key`` points at a different identity than
    the registered one that normalises to ``key``.
    """

    key: str
    names: tuple[str, ...]
    kind: str


def _live_alias_target(key: str, names: Iterable[str]) -> str | None:
    """Return the alias target for ``key`` if it is live for this name set.

    An alias is live only when its target is one of ``names`` (a registered
    identity of the same user); a dead alias neither resolves nor collides.
    Shared by ``resolve_partition`` and ``check_identity_set``.
    """
    target = EXPLICIT_ALIASES.get(key)
    return target if target is not None and target in set(names) else None


def _collision_for_key(key: str, names: list[str]) -> IdentityCollision | None:
    """The single ambiguity rule for normalised key ``key`` over ``names``.

    Shared by ``resolve_partition`` and ``check_identity_set`` so the two
    cannot disagree; pinned by
    ``tests/test_partition_resolver.py::TestCheckIdentitySet::test_agrees_with_resolve_partition``.
    """
    matches = sorted({n for n in names if normalize_author(n) == key})
    if len(matches) > 1:
        return IdentityCollision(key, tuple(matches), "normalized")
    alias_target = _live_alias_target(key, names)
    if matches and alias_target is not None and alias_target != matches[0]:
        return IdentityCollision(key, tuple(sorted({matches[0], alias_target})), "alias")
    return None


def resolve_partition(memory: Any, user: str, author: str) -> str:
    """Return the canonical ``identity_name`` for ``author`` under ``user``.

    Order (msg-201 §1):
      1. the normalised author equals the normalised name of exactly one
         registered identity of ``user`` -> that identity;
      2. otherwise ``EXPLICIT_ALIASES`` -> its target, only if that target is
         a registered identity of ``user``;
      3. otherwise ``PartitionNotFoundError``.
    Ambiguity is refused before step 1 returns: two registered identities
    with the same normalised name, or a live alias (target registered for
    ``user``) whose key a registered identity also normalises to, raise
    ``PartitionNotFoundError`` with the
    colliding names instead of picking one. Each branch is pinned in
    ``tests/test_partition_resolver.py``.
    """
    names = [i.identity_name for i in memory.list_identities(user) if i.identity_name]
    key = normalize_author(author)

    collision = _collision_for_key(key, names)
    if collision is not None:
        raise PartitionNotFoundError(author, names, collision.names)
    matches = [n for n in names if normalize_author(n) == key]
    if matches:
        return matches[0]
    alias_target = _live_alias_target(key, names)
    if alias_target is not None:
        return alias_target
    raise PartitionNotFoundError(author, names)


def check_identity_set(names: Iterable[str]) -> list[IdentityCollision]:
    """Return every ambiguity in one user's set of identity names.

    ``names`` are the ``identity_name`` values registered for a single user.
    Each normalised key that some name or some live alias produces is judged
    by ``_collision_for_key``, the rule ``resolve_partition`` also uses, so a
    key listed here is a key ``resolve_partition`` refuses with
    ``collisions`` for this set, and an author whose key is not listed is
    not refused as ambiguous
    (``tests/test_partition_resolver.py::TestCheckIdentitySet::test_agrees_with_resolve_partition``).
    Empty names are ignored. The result is sorted by ``key``.

    This only reads the set it is given. It does not make identity creation
    atomic and is not a guarantee of ADR-2026-05-29-11 injectivity; it is a
    diagnostic of the set at the moment it was read.
    """
    name_list = sorted({n for n in names if n})
    keys = {normalize_author(n) for n in name_list}
    keys |= {k for k in EXPLICIT_ALIASES if _live_alias_target(k, name_list) is not None}
    return [
        c for c in (_collision_for_key(k, name_list) for k in sorted(keys)) if c is not None
    ]
