"""Filesystem implementation of :class:`DocumentStore`.

Documents are Markdown files with YAML frontmatter, and they live in one of
two tiers (design §6.3.1):

**canonical** -- ``<root>/<repo>/<docs_dir>/<folder_path>/<slug>.md``.
``<root>`` is ``/srv/docs`` on sg-ai-server-01, holding one Git clone per
repository listed in ``repos.toml``. A systemd timer advances those clones
with ``git pull --ff-only``, so nothing writes into them: a dirty tree
stalls the sync.

**working** -- ``<work_root>/<repo>/<docs_dir>/<folder_path>/<slug>.md``.
``<work_root>`` is ``/srv/docs-work``, outside Git, holding documents that
are still being written. Every write lands here. Promotion to canonical is
an explicit pull request, once the document is settled.

The layout mirrors canonical so promotion is a straight copy, including
which ``docs_dir`` a document belongs in -- Spirrow-VoxelWorld has two.

Callers do not see the distinction. ``read`` and ``scan`` cover both tiers;
``get_document(doc_id)`` never reveals which one answered. That is what
makes two tiers viable at all, and it is why writes do not have to become
pull requests -- see §9.14 for why that earlier design was retracted.

A document in both tiers is reconciled by :meth:`reconcile`, which the sync
job runs after pulling. Reconciliation is at sync time rather than at merge
time on purpose: deleting the working copy the moment a pull request merges
would leave the document invisible until the next pull.

Repository map (``/srv/docs/repos.toml``)::

    [repos]
    spirrow-docs       = "spirrow-docs"
    spirrow-voxelworld = "Spirrow-VoxelWorld"

    [docs_dirs]
    spirrow-voxelworld = ["Docs", "docs"]

The ``[repos]`` key is the repository identifier a project points at (its
``root_folder_id``, reused as a repo id in filesystem mode -- design §6.2);
the value is the clone's directory name under ``<root>``. Keep the key equal
to the Magickit project id: the working tier is named by it.

``[docs_dirs]`` is optional and names the directories inside a clone that
hold documents. It defaults to ``["docs"]``. Spirrow-VoxelWorld needs it:
that repository keeps its specs in ``Docs/`` and only ``branching.md`` in
``docs/``, both are live, and ``/srv/docs`` sits on a case-sensitive
filesystem -- so a single lowercase guess finds one file out of thirteen.
The first entry is where new documents are written.
"""

import contextlib
import errno
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Optional

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib

import yaml

from .doc_lock import (
    _key as _lock_key,
    _refuse_access_acl,
    doc_lock,
    id_lock,
    mode_of,
    read_bytes,
    replace_file,
    revision_of,
    sweep_stale_temps,
    write_temp,
)
from .doc_links import FINGERPRINT_RE
from .document_store import (
    ConcurrentExternalEdit,
    DocumentAlreadyExists,
    DocumentNotFound,
    DocumentStore,
    DocumentStoreError,
    InternalFieldProtected,
    RevisionMismatch,
    StoredDoc,
    WikiUpdateResult,
    slugify,
)
from . import wiki_update as wu
from .infra_registry import Finding, Registry, load_registry, registry_path_for

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..tools.project_tools import ProjectTools

logger = logging.getLogger(__name__)

FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
MARKDOWN_MIME = "text/markdown"

WORKING = "working"
CANONICAL = "canonical"

# A temp file left by a writer that stopped before publishing is removed by
# the next locked write of the same document once it is older than this.
STALE_TEMP_SECONDS = 3600.0


def _file_identity(path: Path) -> Optional[tuple[int, int]]:
    """``(st_dev, st_ino)`` of ``path`` itself, or None if it is gone.

    Only absence is None; any other lookup error propagates (PR #62 gate
    round 1, finding 8).
    """
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino)

def _two_paths(
    doc_id: str, path: Path, destination: Path, why: str
) -> "DocumentStoreError":
    """The error of a move that may have left a document at both paths."""
    return DocumentStoreError(
        f"Moving '{doc_id}' failed: {why}. Both paths may now hold a "
        f"document ('{path}', '{destination}'); resolve them by hand."
    )


def _roll_back(
    doc_id: str, path: Path, destination: Path, why: str, still_published: Any
) -> Optional["DocumentStoreError"]:
    """Remove the destination a move published; the source stays.

    ``still_published()`` must confirm the destination is still the file
    the move put there; otherwise, or if removing it fails, it is left
    alone and a two-path error is returned. None means it was removed.
    """
    try:
        if not still_published():
            return _two_paths(
                doc_id, path, destination,
                f"{why}, and the destination is no longer the file this "
                "move published, so it was left alone",
            )
        destination.unlink()
    except FileNotFoundError:
        pass
    except OSError as rollback_error:
        return _two_paths(
            doc_id, path, destination,
            f"{why}, and removing the destination again failed too "
            f"({rollback_error!r})",
        )
    return None


# The registry's own repository. It is the one place real infra values belong,
# so it is neither substituted on write nor reported by the §3.1 check.
DOCS_REPO = "spirrow-docs"


