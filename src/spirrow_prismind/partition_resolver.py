"""Author partition resolver (ADR-2026-05-29-11, Prismind side).

ADR-2026-05-29-11 makes the Prismind resolver layer the single place where an
input author is resolved to a known, canonical identity partition, strict by
default (no silent creation of a new partition on a mismatch). The text this
module follows is the one quoted in thread T-prismind-session-thread-partition
(msg-184, quoting spirrow-mindwire T-author-partition-key-normalization
msg-324); the design is that thread's revision 4 (msg-199 P6 + msg-201 §1).

Scope today: only the thread session namespace calls this
(``SessionTools._canonicalize_author``). The legacy session keys,
``upsert_identity`` and ``list_context_authors`` are not wired to it yet;
that follow-up is tracked on spirrow-magickit
T-checkpoint-partition-has-no-thread-dimension (carry-back item (iii)).

There is no ``create_if_missing`` here: an unknown author is always rejected.
"""

from __future__ import annotations

import re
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

    matches = sorted({n for n in names if normalize_author(n) == key})
    # An alias is live only when its target is registered for this user; a
    # dead alias neither resolves nor collides with a registered identity.
    alias_target = EXPLICIT_ALIASES.get(key)
    if alias_target not in names:
        alias_target = None

    if len(matches) > 1:
        raise PartitionNotFoundError(author, names, matches)
    if matches and alias_target is not None and alias_target != matches[0]:
        raise PartitionNotFoundError(author, names, [matches[0], alias_target])
    if matches:
        return matches[0]
    if alias_target is not None:
        return alias_target
    raise PartitionNotFoundError(author, names)
