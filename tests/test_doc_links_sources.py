"""R1: reverse lookup of wiki pages by ``sources`` (pure functions).

Design: thread T-prismind-conditional-write-and-sources-index, msg-368 as
amended by msg-370 / msg-372 / msg-374. The tool wiring is in
test_catalog_tools.py::TestFindWikiBySource.
"""

from datetime import date, datetime

import pytest
import yaml

from spirrow_prismind.integrations.doc_links import (
    build_source_index,
    find_by_source,
    source_refs,
)
from spirrow_prismind.integrations.document_store import StoredDoc


def wiki(doc_id, sources, body="", **fm):
    fm.setdefault("type", "wiki")
    fm["sources"] = sources
    return StoredDoc(
        doc_id=doc_id,
        title=doc_id,
        body=body,
        url="",
        mime_type="text/markdown",
        path=f"{doc_id.replace(':', '/')}.md",
        frontmatter=fm,
    )


def thread_item(key, thread_id="T-a", project="spirrow-magickit", **extra):
    item = {
        "key": key,
        "kind": "thread",
        "project": project,
        "thread_id": thread_id,
        "last_msg_id": "msg-30",
        "ingested": date(2026, 12, 6),
    }
    item.update(extra)
    return item


def find(docs, **query):
    query.setdefault("kind", "thread")
    if query["kind"] == "thread":
        query.setdefault("project", "spirrow-magickit")
        query.setdefault("thread_id", "T-a")
    return find_by_source(build_source_index(docs), **query)


def ids(result):
    return [(m["doc_id"], m["key"]) for m in result["matches"]]


class TestSourceRefs:
    def test_non_wiki_is_ignored(self):
        d = wiki("p:design", [thread_item("s1")], type="design")
        assert source_refs(d.doc_id, d.frontmatter, d.body) == ([], [])
        assert find([d])["matches"] == []

    @pytest.mark.parametrize("value", [None, "s1", {"key": "s1"}])
    def test_sources_not_a_list(self, value):
        d = wiki("p:wiki-a", value)
        refs, skipped = source_refs(d.doc_id, d.frontmatter, d.body)
        assert refs == []
        assert skipped == [
            {"doc_id": "p:wiki-a", "location": "sources", "reason": "sources_not_list"}
        ]

    def test_malformed_items_are_skipped_with_reason(self):
        d = wiki(
            "p:wiki-a",
            [
                "s1",  # 0 not a mapping
                {"key": "s2", "kind": "code", "path": "x.py"},  # 1 closed set
                {"key": "s3", "project": "P", "thread_id": "T"},  # 2 no kind
                {"kind": "thread", "project": "P", "thread_id": "T"},  # 3 no key
                {"key": 2, "kind": "knowledge", "id": "42"},  # 4 int key
                {"key": "s6", "kind": "thread", "thread_id": "T"},  # 5 no project
                {"key": "s7", "kind": "knowledge", "id": 42},  # 6 int id
                {"key": "s8", "kind": "knowledge", "id": "42"},  # 7 fine
            ],
        )
        refs, skipped = source_refs(d.doc_id, d.frontmatter, d.body)
        assert [r.index for r in refs] == [7]
        assert [
            (s["location"], s["reason"], s.get("field")) for s in skipped
        ] == [
            ("sources[0]", "not_mapping", None),
            ("sources[1]", "unknown_kind", None),
            ("sources[2]", "unknown_kind", None),
            ("sources[3]", "bad_key", None),
            ("sources[4]", "bad_key", None),
            ("sources[5]", "bad_field", "project"),
            ("sources[6]", "bad_field", "id"),
        ]

    def test_mixed_key_types_do_not_break_sorting(self):
        # Obj-10-2: key: s1 and key: 2 in one page used to reach a
        # str/int comparison when sorting by (doc_id, key).
        d = wiki(
            "p:wiki-a",
            [
                {"key": "s1", "kind": "knowledge", "id": "42"},
                {"key": 2, "kind": "knowledge", "id": "42"},
                {"kind": "knowledge", "id": "42"},
            ],
        )
        r = find([d], kind="knowledge", knowledge_id="42")
        assert ids(r) == [("p:wiki-a", "s1")]
        assert [s["reason"] for s in r["skipped"]] == ["bad_key", "bad_key"]

    def test_missing_metadata_is_null_not_skipped(self):
        # Obj-10-3: only the matching fields are required.
        d = wiki(
            "p:wiki-a",
            [{"key": "s1", "kind": "thread", "project": "spirrow-magickit",
              "thread_id": "T-a"}],
        )
        r = find([d])
        assert r["skipped"] == []
        assert r["matches"] == [
            {
                "doc_id": "p:wiki-a",
                "status": "active",
                "key": "s1",
                "kind": "thread",
                "last_msg_id": None,
                "ingested": None,
                "matched_by": [],
            }
        ]

    @pytest.mark.parametrize(
        "value, expected",
        [
            (date(2026, 12, 6), "2026-12-06"),
            (datetime(2026, 12, 6, 9, 30), "2026-12-06"),
            ("2026-12-06", "2026-12-06"),
            ("yesterday", "yesterday"),
            (20261206, None),
        ],
    )
    def test_ingested_forms(self, value, expected):
        d = wiki("p:wiki-a", [thread_item("s1", ingested=value)])
        assert find([d])["matches"][0]["ingested"] == expected

    def test_non_string_last_msg_id_is_null(self):
        d = wiki("p:wiki-a", [thread_item("s1", last_msg_id=30)])
        assert find([d])["matches"][0]["last_msg_id"] is None

    def test_yaml_dates_from_real_frontmatter(self):
        fm = yaml.safe_load(
            "type: wiki\n"
            "sources:\n"
            "  - {key: s1, kind: thread, project: spirrow-magickit, "
            "thread_id: T-a, last_msg_id: msg-30, ingested: 2026-12-06}\n"
            "  - {key: s2, kind: knowledge, id: \"42\", ingested: 2026-12-06}\n"
        )
        d = StoredDoc(
            doc_id="p:wiki-a", title="", body="", url="",
            mime_type="text/markdown", path="", frontmatter=fm,
        )
        assert find([d])["matches"][0]["ingested"] == "2026-12-06"
        assert ids(find([d], kind="knowledge", knowledge_id="42")) == [
            ("p:wiki-a", "s2")
        ]


