"""Tests for FilesystemDocumentStore, against a real temporary filesystem."""

import errno
import faulthandler
import os
import stat
import sys
import time
from pathlib import Path

import pytest
import yaml

from spirrow_prismind.integrations.document_store import (
    DocumentNotFound,
    DocumentStoreError,
)
from spirrow_prismind.integrations.filesystem_document_store import (
    FilesystemDocumentStore,
    parse_frontmatter,
    render_frontmatter,
)

DESIGN_DOC = """---
id: platform:docs-infrastructure-design
title: Spirrow ドキュメント基盤 設計書
product: platform
type: design
status: draft
keywords: [prismind, DocumentStore]
---

# 設計書

本文。
"""

NO_FRONTMATTER_DOC = """# Plain

frontmatter がない文書。
"""


@pytest.fixture
def root(tmp_path):
    """A /srv/docs lookalike with one repo and two documents."""
    docs = tmp_path / "spirrow-docs" / "docs"
    (docs / "platform").mkdir(parents=True)
    (docs / "platform" / "docs-infrastructure-design.md").write_text(
        DESIGN_DOC, encoding="utf-8"
    )
    (docs / "platform" / "plain.md").write_text(
        NO_FRONTMATTER_DOC, encoding="utf-8"
    )
    (tmp_path / "repos.toml").write_text(
        '[repos]\nspirrow-docs = "spirrow-docs"\n', encoding="utf-8"
    )
    return tmp_path


@pytest.fixture
def store(root):
    return FilesystemDocumentStore(
        root=str(root), work_root=str(root / "_work"), user_name="test_user"
    )


@pytest.fixture
def read_only_store(root):
    return FilesystemDocumentStore(root=str(root), user_name="test_user")


def _end_run_on_deadlock(config, what):  # pragma: no cover - deadlock only
    """Print every thread's stack where CI shows it, then end the process.

    Used when threads are stuck on a lock that later tests also take, so
    the run cannot continue. pytest's capture is suspended first through
    its capture manager (as pytest-timeout does), so the message and the
    stacks go to the real stderr under ``--capture=fd`` and ``sys`` alike;
    ``os._exit`` would otherwise discard whatever pytest had captured. The
    exit is in ``finally``: if printing raises -- e.g. ``faulthandler``
    finding no file descriptor behind a captured ``sys.stderr`` -- the run
    still ends instead of hanging (PR #64 gate round 2, finding 1 and
    advisory 2).
    """
    try:
        capman = config.pluginmanager.getplugin("capturemanager")
        suspended = (
            capman.global_and_fixture_disabled()
            if capman is not None
            else contextlib.nullcontext()
        )
        with suspended:
            sys.stderr.write(f"\n{what}; ending the test run\n")
            sys.stderr.flush()
            faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
            sys.stderr.flush()
    finally:
        os._exit(3)


class TestFrontmatter:
    def test_parse_splits_mapping_and_body(self):
        fm, body = parse_frontmatter(DESIGN_DOC)
        assert fm["id"] == "platform:docs-infrastructure-design"
        assert fm["keywords"] == ["prismind", "DocumentStore"]
        assert body.startswith("\n# 設計書")

    def test_parse_without_frontmatter_returns_text_unchanged(self):
        fm, body = parse_frontmatter(NO_FRONTMATTER_DOC)
        assert fm == {}
        assert body == NO_FRONTMATTER_DOC

    def test_malformed_frontmatter_is_ignored_not_fatal(self):
        text = "---\nid: [unclosed\n---\nbody\n"
        fm, body = parse_frontmatter(text)
        assert fm == {}
        assert body == text

    def test_non_mapping_frontmatter_is_ignored(self):
        text = "---\n- just\n- a list\n---\nbody\n"
        fm, _ = parse_frontmatter(text)
        assert fm == {}

    def test_round_trip(self):
        fm, body = parse_frontmatter(DESIGN_DOC)
        again_fm, again_body = parse_frontmatter(render_frontmatter(fm, body))
        assert again_fm == fm
        assert again_body == body

    def test_render_preserves_unicode(self):
        out = render_frontmatter({"title": "設計書"}, "body")
        assert "設計書" in out
        assert "\\u" not in out


FP_A = "sha256:" + "a" * 64
FP_B = "sha256:" + "0123456789abcdef" * 4


def _wiki_fm():
    return {
        "id": "platform:wiki-page",
        "type": "wiki",
        "sources": [
            {
                "key": "s1",
                "kind": "thread",
                "decides": [
                    {"msg": "msg-1", "sha": FP_A},
                    {"context": "msg-2", "context_sha": FP_B},
                ],
            }
        ],
    }


def _lines(text):
    """Stripped YAML lines, so ``sha:`` cannot match inside ``context_sha:``."""
    return {line.strip().lstrip("- ") for line in text.splitlines()}


class TestFingerprintQuoting:
    """D11: §6.5 fingerprints are written double-quoted."""

    def test_sha_and_context_sha_are_double_quoted(self):
        out = render_frontmatter(_wiki_fm(), "body\n")
        lines = _lines(out)
        assert f'sha: "{FP_A}"' in lines
        assert f'context_sha: "{FP_B}"' in lines

    @pytest.mark.parametrize(
        "value",
        [
            "sha256:" + "a" * 63,  # one hex short
            "sha256:" + "a" * 65,  # one hex long
            "sha256:" + "A" * 64,  # uppercase
            "sha1:" + "a" * 64,
            "platform:docs-infrastructure-design",
        ],
    )
    def test_non_fingerprint_strings_render_as_before(self, value):
        fm = {"sha": value, "title": "plain"}
        out = render_frontmatter(fm, "")
        before = yaml.safe_dump(
            fm, allow_unicode=True, sort_keys=False, default_flow_style=False
        )
        assert out == f"---\n{before}---\n"

    def test_other_keys_and_unicode_unchanged(self):
        fm = {"id": "platform:x", "title": "設計書", "keywords": ["a", "b"]}
        before = yaml.safe_dump(
            fm, allow_unicode=True, sort_keys=False, default_flow_style=False
        )
        assert render_frontmatter(fm, "b") == f"---\n{before}---\nb"

    def test_round_trip(self):
        fm = _wiki_fm()
        again_fm, again_body = parse_frontmatter(render_frontmatter(fm, "x\n"))
        assert again_fm == fm
        assert again_body == "x\n"

    def test_fingerprint_as_mapping_key_is_quoted_and_round_trips(self):
        fm = {"fingerprint_index": {FP_A: 1}}
        out = render_frontmatter(fm, "")
        assert f'"{FP_A}": 1' in out
        assert parse_frontmatter(out)[0] == fm

    def test_fingerprint_outside_sources_is_quoted(self):
        out = render_frontmatter({"type": "design", "note": FP_A}, "")
        assert f'note: "{FP_A}"' in out

    def test_plain_safe_dump_is_not_affected(self):
        render_frontmatter(_wiki_fm(), "")
        out = yaml.safe_dump({"x": FP_A})
        assert out == f"x: {FP_A}\n"
        assert '"' not in out

    def test_written_file_carries_quoted_fingerprint(self, store, root):
        # sources is a Prismind-only field: create refuses it, and only
        # update_wiki_page sets it (T-prismind-idempotent-atomic-update,
        # msg-871 R7).
        fm = _wiki_fm()
        sources = fm.pop("sources")
        # update_wiki_page validates items as the sources index does
        sources[0].update(project="spirrow-prismind", thread_id="T-x")
        created = store.create(
            project_id="spirrow-docs",
            folder_path="wiki",
            name="Wiki Page",
            content="# page\n",
            frontmatter=fm,
        )
        result = store.apply_wiki_update(
            created.doc_id,
            expected_revision=created.revision,
            idempotency_key="k1",
            sources_upsert=sources,
        )
        assert result.status == "applied"
        text = (
            root / "_work/spirrow-docs/docs/wiki/Wiki-Page.md"
        ).read_text(encoding="utf-8")
        lines = _lines(text)
        assert f'sha: "{FP_A}"' in lines
        assert f'context_sha: "{FP_B}"' in lines
        fm, _ = parse_frontmatter(text)
        # Prismind adds ``ingested`` to each added item (PR-A3, msg-1034)
        assert [
            {k: v for k, v in item.items() if k != "ingested"}
            for item in fm["sources"]
        ] == sources
        assert all("ingested" in item for item in fm["sources"])


class TestRead:
    def test_read_by_frontmatter_id(self, store):
        doc = store.read("platform:docs-infrastructure-design")

        assert doc.title == "Spirrow ドキュメント基盤 設計書"
        assert doc.mime_type == "text/markdown"
        assert doc.body.strip().startswith("# 設計書")
        assert doc.path == "spirrow-docs/docs/platform/docs-infrastructure-design.md"
        assert doc.frontmatter["product"] == "platform"

    def test_missing_id_gets_provisional_id(self, store):
        """No frontmatter 'id' -> '<product>:<relative slug>'."""
        doc = store.read("spirrow-docs:platform/plain")

        assert doc.title == "plain"
        assert doc.body.startswith("# Plain")

    def test_unknown_id_raises(self, store):
        with pytest.raises(DocumentNotFound):
            store.read("platform:nope")


class TestScan:
    def test_scan_returns_every_markdown_file(self, store):
        docs = store.scan("spirrow-docs")

        ids = {d.doc_id for d in docs}
        assert ids == {
            "platform:docs-infrastructure-design",
            "spirrow-docs:platform/plain",
        }

    def test_scan_carries_bodies_for_the_rag_index(self, store):
        """The catalog sync depends on scan() returning real bodies."""
        docs = {d.doc_id: d for d in store.scan("spirrow-docs")}

        assert "本文。" in docs["platform:docs-infrastructure-design"].body

    def test_scan_all_projects_when_none(self, store):
        assert len(store.scan(None)) == 2

    def test_unmapped_project_raises(self, store):
        with pytest.raises(DocumentStoreError):
            store.scan("unknown-project")


