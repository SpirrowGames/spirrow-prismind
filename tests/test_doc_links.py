"""Tests for integrations.doc_links (T-llm-wiki-links-and-lint, P1).

Pure functions only; the tool and sync wiring are in test_catalog_tools.py.
"""

from datetime import date, datetime

import pytest
import yaml

from spirrow_prismind.integrations.doc_links import (
    ALL_CHECKS,
    DEAD_STATUSES,
    DOC_ID_RE,
    build_link_graph,
    document_links,
    document_supersedes,
    extract_body_links,
    lint_documents,
    normalize_checks,
    normalize_ref_field,
    parse_last_verified,
    split_ref_string,
)
from spirrow_prismind.integrations.document_store import StoredDoc

TODAY = date(2026, 12, 5)


def doc(doc_id, body="", **fm):
    fm.setdefault("last_verified", "2026-12-01")
    return StoredDoc(
        doc_id=doc_id,
        title=doc_id,
        body=body,
        url="",
        mime_type="text/markdown",
        path=f"{doc_id.replace(':', '/')}.md",
        frontmatter=fm,
    )


def lint(targets, all_docs=None, checks=None, stale=180, doc_type=None):
    return lint_documents(
        targets,
        targets if all_docs is None else all_docs,
        checks=list(ALL_CHECKS) if checks is None else checks,
        stale_after_days=stale,
        today=TODAY,
        doc_type=doc_type,
    )


def found(result, check):
    return [f for f in result["findings"] if f["check"] == check]


# ---------------------------------------------------------------------------
# T1: extraction
# ---------------------------------------------------------------------------


class TestBodyLinks:
    def test_three_notations_each_once(self):
        body = (
            "See [[a:one]], [[a:two|Label]] and [[a:three#sec]].\n"
            "Again [[a:one]] and [[a:two#x|y]].\n"
        )
        assert extract_body_links(body) == ["a:one", "a:two", "a:three"]

    def test_path_and_japanese_ids_are_links(self):
        assert extract_body_links(
            "[[spirrow-docs:Design/日本語-名]] [[Spirrow-VoxelWorld:spec]]"
        ) == ["spirrow-docs:Design/日本語-名", "Spirrow-VoxelWorld:spec"]


class TestBodyNonLinks:
    """T2: what must not be picked up."""

    def test_backtick_fence(self):
        assert extract_body_links("```\n[[a:b]]\n```\n[[a:c]]") == ["a:c"]

    def test_tilde_fence_with_info_string(self):
        assert extract_body_links("~~~~ md\n[[a:b]]\n~~~~\n[[a:c]]") == ["a:c"]

    def test_shorter_closer_does_not_close(self):
        body = "````\n```\n[[a:b]]\n````\n[[a:c]]"
        assert extract_body_links(body) == ["a:c"]

    def test_unclosed_fence_runs_to_end(self):
        assert extract_body_links("[[a:c]]\n```\n[[a:b]]\n") == ["a:c"]

    def test_triple_backtick_inline_span_is_not_a_fence(self):
        # Gate round 1: ```example``` is inline code; the link after it
        # must survive, and a link inside the span is still ignored.
        assert extract_body_links("```example```\nSee [[a:missing]].") == [
            "a:missing"
        ]
        assert extract_body_links("```[[a:b]]```\n[[a:c]]") == ["a:c"]

    def test_backtick_in_backtick_info_string_is_not_a_fence(self):
        assert extract_body_links("```py `x\n[[a:c]]") == ["a:c"]

    def test_tilde_fence_info_string_may_hold_backticks(self):
        assert extract_body_links("~~~ `md`\n[[a:b]]\n~~~\n[[a:c]]") == ["a:c"]

    def test_inline_code(self):
        assert extract_body_links("`[[a:b]]` and ``x [[a:d]] ` y`` [[a:c]]") == [
            "a:c"
        ]

    def test_shell_test_expression(self):
        assert extract_body_links('if [[ -n "$x" ]]; then') == []

    def test_nested_list_literal(self):
        assert extract_body_links("x = [[1, 2], [3]]") == []

    def test_colonless(self):
        assert extract_body_links("[[x]] [[foo bar]]") == []

    def test_comma_in_id_is_not_a_link(self):
        assert extract_body_links("[[a:b,c]]") == []

    def test_second_colon_is_not_a_link(self):
        assert extract_body_links("[[a:b:c]]") == []

    def test_doc_id_re_shape(self):
        assert DOC_ID_RE.match("platform:infra-registry")
        assert not DOC_ID_RE.match(":x")
        assert not DOC_ID_RE.match("-a:x")


