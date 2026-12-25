"""update_wiki_page core (PR-A), thread T-prismind-idempotent-atomic-update.

The request is msg-867; the design is msg-869 as revised by msg-871, msg-873,
msg-875 and msg-877 (go: msg-878). R3-a (``prior_sources_exist``) is msg-969,
designed in msg-999 as revised by msg-1001 (go: msg-1002). Per-item
``ingested`` (PR-A3) is msg-1031 §2, designed in msg-1034 as revised by
msg-1036 (go: msg-1037). Most tests drive the filesystem store
directly. The tool function is tested for decision 1 with the real
predicate, and for its argument forwarding and response mapping with the
producer id sent (PR #68 gate round 1, finding 3). PR-B (msg-1103, go
msg-1104 / msg-1125) publishes the tool with a self-declared ``producer``
that must be exactly ``PRODUCER_ID``; ``TestPublished`` drives it through
the low-level MCP server, schema validation included.
"""

import ast
import asyncio
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from spirrow_prismind.call_auth import PRODUCER_ID, CallAuth, is_producer
from spirrow_prismind.integrations import filesystem_document_store as fds
from spirrow_prismind.integrations import wiki_update as wu
from spirrow_prismind.integrations.doc_lock import revision_of
from spirrow_prismind.integrations.document_store import (
    ConcurrentExternalEdit,
    ConditionalWriteUnsupported,
    DocumentStore,
    DocumentStoreError,
    InternalFieldProtected,
    WikiUpdateResult,
)
from spirrow_prismind.integrations.filesystem_document_store import (
    FilesystemDocumentStore,
    parse_frontmatter,
)
from spirrow_prismind.integrations.google_document_store import GoogleDocumentStore

THREAD_SRC = {
    "key": "s1",
    "kind": "thread",
    "project": "spirrow-magickit",
    "thread_id": "T-llm-wiki-ingest-and-query",
    "last_msg_id": "msg-10",
}


_D1 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
_D2 = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)
_D3 = datetime(2026, 12, 3, 23, 59, tzinfo=timezone.utc)


@pytest.fixture
def root(tmp_path):
    (tmp_path / "spirrow-docs" / "docs").mkdir(parents=True)
    (tmp_path / "repos.toml").write_text(
        '[repos]\nspirrow-docs = "spirrow-docs"\n', encoding="utf-8"
    )
    return tmp_path


def _store(root):
    return FilesystemDocumentStore(
        root=str(root), work_root=str(root / "_work"), user_name="test_user"
    )


@pytest.fixture
def store(root):
    return _store(root)


def _page(store, title="Wiki Page", body="# page\n"):
    doc = store.create(
        project_id="spirrow-docs",
        folder_path="wiki",
        name=title,
        content=body,
        frontmatter={"type": "wiki", "title": title},
    )
    return doc.doc_id, store._resolve_path(doc.doc_id), doc.revision


def _apply(store, doc_id, rev, key, **kw):
    return store.apply_wiki_update(
        doc_id, expected_revision=rev, idempotency_key=key, **kw
    )


def _records(path):
    fm, _ = parse_frontmatter(fds.decode_text(path.read_bytes()))
    return fm.get(wu.IDEMPOTENCY_FIELD)


def _tmp_files(directory):
    return [p for p in Path(directory).iterdir() if ".tmp" in p.name or p.name.startswith(".")]


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------


class TestStrictEqual:
    @pytest.mark.parametrize(
        "a,b",
        [(True, 1), (1, 1.0), ([True], [1]), ({"a": 1}, {"a": True}),
         ({1: "x"}, {True: "x"}), (None, "")],
    )
    def test_different_types_differ(self, a, b):
        assert not wu.strict_equal(a, b)

    def test_equal_nested(self):
        v = [{"key": "s1", "n": 1, "f": [1.5, None, True]}]
        assert wu.strict_equal(v, [{"key": "s1", "n": 1, "f": [1.5, None, True]}])


class TestFingerprint:
    def _fp(self, **kw):
        base = {"doc_id": "d:x", "expected_revision": "sha256:" + "0" * 64}
        base.update(kw)
        return wu.request_fingerprint(**base)

    def test_absent_content_differs_from_any_content(self):
        assert self._fp() != self._fp(content="")

    def test_expected_revision_is_included(self):
        assert self._fp() != self._fp(expected_revision="sha256:" + "1" * 64)

    def test_key_is_not_included(self):
        # request_fingerprint has no idempotency_key parameter at all
        with pytest.raises(TypeError):
            self._fp(idempotency_key="k")

    @pytest.mark.parametrize(
        "kw",
        [{}, {"content": "本文\n"}, {"sources_upsert": [THREAD_SRC]},
         {"content": "", "expect_no_prior_producer_write": False}],
    )
    def test_validate_returns_the_fingerprint(self, kw):
        base = {"doc_id": "d:x", "expected_revision": "sha256:" + "0" * 64, **kw}
        assert wu.validate_request(idempotency_key="k", **base) == (
            wu.request_fingerprint(**base)
        )

    def test_bool_and_int_differ(self):
        assert self._fp(sources_upsert=[{"n": True}]) != self._fp(
            sources_upsert=[{"n": 1}]
        )


# ----------------------------------------------------------------------
# decision order (msg-867)
# ----------------------------------------------------------------------


class TestDecisionOrder:
    def test_applied_returns_revision_after_write(self, store):
        doc_id, path, rev = _page(store)
        r = _apply(store, doc_id, rev, "k1", content="new\n")
        assert r.status == "applied"
        assert r.revision == revision_of(path.read_bytes())
        assert store.read(doc_id).body == "new\n"

    def test_input_error_comes_before_reading_the_document(self, store):
        with pytest.raises(wu.WikiUpdateInputError):
            _apply(store, "spirrow-docs:no/such", "sha256:x", "k", content=None)

    @pytest.mark.parametrize(
        "kw",
        [
            {"content": None},
            {"content": 3},
            {"idempotency_key": ""},
            {"expected_revision": ""},
            {"expect_no_prior_producer_write": 1},
            {"sources_upsert": {"key": "s1"}},
            {"sources_upsert": [{"key": "s1", "kind": "thread"}]},
            {"sources_upsert": ["s1"]},
            {"sources_upsert": [{"key": "s1", "kind": "nope"}]},
        ],
    )
    def test_input_errors_write_nothing(self, store, kw):
        doc_id, path, rev = _page(store)
        before = path.read_bytes()
        args = {"expected_revision": rev, "idempotency_key": "k1"}
        args.update(kw)
        with pytest.raises(wu.WikiUpdateInputError):
            store.apply_wiki_update(doc_id, **args)
        assert path.read_bytes() == before

    def test_same_key_same_request_is_already_applied_even_if_stale(self, store):
        doc_id, path, rev = _page(store)
        first = _apply(store, doc_id, rev, "k1", content="a\n")
        store.write(doc_id, "edited by an agent\n")
        before = path.read_bytes()
        again = _apply(store, doc_id, rev, "k1", content="a\n")
        assert again.status == "already_applied"
        assert again.revision == first.revision
        assert path.read_bytes() == before

    def test_conflict_comes_before_flag_and_revision(self, store):
        doc_id, path, rev = _page(store)
        _apply(store, doc_id, rev, "k1", content="a\n")
        before = path.read_bytes()
        r = _apply(
            store, doc_id, "sha256:" + "f" * 64, "k1", content="b\n",
            expect_no_prior_producer_write=True,
        )
        assert r.status == "idempotency_conflict"
        assert path.read_bytes() == before

    def test_prior_write_comes_before_revision(self, store):
        doc_id, path, rev = _page(store)
        _apply(store, doc_id, rev, "k1", content="a\n")
        before = path.read_bytes()
        r = _apply(
            store, doc_id, "sha256:" + "f" * 64, "k2", content="b\n",
            expect_no_prior_producer_write=True,
        )
        assert r.status == "prior_producer_write_exists"
        assert path.read_bytes() == before

    def test_flag_true_on_a_fresh_page_applies(self, store):
        doc_id, _, rev = _page(store)
        r = _apply(store, doc_id, rev, "k1", content="a\n",
                   expect_no_prior_producer_write=True)
        assert r.status == "applied"

    @pytest.mark.parametrize("flag", [wu.MISSING, False])
    def test_flag_absent_or_false_does_not_check_records(self, store, flag):
        """msg-871 R6: a continued update after K1 is not refused."""
        doc_id, _, rev = _page(store)
        r1 = _apply(store, doc_id, rev, "k1", content="a\n")
        r2 = _apply(store, doc_id, r1.revision, "k2", content="b\n",
                    expect_no_prior_producer_write=flag)
        assert r2.status == "applied"

    def test_revision_mismatch(self, store):
        doc_id, path, rev = _page(store)
        before = path.read_bytes()
        r = _apply(store, doc_id, "sha256:" + "f" * 64, "k1", content="a\n")
        assert r.status == "revision_mismatch"
        assert r.current_revision == rev
        assert path.read_bytes() == before
        assert _records(path) is None


_OTHER_REV = "sha256:" + "f" * 64