class TestWrites:
    """Writes land in the working tier, never in the canonical clone."""

    def test_create_writes_into_the_working_tier(self, store, root):
        doc = store.create(
            project_id="spirrow-docs",
            folder_path="conventions",
            name="Document Conventions",
            content="# 規約\n",
            frontmatter={"product": "platform", "type": "convention"},
        )

        working = (
            root / "_work/spirrow-docs/docs/conventions/Document-Conventions.md"
        )
        canonical = (
            root / "spirrow-docs/docs/conventions/Document-Conventions.md"
        )
        assert working.exists()
        assert not canonical.exists(), "the clone must stay clean"

        text = working.read_text(encoding="utf-8")
        assert text.startswith("---\n")
        assert "# 規約" in text
        assert doc.frontmatter["title"] == "Document Conventions"
        # Readable straight back, without the caller knowing which tier
        assert store.read(doc.doc_id).body.strip() == "# 規約"

    def test_create_refuses_to_clobber(self, store):
        store.create(
            project_id="spirrow-docs",
            folder_path="conventions",
            name="Dup",
            content="a",
        )
        with pytest.raises(DocumentStoreError):
            store.create(
                project_id="spirrow-docs",
                folder_path="conventions",
                name="Dup",
                content="b",
            )

    def test_editing_a_canonical_doc_copies_it_first(self, store, root):
        """Copy-on-write: the clone is untouched, the edit is in working."""
        canonical = (
            root / "spirrow-docs/docs/platform/docs-infrastructure-design.md"
        )
        before = canonical.read_text(encoding="utf-8")

        store.write("platform:docs-infrastructure-design", "# 差し替え\n")

        assert canonical.read_text(encoding="utf-8") == before
        working = (
            root
            / "_work/spirrow-docs/docs/platform/docs-infrastructure-design.md"
        )
        assert working.exists()

        doc = store.read("platform:docs-infrastructure-design")
        assert doc.body.strip() == "# 差し替え"
        assert doc.frontmatter["id"] == "platform:docs-infrastructure-design"
        assert doc.frontmatter["status"] == "draft"

    def test_write_append_concatenates(self, store):
        before = store.read("platform:docs-infrastructure-design").body
        store.write(
            "platform:docs-infrastructure-design", "追記\n", append=True
        )

        after = store.read("platform:docs-infrastructure-design").body
        assert after == before + "追記\n"

    def test_second_edit_stays_in_the_working_copy(self, store):
        store.write("platform:docs-infrastructure-design", "one\n")
        store.write("platform:docs-infrastructure-design", "two\n")

        assert store.read(
            "platform:docs-infrastructure-design"
        ).body.strip() == "two"

    def test_delete_archives_the_working_copy(self, store, root):
        store.write("platform:docs-infrastructure-design", "draft\n")

        store.delete("platform:docs-infrastructure-design")

        assert store.read(
            "platform:docs-infrastructure-design"
        ).frontmatter["status"] == "archived"
        assert (
            root / "spirrow-docs/docs/platform/docs-infrastructure-design.md"
        ).exists(), "canonical untouched"

    def test_delete_permanent_unlinks_the_working_copy_only(self, store, root):
        store.write("platform:docs-infrastructure-design", "draft\n")

        store.delete("platform:docs-infrastructure-design", permanent=True)

        assert not (
            root
            / "_work/spirrow-docs/docs/platform/docs-infrastructure-design.md"
        ).exists()
        # canonical is still there, so the id still resolves
        assert store.read("platform:docs-infrastructure-design") is not None

    def test_delete_refuses_on_a_canonical_only_document(self, store):
        with pytest.raises(DocumentStoreError, match="pull request"):
            store.delete("platform:docs-infrastructure-design")

    def test_move_refuses_on_a_canonical_only_document(self, store):
        with pytest.raises(DocumentStoreError, match="pull request"):
            store.move(
                "platform:docs-infrastructure-design",
                project_id="spirrow-docs",
                folder_path="archive",
            )

    def test_move_relocates_a_working_document(self, store, root):
        doc = store.create(
            project_id="spirrow-docs",
            folder_path="notes",
            name="Draft Note",
            content="body",
        )

        returned = store.move(
            doc.doc_id, project_id="spirrow-docs", folder_path="archive"
        )

        assert returned == doc.doc_id
        assert (root / "_work/spirrow-docs/docs/archive/Draft-Note.md").exists()
        assert not (
            root / "_work/spirrow-docs/docs/notes/Draft-Note.md"
        ).exists()

    def test_ensure_folder_reports_creation(self, store):
        assert store.ensure_folder(
            project_id="spirrow-docs", folder_path="brand-new"
        ) is True
        assert store.ensure_folder(
            project_id="spirrow-docs", folder_path="brand-new"
        ) is False


class TestTwoTierReads:
    """The caller never learns which tier answered."""

    def test_a_working_document_is_readable_and_scannable(self, store):
        doc = store.create(
            project_id="spirrow-docs",
            folder_path="notes",
            name="Working Note",
            content="draft body",
        )

        assert store.read(doc.doc_id).body.strip() == "draft body"
        assert doc.doc_id in {d.doc_id for d in store.scan("spirrow-docs")}

    def test_working_shadows_canonical_for_the_same_id(self, store):
        store.write("platform:docs-infrastructure-design", "newer\n")

        assert store.read(
            "platform:docs-infrastructure-design"
        ).body.strip() == "newer"
        ids = [d.doc_id for d in store.scan("spirrow-docs")]
        assert ids.count("platform:docs-infrastructure-design") == 1

    def test_scan_covers_both_tiers_without_duplicates(self, store):
        before = {d.doc_id for d in store.scan("spirrow-docs")}
        new = store.create(
            project_id="spirrow-docs",
            folder_path="notes",
            name="Extra",
            content="x",
        )

        after = {d.doc_id for d in store.scan("spirrow-docs")}
        assert after == before | {new.doc_id}


class TestReconcile:
    """Sync-time reconciliation (design 6.4.1)."""

    def _mirror_canonical_into_working(self, root):
        canonical = (
            root / "spirrow-docs/docs/platform/docs-infrastructure-design.md"
        )
        working = (
            root
            / "_work/spirrow-docs/docs/platform/docs-infrastructure-design.md"
        )
        working.parent.mkdir(parents=True, exist_ok=True)
        working.write_text(
            canonical.read_text(encoding="utf-8"), encoding="utf-8"
        )
        return working

    def test_a_promoted_document_is_removed_from_working(self, store, root):
        """Identical bodies mean the pull request landed."""
        working = self._mirror_canonical_into_working(root)

        entries = store.reconcile("spirrow-docs")

        promoted = [e for e in entries if e.state == "promoted"]
        assert [e.doc_id for e in promoted] == [
            "platform:docs-infrastructure-design"
        ]
        assert not working.exists()
        # still readable, from canonical now
        assert store.read("platform:docs-infrastructure-design") is not None

    def test_a_diverged_document_is_kept_and_reported(self, store, root):
        """An edit made after the pull request must not be deleted."""
        store.write("platform:docs-infrastructure-design", "edited after PR\n")
        working = (
            root
            / "_work/spirrow-docs/docs/platform/docs-infrastructure-design.md"
        )

        entries = store.reconcile("spirrow-docs")

        diverged = [e for e in entries if e.state == "diverged"]
        assert [e.doc_id for e in diverged] == [
            "platform:docs-infrastructure-design"
        ]
        assert working.exists(), "the edit must survive"
        assert store.read(
            "platform:docs-infrastructure-design"
        ).body.strip() == "edited after PR"

    def test_a_draft_not_yet_in_canonical_is_left_alone(self, store):
        doc = store.create(
            project_id="spirrow-docs",
            folder_path="notes",
            name="Still Drafting",
            content="wip",
        )

        entries = store.reconcile("spirrow-docs")

        drafts = [e for e in entries if e.state == "draft"]
        assert [e.doc_id for e in drafts] == [doc.doc_id]
        assert drafts[0].stale is False
        assert store.read(doc.doc_id) is not None

    def test_an_old_draft_is_flagged_stale(self, store, root):
        """The check ADR-2026-06-04-18 and -08-25-20 both needed."""
        doc = store.create(
            project_id="spirrow-docs",
            folder_path="notes",
            name="Stranded",
            content="wip",
        )
        path = root / "_work/spirrow-docs/docs/notes/Stranded.md"
        old = time.time() - 90 * 86400
        os.utime(path, (old, old))

        entries = store.reconcile("spirrow-docs")

        stranded = next(e for e in entries if e.doc_id == doc.doc_id)
        assert stranded.state == "draft"
        assert stranded.stale is True
        assert stranded.age_days > 89

    def test_remove_promoted_false_reports_without_deleting(self, store, root):
        working = self._mirror_canonical_into_working(root)

        entries = store.reconcile("spirrow-docs", remove_promoted=False)

        assert [e.state for e in entries] == ["promoted"]
        assert working.exists()

    def test_reconcile_is_quiet_when_nothing_is_in_working(self, store):
        assert store.reconcile("spirrow-docs") == []


class TestRepoResolution:
    def test_project_root_folder_id_selects_the_repo(self, root):
        """Design §6.2: root_folder_id carries a repo id in fs mode."""

        class StubProjectTools:
            def get_project_config(self, project=None, user=None):
                class Cfg:
                    project_id = project
                    root_folder_id = "spirrow-docs"

                return Cfg()

        store = FilesystemDocumentStore(
            root=str(root),
            project_tools=StubProjectTools(),
        )

        assert len(store.scan("spirrow-voxelworld")) == 2

    def test_missing_repos_toml_falls_back_to_directory_names(self, root):
        (root / "repos.toml").unlink()

        store = FilesystemDocumentStore(root=str(root), work_root=str(root / "_work"))

        assert "spirrow-docs" in store.repos
        assert len(store.scan("spirrow-docs")) == 2


def _case_sensitive(path) -> bool:
    """Whether `path`'s filesystem distinguishes `A` from `a`."""
    probe = path / "CaseProbe"
    probe.mkdir()
    try:
        return not (path / "caseprobe").exists()
    finally:
        probe.rmdir()


class TestDocsDirsOverride:
    """`[docs_dirs]` — a repository can keep documents in more than one place.

    Spirrow-VoxelWorld is why this exists: its specs live in `Docs/` while
    `docs/` holds only branching.md (which carries the ephemeral-develop
    sentinel). Both are live, and /srv/docs is case-sensitive, so a single
    lowercase guess finds one file out of fourteen.

    The mechanism under test is "several directories", not letter case, so
    these use distinct names. The real `Docs/` + `docs/` pairing is pinned
    separately below, where the filesystem allows it.
    """

    @pytest.fixture
    def multi_root(self, tmp_path):
        repo = tmp_path / "Spirrow-VoxelWorld"
        (repo / "Specs" / "percell-lod").mkdir(parents=True)
        (repo / "docs").mkdir(parents=True)
        (repo / "Specs" / "LOD_IMPLEMENTATION_SPEC.md").write_text(
            "---\nid: voxelworld:lod-implementation-spec\ntitle: LOD 実装仕様\n---\n\n本文\n",
            encoding="utf-8",
        )
        (repo / "Specs" / "percell-lod" / "spec.md").write_text(
            "# per-cell LOD\n", encoding="utf-8"
        )
        (repo / "docs" / "branching.md").write_text(
            "# branching\n\nEPHEMERAL-DEVELOP-PROCEDURE-V1\n", encoding="utf-8"
        )
        (tmp_path / "repos.toml").write_text(
            '[repos]\n'
            'spirrow-voxelworld = "Spirrow-VoxelWorld"\n'
            '\n'
            '[docs_dirs]\n'
            'spirrow-voxelworld = ["Specs", "docs"]\n',
            encoding="utf-8",
        )
        return tmp_path

    def test_scan_finds_every_configured_directory(self, multi_root):
        store = FilesystemDocumentStore(root=str(multi_root), work_root=str(multi_root / "_work"))

        ids = {d.doc_id for d in store.scan("spirrow-voxelworld")}

        assert ids == {
            "voxelworld:lod-implementation-spec",       # frontmatter id
            "spirrow-voxelworld:branching",             # provisional, from docs/
            "spirrow-voxelworld:percell-lod/spec",      # nested under Specs/
        }

    def test_without_the_override_only_docs_is_seen(self, multi_root):
        """The pre-fix behaviour, pinned: one file out of three."""
        (multi_root / "repos.toml").write_text(
            '[repos]\nspirrow-voxelworld = "Spirrow-VoxelWorld"\n',
            encoding="utf-8",
        )
        store = FilesystemDocumentStore(root=str(multi_root), work_root=str(multi_root / "_work"))

        assert [d.doc_id for d in store.scan("spirrow-voxelworld")] == [
            "spirrow-voxelworld:branching"
        ]

    def test_reads_by_id_across_directories(self, multi_root):
        store = FilesystemDocumentStore(root=str(multi_root), work_root=str(multi_root / "_work"))

        assert store.read("voxelworld:lod-implementation-spec").title == "LOD 実装仕様"
        assert "EPHEMERAL" in store.read("spirrow-voxelworld:branching").body

    def test_first_entry_is_where_writes_go(self, multi_root):
        store = FilesystemDocumentStore(
            root=str(multi_root), work_root=str(multi_root / "_work")
        )

        store.create(
            project_id="spirrow-voxelworld",
            folder_path="",
            name="New Spec",
            content="body",
        )

        # The working tier mirrors the canonical layout, so promotion is a
        # straight copy back into the right docs_dir. It is named by the
        # repo id, not the clone directory -- "spirrow-voxelworld", not
        # "Spirrow-VoxelWorld". On a case-folding filesystem the two are
        # the same path, so assert the exact name.
        work_repo = multi_root / "_work" / "spirrow-voxelworld"
        assert [p.name for p in (multi_root / "_work").iterdir()] == [
            "spirrow-voxelworld"
        ]
        assert (work_repo / "Specs/New-Spec.md").exists()
        assert not (work_repo / "docs/New-Spec.md").exists()
        assert not (multi_root / "Spirrow-VoxelWorld/Specs/New-Spec.md").exists()

    def test_a_bare_string_is_accepted(self, multi_root):
        (multi_root / "repos.toml").write_text(
            '[repos]\nspirrow-voxelworld = "Spirrow-VoxelWorld"\n'
            '\n[docs_dirs]\nspirrow-voxelworld = "Specs"\n',
            encoding="utf-8",
        )
        store = FilesystemDocumentStore(root=str(multi_root), work_root=str(multi_root / "_work"))

        assert store.docs_dirs("spirrow-voxelworld") == ["Specs"]
        assert len(store.scan("spirrow-voxelworld")) == 2

    def test_default_is_lowercase_docs(self, root):
        assert FilesystemDocumentStore(root=str(root), work_root=str(root / "_work")).docs_dirs("spirrow-docs") == [
            "docs"
        ]

    def test_docs_and_Docs_side_by_side(self, tmp_path):
        """The actual VoxelWorld shape, where the filesystem allows it.

        Skipped on Windows/macOS default volumes, which fold case and cannot
        hold both directories. /srv/docs is ext4, where this is the real
        layout.
        """
        if not _case_sensitive(tmp_path):
            pytest.skip("filesystem folds case; cannot create Docs/ and docs/")

        repo = tmp_path / "Spirrow-VoxelWorld"
        (repo / "Docs").mkdir(parents=True)
        (repo / "docs").mkdir(parents=True)
        (repo / "Docs" / "spec.md").write_text(
            "---\nid: voxelworld:spec\n---\n\nspec\n", encoding="utf-8"
        )
        (repo / "docs" / "branching.md").write_text("# branching\n", encoding="utf-8")
        (tmp_path / "repos.toml").write_text(
            '[repos]\nspirrow-voxelworld = "Spirrow-VoxelWorld"\n'
            '\n[docs_dirs]\nspirrow-voxelworld = ["Docs", "docs"]\n',
            encoding="utf-8",
        )

        store = FilesystemDocumentStore(root=str(tmp_path), work_root=str(tmp_path / "_work"))

        assert {d.doc_id for d in store.scan("spirrow-voxelworld")} == {
            "voxelworld:spec",
            "spirrow-voxelworld:branching",
        }


