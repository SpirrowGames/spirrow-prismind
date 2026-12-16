"""Compare a memory file store with a baseline copy, inside the host.

Used by the file-store migration (spirrow-prismind
T-prismind-memory-server-url-hits-mcp-proxy): before start-up, after the
new process is up and before it takes writes, and to compare the
pre-stop copy C0 with the post-stop file C1 or two diverged store files.

Both files are validated with the store's own rules (missing, unreadable,
not a JSON object, or an entry without ``value`` exits 2). Each side is
normalised to ``{key: {value, created_at, updated_at}}`` and serialised
as sorted, ASCII-escaped JSON; the two are equal exactly when those
serialisations are, so a changed type (``true`` vs ``1``, ``1`` vs ``1.0``)
is a mismatch
(``tests/test_memory_store_verify.py::test_type_changes_are_mismatches``).

The output never contains a key or a value: only whether the two match,
key counts, the count of keys that differ or exist on one side only, the
sha256 of each file's bytes and the sha256 of each normalised form
(``tests/test_memory_store_verify.py::test_output_never_contains_keys_or_values``).

``--store`` is read through ``FileMemoryBackend`` (file mode), as a fresh
process of the new code reads it (POSIX only). With ``--raw-store`` it is
read as a plain file instead, which is what comparing C0 with C1 or two
diverged files needs.

Exit status: 0 match, 1 mismatch, 2 a file could not be read as a store.

    python scripts/memory_store_verify.py --store /abs/store.json --baseline /abs/C1.json
    python scripts/memory_store_verify.py --raw-store --store C1.json --baseline C0.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from spirrow_prismind.integrations.memory_client import (
    FileMemoryBackend,
    MemoryBackendError,
    load_store_file,
)

EXIT_MATCH = 0
EXIT_MISMATCH = 1
EXIT_UNREADABLE = 2

Store = dict[str, dict[str, Any]]


def _normalise(data: Store) -> Store:
    return {
        k: {
            "value": e["value"],
            "created_at": e.get("created_at", ""),
            "updated_at": e.get("updated_at", ""),
        }
        for k, e in data.items()
    }


def _canonical(node: Any) -> str:
    """Sorted, ASCII-escaped JSON: equal exactly when the JSON is equal, so
    ``true`` vs ``1`` and ``1`` vs ``1.0`` differ (Python ``==`` would not)."""
    return json.dumps(node, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _read_raw(path: str) -> tuple[bytes, Store]:
    raw, data = load_store_file(Path(path))
    return raw, _normalise(data)


def _read_via_backend(path: str) -> tuple[bytes, Store]:
    """Open the store with ``FileMemoryBackend`` -- the backend
    ``MemoryClient(protocol="file")`` builds, with the same open-time checks
    -- as a fresh process of the new code does, and take one validated
    snapshot from it (``FileMemoryBackend.snapshot``)."""
    backend = FileMemoryBackend(path)
    try:
        raw, data = backend.snapshot()
        return raw, _normalise(data)
    finally:
        backend.close()


def compare(store: str, baseline: str, raw_store: bool) -> tuple[int, dict[str, Any]]:
    try:
        s_raw, s = _read_raw(store) if raw_store else _read_via_backend(store)
        b_raw, b = _read_raw(baseline)
        s_canon = {k: _canonical(v) for k, v in s.items()}
        b_canon = {k: _canonical(v) for k, v in b.items()}
        s_all, b_all = _canonical(s), _canonical(b)
    except (MemoryBackendError, OSError, ValueError, RecursionError) as e:
        return EXIT_UNREADABLE, {"error": f"{type(e).__name__}: {e}"}
    s_sha = hashlib.sha256(s_raw).hexdigest()
    b_sha = hashlib.sha256(b_raw).hexdigest()
    both = s_canon.keys() & b_canon.keys()
    report = {
        "match": s_all == b_all,
        "store": {"keys": len(s), "file_sha256": s_sha,
                  "normalised_sha256": hashlib.sha256(s_all.encode("ascii")).hexdigest()},
        "baseline": {"keys": len(b), "file_sha256": b_sha,
                     "normalised_sha256": hashlib.sha256(b_all.encode("ascii")).hexdigest()},
        "file_sha256_equal": s_sha == b_sha,
        "keys_only_in_store": len(s_canon.keys() - b_canon.keys()),
        "keys_only_in_baseline": len(b_canon.keys() - s_canon.keys()),
        "keys_with_different_content": sum(1 for k in both if s_canon[k] != b_canon[k]),
        "store_read_via": "raw" if raw_store else "FileMemoryBackend",
    }
    return (EXIT_MATCH if report["match"] else EXIT_MISMATCH), report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--store", required=True, help="store file (absolute path)")
    parser.add_argument("--baseline", required=True, help="baseline copy to compare with")
    parser.add_argument("--raw-store", action="store_true",
                        help="read --store as a plain file, not through FileMemoryBackend")
    args = parser.parse_args(argv)
    status, report = compare(args.store, args.baseline, args.raw_store)
    print(json.dumps(report, indent=2))
    return status


if __name__ == "__main__":
    sys.exit(main())
