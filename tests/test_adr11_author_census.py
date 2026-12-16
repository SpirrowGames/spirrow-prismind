"""Tests for ``scripts/adr11_author_census.py``.

Thread T-prismind-adr11-resolver-remaining-paths, PR-A (msg-298 Obj-1-1,
1-2, 1-7, 1-8, 1-11; msg-302 Obj-3-2). Fixtures are a ``MockMemoryClient``
store; ``now`` is fixed so the 30-day column is deterministic.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import stat
import sys
from types import SimpleNamespace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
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
    def handler(request):
        if request.url.path == "/health":
            raise httpx.ConnectError("refused", request=request)
        raise AssertionError("must not read")  # pragma: no cover

    rc, out, err, backend = _main_over_http(tmp_path, capsys, handler)
    assert rc == 2
    assert out == ""
    assert "/health failed" in err
    assert backend.closed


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
    @pytest.mark.parametrize("record,reason", [
        ({"author": "Bohr", "thread": "T-1"}, "bad_record"),                  # no project / user
        ({"project": "p", "author": "Bohr", "thread": "T-1"}, "bad_record"),  # no user
        ({"user": "u", "author": "Bohr", "thread": "T-1"}, "bad_record"),     # no project
        ({"project": "", "user": "u", "author": "Bohr", "thread": "T-1"}, "bad_record"),
        ({"project": "p", "user": None, "author": "Bohr", "thread": "T-1"}, "bad_record"),
        ({"project": "p", "user": "u", "author": "Bohr", "thread": "T-1",
          "updated_at": 5}, "bad_record"),
        ({"project": "p", "user": "u", "author": 7, "thread": "T-1"}, "bad_record"),
        ("{}", "empty"),
        ({}, "empty"),
    ])
    def test_session_partition_fields(self, ns, prefix, record, reason):
        # In the legacy namespace a non-empty thread is rejected on its own
        # (test_legacy_record_must_not_carry_a_thread), so drop it there to
        # keep each fixture failing only for the field it is about; the
        # first case then is the round-2 counterexample {"author": "Bohr"}.
        if ns == "legacy" and isinstance(record, dict):
            record = {k: v for k, v in record.items() if k != "thread"}
            assert "thread" not in record
        store = _store()
        store.set(f"{prefix}p:u:x", record)
        c = _run(store)
        assert c["complete"] is False
        assert c["unreadable"][ns][reason] == 1
        assert sum(c["unreadable"][ns].values()) == 1
        assert c["sessions"][ns]["records"] == 0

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
        assert md.startswith("source: backend\ncomplete: false\n")
        assert "**INCOMPLETE" in md
        assert "| identity | 0 | 0 | 1 | 0 | 0 | 0 |" in md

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


# --- PR-A2 (msg-448 / msg-450 / msg-452): backend read fail-closed ------------
#
# The CLI path over HTTP: ``RestMemoryBackend`` is replaced by a double with
# the same constructor keywords whose ``_client`` is an ``httpx.Client`` on a
# ``MockTransport``, so ``StrictRestStore`` judges real ``httpx`` responses.
# The backend's own ``is_available`` / ``get`` / ``list_keys`` fail the test:
# the census must not use them (msg-450 Obj-1-5).

class _HttpBackend:
    instances: list["_HttpBackend"] = []
    handler = None

    def __init__(self, base_url: str = "", connect_timeout: float = 0.0):
        self.base_url = base_url.rstrip("/")
        self.connect_timeout = connect_timeout
        self.timeout = 10.0
        self._client = httpx.Client(transport=httpx.MockTransport(_HttpBackend.handler))
        self.closed = False
        _HttpBackend.instances.append(self)

    @property
    def is_available(self):  # pragma: no cover - must not be reached
        raise AssertionError("census must judge /health itself")

    def get(self, key):  # pragma: no cover - must not be reached
        raise AssertionError("census must not use the backend's get")

    def list_keys(self, prefix=None):  # pragma: no cover - must not be reached
        raise AssertionError("census must not use the backend's list_keys")

    def set(self, key, value):  # pragma: no cover - must not be reached
        raise AssertionError("census must not write")

    def close(self):
        self.closed = True
        self._client.close()


def _entry_body(entry):
    return {"value": entry.value, "created_at": entry.created_at,
            "updated_at": entry.updated_at}


def _serve(storage, *, health=200, listing=None, get=None, seen=None):
    """A memory-server handler over ``storage`` (key -> MemoryEntry).

    ``listing(prefix)`` / ``get(key)`` may return an ``httpx.Response`` or
    raise to override the normal answer; returning ``None`` keeps it.
    """
    def handler(request):
        path = request.url.path
        if seen is not None:
            seen.append(path)
        if path == "/health":
            return httpx.Response(health, json={"status": "ok"})
        if path == "/memory":
            prefix = request.url.params.get("prefix", "")
            if listing is not None:
                r = listing(prefix)
                if r is not None:
                    return r
            return httpx.Response(200, json={
                "keys": sorted(k for k in storage if k.startswith(prefix))})
        key = path[len("/memory/"):]
        if get is not None:
            r = get(key)
            if r is not None:
                return r
        if key not in storage:
            return httpx.Response(404)
        return httpx.Response(200, json=_entry_body(storage[key]))
    return handler


def _main_over_http(tmp_path, capsys, handler, *args, protocol="rest"):
    _HttpBackend.instances = []
    _HttpBackend.handler = handler
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[services]\nmemory_server_url = "http://memory.test:1234"\n'
        f'memory_server_type = "{protocol}"\n',
        encoding="utf-8",
    )
    mc = "spirrow_prismind.integrations.memory_client"
    with patch(f"{mc}.RestMemoryBackend", _HttpBackend), \
            patch(f"{mc}.McpMemoryBackend", side_effect=AssertionError("no MCP backend")), \
            patch(f"{mc}.MemoryClient", side_effect=AssertionError("no MemoryClient")):
        rc = census_mod.main(["--config", str(cfg), *args])
    captured = capsys.readouterr()
    backend = _HttpBackend.instances[0] if _HttpBackend.instances else None
    return rc, captured.out, captured.err, backend


def _seed():
    # No timestamp: the bucket is "unknown" whatever the real clock says.
    return dict(_store(identities=[("u", "Bohr")],
                       sessions=[dict(project="p", user="u", author="bohr_main",
                                      updated_at="")])._storage)


class TestStrictRest:
    @pytest.mark.parametrize("fmt", ["markdown", "json"])
    def test_success(self, tmp_path, capsys, fmt):
        seen: list[str] = []
        rc, out, _err, backend = _main_over_http(
            tmp_path, capsys, _serve(_seed(), seen=seen), "--format", fmt)
        assert rc == 0
        assert (backend.base_url, backend.connect_timeout) == ("http://memory.test:1234", 3.0)
        assert backend.closed
        assert seen[0] == "/health"
        if fmt == "json":
            c = json.loads(out)
            assert (c["source"], c["complete"]) == ("backend", True)
            assert "snapshot" not in c
            assert c["sessions"]["legacy"]["classes"]["alias"] == {
                "recent": 0, "older": 0, "unknown": 1}
        else:
            assert out.startswith("source: backend\ncomplete: true\n")
            assert "| alias | 0 | 0 | 1 |" in out

    @pytest.mark.parametrize("status", [404, 500, 302])
    def test_health_not_2xx_exits_2(self, tmp_path, capsys, status):
        seen: list[str] = []
        rc, out, err, backend = _main_over_http(
            tmp_path, capsys, _serve(_seed(), health=status, seen=seen))
        assert (rc, out) == (2, "")
        assert f"HTTP {status}" in err
        assert seen == ["/health"]
        assert backend.closed

    @pytest.mark.parametrize("listing,why", [
        # msg-401: /health answers, /memory is 404 on every prefix.
        (lambda p: httpx.Response(404), "HTTP 404"),
        (lambda p: httpx.Response(500), "HTTP 500"),
        (lambda p: httpx.Response(200, content=b"<html>"), "not JSON"),
        (lambda p: httpx.Response(200, json={"items": []}), "no 'keys'"),
        (lambda p: httpx.Response(200, json=["prismind:identity:x"]), "no 'keys'"),
        (lambda p: httpx.Response(200, json={"keys": "prismind:identity:x"}), "not a list"),
    ])
    def test_listing_failure_exits_2(self, tmp_path, capsys, listing, why):
        rc, out, err, _ = _main_over_http(tmp_path, capsys, _serve(_seed(), listing=listing))
        assert (rc, out) == (2, "")
        assert why in err

    # InvalidURL is not an HTTPError and takes no request= (round 4 Obj-4-1).
    @pytest.mark.parametrize("exc", [httpx.ReadTimeout, httpx.ConnectError, httpx.InvalidURL])
    @pytest.mark.parametrize("where", ["/health", "/memory"])
    def test_transport_failure_exits_2(self, tmp_path, capsys, exc, where):
        inner = _serve(_seed())

        def handler(request):
            if request.url.path == where:
                if exc is httpx.InvalidURL:
                    raise exc("boom")
                raise exc("boom", request=request)
            return inner(request)

        rc, out, err, backend = _main_over_http(tmp_path, capsys, handler)
        assert (rc, out) == (2, "")
        assert exc.__name__ in err
        assert backend.closed

    @pytest.mark.parametrize("keys,why", [
        (["prismind:identity:x", "prismind:identity:x"], "duplicate"),
        (["prismind:identity:x", None], "outside the prefix"),
        (["prismind:session:p:u:x"], "outside the prefix"),
    ])
    def test_bad_listing_exits_2(self, tmp_path, capsys, keys, why):
        def listing(prefix):
            if prefix == IDENTITY_PREFIX:
                return httpx.Response(200, json={"keys": keys})
            return None

        rc, out, err, _ = _main_over_http(tmp_path, capsys, _serve(_seed(), listing=listing))
        assert (rc, out) == (2, "")
        assert why in err
        with pytest.raises(census_mod.SourceError, match=why):
            census_mod.check_listing(keys, IDENTITY_PREFIX)

    @pytest.mark.parametrize("fmt", ["markdown", "json"])
    def test_empty_listing_is_complete(self, tmp_path, capsys, fmt):
        rc, out, _err, _ = _main_over_http(tmp_path, capsys, _serve({}), "--format", fmt)
        assert rc == 0
        if fmt == "json":
            c = json.loads(out)
            assert (c["source"], c["complete"]) == ("backend", True)
            assert c["identities"]["identities"] == 0
        else:
            assert out.startswith("source: backend\ncomplete: true\n")

    @pytest.mark.parametrize("answer,reason", [
        (lambda key: httpx.Response(500), "read_error"),
        (lambda key: httpx.Response(404), "missing"),
        (lambda key: httpx.Response(200, content=b"not json"), "read_error"),
        (lambda key: httpx.Response(200, json=["v"]), "read_error"),
        ("timeout", "read_error"),
        ("connect", "read_error"),
    ])
    @pytest.mark.parametrize("fmt", ["markdown", "json"])
    def test_get_failure_is_unreadable(self, tmp_path, capsys, answer, reason, fmt):
        storage = _seed()
        [ikey] = [k for k in storage if k.startswith(IDENTITY_PREFIX)]
        inner = _serve(storage)

        def handler(request):
            if request.url.path == f"/memory/{ikey}":
                if answer == "timeout":
                    raise httpx.ReadTimeout("slow", request=request)
                if answer == "connect":
                    raise httpx.ConnectError("gone", request=request)
                return answer(ikey)
            return inner(request)

        rc, out, err, _ = _main_over_http(tmp_path, capsys, handler, "--format", fmt)
        assert rc == 3
        assert "incomplete" in err
        if fmt == "json":
            c = json.loads(out)
            assert (c["source"], c["complete"]) == ("backend", False)
            assert c["unreadable"]["identity"][reason] == 1
            assert sum(c["unreadable"]["identity"].values()) == 1
        else:
            assert out.startswith("source: backend\ncomplete: false\n")
            assert "**INCOMPLETE" in out

    def test_mcp_config_exits_2_without_opening(self, tmp_path, capsys):
        rc, out, err, backend = _main_over_http(
            tmp_path, capsys, _serve(_seed()), protocol="mcp")
        assert (rc, out, backend) == (2, "", None)
        assert "mcp" in err

    def test_entry_shape_matches_rest_backend_get(self):
        # The census reads a get body the way RestMemoryBackend.get does,
        # and reuses that backend's client.
        from spirrow_prismind.integrations import memory_client as mc

        storage = _seed()
        with patch.object(mc.httpx, "get", return_value=httpx.Response(200)):
            rb = mc.RestMemoryBackend(base_url="http://memory.test:1234/")
        rb._client = httpx.Client(transport=httpx.MockTransport(_serve(storage)))
        try:
            strict = census_mod.StrictRestStore(rb)
            for key in storage:
                assert strict.get(key) == rb.get(key)
            assert strict.get("prismind:identity:nobody") is None
            assert strict.list_keys(IDENTITY_PREFIX) == rb.list_keys(IDENTITY_PREFIX)
        finally:
            rb.close()


# --- PR-A2: the fallback cache source ------------------------------------------

def _stat(size, mtime=1, ctime=1):
    return SimpleNamespace(st_size=size, st_mtime_ns=mtime, st_ctime_ns=ctime)


def _cache_bytes(storage):
    return json.dumps({k: _entry_body(e) for k, e in storage.items()},
                      ensure_ascii=False, indent=2).encode("utf-8")


class _Reads:
    """A ``read_once`` double returning scripted ``(bytes, before, after)``."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0

    def __call__(self, path):
        self.calls += 1
        return self.results.pop(0)