class TestReposConfigReload:
    """A repository added to repos.toml is picked up without a restart."""

    def test_new_repo_appears_without_restart(self, root):
        store = FilesystemDocumentStore(root=str(root), work_root=str(root / "_work"))
        assert "extra-repo" not in store.repos

        extra = root / "extra-repo" / "docs"
        extra.mkdir(parents=True)
        (extra / "note.md").write_text(
            "---\nid: extra:note\ntitle: Note\n---\n\nbody\n", encoding="utf-8"
        )
        config = root / "repos.toml"
        config.write_text(
            config.read_text(encoding="utf-8") + 'extra-repo = "extra-repo"\n',
            encoding="utf-8",
        )
        # mtime resolution is coarse on some filesystems; make the edit visible
        stat = config.stat()
        os.utime(config, (stat.st_atime, stat.st_mtime + 10))

        assert "extra-repo" in store.repos
        assert [d.doc_id for d in store.scan("extra-repo")] == ["extra:note"]

    def test_unchanged_config_is_not_reloaded(self, root):
        store = FilesystemDocumentStore(root=str(root), work_root=str(root / "_work"))
        first = store.repos

        assert store.repos is first


class TestStaleIndexAfterExternalRemoval:
    """reconcile runs in another process; this one's cache goes stale.

    Found on sg-ai-server-01 while verifying the working tier. Every merged
    pull request hits it: reconcile removes the working copy, and this
    process keeps a cached path to a file that is gone. get_document then
    raised DocumentNotFound with the canonical file sitting right there,
    search_catalog went on listing the document, and nothing recovered it
    short of a restart.
    """

    def test_reads_fall_back_to_canonical_after_the_working_copy_vanishes(
        self, store, root
    ):
        doc_id = "platform:docs-infrastructure-design"
        store.write(doc_id, "edited\n")
        working = (
            root
            / "_work/spirrow-docs/docs/platform/docs-infrastructure-design.md"
        )
        assert store.read(doc_id).body.strip() == "edited"

        # What reconcile does, from a process that shares no cache with this
        # one -- so no invalidation reaches here.
        working.unlink()

        doc = store.read(doc_id)
        assert doc.body.strip().startswith("# 設計書")
        assert doc.path.startswith("spirrow-docs/")

    def test_a_document_removed_from_both_tiers_still_raises(self, store, root):
        doc_id = "platform:docs-infrastructure-design"
        assert store.read(doc_id) is not None

        (root / "spirrow-docs/docs/platform/docs-infrastructure-design.md").unlink()

        with pytest.raises(DocumentNotFound):
            store.read(doc_id)

    def test_write_after_an_external_removal_recovers(self, store, root):
        """The path the operator used to recover by hand."""
        doc_id = "platform:docs-infrastructure-design"
        store.write(doc_id, "first\n")
        (
            root
            / "_work/spirrow-docs/docs/platform/docs-infrastructure-design.md"
        ).unlink()

        store.write(doc_id, "second\n")

        assert store.read(doc_id).body.strip() == "second"


# ----------------------------------------------------------------------
# R3 conditional write (thread T-prismind-conditional-write-and-sources-
# index, msg-216 / msg-218 / msg-220 / msg-222 / msg-224)
# ----------------------------------------------------------------------

import contextlib
import itertools
import hashlib
import multiprocessing
import threading

from spirrow_prismind.integrations import filesystem_document_store as fsds
from spirrow_prismind.integrations.doc_lock import revision_of
from spirrow_prismind.integrations.document_store import (
    DocumentAlreadyExists,
    RevisionMismatch,
)

from . import conditional_write_workers as workers

DESIGN_ID = "platform:docs-infrastructure-design"


def _working_design(root):
    return root / "_work/spirrow-docs/docs/platform/docs-infrastructure-design.md"


def _canonical_design(root):
    return root / "spirrow-docs/docs/platform/docs-infrastructure-design.md"


def _tmp_files(directory):
    return sorted(p.name for p in directory.glob("*.tmp"))


def _working_copy(store, root, body="v0\n"):
    """Put the design doc in the working tier and return its revision."""
    return store.write(DESIGN_ID, body)


def _run_workers(target, args_for, n=4):
    """Run n spawn workers; always stop and join them (PR #62 gate round 1,
    advisory 11). Workers wait at a bounded barrier and abort it if they
    fail before reaching it, so one failure cannot strand the others."""
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(n, timeout=60)
    queue = ctx.Queue()
    procs = [
        ctx.Process(target=target, args=(*args_for(i), barrier, queue, i))
        for i in range(n)
    ]
    try:
        for p in procs:
            p.start()
        return [queue.get(timeout=120) for _ in procs]
    finally:
        for p in procs:
            p.join(timeout=10)
            if p.is_alive():
                p.terminate()
                p.join(timeout=10)


def _run_threads(n, target):
    barrier = threading.Barrier(n)
    results: list = [None] * n

    def run(i):
        barrier.wait()
        try:
            results[i] = ("ok", target(i))
        except Exception as e:  # collected and asserted on by the caller
            results[i] = (type(e).__name__, e)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return results


class TestRevision:
    """(a) revision covers frontmatter and body: sha256 of the raw bytes."""

    def test_read_revision_is_sha256_of_the_file(self, store, root):
        """Against hashlib directly, not revision_of (PR #62 gate round 1,
        finding 9): byte-distinct LF and CRLF files, same frontmatter."""
        path = _canonical_design(root)
        lf = path.read_bytes()
        crlf = lf.replace(b"\n", b"\r\n")
        revisions = []
        for raw in (lf, crlf):
            path.write_bytes(raw)
            store._index_cache = None
            doc = store.read(DESIGN_ID)
            assert doc.revision == "sha256:" + hashlib.sha256(raw).hexdigest()
            revisions.append((doc.revision, doc.frontmatter))
        assert revisions[0][0] != revisions[1][0]
        assert revisions[0][1] == revisions[1][1]

    def test_frontmatter_only_change_changes_revision(self, store, root):
        before = store.read(DESIGN_ID)
        fm = dict(before.frontmatter)
        fm["status"] = "review"
        after_rev = store.write(DESIGN_ID, None, frontmatter=fm)
        after = store.read(DESIGN_ID)
        assert after.body == before.body
        assert after.revision == after_rev != before.revision
        assert after.frontmatter["status"] == "review"

    def test_scan_carries_revisions(self, store):
        docs = {d.doc_id: d for d in store.scan()}
        assert docs[DESIGN_ID].revision == store.read(DESIGN_ID).revision


class TestConditionalCreate:
    """(c) concurrent creates of one name: exactly one succeeds."""

    def test_concurrent_creates_in_threads_one_wins(self, store, root):
        results = _run_threads(8, lambda i: store.create(
            project_id="spirrow-docs",
            folder_path="race",
            name="Same Name",
            content=f"writer {i}\n",
        ))
        kinds = [r[0] for r in results]
        assert kinds.count("ok") == 1, results
        assert kinds.count("DocumentAlreadyExists") == 7, results
        winner = kinds.index("ok")
        path = root / "_work/spirrow-docs/docs/race/Same-Name.md"
        assert f"writer {winner}" in path.read_text(encoding="utf-8")
        assert results[winner][1].revision == revision_of(path.read_bytes())
        assert _tmp_files(path.parent) == []

    def test_concurrent_creates_across_processes_one_wins(self, root):
        outcomes = _run_workers(
            workers.create_worker, lambda i: (str(root),)
        )
        kinds = [o[0] for o in outcomes]
        assert kinds.count("ok") == 1, outcomes
        assert kinds.count("exists") == 3, outcomes

    def test_create_refused_when_canonical_has_the_name(self, store, root):
        with pytest.raises(DocumentAlreadyExists):
            store.create(
                project_id="spirrow-docs",
                folder_path="platform",
                name="docs-infrastructure-design",
                content="shadow\n",
            )
        assert not _working_design(root).exists()

    def test_create_never_exposes_a_partial_file(self, store, root):
        """create vs read: the name is absent or the document is complete."""
        path = root / "_work/spirrow-docs/docs/race/Big.md"
        content = "x" * 200_000 + "\n"
        seen: list = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    seen.append(path.read_bytes())
                except (FileNotFoundError, PermissionError):
                    continue

        t = threading.Thread(target=reader)
        t.start()
        try:
            doc = store.create(
                project_id="spirrow-docs",
                folder_path="race",
                name="Big",
                content=content,
            )
            # let the reader observe the published file a few times
            deadline = time.time() + 2
            while len(seen) < 3 and time.time() < deadline:
                time.sleep(0.01)
        finally:
            stop.set()
            t.join()
        final = path.read_bytes()
        # At least one read of the published file, or the check is vacuous
        # (PR #60 gate round 1, advisory 12).
        assert seen
        assert all(b == final for b in seen)
        assert doc.revision == revision_of(final)

    def test_create_vs_update(self, store, root):
        """An update racing a create either misses the doc or edits the whole one."""
        doc_id = "spirrow-docs:race/Racy"

        def act(i):
            if i == 0:
                return store.create(
                    project_id="spirrow-docs",
                    folder_path="race",
                    name="Racy",
                    content="created\n",
                    frontmatter={"id": doc_id},
                )
            deadline = time.time() + 5
            while True:
                try:
                    return store.write(doc_id, "updated\n")
                except DocumentNotFound:
                    if time.time() > deadline:
                        raise
                    time.sleep(0.001)

        results = _run_threads(2, act)
        assert [r[0] for r in results] == ["ok", "ok"], results
        doc = store.read(doc_id)
        assert doc.body == "updated\n"
        assert doc.frontmatter["id"] == doc_id
        assert doc.frontmatter["title"] == "Racy"