def _set_sources_unmanaged(store, doc_id, value):
    """Fixture: write ``sources`` straight into the file, bypassing the store.

    This gives a page that has ``sources`` but no producer record, without
    going through any save path. Returns the revision after the edit.
    """
    path = store._resolve_path(doc_id)
    fm, body = parse_frontmatter(fds.decode_text(path.read_bytes()))
    fm["sources"] = value
    path.write_bytes(fds.render_frontmatter(fm, body).encode("utf-8"))
    assert parse_frontmatter(fds.decode_text(path.read_bytes()))[0]["sources"] == value
    return revision_of(path.read_bytes())


class TestPriorSources:
    """R3-a (msg-969, design msg-999 as revised by msg-1001)."""

    def _producer_page_with_sources(self, store):
        doc_id, path, rev = _page(store)
        r = _apply(store, doc_id, rev, "k1", content="a\n", sources_upsert=[THREAD_SRC])
        assert r.status == "applied"
        return doc_id, path, r.revision

    @pytest.mark.parametrize("matching_revision", [True, False])
    def test_history_and_sources(self, store, matching_revision):
        doc_id, path, rev = self._producer_page_with_sources(store)
        before = path.read_bytes()
        r = _apply(store, doc_id, rev if matching_revision else _OTHER_REV, "k2",
                   content="b\n", expect_no_prior_producer_write=True)
        assert r.status == "prior_producer_write_exists"
        assert path.read_bytes() == before

    @pytest.mark.parametrize("matching_revision", [True, False])
    def test_history_without_sources(self, store, matching_revision):
        doc_id, path, rev = _page(store)
        r1 = _apply(store, doc_id, rev, "k1", content="a\n")
        assert "sources" not in parse_frontmatter(fds.decode_text(path.read_bytes()))[0]
        before = path.read_bytes()
        r = _apply(store, doc_id, r1.revision if matching_revision else _OTHER_REV,
                   "k2", content="b\n", expect_no_prior_producer_write=True)
        assert r.status == "prior_producer_write_exists"
        assert path.read_bytes() == before

    @pytest.mark.parametrize("matching_revision", [True, False])
    def test_sources_without_history(self, store, matching_revision):
        """Obj-2-2: decision 4 answers before decision 5 looks at the revision."""
        doc_id, path, _ = _page(store)
        rev = _set_sources_unmanaged(store, doc_id, [THREAD_SRC])
        before = path.read_bytes()
        r = _apply(store, doc_id, rev if matching_revision else _OTHER_REV, "k1",
                   content="b\n", sources_upsert=[THREAD_SRC],
                   expect_no_prior_producer_write=True)
        assert r.status == "prior_sources_exist"
        assert r.revision is None
        assert path.read_bytes() == before
        assert _records(path) is None

    def test_neither_goes_on_to_decision_5(self, store):
        doc_id, path, rev = _page(store)
        before = path.read_bytes()
        r = _apply(store, doc_id, _OTHER_REV, "k1", content="b\n",
                   expect_no_prior_producer_write=True)
        assert r.status == "revision_mismatch"
        assert path.read_bytes() == before
        r = _apply(store, doc_id, rev, "k1", content="b\n",
                   expect_no_prior_producer_write=True)
        assert r.status == "applied"

    @pytest.mark.parametrize(
        "value,refused",
        [
            ([], False),
            (None, False),
            ([THREAD_SRC], True),
            (["anything"], True),
            ("", True),
            ("s1", True),
            ({}, True),
            (False, True),
            (0, True),
        ],
    )
    def test_boundary_values(self, store, value, refused):
        doc_id, path, _ = _page(store)
        rev = _set_sources_unmanaged(store, doc_id, value)
        before = path.read_bytes()
        r = _apply(store, doc_id, rev, "k1", content="b\n",
                   expect_no_prior_producer_write=True)
        if refused:
            assert r.status == "prior_sources_exist"
            assert path.read_bytes() == before
        else:
            # goes on to decision 5, which matches, and applies
            assert r.status == "applied"

    def test_absent_key_goes_on_to_decision_5(self, store):
        doc_id, path, rev = _page(store)
        assert "sources" not in parse_frontmatter(fds.decode_text(path.read_bytes()))[0]
        r = _apply(store, doc_id, rev, "k1", content="b\n",
                   expect_no_prior_producer_write=True)
        assert r.status == "applied"

    @pytest.mark.parametrize("flag", [wu.MISSING, False])
    def test_flag_absent_or_false_skips_decision_4(self, store, flag):
        """Obj-2-1: PR #68's activation condition (``is True``) is kept."""
        doc_id, path, _ = _page(store)
        rev = _set_sources_unmanaged(store, doc_id, [THREAD_SRC])
        r = _apply(store, doc_id, rev, "k1", content="b\n",
                   expect_no_prior_producer_write=flag)
        assert r.status == "applied"

    def test_resend_is_already_applied_even_with_sources(self, store):
        """Decision 3 comes before decision 4."""
        doc_id, path, rev = _page(store)
        args = dict(content="a\n", sources_upsert=[THREAD_SRC],
                    expect_no_prior_producer_write=True)
        first = _apply(store, doc_id, rev, "k1", **args)
        assert first.status == "applied"
        assert parse_frontmatter(fds.decode_text(path.read_bytes()))[0]["sources"]
        before = path.read_bytes()
        again = _apply(store, doc_id, rev, "k1", **args)
        assert again.status == "already_applied"
        assert again.revision == first.revision
        assert path.read_bytes() == before

    def test_conflict_comes_before_prior_sources(self, store):
        doc_id, path, rev = _page(store)
        _apply(store, doc_id, rev, "k1", content="a\n", sources_upsert=[THREAD_SRC],
               expect_no_prior_producer_write=True)
        before = path.read_bytes()
        r = _apply(store, doc_id, rev, "k1", content="b\n",
                   expect_no_prior_producer_write=True)
        assert r.status == "idempotency_conflict"
        assert path.read_bytes() == before


class TestIdempotency:
    def test_resend_applies_once(self, store):
        doc_id, path, rev = _page(store)
        r1 = _apply(store, doc_id, rev, "k1", content="a\n",
                    sources_upsert=[THREAD_SRC])
        after = path.read_bytes()
        for _ in range(3):
            r = _apply(store, doc_id, rev, "k1", content="a\n",
                       sources_upsert=[THREAD_SRC])
            assert r.status == "already_applied"
            assert r.revision == r1.revision
        assert path.read_bytes() == after

    @pytest.mark.parametrize(
        "kw",
        [
            {"content": "b\n", "sources_upsert": [THREAD_SRC]},
            {"content": "a\n", "sources_upsert": [{**THREAD_SRC, "last_msg_id": "msg-11"}]},
            {"content": "a\n"},
        ],
    )
    def test_different_request_same_key_conflicts(self, store, kw):
        doc_id, path, rev = _page(store)
        _apply(store, doc_id, rev, "k1", content="a\n", sources_upsert=[THREAD_SRC])
        before = path.read_bytes()
        r = _apply(store, doc_id, rev, "k1", **kw)
        assert r.status == "idempotency_conflict"
        assert r.revision is None
        assert path.read_bytes() == before

    def test_key_scope_is_per_document(self, store):
        a, _, rev_a = _page(store, "Page A")
        b, _, rev_b = _page(store, "Page B")
        assert _apply(store, a, rev_a, "k1", content="x\n").status == "applied"
        assert _apply(store, b, rev_b, "k1", content="x\n").status == "applied"


class TestContentAndSources:
    def test_absent_content_keeps_body(self, store):
        doc_id, path, rev = _page(store)
        r1 = _apply(store, doc_id, rev, "k1", content="body\n")
        r2 = _apply(store, doc_id, r1.revision, "k2",
                    sources_upsert=[THREAD_SRC])
        assert r2.status == "applied"
        fm, body = parse_frontmatter(fds.decode_text(path.read_bytes()))
        assert body == "body\n"
        assert [{k: v for k, v in s.items() if k != "ingested"}
                for s in fm["sources"]] == [THREAD_SRC]

    def test_content_alone_writes_no_top_level_ingested(self, store):
        """msg-1034: ``ingested`` is per ``sources`` item, not page-wide."""
        doc_id, path, rev = _page(store)
        _apply(store, doc_id, rev, "k1", content="body\n")
        fm, _ = parse_frontmatter(fds.decode_text(path.read_bytes()))
        assert "ingested" not in fm
        assert "sources" not in fm

    def test_upsert_replaces_by_key_and_appends(self, store):
        doc_id, path, rev = _page(store)
        s2 = {"key": "s2", "kind": "knowledge", "id": "kn-1"}
        r1 = _apply(store, doc_id, rev, "k1", sources_upsert=[THREAD_SRC, s2],
                    now=_D1)
        changed = {**THREAD_SRC, "last_msg_id": "msg-20"}
        s3 = {"key": "s3", "kind": "knowledge", "id": "kn-2"}
        _apply(store, doc_id, r1.revision, "k2", sources_upsert=[changed, s3],
               now=_D2)
        fm, _ = parse_frontmatter(fds.decode_text(path.read_bytes()))
        assert fm["sources"] == [
            {**changed, "ingested": "2026-12-01"},
            {**s2, "ingested": "2026-12-01"},
            {**s3, "ingested": "2026-12-02"},
        ]


