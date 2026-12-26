"""scripts/backup_pg.sh with a stand-in ``docker`` on PATH (POSIX only).

The stand-in records its arguments and stdin, so the tests can check that
the password never reaches an argument, the dump is 0600 from the start in
a 0700 directory, a failed dump leaves nothing behind, and a directory that
is not owner-only 0700 is refused before anything is written.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from tests.pg_password_cases import MALFORMED_PASSWORD_FILES

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backup_pg.sh"
pytestmark = pytest.mark.skipif(
    os.name != "posix" or shutil.which("bash") is None, reason="POSIX shell script"
)

FAKE_DOCKER = """#!/usr/bin/env bash
printf '%s\\n' "$@" > "$FAKE_LOG/args"
cat > "$FAKE_LOG/stdin"
# Mode of the file our stdout was opened on, while the dump is being written.
m="$(stat -L -c %a "/proc/$$/fd/1")"
printf '%s\n' "$m" > "$FAKE_LOG/outmode"
if [ "${FAKE_FAIL:-0}" = 1 ]; then printf 'partial'; exit 3; fi
printf 'PGDMP-fake'
"""


def _setup(tmp_path: Path, dir_mode: int = 0o700):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    log = tmp_path / "log"
    log.mkdir()
    out = tmp_path / "backups"
    out.mkdir()
    out.chmod(dir_mode)
    pw = tmp_path / "pw"
    pw.write_text("hunter2-secret\n")
    pw.chmod(0o600)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_LOG": str(log)}
    return out, pw, log, env


def _run(out, pw, env):
    return subprocess.run(
        ["bash", str(SCRIPT), str(out), str(pw)], env=env, capture_output=True, text=True
    )


def test_success_writes_one_0600_dump_and_keeps_password_out_of_args(tmp_path):
    out, pw, log, env = _setup(tmp_path)
    r = _run(out, pw, env)
    assert r.returncode == 0, r.stderr
    files = list(out.iterdir())
    assert len(files) == 1 and files[0].name.startswith("prismind-")
    assert files[0].read_bytes() == b"PGDMP-fake"
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert "hunter2-secret" not in (log / "args").read_text()
    assert "hunter2-secret" not in r.stdout + r.stderr
    assert (log / "stdin").read_text() == "hunter2-secret\n"
    assert "-Fc" in (log / "args").read_text()
    # The temporary file was already 0600 while pg_dump was writing to it.
    assert (log / "outmode").read_text().strip() == "600"


def test_existing_directory_at_the_final_name_is_not_entered(tmp_path):
    out, pw, log, env = _setup(tmp_path)
    bindir = tmp_path / "bin"
    (bindir / "date").write_text("#!/usr/bin/env bash\necho 20260101-000000\n")
    (bindir / "date").chmod(0o755)
    (out / "prismind-20260101-000000.dump").mkdir()
    r = _run(out, pw, env)
    assert r.returncode == 1
    assert list((out / "prismind-20260101-000000.dump").iterdir()) == []
    assert [p.name for p in out.iterdir()] == ["prismind-20260101-000000.dump"]


def test_symlinked_password_file_is_refused(tmp_path):
    out, pw, log, env = _setup(tmp_path)
    link = tmp_path / "pwlink"
    link.symlink_to(pw)
    r = _run(out, link, env)
    assert r.returncode == 1
    assert not (log / "args").exists()
    assert list(out.iterdir()) == []


def test_failed_dump_leaves_nothing(tmp_path):
    out, pw, log, env = _setup(tmp_path)
    env["FAKE_FAIL"] = "1"
    r = _run(out, pw, env)
    assert r.returncode == 1
    assert list(out.iterdir()) == []


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o711])
def test_dir_not_0700_is_refused_before_writing(tmp_path, mode):
    out, pw, log, env = _setup(tmp_path, dir_mode=mode)
    r = _run(out, pw, env)
    assert r.returncode == 1
    assert list(out.iterdir()) == []
    assert not (log / "args").exists()


def test_symlinked_dir_is_refused(tmp_path):
    out, pw, log, env = _setup(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(out)
    r = _run(link, pw, env)
    assert r.returncode == 1
    assert not (log / "args").exists()


def test_password_file_mode_outside_0600_is_refused(tmp_path):
    out, pw, log, env = _setup(tmp_path)
    pw.chmod(0o644)
    r = _run(out, pw, env)
    assert r.returncode == 1
    assert not (log / "args").exists()


def test_nothing_is_deleted_by_age(tmp_path):
    out, pw, log, env = _setup(tmp_path)
    old = out / "prismind-20000101-000000.dump"
    old.write_bytes(b"old")
    os.utime(old, (0, 0))
    assert _run(out, pw, env).returncode == 0
    assert old.exists()


def test_trailing_slash_dir_is_refused(tmp_path):
    out, pw, log, env = _setup(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(out)
    for given in (f"{link}/", f"{out}/"):
        r = subprocess.run(["bash", str(SCRIPT), given, str(pw)], env=env,
                           capture_output=True, text=True)
        assert r.returncode == 1
    assert not (log / "args").exists()
    assert list(out.iterdir()) == []


@pytest.mark.parametrize("requested", ["missing", "other"])
def test_inherited_pinned_flag_does_not_skip_selection(tmp_path, requested):
    # A caller-set BACKUP_PG_PINNED (the old re-entry flag) and a cwd that
    # would pass every check (ours, 0700) must not stand in for the
    # requested directory: the dump lands in the requested dir, or nowhere.
    out, pw, log, env = _setup(tmp_path)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    cwd.chmod(0o700)
    env["BACKUP_PG_PINNED"] = "1"
    target = tmp_path / "nope" if requested == "missing" else out
    r = subprocess.run(["bash", str(SCRIPT), str(target), str(pw)], env=env,
                       capture_output=True, text=True, cwd=cwd)
    assert list(cwd.iterdir()) == []
    if requested == "missing":
        assert r.returncode == 1
        assert not (log / "args").exists()
    else:
        assert r.returncode == 0, r.stderr
        assert len(list(out.iterdir())) == 1


# The same malformed password files the backend refuses
# (tests/test_postgres_backend.py::TestPasswordFile::test_bad_format_is_refused):
# one shared list, tests/pg_password_cases.py.
@pytest.mark.parametrize("content", list(MALFORMED_PASSWORD_FILES.values()),
                         ids=list(MALFORMED_PASSWORD_FILES))
def test_malformed_password_file_is_refused(tmp_path, content):
    out, pw, log, env = _setup(tmp_path)
    pw.write_bytes(content)
    r = _run(out, pw, env)
    assert r.returncode == 1
    assert not (log / "args").exists()
    assert list(out.iterdir()) == []


def test_long_single_line_password_is_read_whole(tmp_path):
    out, pw, log, env = _setup(tmp_path)
    pw.write_bytes(b"p" * 70000 + b"\n")
    assert _run(out, pw, env).returncode == 0
    assert (log / "stdin").read_bytes() == b"p" * 70000 + b"\n"
