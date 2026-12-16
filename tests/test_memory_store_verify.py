"""Tests for scripts/memory_store_verify.py (host-internal store comparison)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "memory_store_verify.py"
_spec = importlib.util.spec_from_file_location("memory_store_verify", SCRIPT)
verify = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = verify
_spec.loader.exec_module(verify)

try:
    import fcntl  # noqa: F401

    HAS_FCNTL = True
except ImportError:
    HAS_FCNTL = False

SECRET_KEY = "prismind:identity:secret-user:Secret-Name"
SECRET_VALUE = "secret-role-value"


def _store(path: Path, data) -> str:
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def _data(role=SECRET_VALUE):
    return {
        SECRET_KEY: {"value": {"roles": [role]}, "created_at": "c", "updated_at": "u"},
        "prismind:session:p:u": {"value": {"notes": "secret-notes"}},
    }


def _run(capsys, *argv) -> tuple[int, dict, str]:
    code = verify.main(list(argv))
    out = capsys.readouterr().out
    return code, json.loads(out), out


def test_identical_content_matches(tmp_path, capsys):
    a = _store(tmp_path / "a.json", _data())
    b = tmp_path / "b.json"
    b.write_text(json.dumps(_data(), indent=4), encoding="utf-8")  # same content, other bytes
    code, report, _ = _run(capsys, "--raw-store", "--store", a, "--baseline", str(b))
    assert code == 0
    assert report["match"] is True
    assert report["file_sha256_equal"] is False
    assert report["store"]["normalised_sha256"] == report["baseline"]["normalised_sha256"]


def test_same_keys_different_value_is_a_mismatch(tmp_path, capsys):
    a = _store(tmp_path / "a.json", _data())
    b = _store(tmp_path / "b.json", _data(role="other"))
    code, report, _ = _run(capsys, "--raw-store", "--store", a, "--baseline", b)
    assert code == 1
    assert report["match"] is False
    assert report["keys_with_different_content"] == 1
    assert report["keys_only_in_store"] == report["keys_only_in_baseline"] == 0


def test_key_sets_are_counted(tmp_path, capsys):
    data = _data()
    a = _store(tmp_path / "a.json", data)
    b = _store(tmp_path / "b.json", {SECRET_KEY: data[SECRET_KEY]})
    code, report, _ = _run(capsys, "--raw-store", "--store", a, "--baseline", b)
    assert code == 1
    assert (report["store"]["keys"], report["baseline"]["keys"]) == (2, 1)
    assert report["keys_only_in_store"] == 1


@pytest.mark.parametrize("content", ["[]", "null", "{broken"])
def test_malformed_side_exits_2(tmp_path, capsys, content):
    a = _store(tmp_path / "a.json", _data())
    b = tmp_path / "b.json"
    b.write_text(content, encoding="utf-8")
    code, report, _ = _run(capsys, "--raw-store", "--store", a, "--baseline", str(b))
    assert code == 2
    assert "error" in report


def test_missing_side_exits_2(tmp_path, capsys):
    a = _store(tmp_path / "a.json", _data())
    code, _, _ = _run(capsys, "--raw-store", "--store", a,
                      "--baseline", str(tmp_path / "absent.json"))
    assert code == 2


def test_output_never_contains_keys_or_values(tmp_path, capsys):
    a = _store(tmp_path / "a.json", _data())
    b = _store(tmp_path / "b.json", _data(role="other"))
    for argv in (["--raw-store", "--store", a, "--baseline", b],
                 ["--raw-store", "--store", a, "--baseline", a]):
        _, _, out = _run(capsys, *argv)
        for secret in ("secret", "Secret", "prismind:", "other", "roles"):
            assert secret not in out


@pytest.mark.skipif(not HAS_FCNTL, reason="reads through file mode, POSIX only; runs in Linux CI")
def test_store_read_through_memory_client(tmp_path, capsys):
    a = _store(tmp_path / "a.json", _data())
    Path(a).chmod(0o600)
    b = _store(tmp_path / "b.json", _data())
    code, report, _ = _run(capsys, "--store", a, "--baseline", b)
    assert code == 0
    assert report["store_read_via"] == "FileMemoryBackend"
    assert report["file_sha256_equal"] is True


@pytest.mark.parametrize("a, b", [(True, 1), (1, 1.0), (False, 0), ([1], [True])])
def test_type_changes_are_mismatches(tmp_path, capsys, a, b):
    sa = _store(tmp_path / "a.json", {"k": {"value": a}})
    sb = _store(tmp_path / "b.json", {"k": {"value": b}})
    code, report, _ = _run(capsys, "--raw-store", "--store", sa, "--baseline", sb)
    assert code == 1
    assert report["match"] is False
    assert report["keys_with_different_content"] == 1
    assert report["store"]["normalised_sha256"] != report["baseline"]["normalised_sha256"]


def test_lone_surrogate_store_exits_2_without_traceback(tmp_path, capsys):
    a = _store(tmp_path / "a.json", _data())
    b = tmp_path / "b.json"
    b.write_text('{"k": {"value": "\\ud800"}}', encoding="utf-8")
    code, report, _ = _run(capsys, "--raw-store", "--store", a, "--baseline", str(b))
    assert code == 2
    assert "surrogate" in report["error"]


DEEP = "[" * 100000 + "]" * 100000


def test_deeply_nested_store_exits_2(tmp_path, capsys):
    a = _store(tmp_path / "a.json", _data())
    b = tmp_path / "b.json"
    b.write_text('{"k": {"value": %s}}' % DEEP, encoding="utf-8")
    for argv in (["--raw-store", "--store", a, "--baseline", str(b)],
                 ["--raw-store", "--store", str(b), "--baseline", a]):
        code, report, _ = _run(capsys, *argv)
        assert code == 2
        assert "error" in report
