"""Links between filesystem documents, and a read-only lint over them.

Pure functions only: nothing here touches the store, the disk or RAG. The
caller scans the store and hands the documents in (anything with
``doc_id`` / ``frontmatter`` / ``body`` / ``path`` attributes, e.g.
:class:`~.document_store.StoredDoc`).

A document refers to another in two ways:

- in the body, as ``[[id]]``, ``[[id|label]]`` or ``[[id#anchor]]``
  (conventions §3);
- in the frontmatter, as ``related`` / ``related_docs`` (conventions §2).

``supersedes`` is not a reference. It is a declaration that this document
replaced the listed ones, and it is kept apart from ``links``.

Design: thread T-llm-wiki-links-and-lint, msg-167 (D1-D7) as amended by
msg-169 and msg-171; the ``invalid_link`` check and the draft-wiki rule for
``unverified`` are D8 (msg-186, msg-188); ``invalid_decides`` and
``decide_citation_missing`` are D9 (msg-233 as amended by msg-235);
``duplicate_source_key`` is D10 (msg-247 as amended by msg-249).

The graph is built from the lenient extraction above. Conventions v1.4
§3.3 is stricter (``[[<id>]]`` only, id ``[a-z0-9-]+:[a-z0-9-]+``, bare ids
in frontmatter); writing that does not meet it is reported by
``invalid_link`` while its edge stays in the graph, so backlinks and
broken_link do not lose ids the store itself issues.

This lint covers link syntax, link relations and freshness, plus a fixed
list of ``decides[]`` checks (D9.6, msg-235). Only on the ``kind: thread``
source items of a ``type: wiki`` document that carry ``decides``, it checks
exactly:

- ``decides`` is a list, and each element is a mapping;
- each element's ``msg`` exists and is a string;
- ``context``, when present, is a list (its elements' types are not
  checked);
- the key combination: an element with ``sha`` has ``context`` and
  ``context_sha``, and one without ``sha`` has neither;
- ``sha`` and ``context_sha`` are exactly ``sha256:`` followed by 64
  lowercase hex digits;
- each ``sN#msg-n`` in a body ``(src: ...)`` is in that item's
  ``decides[].msg`` or ``decides[].context`` (string elements only).

It does not check any other shape of ``decides`` (the type or form of
``context`` elements, the form of a ``msg`` value, ...), any other part of
``sources`` (except that, in a ``type: wiki`` document, it checks with
``duplicate_source_key`` whether the string ``key`` of mapping items is
repeated within the page; the form of ``key`` is not checked), §6.4
(a)/(b)/(d), or conformance to conventions v1.5 as a whole. Zero findings do not guarantee conformance to §6.2.1, nor to the
conventions as a whole (``type`` values and other frontmatter requirements
are not checked either).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable, Optional

# Statuses that mean "do not surface this any more". `archived` is what
# DocumentStore.delete() writes as its reversible delete (design §6.3), and
# `superseded` marks a document explicitly replaced by another. `draft` is
# live work and is not dead. Re-exported by tools.catalog_tools.
DEAD_STATUSES = frozenset({"archived", "superseded"})

# Every lint check, in the order findings and counts are reported. The tool
# schema's enum is built from this tuple, so the two cannot drift apart
# (tests/test_server_dispatch.py::TestCheckDocumentLinksDispatch::
# test_schema_enum_matches_all_checks).
ALL_CHECKS: tuple[str, ...] = (
    "broken_link",
    "dead_link",
    "orphan",
    "stale",
    "unverified",
    "superseded_active",
    "invalid_link",
    "invalid_decides",
    "decide_citation_missing",
    "duplicate_source_key",
)

DEFAULT_STALE_AFTER_DAYS = 180

# What a body ``[[...]]`` must look like to count as a document id.
#
# Conventions v1.3 §2.1 is stricter (lowercase ``[a-z0-9-]`` and one colon),
# but the store itself issues ids outside it: ``create_document`` writes
# ``<product>:<relative path>`` (slashes, Japanese), provisional ids carry
# the path too, and a product may be upper-case. Matching only the strict
# form would silently drop links to documents that exist. Commas and a
# second colon are excluded: the convention has one colon, and slugify drops
# commas, so no real id carries either -- which is also what lets a
# frontmatter string be split on commas (see split_ref_string).
#
# Only body links are filtered by this. Frontmatter refs are explicit
# declarations, so a malformed one is kept and surfaces as broken_link.
DOC_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*:[^\s\[\]|#,:]+$")

_BODY_LINK_RE = re.compile(r"\[\[([^\[\]\n]+?)\]\]")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", re.DOTALL)
_BLANK_LINE_SPLIT_RE = re.compile(r"(\n[ \t]*\n)")

# Conventions v1.4 §3.3: the only valid link is ``[[<id>]]`` with exactly one
# colon and lowercase ``[a-z0-9-]`` on both sides. Frontmatter ``related`` /
# ``supersedes`` hold the same id bare. Used by the invalid_link check only;
# the graph keeps using DOC_ID_RE. Always apply with fullmatch: ``$`` alone
# also matches before a final newline, so ``"a:b\n"`` (a YAML literal block)
# would pass (tests/test_doc_links.py::TestInvalidLink::
# test_frontmatter_trailing_newline_is_invalid).
STRICT_DOC_ID_RE = re.compile(r"^[a-z0-9-]+:[a-z0-9-]+$")

# Frontmatter fields whose shape invalid_link checks (D8.1).
STRICT_REF_FIELDS: tuple[str, ...] = ("related", "supersedes")

# Conventions v1.5 §6.5 fingerprint (``sha`` / ``context_sha`` in
# ``decides[]``). Always apply with fullmatch, for the same reason as
# STRICT_DOC_ID_RE (tests/test_doc_links.py::TestInvalidDecides::
# test_fingerprint_boundaries).
FINGERPRINT_RE = re.compile(r"sha256:[0-9a-f]{64}")

# A body citation ``(src: s1#msg-1108; s2)`` (conventions v1.4 §6.4) and the
# one reference form decide_citation_missing judges, ``s<N>#msg-<n>``.
_SRC_CITATION_RE = re.compile(r"\(src:([^()\n]*)\)")
_THREAD_MSG_REF_RE = re.compile(r"(s[0-9]+)#(msg-[0-9]+)")


# ----------------------------------------------------------------------
# Status and dates
# ----------------------------------------------------------------------


def doc_status(frontmatter: dict[str, Any]) -> str:
    """The document's status, lower-cased; a missing status is ``active``."""
    return str(frontmatter.get("status") or "active").strip().lower()