def _stable_read(data):
    return (data, _stat(len(data)), _stat(len(data)))


A = b'{"a": {"value": 1}}'
B = b'{"b": {"value": 2}, "c": {"value": 3}}'
UNSTABLE = [
    pytest.param(lambda d: (d, _stat(len(d)), _stat(len(d) + 1)), id="size"),
    pytest.param(lambda d: (d, _stat(len(d), mtime=1), _stat(len(d), mtime=2)), id="mtime_ns"),
    pytest.param(lambda d: (d, _stat(len(d), ctime=1), _stat(len(d), ctime=2)), id="ctime_ns"),
    pytest.param(lambda d: (d, _stat(len(d) + 5), _stat(len(d) + 5)), id="read_length"),
]


class TestFallbackRead:
    def test_stable_file_is_read_once(self):
        reads = _Reads(_stable_read(A))
        data, snap = census_mod.read_fallback_snapshot("f", read_once=reads, pause=0)
        assert reads.calls == 1
        assert data == {"a": {"value": 1}}
        assert snap == {"sha256": hashlib.sha256(A).hexdigest(), "size": len(A)}

    @pytest.mark.parametrize("unstable", UNSTABLE)
    def test_each_difference_is_detected_and_second_read_is_used(self, unstable):
        reads = _Reads(unstable(A), _stable_read(B))
        data, snap = census_mod.read_fallback_snapshot("f", read_once=reads, pause=0)
        assert reads.calls == 2
        assert data == json.loads(B)
        assert snap == {"sha256": hashlib.sha256(B).hexdigest(), "size": len(B)}

    @pytest.mark.parametrize("unstable", UNSTABLE)
    def test_two_unstable_reads_stop_without_a_third(self, unstable):
        reads = _Reads(unstable(A), unstable(B), _stable_read(A))
        with pytest.raises(census_mod.SourceError, match="changed during the read"):
            census_mod.read_fallback_snapshot("f", read_once=reads, pause=0)
        assert reads.calls == 2

    @pytest.mark.parametrize("bad,why", [
        (b'{"a": {"val', "not JSON"),
        (b"\xff\xfe", "not JSON"),
        (b"[1, 2]", "not a JSON object"),
    ])
    def test_undecodable_read_is_retried_once(self, bad, why):
        reads = _Reads(_stable_read(bad), _stable_read(A))
        data, _ = census_mod.read_fallback_snapshot("f", read_once=reads, pause=0)
        assert (reads.calls, data) == (2, {"a": {"value": 1}})
        reads = _Reads(_stable_read(bad), _stable_read(bad), _stable_read(A))
        with pytest.raises(census_mod.SourceError, match=why):
            census_mod.read_fallback_snapshot("f", read_once=reads, pause=0)
        assert reads.calls == 2

    def test_real_read_once_matches_file(self, tmp_path):
        f = tmp_path / "cache.json"
        f.write_bytes(B)
        data, before, after = census_mod._read_once(str(f))
        assert data == B
        assert census_mod._stable(data, before, after)