# ----------------------------------------------------------------------
# concurrency and interruption
# ----------------------------------------------------------------------


def _race(n, target):
    barrier = threading.Barrier(n)
    results, errors = [None] * n, []

    def run(i):
        try:
            barrier.wait()
            results[i] = target(i)
        except BaseException as e:  # pragma: no cover - surfaced below
            errors.append(e)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors, errors
    return results


class TestConcurrent:
    def test_same_fingerprint_applies_once(self, root):
        store = _store(root)
        doc_id, path, rev = _page(store)
        results = _race(
            4,
            lambda i: _store(root).apply_wiki_update(
                doc_id, expected_revision=rev, idempotency_key="k1",
                content="same\n",
            ),
        )
        statuses = sorted(r.status for r in results)
        assert statuses == ["already_applied"] * 3 + ["applied"]
        assert len({r.revision for r in results}) == 1
        assert len(_records(path)) == 1

    def test_different_fingerprints_one_applies(self, root):
        store = _store(root)
        doc_id, path, rev = _page(store)
        bodies = ["one\n", "two\n"]
        results = _race(
            2,
            lambda i: _store(root).apply_wiki_update(
                doc_id, expected_revision=rev, idempotency_key="k1",
                content=bodies[i], sources_upsert=[{**THREAD_SRC, "last_msg_id": f"msg-{i}"}],
            ),
        )
        statuses = [r.status for r in results]
        assert sorted(statuses) == ["applied", "idempotency_conflict"]
        winner = statuses.index("applied")
        fm, body = parse_frontmatter(fds.decode_text(path.read_bytes()))
        assert body == bodies[winner]
        assert fm["sources"][0]["last_msg_id"] == f"msg-{winner}"
        record = fm[wu.IDEMPOTENCY_FIELD]["k1"]
        assert record["fp"] == wu.request_fingerprint(
            doc_id=doc_id, expected_revision=rev, content=bodies[winner],
            sources_upsert=[{**THREAD_SRC, "last_msg_id": f"msg-{winner}"}],
        )
        assert results[winner].revision == revision_of(path.read_bytes())


class TestInterruption:
    def test_stop_before_replace_leaves_nothing_then_resend_applies(
        self, root, monkeypatch
    ):
        store = _store(root)
        doc_id, path, rev = _page(store)
        before = path.read_bytes()

        def crash(tmp, target):
            raise KeyboardInterrupt("stopped at the commit boundary")

        monkeypatch.setattr(fds, "replace_file", crash)
        with pytest.raises(KeyboardInterrupt):
            _apply(store, doc_id, rev, "k1", content="a\n")
        monkeypatch.undo()
        assert path.read_bytes() == before
        assert _records(path) is None
        assert _tmp_files(path.parent) == []

        restarted = _store(root)
        r = _apply(restarted, doc_id, rev, "k1", content="a\n")
        assert r.status == "applied"

    def test_stop_after_replace_is_applied_with_record(self, root, monkeypatch):
        store = _store(root)
        doc_id, path, rev = _page(store)
        real = fds.replace_file

        def replace_then_crash(tmp, target):
            real(tmp, target)
            raise KeyboardInterrupt("stopped right after the commit")

        monkeypatch.setattr(fds, "replace_file", replace_then_crash)
        with pytest.raises(KeyboardInterrupt):
            _apply(store, doc_id, rev, "k1", content="a\n")
        monkeypatch.undo()
        committed = path.read_bytes()

        restarted = _store(root)
        r = _apply(restarted, doc_id, rev, "k1", content="a\n")
        assert r.status == "already_applied"
        assert r.revision == revision_of(committed)
        assert path.read_bytes() == committed


# ----------------------------------------------------------------------
# applied revision across generations (msg-870 Obj-1-8, msg-872 Obj-2-5)
# ----------------------------------------------------------------------


class TestAppliedRevisionAcrossGenerations:
    def test_k1_normal_update_k2_restart(self, root):
        store = _store(root)
        doc_id, path, rev = _page(store)
        r1 = _apply(store, doc_id, rev, "k1", content="a\n")
        store.write(doc_id, "agent edit\n")
        assert _records(path)["k1"] == {
            "fp": _records(path)["k1"]["fp"], "applied_revision": r1.revision
        }
        k2_expected = revision_of(path.read_bytes())
        r3 = _apply(store, doc_id, k2_expected, "k2", content="b\n")
        assert r3.status == "applied"
        restarted = _store(root)
        k1 = _apply(restarted, doc_id, rev, "k1", content="a\n")
        assert (k1.status, k1.revision) == ("already_applied", r1.revision)
        k2 = _apply(restarted, doc_id, k2_expected, "k2", content="b\n")
        assert (k2.status, k2.revision) == ("already_applied", r3.revision)

    def test_k1_then_k2_directly_restart_both_resend(self, root):
        store = _store(root)
        doc_id, path, rev = _page(store)
        r1 = _apply(store, doc_id, rev, "k1", content="a\n")
        r2 = _apply(store, doc_id, r1.revision, "k2", content="b\n")
        records = _records(path)
        assert records["k1"] == {"fp": records["k1"]["fp"], "applied_revision": r1.revision}
        assert records["k2"]["applied_revision"] == wu.CURRENT
        restarted = _store(root)
        k1 = _apply(restarted, doc_id, rev, "k1", content="a\n")
        k2 = _apply(restarted, doc_id, r1.revision, "k2", content="b\n")
        assert (k1.status, k1.revision) == ("already_applied", r1.revision)
        assert (k2.status, k2.revision) == ("already_applied", r2.revision)

    def test_at_most_one_current_record_after_every_path(self, root):
        store = _store(root)
        doc_id, path, rev = _page(store)

        def currents():
            recs = _records(path) or {}
            return sum(1 for r in recs.values() if r["applied_revision"] == wu.CURRENT)

        r = _apply(store, doc_id, rev, "k1", content="a\n")
        assert currents() == 1
        r = _apply(store, doc_id, r.revision, "k2", sources_upsert=[THREAD_SRC])
        assert currents() == 1
        store.write(doc_id, "x\n")
        assert currents() == 0
        r = _apply(store, doc_id, revision_of(path.read_bytes()), "k3", content="c\n")
        assert currents() == 1
        store.write(doc_id, None, frontmatter={"type": "wiki", "title": "T2"})
        assert currents() == 0
        r = _apply(store, doc_id, revision_of(path.read_bytes()), "k4", content="d\n")
        store.delete(doc_id)
        assert currents() == 0
        assert all(
            set(v) == {"fp", "applied_revision"} for v in _records(path).values()
        )


# ----------------------------------------------------------------------
# seal (msg-875 R3''', msg-877 R3'''' / R4'''')
# ----------------------------------------------------------------------


class TestSeal:
    def test_unmanaged_body_edit_reports_unknown(self, store):
        doc_id, path, rev = _page(store)
        _apply(store, doc_id, rev, "k1", content="a\n")
        path.write_bytes(path.read_bytes() + b"edited in an editor\n")
        r = _apply(store, doc_id, rev, "k1", content="a\n")
        assert r.status == "already_applied"
        assert r.revision is None
        assert r.applied_revision_status == wu.UNKNOWN_AFTER_UNMANAGED_EDIT

    def test_unknown_is_stored_on_next_managed_save(self, store):
        doc_id, path, rev = _page(store)
        _apply(store, doc_id, rev, "k1", content="a\n")
        path.write_bytes(path.read_bytes() + b"edited\n")
        store.write(doc_id, "agent\n")
        assert _records(path)["k1"] == {
            "fp": _records(path)["k1"]["fp"], "applied_revision": wu.UNKNOWN
        }
        r = _apply(store, doc_id, rev, "k1", content="a\n")
        assert r.applied_revision_status == wu.UNKNOWN_AFTER_UNMANAGED_EDIT

    def test_concrete_value_survives_later_unmanaged_edit(self, store):
        doc_id, path, rev = _page(store)
        r1 = _apply(store, doc_id, rev, "k1", content="a\n")
        _apply(store, doc_id, r1.revision, "k2", content="b\n")
        path.write_bytes(path.read_bytes() + b"edited\n")
        k1 = _apply(store, doc_id, rev, "k1", content="a\n")
        assert k1.revision == r1.revision

    @pytest.mark.parametrize(
        "replacement",
        [r"    seal: sha256:\1", r"    seal: 'sha256:\1'"],
    )
    def test_seal_line_quote_change_reports_unknown(self, store, replacement):
        doc_id, path, rev = _page(store)
        _apply(store, doc_id, rev, "k1", content="a\n")
        text = path.read_bytes().decode("utf-8")
        edited = re.sub(r'^    seal: "sha256:([0-9a-f]{64})"$', replacement, text,
                        flags=re.M)
        assert edited != text
        path.write_bytes(edited.encode("utf-8"))
        r = _apply(store, doc_id, rev, "k1", content="a\n")
        assert r.applied_revision_status == wu.UNKNOWN_AFTER_UNMANAGED_EDIT

    def test_japanese_before_the_seal(self, root):
        store = _store(root)
        doc_id, path, rev = _page(store, title="日本語のページ", body="本文です\n")
        r1 = _apply(store, doc_id, rev, "k1", content="更新した本文\n")
        assert "日本語のページ" in path.read_bytes().decode("utf-8")
        again = _apply(store, doc_id, rev, "k1", content="更新した本文\n")
        assert again.revision == r1.revision
        r2 = _apply(store, doc_id, r1.revision, "k2", content="二回目\n")
        store.write(doc_id, "通常の保存\n")
        restarted = _store(root)
        assert _apply(restarted, doc_id, rev, "k1", content="更新した本文\n").revision == r1.revision
        assert _apply(restarted, doc_id, r1.revision, "k2", content="二回目\n").revision == r2.revision

    def test_seal_shaped_text_elsewhere_is_harmless(self, store, monkeypatch):
        doc_id, path, rev = _page(store)
        pad = "sha256:" + "ab" * 32
        monkeypatch.setattr(wu, "new_seal_pad", lambda: pad)
        body = f'quoted:\n    seal: "{pad}"\nand {pad} again\n'
        src = {**THREAD_SRC, "last_msg_id": pad}
        r1 = _apply(store, doc_id, rev, "k1", content=body, sources_upsert=[src])
        assert r1.status == "applied"
        assert _apply(store, doc_id, rev, "k1", content=body,
                      sources_upsert=[src]).revision == r1.revision
        monkeypatch.undo()
        r2 = _apply(store, doc_id, r1.revision, "k2", sources_upsert=[THREAD_SRC])
        assert r2.status == "applied"
        assert _records(path)["k1"]["applied_revision"] == r1.revision