def is_dead(frontmatter: dict[str, Any]) -> bool:
    return doc_status(frontmatter) in DEAD_STATUSES


def parse_last_verified(value: Any) -> Optional[date]:
    """``last_verified`` as a date, or ``None`` when absent or unreadable.

    YAML hands an unquoted ``2026-09-10`` back as a :class:`date`, a quoted
    one as a string; both are accepted.
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


# ----------------------------------------------------------------------
# Body links
# ----------------------------------------------------------------------


def _strip_fences(text: str) -> str:
    """Blank out fenced code blocks (``` or ~~~, three or more).

    A backtick opener whose rest of line holds another backtick is not a
    fence (CommonMark); a tilde opener's info string may hold backticks.

    A fence closes on a line of the same character at least as long. An
    unclosed fence runs to the end of the text.
    """
    out: list[str] = []
    fence_char: Optional[str] = None
    fence_len = 0
    for line in text.split("\n"):
        if fence_char is None:
            m = _FENCE_OPEN_RE.match(line)
            # A backtick fence's info string cannot contain a backtick, so a
            # line like ```x``` is an inline code span, not an opener
            # (tests/test_doc_links.py::TestBodyNonLinks::
            # test_triple_backtick_inline_span_is_not_a_fence).
            if m and m.group(1)[0] == "`" and "`" in line[m.end():]:
                m = None
            if m:
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                out.append("")
            else:
                out.append(line)
            continue
        stripped = line.strip()
        if (
            len(stripped) >= fence_len
            and set(stripped) == {fence_char}
            and len(line) - len(line.lstrip(" ")) <= 3
        ):
            fence_char = None
        out.append("")
    return "\n".join(out)


def _strip_inline_code(text: str) -> str:
    """Blank out inline code spans, paragraph by paragraph."""
    parts = _BLANK_LINE_SPLIT_RE.split(text)
    return "".join(
        part if _BLANK_LINE_SPLIT_RE.fullmatch(part) else _INLINE_CODE_RE.sub(" ", part)
        for part in parts
    )


def normalize_ref(raw: str) -> str:
    """``[[id#anchor|label]]`` -> ``id``. Brackets are optional."""
    s = raw.strip()
    if s.startswith("[[") and s.endswith("]]"):
        s = s[2:-2]
    elif s.startswith("[["):
        s = s[2:]
    s = s.split("|", 1)[0]
    s = s.split("#", 1)[0]
    return s.strip()


def extract_body_links(body: str) -> list[str]:
    """Document ids linked from a body, in first-seen order, each once.

    Code fences and inline code are ignored, and only contents matching
    :data:`DOC_ID_RE` count -- so shell ``[[ -n "$x" ]]``, nested lists
    ``[[1, 2], [3]]`` and colon-less ``[[x]]`` are not links.
    Pinned by tests/test_doc_links.py::TestBodyNonLinks.
    """
    text = _strip_inline_code(_strip_fences(body or ""))
    seen: dict[str, None] = {}
    for m in _BODY_LINK_RE.finditer(text):
        ref = normalize_ref(m.group(1))
        if DOC_ID_RE.match(ref):
            seen.setdefault(ref, None)
    return list(seen)


# ----------------------------------------------------------------------
# Frontmatter refs
# ----------------------------------------------------------------------


def split_ref_string(value: str) -> list[str]:
    """Split a frontmatter string on commas outside ``[[...]]``.

    A comma inside ``[[...]]`` (a label such as ``[[a:b|A,B]]``) is not a
    separator. An unclosed ``[[`` swallows the rest of the string as one
    element, rather than splitting what follows into false refs.
    Pinned by tests/test_doc_links.py::TestFrontmatterRefs::
    test_comma_inside_label_is_not_a_separator and
    test_unclosed_bracket_is_one_element.
    """
    items: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        if value.startswith("[[", i):
            close = value.find("]]", i + 2)
            if close == -1:
                buf.append(value[i:])
                i = n
                break
            buf.append(value[i : close + 2])
            i = close + 2
            continue
        ch = value[i]
        if ch == ",":
            items.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    items.append("".join(buf))
    return items


def _flatten(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield from split_ref_string(value)
    elif isinstance(value, (list, tuple)):
        # YAML reads ``related: [[a:b]]`` as a nested list; flatten it.
        for item in value:
            if isinstance(item, (list, tuple)):
                yield from _flatten(item)
            elif isinstance(item, str):
                yield item
    # anything else (numbers, mappings, None) is not a ref


def normalize_ref_field(value: Any) -> list[str]:
    """A ``related`` / ``related_docs`` / ``supersedes`` value as ids.

    Strings split on commas outside ``[[...]]``; list elements are one id
    each, nested lists flattened, non-strings dropped. Every element goes
    through the same :func:`normalize_ref`. First-seen order, no repeats,
    empties dropped. Not filtered by :data:`DOC_ID_RE`.
    """
    seen: dict[str, None] = {}
    for raw in _flatten(value):
        ref = normalize_ref(raw)
        if ref:
            seen.setdefault(ref, None)
    return list(seen)


def frontmatter_refs(frontmatter: dict[str, Any]) -> list[str]:
    """Union of ``related`` and ``related_docs``, first-seen order."""
    seen: dict[str, None] = {}
    for key in ("related", "related_docs"):
        for ref in normalize_ref_field(frontmatter.get(key)):
            seen.setdefault(ref, None)
    return list(seen)


def document_links(doc_id: str, frontmatter: dict[str, Any], body: str) -> list[str]:
    """Every id a document refers to: frontmatter first, then body.

    Self-links are dropped; each id appears once.
    """
    seen: dict[str, None] = {}
    for ref in frontmatter_refs(frontmatter) + extract_body_links(body):
        if ref != doc_id:
            seen.setdefault(ref, None)
    return list(seen)


def document_supersedes(doc_id: str, frontmatter: dict[str, Any]) -> list[str]:
    return [
        ref
        for ref in normalize_ref_field(frontmatter.get("supersedes"))
        if ref != doc_id
    ]


# ----------------------------------------------------------------------
# Convention v1.4 syntax (invalid_link)
# ----------------------------------------------------------------------


def invalid_body_links(body: str) -> list[str]:
    """Raw ``[[...]]`` text in a body that is not a v1.4 link.

    Outside code fences and inline code, every ``[[`` starts a candidate.
    It ends at the first ``]]`` on the same line; with no ``]]`` on that
    line, the candidate runs to the end of the line. A candidate whose
    contents do not match :data:`STRICT_DOC_ID_RE` is returned whole
    (``[[a:b|X]]``, ``[[a:b#x]]``, shell ``[[ -n "$x" ]]``). First-seen
    order, each raw text once.
    Pinned by tests/test_doc_links.py::TestInvalidLink.
    """
    text = _strip_inline_code(_strip_fences(body or ""))
    seen: dict[str, None] = {}
    for line in text.split("\n"):
        i = line.find("[[")
        while i != -1:
            close = line.find("]]", i + 2)
            if close == -1:
                raw = line[i:].rstrip()
                inner = None
                nxt = -1
            else:
                raw = line[i : close + 2]
                inner = line[i + 2 : close]
                nxt = line.find("[[", close + 2)
            if inner is None or not STRICT_DOC_ID_RE.fullmatch(inner):
                seen.setdefault(raw, None)
            i = nxt
    return list(seen)


def _render(value: Any) -> str:
    """A frontmatter value as text for a finding's ``raw``.

    Lists render as ``[a, b]``: the element YAML makes of an unquoted
    ``related: [[a:b]]`` (the inner list ``["a:b"]``) reads ``[a:b]``.
    """
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_render(v) for v in value) + "]"
    return str(value)


def invalid_frontmatter_refs(frontmatter: dict[str, Any]) -> list[tuple[str, str]]:
    """``(field, raw)`` pairs in ``related`` / ``supersedes`` that break v1.4.

    The value must be a YAML list of bare ids. A missing or null value is
    not checked. Any other non-list value is one finding for the whole
    value; in a list, each element that is not a string matching
    :data:`STRICT_DOC_ID_RE` is one finding (a ``[[a:b]]`` element
    included).
    Pinned by tests/test_doc_links.py::TestInvalidLink.
    """
    out: list[tuple[str, str]] = []
    for key in STRICT_REF_FIELDS:
        value = frontmatter.get(key)
        if value is None:
            continue
        if not isinstance(value, (list, tuple)):
            out.append((key, _render(value)))
            continue
        seen: dict[str, None] = {}
        for item in value:
            if isinstance(item, str) and STRICT_DOC_ID_RE.fullmatch(item):
                continue
            seen.setdefault(_render(item), None)
        out.extend((key, raw) for raw in seen)
    return out


# ----------------------------------------------------------------------
# Conventions v1.5 decides[] (invalid_decides / decide_citation_missing)
# ----------------------------------------------------------------------


def _is_wiki(frontmatter: dict[str, Any]) -> bool:
    return _doc_type(frontmatter).strip().lower() == "wiki"


def decides_items(frontmatter: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    """``(index, item)`` for the source items D9 looks at (D9.2).

    Only in a ``type: wiki`` document whose ``sources`` is a list: each
    item that is a mapping with ``kind: thread`` and a ``decides`` key.
    Anything else -- including every v1.4 document, which has no
    ``decides`` -- yields nothing.
    Pinned by tests/test_doc_links.py::TestDecidesScope.
    """
    if not _is_wiki(frontmatter):
        return []
    sources = frontmatter.get("sources")
    if not isinstance(sources, list):
        return []
    return [
        (i, item)
        for i, item in enumerate(sources)
        if isinstance(item, dict)
        and item.get("kind") == "thread"
        and "decides" in item
    ]


def _item_key(item: dict[str, Any]) -> Optional[str]:
    key = item.get("key")
    return None if key is None else _render(key)


def invalid_decides(frontmatter: dict[str, Any]) -> list[dict[str, Any]]:
    """Structural findings in ``decides[]`` (D9.3, r1-r4).

    Each finding is ``{location, key, reason}``, plus ``field`` where the
    reason concerns one key. ``decides`` that is not a list is one
    ``malformed`` finding at ``sources[i].decides``; an element that is not
    a mapping is one ``malformed`` finding and nothing else is checked on
    it. Otherwise each applicable (reason, field) is one finding:
    ``malformed`` for ``msg`` (missing or not a string) and ``context``
    (present but not a list); ``sha_without_context`` /
    ``context_without_sha`` for the key combination; ``bad_fingerprint``
    for ``sha`` / ``context_sha`` not matching :data:`FINGERPRINT_RE`.
    Pinned by tests/test_doc_links.py::TestInvalidDecides.
    """
    out: list[dict[str, Any]] = []
    for i, item in decides_items(frontmatter):
        key = _item_key(item)
        decides = item.get("decides")
        if not isinstance(decides, list):
            out.append(
                {"location": f"sources[{i}].decides", "key": key, "reason": "malformed"}
            )
            continue
        for j, el in enumerate(decides):
            loc = f"sources[{i}].decides[{j}]"

            def add(reason: str, fld: Optional[str] = None) -> None:
                f: dict[str, Any] = {"location": loc, "key": key, "reason": reason}
                if fld is not None:
                    f["field"] = fld
                out.append(f)

            if not isinstance(el, dict):
                add("malformed")
                continue
            if not isinstance(el.get("msg"), str):
                add("malformed", "msg")
            if "context" in el and not isinstance(el["context"], list):
                add("malformed", "context")
            has_sha = "sha" in el
            has_ctx = "context" in el or "context_sha" in el
            if has_sha and not ("context" in el and "context_sha" in el):
                add("sha_without_context")
            if not has_sha and has_ctx:
                add("context_without_sha")
            for fld in ("sha", "context_sha"):
                if fld in el:
                    v = el[fld]
                    if not (isinstance(v, str) and FINGERPRINT_RE.fullmatch(v)):
                        add("bad_fingerprint", fld)
    return out


def body_thread_citations(body: str) -> list[tuple[str, str, str]]:
    """``(raw, key, msg)`` for each ``sN#msg-n`` in a body ``(src: ...)``.

    Outside code fences and inline code only. References are split on
    ``;`` and stripped; a reference that is not exactly ``s<N>#msg-<n>``
    (a bare key, a knowledge reference) is not returned, nor is a
    ``(src:`` without its closing parenthesis on the same line. First-seen
    order, each raw text once.
    Pinned by tests/test_doc_links.py::TestDecideCitationMissing.
    """
    text = _strip_inline_code(_strip_fences(body or ""))
    seen: dict[str, tuple[str, str, str]] = {}
    for m in _SRC_CITATION_RE.finditer(text):
        for part in m.group(1).split(";"):
            raw = part.strip()
            ref = _THREAD_MSG_REF_RE.fullmatch(raw)
            if ref:
                seen.setdefault(raw, (raw, ref.group(1), ref.group(2)))
    return list(seen.values())


def missing_decide_citations(
    frontmatter: dict[str, Any], body: str
) -> list[dict[str, Any]]:
    """§6.4 (c) findings: a cited msg not in its item's ``decides`` (D9.4).

    A citation is judged only when its key exactly equals the ``key`` of an
    item :func:`decides_items` returns. The msg must be a string equal to
    some ``decides[].msg`` or some string element of ``decides[].context``;
    non-string values (``context: [123]``) never join that set. Each finding
    is ``{location: "body", raw, key, msg}``.
    Pinned by tests/test_doc_links.py::TestDecideCitationMissing.
    """
    members: dict[str, set[str]] = {}
    for _, item in decides_items(frontmatter):
        key = item.get("key")
        if not isinstance(key, str):
            continue
        bucket = members.setdefault(key, set())
        decides = item.get("decides")
        if not isinstance(decides, list):
            continue
        for el in decides:
            if not isinstance(el, dict):
                continue
            if isinstance(el.get("msg"), str):
                bucket.add(el["msg"])
            ctx = el.get("context")
            if isinstance(ctx, list):
                bucket.update(c for c in ctx if isinstance(c, str))
    out: list[dict[str, Any]] = []
    for raw, key, msg in body_thread_citations(body):
        if key in members and msg not in members[key]:
            out.append({"location": "body", "raw": raw, "key": key, "msg": msg})
    return out


def duplicate_source_keys(frontmatter: dict[str, Any]) -> list[dict[str, Any]]:
    """Source ``key`` values repeated within one wiki page (D10, msg-247).

    Only in a ``type: wiki`` document whose ``sources`` is a list. Compared
    are the items that are mappings with a string ``key``, by exact string
    equality, whatever their ``kind`` and whether or not they carry
    ``decides`` (so v1.4 pages are covered too). Items that are not
    mappings, have no ``key``, or have a non-string ``key`` are skipped;
    the form of ``key`` (``s[0-9]+``) is not checked.

    One finding per repeated key, ``{location: "sources", key, indices}``,
    with every index where the key occurs in ascending order, listed in
    order of each key's first occurrence.
    Pinned by tests/test_doc_links.py::TestDuplicateSourceKey.
    """
    if not _is_wiki(frontmatter):
        return []
    sources = frontmatter.get("sources")
    if not isinstance(sources, list):
        return []
    seen: dict[str, list[int]] = {}
    for i, item in enumerate(sources):
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if not isinstance(key, str):
            continue
        seen.setdefault(key, []).append(i)
    return [
        {"location": "sources", "key": key, "indices": indices}
        for key, indices in seen.items()
        if len(indices) > 1
    ]


# ----------------------------------------------------------------------
# Reverse lookup by source (R1)
# ----------------------------------------------------------------------
#
# Design: thread T-prismind-conditional-write-and-sources-index, msg-368 as
# amended by msg-370, msg-372 and msg-374 (Einstein go: round 13).
# Conventions §6.2 / §6.2.1 / §6.4 at spirrow-docs 052f0bd.
#
# An item's identity is its kind's fields, not ``key``: ``key`` is a
# page-local citation number (``s1``, ``s2``, ...), so two unrelated pages
# both carry ``s1``. ``key`` joins a body ``(src: sK#msg-N)`` to its item.
# No persistent index: it is rebuilt from the documents on every call.

# The fields an item of each kind must carry, as strings, to be indexed.
# Anything else on the item (last_msg_id, ingested, the form of key) is
# returned as found or as None, never a reason to drop the item.
_SOURCE_MATCH_FIELDS: dict[str, tuple[str, ...]] = {
    "thread": ("key", "project", "thread_id"),
    "knowledge": ("key", "id"),
}

# §6.2: ``kind`` is a closed set. Derived from the table above so the tool's
# enum, validation and indexing cannot drift apart.
SOURCE_KINDS: tuple[str, ...] = tuple(_SOURCE_MATCH_FIELDS)

# matched_by values, in the fixed order they are reported in.
MATCHED_BY_ORDER: tuple[str, ...] = ("citation", "decides")


@dataclass
class SourceRef:
    """One indexed ``sources`` item of one wiki page."""

    doc_id: str
    status: str
    index: int
    key: str
    kind: str
    project: Optional[str] = None
    thread_id: Optional[str] = None
    knowledge_id: Optional[str] = None
    last_msg_id: Optional[str] = None
    ingested: Optional[str] = None
    # msgs cited in the body as ``<key>#msg-N``; empty when key is repeated
    cited_msgs: frozenset[str] = frozenset()
    # string ``decides[].msg`` and ``decides[].context`` of this item only
    decide_msgs: frozenset[str] = frozenset()


@dataclass
class SourceIndex:
    refs: list[SourceRef] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    # wiki pages whose status is archived / superseded, indexed or not
    dead_docs: set[str] = field(default_factory=set)


def _ingested_text(value: Any) -> Optional[str]:
    """``ingested`` as returned: a YAML date as ``YYYY-MM-DD``, a string as
    is, anything else (or absent) as None."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        return value
    return None


def _decide_msgs(item: dict[str, Any]) -> frozenset[str]:
    out: set[str] = set()
    decides = item.get("decides")
    if not isinstance(decides, list):
        return frozenset()
    for el in decides:
        if not isinstance(el, dict):
            continue
        if isinstance(el.get("msg"), str):
            out.add(el["msg"])
        ctx = el.get("context")
        if isinstance(ctx, list):
            out.update(c for c in ctx if isinstance(c, str))
    return frozenset(out)


def source_refs(
    doc_id: str, frontmatter: dict[str, Any], body: str
) -> tuple[list[SourceRef], list[dict[str, Any]]]:
    """The indexed ``sources`` items of one ``type: wiki`` page, and the
    ones left out.

    A non-wiki document yields ``([], [])``. Each left-out item, or the
    page's whole ``sources`` when it is not a list, is one
    ``{doc_id, location, reason[, field]}`` entry, reason one of
    ``sources_not_list`` / ``not_mapping`` / ``unknown_kind`` / ``bad_key``
    / ``bad_field``. A key repeated within the page (see
    :func:`duplicate_source_keys`, whatever the kinds) keeps its items but
    disables body citations for that key, reported once as
    ``{doc_id, location: "sources", key, reason:
    "duplicate_key_citation_disabled"}``.
    Pinned by tests/test_doc_links_sources.py::TestSourceRefs.
    """
    if not _is_wiki(frontmatter):
        return [], []
    status = doc_status(frontmatter)
    sources = frontmatter.get("sources")
    if not isinstance(sources, list):
        return [], [
            {"doc_id": doc_id, "location": "sources", "reason": "sources_not_list"}
        ]

    # insertion-ordered for the diagnostics, constant-time for membership
    duplicated = dict.fromkeys(d["key"] for d in duplicate_source_keys(frontmatter))
    skipped: list[dict[str, Any]] = [
        {
            "doc_id": doc_id,
            "location": "sources",
            "key": key,
            "reason": "duplicate_key_citation_disabled",
        }
        for key in duplicated
    ]
    cited: dict[str, set[str]] = {}
    for _, key, msg in body_thread_citations(body):
        if key not in duplicated:
            cited.setdefault(key, set()).add(msg)

    refs: list[SourceRef] = []
    for i, item in enumerate(sources):
        loc = f"sources[{i}]"

        def skip(reason: str, fld: Optional[str] = None) -> None:
            s: dict[str, Any] = {"doc_id": doc_id, "location": loc, "reason": reason}
            if fld is not None:
                s["field"] = fld
            skipped.append(s)

        if not isinstance(item, dict):
            skip("not_mapping")
            continue
        kind = item.get("kind")
        if kind not in SOURCE_KINDS:
            skip("unknown_kind")
            continue
        bad = [
            f for f in _SOURCE_MATCH_FIELDS[kind] if not isinstance(item.get(f), str)
        ]
        if bad:
            if bad[0] == "key":
                skip("bad_key")
            else:
                skip("bad_field", bad[0])
            continue
        key = item["key"]
        ref = SourceRef(
            doc_id=doc_id,
            status=status,
            index=i,
            key=key,
            kind=kind,
            ingested=_ingested_text(item.get("ingested")),
        )
        if kind == "thread":
            ref.project = item["project"]
            ref.thread_id = item["thread_id"]
            lm = item.get("last_msg_id")
            ref.last_msg_id = lm if isinstance(lm, str) else None
            ref.cited_msgs = frozenset(cited.get(key, ()))
            ref.decide_msgs = _decide_msgs(item)
        else:
            ref.knowledge_id = item["id"]
        refs.append(ref)
    return refs, skipped


def build_source_index(docs: Iterable[Any]) -> SourceIndex:
    """:func:`source_refs` over every document handed in.

    The caller chooses the document set; for R1 it is the store's scan,
    where a working copy shadows its canonical document.
    """
    index = SourceIndex()
    for doc in docs:
        fm = doc.frontmatter or {}
        refs, skipped = source_refs(doc.doc_id, fm, doc.body or "")
        index.refs.extend(refs)
        index.skipped.extend(skipped)
        if _is_wiki(fm) and is_dead(fm):
            index.dead_docs.add(doc.doc_id)
    return index


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and value != ""


def validate_source_query(
    *,
    kind: Any,
    project: Any = None,
    thread_id: Any = None,
    knowledge_id: Any = None,
    msg_id: Any = None,
    include_dead: Any = False,
) -> None:
    """Raise ValueError when the query is not one :func:`find_by_source`
    answers.

    Refused: an unknown ``kind``; a missing or empty required argument
    (thread: ``project`` and ``thread_id``; knowledge: ``id``); an argument
    of the other kind given (not ``None``): ``id`` with a thread query,
    ``project`` / ``thread_id`` / ``msg_id`` with a knowledge query; a
    ``msg_id`` that is empty or not a string (``""`` is not "omitted");
    ``include_dead`` that is not a bool.
    Pinned by tests/test_doc_links_sources.py::TestFindBySource::
    test_bad_query_is_refused.
    """
    if kind not in SOURCE_KINDS:
        raise ValueError(
            f"kind は {' / '.join(SOURCE_KINDS)} のどちらかにしてください: {kind!r}"
        )
    if kind == "thread":
        for name, value in (("project", project), ("thread_id", thread_id)):
            if not _non_empty_str(value):
                raise ValueError(f"kind: thread では {name} が必須です（空でない文字列）")
        if knowledge_id is not None:
            raise ValueError("id は kind: knowledge のときだけ使えます")
    else:
        if not _non_empty_str(knowledge_id):
            raise ValueError("kind: knowledge では id が必須です（空でない文字列）")
        for name, value in (
            ("project", project),
            ("thread_id", thread_id),
            ("msg_id", msg_id),
        ):
            if value is not None:
                raise ValueError(f"{name} は kind: thread のときだけ使えます")
    if msg_id is not None:
        if not _non_empty_str(msg_id):
            raise ValueError("msg_id は空でない文字列にしてください")
    if not isinstance(include_dead, bool):
        raise ValueError(f"include_dead は true / false にしてください: {include_dead!r}")


def find_by_source(
    index: SourceIndex,
    *,
    kind: str,
    project: Optional[str] = None,
    thread_id: Optional[str] = None,
    knowledge_id: Optional[str] = None,
    msg_id: Optional[str] = None,
    include_dead: bool = False,
) -> dict[str, Any]:
    """Wiki pages whose ``sources`` hold the given source.

    Matching is exact and case-sensitive on ``(project, thread_id)`` for a
    thread and on the string ``id`` for knowledge. One result per matching
    item, ``{doc_id, status, key, kind, ingested, matched_by}`` plus
    ``last_msg_id`` for a thread, sorted by doc_id, key, then position.

    With ``msg_id`` (thread only) an item matches only through
    ``citation`` (a body ``<key>#msg-N`` of that page, key not repeated) or
    ``decides`` (that item's own ``decides[].msg`` / ``decides[].context``);
    ``matched_by`` lists the routes in the order citation, decides, and an
    item with neither is left out. ``last_msg_id`` alone never matches.
    Without ``msg_id``, and for knowledge, ``matched_by`` is ``[]``.

    Dead pages (archived / superseded) and their skipped entries are left
    out unless ``include_dead``. Raises ValueError on a bad query (see
    :func:`validate_source_query`).
    Pinned by tests/test_doc_links_sources.py::TestFindBySource.
    """
    validate_source_query(
        kind=kind,
        project=project,
        thread_id=thread_id,
        knowledge_id=knowledge_id,
        msg_id=msg_id,
        include_dead=include_dead,
    )
    matches: list[tuple[tuple[str, str, int], dict[str, Any]]] = []
    for ref in index.refs:
        if ref.kind != kind:
            continue
        if not include_dead and ref.status in DEAD_STATUSES:
            continue
        if kind == "thread":
            if ref.project != project or ref.thread_id != thread_id:
                continue
            matched_by: list[str] = []
            if msg_id is not None:
                routes = {
                    "citation": msg_id in ref.cited_msgs,
                    "decides": msg_id in ref.decide_msgs,
                }
                matched_by = [m for m in MATCHED_BY_ORDER if routes[m]]
                if not matched_by:
                    continue
            hit: dict[str, Any] = {
                "doc_id": ref.doc_id,
                "status": ref.status,
                "key": ref.key,
                "kind": ref.kind,
                "last_msg_id": ref.last_msg_id,
                "ingested": ref.ingested,
                "matched_by": matched_by,
            }
        else:
            if ref.knowledge_id != knowledge_id:
                continue
            hit = {
                "doc_id": ref.doc_id,
                "status": ref.status,
                "key": ref.key,
                "kind": ref.kind,
                "ingested": ref.ingested,
                "matched_by": [],
            }
        matches.append(((ref.doc_id, ref.key, ref.index), hit))
    matches.sort(key=lambda m: m[0])

    if include_dead:
        skipped = list(index.skipped)
    else:
        skipped = [s for s in index.skipped if s["doc_id"] not in index.dead_docs]
    return {"matches": [m[1] for m in matches], "skipped": skipped}


# ----------------------------------------------------------------------
# Graph
# ----------------------------------------------------------------------


@dataclass
class LinkGraph:
    """Edges between documents.

    ``links`` keeps targets that do not exist (that is what broken_link
    reads). ``backlinks`` and ``superseded_by`` hold every edge, from live
    and dead documents alike; the checks decide which ones count. Every
    list is sorted.
    """

    links: dict[str, list[str]] = field(default_factory=dict)
    backlinks: dict[str, list[str]] = field(default_factory=dict)
    supersedes: dict[str, list[str]] = field(default_factory=dict)
    superseded_by: dict[str, list[str]] = field(default_factory=dict)

    def for_doc(self, doc_id: str) -> dict[str, list[str]]:
        """The four lists for one document (empty when it has none)."""
        return {
            "links": list(self.links.get(doc_id, [])),
            "backlinks": list(self.backlinks.get(doc_id, [])),
            "supersedes": list(self.supersedes.get(doc_id, [])),
            "superseded_by": list(self.superseded_by.get(doc_id, [])),
        }


def build_link_graph(docs: Iterable[Any]) -> LinkGraph:
    graph = LinkGraph()
    backlinks: dict[str, set[str]] = {}
    superseded_by: dict[str, set[str]] = {}
    for doc in docs:
        fm = doc.frontmatter or {}
        links = document_links(doc.doc_id, fm, doc.body or "")
        sups = document_supersedes(doc.doc_id, fm)
        graph.links[doc.doc_id] = sorted(links)
        graph.supersedes[doc.doc_id] = sorted(sups)
        for target in links:
            backlinks.setdefault(target, set()).add(doc.doc_id)
        for target in sups:
            superseded_by.setdefault(target, set()).add(doc.doc_id)
    graph.backlinks = {k: sorted(v) for k, v in backlinks.items()}
    graph.superseded_by = {k: sorted(v) for k, v in superseded_by.items()}
    return graph


# ----------------------------------------------------------------------
# Lint
# ----------------------------------------------------------------------


def normalize_checks(checks: Optional[Iterable[str]]) -> list[str]:
    """Validate a ``checks`` argument; ``None`` means every check.

    Raises ValueError on an empty list or an unknown name. Duplicates are
    dropped; the result is in :data:`ALL_CHECKS` order.
    """
    if checks is None:
        return list(ALL_CHECKS)
    if isinstance(checks, str):
        checks = [checks]
    requested = list(checks)
    if not requested:
        raise ValueError(
            f"checks が空です。有効な検査: {', '.join(ALL_CHECKS)}"
        )
    unknown = [c for c in requested if c not in ALL_CHECKS]
    if unknown:
        raise ValueError(
            f"未知の検査: {', '.join(map(str, unknown))}。"
            f"有効な検査: {', '.join(ALL_CHECKS)}"
        )
    return [c for c in ALL_CHECKS if c in requested]


def _doc_type(frontmatter: dict[str, Any]) -> str:
    return str(frontmatter.get("type") or frontmatter.get("doc_type") or "")


def _last_verified_optional(frontmatter: dict[str, Any]) -> bool:
    """Conventions v1.4: a ``type: wiki`` draft may omit ``last_verified``."""
    return (
        _doc_type(frontmatter).strip().lower() == "wiki"
        and doc_status(frontmatter) == "draft"
    )


def lint_documents(
    targets: Iterable[Any],
    all_docs: Iterable[Any],
    *,
    checks: list[str],
    stale_after_days: int,
    today: date,
    doc_type: Optional[str] = None,
) -> dict[str, Any]:
    """Run ``checks`` over the live ``targets`` against the whole graph.

    ``all_docs`` is every document in every repository; links into another
    repository resolve against it. Dead targets, and targets whose type is
    not ``doc_type`` (exact match on ``type`` or ``doc_type``), are skipped.

    Returns ``{"checked_count", "counts", "findings"}``. ``counts`` carries
    every check that ran, zero included, so "none found" differs from "not
    run". Findings sort by check order, then doc_id, then target.
    Pinned by tests/test_doc_links.py::TestLintShape.
    """
    all_docs = list(all_docs)
    by_id = {d.doc_id: d for d in all_docs}
    graph = build_link_graph(all_docs)

    def alive(doc_id: str) -> bool:
        doc = by_id.get(doc_id)
        return doc is not None and not is_dead(doc.frontmatter or {})

    selected = []
    for doc in targets:
        fm = doc.frontmatter or {}
        if is_dead(fm):
            continue
        if doc_type is not None and _doc_type(fm) != doc_type:
            continue
        selected.append(doc)

    findings: list[dict[str, Any]] = []

    def add(check: str, doc: Any, **extra: Any) -> None:
        finding = {"check": check, "doc_id": doc.doc_id, "path": doc.path or ""}
        finding.update(extra)
        findings.append(finding)

    for doc in selected:
        fm = doc.frontmatter or {}
        doc_id = doc.doc_id
        # Use the graph built from the full scan, so the target's links are
        # the same edges everyone else sees.
        links = graph.links.get(doc_id)
        if links is None:
            links = sorted(document_links(doc_id, fm, doc.body or ""))

        if "broken_link" in checks:
            for target in links:
                if target not in by_id:
                    add("broken_link", doc, target=target)

        if "dead_link" in checks:
            for target in links:
                linked = by_id.get(target)
                if linked is not None and is_dead(linked.frontmatter or {}):
                    successor = [
                        s for s in graph.superseded_by.get(target, []) if alive(s)
                    ]
                    add("dead_link", doc, target=target, successor=successor)

        if "orphan" in checks:
            live_refs = [
                s
                for s in graph.backlinks.get(doc_id, [])
                if s != doc_id and alive(s)
            ]
            if not live_refs:
                add("orphan", doc)

        raw_lv = fm.get("last_verified")
        lv = parse_last_verified(raw_lv)

        if "stale" in checks and lv is not None:
            age = (today - lv).days
            if age > stale_after_days:
                add("stale", doc, last_verified=lv.isoformat(), age_days=age)

        # A draft wiki page without last_verified is not unverified; one
        # with an unreadable value still is (tests/test_doc_links.py::
        # TestUnverified::test_draft_wiki_missing_is_negative and
        # test_draft_wiki_not_a_date_is_positive).
        if (
            "unverified" in checks
            and lv is None
            and not (raw_lv is None and _last_verified_optional(fm))
        ):
            extra = {} if raw_lv is None else {"last_verified": str(raw_lv)}
            add("unverified", doc, **extra)

        if "superseded_active" in checks:
            declared_by = graph.superseded_by.get(doc_id, [])
            if declared_by:
                add("superseded_active", doc, superseded_by=list(declared_by))

        if "invalid_link" in checks:
            for raw in invalid_body_links(doc.body or ""):
                add("invalid_link", doc, location="body", raw=raw)
            for key, raw in invalid_frontmatter_refs(fm):
                add("invalid_link", doc, location=key, raw=raw)

        if "invalid_decides" in checks:
            for extra in invalid_decides(fm):
                add("invalid_decides", doc, **extra)

        if "decide_citation_missing" in checks:
            for extra in missing_decide_citations(fm, doc.body or ""):
                add("decide_citation_missing", doc, **extra)

        if "duplicate_source_key" in checks:
            for extra in duplicate_source_keys(fm):
                add("duplicate_source_key", doc, **extra)

    order = {c: i for i, c in enumerate(ALL_CHECKS)}
    findings.sort(
        key=lambda f: (order[f["check"]], f["doc_id"], f.get("target", ""))
    )
    counts = {c: 0 for c in checks}
    for f in findings:
        counts[f["check"]] += 1
    return {
        "checked_count": len(selected),
        "counts": counts,
        "findings": findings,
    }
