"""Author partition resolver (ADR-2026-05-29-11, Prismind side).

ADR-2026-05-29-11 makes the Prismind resolver layer the single place where an
input author is resolved to a known, canonical identity partition, strict by
default (no silent creation of a new partition on a mismatch). The text this
module follows is the one quoted in thread T-prismind-session-thread-partition
(msg-184, quoting spirrow-mindwire T-author-partition-key-normalization
msg-324); the design is that thread's revision 4 (msg-199 P6 + msg-201 §1).

Production routing scope (thread T-prismind-adr11-resolver-remaining-paths,
design rev3.1 = msg-554 as amended by msg-556):
  - every session tool with a non-empty author, legacy and threaded alike,
    resolves through ``resolve_partition`` (``SessionTools._canonicalize_author``);
  - ``list_context_authors`` resolves each listed author with ``resolve_in``
    against one identity read per user;
  - ``upsert_identity`` refuses a write whose resulting identity set would
    contain a collision involving the written name (``check_identity_set``).
Outside production routing, the read-only diagnostic
``scripts/adr11_author_census.py`` calls ``resolve_partition`` and
``check_identity_set`` (it routes nothing).

There is no ``create_if_missing`` here: an unknown author is always rejected.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable, Optional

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


def _live_alias_target(key: str, names: set[str]) -> str | None:
    """Return the alias target for ``key`` if it is live for this name set.

    An alias is live only when its target is one of ``names`` (a registered
    identity of the same user); a dead alias neither resolves nor collides.
    Shared by ``resolve_partition`` and ``check_identity_set``.
    """
    target = EXPLICIT_ALIASES.get(key)
    return target if target is not None and target in names else None


@dataclass(frozen=True)
class _KeyJudgement:
    """What one normalised key means for one name set.

    ``collision`` is set when the key is ambiguous; otherwise ``match`` is
    the single registered identity normalising to the key (or ``None``) and
    ``alias_target`` the live alias target for the key (or ``None``).
    """

    collision: Optional[IdentityCollision]
    match: Optional[str]
    alias_target: Optional[str]


def _index(names: Iterable[str]) -> tuple[dict[str, set[str]], set[str]]:
    """Group non-empty ``names`` by normalised key, once per name set."""
    by_key: dict[str, set[str]] = defaultdict(set)
    name_set = set()
    for n in names:
        if n:
            by_key[normalize_author(n)].add(n)
            name_set.add(n)
    return by_key, name_set


def _judge_key(key: str, by_key: dict[str, set[str]], name_set: set[str]) -> _KeyJudgement:
    """The single ambiguity rule for normalised key ``key`` over one name set.

    Shared by ``resolve_partition`` and ``check_identity_set`` so the two
    cannot disagree; pinned by
    ``tests/test_partition_resolver.py::TestCheckIdentitySet::test_agrees_with_resolve_partition``.
    The match and alias it computes are returned with the verdict, so the
    caller does not look them up a second time.
    """
    matches = sorted(by_key.get(key, ()))
    if len(matches) > 1:
        return _KeyJudgement(IdentityCollision(key, tuple(matches), "normalized"), None, None)
    match = matches[0] if matches else None
    alias_target = _live_alias_target(key, name_set)
    if match is not None and alias_target is not None and alias_target != match:
        collision = IdentityCollision(key, tuple(sorted({match, alias_target})), "alias")
        return _KeyJudgement(collision, None, None)
    return _KeyJudgement(None, match, alias_target)


def resolve_partition(memory: Any, user: str, author: str) -> str:
    """Return the canonical ``identity_name`` for ``author`` under ``user``.

    Reads ``user``'s identity set once and applies ``resolve_in``.
    """
    names = [i.identity_name for i in memory.list_identities(user) if i.identity_name]
    return resolve_in(names, author)


def resolve_in(names: Iterable[str], author: str) -> str:
    """Return the canonical name ``author`` resolves to within ``names``.

    ``names`` is one user's registered identity set (any iterable of names,
    e.g. a dict keyed by name). Order (msg-201 §1):
      1. the normalised author equals the normalised name of exactly one
         name -> that name;
      2. otherwise ``EXPLICIT_ALIASES`` -> its target, only if that target is
         one of ``names``;
      3. otherwise ``PartitionNotFoundError``.
    Ambiguity is refused before step 1 returns: two names with the same
    normalised form, or a live alias (target in ``names``) whose key a name
    also normalises to, raise ``PartitionNotFoundError`` with the colliding
    names instead of picking one. Each branch is pinned in
    ``tests/test_partition_resolver.py``.
    """
    names = [n for n in names if n]
    key = normalize_author(author)

    by_key, name_set = _index(names)
    j = _judge_key(key, by_key, name_set)
    if j.collision is not None:
        raise PartitionNotFoundError(author, names, j.collision.names)
    if j.match is not None:
        return j.match
    if j.alias_target is not None:
        return j.alias_target
    raise PartitionNotFoundError(author, names)


def check_identity_set(names: Iterable[str]) -> list[IdentityCollision]:
    """Return every ambiguity in one user's set of identity names.

    ``names`` are the ``identity_name`` values registered for a single user.
    Each normalised key that some name or some live alias produces is judged
    by ``_judge_key``, the rule ``resolve_partition`` also uses, so a
    key listed here is a key ``resolve_partition`` refuses with
    ``collisions`` for this set, and an author whose key is not listed is
    not refused as ambiguous
    (``tests/test_partition_resolver.py::TestCheckIdentitySet::test_agrees_with_resolve_partition``).
    Empty names are ignored. The result is sorted by ``key``.

    This only reads the set it is given. ``SessionTools.upsert_identity``
    applies it to the set as it would be after a write, but the read and the
    write are not atomic, so this is not a guarantee of ADR-2026-05-29-11
    injectivity; it judges the set at the moment it was read.
    """
    by_key, name_set = _index(names)
    keys = set(by_key)
    keys |= {k for k in EXPLICIT_ALIASES if _live_alias_target(k, name_set) is not None}
    judgements = (_judge_key(k, by_key, name_set) for k in sorted(keys))
    return [j.collision for j in judgements if j.collision is not None]
