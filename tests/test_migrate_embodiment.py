"""Tests for the retired ``scripts/migrate_embodiment_to_null``.

The step (i) migration is finished and G1
(T-adr12-g1-identity-embodiment-removal) removed ``Identity.embodiment``,
so the script is now a stub. Pin that running it does nothing to the
memory store and reports failure, so nobody mistakes it for a live
migration.
"""

from __future__ import annotations

import runpy
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_embodiment_to_null.py"


def test_retired_script_exits_without_touching_the_store(capsys):
    with patch(
        "spirrow_prismind.integrations.memory_client.MemoryClient.__init__",
        side_effect=AssertionError("retired script must not open the memory store"),
    ):
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(SCRIPT), run_name="__main__")
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "retired" in err
    assert "Nothing was read or written" in err

