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
* the unresolved author strings, with record / user counts;
* unreadable records: a key that was listed but whose entry then could not
  be read as a record (gone, empty, not JSON, not an object, or missing a
  field the census needs) is counted per namespace and reason, never
  dropped silently. Any such record marks the census ``complete: false``
  and makes the command exit with status 3 after printing the report
  (``tests/test_adr11_author_census.py::TestUnreadable``), because a census
  of the readable subset is not a census of the store.

``updated_at`` and the reference time are compared as aware datetimes; a
naive value is read as local time. A timestamp later than the reference
time counts as ``unknown``, not as recent
(``tests/test_adr11_author_census.py::TestRecency``).

Users are written as ``user#1``, ``user#2`` ... unless named with
``--keep-user``; a generated label never equals a kept name
(``tests/test_adr11_author_census.py::TestPseudonyms::test_pseudonym_skips_kept_name``).
Project names, raw timestamps and session contents are never printed. In
the Markdown report every stored string is written through ``md_name``,
which quotes it, escapes Markdown punctuation and control characters, and
keeps every space visible (``tests/test_adr11_author_census.py::TestMarkdownNames``).

The store is only read: ``list_keys`` and ``get``, through
``ReadOnlyStore``, which has no other method
(``tests/test_adr11_author_census.py::test_census_reads_through_get_and_list_keys_only``).
It talks to the memory server backend directly, not through
``MemoryClient``, so the local fallback cache is neither read nor rewritten,
and it stops with exit status 2 when the server is unreachable
(``tests/test_adr11_author_census.py::test_main_exits_2_without_reading_when_server_unreachable``).

    python scripts/adr11_author_census.py --config config.toml --keep-user sgadmin
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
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
UNREADABLE_REASONS = ("missing", "empty", "not_json", "not_object", "bad_record")
BUCKETS = ("recent", "older", "unknown")
NAMESPACES = (("legacy", SESSION_KEY_PREFIX), ("thread", THREAD_SESSION_KEY_PREFIX))
EXIT_INCOMPLETE = 3


class ReadOnlyStore:
    """Expose only ``get`` and ``list_keys`` of a memory store."""

    def __init__(self, store: Any):
        self._store = store

    def get(self, key: str) -> Any:
        return self._store.get(key)

    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        return self._store.list_keys(prefix)


def _load(store: Any, key: str) -> tuple[Optional[dict], Optional[str]]:
    """Return ``(record, None)`` or ``(None, reason)`` for a listed key.

    ``reason`` is one of ``UNREADABLE_REASONS`` except ``bad_record``, which
    the caller decides once it knows what kind of record it expected.
    """
    entry = store.get(key)
    if entry is None:
        return None, "missing"
    raw = entry.value
    if raw is None or raw == "":
        return None, "empty"
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None, "not_json"
    if not isinstance(raw, dict):
        return None, "not_object"
    if not raw:  # ``{}`` stored natively or as the string "{}"
        return None, "empty"
    return raw, None


def _required(data: dict, names: Iterable[str]) -> bool:
    """Every field in ``names`` is present and a non-empty string."""
    return all(isinstance(data.get(n), str) and data.get(n) for n in names)


def _optional(data: dict, names: Iterable[str]) -> bool:
    """Every field in ``names`` is absent, ``None`` or a string."""
    return all(data.get(n) is None or isinstance(data.get(n), str) for n in names)


def _identity_ok(data: dict) -> bool:
    return _required(data, ("user", "identity_name"))


def _session_ok(ns: str, data: dict) -> bool:
    """Whether a session record names its partition.

    Both namespaces need ``project`` and ``user``. A thread record also
    needs ``thread`` and ``author`` (``validate_session_partition``); a
    legacy record must not carry a thread, and its ``author`` may be empty
    (the default context). ``updated_at`` is optional. Pinned by
    ``tests/test_adr11_author_census.py::TestUnreadable::test_session_partition_fields``.
    """
    if not _required(data, ("project", "user")):
        return False
    if not _optional(data, ("author", "thread", "updated_at")):
        return False
    if ns == "thread":
        return _required(data, ("thread", "author"))
    return not data.get("thread")


class _IdentityView:
    """The ``list_identities`` surface ``resolve_partition`` reads."""

    def __init__(self, by_user: dict[str, list[Identity]]):
        self._by_user = by_user

    def list_identities(self, user: str = "") -> list[Identity]:
        return list(self._by_user.get(user, []))


def _aware(t: datetime) -> datetime:
    """``t`` as an aware datetime; a naive ``t`` is read as local time."""
    return t if t.tzinfo is not None else t.astimezone()


def _bucket(updated_at: Any, now: datetime) -> str:
    """``recent`` (0 to ``RECENT_DAYS`` days old, both ends included),
    ``older``, or ``unknown`` (empty, unparsable, or later than ``now``)."""
    if not updated_at or not isinstance(updated_at, str):
        return "unknown"
    try:
        t = _aware(datetime.fromisoformat(updated_at))
    except ValueError:
        return "unknown"
    age = _aware(now) - t
    if age < timedelta(0):
        return "unknown"
    return "recent" if age <= timedelta(days=RECENT_DAYS) else "older"


