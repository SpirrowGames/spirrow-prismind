"""The R1 reverse lookup by source is withdrawn from doc_links.

Thread T-prismind-conditional-write-and-sources-index msg-795 (Einstein go:
round 15) removed the R1-only search functions together with the
find_wiki_by_source tool: under ruling A (spirrow-magickit msg-2878, item 4)
the body alone does not show which thread a key ``sK`` stands for. The
implementation is recoverable from git history at 137d1ea.

The functions P1 shares with that search stay; their behaviour is pinned by
the P1 lint tests.
"""

from spirrow_prismind.integrations import doc_links

# The public entry points of the withdrawn search only; private helpers are
# not listed. The stronger guard against republishing is the behavioural one
# in tests/test_server_dispatch.py::TestFindWikiBySourceWithdrawn.
R1_PUBLIC_NAMES = (
    "SOURCE_KINDS",
    "SourceRef",
    "SourceIndex",
    "source_refs",
    "build_source_index",
    "validate_source_query",
    "find_by_source",
)


def test_r1_public_entry_points_are_gone():
    assert [n for n in R1_PUBLIC_NAMES if hasattr(doc_links, n)] == []


def test_p1_shared_functions_remain():
    assert callable(doc_links.body_thread_citations)
    assert callable(doc_links.duplicate_source_keys)