class TestConditionalWrite:
    """(b) compare and write in one exclusive section; the msg-222 / msg-224
    guarantees."""

    def test_conditional_write_returns_published_revision(self, store, root):
        rev = store.read(DESIGN_ID).revision
        new_rev = store.write(DESIGN_ID, "next\n", expected_revision=rev)
        assert new_rev == revision_of(_working_design(root).read_bytes())
        assert store.read(DESIGN_ID).revision == new_rev

    def test_mismatch_leaves_bytes_untouched(self, store, root):
        rev = _working_copy(store, root)
        store.write(DESIGN_ID, "someone else\n")
        before = _working_design(root).read_bytes()
        with pytest.raises(RevisionMismatch) as info:
            store.write(DESIGN_ID, "mine\n", expected_revision=rev)
        assert info.value.current_revision == revision_of(before)
        assert _working_design(root).read_bytes() == before
        assert _tmp_files(_working_design(root).parent) == []

    def test_concurrent_conditional_updates_in_threads_one_wins(self, store, root):
        rev = _working_copy(store, root)
        results = _run_threads(8, lambda i: store.write(
            DESIGN_ID, f"writer {i}\n", expected_revision=rev
        ))
        kinds = [r[0] for r in results]
        assert kinds.count("ok") == 1, results
        assert kinds.count("RevisionMismatch") == 7, results
        winner = kinds.index("ok")
        assert store.read(DESIGN_ID).body == f"writer {winner}\n"

    def test_concurrent_conditional_updates_across_processes_one_wins(
        self, store, root
    ):
        rev = _working_copy(store, root)
        outcomes = _run_workers(
            workers.update_worker, lambda i: (str(root), DESIGN_ID, rev)
        )
        kinds = [o[0] for o in outcomes]
        assert kinds.count("ok") == 1, outcomes
        assert kinds.count("mismatch") == 3, outcomes
        winner = [o[1] for o in outcomes if o[0] == "ok"][0]
        assert store.read(DESIGN_ID).body == f"writer {winner}\n"

    def test_shared_lock_dir_excludes_writers_with_distinct_tmpdirs(
        self, store, root, tmp_path, monkeypatch
    ):
        """PR #60 gate round 1, finding 3: writers whose temp directories
        differ still exclude each other through SPIRROW_PRISMIND_LOCK_DIR."""
        from spirrow_prismind.integrations.doc_lock import LOCK_DIR_ENV

        monkeypatch.setenv(LOCK_DIR_ENV, str(tmp_path / "shared-locks"))
        rev = _working_copy(store, root)
        tmpdirs = []
        for i in range(4):
            d = tmp_path / f"tmp{i}"
            d.mkdir()
            tmpdirs.append(str(d))
        outcomes = _run_workers(
            workers.update_worker_own_tmpdir,
            lambda i: (str(root), DESIGN_ID, rev, tmpdirs[i]),
        )
        kinds = [o[0] for o in outcomes]
        assert kinds.count("ok") == 1, outcomes
        assert kinds.count("mismatch") == 3, outcomes
        # No worker fell back to its own temp directory for locks.
        for d in tmpdirs:
            assert not (Path(d) / "spirrow-prismind-locks").exists()
        assert any((tmp_path / "shared-locks").iterdir())

    def test_concurrent_edits_of_a_canonical_doc_one_wins(self, store, root):
        """Both read canonical; the loser sees the winner's working copy."""
        rev = store.read(DESIGN_ID).revision
        canonical_before = _canonical_design(root).read_bytes()
        results = _run_threads(4, lambda i: store.write(
            DESIGN_ID, f"writer {i}\n", expected_revision=rev
        ))
        kinds = [r[0] for r in results]
        assert kinds.count("ok") == 1, results
        assert kinds.count("RevisionMismatch") == 3, results
        assert _canonical_design(root).read_bytes() == canonical_before

    def test_same_bytes_rewrite_lets_the_next_writer_succeed(self, store, root):
        """msg-224: writing back the same bytes keeps the revision."""
        rev = _working_copy(store, root, "X\n")
        assert store.write(DESIGN_ID, "X\n", expected_revision=rev) == rev
        store.write(DESIGN_ID, "Z\n", expected_revision=rev)
        assert store.read(DESIGN_ID).body == "Z\n"

    def test_aba_is_not_a_conflict(self, store, root):
        """msg-224: Y then back to X makes H(X) match again."""
        rev_x = _working_copy(store, root, "X\n")
        store.write(DESIGN_ID, "Y\n", expected_revision=rev_x)
        with pytest.raises(RevisionMismatch):
            store.write(DESIGN_ID, "B\n", expected_revision=rev_x)
        store.write(DESIGN_ID, "X\n")  # C restores X
        store.write(DESIGN_ID, "B\n", expected_revision=rev_x)
        assert store.read(DESIGN_ID).body == "B\n"

    def test_read_builds_body_and_revision_from_one_snapshot(
        self, store, root, monkeypatch
    ):
        """A write landing between the read and the decode cannot mix versions."""
        _working_copy(store, root, "old\n")
        old_bytes = _working_design(root).read_bytes()
        store.read(DESIGN_ID)  # warm the index so the walk does not decode
        real_decode = fsds.decode_text
        fired = []

        def decode_with_interleaved_write(raw):
            if not fired:
                fired.append(True)
                _working_design(root).write_bytes(
                    old_bytes.replace(b"old", b"new")
                )
            return real_decode(raw)

        monkeypatch.setattr(fsds, "decode_text", decode_with_interleaved_write)
        doc = store.read(DESIGN_ID)
        assert fired
        assert doc.body == "old\n"
        assert doc.revision == revision_of(old_bytes)

    def test_external_save_before_replace_is_a_conflict(
        self, store, root, monkeypatch
    ):
        """Guarantee 3: the re-read just before os.replace sees an editor's save."""
        rev = _working_copy(store, root)
        path = _working_design(root)
        editor_bytes = path.read_bytes().replace(b"v0", b"editor")
        real_write_temp = fsds.write_temp

        def write_temp_then_editor_saves(directory, name, data, mode=None, **kw):
            tmp = real_write_temp(directory, name, data, mode, **kw)
            path.write_bytes(editor_bytes)
            return tmp

        monkeypatch.setattr(fsds, "write_temp", write_temp_then_editor_saves)
        with pytest.raises(RevisionMismatch) as info:
            store.write(DESIGN_ID, "producer\n", expected_revision=rev)
        assert info.value.current_revision == revision_of(editor_bytes)
        assert path.read_bytes() == editor_bytes
        assert _tmp_files(path.parent) == []

    def test_publish_failure_leaves_bytes_untouched(self, store, root, monkeypatch):
        rev = _working_copy(store, root)
        path = _working_design(root)
        before = path.read_bytes()

        def failing_replace(tmp, target):
            raise OSError("disk full")

        monkeypatch.setattr(fsds, "replace_file", failing_replace)
        with pytest.raises(OSError):
            store.write(DESIGN_ID, "never\n", expected_revision=rev)
        assert path.read_bytes() == before
        assert _tmp_files(path.parent) == []

    def test_stopped_writer_leaves_only_a_temp_that_is_swept(self, store, root):
        """A crash after the temp write leaves the doc whole; old temps go."""
        _working_copy(store, root)
        path = _working_design(root)
        # write_temp's own name shape: 16 lowercase hex digits. The sweep
        # removes only that shape (PR #56 gate round 1, finding 8).
        from spirrow_prismind.integrations.doc_lock import _name_digest

        digest = _name_digest(path.name)
        stale = path.parent / f".{digest}.{'d' * 16}.tmp"
        fresh = path.parent / f".{digest}.{'e' * 16}.tmp"
        stale.write_bytes(b"half")
        fresh.write_bytes(b"half")
        old = time.time() - 2 * fsds.STALE_TEMP_SECONDS
        os.utime(stale, (old, old))

        assert DESIGN_ID in {d.doc_id for d in store.scan()}
        assert store.read(DESIGN_ID).body == "v0\n"

        store.write(DESIGN_ID, "v1\n")
        assert not stale.exists()
        assert fresh.exists()

    def test_reads_during_writes_see_old_or_new_only(self, store, root):
        _working_copy(store, root, "v0\n")
        versions = {f"v{i}\n" for i in range(40)}
        bad: list = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    doc = store.read(DESIGN_ID)
                except Exception as e:  # any miss is a failure here
                    bad.append(repr(e))
                    continue
                if doc.body not in versions:
                    bad.append(doc.body)

        t = threading.Thread(target=reader)
        t.start()
        try:
            for i in range(1, 40):
                store.write(DESIGN_ID, f"v{i}\n")
        finally:
            stop.set()
            t.join()
        assert bad == []

    def test_write_after_move_does_not_recreate(self, store, root, monkeypatch):
        """A writer holding the pre-move path fails instead of recreating it."""
        _working_copy(store, root)
        old_path = _working_design(root)
        store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        new_path = root / "_work/spirrow-docs/docs/moved" / old_path.name
        assert new_path.exists() and not old_path.exists()

        monkeypatch.setattr(store, "_resolve_path", lambda doc_id: old_path)
        with pytest.raises(DocumentNotFound):
            store.write(DESIGN_ID, "lost?\n")
        assert not old_path.exists()

    def test_move_racing_conditional_write_never_duplicates(self, store, root):
        rev = _working_copy(store, root)

        def act(i):
            if i == 0:
                return store.move(
                    DESIGN_ID, project_id="spirrow-docs", folder_path="moved"
                )
            return store.write(DESIGN_ID, "edit\n", expected_revision=rev)

        results = _run_threads(2, act)
        # The move always succeeds. The write either ran before the move, or
        # resolved the moved path after it (both "ok"), or resolved the old
        # path -- or, mid-move, the canonical document -- and found the
        # working copy gone from there (DocumentNotFound). Never anything
        # else.
        assert results[0] == ("ok", DESIGN_ID), results
        assert results[1][0] in {"ok", "DocumentNotFound"}, results
        copies = [
            p for p in (root / "_work").rglob("docs-infrastructure-design.md")
        ]
        assert len(copies) == 1, copies
        assert copies[0].parent.name == "moved"
        body = store.read(DESIGN_ID).body
        if results[1][0] == "ok":
            assert body == "edit\n"
        else:
            assert body != "edit\n"

    @pytest.mark.parametrize("conditional", [True, False])
    def test_write_resolved_to_canonical_during_move_is_not_found(
        self, store, root, monkeypatch, conditional
    ):
        """PR #39 CI (3.12): the id resolved to canonical mid-move.

        Simulate the walk that missed the working copy: resolution returns
        the canonical path, but by the time the lock is held the move has
        finished. The write must neither duplicate the moved copy nor
        report a revision mismatch against the canonical bytes.
        """
        rev = _working_copy(store, root)
        store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        canonical = _canonical_design(root)
        monkeypatch.setattr(store, "_resolve_path", lambda doc_id: canonical)
        with pytest.raises(DocumentNotFound):
            if conditional:
                store.write(DESIGN_ID, "edit\n", expected_revision=rev)
            else:
                store.write(DESIGN_ID, "edit\n")
        monkeypatch.undo()
        copies = list((root / "_work").rglob("docs-infrastructure-design.md"))
        assert len(copies) == 1, copies
        assert copies[0].parent.name == "moved"
        assert store.read(DESIGN_ID).body == "v0\n"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
    def test_write_keeps_restricted_mode(self, store, root):
        rev = _working_copy(store, root)
        path = _working_design(root)
        os.chmod(path, 0o600)
        store.write(DESIGN_ID, "v1\n", expected_revision=rev)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        store.write(DESIGN_ID, "v2\n")
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
    def test_archive_keeps_restricted_mode(self, store, root):
        _working_copy(store, root)
        path = _working_design(root)
        os.chmod(path, 0o600)
        store.delete(DESIGN_ID)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert store.read(DESIGN_ID).frontmatter["status"] == "archived"

    def test_move_refuses_to_overwrite(self, store, root):
        _working_copy(store, root)
        dest = root / "_work/spirrow-docs/docs/moved/docs-infrastructure-design.md"
        dest.parent.mkdir(parents=True)
        dest.write_text("someone else's\n", encoding="utf-8")
        with pytest.raises(DocumentStoreError):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        assert dest.read_text(encoding="utf-8") == "someone else's\n"
        assert _working_design(root).exists()