@dataclass
class ReconcileEntry:
    """One working-tier document, as :meth:`reconcile` found it.

    ``state`` is one of:

    - ``"promoted"`` -- the same id is in canonical with the same body. The
      working copy was removed (unless ``remove_promoted=False``).
    - ``"diverged"`` -- the id is in canonical but the bodies differ. The
      working copy is kept: someone edited it after opening the pull
      request, and deleting it would lose that edit.
    - ``"draft"`` -- not in canonical yet. ``stale`` says whether it has sat
      here longer than the threshold.
    """

    doc_id: str
    state: str
    working_path: str
    canonical_path: Optional[str] = None
    age_days: float = 0.0
    stale: bool = False


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split a Markdown document into (frontmatter, body).

    A document with no frontmatter block, or with one that is not a YAML
    mapping, yields an empty dict and the original text unchanged.
    """
    match = FRONTMATTER_RE.match(text)
    if not match:
        return {}, text

    try:
        loaded = yaml.safe_load(match.group(1))
    except yaml.YAMLError as e:
        logger.warning(f"Malformed frontmatter, ignoring it: {e}")
        return {}, text

    if not isinstance(loaded, dict):
        return {}, text

    return loaded, text[match.end():]


def decode_text(raw: bytes) -> str:
    """Bytes on disk -> text, with the newline handling ``read_text`` had.

    ``Path.read_text`` translated CRLF and lone CR to LF; decoding the
    bytes by hand has to do the same so frontmatter parsing and bodies are
    unchanged now that reads go through one ``read_bytes`` call.
    """
    text = raw.decode("utf-8")
    return text.replace("\r\n", "\n").replace("\r", "\n")


class _FrontmatterDumper(yaml.SafeDumper):
    """SafeDumper that double-quotes conventions v1.5 §6.5 fingerprints.

    A string scalar that fullmatches :data:`FINGERPRINT_RE`
    (``sha256:`` + 64 lowercase hex) is emitted with ``style='"'``; every
    other string is represented exactly as ``SafeDumper`` would. The
    judgement is on the value's shape only, not on the key it sits under,
    so it applies to every string scalar in any frontmatter Prismind
    writes — mapping keys included, wiki or not, inside ``sources`` or
    not (T-llm-wiki-links-and-lint D11, msg-784 Obj-1-2). Quoting does not
    change the value read back.

    The representer is registered on this subclass only, never on
    ``yaml.SafeDumper``, so other YAML output in the process is unchanged
    (tests/test_filesystem_document_store.py::TestFingerprintQuoting::
    test_plain_safe_dump_is_not_affected).
    """


def _represent_str(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    if FINGERPRINT_RE.fullmatch(data):
        return dumper.represent_scalar(
            "tag:yaml.org,2002:str", data, style='"'
        )
    return yaml.SafeDumper.represent_str(dumper, data)


_FrontmatterDumper.add_representer(str, _represent_str)


def render_frontmatter(frontmatter: dict[str, Any], body: str) -> str:
    """Inverse of :func:`parse_frontmatter`.

    Fingerprints are double-quoted, as conventions v1.5 §6.5 asks; see
    :class:`_FrontmatterDumper`.
    """
    if not frontmatter:
        return body
    dumped = yaml.dump(
        frontmatter,
        Dumper=_FrontmatterDumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    return f"---\n{dumped}---\n{body}"


class FilesystemDocumentStore(DocumentStore):
    """Documents as Markdown files, across a working and a canonical tier."""

    def __init__(
        self,
        root: str = "/srv/docs",
        repos_config: Optional[str] = None,
        project_tools: Optional["ProjectTools"] = None,
        user_name: str = "default",
        work_root: str = "/srv/docs-work",
        stale_after_days: float = 14.0,
        infra_registry: Optional[str] = None,
    ):
        """Initialize the filesystem store.

        Args:
            root: Directory holding one Git clone per repository. Read-only:
                the sync timer owns it.
            repos_config: Path to ``repos.toml``. Defaults to
                ``<root>/repos.toml``.
            project_tools: Used to map a project to its repository. Without
                it, a project id is taken to be a repository id directly.
            user_name: Default user ID for project config lookups.
            work_root: Directory holding the working tier, outside Git.
            stale_after_days: How long a draft may sit in the working tier
                before :meth:`reconcile` flags it.
            infra_registry: Path to the infra placeholder registry. Defaults to
                ``<root>/spirrow-docs/docs/platform/infra-registry.md``.
        """
        self.root = Path(root)
        self.work_root = Path(work_root)
        self.repos_config = (
            Path(repos_config) if repos_config else self.root / "repos.toml"
        )
        self.project_tools = project_tools
        self.user_name = user_name
        self.stale_after_days = stale_after_days
        self._repos: Optional[dict[str, str]] = None
        self._docs_dirs: dict[str, list[str]] = {}
        # mtime of repos.toml when it was last read, so a repository added
        # to the file is picked up without restarting the server.
        self._repos_mtime: Optional[float] = None
        # doc_id -> path, rebuilt by _index() on demand.
        self._index_cache: Optional[dict[str, Path]] = None
        # Infra placeholders (conventions §3.1). Re-read when the file moves,
        # like repos.toml: the sync timer can update it under a running server.
        self.infra_registry_path = registry_path_for(self.root, infra_registry)
        self._registry: Optional[Registry] = None
        self._registry_mtime: Optional[float] = None

    # ------------------------------------------------------------------
    # Repository / path resolution
    # ------------------------------------------------------------------

    @property
    def repos(self) -> dict[str, str]:
        """Repository id -> directory name, from ``repos.toml``.

        Re-read when the file's mtime moves. Without this, adding a
        repository to ``repos.toml`` needs a Prismind restart before the
        sync timer can see it -- which is not obvious from the outside and
        cost a confused half hour during the first deployment.
        """
        mtime = self._repos_config_mtime()
        if self._repos is None or mtime != self._repos_mtime:
            self._repos = self._load_repos()
            self._repos_mtime = mtime
            self._index_cache = None
        return self._repos

    @property
    def registry(self) -> Registry:
        """The infra placeholder table, re-read when the file changes."""
        try:
            mtime: Optional[float] = self.infra_registry_path.stat().st_mtime
        except OSError:
            mtime = None
        if self._registry is None or mtime != self._registry_mtime:
            self._registry = load_registry(self.infra_registry_path)
            self._registry_mtime = mtime
        return self._registry

    def _repos_config_mtime(self) -> Optional[float]:
        try:
            return self.repos_config.stat().st_mtime
        except OSError:
            return None

    def docs_dirs(self, repo: str) -> list[str]:
        """Document directory names inside ``repo``'s clone."""
        self.repos  # ensure repos.toml has been read
        return self._docs_dirs.get(repo) or ["docs"]

    def _load_repos(self) -> dict[str, str]:
        if not self.repos_config.exists():
            logger.warning(
                f"repos config not found at {self.repos_config}; "
                "falling back to directory names under root"
            )
            if not self.root.exists():
                return {}
            return {
                p.name: p.name for p in sorted(self.root.iterdir()) if p.is_dir()
            }

        with open(self.repos_config, "rb") as f:
            data = tomllib.load(f)

        docs_dirs: dict[str, list[str]] = {}
        for key, value in (data.get("docs_dirs") or {}).items():
            if isinstance(value, str):
                value = [value]
            names = [str(v).strip("/") for v in value if str(v).strip("/")]
            if names:
                docs_dirs[str(key)] = names
        self._docs_dirs = docs_dirs

        repos = data.get("repos", {})
        return {str(k): str(v) for k, v in repos.items()}

    def _repo_for_project(self, project_id: str) -> str:
        """Map a project to its repository id.

        Design §6.2: in filesystem mode a project's ``root_folder_id``
        carries a repository identifier instead of a Drive folder id. A
        project id that is itself a known repository also resolves, which
        is the common case.
        """
        if self.project_tools is not None:
            config = self.project_tools.get_project_config(
                project=project_id, user=self.user_name
            )
            candidate = getattr(config, "root_folder_id", "") if config else ""
            if candidate and candidate in self.repos:
                return candidate

        if project_id in self.repos:
            return project_id

        raise DocumentStoreError(
            f"Project '{project_id}' does not map to any repository in "
            f"{self.repos_config}. Set the project's root_folder_id to a "
            f"repository id, or add the repository to repos.toml."
        )

    def _repo_dir(self, repo: str, tier: str = CANONICAL) -> Path:
        if tier == WORKING:
            # The working tier is named by the repo id, not the clone's
            # directory name, so it does not inherit GitHub's casing.
            return self.work_root / repo
        return self.root / self.repos.get(repo, repo)

    def _docs_dir(self, repo: str, tier: str = CANONICAL) -> Path:
        """Where new documents go: the first configured directory."""
        return self._repo_dir(repo, tier) / self.docs_dirs(repo)[0]

    def _docs_dir_paths(self, repo: str, tier: str = CANONICAL) -> list[Path]:
        """Every configured document directory, in order."""
        repo_dir = self._repo_dir(repo, tier)
        return [repo_dir / name for name in self.docs_dirs(repo)]

    def _docs_dir_of(self, repo: str, path: Path) -> Path:
        """Which configured directory a path lives under, in either tier.

        Falls back to the canonical primary so a caller always gets a
        usable base for relative-path work.
        """
        for tier in (CANONICAL, WORKING):
            for candidate in self._docs_dir_paths(repo, tier):
                try:
                    path.relative_to(candidate)
                except ValueError:
                    continue
                return candidate
        return self._docs_dir(repo)

    def _tier_of(self, path: Path) -> str:
        try:
            path.relative_to(self.work_root)
        except ValueError:
            return CANONICAL
        return WORKING

    def _working_twin(self, repo: str, canonical_path: Path) -> Path:
        """Where ``canonical_path`` would live in the working tier.

        The two layouts mirror each other, so this preserves both the
        ``docs_dir`` a document belongs in and its folder path -- promotion
        is then a straight copy back.
        """
        base = self._docs_dir_of(repo, canonical_path)
        relative = canonical_path.relative_to(base)
        return self._repo_dir(repo, WORKING) / base.name / relative

    # ------------------------------------------------------------------
    # Index
    # ------------------------------------------------------------------

    def _doc_id_for(self, repo: str, path: Path, frontmatter: dict) -> str:
        """Frontmatter ``id`` if present, else a provisional id.

        The provisional form is ``<product>:<relative slug path>``; design
        §6.3 requires a warning so the missing ``id`` gets fixed rather
        than quietly becoming load-bearing.
        """
        explicit = frontmatter.get("id")
        if explicit:
            return str(explicit)

        product = str(frontmatter.get("product") or repo)
        try:
            relative = path.relative_to(self._docs_dir_of(repo, path))
        except ValueError:
            relative = Path(path.name)
        slug = "/".join(relative.with_suffix("").parts)
        provisional = f"{product}:{slug}"
        logger.warning(
            f"'{path}' has no frontmatter 'id'; using provisional id "
            f"'{provisional}'. Add an 'id' to make it stable."
        )
        return provisional

    def _check_identity(
        self, doc_id: str, path: Path, raw: bytes
    ) -> dict[str, Any]:
        """Refuse to touch ``path`` unless the bytes there are ``doc_id``.

        Called under the path's lock, on the bytes just read, before every
        mutation (write, archive, permanent delete, move). A path is
        resolved before its lock is taken, so between the two the document
        may have moved away and another document taken the same name; the
        lock alone would then let the operation change the other document
        (PR #60 gate round 1, finding 1). The id is derived the same way the
        index derives it (:meth:`_doc_id_for`). A mismatch is
        :class:`DocumentNotFound`: the requested document is not at that
        path any more (pinned by ``tests/test_filesystem_document_store.py::
        TestReusedPath``). Returns the parsed frontmatter, so a caller
        that needs it does not parse the same bytes again.
        """
        frontmatter, _ = parse_frontmatter(decode_text(raw))
        repo = self._repo_of_path(path)
        if self._doc_id_for(repo, path, frontmatter) != doc_id:
            raise DocumentNotFound(doc_id)
        return frontmatter

    @staticmethod
    def _check_writable(path: Path) -> None:
        """Refuse to replace a file the caller may not write.

        ``os.replace`` needs only write access to the directory, so without
        this check a read-only (``0o444``) document would be replaced where
        ``write_text`` used to fail (PR #60 gate round 1, finding 4; pinned
        by ``tests/test_filesystem_document_store.py::TestReadOnlyDocument``).
        Nothing is opened for writing, so nothing is truncated.
        """
        if not os.access(path, os.W_OK):
            raise PermissionError(
                errno.EACCES, "document is not writable", str(path)
            )

    def _iter_repos(self, project_id: Optional[str]) -> list[str]:
        if project_id is None:
            return list(self.repos.keys())
        return [self._repo_for_project(project_id)]

    def _index(self, refresh: bool = False) -> dict[str, Path]:
        """Build (or reuse) the ``doc_id -> path`` map across both tiers.

        The working tier is indexed last and wins: if a document is in both,
        the working copy is the more recent edit. A pair that should not
        persist is what :meth:`reconcile` resolves.
        """
        if self._index_cache is not None and not refresh:
            return self._index_cache

        index: dict[str, Path] = {}
        for tier in (CANONICAL, WORKING):
            for repo in self.repos:
                for path, frontmatter, _ in self._walk(repo, tier):
                    doc_id = self._doc_id_for(repo, path, frontmatter)
                    previous = index.get(doc_id)
                    if (
                        previous is not None
                        and previous != path
                        and self._tier_of(previous) == tier
                    ):
                        logger.warning(
                            f"Duplicate doc_id '{doc_id}' within {tier}: "
                            f"{previous} and {path}. Keeping the first."
                        )
                        continue
                    index[doc_id] = path

        self._index_cache = index
        return index

    def _walk(
        self, repo: str, tier: str = CANONICAL
    ) -> Iterator[tuple[Path, dict, str]]:
        """Yield ``(path, frontmatter, body)`` for each Markdown file."""
        seen: set[Path] = set()
        for docs_dir in self._docs_dir_paths(repo, tier):
            if not docs_dir.exists():
                continue
            for path in sorted(docs_dir.rglob("*.md")):
                if not path.is_file() or path in seen:
                    continue
                seen.add(path)
                try:
                    text = decode_text(read_bytes(path))
                except OSError as e:
                    logger.warning(f"Could not read '{path}': {e}")
                    continue
                frontmatter, body = parse_frontmatter(text)
                yield path, frontmatter, body

    def _resolve_path(self, doc_id: str) -> Path:
        """Locate a document, rebuilding the index when the cache is stale.

        Both misses have to trigger a rebuild, not just the obvious one:

        - the id is absent, because the document was created since the walk;
        - the id is present but the file is gone, because something outside
          this process moved or removed it.

        The second is the normal path, not an edge case. ``reconcile`` runs
        in the sync job -- a separate process -- and removes the working
        copy of every document whose pull request has merged, so this
        process's cache still points at a file that no longer exists. Only
        refreshing on ``path is None`` left those documents unreadable until
        a restart while ``search_catalog`` went on listing them: findable
        but unopenable, and no way back.
        """
        index = self._index()
        path = index.get(doc_id)
        if path is None or not path.exists():
            index = self._index(refresh=True)
            path = index.get(doc_id)
        if path is None or not path.exists():
            raise DocumentNotFound(doc_id)
        return path

    def _repo_of_path(self, path: Path) -> str:
        for tier in (CANONICAL, WORKING):
            for repo in self.repos:
                try:
                    path.relative_to(self._repo_dir(repo, tier))
                except ValueError:
                    continue
                return repo
        raise DocumentStoreError(f"Path '{path}' is not inside any known repo")

    def _to_stored(
        self,
        repo: str,
        path: Path,
        *,
        resolve: bool = False,
        raw: Optional[bytes] = None,
    ) -> StoredDoc:
        """Read one file into a StoredDoc.

        ``resolve`` fills infra placeholders in with their real values. It is
        off for scanning and indexing on purpose: the catalog and the §3.1
        check both have to see what is actually committed, and a resolved scan
        would put real host names into the vector index and make every correct
        placeholder look like a violation.

        The file is read once; body, frontmatter and ``revision`` all come
        from those same bytes, so a write landing mid-read cannot pair an old
        body with a new revision (pinned by ``tests/
        test_filesystem_document_store.py::TestConditionalWrite::
        test_read_builds_body_and_revision_from_one_snapshot``). ``raw`` lets
        a writer build the result from the bytes it just published instead.
        """
        if raw is None:
            raw = read_bytes(path)
        revision = revision_of(raw)
        text = decode_text(raw)
        if resolve:
            text = self.registry.resolve(text)
        frontmatter, body = parse_frontmatter(text)
        doc_id = self._doc_id_for(repo, path, frontmatter)
        title = str(frontmatter.get("title") or path.stem)
        root = self.work_root if self._tier_of(path) == WORKING else self.root
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            relative = path.as_posix()
        return StoredDoc(
            doc_id=doc_id,
            title=title,
            body=body,
            url=f"file://{path.as_posix()}",
            mime_type=MARKDOWN_MIME,
            path=relative,
            frontmatter=frontmatter,
            revision=revision,
        )

    def _for_disk(self, repo: str, body: str) -> str:
        """Take real infra values back out before a document is written.

        Conventions §3.1: the values live in one registry and every other
        repository carries placeholders. Doing it here means a caller can write
        the host name it just read and still not put it in a file.

        ``spirrow-docs`` is the registry's own home and keeps real values.
        """
        if repo == DOCS_REPO:
            return body
        return self.registry.substitute(body)

    def check_placeholders(
        self, project_id: Optional[str] = None
    ) -> list[Finding]:
        """Real infra values sitting where a placeholder belongs (§3.1).

        This is the continuous half of the guard: it sees every clone the sync
        timer maintains, including documents committed straight to git without
        passing through this store. It reports after the fact -- the pre-commit
        hook in spirrow-docs is what stops a value before it is pushed.
        """
        registry = self.registry
        if registry.empty:
            raise DocumentStoreError(
                f"infra registry unusable at {self.infra_registry_path}; "
                "refusing to report a clean check"
            )
        findings: list[Finding] = []
        for repo in self._iter_repos(project_id):
            if repo == DOCS_REPO:
                continue
            for tier in (CANONICAL, WORKING):
                for path, _, _ in self._walk(repo, tier):
                    try:
                        text = path.read_text(encoding="utf-8")
                    except OSError:
                        continue
                    findings.extend(registry.findings(text, str(path)))
        return findings

    # ------------------------------------------------------------------
    # DocumentStore
    # ------------------------------------------------------------------

    def create(
        self,
        *,
        project_id: str,
        folder_path: str,
        name: str,
        content: str,
        frontmatter: Optional[dict[str, Any]] = None,
    ) -> StoredDoc:
        """Create a working-tier document only if the name is free.

        The whole document is written to a temp file first and published with
        ``os.link``, which refuses to overwrite. A reader therefore sees the
        name either absent or complete, never empty or half-written, and of
        several concurrent creates of one name exactly one succeeds; the
        others get :class:`DocumentAlreadyExists` (pinned by ``tests/
        test_filesystem_document_store.py::TestConditionalCreate``). A
        canonical document at the same relative path also counts as taken.
        """
        repo = self._repo_for_project(project_id)

        target_dir = self._docs_dir(repo, WORKING)
        if folder_path:
            target_dir = target_dir / Path(folder_path.strip("/"))
        target_dir.mkdir(parents=True, exist_ok=True)

        path = target_dir / f"{slugify(name)}.md"
        relative = path.relative_to(self._docs_dir(repo, WORKING))
        canonical_twin = self._docs_dir(repo, CANONICAL) / relative

        frontmatter = dict(frontmatter or {})
        for field_name in wu.INTERNAL_FIELDS:
            if field_name in frontmatter:
                # A new document has no stored value to repeat (msg-871 R7).
                raise InternalFieldProtected(name, field_name, "set")
        frontmatter.setdefault("title", name)
        if "id" not in frontmatter:
            product = str(frontmatter.get("product") or repo)
            frontmatter["id"] = (
                f"{product}:{'/'.join(relative.with_suffix('').parts)}"
            )

        data = render_frontmatter(
            frontmatter, self._for_disk(repo, content)
        ).encode("utf-8")
        self._check_rendered_internal_fields(name, frontmatter, data)

        with doc_lock(path):
            if path.exists() or canonical_twin.exists():
                raise DocumentAlreadyExists(str(path))
            tmp = write_temp(path.parent, path.name, data)
            try:
                os.link(tmp, path)
            except FileExistsError:
                raise DocumentAlreadyExists(str(path)) from None
            finally:
                with contextlib.suppress(OSError):
                    tmp.unlink()
            self._index_cache = None

        return self._to_stored(repo, path, resolve=True, raw=data)

    def read(self, doc_id: str) -> StoredDoc:
        path = self._resolve_path(doc_id)
        return self._to_stored(self._repo_of_path(path), path, resolve=True)

    def write(
        self,
        doc_id: str,
        content: Optional[str],
        *,
        append: bool = False,
        expected_revision: Optional[str] = None,
        frontmatter: Optional[dict[str, Any]] = None,
    ) -> str:
        """Write to the working tier, copying from canonical if needed.

        Editing a published document copies it into the working tier first
        and applies the edit there, so the canonical clone stays clean and
        the change can be reviewed as a pull request later. The lock key is
        the working path being written; the bytes compared are the working
        copy if one exists by the time the lock is held, else the canonical
        document.

        ``content=None`` keeps the body. ``frontmatter`` replaces the
        frontmatter wholesale; a mapping that carries ``id`` at all must carry
        the document's own id (``id: None`` is refused too), and a mapping
        without ``id`` keeps the current one (pinned by ``tests/
        test_filesystem_document_store.py::TestFrontmatterWrite::
        test_null_id_is_refused``). The replaced file's permission bits are
        kept on POSIX (``::TestConditionalWrite::
        test_write_keeps_restricted_mode``). A document that
        disappeared before the lock was taken (moved or deleted) is not
        recreated: :class:`DocumentNotFound`.

        Order inside the lock: read the target once -> compare -> write a
        temp file in the same directory and fsync -> read the target again
        and compare -> ``os.replace``. Every failure check comes before
        ``os.replace``; a failing write removes its temp file and leaves the
        document untouched (pinned by ``tests/
        test_filesystem_document_store.py::TestConditionalWrite::
        test_mismatch_leaves_bytes_untouched`` and ``::
        test_publish_failure_leaves_bytes_untouched``).

        Guarantees: the five numbered guarantees (conditional update,
        unconditional update, direct saves that take no lock, creation, read
        consistency; thread T-prismind-conditional-write-and-sources-index,
        msg-222 and msg-224) are stated once, in ``docs/DESIGN.md`` section
        「条件付き書き込み（filesystem store, R3）」, 「保証の範囲」. That
        text is the authoritative one; change it there, not here (PR #56
        gate round 1, advisory 12).

        Returns:
            The revision of the bytes published.
        """
        source = self._resolve_path(doc_id)
        repo = self._repo_of_path(source)
        source_is_canonical = self._tier_of(source) == CANONICAL
        target = self._working_twin(repo, source) if source_is_canonical else source

        if frontmatter is not None and "id" in frontmatter:
            new_id = frontmatter["id"]
            if new_id is None or str(new_id) != doc_id:
                raise DocumentStoreError(
                    f"Refusing to change the id of '{doc_id}' to '{new_id}' "
                    "through a frontmatter write"
                )

        with doc_lock(target), contextlib.ExitStack() as held:
            current, current_raw = self._enter_write(
                held, doc_id, source, target, source_is_canonical
            )
            current_revision = revision_of(current_raw)
            if (
                expected_revision is not None
                and current_revision != expected_revision
            ):
                raise RevisionMismatch(doc_id, expected_revision, current_revision)

            current_fm, current_body = parse_frontmatter(decode_text(current_raw))
            if frontmatter is None:
                new_fm = dict(current_fm)
            else:
                new_fm = self._guard_internal_fields(
                    doc_id, dict(frontmatter), current_fm
                )
                if "id" not in new_fm and current_fm.get("id") is not None:
                    new_fm = {"id": current_fm["id"], **new_fm}
            sealed_before = self._materialize(new_fm, current_raw, current_revision)
            if content is None:
                new_body = current_body
            else:
                new_body = self._for_disk(
                    repo, (current_body + content) if append else content
                )
            data = render_frontmatter(new_fm, new_body).encode("utf-8")
            self._check_replacement_id(doc_id, repo, target, data)
            self._check_rendered_internal_fields(doc_id, new_fm, data)

            if source_is_canonical and current is source:
                target.parent.mkdir(parents=True, exist_ok=True)
                logger.info(
                    f"'{doc_id}' is canonical; editing a working copy at {target}"
                )

            self._publish(
                doc_id, target, current, current_raw, expected_revision, data,
                require_same_bytes=sealed_before,
            )
            if current is not target:
                self._index_cache = None

        return revision_of(data)

    def _enter_write(
        self,
        held: contextlib.ExitStack,
        doc_id: str,
        source: Path,
        target: Path,
        source_is_canonical: bool,
    ) -> tuple[Path, bytes]:
        """Under ``target``'s lock: pick the file to read, read it once.

        Shared by :meth:`write` and :meth:`apply_wiki_update`, so both see
        the same document the same way (the canonical-during-move rule, the
        identity and writability checks). Returns ``(current, raw)``.
        """
        if target.exists():
            current = target
        elif source_is_canonical and source.exists():
            # The id resolved to canonical, but the walk that resolved it
            # may have run while a move of the working copy was between
            # paths and missed it. Take the id lock -- after the path
            # lock, per the order rule in doc_lock -- and hold it until
            # the publish: every move of this document holds it across
            # its link and unlink, so the walk below sees each move
            # either not started or finished, a first move from this
            # path or a later one between two other paths alike. If a
            # working copy exists elsewhere, writing here would
            # duplicate it, conditional or not: a caller may pass the
            # revision of a working copy whose bytes equal the
            # canonical ones (pinned by tests/
            # test_filesystem_document_store.py::TestConditionalWrite::
            # test_write_resolved_to_canonical_during_move_is_not_found
            # and ::TestSecondMove).
            held.enter_context(id_lock(doc_id))
            if self._index(refresh=True).get(doc_id) != source:
                raise DocumentNotFound(doc_id)
            current = source
        else:
            raise DocumentNotFound(doc_id)

        try:
            current_raw = read_bytes(current)
        except FileNotFoundError:
            raise DocumentNotFound(doc_id) from None
        self._check_identity(doc_id, current, current_raw)
        if current is target:
            self._check_writable(target)
        return current, current_raw

    # ------------------------------------------------------------------
    # Prismind-only fields and update_wiki_page (thread
    # T-prismind-idempotent-atomic-update; PR-A: not published as a tool)
    # ------------------------------------------------------------------

    @staticmethod
    def _guard_internal_fields(
        doc_id: str, new_fm: dict[str, Any], current_fm: dict[str, Any]
    ) -> dict[str, Any]:
        """Keep ``sources`` / ``ingested`` / ``prismind_idempotency`` as stored.

        A field the caller omits keeps its stored value. A field the caller
        sends must be stored already and equal it type-strictly
        (:func:`wiki_update.strict_equal`), and the stored value is what is
        written, never the caller's. Anything else raises
        :class:`InternalFieldProtected` (msg-869 §5, msg-871 R7; pinned by
        ``tests/test_wiki_update.py::TestNormalSaveKeepsInternalFields``).
        """
        for name in wu.INTERNAL_FIELDS:
            if name in new_fm:
                if name not in current_fm:
                    raise InternalFieldProtected(doc_id, name, "set")
                if not wu.strict_equal(new_fm[name], current_fm[name]):
                    raise InternalFieldProtected(doc_id, name, "changed")
                new_fm[name] = current_fm[name]
            elif name in current_fm:
                new_fm[name] = current_fm[name]
        return new_fm

    @staticmethod
    def _check_rendered_internal_fields(
        doc_id: str, frontmatter: dict[str, Any], data: bytes
    ) -> None:
        """Refuse bytes whose internal fields differ from ``frontmatter``'s.

        With an empty frontmatter a body that starts with a frontmatter
        block becomes the frontmatter; this keeps such a body from setting
        an internal field. Only that case is checked, without a second
        render (PR #68 gate round 1, advisory 5; pinned by ``tests/test_wiki_update.py::
        TestNormalSaveKeepsInternalFields::test_body_cannot_inject_internal_fields``).
        """
        if frontmatter:
            # render_frontmatter writes a non-empty frontmatter first, so the
            # body cannot become the frontmatter.
            return
        actual, _ = parse_frontmatter(decode_text(data))
        for name in wu.INTERNAL_FIELDS:
            if name in actual:
                raise InternalFieldProtected(doc_id, name, "set through the body")

    @staticmethod
    def _require_yaml_round_trip(idempotency_key: str, sources_upsert: Any) -> None:
        """Decision 2: refuse values the frontmatter cannot store exactly.

        The key becomes a mapping key of the record and the upsert items
        become ``sources``; a value YAML normalises on the way back (U+0085
        NEXT LINE is read as a space) would make an identical resend miss
        its record. Checked before the document is read, by rendering and
        parsing a probe with the same renderer (PR #68 gate round 1,
        finding 1; pinned by ``tests/test_wiki_update.py::
        TestInputEncoding::test_non_round_tripping_values_are_refused``).
        """
        probe: dict[str, Any] = {"records": {idempotency_key: idempotency_key}}
        if sources_upsert is not wu.MISSING:
            probe["sources"] = sources_upsert
        back, _ = parse_frontmatter(render_frontmatter(probe, ""))
        if not wu.strict_equal(back, probe):
            raise wu.WikiUpdateInputError(
                "idempotency_key or sources_upsert holds text the document "
                "frontmatter cannot store unchanged (e.g. U+0085)"
            )

    @staticmethod
    def _materialize(
        frontmatter: dict[str, Any], first_raw: bytes, revision: str
    ) -> bool:
        """Materialise a ``current`` record in place; True if there was one.

        Every managed save that changes bytes calls this with the bytes it
        read first under the lock (msg-871 R4).
        """
        if not wu.has_current_record(frontmatter):
            return False
        frontmatter[wu.IDEMPOTENCY_FIELD] = wu.materialize_records(
            frontmatter[wu.IDEMPOTENCY_FIELD], first_raw, revision
        )
        return True

    def apply_wiki_update(
        self,
        doc_id: str,
        *,
        expected_revision: Any,
        idempotency_key: Any,
        content: Any = wu.MISSING,
        sources_upsert: Any = wu.MISSING,
        expect_no_prior_producer_write: Any = wu.MISSING,
        producer: Any = wu.MISSING,
        now: Optional[Any] = None,
    ) -> WikiUpdateResult:
        """Decisions 2-6 of ``update_wiki_page``, in one write under the lock.

        Order (msg-867, fixed): 2 input -> 3 idempotency record (same
        fingerprint: ``already_applied``; different: ``idempotency_conflict``)
        -> 4 ``expect_no_prior_producer_write`` (only when it is ``True``,
        msg-871 R6): producer records -> ``prior_producer_write_exists``,
        else non-empty ``sources`` -> ``prior_sources_exist`` (msg-969
        R3-a) -> 5 ``expected_revision`` -> 6 apply. Decision 1
        (authorisation) is the caller's and comes before this.
        ``prior_producer_write_exists``, ``prior_sources_exist`` and
        ``revision_mismatch`` are only returned after decision 3 found the
        key not applied (pinned by
        ``tests/test_wiki_update.py::TestDecisionOrder`` and
        ``tests/test_wiki_update.py::TestPriorSources``).

        Decisions 3-5 and the new body, ``sources`` (with its per-item
        ``ingested``) and the record are settled from one read under ``target``'s lock and
        published with one ``os.replace``; the record is part of the same
        bytes, so the file is either unchanged or carries all of it
        (``tests/test_wiki_update.py::TestInterruption``). The
        new record is ``current`` and sealed; an older ``current`` record is
        materialised from the bytes read first (msg-873 R4''). An omitted
        ``content`` keeps the body and the ``ingested`` of each item already
        on the page (:func:`wiki_update.merge_sources`).

        Raises :class:`wiki_update.WikiUpdateInputError` (decision 2,
        before any read), :class:`ValueError` for a ``now`` that is not a
        timezone-aware ``datetime`` or whose UTC conversion falls outside
        the range of ``datetime`` (:func:`wiki_update.utc_clock`,
        ``tests/test_wiki_update.py::TestIngestedDate::test_utc_conversion_out_of_range_is_refused``,
        before any read), :class:`wiki_update.SealRenderInvariantError`
        (nothing written), and the errors :meth:`write` raises.
        """
        fingerprint = wu.validate_request(
            doc_id=doc_id,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            content=content,
            sources_upsert=sources_upsert,
            expect_no_prior_producer_write=expect_no_prior_producer_write,
            producer=producer,
        )
        self._require_yaml_round_trip(idempotency_key, sources_upsert)
        # An injected ``now`` is checked and converted to UTC before any
        # file is read, so a bad ``now`` changes nothing. The production
        # clock (``now=None``) is not sampled here: it is read in decision
        # 6, under the lock, so a wait for the lock across midnight still
        # stamps the date the source is added on
        # (``tests/test_wiki_update.py::TestIngestedDate::
        # test_default_clock_is_read_under_the_lock``).
        clock = wu.utc_clock(now)

        source = self._resolve_path(doc_id)
        repo = self._repo_of_path(source)
        source_is_canonical = self._tier_of(source) == CANONICAL
        target = self._working_twin(repo, source) if source_is_canonical else source

        with doc_lock(target), contextlib.ExitStack() as held:
            current, current_raw = self._enter_write(
                held, doc_id, source, target, source_is_canonical
            )
            current_revision = revision_of(current_raw)
            current_fm, current_body = parse_frontmatter(decode_text(current_raw))
            records = current_fm.get(wu.IDEMPOTENCY_FIELD)
            if records is None:
                records = {}
            if not isinstance(records, dict):
                raise DocumentStoreError(
                    f"Document '{doc_id}': '{wu.IDEMPOTENCY_FIELD}' is not a "
                    "mapping; refusing to judge idempotency from it"
                )

            # 3. the record of this key
            record = next(
                (
                    v for k, v in records.items()
                    if isinstance(k, str) and k == idempotency_key
                ),
                wu.MISSING,
            )
            if record is not wu.MISSING:
                if not (isinstance(record, dict) and record.get("fp") == fingerprint):
                    return WikiUpdateResult(status="idempotency_conflict")
                applied = record.get("applied_revision")
                if applied == wu.CURRENT and wu.seal_matches(current_raw, record):
                    return WikiUpdateResult(
                        status="already_applied", revision=current_revision
                    )
                if (
                    isinstance(applied, str)
                    and applied not in (wu.CURRENT, wu.UNKNOWN)
                ):
                    return WikiUpdateResult(status="already_applied", revision=applied)
                return WikiUpdateResult(
                    status="already_applied",
                    revision=None,
                    applied_revision_status=wu.UNKNOWN_AFTER_UNMANAGED_EDIT,
                )

            # 4. first producer write expected. The flag's activation
            # condition is PR #68's (``is True``) and R3-a does not change
            # it; inside it, prior producer history comes first, then
            # non-empty ``sources`` (msg-969 R3-a, msg-1001 A1/A3).
            if expect_no_prior_producer_write is True:
                if records:
                    return WikiUpdateResult(status="prior_producer_write_exists")
                if wu.sources_present(current_fm):
                    return WikiUpdateResult(status="prior_sources_exist")

            # 5. revision
            if current_revision != expected_revision:
                return WikiUpdateResult(
                    status="revision_mismatch", current_revision=current_revision
                )

            # 6. apply
            # ``ingested`` is per ``sources`` item (msg-1031 §2, msg-1034);
            # the top-level ``ingested`` is no longer written, and a value a
            # page already has stays as it is (msg-1036 B1/B3).
            new_fm = dict(current_fm)
            self._materialize(new_fm, current_raw, current_revision)
            if sources_upsert is not wu.MISSING:
                try:
                    new_fm["sources"] = wu.merge_sources(
                        current_fm.get("sources"),
                        sources_upsert,
                        ingested=wu.ingested_date(clock),
                        content_sent=content is not wu.MISSING,
                    )
                except wu.WikiUpdateInputError as e:
                    raise DocumentStoreError(f"Document '{doc_id}': {e}") from None
            if content is not wu.MISSING:
                new_body = self._for_disk(repo, content)
            else:
                new_body = current_body
            pad = wu.new_seal_pad()
            new_records = dict(new_fm.get(wu.IDEMPOTENCY_FIELD) or {})
            new_records[idempotency_key] = {
                "fp": fingerprint,
                "applied_revision": wu.CURRENT,
                "seal_pad": pad,
                "seal": pad,
            }
            new_fm[wu.IDEMPOTENCY_FIELD] = new_records
            data = wu.seal_text(render_frontmatter(new_fm, new_body), pad).encode(
                "utf-8"
            )
            self._check_replacement_id(doc_id, repo, target, data)

            if source_is_canonical and current is source:
                target.parent.mkdir(parents=True, exist_ok=True)
            try:
                self._publish(
                    doc_id, target, current, current_raw, expected_revision, data
                )
            except RevisionMismatch as e:
                return WikiUpdateResult(
                    status="revision_mismatch", current_revision=e.current_revision
                )
            if current is not target:
                self._index_cache = None

        return WikiUpdateResult(status="applied", revision=revision_of(data))

    def _check_replacement_id(
        self, doc_id: str, repo: str, target: Path, data: bytes
    ) -> None:
        """Refuse a replacement whose bytes would no longer be ``doc_id``.

        An explicit ``id`` is kept by :meth:`write`, but a document without
        one has a provisional id derived from ``product`` and its path
        (:meth:`_doc_id_for`), so replacing its frontmatter could change the
        id the schema promises cannot change (PR #60 gate round 3, finding
        5; pinned by ``tests/test_filesystem_document_store.py::
        TestFrontmatterWrite::test_provisional_id_change_is_refused``). The
        id is derived from the rendered bytes, as the index will read them,
        so a body that starts with a frontmatter block is checked too (PR #62
        gate round 1, finding 2; ``::test_frontmatter_shaped_body_is_refused``).
        """
        new_fm, _ = parse_frontmatter(decode_text(data))
        if self._doc_id_for(repo, target, new_fm) != doc_id:
            raise DocumentStoreError(
                f"Refusing a write that would change the id of '{doc_id}': "
                "the document has no frontmatter 'id' and the new frontmatter "
                "derives a different provisional one. Include "
                f"'id: {doc_id}' in the frontmatter to keep it."
            )

    def _publish(
        self,
        doc_id: str,
        target: Path,
        current: Path,
        current_raw: bytes,
        expected_revision: Optional[str],
        data: bytes,
        *,
        require_same_bytes: bool = False,
    ) -> None:
        """Prepare ``data`` in a temp file, recheck, and replace ``target``.

        The one publication procedure for :meth:`write` and archive
        (:meth:`delete`), called under ``target``'s lock (PR #60 gate round
        3, finding 2 and advisory 7). A working copy made from canonical is
        a new file and gets the default mode; replacing a file keeps its
        mode and owner. :meth:`_recheck` runs between preparation and
        ``os.replace``; any failure removes the temp file and leaves
        ``target`` untouched. After publishing, stale temp files of
        ``target`` are swept.
        """
        replacing = current is target
        mode = mode_of(current) if replacing else None
        tmp = write_temp(
            target.parent, target.name, data, mode,
            owner_of=target if replacing else None,
        )
        try:
            self._recheck(
                doc_id, target, current, current_raw, expected_revision, tmp,
                require_same_bytes=require_same_bytes,
            )
            replace_file(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        sweep_stale_temps(target.parent, target.name, STALE_TEMP_SECONDS)

    def _require_same_access(self, target: Path, tmp: Path, what: str) -> None:
        """Refuse to publish ``tmp`` over ``target`` if that loosens access.

        ``target`` must still be writable, and on POSIX its mode, owner and
        group must equal ``tmp``'s and it must carry no access ACL. ``tmp``
        was prepared from ``target``'s settings (or as a new file), so a
        difference means they changed since, and publishing would undo it
        (PR #60 gate round 2, finding 3 and round 3, finding 1; pinned by
        ``tests/test_filesystem_document_store.py::TestTwinAppearsDuringWrite::
        test_restricted_identical_twin_is_refused`` and
        ``TestAccessChangedDuringWrite``). On Windows the owner and DACL are
        compared by :func:`replace_file` before every attempt.
        """
        self._check_writable(target)
        if os.name != "posix":
            return
        ts, ms = target.stat(), tmp.stat()
        if (ts.st_mode, ts.st_uid, ts.st_gid) != (
            ms.st_mode, ms.st_uid, ms.st_gid
        ):
            raise PermissionError(
                errno.EPERM,
                f"the {what} has access settings the prepared replacement "
                "does not have; retry the write",
                str(target),
            )
        _refuse_access_acl(str(target), what)

    def _recheck(
        self,
        doc_id: str,
        target: Path,
        current: Path,
        current_raw: bytes,
        expected_revision: Optional[str],
        tmp: Path,
        *,
        require_same_bytes: bool = False,
    ) -> None:
        """Last look before ``os.replace``, still inside the lock.

        The document must still be there and still be ``doc_id``; for a
        conditional write its bytes must still match.

        A working copy that appeared over a canonical document read a moment
        ago (an editor saving without the lock) is compared like any other
        direct save: different bytes are a conflict, identical bytes are not
        (guarantee 3 in docs/DESIGN.md; PR #60 gate round 1, finding 2;
        pinned by ``tests/test_filesystem_document_store.py::
        TestTwinAppearsDuringWrite``). If it disappears again before it can
        be read, the canonical document is checked as usual.

        Such a twin is replaced by ``tmp``, prepared as a new file before
        the twin existed; an existing document is replaced by a ``tmp`` that
        copied its settings. Either way, settings that differ from ``tmp``'s
        now are refused with ``PermissionError``
        (:meth:`_require_same_access`).

        ``require_same_bytes`` makes an unconditional write compare too:
        bytes that differ from the first read raise
        :class:`ConcurrentExternalEdit`. It is set when the document carries
        a ``current`` idempotency record, whose materialisation was computed
        from the first read (thread T-prismind-idempotent-atomic-update,
        msg-875 R4'''; pinned by ``tests/test_wiki_update.py::
        TestConcurrentExternalEdit``). Only a difference this read observes
        counts: an A -> B -> A change, or a change after this read, is not
        caught (guarantee 3).
        """
        if current is not target:
            try:
                twin_raw: Optional[bytes] = read_bytes(target)
            except FileNotFoundError:
                twin_raw = None
            if twin_raw is not None:
                self._check_identity(doc_id, target, twin_raw)
                self._check_writable(target)
                if twin_raw != current_raw:
                    if expected_revision is not None:
                        raise RevisionMismatch(
                            doc_id, expected_revision, revision_of(twin_raw)
                        )
                    if require_same_bytes:
                        raise ConcurrentExternalEdit(doc_id)
                self._require_same_access(target, tmp, "working copy")
                return
        try:
            again = read_bytes(current)
        except FileNotFoundError:
            raise DocumentNotFound(doc_id) from None
        self._check_identity(doc_id, current, again)
        if again != current_raw:
            if expected_revision is not None:
                raise RevisionMismatch(
                    doc_id, expected_revision, revision_of(again)
                )
            if require_same_bytes:
                raise ConcurrentExternalEdit(doc_id)
        if current is target:
            # Its access settings may have changed since tmp copied them
            # (PR #60 gate round 3, finding 1).
            self._require_same_access(target, tmp, "document")

    def move(self, doc_id: str, *, project_id: str, folder_path: str) -> str:
        """Move a working-tier document, without overwriting the destination.

        Source and destination are locked together (in a fixed order, so
        two moves cannot deadlock), and a write that read the source before
        the move finds it gone and fails instead of recreating it at the old
        path (pinned by ``tests/test_filesystem_document_store.py::
        TestConditionalWrite::test_write_after_move_does_not_recreate``).

        Stage 2b-2 keeps every check of the stage 2b-1 move (thread
        T-prismind-memory-server-url-hits-mcp-proxy msg-690):

        - a move whose two lock keys are equal is refused before any lock is
          taken (``tests/test_document_tools_store_rejections.py::
          test_move_onto_itself_is_refused_before_locking``);
        - the locks are the ones write and archive take, so a move of, or
          onto, a document being published waits for it (``tests/
          test_document_tools_store_rejections.py::
          test_move_of_the_target_waits_for_the_publisher`` and
          ``::test_move_onto_the_target_waits_and_is_refused``);
        - under both locks the source's bytes must still be ``doc_id``
          (``tests/test_filesystem_document_store.py::TestReusedPath::
          test_move_does_not_move_b``) and the id must not change at the
          destination: a document without frontmatter ``id`` derives its id
          from its path, so moving it is refused (PR #62 gate round 1,
          finding 7; ``TestMoveStage2b1::test_provisional_id_move_is_refused``);
        - an occupied destination name is refused, a dangling symlink
          included (``lstat``; ``TestMoveStage2b1::
          test_dangling_symlink_destination_is_refused``), and the link that
          publishes the document refuses a name taken after that check
          (``TestMoveRollback::test_destination_taken_after_check_is_kept``).

        The bytes and the inode are read from one open descriptor (PR #62
        gate round 1, finding 3). Right after the link the destination must
        be that inode holding those bytes; a source replaced (``TestMoveRollback::
        test_source_swapped_before_link_is_undone``) or rewritten in place
        (PR #63 gate round 1, finding 2; ``TestMoveRollback::
        test_source_rewritten_before_link_is_undone``) after the read has its
        extra name removed again and the move fails.

        A move across a mount boundary (``EXDEV``) is refused and the source
        is left as it was: no copy is made (PR #63 gate round 1, findings 1
        and 7, cut; ``TestMoveRollback::test_cross_device_move_is_refused``).

        Inside the path locks the move also holds the document's id lock
        (:func:`~.doc_lock.id_lock`) across the link and the unlink, on
        every move, the first from the canonical twin's path or a later one.
        A write that resolved the id to the canonical document takes the
        same lock before it walks again, so it cannot see the working copy
        in neither place (pinned by ``tests/
        test_filesystem_document_store.py::TestSecondMove::
        test_rescan_excludes_the_second_move``).
        """
        path = self._resolve_path(doc_id)
        if self._tier_of(path) == CANONICAL:
            raise DocumentStoreError(
                f"'{doc_id}' is canonical; moving it is a rename in Git and "
                "has to go through a pull request, not this store."
            )

        repo = self._repo_for_project(project_id)
        target_dir = self._docs_dir(repo, WORKING)
        if folder_path:
            target_dir = target_dir / Path(folder_path.strip("/"))
        target_dir.mkdir(parents=True, exist_ok=True)

        destination = target_dir / path.name
        if _lock_key(destination) == _lock_key(path):
            raise DocumentStoreError(
                f"Cannot move '{doc_id}': the destination is the document "
                "itself"
            )

        with doc_lock(path, destination), id_lock(doc_id):
            raw, published = self._read_for_move(doc_id, repo, path, destination)
            try:
                # lstat, not exists(): a dangling symlink occupies the name.
                destination.lstat()
            except FileNotFoundError:
                pass
            else:
                raise DocumentStoreError(
                    f"Cannot move '{doc_id}': '{destination}' already exists"
                )
            try:
                # link refuses to overwrite on every platform; rename would
                # silently replace on POSIX.
                os.link(path, destination)
            except FileExistsError:
                raise DocumentStoreError(
                    f"Cannot move '{doc_id}': '{destination}' already exists"
                ) from None
            except OSError as e:
                if e.errno != errno.EXDEV:
                    raise
                raise DocumentStoreError(
                    f"Cannot move '{doc_id}': '{destination}' is on another "
                    "filesystem or mount than the document, and moving "
                    "across mounts is not supported; the document was not "
                    "moved."
                ) from e
            self._undo_if_source_changed(doc_id, path, destination, published, raw)
            self._remove_moved_source(doc_id, path, destination, published, raw)
            self._index_cache = None
        return doc_id

    def _read_for_move(
        self, doc_id: str, repo: str, path: Path, destination: Path
    ) -> tuple[bytes, tuple[int, int]]:
        """The source's bytes and ``(st_dev, st_ino)``, from one descriptor.

        Refuses unless the bytes are ``doc_id`` and would still be
        ``doc_id`` at ``destination``.
        """
        try:
            fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_BINARY", 0))
        except FileNotFoundError:
            raise DocumentNotFound(doc_id) from None
        try:
            st = os.fstat(fd)
            chunks = []
            while chunk := os.read(fd, 1 << 20):
                chunks.append(chunk)
        finally:
            os.close(fd)
        raw = b"".join(chunks)
        frontmatter = self._check_identity(doc_id, path, raw)
        if self._doc_id_for(repo, destination, frontmatter) != doc_id:
            raise DocumentStoreError(
                f"Cannot move '{doc_id}': it has no frontmatter 'id' and "
                "its provisional id would change at the destination. "
                "Add an 'id' first."
            )
        return raw, (st.st_dev, st.st_ino)

    @staticmethod
    def _undo_if_source_changed(
        doc_id: str,
        path: Path,
        destination: Path,
        published: tuple[int, int],
        raw: bytes,
    ) -> None:
        """Take the link back if it published something other than ``raw``.

        The link names the source's *current* file. If that is no longer
        the file read (replaced, PR #62 gate round 1, finding 3) or no
        longer holds the bytes read (rewritten in place, PR #63 gate round
        1, finding 2), the destination is only an extra name for the
        source's current file, so removing it loses nothing; that goes
        through :func:`_roll_back` like every other rollback (finding 6;
        pinned by ``tests/test_filesystem_document_store.py::
        TestMoveRollback::test_source_swapped_before_link_is_undone``,
        ``::test_source_rewritten_before_link_is_undone`` and
        ``::test_failed_early_undo_is_reported``). Lookup errors are left
        to :meth:`_remove_moved_source`, which reports them.

        The destination is removed only if, after the byte comparison, the
        source still names ``linked`` too: a source removed or replaced
        meanwhile may leave the destination as the only copy, so it is kept
        and both paths are reported (PR #63 gate round 2, finding 1; pinned
        by ``TestMoveRollback::test_source_gone_during_early_check_keeps_destination``).
        """
        try:
            linked = _file_identity(destination)
            changed = (
                linked is not None
                and linked == _file_identity(path)
                and (linked != published or read_bytes(destination) != raw)
            )
        except OSError:
            return
        if not changed:
            return
        why = f"the source '{path}' changed while it was being moved"
        try:
            source_now = _file_identity(path)
        except OSError as inspect_error:
            raise _two_paths(
                doc_id, path, destination,
                f"{why}, and it could not be inspected again "
                f"({inspect_error!r}), so the destination was kept",
            ) from inspect_error
        if source_now != linked:
            raise _two_paths(
                doc_id, path, destination,
                f"{why}, and it is no longer the file the destination names "
                "(removed or replaced), so the destination was kept",
            )
        raise _roll_back(
            doc_id, path, destination, why,
            lambda: _file_identity(destination) == linked,
        ) or DocumentStoreError(
            f"Moving '{doc_id}' failed: {why}. The move was undone; retry it."
        )

    @staticmethod
    def _remove_moved_source(
        doc_id: str,
        path: Path,
        destination: Path,
        published: tuple[int, int],
        raw: bytes,
    ) -> None:
        """Remove a move's source once the destination is published.

        ``published`` is the ``(st_dev, st_ino)`` the move read the source
        from and linked at ``destination``; ``raw`` the bytes it read.

        Before the source is removed (PR #60 gate round 3, findings 3 and
        4):

        - the destination must still be the published file holding ``raw``.
          If not, the source is kept and the move fails with a
          :class:`DocumentStoreError` naming both paths (pinned by
          ``tests/test_filesystem_document_store.py::TestMoveRollback::
          test_destination_replaced_before_unlink_keeps_source``);
        - the source must still be that file holding ``raw``. If not, it is
          kept, the published destination is removed again, and the move
          fails (``TestMoveRollback::test_source_replaced_after_link_is_kept``).

        A source that is gone -- found missing, or missing when unlinked --
        leaves the destination as the only copy, so it is kept
        (``TestMoveRollback::test_source_removed_after_link_keeps_destination``
        and ``::test_source_removed_during_unlink_keeps_destination``). A
        file that cannot be inspected (any error but absence) is reported
        with both paths and nothing is removed (``TestMoveRollback::
        test_uninspectable_source_keeps_both``).

        These checks run just before the unlink; an editor acting between
        them and the unlink is not detected, the store's locks do not
        exclude editors.

        If unlinking the source fails, the destination is removed again only
        if the source is demonstrably still the published file (the unlink
        may have taken effect before the error, PR #63 gate round 1,
        finding 3) and the destination still is too; the original error
        propagates (``TestMoveRollback::
        test_source_unlink_failure_removes_destination``). A source that is
        gone after a failed unlink keeps the destination, and an interrupt
        such as ``KeyboardInterrupt`` is re-raised as it is
        (``TestMoveRollback::test_error_after_unlink_keeps_destination``
        and ``::test_interrupt_before_unlink_rolls_back_and_reraises``).
        Otherwise both
        paths are reported (``TestMoveRollback::
        test_replaced_destination_is_not_removed``,
        ``::test_failed_rollback_is_reported``).
        """
        def still_published() -> bool:
            if _file_identity(destination) != published:
                return False
            try:
                return read_bytes(destination) == raw
            except FileNotFoundError:
                return False

        def source_gone() -> DocumentStoreError:
            return DocumentStoreError(
                f"Moving '{doc_id}' failed: the source '{path}' was removed "
                "by someone else while it was being moved; the document is "
                f"kept at '{destination}'."
            )

        try:
            if not still_published():
                raise _two_paths(
                    doc_id, path, destination,
                    f"the destination '{destination}' was replaced or changed "
                    "after this move published it, so the source was kept and "
                    "the destination left alone",
                )
            now = _file_identity(path)
            if now is None:
                raise source_gone()
            # Only the source is read here, so absence is the source's.
            changed = now != published or read_bytes(path) != raw
        except FileNotFoundError:
            raise source_gone() from None
        except OSError as inspect_error:
            raise _two_paths(
                doc_id, path, destination,
                f"the files could not be inspected ({inspect_error!r}), so "
                "nothing was removed",
            ) from inspect_error
        if changed:
            why = f"the source '{path}' changed while it was being moved"
            raise _roll_back(
                doc_id, path, destination, why, still_published
            ) or DocumentStoreError(
                f"Moving '{doc_id}' failed: {why}. The source was kept and "
                "the move was undone; retry it."
            )

        try:
            path.unlink()
        except FileNotFoundError:
            raise source_gone() from None
        except BaseException as unlink_error:
            interrupted = not isinstance(unlink_error, Exception)
            why = f"the source could not be removed ({unlink_error!r})"
            try:
                now = _file_identity(path)
            except OSError as inspect_error:
                if interrupted:
                    raise unlink_error
                raise _two_paths(
                    doc_id, path, destination,
                    f"{why}, and it could not be inspected afterwards "
                    f"({inspect_error!r}), so nothing more was removed",
                ) from unlink_error
            if now is None:
                # The unlink took effect: the destination is the only copy.
                if interrupted:
                    raise unlink_error
                raise DocumentStoreError(
                    f"Moving '{doc_id}': removing the source reported "
                    f"{unlink_error!r}, but the source is gone; the document "
                    f"is kept at '{destination}'."
                ) from unlink_error
            if now != published:
                if interrupted:
                    raise unlink_error
                raise _two_paths(
                    doc_id, path, destination,
                    f"{why}, and it is now another file, so the destination "
                    "was kept",
                ) from unlink_error
            error = _roll_back(doc_id, path, destination, why, still_published)
            if error is not None and not interrupted:
                raise error from unlink_error
            raise

    def delete(self, doc_id: str, *, permanent: bool = False) -> None:
        """Archive by default (design §6.3), unlink only when asked.

        Archiving is a frontmatter write and goes through the same lock and
        publication procedure (:meth:`_publish`) as :meth:`write`.
        """
        path = self._resolve_path(doc_id)
        if self._tier_of(path) == CANONICAL:
            raise DocumentStoreError(
                f"'{doc_id}' is canonical; deleting it has to go through a "
                "pull request, not this store."
            )

        if permanent:
            with doc_lock(path):
                try:
                    self._check_identity(doc_id, path, read_bytes(path))
                    path.unlink()
                except FileNotFoundError:
                    raise DocumentNotFound(doc_id) from None
                self._index_cache = None
            return

        with doc_lock(path):
            try:
                raw = read_bytes(path)
            except FileNotFoundError:
                raise DocumentNotFound(doc_id) from None
            self._check_identity(doc_id, path, raw)
            self._check_writable(path)
            frontmatter, body = parse_frontmatter(decode_text(raw))
            frontmatter["status"] = "archived"
            sealed_before = self._materialize(frontmatter, raw, revision_of(raw))
            data = render_frontmatter(frontmatter, body).encode("utf-8")
            # The same procedure as write, final recheck included (PR #60
            # gate round 3, finding 2; pinned by tests/
            # test_filesystem_document_store.py::TestReusedPath::
            # test_b_replacing_a_before_the_archive_recheck_is_refused).
            self._publish(
                doc_id, path, path, raw, None, data,
                require_same_bytes=sealed_before,
            )

    def scan(self, project_id: Optional[str] = None) -> list[StoredDoc]:
        """Every document in both tiers, working shadowing canonical."""
        by_id: dict[str, StoredDoc] = {}
        for tier in (CANONICAL, WORKING):
            for repo in self._iter_repos(project_id):
                for path, _, _ in self._walk(repo, tier):
                    doc = self._to_stored(repo, path)
                    by_id[doc.doc_id] = doc
        return list(by_id.values())

    def ensure_folder(self, *, project_id: str, folder_path: str) -> bool:
        repo = self._repo_for_project(project_id)
        target = self._docs_dir(repo, WORKING)
        if folder_path:
            target = target / Path(folder_path.strip("/"))
        if target.exists():
            return False
        target.mkdir(parents=True, exist_ok=True)
        return True

    # ------------------------------------------------------------------
    # Reconciliation (design §6.4.1)
    # ------------------------------------------------------------------

    def reconcile(
        self,
        project_id: Optional[str] = None,
        *,
        remove_promoted: bool = True,
    ) -> list[ReconcileEntry]:
        """Compare the working tier against canonical after a sync.

        Run by the sync job once the clones have been pulled, not when a
        pull request merges: between a merge and the next five-minute pull
        the canonical copy does not exist yet, so removing the working copy
        at merge time would leave the document invisible.

        A working copy whose body differs from canonical is kept and
        reported, never removed -- that is someone's edit made after the
        pull request went out.

        Args:
            project_id: Restrict to one project; ``None`` means all.
            remove_promoted: Delete working copies that match canonical.
                ``False`` reports without touching anything.
        """
        canonical: dict[str, Path] = {}
        for repo in self._iter_repos(project_id):
            for path, frontmatter, _ in self._walk(repo, CANONICAL):
                canonical.setdefault(
                    self._doc_id_for(repo, path, frontmatter), path
                )

        now = time.time()
        entries: list[ReconcileEntry] = []
        removed = False

        for repo in self._iter_repos(project_id):
            for path, frontmatter, body in self._walk(repo, WORKING):
                doc_id = self._doc_id_for(repo, path, frontmatter)
                try:
                    age_days = (now - path.stat().st_mtime) / 86400.0
                except OSError:
                    age_days = 0.0

                twin = canonical.get(doc_id)
                if twin is None:
                    entries.append(ReconcileEntry(
                        doc_id=doc_id,
                        state="draft",
                        working_path=path.as_posix(),
                        age_days=age_days,
                        stale=age_days >= self.stale_after_days,
                    ))
                    continue

                _, twin_body = parse_frontmatter(
                    twin.read_text(encoding="utf-8")
                )
                if twin_body == body:
                    if remove_promoted:
                        path.unlink()
                        removed = True
                        logger.info(
                            f"'{doc_id}' promoted; removed working copy {path}"
                        )
                    entries.append(ReconcileEntry(
                        doc_id=doc_id,
                        state="promoted",
                        working_path=path.as_posix(),
                        canonical_path=twin.as_posix(),
                        age_days=age_days,
                    ))
                else:
                    logger.warning(
                        f"'{doc_id}' differs between the working copy "
                        f"({path}) and canonical ({twin}). Keeping the "
                        "working copy; it holds an edit made after the pull "
                        "request."
                    )
                    entries.append(ReconcileEntry(
                        doc_id=doc_id,
                        state="diverged",
                        working_path=path.as_posix(),
                        canonical_path=twin.as_posix(),
                        age_days=age_days,
                        stale=age_days >= self.stale_after_days,
                    ))

        if removed:
            self._index_cache = None

        for entry in entries:
            if entry.stale and entry.state == "draft":
                logger.warning(
                    f"'{entry.doc_id}' has been in the working tier for "
                    f"{entry.age_days:.0f} days without reaching canonical."
                )

        return entries
