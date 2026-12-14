"""Tests for ``scripts/adr11_author_census.py``.

Thread T-prismind-adr11-resolver-remaining-paths, PR-A (msg-298 Obj-1-1,
1-2, 1-7, 1-8, 1-11; msg-302 Obj-3-2). Fixtures are a ``MockMemoryClient``
store; ``now`` is fixed so the 30-day column is deterministic.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from spirrow_prismind.integrations.memory_client import (
    Identity,
    MemoryBackend,
    MemoryEntry,
    SessionState,
)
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


# --- PR #47 gate round 1 (findings 1-5) -----------------------------------

IDENTITY_PREFIX = "prismind:identity:"


class TestUnreadable:
    """Finding 1: a listed record that cannot be read is counted, never dropped."""

    def test_clean_store_is_complete(self):
        c = _run(_store(identities=[("u", "Bohr")],
                        sessions=[dict(project="p", user="u", author="Bohr")]))
        assert c["complete"] is True
        assert all(sum(r.values()) == 0 for r in c["unreadable"].values())

    @pytest.mark.parametrize("value,reason", [
        ("{not json", "not_json"),
        ("[1, 2]", "not_object"),
        (["a"], "not_object"),
        ("", "empty"),
        (None, "empty"),
        ({"identity_name": "Bohr"}, "bad_record"),          # no user
        ({"user": "u", "identity_name": 7}, "bad_record"),  # wrong type
    ])
    def test_unreadable_identity_marks_report_incomplete(self, value, reason):
        # The malformed record would have been Bohr; the session that would
        # resolve to it is still reported unresolved, but the report says it
        # is incomplete instead of looking like a full census.
        store = _store(sessions=[dict(project="p", user="u", author="Bohr")])
        store.set(f"{IDENTITY_PREFIX}u:Bohr", value)
        c = _run(store)
        assert c["complete"] is False
        assert c["unreadable"]["identity"][reason] == 1
        assert sum(c["unreadable"]["identity"].values()) == 1
        assert _classes(c, "legacy")["unresolved"] == 1

    @pytest.mark.parametrize("ns,prefix", [
        ("legacy", "prismind:session:"),
        ("thread", "prismind:thread_session:"),
    ])
    def test_unreadable_session_is_counted_in_its_namespace(self, ns, prefix):
        store = _store(identities=[("u", "Bohr")],
                       sessions=[dict(project="p", user="u", author="Bohr")])
        store.set(f"{prefix}p:u:broken", "{oops")
        store.set(f"{prefix}p:u:typed", {"project": "p", "user": "u", "author": ["x"]})
        c = _run(store)
        assert c["complete"] is False
        assert c["unreadable"][ns]["not_json"] == 1
        assert c["unreadable"][ns]["bad_record"] == 1
        other = "thread" if ns == "legacy" else "legacy"
        assert sum(c["unreadable"][other].values()) == 0
        assert c["sessions"]["legacy"]["records"] == 1

    @pytest.mark.parametrize("ns,prefix", [
        ("legacy", "prismind:session:"),
        ("thread", "prismind:thread_session:"),
    ])
    @pytest.mark.parametrize("record", [
        {"author": "Bohr", "thread": "T-1"},                          # no project / user
        {"project": "p", "author": "Bohr", "thread": "T-1"},          # no user
        {"user": "u", "author": "Bohr", "thread": "T-1"},             # no project
        {"project": "", "user": "u", "author": "Bohr", "thread": "T-1"},
        {"project": "p", "user": None, "author": "Bohr", "thread": "T-1"},
        {"project": "p", "user": "u", "author": "Bohr", "thread": "T-1",
         "updated_at": 5},
        "{}",
        {},
    ])
    def test_session_partition_fields(self, ns, prefix, record):
        # In the legacy namespace a non-empty thread is rejected on its own
        # (test_legacy_record_must_not_carry_a_thread), so drop it there to
        # keep each fixture failing only for the field it is about.
        if ns == "legacy" and isinstance(record, dict):
            record = {k: v for k, v in record.items() if k != "thread"}
        store = _store()
        store.set(f"{prefix}p:u:x", record)
        c = _run(store)
        assert c["complete"] is False
        assert sum(c["unreadable"][ns].values()) == 1
        assert c["sessions"][ns]["records"] == 0

    @pytest.mark.parametrize("record", [
        {"author": "Bohr"},                                   # round-2 counterexample
        {"project": "p", "author": "Bohr"},                   # no user
        {"user": "u", "author": "Bohr"},                      # no project
        {"project": "", "user": "u", "author": "Bohr"},
        {"project": "p", "user": None, "author": "Bohr"},
        {"project": "p", "user": "u", "author": "Bohr", "updated_at": 5},
        {"project": "p", "user": "u", "author": 7},
    ])
    def test_legacy_bad_record_without_thread(self, record):
        # Isolated legacy fixtures: no thread key at all, so the only reason
        # to reject is the missing or mistyped field itself.
        assert "thread" not in record
        store = _store()
        store.set("prismind:session:p:u:x", record)
        c = _run(store)
        assert c["unreadable"]["legacy"]["bad_record"] == 1
        assert c["sessions"]["legacy"]["records"] == 0

    @pytest.mark.parametrize("record", [
        {"project": "p", "user": "u", "author": "Bohr"},             # thread missing
        {"project": "p", "user": "u", "author": "", "thread": "T-1"},  # author empty
    ])
    def test_thread_record_needs_thread_and_author(self, record):
        store = _store()
        store.set("prismind:thread_session:p:u:x", record)
        c = _run(store)
        assert c["unreadable"]["thread"]["bad_record"] == 1

    def test_legacy_record_must_not_carry_a_thread(self):
        store = _store()
        store.set("prismind:session:p:u:x",
                  {"project": "p", "user": "u", "author": "Bohr", "thread": "T-1"})
        assert _run(store)["unreadable"]["legacy"]["bad_record"] == 1

    @pytest.mark.parametrize("record", [
        {"project": "p", "user": "u"},                                 # default context
        {"project": "p", "user": "u", "author": "", "thread": None,
         "updated_at": None},
        {"project": "p", "user": "u", "author": "Bohr", "thread": ""},
    ])
    def test_legacy_optional_fields_may_be_absent_or_empty(self, record):
        store = _store()
        store.set("prismind:session:p:u:x", record)
        c = _run(store)
        assert c["complete"] is True
        assert c["sessions"]["legacy"]["records"] == 1

    def test_serialized_empty_identity_is_empty(self):
        store = _store()
        store.set(f"{IDENTITY_PREFIX}u:x", "{}")
        assert _run(store)["unreadable"]["identity"]["empty"] == 1

    def test_entry_missing_after_enumeration(self):
        class _Vanishing(MockMemoryClient):
            def get(self, key):
                return None if key.endswith(":gone") else super().get(key)

        store = _Vanishing()
        store._storage = _store(identities=[("u", "Bohr")])._storage
        store.set(f"{IDENTITY_PREFIX}u:gone", {"user": "u", "identity_name": "gone"})
        store.set("prismind:session:p:u:gone", {"project": "p", "user": "u", "author": "gone"})
        c = _run(store)
        assert c["complete"] is False
        assert c["unreadable"]["identity"]["missing"] == 1
        assert c["unreadable"]["legacy"]["missing"] == 1

    def test_markdown_flags_incomplete_report(self):
        store = _store()
        store.set(f"{IDENTITY_PREFIX}u:Bohr", "{bad")
        md = census_mod.render_markdown(_run(store))
        assert md.startswith("**INCOMPLETE")
        assert "| identity | 0 | 0 | 1 | 0 | 0 |" in md

    def test_complete_markdown_has_no_incomplete_banner(self):
        md = census_mod.render_markdown(_run(_store(identities=[("u", "Bohr")])))
        assert "INCOMPLETE" not in md


class TestRecency:
    """Finding 2: consistent time handling, future timestamps are unknown."""

    @staticmethod
    def _bucket_of(updated_at, now):
        store = _store(identities=[("u", "Bohr")],
                       sessions=[dict(project="p", user="u", author="Bohr",
                                      updated_at=updated_at)])
        exact = census_mod.run_census(census_mod.ReadOnlyStore(store), now=now)[
            "sessions"]["legacy"]["classes"]["exact"]
        return [b for b, n in exact.items() if n][0]

    def test_future_timestamp_is_unknown(self):
        assert self._bucket_of("2099-01-01T00:00:00", NOW) == "unknown"

    def test_exact_30_day_boundary_is_recent(self):
        assert self._bucket_of("2026-11-14T12:00:00", NOW) == "recent"
        assert self._bucket_of("2026-11-14T11:59:59", NOW) == "older"

    def test_same_instant_is_recent(self):
        assert self._bucket_of(NOW.isoformat(), NOW) == "recent"

    def test_aware_reference_time(self):
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        assert self._bucket_of("2026-12-10T00:00:00+00:00", now) == "recent"
        assert self._bucket_of("2026-11-14T12:00:00+00:00", now) == "recent"
        assert self._bucket_of("2026-11-14T11:59:59+00:00", now) == "older"
        assert self._bucket_of("2026-12-14T12:00:01+00:00", now) == "unknown"
        # A naive stamp is read as local time; 5 days is recent in any zone.
        assert self._bucket_of("2026-12-09T12:00:00", now) == "recent"

    def test_aware_timestamp_with_naive_reference_time(self):
        assert self._bucket_of("2026-12-10T00:00:00+09:00", NOW) == "recent"
        assert self._bucket_of("2099-01-01T00:00:00+00:00", NOW) == "unknown"

    def test_default_reference_time_is_now(self):
        store = _store(identities=[("u", "Bohr")],
                       sessions=[dict(project="p", user="u", author="Bohr",
                                      updated_at=datetime.now().isoformat())])
        exact = census_mod.run_census(census_mod.ReadOnlyStore(store))[
            "sessions"]["legacy"]["classes"]["exact"]
        assert exact["recent"] + exact["unknown"] == 1  # unknown only on clock skew


class TestMarkdownNames:
    """Finding 3: stored strings cannot break the report or lose spelling."""

    @pytest.mark.parametrize("name,expected", [
        ("Bohr", '\\"Bohr\\"'),
        (" bohr ", '\\"&nbsp;bohr&nbsp;\\"'),
        ("a  b", '\\"a&nbsp;&nbsp;b\\"'),
        ("alpha|beta", '\\"alpha\\|beta\\"'),
        ("a`b", '\\"a\\`b\\"'),
        ("x\ny", '\\"x\\\\ny\\"'),
        ("bohr_main", '\\"bohr\\_main\\"'),
        ("a b", '\\"a\\\\u00a0b\\"'),
        ("a​b", '\\"a\\\\u200bb\\"'),
        ("\U000e0001", '\\"\\\\U000e0001\\"'),
        ("\ue0001", '\\"\\\\ue0001\\"'),
        ('q"\\', '\\"q\\\\\\"\\\\\\\\\\"'),
        ("ボーア", '\\"ボーア\\"'),
    ])
    def test_md_name(self, name, expected):
        assert census_mod.md_name(name) == expected

    def test_distinct_names_render_distinctly(self):
        names = ["Bohr", " Bohr", "Bohr ", "Bohr  x", "Bohr x", "Bohr x", "Bohr\tx",
                 "\U000e0001", "\ue0001"]
        assert len({census_mod.md_name(n) for n in names}) == len(names)

    @staticmethod
    def _table_cells(line):
        # Split a GFM row on pipes that are not backslash-escaped.
        import re
        return re.split(r"(?<!\\)\|", line.strip())[1:-1]

    def test_unresolved_table_keeps_its_columns(self):
        store = _store(sessions=[
            dict(project="p", user="u", author="alpha|beta"),
            dict(project="q", user="u", author="a`b\nc"),
        ])
        md = census_mod.render_markdown(_run(store))
        section = md.split("### unresolved authors")[1]
        rows = [line for line in section.splitlines() if line.startswith("| legacy |")]
        assert len(rows) == 2
        assert any("alpha\\|beta" in r for r in rows)
        assert any("a\\`b\\\\nc" in r for r in rows)
        for line in rows:
            assert len(self._table_cells(line)) == 5
        assert "\n" not in "".join(rows)

    def test_spaced_identity_collision_keeps_spaces(self):
        md = census_mod.render_markdown(_run(_store(identities=[("u", "Bohr"), ("u", " bohr ")])))
        assert '\\"&nbsp;bohr&nbsp;\\"' in md
        assert "`" not in md.split("### sessions")[0]


class TestPseudonyms:
    """Finding 4: a generated label never equals a kept user name."""

    def test_pseudonym_skips_kept_name(self):
        store = _store(identities=[("alice", "Bohr"), ("alice", " bohr "),
                                   ("user#1", "Bohr"), ("user#1", "bohr ")])
        c = _run(store, keep_users=["user#1"])
        users = [d["user"] for d in c["identities"]["collision_detail"]]
        assert sorted(users) == ["user#1", "user#2"]

    def test_labels_are_unique_with_several_kept_names(self):
        users = ["a", "b", "c", "user#1", "user#3"]
        labels = census_mod._pseudonyms(users, {"user#1", "user#3"})
        assert labels["user#1"] == "user#1" and labels["user#3"] == "user#3"
        assert len(set(labels.values())) == len(users)
        assert {labels["a"], labels["b"], labels["c"]} == {"user#2", "user#4", "user#5"}


# Finding 5: the successful CLI path over each real backend constructor.

class _FakeBackend(MemoryBackend):
    """Interface-constrained double for Rest/McpMemoryBackend: same
    constructor keywords, the ``MemoryBackend`` abstract surface, and a
    write that fails the test."""

    instances: list["_FakeBackend"] = []
    storage: dict = {}

    def __init__(self, base_url: str = "", connect_timeout: float = 0.0):
        self.base_url = base_url
        self.connect_timeout = connect_timeout
        self.reads: list[str] = []
        self.closed = False
        _FakeBackend.instances.append(self)

    @property
    def is_available(self) -> bool:
        return True

    def get(self, key):
        self.reads.append("get")
        return self.storage.get(key)

    def list_keys(self, prefix=None):
        self.reads.append("list_keys")
        return [k for k in self.storage if not prefix or k.startswith(prefix)]

    def set(self, key, value):  # pragma: no cover - must not be reached
        raise AssertionError("census must not write")

    def delete(self, key):  # pragma: no cover - must not be reached
        raise AssertionError("census must not delete")

    def close(self):
        self.closed = True


class _RestDouble(_FakeBackend):
    pass


class _McpDouble(_FakeBackend):
    pass


@pytest.mark.parametrize("protocol,used,unused", [
    ("rest", _RestDouble, _McpDouble),
    ("mcp", _McpDouble, _RestDouble),
])
@pytest.mark.parametrize("fmt", ["markdown", "json"])
def test_main_success_over_backend(tmp_path, capsys, protocol, used, unused, fmt):
    import json as _json

    # No timestamp: the bucket is "unknown" whatever the real clock says
    # (main() uses the live clock; TestRecency covers bucket selection).
    seed = _store(identities=[("u", "Bohr")],
                  sessions=[dict(project="p", user="u", author="bohr_main",
                                 updated_at="")])
    _FakeBackend.instances = []
    _FakeBackend.storage = dict(seed._storage)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[services]\nmemory_server_url = "http://memory.test:1234"\n'
        f'memory_server_type = "{protocol}"\n',
        encoding="utf-8",
    )
    mc = "spirrow_prismind.integrations.memory_client"
    rest = used if protocol == "rest" else unused
    mcp = used if protocol == "mcp" else unused
    with patch(f"{mc}.RestMemoryBackend", rest), patch(f"{mc}.McpMemoryBackend", mcp), \
            patch(f"{mc}.MemoryClient", side_effect=AssertionError("no MemoryClient")):
        rc = census_mod.main(["--config", str(cfg), "--format", fmt])
    assert rc == 0
    [backend] = _FakeBackend.instances
    assert type(backend) is used
    assert (backend.base_url, backend.connect_timeout) == ("http://memory.test:1234", 3.0)
    assert set(backend.reads) == {"get", "list_keys"}
    assert backend.closed
    assert not hasattr(census_mod, "MemoryClient")
    out = capsys.readouterr().out
    if fmt == "json":
        c = _json.loads(out)
        assert c["complete"] is True
        assert c["sessions"]["legacy"]["classes"]["alias"] == {
            "recent": 0, "older": 0, "unknown": 1}
    else:
        assert "| alias | 0 | 0 | 1 |" in out


def test_main_exits_3_on_incomplete_census_after_printing(tmp_path, capsys):
    _FakeBackend.instances = []
    _FakeBackend.storage = {f"{IDENTITY_PREFIX}u:Bohr": MemoryEntry(key="k", value="{bad")}
    cfg = tmp_path / "config.toml"
    cfg.write_text("", encoding="utf-8")
    mc = "spirrow_prismind.integrations.memory_client"
    with patch(f"{mc}.RestMemoryBackend", _RestDouble):
        assert census_mod.main(["--config", str(cfg)]) == 3
    captured = capsys.readouterr()
    assert captured.out.startswith("**INCOMPLETE")
    assert "incomplete" in captured.err
    assert _FakeBackend.instances[0].closed