class TestFallbackSource:
    def _cache(self, tmp_path, storage, extra=None):
        """Write the cache with the real file-store writer
        (``FileMemoryBackend.set``; the former fallback cache has the same
        format), so a change to its format reds these tests; ``extra``
        malformed entries are then spliced into that file. The backend is
        built by its normal constructor; only the platform pieces (``fcntl``,
        owner/mode calls, the directory fsync) are stubbed so the writer also
        runs where they are missing -- the format is what these tests read."""
        from spirrow_prismind.integrations import memory_client as mc

        f = tmp_path / ".prismind_memory_cache.json"
        f.write_text("{}", encoding="utf-8")
        f.chmod(0o600)  # the file store accepts owner-only files only
        fake_fcntl = SimpleNamespace(LOCK_EX=2, flock=lambda fd, op: None)
        with patch.dict(sys.modules, {"fcntl": fake_fcntl}), \
                patch.object(mc.os, "fchown", lambda *a: None, create=True), \
                patch.object(mc.os, "fchmod", lambda *a: None, create=True), \
                patch.object(mc.FileMemoryBackend, "_fsync_dir",
                             staticmethod(lambda directory: None)):
            writer = mc.FileMemoryBackend(str(f))
            for k, e in storage.items():
                assert writer.set(k, e.value).success
        if extra:
            raw = json.loads(f.read_text(encoding="utf-8"))
            assert set(raw) == set(storage)
            f.write_text(json.dumps(raw | extra, ensure_ascii=False), encoding="utf-8")
        return f

    def _main(self, capsys, f, *args):
        with patch.object(census_mod, "_open_backend",
                          side_effect=AssertionError("no backend in fallback mode")):
            rc = census_mod.main(["--config", "does-not-exist.toml", "--source", "fallback",
                                  "--fallback-file", str(f), *args])
        captured = capsys.readouterr()
        return rc, captured.out, captured.err

    @pytest.mark.parametrize("fmt", ["markdown", "json"])
    def test_complete_fallback(self, tmp_path, capsys, fmt):
        f = self._cache(tmp_path, _seed())
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
        size = f.stat().st_size
        rc, out, _err = self._main(capsys, f, "--format", fmt)
        assert rc == 0
        assert str(tmp_path) not in out and "cache" not in out
        if fmt == "json":
            c = json.loads(out)
            assert (c["source"], c["complete"]) == ("fallback", True)
            assert c["complete_scope"] == "within source"
            assert c["snapshot"] == {"sha256": digest, "size": size}
            assert c["sessions"]["legacy"]["classes"]["alias"]["unknown"] == 1
        else:
            assert out.startswith(
                f"source: fallback\ncomplete: true\nsnapshot: sha256 {digest}, {size} bytes\n")
            assert "within source fallback only" in out
            assert "INCOMPLETE" not in out

    @pytest.mark.parametrize("fmt", ["markdown", "json"])
    def test_value_less_entry_is_incomplete(self, tmp_path, capsys, fmt):
        f = self._cache(tmp_path, _seed(),
                        extra={f"{IDENTITY_PREFIX}u:Einstein": {"created_at": ""}})
        rc, out, err = self._main(capsys, f, "--format", fmt)
        assert rc == 3
        assert "incomplete" in err
        if fmt == "json":
            c = json.loads(out)
            assert (c["source"], c["complete"]) == ("fallback", False)
            assert c["unreadable"]["identity"]["bad_record"] == 1
        else:
            assert out.startswith("source: fallback\ncomplete: false\n")
            assert "**INCOMPLETE" in out

    def test_entry_not_an_object_is_bad_record(self, tmp_path, capsys):
        f = self._cache(tmp_path, _seed(),
                        extra={"prismind:session:p:u:x": ["not", "an", "object"]})
        rc, out, _err = self._main(capsys, f, "--format", "json")
        assert rc == 3
        assert json.loads(out)["unreadable"]["legacy"]["bad_record"] == 1

    @pytest.mark.parametrize("content", [b'{"a": ', b"[]", b""])
    def test_undecodable_file_exits_2(self, tmp_path, capsys, content, monkeypatch):
        monkeypatch.setattr(census_mod.time, "sleep", lambda s: None)
        f = tmp_path / "cache.json"
        f.write_bytes(content)
        rc, out, err = self._main(capsys, f)
        assert (rc, out) == (2, "")
        assert "no census was produced" in err

    def test_missing_file_exits_2(self, tmp_path, capsys):
        rc, out, err = self._main(capsys, tmp_path / "absent.json")
        assert (rc, out) == (2, "")
        assert "unreadable" in err

    def test_fallback_file_is_required(self, capsys):
        with pytest.raises(SystemExit) as e:
            census_mod.main(["--source", "fallback"])
        assert e.value.code == 2

    def test_read_only_file_is_left_unchanged(self, tmp_path, capsys):
        f = self._cache(tmp_path, _seed())
        os.chmod(f, stat.S_IREAD)
        try:
            before = (f.read_bytes(), f.stat().st_mtime_ns)
            rc, _out, _err = self._main(capsys, f)
            assert rc == 0
            assert (f.read_bytes(), f.stat().st_mtime_ns) == before
        finally:
            os.chmod(f, stat.S_IREAD | stat.S_IWRITE)