class TestSealRenderInvariant:
    def _assert_unchanged(self, path, before):
        assert path.read_bytes() == before
        assert _tmp_files(path.parent) == []

    def test_zero_seal_lines_fails_without_writing(self, store, monkeypatch):
        doc_id, path, rev = _page(store)
        before = path.read_bytes()
        real = fds.render_frontmatter

        def single_quoted(fm, body):
            return re.sub(r'^(\s+seal: )"(sha256:[0-9a-f]{64})"$', r"\1'\2'",
                          real(fm, body), flags=re.M)

        monkeypatch.setattr(fds, "render_frontmatter", single_quoted)
        with pytest.raises(wu.SealRenderInvariantError):
            _apply(store, doc_id, rev, "k1", content="a\n")
        self._assert_unchanged(path, before)
        monkeypatch.undo()
        # the lock was released: a resend starts again and applies
        assert _apply(store, doc_id, rev, "k1", content="a\n").status == "applied"

    def test_two_seal_lines_fails_without_writing(self, store, monkeypatch):
        doc_id, path, _ = _page(store)
        pad = "sha256:" + "cd" * 32
        text = path.read_bytes().decode("utf-8").replace(
            "type: wiki\n", f'type: wiki\nother:\n  seal: "{pad}"\n', 1
        )
        path.write_bytes(text.encode("utf-8"))
        before = path.read_bytes()
        monkeypatch.setattr(wu, "new_seal_pad", lambda: pad)
        with pytest.raises(wu.SealRenderInvariantError):
            _apply(store, doc_id, revision_of(before), "k1", content="a\n")
        self._assert_unchanged(path, before)


class TestConcurrentExternalEdit:
    def test_change_seen_by_recheck_fails_unconditional_write(
        self, store, monkeypatch
    ):
        doc_id, path, rev = _page(store)
        _apply(store, doc_id, rev, "k1", content="a\n")
        external = path.read_bytes() + b"external\n"
        real = FilesystemDocumentStore._recheck

        def edit_then_recheck(self, *args, **kwargs):
            path.write_bytes(external)  # stays until the recheck read
            return real(self, *args, **kwargs)

        monkeypatch.setattr(FilesystemDocumentStore, "_recheck", edit_then_recheck)
        with pytest.raises(ConcurrentExternalEdit):
            store.write(doc_id, "agent\n")
        assert path.read_bytes() == external

    def test_document_without_current_record_keeps_old_behaviour(
        self, store, monkeypatch
    ):
        doc_id, path, _ = _page(store)
        real = FilesystemDocumentStore._recheck

        def edit_then_recheck(self, *args, **kwargs):
            path.write_bytes(path.read_bytes() + b"external\n")
            return real(self, *args, **kwargs)

        monkeypatch.setattr(FilesystemDocumentStore, "_recheck", edit_then_recheck)
        store.write(doc_id, "agent\n")  # guarantee 2: unconditional wins
        assert store.read(doc_id).body == "agent\n"


# ----------------------------------------------------------------------
# per-item ingested (PR-A3: msg-1031 §2, msg-1034, msg-1036, go msg-1037)
# ----------------------------------------------------------------------

_SRC_A = {"key": "a", "kind": "thread", "project": "p", "thread_id": "T-a",
          "last_msg_id": "msg-1"}
_SRC_B = {"key": "b", "kind": "thread", "project": "p", "thread_id": "T-b",
          "last_msg_id": "msg-1"}
_SRC_C = {"key": "c", "kind": "knowledge", "id": "kn-c"}


def _fm(path):
    return parse_frontmatter(fds.decode_text(path.read_bytes()))[0]


def _by_key(fm):
    return {s["key"]: s for s in fm["sources"]}


class TestPerItemIngested:
    def _a_and_b(self, store):
        """A page with A (ingested 2026-12-01) and B (2026-12-02)."""
        doc_id, path, rev = _page(store)
        r1 = _apply(store, doc_id, rev, "k1", content="x\n",
                    sources_upsert=[_SRC_A], now=_D1)
        r2 = _apply(store, doc_id, r1.revision, "k2", content="y\n",
                    sources_upsert=[_SRC_B], now=_D2)
        items = _by_key(_fm(path))
        assert items["a"]["ingested"] == "2026-12-01"
        assert items["b"]["ingested"] == "2026-12-02"
        return doc_id, path, r2.revision

    def test_content_update_touching_b_restamps_only_b(self, store):
        doc_id, path, rev = self._a_and_b(store)
        r = _apply(store, doc_id, rev, "k3", content="z\n",
                   sources_upsert=[{**_SRC_B, "last_msg_id": "msg-2"}], now=_D3)
        assert r.status == "applied"
        items = _by_key(_fm(path))
        assert items["b"]["ingested"] == "2026-12-03"
        assert items["b"]["last_msg_id"] == "msg-2"
        assert items["a"] == {**_SRC_A, "ingested": "2026-12-01"}

    def test_boundary_update_of_b_keeps_its_ingested(self, store):
        doc_id, path, rev = self._a_and_b(store)
        r = _apply(store, doc_id, rev, "k3",
                   sources_upsert=[{**_SRC_B, "last_msg_id": "msg-2"}], now=_D3)
        assert r.status == "applied"
        items = _by_key(_fm(path))
        assert items["b"] == {**_SRC_B, "last_msg_id": "msg-2",
                              "ingested": "2026-12-02"}
        assert items["a"] == {**_SRC_A, "ingested": "2026-12-01"}

    @pytest.mark.parametrize("with_content", [True, False])
    def test_adding_c_stamps_only_c(self, store, with_content):
        """msg-1036 B2: with and without ``content``."""
        doc_id, path, rev = self._a_and_b(store)
        kw = {"content": "z\n"} if with_content else {}
        r = _apply(store, doc_id, rev, "k3", sources_upsert=[_SRC_C],
                   now=_D3, **kw)
        assert r.status == "applied"
        items = _by_key(_fm(path))
        assert items["c"] == {**_SRC_C, "ingested": "2026-12-03"}
        assert items["a"] == {**_SRC_A, "ingested": "2026-12-01"}
        assert items["b"] == {**_SRC_B, "ingested": "2026-12-02"}

    def test_boundary_update_of_item_without_ingested_leaves_it_absent(self, store):
        doc_id, path, _ = _page(store)
        rev = _set_sources_unmanaged(store, doc_id, [dict(_SRC_A)])
        r = _apply(store, doc_id, rev, "k1",
                   sources_upsert=[{**_SRC_A, "last_msg_id": "msg-9"}], now=_D3)
        assert r.status == "applied"
        assert _fm(path)["sources"] == [{**_SRC_A, "last_msg_id": "msg-9"}]

    def test_no_top_level_ingested_is_written(self, store):
        doc_id, path, _ = self._a_and_b(store)
        assert "ingested" not in _fm(path)

    @pytest.mark.parametrize(
        "kw",
        [
            {"content": "z\n",
             "sources_upsert": [{**_SRC_B, "last_msg_id": "msg-2"}]},
            {"sources_upsert": [_SRC_C]},
        ],
    )
    def test_existing_top_level_ingested_is_kept(self, store, kw):
        """msg-1036 B3: no migration; the top-level value stays as it is."""
        doc_id, path, rev = self._a_and_b(store)
        fm, body = parse_frontmatter(fds.decode_text(path.read_bytes()))
        fm["ingested"] = "2020-01-01T00:00:00Z"
        path.write_bytes(fds.render_frontmatter(fm, body).encode("utf-8"))
        rev = revision_of(path.read_bytes())
        r = _apply(store, doc_id, rev, "k3", now=_D3, **kw)
        assert r.status == "applied"
        assert _fm(path)["ingested"] == "2020-01-01T00:00:00Z"

    @pytest.mark.parametrize("value", ["2026-12-01", None])
    def test_caller_sent_ingested_is_an_input_error(self, store, value):
        doc_id, path, rev = self._a_and_b(store)
        before = path.read_bytes()
        with pytest.raises(wu.WikiUpdateInputError):
            _apply(store, doc_id, rev, "k3", content="z\n",
                   sources_upsert=[{**_SRC_C, "ingested": value}])
        assert path.read_bytes() == before

    def test_resend_on_a_later_day_keeps_ingested(self, store):
        doc_id, path, rev = _page(store)
        kw = {"content": "x\n", "sources_upsert": [_SRC_A]}
        first = _apply(store, doc_id, rev, "k1", now=_D1, **kw)
        before = path.read_bytes()
        again = _apply(store, doc_id, rev, "k1", now=_D3, **kw)
        assert again.status == "already_applied"
        assert again.revision == first.revision
        assert path.read_bytes() == before
        assert _by_key(_fm(path))["a"]["ingested"] == "2026-12-01"

    def test_date_is_utc(self, store):
        doc_id, path, rev = _page(store)
        late = datetime(2026, 12, 3, 23, 30, tzinfo=timezone.utc)
        _apply(store, doc_id, rev, "k1", sources_upsert=[_SRC_A], now=late)
        assert _by_key(_fm(path))["a"]["ingested"] == "2026-12-03"