class TestSecondMove:
    """A move of an already-moved working copy (``/moved`` -> ``/moved2``)
    against a write that resolved the id to the canonical document.

    Thread T-prismind-conditional-write-and-sources-index, msg-312 as
    revised by msg-314 / msg-316 / msg-318 (Obj-6-1 .. Obj-8-1). The second
    move locks neither the canonical twin's path nor anything the write
    locks, so only the id lock keeps the write's rescan from seeing the
    copy in neither place. ``conditional_same_bytes`` is Obj-6-1: a working
    copy with the canonical bytes has the canonical revision, so a
    conditional write is no safer than an unconditional one.
    """

    MODES = ["unconditional", "conditional_same_bytes"]

    @staticmethod
    def _fresh(root):
        return FilesystemDocumentStore(
            root=str(root), work_root=str(root / "_work"), user_name="test_user"
        )

    def _moved_once(self, root, same_bytes):
        """Put a working copy at ``/moved``; return its revision."""
        twin = _working_design(root)
        if same_bytes:
            twin.parent.mkdir(parents=True, exist_ok=True)
            twin.write_bytes(_canonical_design(root).read_bytes())
        else:
            self._fresh(root).write(DESIGN_ID, "v0\n")
        self._fresh(root).move(
            DESIGN_ID, project_id="spirrow-docs", folder_path="moved"
        )
        moved = root / "_work/spirrow-docs/docs/moved" / twin.name
        rev = revision_of(moved.read_bytes())
        if same_bytes:
            assert rev == revision_of(_canonical_design(root).read_bytes())
        return rev

    @staticmethod
    def _copies(root):
        return list((root / "_work").rglob("docs-infrastructure-design.md"))

    @pytest.mark.parametrize("mode", MODES)
    def test_rescan_excludes_the_second_move(
        self, root, monkeypatch, mode, request
    ):
        """Obj-6-3 / Obj-7-1 / Obj-8-1: M is observed blocked on the id lock
        while W rescans, and W's rescan ends before M's link starts.

        Only W's first resolution is forced (to canonical: the walk that
        missed the copy). The rescan and the move run for real. A missing
        id lock on either side fails here: on M's side M never reaches the
        probe (sync failure), on W's side the probe takes the lock
        (``m_not_blocked``).
        """
        from spirrow_prismind.integrations import doc_lock as dl

        conditional = mode != "unconditional"
        rev = self._moved_once(root, same_bytes=conditional)
        canonical = _canonical_design(root)
        canonical_before = canonical.read_bytes()
        store_w, store_m = self._fresh(root), self._fresh(root)

        walk_started = threading.Event()
        m_reached = threading.Event()
        m_blocked = threading.Event()
        m_not_blocked = threading.Event()
        sync_failures: list = []
        seq = itertools.count()
        seq_guard = threading.Lock()
        marks: dict = {}

        def mark(name):
            with seq_guard:
                marks.setdefault(name, next(seq))

        real_index = store_w._index

        def w_index(refresh=False):
            if not refresh:
                return real_index(refresh)
            walk_started.set()
            # Bounded: only detects that M never reached its probe.
            if not m_reached.wait(5):
                sync_failures.append("M never reached the id lock")
            result = real_index(refresh=True)
            mark("rescan_end")
            return result

        monkeypatch.setattr(store_w, "_index", w_index)
        monkeypatch.setattr(store_w, "_resolve_path", lambda doc_id: canonical)

        real_id_lock = fsds.id_lock

        @contextlib.contextmanager
        def probed_id_lock(doc_id):
            if threading.current_thread().name == "M":
                # _thread_lock is a ref-counted context manager since stage
                # 2a; whether W holds the id lock is read from its entry.
                with dl._THREAD_LOCKS_GUARD:
                    entry = dl._THREAD_LOCKS.get(dl._id_key(doc_id))
                    held = entry is not None and entry[0].locked()
                if held:
                    m_blocked.set()
                else:
                    m_not_blocked.set()
                m_reached.set()
            with real_id_lock(doc_id):
                yield

        monkeypatch.setattr(fsds, "id_lock", probed_id_lock)

        real_link = os.link

        def link(src, dst, *args, **kwargs):
            if threading.current_thread().name == "M":
                mark("link_start")
            return real_link(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "link", link)

        results: dict = {}

        def run_w():
            try:
                results["W"] = ("ok", store_w.write(
                    DESIGN_ID, "edit\n",
                    expected_revision=rev if conditional else None,
                ))
            except Exception as e:  # asserted on below
                results["W"] = (type(e).__name__, e)

        def run_m():
            if not walk_started.wait(5):
                results["M"] = ("sync", "W never started its rescan")
                return
            try:
                results["M"] = ("ok", store_m.move(
                    DESIGN_ID, project_id="spirrow-docs", folder_path="moved2"
                ))
            except Exception as e:  # asserted on below
                results["M"] = (type(e).__name__, e)

        # Daemon threads, and a deadlock ends the run: a thread stuck on a
        # lock can neither be killed nor release DESIGN_ID's id lock, which
        # later tests take too, so failing the assertion alone would leave
        # the run to hang -- in a later test or at interpreter shutdown --
        # until CI's own timeout (PR #64 gate round 1, advisory 1). See
        # _end_run_on_deadlock for how the stacks reach the log.
        threads = [
            threading.Thread(target=run_w, name="W", daemon=True),
            threading.Thread(target=run_m, name="M", daemon=True),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        if any(t.is_alive() for t in threads):  # pragma: no cover - deadlock
            _end_run_on_deadlock(
                request.config, "TestSecondMove: W/M deadlocked on the document locks"
            )
        monkeypatch.undo()

        assert sync_failures == []
        assert m_blocked.is_set() and not m_not_blocked.is_set()
        assert marks["rescan_end"] < marks["link_start"], marks
        assert results["W"][0] == "DocumentNotFound", results
        assert results["M"] == ("ok", DESIGN_ID), results
        copies = self._copies(root)
        assert len(copies) == 1, copies
        assert copies[0].parent.name == "moved2"
        assert canonical.read_bytes() == canonical_before

    @pytest.mark.parametrize("mode", MODES)
    def test_second_move_racing_write_in_threads_never_duplicates(
        self, root, mode
    ):
        conditional = mode != "unconditional"
        rev = self._moved_once(root, same_bytes=conditional)
        store = self._fresh(root)

        def act(i):
            if i == 0:
                return store.move(
                    DESIGN_ID, project_id="spirrow-docs", folder_path="moved2"
                )
            return store.write(
                DESIGN_ID, "edit\n",
                expected_revision=rev if conditional else None,
            )

        results = _run_threads(2, act)
        assert results[0] == ("ok", DESIGN_ID), results
        assert results[1][0] in {"ok", "DocumentNotFound"}, results
        copies = self._copies(root)
        assert len(copies) == 1, copies
        assert copies[0].parent.name == "moved2"
        body = self._fresh(root).read(DESIGN_ID).body
        assert (body == "edit\n") == (results[1][0] == "ok")

    @pytest.mark.parametrize("mode", MODES)
    def test_second_move_racing_write_across_processes_never_duplicates(
        self, root, mode
    ):
        conditional = mode != "unconditional"
        rev = self._moved_once(root, same_bytes=conditional)
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2)
        queue = ctx.Queue()
        procs = [
            ctx.Process(
                target=workers.move_worker,
                args=(str(root), DESIGN_ID, "moved2", barrier, queue),
            ),
            ctx.Process(
                target=workers.write_worker,
                args=(
                    str(root), DESIGN_ID, rev if conditional else None,
                    barrier, queue,
                ),
            ),
        ]
        try:
            for p in procs:
                p.start()
            outcomes = dict(queue.get(timeout=120) for _ in procs)
            for p in procs:
                p.join(timeout=60)
            assert [p.exitcode for p in procs] == [0, 0]
        finally:
            # A worker that died before the barrier strands its peer; do
            # not leave it running past the test.
            for p in procs:
                if p.pid is None:  # start() failed; keep its error
                    continue
                if p.is_alive():
                    p.terminate()
                p.join(timeout=10)
        assert outcomes["move"] == "ok", outcomes
        assert outcomes["write"] in {"ok", "notfound"}, outcomes
        copies = self._copies(root)
        assert len(copies) == 1, copies
        assert copies[0].parent.name == "moved2"
        body = self._fresh(root).read(DESIGN_ID).body
        assert (body == "edit\n") == (outcomes["write"] == "ok")


def _symlink_or_skip(link, target, directory=False):
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"cannot create a symlink here: {e}")


class TestLockKeySpellings:
    """Obj-6-2 (msg-314): one working tree opened under two spellings."""

    def test_two_stores_through_two_spellings_lock_the_same_path(
        self, tmp_path, root, monkeypatch
    ):
        from spirrow_prismind.integrations import doc_lock as dl

        alias = tmp_path.parent / (tmp_path.name + "-alias")
        _symlink_or_skip(alias, tmp_path, directory=True)
        try:
            real_store = FilesystemDocumentStore(
                root=str(root), work_root=str(root / "_work"),
                user_name="test_user",
            )
            alias_store = FilesystemDocumentStore(
                root=str(alias), work_root=str(alias / "_work"),
                user_name="test_user",
            )
            seen: list = []
            real_doc_lock = fsds.doc_lock

            def recording_doc_lock(*paths):
                seen.append(sorted(dl._path_key(p) for p in paths))
                return real_doc_lock(*paths)

            monkeypatch.setattr(fsds, "doc_lock", recording_doc_lock)
            real_store.write(DESIGN_ID, "real\n")
            alias_store.write(DESIGN_ID, "alias\n")
            assert len(seen) == 2
            assert seen[0] == seen[1]
            assert real_store.read(DESIGN_ID).body == "alias\n"
        finally:
            # Windows removes a directory symlink with rmdir, POSIX with unlink.
            (os.rmdir if sys.platform == "win32" else os.unlink)(alias)


