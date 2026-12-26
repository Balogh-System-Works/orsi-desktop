"""Profile choices for recall from earlier conversations."""
from threading import RLock

_LIMIT = 10_000


class MemorySettings:
    """Shared by every thread of one profile. Unreadable choices keep memory off."""
    def __init__(self, store=None):
        self._store = store
        self._lock = RLock()
        self._closed = self.load_error = False
        self.enabled, self.any_folder, self.excluded = True, False, frozenset()
        if store is None:
            return
        try:
            saved = store.load()
        except (OSError, ValueError):
            saved = False
        if saved is None:
            return
        if (not isinstance(saved, dict) or set(saved) != {"version", "enabled", "any_folder", "excluded"}
                or type(saved["version"]) is not int or saved["version"] != 1
                or type(saved["enabled"]) is not bool or type(saved["any_folder"]) is not bool
                or not isinstance(saved["excluded"], list) or len(saved["excluded"]) > _LIMIT
                or not all(isinstance(item, str) and 0 < len(item) <= 128 for item in saved["excluded"])):
            self.load_error, self.enabled = True, False
            return
        self.enabled, self.any_folder = saved["enabled"], saved["any_folder"]
        self.excluded = frozenset(saved["excluded"])

    def select(self, *, enabled=None, any_folder=None):
        if any(value is not None and type(value) is not bool for value in (enabled, any_folder)):
            raise ValueError("Memory choices must be booleans.")
        with self._lock:
            self._save(self.enabled if enabled is None else enabled,
                       self.any_folder if any_folder is None else any_folder, self.excluded)

    def exclude(self, session_id, excluded):
        """Keep one conversation out of memory, in both directions, or allow it again."""
        if not isinstance(session_id, str) or not 0 < len(session_id) <= 128 or type(excluded) is not bool:
            raise ValueError("Select a saved conversation.")
        with self._lock:
            chosen = self.excluded | {session_id} if excluded else self.excluded - {session_id}
            if len(chosen) > _LIMIT:
                raise ValueError("Too many conversations are kept out of memory.")
            self._save(self.enabled, self.any_folder, chosen)

    def _save(self, enabled, any_folder, excluded):
        if self._closed:
            raise RuntimeError("Memory settings are closed.")
        if self.load_error:
            raise ValueError("The existing memory settings were preserved.")
        if self._store is not None:
            self._store.save({"version": 1, "enabled": enabled, "any_folder": any_folder, "excluded": sorted(excluded)})
        self.enabled, self.any_folder, self.excluded = enabled, any_folder, excluded

    def close(self):
        with self._lock:
            self._closed, self.enabled, self.excluded, self._store = True, False, frozenset(), None