class TestIngestedDate:
    """The injected clock is converted to UTC; naive or non-datetime is refused."""

    def test_aware_offset_crossing_midnight_gives_the_utc_date(self):
        jst = timezone(timedelta(hours=9))
        assert wu.ingested_date(datetime(2026, 12, 4, 0, 30, tzinfo=jst)) == "2026-12-03"

    def test_negative_offset_crossing_midnight_gives_the_utc_date(self):
        pst = timezone(timedelta(hours=-8))
        assert wu.ingested_date(datetime(2026, 12, 3, 20, 0, tzinfo=pst)) == "2026-12-04"

    def test_none_reads_the_current_utc_date(self):
        before = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        got = wu.ingested_date(None)
        after = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        assert got in (before, after)

    @pytest.mark.parametrize(
        "value", [datetime(2026, 12, 4, 0, 30), "2026-12-04", 0]
    )
    def test_naive_or_non_datetime_is_refused(self, value):
        with pytest.raises(ValueError):
            wu.ingested_date(value)

    def test_store_persists_the_utc_date_for_an_offset_now(self, store):
        doc_id, path, rev = _page(store)
        jst = timezone(timedelta(hours=9))
        _apply(store, doc_id, rev, "k1", sources_upsert=[_SRC_A],
               now=datetime(2026, 12, 4, 0, 30, tzinfo=jst))
        assert _by_key(_fm(path))["a"]["ingested"] == "2026-12-03"

    def test_three_digit_year_is_zero_padded(self):
        assert wu.ingested_date(datetime(999, 1, 2, tzinfo=timezone.utc)) == "0999-01-02"

    def test_three_digit_year_from_the_default_clock_is_zero_padded(self, monkeypatch):
        monkeypatch.setattr(wu, "_utc_now", lambda: datetime(999, 1, 2, tzinfo=timezone.utc))
        assert wu.ingested_date(None) == "0999-01-02"

    def test_utc_conversion_out_of_range_is_refused(self):
        jst = timezone(timedelta(hours=9))
        with pytest.raises(ValueError):
            wu.ingested_date(datetime(1, 1, 1, 0, 30, tzinfo=jst))

    def test_utc_clock_none_samples_nothing(self, monkeypatch):
        def boom():
            raise AssertionError("the production clock was sampled")
        monkeypatch.setattr(wu, "_utc_now", boom)
        assert wu.utc_clock(None) is None

    def test_default_clock_is_read_under_the_lock(self, store, monkeypatch):
        """Round 2: a wait for the lock across midnight stamps the new day.

        The production clock reads 23:59:59 UTC until the store has taken
        the document lock and read the page, then 00:00:01 the next day.
        The added item must carry the later date.
        """
        doc_id, path, rev = _page(store)
        clock = {"t": datetime(2026, 12, 3, 23, 59, 59, tzinfo=timezone.utc)}
        monkeypatch.setattr(wu, "_utc_now", lambda: clock["t"])
        enter = store._enter_write

        def enter_after_midnight(*args, **kwargs):
            got = enter(*args, **kwargs)
            clock["t"] = datetime(2026, 12, 4, 0, 0, 1, tzinfo=timezone.utc)
            return got

        monkeypatch.setattr(store, "_enter_write", enter_after_midnight)
        r = _apply(store, doc_id, rev, "k1", sources_upsert=[_SRC_A])
        assert r.status == "applied"
        assert _by_key(_fm(path))["a"]["ingested"] == "2026-12-04"

    def test_store_refuses_a_naive_now_and_changes_nothing(self, store):
        doc_id, path, rev = _page(store)
        before = path.read_bytes()
        with pytest.raises(ValueError):
            _apply(store, doc_id, rev, "k1", sources_upsert=[_SRC_A],
                   now=datetime(2026, 12, 4, 0, 30))
        assert path.read_bytes() == before


# ----------------------------------------------------------------------
# internal fields on normal saves (msg-867, msg-871 R7)
# ----------------------------------------------------------------------


class TestNormalSaveKeepsInternalFields:
    def _producer_page(self, store):
        doc_id, path, rev = _page(store)
        r = _apply(store, doc_id, rev, "k1", content="a\n", sources_upsert=[THREAD_SRC])
        return doc_id, path, r

    def test_frontmatter_without_internal_fields_keeps_them(self, store):
        doc_id, path, r1 = self._producer_page(store)
        fm_before = parse_frontmatter(fds.decode_text(path.read_bytes()))[0]
        store.write(doc_id, None, frontmatter={"type": "wiki", "title": "New"})
        fm = parse_frontmatter(fds.decode_text(path.read_bytes()))[0]
        assert fm["title"] == "New"
        assert fm["sources"] == fm_before["sources"]
        assert fm[wu.IDEMPOTENCY_FIELD]["k1"]["applied_revision"] == r1.revision

    def test_legacy_top_level_ingested_survives_a_normal_save(self, store):
        """msg-1036 B1: the top-level ``ingested`` stays protected on normal saves.

        PR-A3 stopped writing it, so the page is seeded with a legacy value
        written straight into the file, then saved through ``store.write``
        with frontmatter that omits every internal field.
        """
        doc_id, path, _ = self._producer_page(store)
        fm, body = parse_frontmatter(fds.decode_text(path.read_bytes()))
        fm["ingested"] = "2020-01-01T00:00:00Z"
        path.write_bytes(fds.render_frontmatter(fm, body).encode("utf-8"))
        store.write(doc_id, None, frontmatter={"type": "wiki", "title": "New"})
        after = parse_frontmatter(fds.decode_text(path.read_bytes()))[0]
        assert after["title"] == "New"
        assert after["ingested"] == "2020-01-01T00:00:00Z"

    @pytest.mark.parametrize(
        "name,value",
        [
            ("sources", []),
            ("sources", None),
            ("ingested", "2020-01-01T00:00:00Z"),
            (wu.IDEMPOTENCY_FIELD, {}),
        ],
    )
    def test_changing_an_internal_field_is_refused(self, store, name, value):
        doc_id, path, _ = self._producer_page(store)
        before = path.read_bytes()
        fm = parse_frontmatter(fds.decode_text(before))[0]
        fm[name] = value
        with pytest.raises(InternalFieldProtected):
            store.write(doc_id, None, frontmatter=fm)
        assert path.read_bytes() == before

    def test_type_different_equal_value_is_refused(self, store):
        doc_id, path, rev = _page(store)
        src = {**THREAD_SRC, "flag": True}
        _apply(store, doc_id, rev, "k1", sources_upsert=[src])
        before = path.read_bytes()
        fm = parse_frontmatter(fds.decode_text(before))[0]
        fm["sources"] = [{**src, "flag": 1}]
        with pytest.raises(InternalFieldProtected):
            store.write(doc_id, None, frontmatter=fm)
        assert path.read_bytes() == before

    def test_setting_an_absent_internal_field_is_refused(self, store):
        doc_id, path, _ = _page(store)
        before = path.read_bytes()
        with pytest.raises(InternalFieldProtected):
            store.write(doc_id, None, frontmatter={"type": "wiki", "sources": [THREAD_SRC]})
        assert path.read_bytes() == before

    def test_read_modify_write_back_is_accepted(self, store):
        doc_id, path, _ = self._producer_page(store)
        fm = parse_frontmatter(fds.decode_text(path.read_bytes()))[0]
        records = fm[wu.IDEMPOTENCY_FIELD]
        sources = fm["sources"]
        fm["title"] = "Renamed"
        store.write(doc_id, None, frontmatter=fm)
        after = parse_frontmatter(fds.decode_text(path.read_bytes()))[0]
        assert after["title"] == "Renamed"
        assert after["sources"] == sources
        assert [{k: v for k, v in x.items() if k != "ingested"}
                for x in after["sources"]] == [THREAD_SRC]
        # the stored record was kept and materialised, not taken from input
        assert after[wu.IDEMPOTENCY_FIELD]["k1"]["applied_revision"] != wu.CURRENT
        assert after[wu.IDEMPOTENCY_FIELD]["k1"]["fp"] == records["k1"]["fp"]

    @pytest.mark.parametrize("name", list(wu.INTERNAL_FIELDS))
    def test_create_refuses_internal_fields(self, store, name):
        with pytest.raises(InternalFieldProtected):
            store.create(
                project_id="spirrow-docs", folder_path="wiki", name="X",
                content="", frontmatter={"type": "wiki", name: []},
            )
        assert not (store.work_root / "spirrow-docs/docs/wiki/X.md").exists()

    def test_body_cannot_inject_internal_fields(self, store, root):
        """A page without frontmatter: frontmatter={} renders the body
        alone, so a body that opens with a frontmatter block would become
        the frontmatter."""
        folder = root / "_work/spirrow-docs/docs/wiki"
        folder.mkdir(parents=True)
        path = folder / "plain.md"
        path.write_text("plain\n", encoding="utf-8")
        doc_id = "spirrow-docs:wiki/plain"
        assert store.read(doc_id).body == "plain\n"
        before = path.read_bytes()
        with pytest.raises(InternalFieldProtected):
            store.write(doc_id, "---\nsources: []\n---\nbody\n", frontmatter={})
        assert path.read_bytes() == before

    def test_update_document_tool_refuses_and_writes_nothing(self, store):
        from unittest.mock import MagicMock

        from spirrow_prismind.tools.document_tools import DocumentTools

        doc_id, path, _ = self._producer_page(store)
        before = path.read_bytes()
        tools = DocumentTools(store, MagicMock(), MagicMock(), MagicMock())
        result = tools.update_document(
            doc_id=doc_id, frontmatter={"type": "wiki", "sources": []}
        )
        assert result.success is False
        assert path.read_bytes() == before