class TestFrontmatterWrite:
    def test_frontmatter_is_replaced_wholesale(self, store):
        store.write(
            DESIGN_ID, None,
            frontmatter={"id": DESIGN_ID, "title": "T", "tags": [{"key": "k"}]},
        )
        doc = store.read(DESIGN_ID)
        assert doc.frontmatter == {
            "id": DESIGN_ID, "title": "T", "tags": [{"key": "k"}]
        }
        assert doc.body.strip().startswith("# 設計書")

    def test_frontmatter_without_id_keeps_the_id(self, store):
        store.write(DESIGN_ID, None, frontmatter={"title": "T"})
        assert store.read(DESIGN_ID).frontmatter["id"] == DESIGN_ID

    def test_null_id_is_refused(self, store, root):
        before = _canonical_design(root).read_bytes()
        with pytest.raises(DocumentStoreError):
            store.write(DESIGN_ID, None, frontmatter={"id": None, "title": "T"})
        assert not _working_design(root).exists()
        assert _canonical_design(root).read_bytes() == before

    def test_null_id_is_refused_on_a_working_copy(self, store, root):
        rev = _working_copy(store, root)
        path = _working_design(root)
        before = path.read_bytes()
        with pytest.raises(DocumentStoreError):
            store.write(
                DESIGN_ID, None, frontmatter={"id": None}, expected_revision=rev
            )
        assert path.read_bytes() == before
        assert store.read(DESIGN_ID).frontmatter["id"] == DESIGN_ID

    def test_matching_id_is_accepted(self, store):
        store.write(DESIGN_ID, None, frontmatter={"id": DESIGN_ID, "title": "T"})
        assert store.read(DESIGN_ID).frontmatter["id"] == DESIGN_ID

    def test_changing_the_id_is_refused(self, store, root):
        before = _canonical_design(root).read_bytes()
        with pytest.raises(DocumentStoreError):
            store.write(DESIGN_ID, None, frontmatter={"id": "other:id"})
        assert not _working_design(root).exists()
        assert _canonical_design(root).read_bytes() == before


    PROVISIONAL = "---\nproduct: platform\ntitle: Draft\n---\n\nbody\n"

    @pytest.fixture
    def provisional(self, root):
        path = root / "spirrow-docs/docs/platform/draft.md"
        path.write_text(self.PROVISIONAL, encoding="utf-8")
        return path

    @pytest.mark.parametrize(
        "frontmatter",
        [{"product": "other", "title": "T"}, {"title": "T"}],
        ids=["changed-product", "removed-product"],
    )
    def test_provisional_id_change_is_refused(
        self, store, root, provisional, frontmatter
    ):
        """PR #60 gate round 3, finding 5: a document without an explicit id
        keeps its provisional one through a frontmatter write."""
        doc_id = "platform:platform/draft"
        assert store.read(doc_id).frontmatter["title"] == "Draft"
        with pytest.raises(DocumentStoreError, match="change the id"):
            store.write(doc_id, None, frontmatter=frontmatter)
        assert not (root / "_work/spirrow-docs/docs/platform/draft.md").exists()
        assert provisional.read_text(encoding="utf-8") == self.PROVISIONAL

    def test_frontmatter_shaped_body_is_refused(self, store, root, provisional):
        """PR #62 gate round 1, finding 2: the rendered bytes are checked,
        so a body starting with a frontmatter block cannot change the id."""
        doc_id = "spirrow-docs:platform/plain"
        with pytest.raises(DocumentStoreError, match="change the id"):
            store.write(doc_id, "---\nid: other:document\n---\nreplacement\n")
        assert not (root / "_work/spirrow-docs/docs/platform/plain.md").exists()
        assert store.read(doc_id).body == NO_FRONTMATTER_DOC

    def test_provisional_id_kept_is_accepted(self, store, provisional):
        doc_id = "platform:platform/draft"
        store.write(doc_id, None, frontmatter={"product": "platform", "title": "T"})
        assert store.read(doc_id).frontmatter["title"] == "T"
        store.write(doc_id, None, frontmatter={"id": doc_id, "title": "U"})
        assert store.read(doc_id).frontmatter == {"id": doc_id, "title": "U"}


