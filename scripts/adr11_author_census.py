#!/usr/bin/env python
"""Read-only census of session authors and identities (ADR-2026-05-29-11).

Thread T-prismind-adr11-resolver-remaining-paths, PR-A (design rev2-rev4,
msg-298 / msg-300 / msg-302). This is a **manual diagnostic of the store at
the moment it runs**: it does not watch, schedule or re-run itself, and a
clean result says nothing about writes made after it finished.

What it reports (counts, plus only the author strings an alias decision
needs):

* identities, per user: ambiguities found by
  ``partition_resolver.check_identity_set`` -- two identities with one
  normalised name (``normalized``) or a live alias that clashes with a
  registered identity (``alias``);
* session records, legacy (``prismind:session:``) and thread
  (``prismind:thread_session:``) in separate tables, each non-empty author
  classified by ``partition_resolver.resolve_partition`` (a collision wins
  over an exact match, because the resolver refuses it first):
  ``exact`` / ``normalized`` / ``alias`` / ``unresolved`` / ``collision``;
  empty authors are counted apart as ``default``. Each class is split by
  ``updated_at``: within 30 days, older, unknown -- a reporting column
  only, not a compatibility verdict;
* duplicates inside one partition (same project, user and thread, legacy
  and thread apart): (i) distinct author strings with one normalised form,
  (ii) distinct author strings the resolver sends to one identity;
* the unresolved author strings, with record / user counts.

Users are written as ``user#1``, ``user#2`` ... unless named with
``--keep-user``. Project names, raw timestamps and session contents are
never printed.

The store is only read: ``list_keys`` and ``get``, through
``ReadOnlyStore``, which has no other method
(``tests/test_adr11_author_census.py::test_census_reads_through_get_and_list_keys_only``).
It talks to the memory server backend directly, not through
``MemoryClient``, so the local fallback cache is neither read nor rewritten,
and it stops with exit status 2 when the server is unreachable.

    python scripts/adr11_author_census.py --config config.toml --keep-user sgadmin
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from spirrow_prismind.integrations.memory_client import (
    SESSION_KEY_PREFIX,
    THREAD_SESSION_KEY_PREFIX,
    Identity,
    SessionState,
)
from spirrow_prismind.partition_resolver import (
    PartitionNotFoundError,
    check_identity_set,
    normalize_author,
    resolve_partition,
)

IDENTITY_KEY_PREFIX = "prismind:identity:"
RECENT_DAYS = 30
CLASSES = ("exact", "normalized", "alias", "unresolved", "collision")
BUCKETS = ("recent", "older", "unknown")
NAMESPACES = (("legacy", SESSION_KEY_PREFIX), ("thread", THREAD_SESSION_KEY_PREFIX))


class ReadOnlyStore:
    """Expose only ``get`` and ``list_keys`` of a memory store."""

    def __init__(self, store: Any):
        self._store = store

    def get(self, key: str) -> Any:
        return self._store.get(key)

    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        return self._store.list_keys(prefix)


def _decode(raw: Any) -> Optional[dict]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    return raw if isinstance(raw, dict) else None


def _load(store: Any, key: str) -> Optional[dict]:
    entry = store.get(key)
    if entry is None or not entry.value:
        return None
    return _decode(entry.value)


class _IdentityView:
    """The ``list_identities`` surface ``resolve_partition`` reads."""

    def __init__(self, by_user: dict[str, list[Identity]]):
        self._by_user = by_user

    def list_identities(self, user: str = "") -> list[Identity]:
        return list(self._by_user.get(user, []))


def _bucket(updated_at: str, now: datetime) -> str:
    if not updated_at:
        return "unknown"
    try:
        t = datetime.fromisoformat(updated_at)
    except ValueError:
        return "unknown"
    if t.tzinfo is not None:
        t = t.astimezone().replace(tzinfo=None)
    return "recent" if now - t <= timedelta(days=RECENT_DAYS) else "older"


def _classify(view: _IdentityView, user: str, author: str) -> tuple[str, Optional[str]]:
    try:
        canonical = resolve_partition(view, user, author)
    except PartitionNotFoundError as e:
        return ("collision" if e.collisions else "unresolved"), None
    if canonical == author:
        return "exact", canonical
    if normalize_author(canonical) == normalize_author(author):
        return "normalized", canonical
    return "alias", canonical


@dataclass
class _Namespace:
    records: int = 0
    default: dict[str, int] = field(default_factory=lambda: dict.fromkeys(BUCKETS, 0))
    classes: dict[str, dict[str, int]] = field(
        default_factory=lambda: {c: dict.fromkeys(BUCKETS, 0) for c in CLASSES}
    )


def run_census(
    store: Any,
    *,
    now: Optional[datetime] = None,
    keep_users: Iterable[str] = (),
) -> dict[str, Any]:
    """Read ``store`` and return the census as a JSON-ready dict."""
    now = now or datetime.now()
    keep = set(keep_users)

    by_user: dict[str, list[Identity]] = defaultdict(list)
    for key in store.list_keys(IDENTITY_KEY_PREFIX):
        data = _load(store, key)
        if data is None:
            continue
        ident = Identity.from_dict(data)
        if ident.user and ident.identity_name:
            by_user[ident.user].append(ident)
    view = _IdentityView(by_user)

    sessions: list[tuple[str, SessionState]] = []
    for ns, prefix in NAMESPACES:
        for key in store.list_keys(prefix):
            data = _load(store, key)
            if data is not None:
                sessions.append((ns, SessionState.from_dict(data)))

    users = sorted(set(by_user) | {s.user for _, s in sessions})
    alias_of = {u: (u if u in keep else f"user#{i}") for i, u in enumerate(users, 1)}

    identity_collisions = []
    for user in sorted(by_user):
        for c in check_identity_set(i.identity_name for i in by_user[user]):
            identity_collisions.append(
                {"user": alias_of[user], "key": c.key, "names": list(c.names), "kind": c.kind}
            )

    tables = {ns: _Namespace() for ns, _ in NAMESPACES}
    # (ns, project, user, thread) -> {author: canonical-or-None}
    partitions: dict[tuple[str, str, str, str], dict[str, Optional[str]]] = defaultdict(dict)
    unresolved: dict[tuple[str, str], dict[str, Any]] = {}
    for ns, s in sessions:
        table = tables[ns]
        table.records += 1
        bucket = _bucket(s.updated_at, now)
        if not s.author:
            table.default[bucket] += 1
            continue
        cls, canonical = _classify(view, s.user, s.author)
        table.classes[cls][bucket] += 1
        partitions[(ns, s.project, s.user, s.thread)][s.author] = canonical
        if cls == "unresolved":
            row = unresolved.setdefault(
                (ns, s.author),
                {"namespace": ns, "author": s.author, "records": 0, "users": set(), "recent": 0},
            )
            row["records"] += 1
            row["users"].add(s.user)
            row["recent"] += bucket == "recent"

    duplicates = {
        ns: {"normalized_groups": 0, "normalized_partitions": 0,
             "resolved_groups": 0, "resolved_partitions": 0}
        for ns, _ in NAMESPACES
    }
    pairs: dict[tuple[str, str, tuple[str, ...], Optional[str]], int] = defaultdict(int)
    for (ns, _project, _user, _thread), authors in partitions.items():
        by_norm: dict[str, set[str]] = defaultdict(set)
        by_canon: dict[str, set[str]] = defaultdict(set)
        for author, canonical in authors.items():
            by_norm[normalize_author(author)].add(author)
            if canonical is not None:
                by_canon[canonical].add(author)
        norm_groups = [g for g in by_norm.values() if len(g) > 1]
        canon_groups = {c: g for c, g in by_canon.items() if len(g) > 1}
        d = duplicates[ns]
        d["normalized_groups"] += len(norm_groups)
        d["normalized_partitions"] += bool(norm_groups)
        d["resolved_groups"] += len(canon_groups)
        d["resolved_partitions"] += bool(canon_groups)
        for g in norm_groups:
            pairs[(ns, "normalized", tuple(sorted(g)), None)] += 1
        for c, g in canon_groups.items():
            pairs[(ns, "resolved", tuple(sorted(g)), c)] += 1

    return {
        "recent_days": RECENT_DAYS,
        "identities": {
            "users": len(by_user),
            "identities": sum(len(v) for v in by_user.values()),
            "collisions": {
                kind: sum(1 for c in identity_collisions if c["kind"] == kind)
                for kind in ("normalized", "alias")
            },
            "collision_detail": identity_collisions,
        },
        "sessions": {
            ns: {"records": t.records, "default": t.default, "classes": t.classes}
            for ns, t in tables.items()
        },
        "duplicates": duplicates,
        "duplicate_detail": [
            {"namespace": ns, "rule": rule, "authors": list(authors),
             "canonical": canonical, "partitions": n}
            for (ns, rule, authors, canonical), n in sorted(
                pairs.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])
            )
        ],
        "unresolved_authors": [
            {"namespace": r["namespace"], "author": r["author"], "records": r["records"],
             "users": len(r["users"]), "recent": r["recent"]}
            for _, r in sorted(unresolved.items())
        ],
    }


def render_markdown(c: dict[str, Any]) -> str:
    lines = [f"### identities ({c['identities']['users']} users, "
             f"{c['identities']['identities']} identities)", "",
             "| kind | collisions |", "|---|---|"]
    for kind, n in c["identities"]["collisions"].items():
        lines.append(f"| {kind} | {n} |")
    for d in c["identities"]["collision_detail"]:
        lines.append(f"- {d['user']} `{d['key']}` ({d['kind']}): "
                     + ", ".join(f"`{n}`" for n in d["names"]))
    days = c["recent_days"]
    for ns, t in c["sessions"].items():
        lines += ["", f"### sessions: {ns} ({t['records']} records)", "",
                  f"| class | <= {days}d | older | unknown |", "|---|---|---|---|"]
        rows = [("default (empty author)", t["default"])] + list(t["classes"].items())
        for name, b in rows:
            lines.append(f"| {name} | {b['recent']} | {b['older']} | {b['unknown']} |")
    lines += ["", "### duplicates inside one partition (project, user, thread)", "",
              "| namespace | (i) normalised groups | partitions | (ii) resolved groups | partitions |",
              "|---|---|---|---|---|"]
    for ns, d in c["duplicates"].items():
        lines.append(f"| {ns} | {d['normalized_groups']} | {d['normalized_partitions']} "
                     f"| {d['resolved_groups']} | {d['resolved_partitions']} |")
    for d in c["duplicate_detail"]:
        target = f" -> `{d['canonical']}`" if d["canonical"] else ""
        lines.append(f"- {d['namespace']} ({d['rule']}): "
                     + ", ".join(f"`{a}`" for a in d["authors"])
                     + f"{target} in {d['partitions']} partition(s)")
    lines += ["", "### unresolved authors", "",
              f"| namespace | author | records | users | <= {days}d |", "|---|---|---|---|---|"]
    for r in c["unresolved_authors"]:
        lines.append(f"| {r['namespace']} | `{r['author']}` | {r['records']} "
                     f"| {r['users']} | {r['recent']} |")
    return "\n".join(lines) + "\n"


def _open_backend(url: str, protocol: str) -> Any:
    """Open the memory server backend itself, not ``MemoryClient``.

    ``MemoryClient`` merges in, and on ``close`` rewrites, the local
    fallback cache file; the census must neither report that cache as live
    data nor write it.
    """
    from spirrow_prismind.integrations.memory_client import (
        McpMemoryBackend,
        RestMemoryBackend,
    )

    if protocol == "mcp":
        return McpMemoryBackend(base_url=url, connect_timeout=3.0)
    return RestMemoryBackend(base_url=url, connect_timeout=3.0)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", default=os.environ.get("PRISMIND_CONFIG", "config.toml"))
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--keep-user", action="append", default=[],
                        help="user name to print as-is instead of user#N")
    args = parser.parse_args(argv)

    from spirrow_prismind.config import load_config

    config = load_config(Path(args.config))
    backend = _open_backend(config.memory_url, config.memory_type)
    try:
        if not backend.is_available:
            print("memory server unreachable; nothing was read", file=sys.stderr)
            return 2
        census = run_census(ReadOnlyStore(backend), keep_users=args.keep_user)
    finally:
        backend.close()
    if args.format == "json":
        print(json.dumps(census, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(census), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