# ----------------------------------------------------------------------
# decision 1 and publication (msg-871 R9)
# ----------------------------------------------------------------------


class TestUnauthorized:
    @pytest.mark.parametrize(
        "producer",
        [wu.MISSING, None, "", " ", "\t", "magickit", "ordinary-editor",
         "Magickit-Wiki-Ingest", "MAGICKIT-WIKI-INGEST", " magickit-wiki-ingest",
         "magickit-wiki-ingest ", "magickit-wiki-ingest\n", 1, True,
         ["magickit-wiki-ingest"], {"name": "magickit-wiki-ingest"},
         b"magickit-wiki-ingest"],
    )
    def test_only_the_exact_id_is_a_producer(self, producer):
        assert is_producer(producer) is False

    def test_the_exact_id_is_a_producer(self):
        assert PRODUCER_ID == "magickit-wiki-ingest"
        assert is_producer("magickit-wiki-ingest") is True

    def test_str_subclass_is_not_a_producer(self):
        class S(str):
            pass

        assert is_producer(S(PRODUCER_ID)) is False

    @pytest.mark.parametrize(
        "producer_arg",
        [{}, {"producer": None}, {"producer": ""}, {"producer": "   "},
         {"producer": "ordinary-editor"}, {"producer": "MAGICKIT-WIKI-INGEST"},
         {"producer": " magickit-wiki-ingest "}, {"producer": 7},
         {"producer": ["magickit-wiki-ingest"]}],
        ids=["missing", "null", "empty", "blank", "other-name", "case", "padded",
             "int", "list"],
    )
    @pytest.mark.parametrize(
        "arguments",
        [
            {"doc_id": "d:x", "content": None},  # invalid input
            {"doc_id": "d:x", "expected_revision": "r", "idempotency_key": "k1",
             "content": "a"},  # (would be) known key
            {"doc_id": "d:x", "expected_revision": "r", "idempotency_key": "new"},
            {"doc_id": "d:x", "expected_revision": 5, "idempotency_key": "k"},
            {},
        ],
    )
    def test_refused_without_store_access(self, arguments, producer_arg):
        from unittest.mock import MagicMock

        from spirrow_prismind.tools.document_tools import DocumentTools

        store = MagicMock(spec=DocumentStore)
        tools = DocumentTools(store, MagicMock(), MagicMock(), MagicMock())
        out = tools.update_wiki_page({**arguments, **producer_arg},
                                     auth=CallAuth.stdio("alice"))
        assert out == {"success": False, "status": "unauthorized"}
        assert store.method_calls == []

    def test_real_store_page_unchanged(self, store):
        from unittest.mock import MagicMock

        from spirrow_prismind.tools.document_tools import DocumentTools

        doc_id, path, rev = _page(store)
        before = path.read_bytes()
        tools = DocumentTools(store, MagicMock(), MagicMock(), MagicMock())
        out = tools.update_wiki_page(
            {"doc_id": doc_id, "expected_revision": rev, "idempotency_key": "k1",
             "content": "x"},
        )
        assert out == {"success": False, "status": "unauthorized"}
        assert path.read_bytes() == before

    @pytest.mark.parametrize("other", ["ordinary-editor", "Magickit-Wiki-Ingest", "", 3])
    def test_applied_key_under_another_name_reveals_nothing(self, store, other):
        """Round-11 advisory #3 (msg-1104, msg-1118): a resend of an applied
        key under another producer name gets ``unauthorized`` -- not
        ``already_applied`` nor ``idempotency_conflict`` -- and the page,
        its ``sources`` and its record stay as they are."""
        from unittest.mock import MagicMock

        from spirrow_prismind.tools.document_tools import DocumentTools

        doc_id, path, rev = _page(store)
        tools = DocumentTools(store, MagicMock(), MagicMock(), MagicMock())
        base = {"doc_id": doc_id, "expected_revision": rev, "idempotency_key": "k1",
                "content": "a\n", "sources_upsert": [THREAD_SRC]}
        first = tools.update_wiki_page({**base, "producer": PRODUCER_ID})
        assert first["status"] == "applied"
        before = path.read_bytes()
        assert _records(path)
        for args in ({**base, "producer": other}, {**base, "producer": other,
                                                    "content": "b\n"}):
            out = tools.update_wiki_page(args)
            assert out == {"success": False, "status": "unauthorized"}
        assert path.read_bytes() == before


def _wiki_server(store):
    from unittest.mock import MagicMock

    from spirrow_prismind.server import PrismindServer
    from spirrow_prismind.tools.document_tools import DocumentTools

    srv = PrismindServer()
    srv._initialized = True
    srv._project_tools = MagicMock()
    srv._document_tools = DocumentTools(store, MagicMock(), MagicMock(), MagicMock())
    return srv


def _mcp_call(srv, arguments, app="server", principal=None):
    """One ``tools/call`` through an app's low-level MCP request handler
    (schema validation and response serialisation included). On the
    principal app the request context carries ``_meta`` with ``principal``
    (``None``: no ``_meta``), as Magickit's socket client sends it."""
    import json

    from mcp import types
    from mcp.shared.context import RequestContext
    from mcp.server.lowlevel.server import request_ctx

    from spirrow_prismind.server import PRINCIPAL_META_KEY

    handler = getattr(srv, app).request_handlers[types.CallToolRequest]
    req = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name="update_wiki_page", arguments=arguments),
    )
    token = None
    if app == "principal_server":
        meta = (types.RequestParams.Meta(**{PRINCIPAL_META_KEY: principal})
                if principal is not None else None)
        token = request_ctx.set(
            RequestContext(request_id=1, meta=meta, session=None, lifespan_context=None)
        )
    try:
        res = asyncio.run(handler(req)).root
    finally:
        if token is not None:
            request_ctx.reset(token)
    assert res.isError is False, res.content[0].text
    return json.loads(res.content[0].text)


