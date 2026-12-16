"""Compare a memory file store with a baseline copy, inside the host.

Used by the file-store migration (spirrow-prismind
T-prismind-memory-server-url-hits-mcp-proxy): before start-up, after the
new process is up and before it takes writes, and to compare the
pre-stop copy C0 with the post-stop file C1 or two diverged store files.

Both files are validated with the store's own rules (missing, unreadable,
not a JSON object, or an entry without ``value`` exits 2). Each side is
normalised to ``{key: {value, created_at, updated_at}}`` and serialised
with sorted keys; the two are equal exactly when those serialisations are.

The output never contains a key or a value: only whether the two match,
key counts, the count of keys that differ or exist on one side only, the
sha256 of each file's bytes and the sha256 of each normalised form
(``tests/test_memory_store_verify.py::test_output_never_contains_keys_or_values``).

``--store`` is read through ``MemoryClient`` in file mode, as a fresh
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
    MemoryBackendError,
    MemoryClient,
    read_store_file,
)

EXIT_MATCH = 0
EXIT_MISMATCH = 1
EXIT_UNREADABLE = 2


def _normalise_raw(data: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        k: {
            "value": e["value"],
            "created_at": e.get("created_at", ""),
            "updated_at": e.get("updated_at", ""),
        }
        for k, e in data.items()
    }


def _read_via_client(path: str) -> dict[str, dict[str, Any]]:
    client = MemoryClient(protocol="file", file_path=path)
    try:
        out: dict[str, dict[str, Any]] = {}
        for key in client.list_keys():
            entry = client.get(key)
            if entry is None:
                raise MemoryBackendError("a listed key could not be read back")
            out[key] = {
                "value": entry.value,
                "created_at": entry.created_at,
                "updated_at": entry.updated_at,
            }
        return out
    finally:
        client.close()


def _digest(data: dict[str, dict[str, Any]]) -> str:
    text = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _file_sha256(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def compare(store: str, baseline: str, raw_store: bool) -> tuple[int, dict[str, Any]]:
    try:
        if raw_store:
            s = _normalise_raw(read_store_file(Path(store)))
        else:
            s = _read_via_client(store)
        b = _normalise_raw(read_store_file(Path(baseline)))
        s_sha, b_sha = _file_sha256(store), _file_sha256(baseline)
    except (MemoryBackendError, OSError) as e:
        return EXIT_UNREADABLE, {"error": f"{type(e).__name__}: {e}"}
    both = s.keys() & b.keys()
    report = {
        "match": s == b,
        "store": {"keys": len(s), "file_sha256": s_sha, "normalised_sha256": _digest(s)},
        "baseline": {"keys": len(b), "file_sha256": b_sha, "normalised_sha256": _digest(b)},
        "file_sha256_equal": s_sha == b_sha,
        "keys_only_in_store": len(s.keys() - b.keys()),
        "keys_only_in_baseline": len(b.keys() - s.keys()),
        "keys_with_different_content": sum(1 for k in both if s[k] != b[k]),
        "store_read_via": "raw" if raw_store else "MemoryClient(file)",
    }
    return (EXIT_MATCH if report["match"] else EXIT_MISMATCH), report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--store", required=True, help="store file (absolute path)")
    parser.add_argument("--baseline", required=True, help="baseline copy to compare with")
    parser.add_argument("--raw-store", action="store_true",
                        help="read --store as a plain file, not through MemoryClient")
    args = parser.parse_args(argv)
    status, report = compare(args.store, args.baseline, args.raw_store)
    print(json.dumps(report, indent=2))
    return status


if __name__ == "__main__":
    sys.exit(main())
