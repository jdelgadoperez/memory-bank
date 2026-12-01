from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from memory_bank.cli import BATCH_SIZE, _run_ingest_body
from memory_bank.ingest_state import IngestState
from memory_bank.ingestors.claude_code import ClaudeCodeIngestor
from memory_bank.router import IngestRouter, LazyRouter
from memory_bank.schema import ChatMessage

NEURAL_SOURCE = "neural:test-model"


def make_line(content: str, timestamp: str) -> str:
    return json.dumps(
        {"type": "user", "message": {"role": "user", "content": content}, "timestamp": timestamp}
    ) + "\n"


class SpyRouter(IngestRouter):
    def __init__(self) -> None:
        self.upsert_sizes: list[int] = []
        self.closed = False

    def upsert(self, messages: list[ChatMessage]) -> tuple[int, int]:
        self.upsert_sizes.append(len(messages))
        return len(messages), 0

    def close(self) -> None:
        self.closed = True

    def store_identity(self) -> str:
        return "embedded:/spy/db"

    def embed_source(self) -> str | None:
        return NEURAL_SOURCE


@pytest.fixture
def claude_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("CLAUDE_PROJECTS_DIR", raising=False)
    (tmp_path / "projects" / "-test").mkdir(parents=True)
    return tmp_path / "projects"


@pytest.fixture
def state_path(tmp_path: Path) -> Path:
    path = tmp_path / "state.json"
    with patch.object(IngestState, "DEFAULT_STATE_PATH", path):
        yield path


def test_noop_run_never_resolves_router(claude_dir: Path, state_path: Path, tmp_path: Path) -> None:
    session_file = claude_dir / "-test" / "session.jsonl"
    session_file.write_text(make_line("hi", "t1"))
    stat = session_file.stat()
    state = IngestState(state_path)
    state.commit_file(session_file, stat.st_mtime, stat.st_size, stat.st_size, NEURAL_SOURCE)
    state.save()

    ingestor = ClaudeCodeIngestor(claude_dir=claude_dir)
    with patch("memory_bank.router.resolve_router") as mock_resolve:
        result = _run_ingest_body(ingestor, db_path=tmp_path / "db")

    mock_resolve.assert_not_called()
    assert result.total_found == 0


def test_batch_size_bounded(claude_dir: Path, state_path: Path, tmp_path: Path) -> None:
    session_file = claude_dir / "-test" / "big.jsonl"
    message_count = BATCH_SIZE + BATCH_SIZE // 2
    session_file.write_text(
        "".join(make_line(f"msg{index}", f"2024-01-01T00:{index // 60:02d}:{index % 60:02d}")
                for index in range(message_count))
    )
    spy = SpyRouter()

    ingestor = ClaudeCodeIngestor(claude_dir=claude_dir)
    with patch("memory_bank.router.resolve_router", return_value=spy) as mock_resolve:
        result = _run_ingest_body(ingestor, db_path=tmp_path / "db")

    mock_resolve.assert_called_once()
    assert len(spy.upsert_sizes) >= 2
    assert all(size <= BATCH_SIZE for size in spy.upsert_sizes)
    assert sum(spy.upsert_sizes) == result.total_found
    assert spy.closed


def test_lazy_router_resolves_only_on_first_use(tmp_path: Path) -> None:
    spy = SpyRouter()
    with patch("memory_bank.router.resolve_router", return_value=spy) as mock_resolve:
        lazy = LazyRouter(db_path=tmp_path)
        lazy.close()
        mock_resolve.assert_not_called()
        assert lazy.resolved is None

        lazy.upsert([])
        lazy.upsert([])

        mock_resolve.assert_called_once()
        assert lazy.db_identity == spy.store_identity()
        assert lazy.embed_source() == spy.embed_source()
        lazy.close()
        assert spy.closed