class TestPublished:
    """PR-B (msg-1103): published on every transport ``update_document`` is,
    with a schema that lets every call reach decision 1."""

    def test_in_tool_inventory_and_unscoped(self):
        from spirrow_prismind.call_auth import UNSCOPED
        from spirrow_prismind.server import TOOL_USER_SCOPE, TOOLS

        tools = {t.name: t for t in TOOLS}
        assert "update_wiki_page" in tools
        assert TOOL_USER_SCOPE["update_wiki_page"] == UNSCOPED
        schema = tools["update_wiki_page"].inputSchema
        assert "required" not in schema
        assert all("type" not in p for p in schema["properties"].values())

    @pytest.mark.parametrize("app", ["server", "principal_server"])
    def test_listed_on_both_apps(self, app):
        from mcp import types

        from spirrow_prismind.server import PrismindServer

        srv = PrismindServer()
        listed = asyncio.run(
            getattr(srv, app).request_handlers[types.ListToolsRequest](
                types.ListToolsRequest(method="tools/list")
            )
        )
        names = {t.name for t in listed.root.tools}
        assert "update_wiki_page" in names and "update_document" in names

    @pytest.mark.parametrize(
        "arguments",
        [
            {"expected_revision": "REV", "idempotency_key": "k1", "content": "x\n"},
            {"producer": 7, "expected_revision": "REV", "idempotency_key": "k1",
             "content": "x\n"},
            {"producer": "ordinary-editor", "expected_revision": "REV",
             "idempotency_key": "k1", "content": "x\n"},
            {"expected_revision": "REV", "idempotency_key": "k1", "content": None},
            # round-11 advisory #1: missing producer and a wrongly typed
            # expected_revision -- still decision 1, not a schema error
            {"expected_revision": 12, "idempotency_key": "k1", "content": "x\n"},
            {"producer": None, "expected_revision": [], "idempotency_key": 3,
             "content": None, "sources_upsert": "nope",
             "expect_no_prior_producer_write": "yes"},
        ],
        ids=["missing", "int", "other-name", "missing+content-null",
             "missing+revision-int", "null+everything-wrong"],
    )
    def test_refused_through_mcp_changes_nothing(self, store, arguments):
        doc_id, path, rev = _page(store)
        before = path.read_bytes()
        args = dict(arguments, doc_id=doc_id)
        if args.get("expected_revision") == "REV":
            args["expected_revision"] = rev
        out = _mcp_call(_wiki_server(store), args)
        assert out == {"success": False, "status": "unauthorized"}
        assert path.read_bytes() == before

    def test_producer_with_content_null_is_input_error(self, store):
        doc_id, path, rev = _page(store)
        before = path.read_bytes()
        out = _mcp_call(_wiki_server(store), {
            "producer": PRODUCER_ID, "doc_id": doc_id, "expected_revision": rev,
            "idempotency_key": "k1", "content": None,
        })
        assert out["status"] == "invalid_input"
        assert path.read_bytes() == before

    def test_producer_with_revision_int_is_input_error(self, store):
        doc_id, path, _ = _page(store)
        before = path.read_bytes()
        out = _mcp_call(_wiki_server(store), {
            "producer": PRODUCER_ID, "doc_id": doc_id, "expected_revision": 12,
            "idempotency_key": "k1", "content": "x\n",
        })
        assert out["status"] == "invalid_input"
        assert path.read_bytes() == before

    @pytest.mark.parametrize(
        "app,principal",
        [("server", None), ("principal_server", "magickit"),
         ("principal_server", None)],
        ids=["legacy", "principal", "principal-no-meta"],
    )
    def test_producer_reaches_the_store(self, store, app, principal):
        doc_id, path, rev = _page(store)
        srv = _wiki_server(store)
        args = {"producer": PRODUCER_ID, "doc_id": doc_id, "expected_revision": rev,
                "idempotency_key": "k1", "content": "new body\n",
                "sources_upsert": [THREAD_SRC]}
        out = _mcp_call(srv, args, app=app, principal=principal)
        assert out["status"] == "applied"
        assert out["success"] is True
        assert "sources" not in out
        fm, body = parse_frontmatter(fds.decode_text(path.read_bytes()))
        assert body.endswith("new body\n")
        assert [s["key"] for s in fm["sources"]] == ["s1"]
        after = path.read_bytes()
        again = _mcp_call(srv, args, app=app, principal=principal)
        assert again == {"success": True, "status": "already_applied",
                         "applied_revision": out["revision"]}
        assert path.read_bytes() == after
        refused = _mcp_call(srv, {**args, "producer": "ordinary-editor"},
                            app=app, principal=principal)
        assert refused == {"success": False, "status": "unauthorized"}
        assert path.read_bytes() == after

    @pytest.mark.parametrize("app", ["server", "principal_server"])
    def test_refused_on_both_apps(self, store, app):
        doc_id, path, rev = _page(store)
        before = path.read_bytes()
        out = _mcp_call(_wiki_server(store), {
            "doc_id": doc_id, "expected_revision": rev, "idempotency_key": "k1",
            "content": None}, app=app, principal="magickit")
        assert out == {"success": False, "status": "unauthorized"}
        assert path.read_bytes() == before

    def test_unknown_argument_is_input_error(self, store):
        """PR #76 gate round 1, finding 2: an argument outside the contract
        is refused after decision 1, so it cannot slip past the fingerprint."""
        doc_id, path, rev = _page(store)
        srv = _wiki_server(store)
        base = {"producer": PRODUCER_ID, "doc_id": doc_id, "expected_revision": rev,
                "idempotency_key": "k1", "content": "a\n"}
        before = path.read_bytes()
        out = _mcp_call(srv, {**base, "extra": "a"})
        assert out["success"] is False
        assert out["status"] == "invalid_input"
        assert "extra" in out["message"]
        assert path.read_bytes() == before
        first = _mcp_call(srv, base)
        assert first["status"] == "applied"
        after = path.read_bytes()
        # a resend that differs only in an unknown key is not already_applied
        again = _mcp_call(srv, {**base, "extra": "b"})
        assert again["status"] == "invalid_input"
        assert path.read_bytes() == after
        # unauthorized comes first, unknown key or not
        assert _mcp_call(srv, {**base, "producer": "x", "extra": "a"}) == {
            "success": False, "status": "unauthorized"}
        assert _mcp_call(srv, {k: v for k, v in base.items() if k != "producer"}
                         | {"expect_no_prior_producer_wirte": True}) == {
            "success": False, "status": "unauthorized"}
        assert path.read_bytes() == after

    def test_producer_is_in_the_fingerprint(self):
        base = {"doc_id": "d:x", "expected_revision": "r", "content": "a"}
        assert wu.request_fingerprint(**base) != wu.request_fingerprint(
            **base, producer=PRODUCER_ID)
        assert wu.validate_request(**base, idempotency_key="k", producer=PRODUCER_ID) \
            == wu.request_fingerprint(**base, producer=PRODUCER_ID)


class TestOtherStores:
    def test_google_store_refuses(self):
        assert (
            GoogleDocumentStore.apply_wiki_update is DocumentStore.apply_wiki_update
        )
        with pytest.raises(ConditionalWriteUnsupported):
            DocumentStore.apply_wiki_update(
                None, "d:x", expected_revision="r", idempotency_key="k",
                content="a", sources_upsert=wu.MISSING,
                expect_no_prior_producer_write=wu.MISSING,
            )


# ----------------------------------------------------------------------
# PR #68 gate round 1
# ----------------------------------------------------------------------


class TestInputEncoding:
    """Findings 1 and 2: values that cannot be fingerprinted or stored
    exactly are input errors (decision 2), before the document is read."""

    @pytest.mark.parametrize(
        "kw",
        [
            {"idempotency_key": "a\u0085b"},
            {"sources_upsert": [{**THREAD_SRC, "last_msg_id": "msg\u00851"}]},
        ],
    )
    def test_non_round_tripping_values_are_refused(self, store, kw):
        doc_id, path, rev = _page(store)
        before = path.read_bytes()
        args = {"expected_revision": rev, "idempotency_key": "k1", **kw}
        with pytest.raises(wu.WikiUpdateInputError):
            store.apply_wiki_update(doc_id, **args)
        assert path.read_bytes() == before

    def test_round_trip_refusal_comes_before_reading(self, store):
        with pytest.raises(wu.WikiUpdateInputError):
            _apply(store, "spirrow-docs:no/such", "sha256:x", "a\u0085b")

    @pytest.mark.parametrize(
        "kw",
        [
            {"content": "x\ud800"},
            {"idempotency_key": "k\ud800"},
            {"sources_upsert": [{**THREAD_SRC, "last_msg_id": "m\ud800"}]},
        ],
    )
    def test_unpaired_surrogates_are_input_errors(self, store, kw):
        doc_id, path, rev = _page(store)
        before = path.read_bytes()
        args = {"expected_revision": rev, "idempotency_key": "k1", **kw}
        with pytest.raises(wu.WikiUpdateInputError):
            store.apply_wiki_update(doc_id, **args)
        assert path.read_bytes() == before

    def test_other_line_breaks_round_trip_and_replay(self, root):
        store = _store(root)
        doc_id, _, rev = _page(store)
        key = "k\u2028\r\n\tx"
        r1 = _apply(store, doc_id, rev, key, content="a\n")
        assert r1.status == "applied"
        again = _apply(_store(root), doc_id, rev, key, content="a\n")
        assert (again.status, again.revision) == ("already_applied", r1.revision)


class _ProducerTools:
    """The real tool, called with the producer id sent (PR-B msg-1103)."""

    def __init__(self, tools):
        self._tools = tools

    def update_wiki_page(self, arguments, **kw):
        return self._tools.update_wiki_page({"producer": PRODUCER_ID, **arguments}, **kw)


def _producer_tools(store):
    from unittest.mock import MagicMock

    from spirrow_prismind.tools import document_tools

    return _ProducerTools(
        document_tools.DocumentTools(store, MagicMock(), MagicMock(), MagicMock())
    )


