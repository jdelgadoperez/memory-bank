"""Shared test fixtures for memory-bank."""
from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_memory_bank_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect global memory-bank paths to tmp_path so tests never touch ~/.memory-bank."""
    memory_bank_dir = tmp_path / ".memory-bank"
    memory_bank_dir.mkdir()
    monkeypatch.setattr("memory_bank.cli.PENDING_DIR", memory_bank_dir / "pending")
    monkeypatch.setattr("memory_bank.filelock.DEFAULT_LOCK_PATH", memory_bank_dir / "ingest.lock")
    monkeypatch.setattr(
        "memory_bank.ingest_state.IngestState.DEFAULT_STATE_PATH",
        memory_bank_dir / "ingest-state.json",
    )
