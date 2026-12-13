"""Tests for ``scripts/adr11_author_census.py``.

Thread T-prismind-adr11-resolver-remaining-paths, PR-A (msg-298 Obj-1-1,
1-2, 1-7, 1-8, 1-11; msg-302 Obj-3-2). Fixtures are a ``MockMemoryClient``
store; ``now`` is fixed so the 30-day column is deterministic.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from spirrow_prismind.integrations.memory_client import Identity, SessionState
from tests.mocks import MockMemoryClient

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "adr11_author_census.py"
_spec = importlib.util.spec_from_file_location("adr11_author_census", SCRIPT)
census_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = census_mod  # dataclasses resolve the module by name
_spec.loader.exec_module(census_mod)

NOW = datetime(2026, 12, 14, 12, 0, 0)
RECENT = "2026-12-10T00:00:00"
OLD = "2026-01-01T00:00:00"


def _store(identities=(), sessions=()):
    m = MockMemoryClient()
    for user, name in identities:
        m.save_identity(Identity(identity_name=name, user=user, independence_class="main-chain"))
    for kw in sessions:
        updated = kw.pop("updated_at", RECENT)
        state = SessionState(**kw)
        key = m._session_key(state.project, state.user, state.author, state.thread)
        state.updated_at = updated
        m.set(key, state.to_dict())
    return m


def _run(store, **kw):
    return census_mod.run_census(census_mod.ReadOnlyStore(store), now=NOW, **kw)


def _classes(c, ns):
    return {k: sum(v.values()) for k, v in c["sessions"][ns]["classes"].items()}


class TestSessionClasses:
    def test_each_class_is_counted(self):
        store = _store(
            identities=[("u", "Bohr"), ("u", "Einstein")],
            sessions=[
                dict(project="p", user="u", author="Bohr"),
                dict(project="p", user="u", author=" bohr "),
                dict(project="p", user="u", author="bohr_main"),
                dict(project="p", user="u", author="nobody"),
                dict(project="p", user="u", author=""),
            ],
        )
        c = _run(store)
        assert _classes(c, "legacy") == {
            "exact": 1, "normalized": 1, "alias": 1, "unresolved": 1, "collision": 0,
        }
        assert sum(c["sessions"]["legacy"]["default"].values()) == 1
        assert c["sessions"]["legacy"]["records"] == 5

    def test_collision_wins_over_exact_match(self):
        # Obj-1-2: Bohr matches exactly, but the identity set is ambiguous.
        store = _store(
            identities=[("u", "Bohr"), ("u", " bohr ")],
            sessions=[dict(project="p", user="u", author="Bohr")],
        )
        assert _classes(_run(store), "legacy")["collision"] == 1

    def test_legacy_and_thread_are_separate_tables(self):
        store = _store(
            identities=[("u", "Bohr")],
            sessions=[
                dict(project="p", user="u", author="Bohr"),
                dict(project="p", user="u", author="Bohr", thread="T-1"),
                dict(project="p", user="u", author="Bohr", thread="T-2"),
            ],
        )
        c = _run(store)
        assert c["sessions"]["legacy"]["records"] == 1
        assert c["sessions"]["thread"]["records"] == 2
        assert _classes(c, "thread")["exact"] == 2

    def test_other_users_identities_do_not_resolve(self):
        store = _store(
            identities=[("other", "Bohr")],
            sessions=[dict(project="p", user="u", author="Bohr")],
        )
        c = _run(store)
        assert _classes(c, "legacy")["unresolved"] == 1

    def test_recency_column(self):
        store = _store(
            identities=[("u", "Bohr")],
            sessions=[
                dict(project="p", user="u", author="Bohr", updated_at=RECENT),
                dict(project="q", user="u", author="Bohr", updated_at=OLD),
                dict(project="r", user="u", author="Bohr", updated_at=""),
            ],
        )
        exact = _run(store)["sessions"]["legacy"]["classes"]["exact"]
        assert exact == {"recent": 1, "older": 1, "unknown": 1}


class TestDuplicates:
    def test_alias_duplicate_is_caught_by_resolved_rule_only(self):
        # Obj-1-1: bohr_main and Bohr normalise differently; the alias joins them.
        store = _store(
            identities=[("u", "Bohr")],
            sessions=[
                dict(project="p", user="u", author="Bohr"),
                dict(project="p", user="u", author="bohr_main"),
            ],
        )
        c = _run(store)
        d = c["duplicates"]["legacy"]
        assert (d["normalized_groups"], d["resolved_groups"]) == (0, 1)
        assert c["duplicate_detail"] == [{
            "namespace": "legacy", "rule": "resolved",
            "authors": ["Bohr", "bohr_main"], "canonical": "Bohr", "partitions": 1,
        }]

    def test_normalized_duplicate_counts_under_both_rules(self):
        store = _store(
            identities=[("u", "Bohr")],
            sessions=[
                dict(project="p", user="u", author="Bohr"),
                dict(project="p", user="u", author="bohr"),
            ],
        )
        d = _run(store)["duplicates"]["legacy"]
        assert (d["normalized_groups"], d["resolved_groups"]) == (1, 1)

    def test_unresolved_normalized_duplicate_counts_under_rule_i_only(self):
        store = _store(
            sessions=[
                dict(project="p", user="u", author="Ghost"),
                dict(project="p", user="u", author="ghost"),
            ],
        )
        d = _run(store)["duplicates"]["legacy"]
        assert (d["normalized_groups"], d["resolved_groups"]) == (1, 0)

    @pytest.mark.parametrize("a,b", [
        (dict(thread="T-1"), dict(thread="T-2")),
        (dict(project="p"), dict(project="q")),
        (dict(user="u"), dict(user="v")),
    ])
    def test_other_partition_dimensions_are_not_duplicates(self, a, b):
        base = dict(project="p", user="u")
        store = _store(
            identities=[("u", "Bohr"), ("v", "Bohr")],
            sessions=[{**base, "author": "Bohr", **a}, {**base, "author": "bohr_main", **b}],
        )
        c = _run(store)
        for ns in ("legacy", "thread"):
            assert c["duplicates"][ns]["resolved_groups"] == 0
            assert c["duplicates"][ns]["normalized_groups"] == 0

    def test_legacy_and_thread_with_same_author_are_not_duplicates(self):
        store = _store(
            identities=[("u", "Bohr")],
            sessions=[
                dict(project="p", user="u", author="bohr_main"),
                dict(project="p", user="u", author="Bohr", thread="T-1"),
            ],
        )
        c = _run(store)
        assert c["duplicates"]["legacy"]["resolved_groups"] == 0
        assert c["duplicates"]["thread"]["resolved_groups"] == 0


class TestIdentitySet:
    def test_identity_collision_without_any_session(self):
        # Obj-1-2: no SessionState refers to " bohr ", the set is still checked.
        c = _run(_store(identities=[("u", "Bohr"), ("u", " bohr ")]))
        assert c["identities"]["collisions"] == {"normalized": 1, "alias": 0}
        assert c["identities"]["collision_detail"] == [
            {"user": "user#1", "key": "bohr", "names": [" bohr ", "Bohr"], "kind": "normalized"},
        ]

    def test_live_alias_clash_is_counted(self):
        c = _run(_store(identities=[("u", "Bohr"), ("u", "bohr-main")]))
        assert c["identities"]["collisions"] == {"normalized": 0, "alias": 1}

    def test_users_are_checked_apart(self):
        c = _run(_store(identities=[("u", "Bohr"), ("v", " bohr ")]))
        assert c["identities"]["collisions"] == {"normalized": 0, "alias": 0}
        assert (c["identities"]["users"], c["identities"]["identities"]) == (2, 2)


class TestOutputScope:
    def test_users_are_pseudonymised_unless_kept(self):
        store = _store(
            identities=[("alice", "Bohr"), ("alice", " bohr "),
                        ("sgadmin", "Bohr"), ("sgadmin", "bohr ")],
        )
        users = {d["user"] for d in _run(store, keep_users=["sgadmin"])["identities"]["collision_detail"]}
        assert users == {"user#1", "sgadmin"}

    def test_no_project_names_or_timestamps_in_output(self):
        store = _store(
            identities=[("u", "Bohr")],
            sessions=[dict(project="secret-project", user="u", author="nobody",
                           thread="T-x", notes="private notes")],
        )
        c = _run(store)
        text = repr(c) + census_mod.render_markdown(c)
        for leaked in ("secret-project", RECENT, "private notes", "T-x"):
            assert leaked not in text
        assert c["unresolved_authors"] == [
            {"namespace": "thread", "author": "nobody", "records": 1, "users": 1, "recent": 1},
        ]

    def test_markdown_renders(self):
        store = _store(identities=[("u", "Bohr")],
                       sessions=[dict(project="p", user="u", author="Bohr")])
        md = census_mod.render_markdown(_run(store))
        assert "### sessions: legacy (1 records)" in md
        assert "| exact | 1 | 0 | 0 |" in md


class _SpyStore(MockMemoryClient):
    def __init__(self, inner):
        super().__init__()
        self._storage = inner._storage
        self.calls: list[str] = []

    def get(self, key):
        self.calls.append("get")
        return super().get(key)

    def list_keys(self, prefix=None):
        self.calls.append("list_keys")
        return super().list_keys(prefix)

    def set(self, key, value):  # pragma: no cover - must not be reached
        raise AssertionError("census must not write")

    def delete(self, key):  # pragma: no cover - must not be reached
        raise AssertionError("census must not delete")


def test_census_reads_through_get_and_list_keys_only():
    inner = _store(
        identities=[("u", "Bohr")],
        sessions=[dict(project="p", user="u", author="bohr_main")],
    )
    spy = _SpyStore(inner)
    before = dict(spy._storage)
    _run(spy)
    assert set(spy.calls) == {"get", "list_keys"}
    assert spy._storage == before
    ro = census_mod.ReadOnlyStore(spy)
    assert [n for n in dir(ro) if not n.startswith("_")] == ["get", "list_keys"]


def test_main_exits_2_without_reading_when_server_unreachable(tmp_path, capsys):
    class _Down:
        is_available = False
        closed = False

        def get(self, key):  # pragma: no cover - must not be reached
            raise AssertionError("must not read")

        def list_keys(self, prefix=None):  # pragma: no cover - must not be reached
            raise AssertionError("must not read")

        def close(self):
            _Down.closed = True

    cfg = tmp_path / "config.toml"
    cfg.write_text("", encoding="utf-8")
    with patch.object(census_mod, "_open_backend", return_value=_Down()):
        assert census_mod.main(["--config", str(cfg)]) == 2
    assert _Down.closed
    assert "unreachable" in capsys.readouterr().err
