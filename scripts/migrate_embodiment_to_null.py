"""RETIRED: ADR-2026-05-29-12 step (i) migration (null-update identity embodiment).

This one-shot script null-updated ``embodiment`` on identity records. Step
(i) is finished: the G0 read-only count on the production identity store
found 0 non-null values (spirrow-magickit T-adr12-step3-embodiment-column-drop
msg-2176). G1 (spirrow-prismind T-adr12-g1-identity-embodiment-removal)
removed the ``embodiment`` field from ``Identity``, so the old migration
can no longer run.

Running this file now does nothing: it prints that it is retired and exits
with status 2. It never opens the memory store and never writes (pinned by
``tests/test_migrate_embodiment.py::test_retired_script_exits_without_touching_the_store``).
The file is kept rather than deleted only because the G1 implementer may
not delete files; removing it later is safe (history keeps the old version).
"""

from __future__ import annotations

import sys

RETIRED_MESSAGE = (
    "migrate_embodiment_to_null is retired: identity.embodiment was removed in "
    "G1 (ADR-2026-05-29-12 step (iii)). Nothing was read or written."
)


def main() -> int:
    print(RETIRED_MESSAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