class TestMoveRollback:
    """move's hard-link path: a source that cannot be removed is rolled back.

    PR #56 gate round 1, finding 4: the link succeeded, the unlink of the
    source failed, and both paths held the document.
    """

    def _dest(self, root):
        return root / "_work/spirrow-docs/docs/moved/docs-infrastructure-design.md"

    def test_cross_device_move_is_refused(self, store, root, monkeypatch):
        """PR #63 gate round 1, findings 1 and 7 (cut): no copy across a
        mount boundary; the source stays and nothing lands beside the
        destination."""
        _working_copy(store, root)
        source = _working_design(root)
        before = source.read_bytes()
        real_link = os.link

        def link(src, dst, *args, **kwargs):
            if Path(src) == source:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_link(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "link", link)
        with pytest.raises(DocumentStoreError, match="across mounts"):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        assert source.read_bytes() == before
        assert list(self._dest(root).parent.iterdir()) == []

    def test_destination_taken_after_check_is_kept(
        self, store, root, monkeypatch
    ):
        """A name taken after move's own lstat() check is refused by the
        no-overwrite link, not replaced."""
        _working_copy(store, root)
        source = _working_design(root)
        dest = self._dest(root)
        dest.parent.mkdir(parents=True)
        real_lstat = Path.lstat
        calls = {"n": 0}

        def lstat(self_):
            if self_ == dest and calls["n"] == 0:
                calls["n"] += 1
                try:
                    return real_lstat(self_)
                finally:
                    dest.write_text("someone else's\n", encoding="utf-8")
            return real_lstat(self_)

        monkeypatch.setattr(Path, "lstat", lstat)
        with pytest.raises(DocumentStoreError, match="already exists"):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        monkeypatch.setattr(Path, "lstat", real_lstat)
        assert calls["n"] == 1
        assert dest.read_text(encoding="utf-8") == "someone else's\n"
        assert source.exists()

    def test_source_unlink_failure_removes_destination(
        self, store, root, monkeypatch
    ):
        _working_copy(store, root)
        source = _working_design(root)
        before = source.read_bytes()
        real_unlink = Path.unlink

        def unlink(self_, *args, **kwargs):
            if self_ == source:
                raise PermissionError("source directory denies removal")
            return real_unlink(self_, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
        with pytest.raises(PermissionError):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        monkeypatch.setattr(Path, "unlink", real_unlink)
        assert source.read_bytes() == before
        assert not self._dest(root).exists()
        store.read(DESIGN_ID)  # still resolves, to the old path only

    def test_failed_rollback_is_reported(self, store, root, monkeypatch):
        _working_copy(store, root)
        source = _working_design(root)
        dest = self._dest(root)
        real_unlink = Path.unlink

        def unlink(self_, *args, **kwargs):
            if self_ in (source, dest):
                raise PermissionError("denied")
            return real_unlink(self_, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
        with pytest.raises(DocumentStoreError) as excinfo:
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        monkeypatch.setattr(Path, "unlink", real_unlink)
        message = str(excinfo.value)
        assert str(source) in message and str(dest) in message
        assert isinstance(excinfo.value.__cause__, PermissionError)
        assert source.exists() and dest.exists()

    def test_replaced_destination_is_not_removed(self, store, root, monkeypatch):
        """PR #60 gate round 1, finding 6: an editor's file at the
        destination is not the move's to roll back."""
        _working_copy(store, root)
        source = _working_design(root)
        dest = self._dest(root)
        real_unlink = Path.unlink

        def unlink(self_, *args, **kwargs):
            if self_ == source:
                # The editor replaces the published destination first.
                tmp = dest.with_name("editor.tmp")
                tmp.write_text("editor's file\n", encoding="utf-8")
                os.replace(tmp, dest)
                raise PermissionError("source directory denies removal")
            return real_unlink(self_, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
        with pytest.raises(DocumentStoreError, match="left alone"):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        monkeypatch.setattr(Path, "unlink", real_unlink)
        assert dest.read_text(encoding="utf-8") == "editor's file\n"
        assert source.exists()

    def test_destination_replaced_right_after_link_is_not_removed(
        self, store, root, monkeypatch
    ):
        """Round 2 finding 4: an editor's file that lands as soon as the
        link returns is not mistaken for the move's own."""
        _working_copy(store, root)
        source = _working_design(root)
        dest = self._dest(root)
        real_link, real_unlink = os.link, Path.unlink

        def link_then_editor(src, dst, *args, **kwargs):
            real_link(src, dst, *args, **kwargs)
            tmp = Path(dst).with_name("editor.tmp")
            tmp.write_text("editor's file\n", encoding="utf-8")
            os.replace(tmp, dst)

        def unlink(self_, *args, **kwargs):
            if self_ == source:
                raise PermissionError("source directory denies removal")
            return real_unlink(self_, *args, **kwargs)

        monkeypatch.setattr(os, "link", link_then_editor)
        monkeypatch.setattr(Path, "unlink", unlink)
        with pytest.raises(DocumentStoreError, match="left alone"):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        monkeypatch.setattr(Path, "unlink", real_unlink)
        assert dest.read_text(encoding="utf-8") == "editor's file\n"
        assert source.exists()

    def test_destination_replaced_before_unlink_keeps_source(
        self, store, root, monkeypatch
    ):
        """PR #60 gate round 3, finding 4: with a source unlink that would
        succeed, an editor's file at the destination still stops the move
        before the last link to the document is removed."""
        _working_copy(store, root)
        source = _working_design(root)
        before = source.read_bytes()
        dest = self._dest(root)
        real_link = os.link

        def link_then_editor(src, dst, *args, **kwargs):
            real_link(src, dst, *args, **kwargs)
            tmp = Path(dst).with_name("editor.tmp")
            tmp.write_text("editor's file\n", encoding="utf-8")
            os.replace(tmp, dst)

        monkeypatch.setattr(os, "link", link_then_editor)
        with pytest.raises(DocumentStoreError, match="was replaced"):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        assert source.read_bytes() == before
        assert dest.read_text(encoding="utf-8") == "editor's file\n"

    def test_source_replaced_after_link_is_kept(self, store, root, monkeypatch):
        """PR #60 gate round 3, finding 3: an editor's file that replaces
        the source after the link is not deleted; the move is undone."""
        _working_copy(store, root)
        source = _working_design(root)
        dest = self._dest(root)
        real_link = os.link

        def link_then_editor(src, dst, *args, **kwargs):
            real_link(src, dst, *args, **kwargs)
            tmp = Path(src).with_name("editor.tmp")
            tmp.write_text("editor's file\n", encoding="utf-8")
            os.replace(tmp, src)

        monkeypatch.setattr(os, "link", link_then_editor)
        with pytest.raises(DocumentStoreError, match="changed while"):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        assert source.read_text(encoding="utf-8") == "editor's file\n"
        assert not dest.exists()

    def test_source_removed_after_link_keeps_destination(
        self, store, root, monkeypatch
    ):
        """A source removed by someone else leaves the destination as the
        only copy, so it is not rolled back."""
        _working_copy(store, root)
        source = _working_design(root)
        before = source.read_bytes()
        dest = self._dest(root)
        real_link = os.link

        def link_then_remove(src, dst, *args, **kwargs):
            real_link(src, dst, *args, **kwargs)
            os.remove(src)

        monkeypatch.setattr(os, "link", link_then_remove)
        with pytest.raises(DocumentStoreError, match="removed by someone else"):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        assert dest.read_bytes() == before

    def test_source_swapped_before_link_is_undone(self, store, root, monkeypatch):
        """PR #62 gate round 1, finding 3: B replacing A between the read and
        the link is linked, found, and the extra name removed again."""
        _working_copy(store, root)
        source = _working_design(root)
        real_link = os.link

        def editor_then_link(src, dst, *args, **kwargs):
            tmp = Path(src).with_name("editor.tmp")
            tmp.write_text(OTHER_DOC, encoding="utf-8")
            os.replace(tmp, src)
            real_link(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "link", editor_then_link)
        with pytest.raises(DocumentStoreError, match="changed while"):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        assert source.read_text(encoding="utf-8") == OTHER_DOC
        assert not self._dest(root).exists()

    def test_source_rewritten_before_link_is_undone(
        self, store, root, monkeypatch
    ):
        """PR #63 gate round 1, finding 2: B written into A's file in place
        (same inode) between the read and the link is not moved as A."""
        _working_copy(store, root)
        source = _working_design(root)
        ino = os.stat(source).st_ino
        real_link = os.link

        def editor_then_link(src, dst, *args, **kwargs):
            with open(src, "r+b") as f:
                f.truncate(0)
                f.write(OTHER_DOC.encode("utf-8"))
            real_link(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "link", editor_then_link)
        with pytest.raises(DocumentStoreError, match="changed while"):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        assert os.stat(source).st_ino == ino
        assert source.read_text(encoding="utf-8") == OTHER_DOC
        assert not self._dest(root).exists()

    def test_failed_early_undo_is_reported(self, store, root, monkeypatch):
        """PR #63 gate round 1, finding 6: when the extra name cannot be
        removed, the caller gets the two-path report, not a bare error."""
        _working_copy(store, root)
        source = _working_design(root)
        dest = self._dest(root)
        real_link, real_unlink = os.link, Path.unlink

        def editor_then_link(src, dst, *args, **kwargs):
            tmp = Path(src).with_name("editor.tmp")
            tmp.write_text(OTHER_DOC, encoding="utf-8")
            os.replace(tmp, src)
            real_link(src, dst, *args, **kwargs)

        def unlink(self_, *args, **kwargs):
            if self_ == dest:
                raise PermissionError("denied")
            return real_unlink(self_, *args, **kwargs)

        monkeypatch.setattr(os, "link", editor_then_link)
        monkeypatch.setattr(Path, "unlink", unlink)
        with pytest.raises(DocumentStoreError) as excinfo:
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        monkeypatch.setattr(Path, "unlink", real_unlink)
        message = str(excinfo.value)
        assert "changed while" in message
        assert str(source) in message and str(dest) in message
        assert source.read_text(encoding="utf-8") == OTHER_DOC
        assert dest.read_text(encoding="utf-8") == OTHER_DOC

    @pytest.mark.parametrize(
        "error", [KeyboardInterrupt(), OSError(errno.EIO, "I/O error")],
        ids=["interrupt", "error"],
    )
    def test_error_after_unlink_keeps_destination(
        self, store, root, monkeypatch, error
    ):
        """PR #63 gate round 1, finding 3: the source's unlink took effect
        and then raised; the destination, now the only copy, is kept, and
        an interrupt is re-raised as it is."""
        _working_copy(store, root)
        source = _working_design(root)
        before = source.read_bytes()
        real_unlink = Path.unlink

        def unlink(self_, *args, **kwargs):
            if self_ == source:
                real_unlink(self_)
                raise error
            return real_unlink(self_, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
        expected = (
            KeyboardInterrupt if isinstance(error, KeyboardInterrupt)
            else DocumentStoreError
        )
        with pytest.raises(expected) as excinfo:
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        monkeypatch.setattr(Path, "unlink", real_unlink)
        if expected is DocumentStoreError:
            assert "kept at" in str(excinfo.value)
            assert excinfo.value.__cause__ is error
        else:
            assert excinfo.value is error
        assert not source.exists()
        assert self._dest(root).read_bytes() == before

    def test_interrupt_before_unlink_rolls_back_and_reraises(
        self, store, root, monkeypatch
    ):
        """An interrupt that leaves the source in place undoes the move and
        is still re-raised."""
        _working_copy(store, root)
        source = _working_design(root)
        before = source.read_bytes()
        real_unlink = Path.unlink

        def unlink(self_, *args, **kwargs):
            if self_ == source:
                raise KeyboardInterrupt()
            return real_unlink(self_, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
        with pytest.raises(KeyboardInterrupt):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        monkeypatch.setattr(Path, "unlink", real_unlink)
        assert source.read_bytes() == before
        assert not self._dest(root).exists()

    @pytest.mark.parametrize("source_state", ["removed", "uninspectable"])
    def test_source_gone_during_early_check_keeps_destination(
        self, store, root, monkeypatch, source_state
    ):
        """PR #63 gate round 2, finding 1 (and round 3, finding 1): the
        source is rewritten in place before the link, and while the
        destination is being read it is removed, or its inspection starts
        failing; the destination is kept and both paths reported."""
        _working_copy(store, root)
        source = _working_design(root)
        dest = self._dest(root)
        real_link, real_read = os.link, fsds.read_bytes
        real_identity = fsds._file_identity
        denied = PermissionError(errno.EACCES, "denied", str(source))
        read_dest = {"done": False}

        def editor_then_link(src, dst, *args, **kwargs):
            with open(src, "r+b") as f:
                f.truncate(0)
                f.write(OTHER_DOC.encode("utf-8"))
            real_link(src, dst, *args, **kwargs)

        def read_bytes(path):
            if Path(path) == dest and not read_dest["done"]:
                read_dest["done"] = True
                if source_state == "removed":
                    os.remove(source)
            return real_read(path)

        def identity(path):
            if source_state == "uninspectable" and read_dest["done"] and (
                Path(path) == source
            ):
                raise denied
            return real_identity(path)

        monkeypatch.setattr(os, "link", editor_then_link)
        monkeypatch.setattr(fsds, "read_bytes", read_bytes)
        monkeypatch.setattr(fsds, "_file_identity", identity)
        with pytest.raises(DocumentStoreError) as excinfo:
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        monkeypatch.setattr(fsds, "_file_identity", real_identity)
        assert read_dest["done"]
        message = str(excinfo.value)
        assert "destination was kept" in message
        assert str(source) in message and str(dest) in message
        assert dest.read_text(encoding="utf-8") == OTHER_DOC
        if source_state == "removed":
            assert not source.exists()
        else:
            assert "could not be inspected again" in message
            assert excinfo.value.__cause__ is denied
            assert source.read_text(encoding="utf-8") == OTHER_DOC

    @pytest.mark.parametrize(
        "error", [PermissionError(errno.EACCES, "denied"), KeyboardInterrupt()],
        ids=["error", "interrupt"],
    )
    @pytest.mark.parametrize("source_state", ["replaced", "uninspectable"])
    def test_unclear_source_after_failed_unlink_keeps_both(
        self, store, root, monkeypatch, error, source_state
    ):
        """PR #63 gate round 2, finding 2: after the source's unlink raises,
        a source that is now another file, or that cannot be inspected, keeps
        both paths; an error gets the two-path report, an interrupt is
        re-raised as it is."""
        _working_copy(store, root)
        source = _working_design(root)
        before = source.read_bytes()
        dest = self._dest(root)
        real_unlink, real_identity = Path.unlink, fsds._file_identity
        failed = {"unlink": False}

        def unlink(self_, *args, **kwargs):
            if self_ == source and not failed["unlink"]:
                failed["unlink"] = True
                if source_state == "replaced":
                    tmp = source.with_name("editor.tmp")
                    tmp.write_text("editor's file\n", encoding="utf-8")
                    os.replace(tmp, source)
                raise error
            return real_unlink(self_, *args, **kwargs)

        def identity(path):
            if failed["unlink"] and source_state == "uninspectable" and (
                Path(path) == source
            ):
                raise PermissionError(errno.EACCES, "denied", str(path))
            return real_identity(path)

        monkeypatch.setattr(Path, "unlink", unlink)
        monkeypatch.setattr(fsds, "_file_identity", identity)
        expected = (
            KeyboardInterrupt if isinstance(error, KeyboardInterrupt)
            else DocumentStoreError
        )
        with pytest.raises(expected) as excinfo:
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        monkeypatch.setattr(Path, "unlink", real_unlink)
        monkeypatch.setattr(fsds, "_file_identity", real_identity)
        assert failed["unlink"]
        if expected is DocumentStoreError:
            message = str(excinfo.value)
            assert str(source) in message and str(dest) in message
            assert excinfo.value.__cause__ is error
        else:
            assert excinfo.value is error
        assert source.exists()
        if source_state == "replaced":
            assert source.read_text(encoding="utf-8") == "editor's file\n"
        assert dest.read_bytes() == before

    def test_source_removed_during_unlink_keeps_destination(
        self, store, root, monkeypatch
    ):
        """Finding 4: the unlink itself finding the source gone keeps the
        destination."""
        _working_copy(store, root)
        source = _working_design(root)
        before = source.read_bytes()
        real_unlink = Path.unlink

        def unlink(self_, *args, **kwargs):
            if self_ == source:
                real_unlink(self_)
                raise FileNotFoundError(errno.ENOENT, "gone", str(self_))
            return real_unlink(self_, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
        with pytest.raises(DocumentStoreError, match="removed by someone else"):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        assert self._dest(root).read_bytes() == before

    def test_uninspectable_source_keeps_both(self, store, root, monkeypatch):
        """Finding 8: a lookup error is not taken for absence."""
        _working_copy(store, root)
        source = _working_design(root)
        real_identity = fsds._file_identity

        def identity(path):
            if Path(path) == source:
                raise PermissionError(errno.EACCES, "denied", str(path))
            return real_identity(path)

        monkeypatch.setattr(fsds, "_file_identity", identity)
        with pytest.raises(DocumentStoreError, match="could not be inspected"):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        assert source.exists() and self._dest(root).exists()


OTHER_DOC = """---
id: platform:someone-else
title: Someone else
---

B's body.
"""


class TestReusedPath:
    """PR #60 gate round 1, finding 1: a path resolved before the lock may
    hold another document by the time the lock is taken.

    Deterministic form of the interleaving: A is resolved to its old path
    (the stale resolution is pinned with ``_resolve_path``), A moves away,
    and B is written at A's old path. Every mutation for A must refuse.
    """

    @pytest.fixture
    def reused(self, store, root, monkeypatch):
        _working_copy(store, root)
        old = _working_design(root)
        store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        old.write_text(OTHER_DOC, encoding="utf-8")
        store._index_cache = None
        monkeypatch.setattr(store, "_resolve_path", lambda doc_id: old)
        return old

    def test_unconditional_write_does_not_touch_b(self, store, reused):
        with pytest.raises(DocumentNotFound):
            store.write(DESIGN_ID, "meant for A\n")
        assert reused.read_text(encoding="utf-8") == OTHER_DOC

    def test_archive_does_not_touch_b(self, store, reused):
        with pytest.raises(DocumentNotFound):
            store.delete(DESIGN_ID)
        assert reused.read_text(encoding="utf-8") == OTHER_DOC

    def test_permanent_delete_does_not_remove_b(self, store, reused):
        with pytest.raises(DocumentNotFound):
            store.delete(DESIGN_ID, permanent=True)
        assert reused.read_text(encoding="utf-8") == OTHER_DOC

    def test_move_does_not_move_b(self, store, root, reused):
        """PR #62 gate round 2, finding 1: move checks the id like the rest."""
        with pytest.raises(DocumentNotFound):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="again")
        assert reused.read_text(encoding="utf-8") == OTHER_DOC
        again = root / "_work/spirrow-docs/docs/again"
        assert not again.exists() or not any(again.iterdir())

    def test_b_replacing_a_before_the_recheck_is_refused(
        self, store, root, monkeypatch
    ):
        """The same swap, landing between the first read and os.replace."""
        _working_copy(store, root)
        path = _working_design(root)
        real_write_temp = fsds.write_temp

        def write_temp_then_swap(directory, name, data, mode=None, **kw):
            tmp = real_write_temp(directory, name, data, mode, **kw)
            path.write_text(OTHER_DOC, encoding="utf-8")
            return tmp

        monkeypatch.setattr(fsds, "write_temp", write_temp_then_swap)
        with pytest.raises(DocumentNotFound):
            store.write(DESIGN_ID, "meant for A\n")
        assert path.read_text(encoding="utf-8") == OTHER_DOC
        assert _tmp_files(path.parent) == []


    def test_b_replacing_a_before_the_archive_recheck_is_refused(
        self, store, root, monkeypatch
    ):
        """PR #60 gate round 3, finding 2: archive rechecks like write."""
        _working_copy(store, root)
        path = _working_design(root)
        real_write_temp = fsds.write_temp

        def write_temp_then_swap(directory, name, data, mode=None, **kw):
            tmp = real_write_temp(directory, name, data, mode, **kw)
            swap = path.with_name("editor.tmp")
            swap.write_text(OTHER_DOC, encoding="utf-8")
            os.replace(swap, path)
            return tmp

        monkeypatch.setattr(fsds, "write_temp", write_temp_then_swap)
        with pytest.raises(DocumentNotFound):
            store.delete(DESIGN_ID)
        assert path.read_text(encoding="utf-8") == OTHER_DOC
        assert _tmp_files(path.parent) == []


class TestMoveStage2b1:
    """PR #62 gate round 2: the stage 2b-1 move's checks under its locks."""

    def test_provisional_id_move_is_refused(self, store, root):
        """Finding 2: a working copy without an explicit id, with a canonical
        counterpart, would get another id at the destination."""
        canonical = root / "spirrow-docs/docs/platform/draft.md"
        canonical.write_text(TestFrontmatterWrite.PROVISIONAL, encoding="utf-8")
        doc_id = "platform:platform/draft"
        store.write(doc_id, "v1\n")
        working = root / "_work/spirrow-docs/docs/platform/draft.md"
        assert working.exists()
        with pytest.raises(DocumentStoreError, match="no frontmatter 'id'"):
            store.move(doc_id, project_id="spirrow-docs", folder_path="moved")
        assert working.exists()
        assert not (root / "_work/spirrow-docs/docs/moved/draft.md").exists()
        assert canonical.read_text(encoding="utf-8") == (
            TestFrontmatterWrite.PROVISIONAL
        )
        assert store.read(doc_id).body.strip() == "v1"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
    def test_dangling_symlink_destination_is_refused(self, store, root):
        """Finding 3: an occupied destination name is refused even when it
        is a symlink whose target does not exist."""
        _working_copy(store, root)
        dest = root / "_work/spirrow-docs/docs/moved/docs-infrastructure-design.md"
        dest.parent.mkdir(parents=True)
        os.symlink(root / "nowhere.md", dest)
        with pytest.raises(DocumentStoreError, match="already exists"):
            store.move(DESIGN_ID, project_id="spirrow-docs", folder_path="moved")
        assert dest.is_symlink()
        assert os.readlink(dest) == str(root / "nowhere.md")
        assert _working_design(root).exists()


class TestAccessChangedDuringWrite:
    """PR #60 gate round 3, finding 1: an existing working document whose
    access settings change after the temp file copied them is not
    replaced, so publishing cannot undo the change."""

    @staticmethod
    def _after_prepare(monkeypatch, action):
        real_write_temp = fsds.write_temp

        def write_temp_then(directory, name, data, mode=None, **kw):
            tmp = real_write_temp(directory, name, data, mode, **kw)
            action()
            return tmp

        monkeypatch.setattr(fsds, "write_temp", write_temp_then)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
    @pytest.mark.parametrize("operation", ["write", "archive"])
    def test_tightened_mode_is_refused(self, store, root, monkeypatch, operation):
        rev = _working_copy(store, root)
        path = _working_design(root)
        os.chmod(path, 0o644)
        before = path.read_bytes()
        self._after_prepare(monkeypatch, lambda: os.chmod(path, 0o600))
        with pytest.raises(PermissionError, match="access settings"):
            if operation == "write":
                store.write(DESIGN_ID, "v1\n", expected_revision=rev)
            else:
                store.delete(DESIGN_ID)
        assert path.read_bytes() == before
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert _tmp_files(path.parent) == []

    @pytest.mark.skipif(
        sys.platform != "win32" and os.geteuid() == 0,
        reason="root may write a read-only file",
    )
    def test_made_read_only_is_refused(self, store, root, monkeypatch):
        """Platform-independent form: the document turns read-only."""
        rev = _working_copy(store, root)
        path = _working_design(root)
        before = path.read_bytes()
        self._after_prepare(monkeypatch, lambda: os.chmod(path, 0o444))
        try:
            with pytest.raises(PermissionError):
                store.write(DESIGN_ID, "v1\n", expected_revision=rev)
            assert path.read_bytes() == before
            assert _tmp_files(path.parent) == []
        finally:
            os.chmod(path, 0o644)


class TestTwinAppearsDuringWrite:
    """PR #60 gate round 1, finding 2: an editor creating the working twin
    of a canonical document between the first read and the recheck."""

    def _edit_with_twin(self, store, root, monkeypatch, twin_bytes):
        rev = store.read(DESIGN_ID).revision
        twin = _working_design(root)
        real_write_temp = fsds.write_temp

        def write_temp_then_twin(directory, name, data, mode=None, **kw):
            tmp = real_write_temp(directory, name, data, mode, **kw)
            twin.write_bytes(twin_bytes)
            return tmp

        monkeypatch.setattr(fsds, "write_temp", write_temp_then_twin)
        return rev, twin

    def test_identical_twin_is_not_a_conflict(self, store, root, monkeypatch):
        canonical = _canonical_design(root).read_bytes()
        rev, twin = self._edit_with_twin(store, root, monkeypatch, canonical)
        store.write(DESIGN_ID, "edited\n", expected_revision=rev)
        assert store.read(DESIGN_ID).body == "edited\n"
        assert _canonical_design(root).read_bytes() == canonical

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
    def test_restricted_identical_twin_is_refused(self, store, root, monkeypatch):
        """Round 2 finding 3: a 0o600 twin is not replaced by a 0o644 temp.

        The umask is fixed at 0o022 so the new-file temp really is 0o644;
        under 0o077 it would be 0o600 too, and the twin would match (PR #60
        gate round 3, finding 6).
        """
        canonical = _canonical_design(root).read_bytes()
        real_write_temp = fsds.write_temp
        twin = _working_design(root)
        rev = store.read(DESIGN_ID).revision

        def write_temp_then_twin(directory, name, data, mode=None, **kw):
            tmp = real_write_temp(directory, name, data, mode, **kw)
            assert stat.S_IMODE(tmp.stat().st_mode) == 0o644
            twin.write_bytes(canonical)
            os.chmod(twin, 0o600)
            return tmp

        monkeypatch.setattr(fsds, "write_temp", write_temp_then_twin)
        saved = os.umask(0o022)
        try:
            with pytest.raises(PermissionError, match="access settings"):
                store.write(DESIGN_ID, "edited\n", expected_revision=rev)
        finally:
            os.umask(saved)
        assert twin.read_bytes() == canonical
        assert stat.S_IMODE(twin.stat().st_mode) == 0o600
        assert _tmp_files(twin.parent) == []

    def test_different_twin_is_a_conflict(self, store, root, monkeypatch):
        canonical = _canonical_design(root).read_bytes()
        editor = canonical.replace(b"\xe6\x9c\xac\xe6\x96\x87", b"editor")
        assert editor != canonical
        rev, twin = self._edit_with_twin(store, root, monkeypatch, editor)
        with pytest.raises(RevisionMismatch) as info:
            store.write(DESIGN_ID, "edited\n", expected_revision=rev)
        assert info.value.current_revision == revision_of(editor)
        assert twin.read_bytes() == editor


@pytest.mark.skipif(
    sys.platform != "win32" and os.geteuid() == 0,
    reason="root may write a read-only file",
)
class TestReadOnlyDocument:
    """PR #60 gate round 1, finding 4: os.replace must not get round a
    read-only document that write_text used to refuse."""

    @pytest.fixture
    def read_only(self, store, root):
        _working_copy(store, root)
        path = _working_design(root)
        os.chmod(path, 0o444)
        yield path
        os.chmod(path, 0o644)

    def test_update_is_refused(self, store, read_only):
        before = read_only.read_bytes()
        with pytest.raises(PermissionError):
            store.write(DESIGN_ID, "new\n")
        assert read_only.read_bytes() == before
        assert _tmp_files(read_only.parent) == []

    def test_archive_is_refused(self, store, read_only):
        before = read_only.read_bytes()
        with pytest.raises(PermissionError):
            store.delete(DESIGN_ID)
        assert read_only.read_bytes() == before


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
class TestTempFilePermissions:
    """A mode-preserving temp file is never more open than the final mode.

    Gate round 2 (PR #39): the temp file used to be created 0o666 less the
    umask and chmod-ed only after the content was written, so a 0o600
    document's bytes sat briefly in a 0o644 file. These tests record the
    temp file's mode at the moment ``os.open`` returns and at the first
    ``os.write``, under an explicit umask.
    """

    @pytest.fixture
    def umask(self):
        saved = os.umask(0o022)
        try:
            yield lambda value: os.umask(value)
        finally:
            os.umask(saved)

    @staticmethod
    def _record(monkeypatch):
        """Record (mode at creation, mode at first write) for each temp fd."""
        from spirrow_prismind.integrations import doc_lock

        seen = {}
        real_open, real_write = os.open, os.write

        def fake_open(path, flags, mode=0o777, *args, **kwargs):
            fd = real_open(path, flags, mode, *args, **kwargs)
            if os.fspath(path).endswith(".tmp"):
                seen[fd] = [stat.S_IMODE(os.fstat(fd).st_mode), None]
            return fd

        def fake_write(fd, data):
            if fd in seen and seen[fd][1] is None:
                seen[fd][1] = stat.S_IMODE(os.fstat(fd).st_mode)
            return real_write(fd, data)

        monkeypatch.setattr(doc_lock.os, "open", fake_open)
        monkeypatch.setattr(doc_lock.os, "write", fake_write)
        return seen

    @pytest.mark.parametrize(
        "umask_value, mode",
        [(0o022, 0o600), (0o022, 0o640), (0o077, 0o644), (0o027, 0o664)],
    )
    def test_write_temp_is_final_before_first_write(
        self, tmp_path, monkeypatch, umask, umask_value, mode
    ):
        from spirrow_prismind.integrations.doc_lock import write_temp

        umask(umask_value)
        seen = self._record(monkeypatch)
        tmp = write_temp(tmp_path, "doc.md", b"secret\n", mode)
        (at_create, at_first_write), = seen.values()
        # At creation: no bit outside the final mode (the umask only removes).
        assert at_create & ~mode == 0
        # Under umask 022 a 0o600 file is created 0o600 outright.
        if (umask_value, mode) == (0o022, 0o600):
            assert at_create == 0o600
        # Before the first byte: exactly the final mode.
        assert at_first_write == mode
        assert stat.S_IMODE(tmp.stat().st_mode) == mode

    def test_restricted_update_never_writes_into_open_file(
        self, store, root, monkeypatch, umask
    ):
        rev = _working_copy(store, root)
        path = _working_design(root)
        os.chmod(path, 0o600)
        seen = self._record(monkeypatch)
        store.write(DESIGN_ID, "v1\n", expected_revision=rev)
        assert seen
        for at_create, at_first_write in seen.values():
            assert at_create == 0o600
            assert at_first_write == 0o600

    def test_restricted_archive_never_writes_into_open_file(
        self, store, root, monkeypatch, umask
    ):
        _working_copy(store, root)
        os.chmod(_working_design(root), 0o600)
        seen = self._record(monkeypatch)
        store.delete(DESIGN_ID)
        assert seen
        for at_create, at_first_write in seen.values():
            assert at_create == 0o600
            assert at_first_write == 0o600

    def test_setuid_document_is_not_replaced(self, store, root, umask):
        """New bytes are never published under setuid/setgid (PR #61)."""
        rev = _working_copy(store, root)
        path = _working_design(root)
        os.chmod(path, 0o4600)
        before = path.read_bytes()
        with pytest.raises(PermissionError, match="setuid"):
            store.write(DESIGN_ID, "v1\n", expected_revision=rev)
        assert path.read_bytes() == before
        assert stat.S_IMODE(path.stat().st_mode) == 0o4600