class TestFindBySource:
    def test_thread_match_is_exact_and_case_sensitive(self):
        docs = [
            wiki("p:wiki-a", [thread_item("s1")]),
            wiki("p:wiki-b", [thread_item("s1", project="Spirrow-Magickit")]),
            wiki("p:wiki-c", [thread_item("s1", thread_id="T-a2")]),
        ]
        assert ids(find(docs)) == [("p:wiki-a", "s1")]
        assert ids(find(docs, project="Spirrow-Magickit")) == [("p:wiki-b", "s1")]
        assert ids(find(docs, project="nope")) == []

    def test_knowledge_match_is_on_the_id_string(self):
        docs = [
            wiki("p:wiki-a", [{"key": "s1", "kind": "knowledge", "id": "42"}]),
            wiki("p:wiki-b", [{"key": "s1", "kind": "knowledge", "id": "420"}]),
            # a thread whose thread_id happens to be "42" is not knowledge
            wiki("p:wiki-c", [thread_item("s1", thread_id="42")]),
        ]
        r = find(docs, kind="knowledge", knowledge_id="42")
        assert ids(r) == [("p:wiki-a", "s1")]
        assert r["matches"][0]["matched_by"] == []
        assert "last_msg_id" not in r["matches"][0]

    def test_one_page_two_items_of_one_thread_are_both_returned(self):
        d = wiki("p:wiki-a", [thread_item("s2"), thread_item("s1")])
        assert ids(find([d])) == [("p:wiki-a", "s1"), ("p:wiki-a", "s2")]

    def test_order_is_doc_id_then_key(self):
        docs = [
            wiki("p:wiki-b", [thread_item("s1")]),
            wiki("p:wiki-a", [thread_item("s3"), thread_item("s10")]),
        ]
        assert ids(find(docs)) == [
            ("p:wiki-a", "s10"),
            ("p:wiki-a", "s3"),
            ("p:wiki-b", "s1"),
        ]

    def test_dead_pages_are_left_out_unless_asked(self):
        docs = [
            wiki("p:wiki-live", [thread_item("s1")], status="draft"),
            wiki("p:wiki-old", [thread_item("s1"), "junk"], status="archived"),
            wiki("p:wiki-gone", ["junk"], status="superseded"),
        ]
        r = find(docs)
        assert ids(r) == [("p:wiki-live", "s1")]
        assert r["skipped"] == []

        r = find(docs, include_dead=True)
        assert ids(r) == [("p:wiki-live", "s1"), ("p:wiki-old", "s1")]
        assert r["matches"][1]["status"] == "archived"
        assert sorted(s["doc_id"] for s in r["skipped"]) == [
            "p:wiki-gone",
            "p:wiki-old",
        ]

    # --- msg_id (msg-370 Obj-10-1, msg-372 Obj-11-3 cases 1-7) ---

    def test_1_msg_id_tells_pages_of_one_thread_apart(self):
        docs = [
            wiki("p:wiki-x", [thread_item("s1")], body="A. (src: s1#msg-10)\n"),
            wiki("p:wiki-y", [thread_item("s1")], body="B. (src: s1#msg-20)\n"),
        ]
        assert ids(find(docs, msg_id="msg-20")) == [("p:wiki-y", "s1")]
        assert ids(find(docs, msg_id="msg-10")) == [("p:wiki-x", "s1")]
        assert find(docs, msg_id="msg-20")["matches"][0]["matched_by"] == [
            "citation"
        ]

    def test_2_citation_of_another_items_key_does_not_count(self):
        d = wiki(
            "p:wiki-a",
            [thread_item("s1", thread_id="T-A"), thread_item("s2", thread_id="T-B")],
            body="B. (src: s2#msg-20)\n",
        )
        assert ids(find([d], thread_id="T-A", msg_id="msg-20")) == []
        assert ids(find([d], thread_id="T-B", msg_id="msg-20")) == [
            ("p:wiki-a", "s2")
        ]

    @pytest.mark.parametrize(
        "decides",
        [
            [{"msg": "msg-20"}],
            [{"msg": "msg-15", "sha": "x", "context": ["msg-3", "msg-20"],
              "context_sha": "y"}],
        ],
        ids=["decides-msg", "decides-context"],
    )
    def test_3_decides_msg_and_context_do_not_match(self, decides):
        # narrowed (msg-569): decides is frontmatter, which the body's
        # reader does not get, so it is no route
        d = wiki("p:wiki-a", [thread_item("s1", decides=decides)])
        r = find([d], msg_id="msg-20")
        assert ids(r) == []
        assert r["skipped"] == []

    def test_4_within_last_msg_id_alone_does_not_match(self):
        d = wiki(
            "p:wiki-a",
            [thread_item("s1", last_msg_id="msg-30", decides=[{"msg": "msg-5"}])],
            body="A. (src: s1#msg-10)\n",
        )
        assert ids(find([d], msg_id="msg-20")) == []
        # last_msg_id itself is a scan boundary, not a citation
        assert ids(find([d], msg_id="msg-30")) == []

    def test_5_without_msg_id_every_item_is_a_candidate(self):
        d = wiki("p:wiki-a", [thread_item("s1")], body="no citation here\n")
        r = find([d])
        assert ids(r) == [("p:wiki-a", "s1")]
        assert r["matches"][0]["matched_by"] == []
        k = wiki("p:wiki-k", [{"key": "s1", "kind": "knowledge", "id": "42"}])
        assert find([k], kind="knowledge", knowledge_id="42")["matches"][0][
            "matched_by"
        ] == []

    def test_6_repeated_key_disables_citation_only(self):
        d = wiki(
            "p:wiki-a",
            [
                thread_item("s1", thread_id="T-A"),
                thread_item("s1", thread_id="T-B", decides=[{"msg": "msg-20"}]),
            ],
            body="A. (src: s1#msg-20)\n",
        )
        assert ids(find([d], thread_id="T-A", msg_id="msg-20")) == []
        # the citation is disabled and decides is no route: nothing matches
        r = find([d], thread_id="T-B", msg_id="msg-20")
        assert ids(r) == []
        # recorded once per key, and the items stay indexed
        assert r["skipped"] == [
            {
                "doc_id": "p:wiki-a",
                "location": "sources",
                "key": "s1",
                "reason": "duplicate_key_citation_disabled",
            }
        ]
        assert ids(find([d], thread_id="T-A")) == [("p:wiki-a", "s1")]
        assert ids(find([d], thread_id="T-B")) == [("p:wiki-a", "s1")]

    def test_6_repeat_across_kinds_also_disables_citation(self):
        d = wiki(
            "p:wiki-a",
            [thread_item("s1"), {"key": "s1", "kind": "knowledge", "id": "42"}],
            body="A. (src: s1#msg-20)\n",
        )
        assert ids(find([d], msg_id="msg-20")) == []
        assert ids(find([d], kind="knowledge", knowledge_id="42")) == [
            ("p:wiki-a", "s1")
        ]

    def test_7_citation_and_decides_give_one_citation_result(self):
        d = wiki(
            "p:wiki-a",
            [thread_item("s1", decides=[{"msg": "msg-20"}])],
            body="A. (src: s1#msg-20)\nB. (src: s1#msg-20; s1#msg-21)\n",
        )
        r = find([d], msg_id="msg-20")
        assert ids(r) == [("p:wiki-a", "s1")]
        assert r["matches"][0]["matched_by"] == ["citation"]

    def test_citation_in_code_is_not_a_citation(self):
        d = wiki(
            "p:wiki-a",
            [thread_item("s1")],
            body="```\n(src: s1#msg-20)\n```\nand `(src: s1#msg-20)`\n",
        )
        assert ids(find([d], msg_id="msg-20")) == []

    @pytest.mark.parametrize(
        "query, needle",
        [
            ({"kind": "code"}, "kind"),
            ({"kind": None}, "kind"),
            ({"kind": "thread", "project": "P"}, "thread_id"),
            ({"kind": "thread", "thread_id": "T"}, "project"),
            ({"kind": "thread", "project": "", "thread_id": "T"}, "project"),
            ({"kind": "knowledge"}, "id"),
            ({"kind": "knowledge", "knowledge_id": ""}, "id"),
            ({"kind": "knowledge", "knowledge_id": 42}, "id"),
            ({"kind": "knowledge", "knowledge_id": "42", "msg_id": "msg-20"},
             "msg_id"),
            ({"kind": "thread", "project": "P", "thread_id": "T", "msg_id": ""},
             "msg_id"),
            ({"kind": "thread", "project": "P", "thread_id": "T", "msg_id": 20},
             "msg_id"),
            ({"kind": "thread", "project": "P", "thread_id": "T",
              "include_dead": "false"}, "include_dead"),
            # arguments of the other kind (gate round 1, objection 2)
            ({"kind": "thread", "project": "P", "thread_id": "T",
              "knowledge_id": "42"}, "id"),
            ({"kind": "thread", "project": "P", "thread_id": "T",
              "knowledge_id": ""}, "id"),
            ({"kind": "knowledge", "knowledge_id": "42", "project": "P"},
             "project"),
            ({"kind": "knowledge", "knowledge_id": "42", "thread_id": "T"},
             "thread_id"),
            ({"kind": "knowledge", "knowledge_id": "42", "msg_id": ""},
             "msg_id"),
        ],
    )
    def test_bad_query_is_refused(self, query, needle):
        with pytest.raises(ValueError, match=needle):
            find_by_source(build_source_index([]), **query)


