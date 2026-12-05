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
msg-169 and msg-171.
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

        if "unverified" in checks and lv is None:
            extra = {} if raw_lv is None else {"last_verified": str(raw_lv)}
            add("unverified", doc, **extra)

        if "superseded_active" in checks:
            declared_by = graph.superseded_by.get(doc_id, [])
            if declared_by:
                add("superseded_active", doc, superseded_by=list(declared_by))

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
