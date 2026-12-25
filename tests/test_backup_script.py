"""scripts/backup.sh against the production slot layout.

On a production slot the five state files are symlinks into ../shared/.
The script once archived the links instead of the files (tar without -h)
and still reported "backup ok". These tests build that layout in a temp
directory and check that:

- the archive holds the files' contents;
- a broken, empty or non-regular item fails the run before tar is called;
- the post-write archive check rejects a link, a duplicate, a missing item
  and a zero-byte member;
- a failed run never removes another run's archive.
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


def _is_gnu_tar(tar: str | None) -> bool:
    # The script parses GNU tar's verbose listing by field position; BSD
    # tar's differs, so a tar that is not GNU tar is a skip, not a run.
    if tar is None:
        return False
    try:
        out = subprocess.run([tar, "--version"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return "GNU tar" in out.stdout


pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX bash, GNU tar and symlinks"),
    pytest.mark.skipif(BASH is None, reason="bash not available"),
    pytest.mark.skipif(not _is_gnu_tar(TAR), reason="GNU tar not available"),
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


def _run(slot: Path, backups: Path, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ, REPO_DIR=str(slot), BACKUP_DIR=str(backups))
    env.update(env_extra or {})
    return subprocess.run([BASH, str(SCRIPT)], env=env, capture_output=True, text=True)


def _archives(backups: Path) -> list[Path]:
    return sorted(backups.glob("prismind-state-*.tar.gz")) if backups.exists() else []


def _leftovers(backups: Path) -> list[str]:
    """Every entry in BACKUP_DIR, temporary files included."""
    return sorted(p.name for p in backups.iterdir()) if backups.exists() else []


def _tar_wrapper(tmp_path: Path) -> dict:
    """A `tar` first on PATH that, on create only, writes a malformed
    archive chosen by BACKUP_TEST_MODE; listing goes to the real GNU tar.

    Create is called as: -czhf <out> -C <repo> <items...>
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    wrapper = bindir / "tar"
    wrapper.write_text(
        "#!/bin/bash\n"
        f'REAL="{TAR}"\n'
        'if [[ "$1" != -czhf ]]; then exec "$REAL" "$@"; fi\n'
        'out=$2; repo=$4; shift 4; items=("$@")\n'
        'case "$BACKUP_TEST_MODE" in\n'
        '  links)     exec "$REAL" -czf "$out" -C "$repo" "${items[@]}" ;;\n'
        '  duplicate) exec "$REAL" -czhf "$out" -C "$repo" "${items[@]}" "${items[0]}" ;;\n'
        '  missing)   exec "$REAL" -czhf "$out" -C "$repo" "${items[@]:1}" ;;\n'
        '  zero)\n'
        '    stage=$(mktemp -d)\n'
        '    for i in "${items[@]}"; do cp -L -- "$repo/$i" "$stage/$i"; done\n'
        '    : > "$stage/token.json"\n'
        '    "$REAL" -czf "$out" -C "$stage" "${items[@]}"; rc=$?\n'
        '    rm -rf -- "$stage"; exit $rc ;;\n'
        '  *) echo "unknown BACKUP_TEST_MODE" >&2; exit 2 ;;\n'
        'esac\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}


def test_symlinked_items_are_archived_as_file_contents(tmp_path):
    shared, slot, backups = _slot(tmp_path)

    result = _run(slot, backups)

    assert result.returncode == 0, result.stderr
    assert "backup ok" in result.stdout
    assert "5 items" in result.stdout
    [archive] = _archives(backups)
    assert _leftovers(backups) == [archive.name]  # no temporary file left
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    assert stat.S_IMODE(backups.stat().st_mode) == 0o700
    with tarfile.open(archive, "r:gz") as tf:
        members = tf.getmembers()
        # The full list, not a set or dict: a duplicate must show here.
        assert sorted(m.name for m in members) == sorted(ITEMS)
        for member in members:
            assert member.isreg(), f"{member.name} archived as type {member.type!r}, not a regular file"
            assert member.size > 0
            assert tf.extractfile(member).read() == (shared / member.name).read_bytes()


@pytest.mark.parametrize(
    ("breakage", "expected"),
    [
        ("dangling_token_link", "token.json missing"),
        ("empty_item", "config.toml empty"),
        ("directory_target", "credentials.json not a regular file"),
    ],
)
def test_broken_item_fails_before_archiving(tmp_path, breakage, expected):
    shared, slot, backups = _slot(tmp_path)
    if breakage == "dangling_token_link":
        (shared / "token.json").unlink()
    elif breakage == "empty_item":
        (shared / "config.toml").write_bytes(b"")
    else:
        # A link to a non-empty directory: tar -h would recurse into it.
        (shared / "credentials.json").unlink()
        (shared / "credentials.json").mkdir()
        (shared / "credentials.json" / "inner.json").write_text("{}", encoding="utf-8")

    result = _run(slot, backups)

    assert result.returncode != 0
    assert f"backup FAILED: {expected}" in result.stderr
    assert "backup ok" not in result.stdout
    assert _leftovers(backups) == []


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("links", "config.toml not a regular file in archive"),
        ("duplicate", "config.toml appears 2 times in archive"),
        ("missing", "config.toml appears 0 times in archive"),
        ("zero", "token.json empty in archive"),
    ],
)
def test_archive_check_rejects_malformed_archive(tmp_path, mode, expected):
    """Past the pre-check: tar writes a bad archive (the original bug is
    `links`), and the listing check must fail the run and leave nothing."""
    _shared, slot, backups = _slot(tmp_path)
    env = _tar_wrapper(tmp_path)
    env["BACKUP_TEST_MODE"] = mode

    result = _run(slot, backups, env)

    assert result.returncode != 0
    assert f"backup FAILED: {expected}" in result.stderr
    assert "backup ok" not in result.stdout
    assert _leftovers(backups) == []


def test_failed_run_keeps_an_earlier_archive(tmp_path):
    """A failing run cleans up only its own temporary file, even when an
    archive from the same second already exists."""
    _shared, slot, backups = _slot(tmp_path)
    first = _run(slot, backups)
    assert first.returncode == 0, first.stderr
    [good] = _archives(backups)
    good_bytes = good.read_bytes()

    env = _tar_wrapper(tmp_path)
    env["BACKUP_TEST_MODE"] = "links"
    second = _run(slot, backups, env)

    assert second.returncode != 0
    assert _leftovers(backups) == [good.name]
    assert good.read_bytes() == good_bytes


def test_repeated_runs_publish_distinct_archives(tmp_path):
    _shared, slot, backups = _slot(tmp_path)

    results = [_run(slot, backups) for _ in range(3)]

    assert all(r.returncode == 0 for r in results), [r.stderr for r in results]
    assert len(_archives(backups)) == 3
