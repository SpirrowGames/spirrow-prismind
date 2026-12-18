"""Mock Memory client for testing."""

import copy
from datetime import datetime
from typing import Any, Optional

from spirrow_prismind.integrations.memory_client import (
    Identity,
    MemoryClient,
    MemoryEntry,
    MemoryOperationResult,
)


class MockMemoryClient(MemoryClient):
    """In-memory mock Memory client for testing.

    Stores data in memory without requiring an actual Memory server.

    Only the store primitives (get / set / delete / list_keys) and the
    identity operations are replaced. Session keys, session state, current
    project and the session listings are inherited from ``MemoryClient`` so
    tests exercise the real code against this store
    (``tests/test_session_thread_partition.py::TestT7MockInheritsSessionCode``).
    """

    def __init__(
        self,
        base_url: str = "http://localhost:8080",
        timeout: float = 10.0,
    ):
        # Don't call super().__init__() to avoid creating httpx client
        self.base_url = base_url
        self.timeout = timeout
        self._available = True  # Mock is always available

        # In-memory storage: key -> MemoryEntry
        self._storage: dict[str, MemoryEntry] = {}

    @property
    def is_available(self) -> bool:
        """Mock is always available."""
        return self._available

    def close(self):
        """No-op for mock client."""
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass

    # ===================
    # Basic Operations
    # ===================

    def get(self, key: str) -> Optional[MemoryEntry]:
        """Get a value by key."""
        return self._storage.get(key)

    def set(
        self,
        key: str,
        value: Any,
    ) -> MemoryOperationResult:
        """Set a value."""
        now = datetime.now().isoformat()

        existing = self._storage.get(key)
        created_at = existing.created_at if existing else now

        self._storage[key] = MemoryEntry(
            key=key,
            value=value,
            created_at=created_at,
            updated_at=now,
        )

        return MemoryOperationResult(
            success=True,
            key=key,
            message="Value set successfully",
        )

    def delete(self, key: str) -> MemoryOperationResult:
        """Delete a key."""
        if key in self._storage:
            del self._storage[key]
            return MemoryOperationResult(
                success=True,
                key=key,
                message="Key deleted successfully",
            )

        return MemoryOperationResult(
            success=True,  # Deleting non-existent key is still success
            key=key,
            message="Key deleted successfully",
        )

    def list_keys(self, prefix: Optional[str] = None) -> list[str]:
        """List all keys, optionally filtered by prefix."""
        if prefix:
            return [k for k in self._storage.keys() if k.startswith(prefix)]
        return list(self._storage.keys())

    # =======================
    # Identity Operations
    # =======================

    def _identity_key(self, user: str, identity_name: str) -> str:
        return f"prismind:identity:{user}:{identity_name}"

    def get_identity(self, user: str, identity_name: str) -> Optional[Identity]:
        if not user or not identity_name:
            return None
        entry = self.get(self._identity_key(user, identity_name))
        if entry is None or entry.value is None:
            return None
        return Identity.from_dict(entry.value)

    def save_identity(self, identity: Identity) -> MemoryOperationResult:
        if not identity.user or not identity.identity_name:
            return MemoryOperationResult(
                success=False, key="",
                message="identity.user and identity.identity_name are required",
            )
        now = datetime.now().isoformat()
        if not identity.created_at:
            existing = self.get_identity(identity.user, identity.identity_name)
            identity.created_at = existing.created_at if existing and existing.created_at else now
        identity.updated_at = now
        return self.set(self._identity_key(identity.user, identity.identity_name), identity.to_dict())

    def delete_identity(self, user: str, identity_name: str) -> MemoryOperationResult:
        return self.delete(self._identity_key(user, identity_name))

    def list_identities(self, user: str = "") -> list[Identity]:
        prefix = f"prismind:identity:{user}:" if user else "prismind:identity:"
        out: list[Identity] = []
        for key in self.list_keys(prefix):
            entry = self.get(key)
            if entry and entry.value:
                out.append(Identity.from_dict(entry.value))
        return out

    # =======================
    # Test Helpers
    # =======================

    def clear_all(self) -> None:
        """Clear all data (useful for test setup/teardown)."""
        self._storage.clear()

    def get_all_entries(self) -> dict[str, MemoryEntry]:
        """Get all entries (for test inspection)."""
        return dict(self._storage)

    def identity_snapshot(self) -> dict[str, Any]:
        """Every identity key, as a deep copy of the raw stored value.

        Raw, i.e. before ``Identity.from_dict``, so a lost unknown key or
        legacy ``embodiment`` shows as a difference.
        """
        return {
            k: copy.deepcopy(e.value)
            for k, e in self._storage.items()
            if k.startswith("prismind:identity:")
        }