class TestFrontmatterRefs:
    """T1 (nested list / string / bracketed) and T2 comma handling."""

    def test_nested_list_is_flattened(self):
        # YAML reads `related: [[a:b]]` as [["a:b"]].
        assert normalize_ref_field([["a:b"]]) == ["a:b"]

    def test_string(self):
        assert normalize_ref_field("a:b") == ["a:b"]

    def test_bracketed(self):
        assert normalize_ref_field("[[a:b]]") == ["a:b"]
        assert normalize_ref_field(["[[a:b#x]]"]) == ["a:b"]

    def test_comma_forms_agree(self):
        expected = ["a:b", "c:d"]
        assert normalize_ref_field("a:b, c:d") == expected
        assert normalize_ref_field(["a:b", "c:d"]) == expected
        assert normalize_ref_field("[[a:b]], [[c:d]]") == expected

    def test_comma_inside_label_is_not_a_separator(self):
        assert normalize_ref_field("[[a:b|A,B]]") == ["a:b"]
        assert normalize_ref_field(["[[a:b|A,B]]"]) == ["a:b"]
        assert normalize_ref_field([["a:b|A,B"]]) == ["a:b"]

    def test_label_comma_then_more_refs(self):
        assert normalize_ref_field("[[a:b|X,Y]], c:d") == ["a:b", "c:d"]

    def test_unclosed_bracket_is_one_element(self):
        assert split_ref_string("[[a:b, c:d") == ["[[a:b, c:d"]
        assert len(normalize_ref_field("[[a:b, c:d")) == 1

    def test_empty_and_non_strings(self):
        assert normalize_ref_field([]) == []
        assert normalize_ref_field(None) == []
        assert normalize_ref_field([1, None, {"x": 1}, "a:b"]) == ["a:b"]

    def test_frontmatter_not_filtered_by_id_regex(self):
        # Explicit declarations are kept, so a typo surfaces as broken_link.
        assert normalize_ref_field(["typo-no-colon"]) == ["typo-no-colon"]

    def test_related_and_related_docs_union_self_dropped(self):
        fm = {"related": ["a:x", "me:doc"], "related_docs": "a:y, a:x"}
        assert document_links("me:doc", fm, "[[a:z]] [[me:doc]] [[a:x]]") == [
            "a:x",
            "a:y",
            "a:z",
        ]

    def test_supersedes_is_not_a_link(self):
        fm = {"supersedes": ["a:old"]}
        assert document_links("me:doc", fm, "") == []
        assert document_supersedes("me:doc", fm) == ["a:old"]
        assert document_supersedes("me:doc", {"supersedes": []}) == []


class TestLastVerified:
    def test_date_string_datetime(self):
        assert parse_last_verified(date(2026, 9, 10)) == date(2026, 9, 10)
        assert parse_last_verified("2026-09-10") == date(2026, 9, 10)
        assert parse_last_verified(datetime(2026, 9, 10, 3)) == date(2026, 9, 10)

    def test_unreadable(self):
        assert parse_last_verified(None) is None
        assert parse_last_verified("someday") is None
        assert parse_last_verified(20260910) is None


# ---------------------------------------------------------------------------
# Graph
# ---------------------------------------------------------------------------


def test_graph_holds_all_four_and_missing_targets():
    docs = [
        doc("a:one", "[[a:two]] [[a:missing]]", supersedes=["a:old"]),
        doc("a:two", "[[a:one]]"),
    ]
    g = build_link_graph(docs)
    assert g.links["a:one"] == ["a:missing", "a:two"]
    assert g.backlinks["a:two"] == ["a:one"]
    assert g.backlinks["a:missing"] == ["a:one"]
    assert g.supersedes["a:one"] == ["a:old"]
    assert g.superseded_by["a:old"] == ["a:one"]
    assert g.for_doc("a:none") == {
        "links": [],
        "backlinks": [],
        "supersedes": [],
        "superseded_by": [],
    }


# ---------------------------------------------------------------------------
# T3 / T5 / T6 / T11: checks
# ---------------------------------------------------------------------------


