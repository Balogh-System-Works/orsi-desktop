"""Meaning vectors of recalled passages, kept beside the saved conversations.

A record holds only text digests and numbers, never the text. It is encrypted
like every other record of the profile and deleted together with its chat.
"""
from array import array
from base64 import b64decode, b64encode
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import struct

from app.state.storage import JsonStore

MODEL, DIMENSIONS = "text-embedding-3-large", 512
DIRECTORY = "memory_vectors_v1"
_SPARE_RECORDS = 1000
_MAX_BYTES = 64 * 1024 * 1024


def pack(values):
    """Validate one provider vector and hold it as compact floats."""
    vector = array("f", values)
    if len(vector) != DIMENSIONS or not all(map(isfinite, vector)):
        raise ValueError("Invalid meaning vector.")
    return vector.tobytes()


def digest(text):
    """Identify a passage without storing it."""
    return sha256(text.encode()).hexdigest()


def record_name(session_id):
    return digest(session_id) + ".json"


class ChatRecords:
    """One derived record per saved chat."""
    def __init__(self, directory):
        self._directory = directory

    def _load(self, session_id):
        path = self._directory / record_name(session_id)
        try:
            if path.stat().st_size > _MAX_BYTES:
                raise ValueError("The record is too large.")
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise
        except Exception as error:
            from app.vault.types import VaultError, VaultLocked
            if isinstance(error, VaultError) and not isinstance(error, VaultLocked):
                raise ValueError("The record is missing or damaged.") from None  # A derived record is never needed.
            raise

    def _save(self, session_id, value):
        if not isinstance(self._directory, Path):
            with self._directory.session.operation() as vault:
                if vault.available_personal_record_slots() < _SPARE_RECORDS:
                    return  # Leave the profile's remaining records to its own data.
        JsonStore(self._directory / record_name(session_id)).save(value)

    def keep_only(self, session_ids):
        """Remove the records of deleted and excluded conversations."""
        wanted = {record_name(session_id) for session_id in session_ids}
        if isinstance(self._directory, Path):
            for path in self._directory.glob("*.json"):
                if path.name not in wanted and not path.is_symlink():
                    path.unlink(missing_ok=True)
            return
        prefix = self._directory.key + "/"
        with self._directory.session.operation() as vault:
            stale = [key for key in vault.list_paths() if key.startswith(prefix) and key[len(prefix):] not in wanted]
            if stale:
                vault.delete(stale)


class VectorRecords(ChatRecords):
    def load(self, session_id):
        """Return {text digest: vector}. Anything unusable is simply computed again."""
        try:
            saved = self._load(session_id)
            if (saved["version"], saved["model"], saved["dimensions"]) != (1, MODEL, DIMENSIONS):
                return {}
            return {key: array("f", struct.unpack(f"<{DIMENSIONS}e", b64decode(value))).tobytes()
                    for key, value in saved["vectors"].items()}
        except (OSError, ValueError, TypeError, KeyError, AttributeError, struct.error):
            return {}

    def save(self, session_id, vectors):
        self._save(session_id, {
            "version": 1, "model": MODEL, "dimensions": DIMENSIONS,
            "vectors": {key: b64encode(struct.pack(f"<{DIMENSIONS}e", *array("f", value))).decode()
                        for key, value in vectors.items()}})