def _pseudonyms(users: Sequence[str], keep: set[str]) -> dict[str, str]:
    """Map each user to itself if kept, else to the next free ``user#N``.

    Kept names are reserved first, so a generated label never equals a kept
    name and two users never share a label.
    """
    taken = {u for u in users if u in keep}
    out: dict[str, str] = {}
    n = 0
    for u in users:
        if u in keep:
            out[u] = u
            continue
        n += 1
        while f"user#{n}" in taken:
            n += 1
        out[u] = f"user#{n}"
        taken.add(out[u])
    return out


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
    now = now or datetime.now(timezone.utc)
    keep = set(keep_users)
    unreadable: dict[str, dict[str, int]] = {
        ns: dict.fromkeys(UNREADABLE_REASONS, 0)
        for ns in ("identity",) + tuple(ns for ns, _ in NAMESPACES)
    }

    by_user: dict[str, list[Identity]] = defaultdict(list)
    for key in store.list_keys(IDENTITY_KEY_PREFIX):
        data, reason = _load(store, key)
        if data is not None and not _identity_ok(data):
            reason = "bad_record"
        if reason is not None:
            unreadable["identity"][reason] += 1
            continue
        ident = Identity.from_dict(data)
        by_user[ident.user].append(ident)
    view = _IdentityView(by_user)

    sessions: list[tuple[str, SessionState]] = []
    for ns, prefix in NAMESPACES:
        for key in store.list_keys(prefix):
            data, reason = _load(store, key)
            if data is not None and not _session_ok(ns, data):
                reason = "bad_record"
            if reason is not None:
                unreadable[ns][reason] += 1
                continue
            sessions.append((ns, SessionState.from_dict(data)))

    users = sorted(set(by_user) | {s.user for _, s in sessions})
    alias_of = _pseudonyms(users, keep)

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
        "complete": not any(sum(r.values()) for r in unreadable.values()),
        "unreadable": unreadable,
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


_MD_PUNCT = re.compile(r"([!-/:-@\[-`{-~])")


def md_name(s: str) -> str:
    """One Markdown-safe, lossless-to-the-eye rendering of a stored string.

    The string is double-quoted; ``"`` and ``\\`` are backslash-escaped,
    newline / tab / CR become ``\\n`` / ``\\t`` / ``\\r``, and any other
    control, format, separator or unassigned code point (other than an
    ordinary space) becomes a fixed-width escape: ``\\uXXXX`` inside the
    Basic Multilingual Plane, ``\\UXXXXXXXX`` above it, so no escape can run
    into the character after it. Then every ASCII punctuation
    character is backslash-escaped for Markdown (so ``|`` cannot split a
    table cell and a backtick cannot open a code span), and every space is
    written as ``&nbsp;`` so leading, trailing and repeated spaces survive
    rendering. Pinned by
    ``tests/test_adr11_author_census.py::TestMarkdownNames``.
    """
    out = []
    for ch in s:
        if ch in ('"', "\\"):
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        elif ch != " " and unicodedata.category(ch)[0] in ("C", "Z"):
            cp = ord(ch)
            out.append(f"\\u{cp:04x}" if cp <= 0xFFFF else f"\\U{cp:08x}")
        else:
            out.append(ch)
    quoted = '"' + "".join(out) + '"'
    return _MD_PUNCT.sub(r"\\\1", quoted).replace(" ", "&nbsp;")


def render_markdown(c: dict[str, Any]) -> str:
    lines: list[str] = []
    if not c["complete"]:
        lines += ["**INCOMPLETE: some listed records could not be read; the counts "
                  "below cover only the readable ones.**", "",
                  "| namespace | " + " | ".join(UNREADABLE_REASONS) + " |",
                  "|---|" + "---|" * len(UNREADABLE_REASONS)]
        for ns, r in c["unreadable"].items():
            lines.append(f"| {ns} | " + " | ".join(str(r[k]) for k in UNREADABLE_REASONS) + " |")
        lines.append("")
    lines += [f"### identities ({c['identities']['users']} users, "
              f"{c['identities']['identities']} identities)", "",
              "| kind | collisions |", "|---|---|"]
    for kind, n in c["identities"]["collisions"].items():
        lines.append(f"| {kind} | {n} |")
    for d in c["identities"]["collision_detail"]:
        lines.append(f"- {md_name(d['user'])} {md_name(d['key'])} ({d['kind']}): "
                     + ", ".join(md_name(n) for n in d["names"]))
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
        target = f" -> {md_name(d['canonical'])}" if d["canonical"] else ""
        lines.append(f"- {d['namespace']} ({d['rule']}): "
                     + ", ".join(md_name(a) for a in d["authors"])
                     + f"{target} in {d['partitions']} partition(s)")
    lines += ["", "### unresolved authors", "",
              f"| namespace | author | records | users | <= {days}d |", "|---|---|---|---|---|"]
    for r in c["unresolved_authors"]:
        lines.append(f"| {r['namespace']} | {md_name(r['author'])} | {r['records']} "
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
    if not census["complete"]:
        print("census incomplete: some listed records could not be read", file=sys.stderr)
        return EXIT_INCOMPLETE
    return 0


if __name__ == "__main__":
    sys.exit(main())
