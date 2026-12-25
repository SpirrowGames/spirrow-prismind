"""scripts/backup.sh against the production slot layout.

On a production slot the five state files are symlinks into ../shared/.
The script once archived the links instead of the files (tar without -h)
and still reported "backup ok"; these tests build that layout in a temp
directory and check the archive holds the files' contents, that a broken
or empty item fails the run, and that the post-write archive check catches
a link that slipped into the archive.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backup.sh"

ITEMS = [
    "config.toml",
    "credentials.json",
    "token.json",
    ".prismind_projects.json",
    ".prismind_memory_cache.json",
]

BASH = shutil.which("bash")
TAR = shutil.which("tar")

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX bash, GNU tar and symlinks"),
    pytest.mark.skipif(BASH is None or TAR is None, reason="bash or tar not available"),
]


def _slot(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Build <tmp>/shared/<item> and <tmp>/slot/<item> -> ../shared/<item>."""
    shared = tmp_path / "shared"
    slot = tmp_path / "slot"
    backups = tmp_path / "backups"
    shared.mkdir()
    slot.mkdir()
    for item in ITEMS:
        (shared / item).write_text(f"contents of {item}\n", encoding="utf-8")
        os.symlink(Path("..") / "shared" / item, slot / item)
    return shared, slot, backups


def _run(slot: Path, backups: Path, path_prefix: Path | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ, REPO_DIR=str(slot), BACKUP_DIR=str(backups))
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}{os.pathsep}{env['PATH']}"
    return subprocess.run([BASH, str(SCRIPT)], env=env, capture_output=True, text=True)


def _archives(backups: Path) -> list[Path]:
    return sorted(backups.glob("prismind-state-*.tar.gz")) if backups.exists() else []


def test_symlinked_items_are_archived_as_file_contents(tmp_path):
    shared, slot, backups = _slot(tmp_path)

    result = _run(slot, backups)

    assert result.returncode == 0, result.stderr
    assert "backup ok" in result.stdout
    assert "5 items" in result.stdout
    [archive] = _archives(backups)
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    assert stat.S_IMODE(backups.stat().st_mode) == 0o700
    with tarfile.open(archive, "r:gz") as tf:
        members = {m.name: m for m in tf.getmembers()}
        assert sorted(members) == sorted(ITEMS)
        for item in ITEMS:
            member = members[item]
            assert member.isreg(), f"{item} archived as type {member.type!r}, not a regular file"
            assert member.size > 0
            data = tf.extractfile(member).read()
            assert data == (shared / item).read_bytes()


@pytest.mark.parametrize("breakage", ["dangling_token_link", "empty_item"])
def test_broken_item_fails_and_leaves_no_archive(tmp_path, breakage):
    shared, slot, backups = _slot(tmp_path)
    if breakage == "dangling_token_link":
        (shared / "token.json").unlink()
        expected = "token.json missing"
    else:
        (shared / "config.toml").write_bytes(b"")
        expected = "config.toml empty"

    result = _run(slot, backups)

    assert result.returncode != 0
    assert "backup FAILED" in result.stderr
    assert expected in result.stderr
    assert "backup ok" not in result.stdout
    assert _archives(backups) == []


def test_archive_check_catches_links_stored_as_links(tmp_path):
    """Reproduce the original bug past the pre-check: a tar that ignores
    -h when creating writes links, and the listing check must fail the run
    and delete the archive. Listing still goes to the real tar."""
    _shared, slot, backups = _slot(tmp_path)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    wrapper = bindir / "tar"
    wrapper.write_text(
        "#!/bin/bash\n"
        "args=()\n"
        'for a in "$@"; do\n'
        '    if [[ "$a" == -czhf ]]; then a=-czf; fi\n'
        '    args+=("$a")\n'
        "done\n"
        f'exec "{TAR}" "${{args[@]}}"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    result = _run(slot, backups, path_prefix=bindir)

    assert result.returncode != 0
    assert "backup FAILED" in result.stderr
    assert "not a regular file in archive" in result.stderr
    assert "backup ok" not in result.stdout
    assert _archives(backups) == []
