"""Unit tests for ``spirrow_prismind.partition_resolver`` (ADR-2026-05-29-11).

Design: T-prismind-session-thread-partition msg-199 P6 / msg-201 §1.
"""

import pytest

from spirrow_prismind.integrations.memory_client import Identity
from spirrow_prismind.partition_resolver import (
    EXPLICIT_ALIASES,
    PartitionNotFoundError,
    normalize_author,
    resolve_partition,
)
from tests.mocks import MockMemoryClient

USER = "sgadmin"


def _memory(*names, user=USER):
    m = MockMemoryClient()
    for n in names:
        m.save_identity(Identity(identity_name=n, user=user, independence_class="main-chain"))
    return m


class TestNormalizeAuthor:
    @pytest.mark.parametrize("raw,expected", [
        ("Bohr", "bohr"),
        ("BOHR", "bohr"),
        ("  Bohr  ", "bohr"),
        ("bohr_main", "bohr-main"),
        ("bohr - main", "bohr-main"),
        ("Bohr__Main", "bohr-main"),
        ("", ""),
    ])
    def test_normal_form(self, raw, expected):
        assert normalize_author(raw) == expected

    def test_idempotent(self):
        for raw in ("Bohr", "bohr_main", " A b-C "):
            once = normalize_author(raw)
            assert normalize_author(once) == once

    def test_typos_are_not_absorbed(self):
        assert normalize_author("Bhor") != normalize_author("Bohr")


class TestResolvePartition:
    @pytest.mark.parametrize("spelling", ["bohr", "BOHR", " Bohr ", "Bohr"])
    def test_spellings_resolve_to_the_registered_name(self, spelling):
        assert resolve_partition(_memory("Bohr", "Einstein"), USER, spelling) == "Bohr"

    def test_unknown_author_raises_with_candidates(self):
        with pytest.raises(PartitionNotFoundError) as ei:
            resolve_partition(_memory("Bohr", "Einstein"), USER, "nobody")
        assert ei.value.candidates == ["Bohr", "Einstein"]
        assert ei.value.collisions == []

    def test_no_identities_raises(self):
        with pytest.raises(PartitionNotFoundError) as ei:
            resolve_partition(_memory(), USER, "Bohr")
        assert ei.value.candidates == []

    def test_other_users_identities_are_not_candidates(self):
        with pytest.raises(PartitionNotFoundError):
            resolve_partition(_memory("Bohr", user="someone-else"), USER, "Bohr")

    def test_two_identities_with_one_normal_form_are_refused(self):
        with pytest.raises(PartitionNotFoundError) as ei:
            resolve_partition(_memory("Bohr", "bohr"), USER, "Bohr")
        assert ei.value.collisions == ["Bohr", "bohr"]

    def test_explicit_alias_resolves_when_target_is_registered(self):
        assert EXPLICIT_ALIASES == {"bohr-main": "Bohr"}
        assert resolve_partition(_memory("Bohr"), USER, "bohr_main") == "Bohr"
        assert resolve_partition(_memory("Bohr"), USER, "BOHR-MAIN") == "Bohr"

    def test_alias_with_unregistered_target_is_refused(self):
        with pytest.raises(PartitionNotFoundError) as ei:
            resolve_partition(_memory("Einstein"), USER, "bohr_main")
        assert ei.value.collisions == []

    def test_alias_colliding_with_a_registered_identity_is_refused(self):
        with pytest.raises(PartitionNotFoundError) as ei:
            resolve_partition(_memory("Bohr", "bohr-main"), USER, "bohr_main")
        assert ei.value.collisions == ["Bohr", "bohr-main"]

    def test_no_suffix_rule_for_other_personas(self):
        with pytest.raises(PartitionNotFoundError):
            resolve_partition(_memory("Einstein"), USER, "einstein_main")

    def test_sole_registered_identity_matching_a_dead_alias_resolves(self):
        # PR #38 gate round 1: Bohr is not registered, so the alias is dead
        # and the sole registered bohr-main is not ambiguous.
        for spelling in ("bohr-main", "bohr_main", "BOHR MAIN"):
            assert resolve_partition(_memory("bohr-main"), USER, spelling) == "bohr-main"