class TestAuthorizedAdapter:
    """Finding 3: the tool's argument forwarding and response mapping."""

    @pytest.mark.parametrize(
        "result,expected",
        [
            (WikiUpdateResult("applied", revision="R"),
             {"success": True, "status": "applied", "revision": "R"}),
            (WikiUpdateResult("already_applied", revision="R1"),
             {"success": True, "status": "already_applied", "applied_revision": "R1"}),
            (WikiUpdateResult("already_applied", revision=None,
                              applied_revision_status=wu.UNKNOWN_AFTER_UNMANAGED_EDIT),
             {"success": True, "status": "already_applied", "applied_revision": None,
              "applied_revision_status": "unknown_after_unmanaged_edit"}),
            (WikiUpdateResult("idempotency_conflict"),
             {"success": False, "status": "idempotency_conflict"}),
            (WikiUpdateResult("prior_producer_write_exists"),
             {"success": False, "status": "prior_producer_write_exists"}),
            (WikiUpdateResult("prior_sources_exist"),
             {"success": False, "status": "prior_sources_exist"}),
            (WikiUpdateResult("revision_mismatch", current_revision="C"),
             {"success": False, "status": "revision_mismatch", "current_revision": "C"}),
        ],
    )
    def test_result_mapping(self, result, expected):
        from unittest.mock import MagicMock

        store = MagicMock(spec=DocumentStore)
        store.apply_wiki_update.return_value = result
        out = _producer_tools(store).update_wiki_page(
            {"doc_id": "d:x", "expected_revision": "r", "idempotency_key": "k"}
        )
        assert out == expected
        assert "sources" not in out

    @pytest.mark.parametrize(
        "error,status",
        [
            (wu.WikiUpdateInputError("bad"), "invalid_input"),
            (ConditionalWriteUnsupported("d:x", "update_wiki_page"), "unsupported"),
            (wu.SealRenderInvariantError("0 lines"), "internal_error"),
        ],
    )
    def test_errors_are_distinct_from_success(self, error, status):
        from unittest.mock import MagicMock

        store = MagicMock(spec=DocumentStore)
        store.apply_wiki_update.side_effect = error
        out = _producer_tools(store).update_wiki_page(
            {"doc_id": "d:x", "expected_revision": "r", "idempotency_key": "k"}
        )
        assert out["success"] is False
        assert out["status"] == status

    def test_forwarding_keeps_omitted_apart_from_null(self):
        from unittest.mock import MagicMock

        store = MagicMock(spec=DocumentStore)
        store.apply_wiki_update.return_value = WikiUpdateResult("applied", revision="R")
        tools = _producer_tools(store)
        tools.update_wiki_page(
            {"doc_id": "d:x", "expected_revision": "r", "idempotency_key": "k"}
        )
        _, kwargs = store.apply_wiki_update.call_args
        assert kwargs["content"] is wu.MISSING
        assert kwargs["sources_upsert"] is wu.MISSING
        assert kwargs["expect_no_prior_producer_write"] is wu.MISSING
        assert kwargs["producer"] == PRODUCER_ID
        tools.update_wiki_page(
            {"doc_id": "d:x", "expected_revision": "r", "idempotency_key": "k",
             "content": None, "sources_upsert": [THREAD_SRC],
             "expect_no_prior_producer_write": True}
        )
        args, kwargs = store.apply_wiki_update.call_args
        assert args == ("d:x",)
        assert kwargs == {
            "expected_revision": "r", "idempotency_key": "k", "content": None,
            "sources_upsert": [THREAD_SRC], "expect_no_prior_producer_write": True,
            "producer": PRODUCER_ID,
        }

    def test_end_to_end_on_the_filesystem_store(self, store):
        doc_id, path, rev = _page(store)
        tools = _producer_tools(store)
        base = {"doc_id": doc_id, "expected_revision": rev, "idempotency_key": "k1"}
        assert tools.update_wiki_page({**base, "content": None})["status"] == "invalid_input"
        assert tools.update_wiki_page({**base, "content": "\ud800"})["status"] == "invalid_input"
        first = tools.update_wiki_page({**base, "content": "a\n"})
        assert first["status"] == "applied"
        again = tools.update_wiki_page({**base, "content": "a\n"})
        assert again == {"success": True, "status": "already_applied",
                         "applied_revision": first["revision"]}
        path.write_bytes(path.read_bytes() + b"edited\n")
        unknown = tools.update_wiki_page({**base, "content": "a\n"})
        assert unknown == {
            "success": True, "status": "already_applied", "applied_revision": None,
            "applied_revision_status": "unknown_after_unmanaged_edit",
        }
        conflict = tools.update_wiki_page({**base, "content": "b\n"})
        assert conflict == {"success": False, "status": "idempotency_conflict"}

    def test_prior_sources_exist_end_to_end(self, store):
        doc_id, path, _ = _page(store)
        rev = _set_sources_unmanaged(store, doc_id, [THREAD_SRC])
        before = path.read_bytes()
        out = _producer_tools(store).update_wiki_page(
            {"doc_id": doc_id, "expected_revision": rev, "idempotency_key": "k1",
             "content": "b\n", "expect_no_prior_producer_write": True}
        )
        assert out == {"success": False, "status": "prior_sources_exist"}
        assert path.read_bytes() == before


# ----------------------------------------------------------------------
# sources_upsert shape checks, kept private to wiki_update
# ----------------------------------------------------------------------

_T = {"key": "s1", "kind": "thread", "project": "p", "thread_id": "T-a"}
_K = {"key": "s2", "kind": "knowledge", "id": "k-1"}


class TestSourcesUpsertValidation:
    """The checks #68 ran through doc_links.SOURCE_KINDS / source_refs.

    #66 (ruling A) withdrew those public names with the R1 search; the
    main -> develop merge moved the write-side checks into wiki_update
    (thread T-prismind-memory-server-url-hits-mcp-proxy msg-927). The
    expected results below were captured from validate_request on develop
    6e6e61b, before the move, so the move changes no outcome.
    """

    @pytest.mark.parametrize(
        "upsert",
        [
            [_T],
            [_K],
            [_T, _K],
            [],
            [{**_T, "last_msg_id": 5, "extra": 1}],
            [{"key": "", "kind": "thread", "project": "", "thread_id": ""}],
        ],
    )
    def test_accepted(self, upsert):
        wu.validate_request(
            doc_id="d:x", expected_revision="r", idempotency_key="k",
            sources_upsert=upsert,
        )

    @pytest.mark.parametrize(
        "upsert, message",
        [
            ({"key": "s1"}, "sources_upsert must be a list when given"),
            (["s1"], "sources_upsert[0] is not a mapping"),
            ([{"key": "s1", "kind": "nope"}],
             "sources_upsert[0].kind must be one of ['thread', 'knowledge']"),
            ([{"key": "s1"}],
             "sources_upsert[0].kind must be one of ['thread', 'knowledge']"),
            ([{"key": "s1", "kind": "thread"}],
             "sources_upsert is malformed: location=sources[0], "
             "reason=bad_field, field=project"),
            ([{"kind": "thread", "project": "p", "thread_id": "T"}],
             "sources_upsert is malformed: location=sources[0], reason=bad_key"),
            ([{"key": 1, "kind": "thread", "project": "p", "thread_id": "T"}],
             "sources_upsert is malformed: location=sources[0], reason=bad_key"),
            ([{"key": "s1", "kind": "thread", "project": 1, "thread_id": "T"}],
             "sources_upsert is malformed: location=sources[0], "
             "reason=bad_field, field=project"),
            ([{"key": "s1", "kind": "thread", "project": "p", "thread_id": None}],
             "sources_upsert is malformed: location=sources[0], "
             "reason=bad_field, field=thread_id"),
            ([{"key": "s1", "kind": "knowledge"}],
             "sources_upsert is malformed: location=sources[0], "
             "reason=bad_field, field=id"),
            ([{**_T, "ingested": "2026-12-01"}],
             "sources_upsert[0].ingested is set by Prismind; do not send it"),
            ([_K, {**_T, "ingested": None}],
             "sources_upsert[1].ingested is set by Prismind; do not send it"),
            ([{"key": "s1", "kind": "knowledge", "id": 3}],
             "sources_upsert is malformed: location=sources[0], "
             "reason=bad_field, field=id"),
            ([_T, {**_K, "key": "s1"}],
             "sources_upsert is malformed: location=sources, "
             "reason=duplicate_key_citation_disabled, key=s1"),
            ([_T, _T],
             "sources_upsert is malformed: location=sources, "
             "reason=duplicate_key_citation_disabled, key=s1"),
            ([_K, {**_K, "id": 4}],
             "sources_upsert is malformed: location=sources, "
             "reason=duplicate_key_citation_disabled, key=s2"),
            ([_T, {"key": "s3", "kind": "thread", "project": "p"}, dict(_T)],
             "sources_upsert is malformed: location=sources, "
             "reason=duplicate_key_citation_disabled, key=s1"),
        ],
    )
    def test_refused(self, upsert, message):
        with pytest.raises(wu.WikiUpdateInputError) as e:
            wu.validate_request(
                doc_id="d:x", expected_revision="r", idempotency_key="k",
                sources_upsert=upsert,
            )
        assert str(e.value) == message

    def test_does_not_use_withdrawn_doc_links_names(self):
        # Every import in the module, whatever its form (relative or
        # absolute, one line or several, aliased or not).
        tree = ast.parse(Path(wu.__file__).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").endswith(
                "doc_links"
            ):
                imported.update(alias.name for alias in node.names)
        for name in ("SOURCE_KINDS", "source_refs"):
            assert name not in imported
            assert not hasattr(wu, name)