class TestBrokenLink:
    def test_positive(self):
        r = lint([doc("a:x", "[[a:gone]]")], checks=["broken_link"])
        assert found(r, "broken_link") == [
            {"check": "broken_link", "doc_id": "a:x", "path": "a/x.md", "target": "a:gone"}
        ]

    def test_negative(self):
        docs = [doc("a:x", "[[a:y]]"), doc("a:y")]
        assert found(lint(docs, checks=["broken_link"]), "broken_link") == []

    def test_cross_repo_target_resolves(self):
        # T4 at the pure level: targets from one repo, graph from all.
        target = doc("a:x", "[[b:other]]")
        r = lint([target], [target, doc("b:other")], checks=["broken_link"])
        assert found(r, "broken_link") == []


class TestDeadLink:
    def test_positive_with_live_successor(self):
        docs = [
            doc("a:x", "[[a:old]]"),
            doc("a:old", status="superseded"),
            doc("a:new", supersedes=["a:old"]),
            doc("a:dead-new", supersedes=["a:old"], status="archived"),
        ]
        hits = found(lint(docs, checks=["dead_link"]), "dead_link")
        assert hits == [
            {
                "check": "dead_link",
                "doc_id": "a:x",
                "path": "a/x.md",
                "target": "a:old",
                "successor": ["a:new"],
            }
        ]

    def test_positive_without_successor(self):
        docs = [doc("a:x", "[[a:old]]"), doc("a:old", status="Archived")]
        hits = found(lint(docs, checks=["dead_link"]), "dead_link")
        assert hits[0]["successor"] == []

    def test_negative(self):
        docs = [doc("a:x", "[[a:y]]"), doc("a:y", status="draft")]
        assert found(lint(docs, checks=["dead_link"]), "dead_link") == []


class TestOrphan:
    def test_positive(self):
        r = lint([doc("a:x")], checks=["orphan"])
        assert [f["doc_id"] for f in found(r, "orphan")] == ["a:x"]

    def test_negative_linked_from_live(self):
        docs = [doc("a:x", "[[a:y]]"), doc("a:y", "[[a:x]]")]
        assert found(lint(docs, checks=["orphan"]), "orphan") == []

    def test_frontmatter_related_counts(self):
        docs = [doc("a:x", related=["a:y"]), doc("a:y", related=["a:x"])]
        assert found(lint(docs, checks=["orphan"]), "orphan") == []

    def test_link_from_dead_doc_does_not_count(self):
        # T6
        docs = [doc("a:x"), doc("a:d", "[[a:x]]", status="archived")]
        r = lint(docs, checks=["orphan"])
        assert [f["doc_id"] for f in found(r, "orphan")] == ["a:x"]

    def test_supersedes_does_not_count(self):
        docs = [doc("a:x"), doc("a:y", "[[a:x]]", supersedes=["a:x"])]
        # a:y links a:x (not orphan); a:y itself is orphan.
        r = lint(docs, checks=["orphan"])
        assert [f["doc_id"] for f in found(r, "orphan")] == ["a:y"]
        r = lint([doc("a:x"), doc("a:y", supersedes=["a:x"])], checks=["orphan"])
        assert [f["doc_id"] for f in found(r, "orphan")] == ["a:x", "a:y"]


class TestStale:
    def test_exactly_threshold_is_negative(self):
        # T5: 2026-06-08 is exactly 180 days before TODAY.
        r = lint([doc("a:x", last_verified="2026-06-08")], checks=["stale"])
        assert found(r, "stale") == []

    def test_one_day_over_is_positive(self):
        r = lint([doc("a:x", last_verified="2026-06-07")], checks=["stale"])
        assert found(r, "stale") == [
            {
                "check": "stale",
                "doc_id": "a:x",
                "path": "a/x.md",
                "last_verified": "2026-06-07",
                "age_days": 181,
            }
        ]

    def test_date_type(self):
        r = lint([doc("a:x", last_verified=date(2026, 6, 7))], checks=["stale"])
        assert len(found(r, "stale")) == 1

    def test_future_is_negative(self):
        r = lint([doc("a:x", last_verified="2027-01-01")], checks=["stale"])
        assert found(r, "stale") == []

    def test_zero_threshold(self):
        r = lint([doc("a:x", last_verified="2026-12-04")], checks=["stale"], stale=0)
        assert len(found(r, "stale")) == 1