# --- decides never shapes the answer (msg-569 condition 1, msg-571 Obj-5-2) ---

# The four states of an item's decides: absent, holding the queried msg,
# holding only other msgs, and malformed in the shapes invalid_decides
# reports (not a list; non-mapping elements; non-string msg / context).
_DECIDES_STATES = {
    "absent": None,
    "matching": [{"msg": "msg-20", "sha": "x", "context": ["msg-20"],
                  "context_sha": "y"}],
    "non-matching": [{"msg": "msg-15", "context": ["msg-3"]}],
    "malformed": [{"msg": 20, "context": "msg-20"}, "msg-20", None],
    "malformed-not-list": "msg-20",
}

_BODIES = {
    "cited": "A. (src: s1#msg-20)\n",
    "not-cited": "A. (src: s1#msg-10)\n",
}


class TestDecidesDoNotAffectLookup:
    """Only the body (what get_document returns) shapes find_by_source.

    For one page, with the body and every other frontmatter field held
    fixed, each decides state gives the same whole result -- matches,
    matched_by, skipped and their counts -- as the page without decides.
    """

    @staticmethod
    def _page(body_state, decides_state):
        extra = {}
        if _DECIDES_STATES[decides_state] is not None:
            extra["decides"] = _DECIDES_STATES[decides_state]
        return wiki(
            "p:wiki-a",
            [thread_item("s1", **extra), "junk"],
            body=_BODIES[body_state],
        )

    @pytest.mark.parametrize("body_state", sorted(_BODIES))
    @pytest.mark.parametrize("decides_state", sorted(_DECIDES_STATES))
    @pytest.mark.parametrize("msg_id", ["msg-20", None])
    @pytest.mark.parametrize("include_dead", [False, True])
    def test_whole_result_is_independent_of_decides(
        self, body_state, decides_state, msg_id, include_dead
    ):
        baseline = find(
            [self._page(body_state, "absent")],
            msg_id=msg_id,
            include_dead=include_dead,
        )
        r = find(
            [self._page(body_state, decides_state)],
            msg_id=msg_id,
            include_dead=include_dead,
        )
        assert r == baseline
        assert len(r["matches"]) == len(baseline["matches"])
        assert len(r["skipped"]) == len(baseline["skipped"])

    @pytest.mark.parametrize("decides_state", sorted(_DECIDES_STATES))
    def test_cited_page_matches_by_citation_only(self, decides_state):
        r = find([self._page("cited", decides_state)], msg_id="msg-20")
        assert ids(r) == [("p:wiki-a", "s1")]
        assert r["matches"][0]["matched_by"] == ["citation"]
        # the one skipped entry is the "junk" item, never decides
        assert r["skipped"] == [
            {"doc_id": "p:wiki-a", "location": "sources[1]", "reason": "not_mapping"}
        ]

    @pytest.mark.parametrize("decides_state", sorted(_DECIDES_STATES))
    def test_uncited_page_never_matches(self, decides_state):
        r = find([self._page("not-cited", decides_state)], msg_id="msg-20")
        assert r["matches"] == []
        assert r["skipped"] == [
            {"doc_id": "p:wiki-a", "location": "sources[1]", "reason": "not_mapping"}
        ]
