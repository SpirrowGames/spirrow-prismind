"""Pure helpers for ``update_wiki_page`` (PR-A: core, not published).

Design: thread T-prismind-idempotent-atomic-update. The request is msg-867
(P3's wording); the design is Bohr msg-869 as revised by msg-871, msg-873,
msg-875 and msg-877, with Einstein's go in msg-878. This module holds the
parts that do not touch the filesystem: the internal frontmatter fields,
type-strict comparison, input validation, the request fingerprint, the
``sources_upsert`` merge, and the seal over the latest (``current``)
idempotency record. :class:`~.filesystem_document_store.
FilesystemDocumentStore` does the locking and publishing.

The seal (msg-875 R3''', msg-877 R3''''): the one record whose
``applied_revision`` is ``"current"`` carries ``seal_pad`` (a fresh random
``sha256:``-shaped value per write, not a secret) and ``seal``. The seal is
the sha256 of the file's text with the hex of its own ``seal`` line set to
the hex of ``seal_pad``. The ``seal`` line has one fixed lexical form,
:data:`SEAL_LINE_RE`; only its 64 hex characters are ever replaced, so the
replacement has the same length in characters and in UTF-8 bytes. What the
seal detects is an unmanaged edit that left the idempotency record and its
``seal`` / ``seal_pad`` lines alone; an edit that changes, removes or
recomputes the record itself is outside what it guarantees (msg-873
R3'').
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Optional

from .doc_links import FINGERPRINT_RE, duplicate_source_keys

__all__ = [
    "IDEMPOTENCY_FIELD",
    "INTERNAL_FIELDS",
    "INGESTED_FIELD",
    "ingested_date",
    "utc_clock",
    "CURRENT",
    "UNKNOWN",
    "MISSING",
    "UNKNOWN_AFTER_UNMANAGED_EDIT",
    "SEAL_LINE_RE",
    "WikiUpdateInputError",
    "SealRenderInvariantError",
    "strict_equal",
    "validate_request",
    "request_fingerprint",
    "merge_sources",
    "new_seal_pad",
    "seal_text",
    "seal_matches",
    "materialize_records",
    "has_current_record",
]

IDEMPOTENCY_FIELD = "prismind_idempotency"
# The frontmatter fields only Prismind sets (msg-869 §5, msg-867 「内部の記録を
# 守る」). A normal save keeps them as they are; only update_wiki_page changes
# them.
INTERNAL_FIELDS: tuple[str, ...] = ("sources", "ingested", IDEMPOTENCY_FIELD)

# The per-item field of ``sources`` that only Prismind sets (msg-1031 §2).
INGESTED_FIELD = "ingested"
# Its form: the UTC date, ``YYYY-MM-DD`` (msg-1034 「その日の日付」), made by
# :func:`ingested_date`.

CURRENT = "current"
UNKNOWN = "unknown"
UNKNOWN_AFTER_UNMANAGED_EDIT = "unknown_after_unmanaged_edit"

SEAL_LINE_RE = re.compile(r'^[ ]+seal: "sha256:([0-9a-f]{64})"$', re.MULTILINE)
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)


class _Missing:
    """An argument that was not sent (distinct from an explicit ``None``)."""

    _instance: Optional["_Missing"] = None

    def __new__(cls) -> "_Missing":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


MISSING: Any = _Missing()


class WikiUpdateInputError(ValueError):
    """The request is malformed (decision step 2). Nothing was read or written."""


class SealRenderInvariantError(RuntimeError):
    """The rendered text did not carry exactly one seal line for this write.

    Raised before any temp file is written; the document and its records are
    unchanged and the lock is released (msg-877 R3''''; pinned by
    ``tests/test_wiki_update.py::TestSealRenderInvariant``).
    """


# ----------------------------------------------------------------------
# Type-strict comparison (msg-871 R7)
# ----------------------------------------------------------------------


def strict_equal(a: Any, b: Any) -> bool:
    """Equality that also requires equal types, recursively.

    ``True`` and ``1``, ``1`` and ``1.0`` are different here, although
    Python's ``==`` says otherwise. Mapping keys are compared the same way.
    """
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if len(a) != len(b):
            return False
        b_keys = {(type(k), k): k for k in b}
        for k, v in a.items():
            other = b_keys.get((type(k), k))
            if other is None and (type(k), k) not in b_keys:
                return False
            if not strict_equal(v, b[other]):
                return False
        return True
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(
            strict_equal(x, y) for x, y in zip(a, b)
        )
    return a == b


# ----------------------------------------------------------------------
# Input (decision step 2) and fingerprint
# ----------------------------------------------------------------------


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and value != ""


# The fields a ``sources_upsert`` item of each kind must carry as strings
# (conventions §6.2). Private to this module: the public ``SOURCE_KINDS`` /
# ``source_refs`` of doc_links went with the R1 search (#66, ruling A), and
# only these write-side checks remain. The keys are the accepted kinds.
_SOURCE_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "thread": ("key", "project", "thread_id"),
    "knowledge": ("key", "id"),
}
_SOURCE_KINDS: tuple[str, ...] = tuple(_SOURCE_REQUIRED_FIELDS)


def _source_refs(sources: list[Any]) -> list[dict[str, Any]]:
    """The problems found in a ``sources_upsert`` list, first one first.

    The caller has already refused an item that is not a mapping or whose
    ``kind`` is not in :data:`_SOURCE_KINDS` (:func:`validate_request` does,
    before calling this), so only keys and required fields are checked here.
    A key repeated in the list comes first, one entry per key
    (``{location: "sources", key, reason: "duplicate_key_citation_disabled"}``),
    then one entry per item: ``bad_key`` (``key`` not a string) or
    ``bad_field`` with the first required field that is not a string. An
    empty list means the items are well formed.
    Pinned by tests/test_wiki_update.py::TestSourcesUpsertValidation.
    """
    problems: list[dict[str, Any]] = [
        {
            "location": "sources",
            "key": d["key"],
            "reason": "duplicate_key_citation_disabled",
        }
        for d in duplicate_source_keys({"type": "wiki", "sources": sources})
    ]
    for i, item in enumerate(sources):
        loc = f"sources[{i}]"
        bad = [
            f for f in _SOURCE_REQUIRED_FIELDS[item["kind"]]
            if not isinstance(item.get(f), str)
        ]
        if bad:
            if bad[0] == "key":
                problems.append({"location": loc, "reason": "bad_key"})
            else:
                problems.append(
                    {"location": loc, "reason": "bad_field", "field": bad[0]}
                )
    return problems


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def validate_request(
    *,
    doc_id: Any,
    expected_revision: Any,
    idempotency_key: Any,
    content: Any = MISSING,
    sources_upsert: Any = MISSING,
    expect_no_prior_producer_write: Any = MISSING,
    producer: Any = MISSING,
) -> str:
    """Decision step 2. Raises :class:`WikiUpdateInputError`.

    Returns the request fingerprint (:func:`request_fingerprint`), hashed
    from the bytes this check already encoded, so a valid request is
    serialised once (PR #68 gate round 2, advisory 1; equality with
    :func:`request_fingerprint` is pinned by ``tests/test_wiki_update.py::
    TestFingerprint::test_validate_returns_the_fingerprint``).

    ``content`` is optional, but ``content: null`` is an input error and is
    never read as "delete the body" (msg-867). Each ``sources_upsert`` item
    is checked for its shape: a known ``kind`` and that kind's fields as
    strings, and ``key`` unique within the upsert (:func:`_source_refs`).
    The key length is not limited (msg-873 Obj-2-6). An item that carries
    ``ingested`` is refused (msg-1034).
    """
    if not _non_empty_str(doc_id):
        raise WikiUpdateInputError("doc_id must be a non-empty string")
    if not _non_empty_str(expected_revision):
        raise WikiUpdateInputError("expected_revision must be a non-empty string")
    if not _non_empty_str(idempotency_key):
        raise WikiUpdateInputError("idempotency_key must be a non-empty string")
    if content is None:
        raise WikiUpdateInputError(
            "content: null is not accepted; omit the key to keep the body"
        )
    if content is not MISSING and not isinstance(content, str):
        raise WikiUpdateInputError("content must be a string when given")
    if expect_no_prior_producer_write is not MISSING and not isinstance(
        expect_no_prior_producer_write, bool
    ):
        raise WikiUpdateInputError(
            "expect_no_prior_producer_write must be a boolean when given"
        )
    if sources_upsert is not MISSING:
        if not isinstance(sources_upsert, list):
            raise WikiUpdateInputError("sources_upsert must be a list when given")
        for i, item in enumerate(sources_upsert):
            if not isinstance(item, dict):
                raise WikiUpdateInputError(f"sources_upsert[{i}] is not a mapping")
            if item.get("kind") not in _SOURCE_KINDS:
                raise WikiUpdateInputError(
                    f"sources_upsert[{i}].kind must be one of {list(_SOURCE_KINDS)}"
                )
            if INGESTED_FIELD in item:
                # Prismind alone sets ``ingested`` (msg-867, msg-1034); the
                # key is refused whatever its value, ``null`` included.
                raise WikiUpdateInputError(
                    f"sources_upsert[{i}].{INGESTED_FIELD} is set by Prismind; "
                    "do not send it"
                )
        skipped = _source_refs(sources_upsert)
        if skipped:
            first = skipped[0]
            raise WikiUpdateInputError(
                "sources_upsert is malformed: "
                + ", ".join(
                    f"{k}={first[k]}" for k in ("location", "reason", "field", "key")
                    if k in first
                )
            )
    try:
        encoded = _canonical_json(
            _fingerprint_payload(
                doc_id, expected_revision, content, sources_upsert,
                expect_no_prior_producer_write, producer,
            )
        ).encode("utf-8")
    except UnicodeEncodeError:
        # e.g. an unpaired surrogate: the fingerprint could not be computed
        raise WikiUpdateInputError(
            "request contains text that is not valid Unicode"
        ) from None
    except (TypeError, ValueError) as e:
        raise WikiUpdateInputError(f"request is not plain JSON data: {e}") from None
    try:
        idempotency_key.encode("utf-8")
    except UnicodeEncodeError:
        raise WikiUpdateInputError(
            "idempotency_key is not valid Unicode"
        ) from None
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _fingerprint_payload(
    doc_id: Any,
    expected_revision: Any,
    content: Any,
    sources_upsert: Any,
    expect_no_prior_producer_write: Any,
    producer: Any = MISSING,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "doc_id": doc_id,
        "expected_revision": expected_revision,
    }
    # A key that was not sent is absent from the payload, so "no content"
    # and "content" fingerprint differently (msg-867).
    if content is not MISSING:
        payload["content"] = content
    if sources_upsert is not MISSING:
        payload["sources_upsert"] = sources_upsert
    if expect_no_prior_producer_write is not MISSING:
        payload["expect_no_prior_producer_write"] = expect_no_prior_producer_write
    # ``producer`` is an argument like any other, so it is in the
    # fingerprint (msg-867: every argument but the key; msg-1101).
    if producer is not MISSING:
        payload["producer"] = producer
    return payload


def request_fingerprint(
    *,
    doc_id: str,
    expected_revision: str,
    content: Any = MISSING,
    sources_upsert: Any = MISSING,
    expect_no_prior_producer_write: Any = MISSING,
    producer: Any = MISSING,
) -> str:
    """``sha256:`` + hex of the canonical JSON of every argument but the key."""
    text = _canonical_json(
        _fingerprint_payload(
            doc_id, expected_revision, content, sources_upsert,
            expect_no_prior_producer_write, producer,
        )
    )
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    """The production clock (current UTC time). Tests patch this name."""
    return datetime.now(timezone.utc)


def utc_clock(now: Any = None) -> Optional[datetime]:
    """Check an injected clock and convert it to UTC; ``None`` stays ``None``.

    ``None`` means "use the production clock when the date is needed", so
    nothing is sampled here. A timezone-aware ``datetime`` is returned in
    UTC. A naive ``datetime`` (no UTC date can be derived), any
    non-``datetime`` value, and an aware value whose UTC conversion falls
    outside ``datetime``'s range raise :class:`ValueError`. Pinned by
    ``tests/test_wiki_update.py::TestIngestedDate``.
    """
    if now is None:
        return None
    if not isinstance(now, datetime):
        raise ValueError("now must be a timezone-aware datetime")
    if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
        raise ValueError("now must be timezone-aware; a naive datetime has no UTC date")
    try:
        return now.astimezone(timezone.utc)
    except OverflowError:
        raise ValueError("now is outside the range of a UTC datetime") from None


def ingested_date(now: Any = None) -> str:
    """The UTC date (``YYYY-MM-DD``) written as a ``sources`` item's ``ingested``.

    ``now`` is an injectable clock, checked by :func:`utc_clock`. ``None``
    samples the production clock (:func:`_utc_now`) at the moment of this
    call, so the store calls it inside decision 6, under the document
    lock. A timezone-aware ``datetime`` is converted to UTC before the date
    is taken, so ``2026-12-04 00:30+09:00`` gives ``2026-12-03``. The date
    is formatted with :meth:`date.isoformat`, which always zero-pads the
    year to four digits (year 999 gives ``0999-01-02``). Pinned by
    ``tests/test_wiki_update.py::TestIngestedDate``.
    """
    clock = utc_clock(now)
    if clock is None:
        clock = _utc_now()
    return clock.date().isoformat()


def merge_sources(
    existing: Any,
    upsert: list[dict[str, Any]],
    *,
    ingested: str,
    content_sent: bool,
) -> list[Any]:
    """Replace the item with the same ``key`` or append; others untouched.

    ``existing`` absent (``None``) starts an empty list. Where the page
    already repeats a key, the first occurrence is replaced.

    ``ingested`` is per item (msg-1031 §2, design msg-1034 as revised by
    msg-1036, go msg-1037). An appended item gets ``ingested`` whether or
    not ``content`` was sent. A replaced item gets ``ingested`` when
    ``content_sent``; otherwise it keeps the replaced item's ``ingested``,
    and stays without one if it had none. Items not in ``upsert`` are not
    touched. The caller never sends ``ingested`` itself
    (:func:`validate_request` refuses it). Pinned by
    ``tests/test_wiki_update.py::TestPerItemIngested``.
    """
    if existing is None:
        merged: list[Any] = []
    elif isinstance(existing, list):
        merged = list(existing)
    else:
        raise WikiUpdateInputError(
            "the page's sources is not a list; it cannot be upserted into"
        )
    for item in upsert:
        new_item = dict(item)
        for i, old in enumerate(merged):
            if isinstance(old, dict) and strict_equal(old.get("key"), item["key"]):
                if content_sent:
                    new_item[INGESTED_FIELD] = ingested
                elif INGESTED_FIELD in old:
                    new_item[INGESTED_FIELD] = old[INGESTED_FIELD]
                merged[i] = new_item
                break
        else:
            new_item[INGESTED_FIELD] = ingested
            merged.append(new_item)
    return merged


# ----------------------------------------------------------------------
# Seal (msg-875 R3''', msg-877 R3'''')
# ----------------------------------------------------------------------


def new_seal_pad() -> str:
    """A fresh per-write placeholder, shaped like a fingerprint. Not a secret."""
    return "sha256:" + secrets.token_hex(32)


def _frontmatter_span(text: str) -> Optional[tuple[int, int]]:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return None
    return match.start(1), match.end(1)


def _seal_lines_with_hex(text: str, hex_value: str) -> list[re.Match]:
    span = _frontmatter_span(text)
    if span is None:
        return []
    start, end = span
    return [
        m
        for m in SEAL_LINE_RE.finditer(text, start, end)
        if m.group(1) == hex_value
    ]


def _digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def seal_text(text: str, pad: str) -> str:
    """Fill in the seal of a text rendered with ``seal == seal_pad == pad``.

    The frontmatter must carry exactly one :data:`SEAL_LINE_RE` line whose
    hex is ``pad``'s; otherwise :class:`SealRenderInvariantError` (no retry:
    zero lines is a renderer invariant violation, two is a 256-bit random
    collision, msg-877 R3''''). Only that line's hex is replaced.
    """
    pad_hex = pad[len("sha256:"):]
    lines = _seal_lines_with_hex(text, pad_hex)
    if len(lines) != 1:
        raise SealRenderInvariantError(
            f"expected exactly one seal line for this write, found {len(lines)}"
        )
    seal_hex = _digest(text)[len("sha256:"):]
    m = lines[0]
    return text[: m.start(1)] + seal_hex + text[m.end(1):]


def seal_matches(raw: bytes, record: Any) -> bool:
    """True when ``raw`` still is the text the ``current`` record sealed.

    Fails closed: raw that is not strict UTF-8 or does not encode back to the
    same bytes, a record without well-formed ``seal`` / ``seal_pad``, or a
    number of matching seal lines other than one all count as a mismatch.
    """
    if not isinstance(record, dict):
        return False
    seal, pad = record.get("seal"), record.get("seal_pad")
    if not (
        isinstance(seal, str) and FINGERPRINT_RE.fullmatch(seal)
        and isinstance(pad, str) and FINGERPRINT_RE.fullmatch(pad)
    ):
        return False
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return False
    if text.encode("utf-8") != raw:
        return False
    seal_hex = seal[len("sha256:"):]
    lines = _seal_lines_with_hex(text, seal_hex)
    if len(lines) != 1:
        return False
    m = lines[0]
    padded = text[: m.start(1)] + pad[len("sha256:"):] + text[m.end(1):]
    return _digest(padded) == seal


# ----------------------------------------------------------------------
# Records
# ----------------------------------------------------------------------


def sources_present(frontmatter: dict[str, Any]) -> bool:
    """Whether ``frontmatter`` counts as having non-empty ``sources`` (R3-a).

    Empty: the key absent, ``None``, or an empty list. Non-empty: a list
    with at least one element. Any other value (a string, a mapping,
    ``False``, ``0`` ...) counts as non-empty, so a value that cannot be
    judged refuses the first write instead of overwriting it (msg-1001
    A3). Judged by type and length, not truthiness. Pinned by
    ``tests/test_wiki_update.py::TestPriorSources::test_boundary_values``.
    """
    if "sources" not in frontmatter:
        return False
    value = frontmatter["sources"]
    if value is None:
        return False
    if isinstance(value, list):
        return len(value) > 0
    return True


def has_current_record(frontmatter: dict[str, Any]) -> bool:
    records = frontmatter.get(IDEMPOTENCY_FIELD)
    return isinstance(records, dict) and any(
        isinstance(r, dict) and r.get("applied_revision") == CURRENT
        for r in records.values()
    )


def materialize_records(records: Any, first_raw: bytes, revision: str) -> Any:
    """Turn the ``current`` record into a concrete revision or ``unknown``.

    ``first_raw`` must be the bytes read first under the lock, never a
    re-serialisation, and ``revision`` their revision (msg-871 R4,
    msg-873 R4''). The record loses ``seal`` and ``seal_pad`` either way
    (msg-877 R4''''). Anything that is not a mapping of records is returned
    unchanged.
    """
    if not isinstance(records, dict):
        return records
    out: dict[Any, Any] = {}
    for key, record in records.items():
        if isinstance(record, dict) and record.get("applied_revision") == CURRENT:
            concrete = revision if seal_matches(first_raw, record) else UNKNOWN
            out[key] = {"fp": record.get("fp"), "applied_revision": concrete}
        else:
            out[key] = record
    return out