# --- PR #52 gate round 1 ------------------------------------------------------

DEEP = b"[" * 100_000 + b"]" * 100_000
# One digit over the interpreter's active int/str conversion limit; the
# big_int cases are skipped when the limit is disabled (0).
_INT_LIMIT = sys.get_int_max_str_digits()
DIGITS = "1" * (_INT_LIMIT + 1)
_needs_int_limit = pytest.mark.skipif(_INT_LIMIT == 0, reason="int/str conversion limit disabled")
BIG_INT = b'{"a": {"value": ' + DIGITS.encode() + b"}}"
DUP_MEMBER = b'{"a": {"value": 1}, "a": {"value": 2}}'


class TestDecodeBoundaries:
    """Obj-1-2 / Obj-1-3: duplicate members, deep nesting and over-long
    integers fail through each boundary's own failure path."""

    @pytest.mark.parametrize("bad", [
        pytest.param(DUP_MEMBER, id="duplicate"), pytest.param(DEEP, id="deep"),
        pytest.param(BIG_INT, id="big_int", marks=_needs_int_limit)])
    def test_decode_source_raises_a_decode_error(self, bad):
        with pytest.raises(census_mod.DECODE_ERRORS):
            census_mod.decode_source(bad)

    @pytest.mark.parametrize("bad", [
        pytest.param(DUP_MEMBER, id="duplicate"), pytest.param(DEEP, id="deep"),
        pytest.param(BIG_INT, id="big_int", marks=_needs_int_limit)])
    def test_fallback_retries_then_stops(self, bad):
        reads = _Reads(_stable_read(bad), _stable_read(A))
        data, _ = census_mod.read_fallback_snapshot("f", read_once=reads, pause=0)
        assert (reads.calls, data) == (2, {"a": {"value": 1}})
        reads = _Reads(_stable_read(bad), _stable_read(bad))
        with pytest.raises(census_mod.SourceError, match="not JSON"):
            census_mod.read_fallback_snapshot("f", read_once=reads, pause=0)
        assert reads.calls == 2

    def test_fallback_duplicate_record_exits_2(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(census_mod.time, "sleep", lambda s: None)
        f = tmp_path / "c.json"
        f.write_bytes(b'{"prismind:identity:u:Bohr": {"value": {"user": "u", '
                      b'"identity_name": "Bohr"}}, "prismind:identity:u:Bohr": '
                      b'{"value": {"user": "u", "identity_name": "Einstein"}}}')
        rc = census_mod.main(["--source", "fallback", "--fallback-file", str(f)])
        captured = capsys.readouterr()
        assert (rc, captured.out) == (2, "")
        assert "duplicate" not in captured.out

    @pytest.mark.parametrize("body", [
        b'{"keys": ["prismind:identity:u:Bohr"], "keys": []}', DEEP,
    ], ids=["duplicate_keys_member", "deep"])
    def test_rest_listing_exits_2(self, tmp_path, capsys, body):
        def listing(prefix):
            if prefix == IDENTITY_PREFIX:
                return httpx.Response(200, content=body)
            return None

        rc, out, err, _ = _main_over_http(tmp_path, capsys, _serve(_seed(), listing=listing))
        assert (rc, out) == (2, "")
        assert "not JSON" in err

    @pytest.mark.parametrize("body", [
        pytest.param(b'{"value": {"user": "u"}, "value": {"user": "u", '
                     b'"identity_name": "Bohr"}}', id="duplicate"),
        pytest.param(DEEP, id="deep"),
        pytest.param(b'{"value": ' + DIGITS.encode() + b"}", id="big_int",
                     marks=_needs_int_limit),
    ])
    def test_rest_get_is_read_error(self, tmp_path, capsys, body):
        storage = _seed()
        [ikey] = [k for k in storage if k.startswith(IDENTITY_PREFIX)]
        rc, out, _err, _ = _main_over_http(
            tmp_path, capsys,
            _serve(storage, get=lambda k: httpx.Response(200, content=body)
                   if k == ikey else None),
            "--format", "json")
        assert rc == 3
        c = json.loads(out)
        assert c["complete"] is False
        assert c["unreadable"]["identity"]["read_error"] == 1

    @pytest.mark.parametrize("value", [
        pytest.param("[" * 100_000, id="deep"),
        pytest.param(DIGITS, id="big_int", marks=_needs_int_limit),
        # Round 2 Obj-2-1: a record stored as a JSON string is held to the
        # same duplicate-member rule as one stored as an object.
        pytest.param('{"user": "u", "identity_name": "Bohr", "identity_name": "Einstein"}',
                     id="duplicate"),
    ])
    def test_stored_string_value_is_not_json(self, value):
        store = _store()
        store.set(f"{IDENTITY_PREFIX}u:x", value)
        assert _run(store)["unreadable"]["identity"]["not_json"] == 1


@pytest.mark.parametrize("suffix", ["#2", "?2", "%23", "/2", "%2F2"])
def test_reserved_characters_read_their_own_record(tmp_path, capsys, suffix):
    # Obj-1-1: a key differing from another only by a reserved character
    # must not be sent as that other key's request.
    base = f"{IDENTITY_PREFIX}u:Bohr"
    storage = {
        base: MemoryEntry(key=base, value={"user": "u", "identity_name": "Bohr"}),
        base + suffix: MemoryEntry(key=base + suffix,
                                   value={"user": "u", "identity_name": "Einstein"}),
    }
    seen: list[str] = []

    def handler(request):
        seen.append(request.url.raw_path.decode("ascii"))
        return _serve(storage)(request)

    rc, out, _err, _ = _main_over_http(tmp_path, capsys, handler, "--format", "json")
    assert rc == 0
    c = json.loads(out)
    assert (c["complete"], c["identities"]["identities"]) == (True, 2)
    gets = [p for p in seen if p.startswith("/memory/")]
    assert len(gets) == len(set(gets)) == 2
    assert all("#" not in p and "?" not in p for p in gets)


@pytest.mark.parametrize("bad_key", [
    pytest.param(IDENTITY_PREFIX + "u:\ud800", id="unpaired_surrogate"),   # round 2 Obj-2-3
    pytest.param(IDENTITY_PREFIX + "a" * 70_000, id="oversized"),          # round 3 Obj-3-2
])
def test_unrequestable_listed_key_is_read_error(tmp_path, capsys, bad_key):
    # A listed key the request cannot be built for (the URL encoder cannot
    # represent it, or httpx refuses the URL) is read_error; the readable
    # sibling record is still counted.
    storage = _seed()

    def listing(prefix):
        if prefix == IDENTITY_PREFIX:
            keys = sorted(k for k in storage if k.startswith(prefix))
            body = json.dumps({"keys": keys + [bad_key]})
            return httpx.Response(200, content=body.encode("ascii"))
        return None

    rc, out, _err, _ = _main_over_http(
        tmp_path, capsys, _serve(storage, listing=listing), "--format", "json")
    assert rc == 3
    c = json.loads(out)
    assert c["complete"] is False
    assert c["unreadable"]["identity"]["read_error"] == 1
    assert c["identities"]["identities"] == 1
