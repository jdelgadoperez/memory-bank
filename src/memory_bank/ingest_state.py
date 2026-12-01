"""Per-file incremental ingest state: skip unchanged files, resume appended ones."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TypedDict, TypeGuard

from .db import EMBEDDING_MODEL

STATE_VERSION = 1
HASH_EMBED_SOURCE_PREFIX = "hash"


class FileEntry(TypedDict):
    mtime: float
    size: int
    offset: int


def _is_valid_entry(entry: object) -> TypeGuard[FileEntry]:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("mtime"), int | float)
        and isinstance(entry.get("size"), int)
        and isinstance(entry.get("offset"), int)
    )


class IngestState:
    """Tracks which byte ranges of each source file were already ingested."""

    DEFAULT_STATE_PATH: Path = Path.home() / ".memory-bank" / "ingest-state.json"

    def __init__(self, state_path: Path | None = None) -> None:
        self.state_path = state_path or IngestState.DEFAULT_STATE_PATH
        self._files: dict[str, FileEntry] = {}
        self._db_identity = ""
        self._point_count = 0

    def load(self) -> None:
        try:
            raw = json.loads(self.state_path.read_text())
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        self._db_identity = str(raw.get("db_identity", ""))
        point_count = raw.get("point_count", 0)
        self._point_count = point_count if isinstance(point_count, int) else 0
        if raw.get("version") != STATE_VERSION or raw.get("embed_model") != EMBEDDING_MODEL:
            self._files = {}
            return
        files = raw.get("files", {})
        if not isinstance(files, dict):
            return
        self._files = {
            path: entry for path, entry in files.items() if _is_valid_entry(entry)
        }

    def save(self) -> None:
        payload = {
            "version": STATE_VERSION,
            "embed_model": EMBEDDING_MODEL,
            "db_identity": self._db_identity,
            "point_count": self._point_count,
            "files": self._files,
        }
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.state_path.with_suffix(".tmp")
        temporary_path.write_text(json.dumps(payload))
        os.replace(temporary_path, self.state_path)

    def needs_ingest(self, path: Path) -> tuple[bool, int]:
        """Return (should_process, byte_offset_to_resume_from)."""
        entry = self._files.get(str(path))
        if entry is None:
            return True, 0
        stat = path.stat()
        saved_offset = entry["offset"]
        if stat.st_size < saved_offset:
            return True, 0
        if stat.st_mtime == entry["mtime"] and stat.st_size == entry["size"]:
            return False, 0
        if stat.st_size == saved_offset:
            # Rewritten in place with the same length: nothing was appended, so
            # resuming at the saved offset would skip the new content entirely.
            return True, 0
        return True, saved_offset

    def commit_file(
        self, path: Path, mtime: float, size: int, offset: int, embed_source: str
    ) -> None:
        if embed_source.startswith(HASH_EMBED_SOURCE_PREFIX):
            return
        self._files[str(path)] = {"mtime": mtime, "size": size, "offset": offset}

    def set_db_identity(self, identity: str) -> None:
        if self._db_identity and self._db_identity != identity:
            self._files = {}
        self._db_identity = identity

    def get_db_identity(self) -> str:
        return self._db_identity

    def set_point_count(self, count: int) -> None:
        self._point_count = count

    def get_point_count(self) -> int:
        return self._point_count

    def clear(self) -> None:
        self._files = {}