class TestUnverified:
    def test_missing(self):
        d = doc("a:x")
        del d.frontmatter["last_verified"]
        r = lint([d], checks=["unverified"])
        assert found(r, "unverified") == [
            {"check": "unverified", "doc_id": "a:x", "path": "a/x.md"}
        ]

    def test_not_a_date(self):
        r = lint([doc("a:x", last_verified="TBD")], checks=["unverified"])
        assert found(r, "unverified")[0]["last_verified"] == "TBD"

    def test_negative(self):
        r = lint([doc("a:x", last_verified=date(2026, 1, 1))], checks=["unverified"])
        assert found(r, "unverified") == []

    # D8.3: conventions v1.4 lets a type: wiki draft omit last_verified.
    def test_draft_wiki_missing_is_negative(self):
        d = doc("a:x", type="wiki", status="draft")
        del d.frontmatter["last_verified"]
        assert found(lint([d], checks=["unverified"]), "unverified") == []

    def test_draft_wiki_not_a_date_is_positive(self):
        d = doc("a:x", type="wiki", status="draft", last_verified="TBD")
        assert found(lint([d], checks=["unverified"]), "unverified")[0][
            "last_verified"
        ] == "TBD"

    def test_active_wiki_missing_is_positive(self):
        d = doc("a:x", type="wiki", status="active")
        del d.frontmatter["last_verified"]
        assert len(found(lint([d], checks=["unverified"]), "unverified")) == 1

    def test_draft_non_wiki_missing_is_positive(self):
        d = doc("a:x", type="design", status="draft")
        del d.frontmatter["last_verified"]
        assert len(found(lint([d], checks=["unverified"]), "unverified")) == 1


class TestSupersededActive:
    def test_positive_declared_by_live(self):
        docs = [doc("a:old"), doc("a:new", supersedes=["a:old"])]
        hits = found(lint(docs, checks=["superseded_active"]), "superseded_active")
        assert hits == [
            {
                "check": "superseded_active",
                "doc_id": "a:old",
                "path": "a/old.md",
                "superseded_by": ["a:new"],
            }
        ]

    def test_positive_declared_by_dead(self):
        # Obj-1-1: the declaration stands even if the successor is archived.
        docs = [doc("a:old"), doc("a:new", supersedes=["a:old"], status="archived")]
        hits = found(lint(docs, checks=["superseded_active"]), "superseded_active")
        assert [h["superseded_by"] for h in hits] == [["a:new"]]

    def test_negative_when_target_already_dead(self):
        docs = [
            doc("a:old", status="superseded"),
            doc("a:new", supersedes=["a:old"]),
        ]
        assert found(lint(docs, checks=["superseded_active"]), "superseded_active") == []

    def test_negative_not_declared(self):
        assert found(lint([doc("a:x")], checks=["superseded_active"]), "superseded_active") == []


class TestInvalidLink:
    """D8.1: conventions v1.4 §3.3 syntax; the graph is unchanged (D8.2)."""

    def invalid(self, d):
        return [
            (f["location"], f["raw"])
            for f in found(lint([d], checks=["invalid_link"]), "invalid_link")
        ]

    @pytest.mark.parametrize(
        "raw",
        [
            "[[a:b|X]]",
            "[[a:b#x]]",
            "[[A:b]]",
            "[[a:b/c]]",
            "[[a:b:c]]",
            "[[a]]",
            '[[ -n "$x" ]]',
        ],
    )
    def test_body_positive(self, raw):
        assert self.invalid(doc("a:x", f"See {raw} here.")) == [("body", raw)]

    def test_unclosed_runs_to_end_of_line(self):
        d = doc("a:x", "See [[a:b and more  \nnext [[a:c]] line")
        assert self.invalid(d) == [("body", "[[a:b and more")]

    def test_body_negative(self):
        d = doc(
            "a:x",
            "[[a:b]] and [[a-1:c-2]]\n`[[a:b|X]]`\n```\n[[ -n \"$x\" ]]\n```\n",
        )
        assert self.invalid(d) == []

    def test_each_raw_once(self):
        assert self.invalid(doc("a:x", "[[a:b|X]] [[a:b|X]]")) == [("body", "[[a:b|X]]")]

    def test_frontmatter_scalar_string_is_one_finding(self):
        d = doc("a:x", related="a:b, a:c")
        assert self.invalid(d) == [("related", "a:b, a:c")]

    def test_frontmatter_bad_elements_each(self):
        d = doc("a:x", related=["a:b", "spirrow-docs", "A:B"], supersedes=["a:o|X"])
        assert self.invalid(d) == [
            ("related", "spirrow-docs"),
            ("related", "A:B"),
            ("supersedes", "a:o|X"),
        ]

    def test_frontmatter_bracketed_element(self):
        # YAML reads unquoted `related: [[a:b]]` as [["a:b"]]; the bad
        # element is the inner list ["a:b"], rendered as "[a:b]".
        d = doc("a:x", related=[["a:b"]], supersedes=["[[a:c]]"])
        assert self.invalid(d) == [("related", "[a:b]"), ("supersedes", "[[a:c]]")]

    def test_frontmatter_trailing_newline_is_invalid(self):
        # A YAML literal block element parses to "a:b\n"; a regex ending
        # in `$` with .match() would accept it.
        fm = yaml.safe_load("related:\n  - |\n    a:b\nsupersedes:\n  - |\n    a:c\n")
        assert fm["related"] == ["a:b\n"]
        d = doc("a:x", **fm)
        assert self.invalid(d) == [("related", "a:b\n"), ("supersedes", "a:c\n")]

    def test_body_trailing_newline_cannot_pass(self):
        # Body candidates never span a line, so a newline cannot reach the
        # strict check there: the unclosed `[[a:b` is the finding.
        assert self.invalid(doc("a:x", "[[a:b\n]]")) == [("body", "[[a:b")]

    def test_frontmatter_negative(self):
        d = doc("a:x", related=["a:b", "c-1:d-2"], supersedes=["a:old"])
        assert self.invalid(d) == []
        assert self.invalid(doc("a:x", related=None)) == []

    def test_related_docs_not_checked(self):
        assert self.invalid(doc("a:x", related_docs="A:B, x")) == []

    def test_edge_kept(self):
        docs = [doc("a:x", "[[a:b|X]]"), doc("a:b")]
        assert build_link_graph(docs).links["a:x"] == ["a:b"]
        r = lint(docs)
        assert found(r, "broken_link") == []
        assert [f["raw"] for f in found(r, "invalid_link")] == ["[[a:b|X]]"]

    def test_finding_shape(self):
        hits = found(lint([doc("a:x", "[[a:b#s]]")], checks=["invalid_link"]), "invalid_link")
        assert hits == [
            {
                "check": "invalid_link",
                "doc_id": "a:x",
                "path": "a/x.md",
                "location": "body",
                "raw": "[[a:b#s]]",
            }
        ]

    def test_last_in_all_checks(self):
        assert ALL_CHECKS[-1] == "invalid_link"


class TestLintShape:
    def test_dead_targets_are_skipped(self):
        r = lint([doc("a:x", "[[a:gone]]", status="archived")])
        assert r["checked_count"] == 0
        assert r["findings"] == []

    def test_counts_list_every_run_check_zero_included(self):
        r = lint([doc("a:x", "[[a:y]]"), doc("a:y", "[[a:x]]")])
        assert r["counts"] == {c: 0 for c in ALL_CHECKS}
        r = lint([doc("a:x")], checks=["stale"])
        assert r["counts"] == {"stale": 0}

    def test_doc_type_filter_exact(self):
        docs = [doc("a:x", type="wiki"), doc("a:y", doc_type="wiki"), doc("a:z", type="Wiki")]
        r = lint(docs, checks=["orphan"], doc_type="wiki")
        assert r["checked_count"] == 2
        assert [f["doc_id"] for f in r["findings"]] == ["a:x", "a:y"]

    def test_findings_order(self):
        docs = [doc("a:b", "[[a:z]] [[a:m]]"), doc("a:a", "[[a:q]]")]
        r = lint(docs, checks=["broken_link", "orphan"])
        assert [(f["check"], f["doc_id"], f.get("target")) for f in r["findings"]] == [
            ("broken_link", "a:a", "a:q"),
            ("broken_link", "a:b", "a:m"),
            ("broken_link", "a:b", "a:z"),
            ("orphan", "a:a", None),
            ("orphan", "a:b", None),
        ]


class TestNormalizeChecks:
    def test_none_means_all(self):
        assert normalize_checks(None) == list(ALL_CHECKS)

    def test_dedup_and_order(self):
        assert normalize_checks(["stale", "broken_link", "stale"]) == [
            "broken_link",
            "stale",
        ]

    @pytest.mark.parametrize("bad", [[], ["nope"], ["stale", "nope"]])
    def test_rejects(self, bad):
        with pytest.raises(ValueError) as e:
            normalize_checks(bad)
        assert "broken_link" in str(e.value)


def test_dead_statuses_shared_with_catalog_tools():
    from spirrow_prismind.tools import catalog_tools

    assert catalog_tools.DEAD_STATUSES is DEAD_STATUSES
    assert DEAD_STATUSES == {"archived", "superseded"}
