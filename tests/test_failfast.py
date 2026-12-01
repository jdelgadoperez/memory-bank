import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from memory_bank.cli import _run_ingest_body
from memory_bank.db import (
    LARGE_COLLECTION_THRESHOLD,
    DatabaseLockedError,
    EmbeddedTooLargeError,
    ServerUnreachableError,
    check_ingest_preflight,
)
from memory_bank.ingest_state import IngestState
from memory_bank.ingestors.claude_code import ClaudeCodeIngestor
from memory_bank.router import IngestRouter
from memory_bank.schema import ChatMessage

ABOVE_THRESHOLD = LARGE_COLLECTION_THRESHOLD + 5_000
BELOW_THRESHOLD = LARGE_COLLECTION_THRESHOLD // 4


def _state(tmp_path: Path, point_count: int | None = None) -> IngestState:
    state = IngestState(tmp_path / "state.json")
    if point_count is not None:
        state.set_point_count(point_count)
    return state


@pytest.fixture
def no_server_no_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QDRANT_URL", raising=False)
    monkeypatch.delenv("MEMORY_BANK_ALLOW_EMBEDDED", raising=False)
    monkeypatch.setattr("memory_bank.db._ping_qdrant", lambda *args, **kwargs: False)
    monkeypatch.setattr("memory_bank.db._docker_daemon_running", lambda: False)


def test_preflight_raises_when_qdrant_url_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QDRANT_URL", "http://localhost:9999")
    monkeypatch.setattr("memory_bank.db._ping_qdrant", lambda *args, **kwargs: False)
    with pytest.raises(ServerUnreachableError):
        check_ingest_preflight(tmp_path / "db", _state(tmp_path))


def test_preflight_passes_when_qdrant_url_reachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QDRANT_URL", "http://localhost:9999")
    monkeypatch.setattr("memory_bank.db._ping_qdrant", lambda *args, **kwargs: True)
    check_ingest_preflight(tmp_path / "db", _state(tmp_path, ABOVE_THRESHOLD))


@pytest.mark.usefixtures("no_server_no_docker")
def test_preflight_does_not_raise_when_no_qdrant_url(tmp_path: Path) -> None:
    check_ingest_preflight(tmp_path / "db", _state(tmp_path))


@pytest.mark.usefixtures("no_server_no_docker")
def test_embedded_guard_refuses_large_via_state(tmp_path: Path) -> None:
    with pytest.raises(EmbeddedTooLargeError):
        check_ingest_preflight(tmp_path / "db", _state(tmp_path, ABOVE_THRESHOLD))


@pytest.mark.usefixtures("no_server_no_docker")
def test_embedded_guard_checks_sqlite_when_state_has_no_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _state(tmp_path)
    assert state.get_point_count() == 0
    sqlite_count = ABOVE_THRESHOLD * 2
    reader = MagicMock()
    reader.__enter__.return_value = reader
    reader.__exit__.return_value = False
    reader.count.return_value = sqlite_count
    monkeypatch.setattr("memory_bank.db.EmbeddedReader", lambda path: reader)
    with pytest.raises(EmbeddedTooLargeError) as exc_info:
        check_ingest_preflight(tmp_path / "db", state)
    assert exc_info.value.count == sqlite_count


@pytest.mark.usefixtures("no_server_no_docker")
def test_embedded_guard_allows_with_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMORY_BANK_ALLOW_EMBEDDED", "1")
    check_ingest_preflight(tmp_path / "db", _state(tmp_path, ABOVE_THRESHOLD))


@pytest.mark.usefixtures("no_server_no_docker")
def test_embedded_guard_allows_small_collection(tmp_path: Path) -> None:
    check_ingest_preflight(tmp_path / "db", _state(tmp_path, BELOW_THRESHOLD))


@pytest.mark.usefixtures("no_server_no_docker")
def test_embedded_guard_skips_when_store_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def raise_locked(path: Path) -> None:
        raise DatabaseLockedError("locked")

    monkeypatch.setattr("memory_bank.db.EmbeddedReader", raise_locked)
    check_ingest_preflight(tmp_path / "db", _state(tmp_path))


@pytest.mark.usefixtures("no_server_no_docker")
def test_embedded_guard_catches_drifted_low_state_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drifted_state_count = BELOW_THRESHOLD // 50
    sqlite_count = ABOVE_THRESHOLD * 2
    reader = MagicMock()
    reader.__enter__.return_value = reader
    reader.__exit__.return_value = False
    reader.count.return_value = sqlite_count
    monkeypatch.setattr("memory_bank.db.EmbeddedReader", lambda path: reader)
    with pytest.raises(EmbeddedTooLargeError) as exc_info:
        check_ingest_preflight(tmp_path / "db", _state(tmp_path, drifted_state_count))
    assert exc_info.value.count == sqlite_count


def _write_session(claude_dir: Path, message_count: int) -> None:
    session_file = claude_dir / "-test" / "session.jsonl"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text(
        "".join(
            json.dumps(
                {
                    "type": "user",
                    "message": {"role": "user", "content": f"msg{index}"},
                    "timestamp": f"2024-01-01T00:00:{index:02d}",
                }
            )
            + "\n"
            for index in range(message_count)
        )
    )


class _CountingRouter(IngestRouter):
    def upsert(self, messages: list[ChatMessage]) -> tuple[int, int]:
        return len(messages), 0

    def close(self) -> None:
        pass

    def store_identity(self) -> str:
        return "embedded:/spy/db"

    def embed_source(self) -> str | None:
        return "neural:test-model"


@pytest.fixture
def isolated_ingest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(IngestState, "DEFAULT_STATE_PATH", state_path)
    monkeypatch.delenv("CLAUDE_PROJECTS_DIR", raising=False)
    return tmp_path / "projects"


@pytest.mark.parametrize(
    "error",
    [ServerUnreachableError("http://localhost:9999"), EmbeddedTooLargeError(ABOVE_THRESHOLD, 1)],
)
def test_cli_exits_with_status_one_on_preflight_error(
    isolated_ingest: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    _write_session(isolated_ingest, message_count=3)
    monkeypatch.setattr(
        "memory_bank.db.check_ingest_preflight", MagicMock(side_effect=error)
    )
    ingestor = ClaudeCodeIngestor(claude_dir=isolated_ingest)
    with patch("memory_bank.router.resolve_router") as mock_resolve, pytest.raises(
        SystemExit
    ) as exc_info:
        _run_ingest_body(ingestor, db_path=tmp_path / "db")
    assert exc_info.value.code == 1
    mock_resolve.assert_not_called()


def test_cli_updates_point_count_after_successful_ingest(
    isolated_ingest: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    message_count = 4
    prior_count = 10
    _write_session(isolated_ingest, message_count=message_count)
    seeded = IngestState(IngestState.DEFAULT_STATE_PATH)
    seeded.set_point_count(prior_count)
    seeded.save()
    monkeypatch.setattr("memory_bank.db.check_ingest_preflight", MagicMock())
    ingestor = ClaudeCodeIngestor(claude_dir=isolated_ingest)
    with patch("memory_bank.router.resolve_router", return_value=_CountingRouter()):
        result = _run_ingest_body(ingestor, db_path=tmp_path / "db")

    reloaded = IngestState(IngestState.DEFAULT_STATE_PATH)
    reloaded.load()
    assert result.inserted > 0
    assert reloaded.get_point_count() == prior_count + result.inserted


class _StubMessageIngestor:
    source_name = "stub-source"

    def validate(self) -> list[str]:
        return []

    def iter_messages(self):
        return iter(())


@pytest.mark.parametrize(
    "error",
    [ServerUnreachableError("http://localhost:9999"), EmbeddedTooLargeError(ABOVE_THRESHOLD, 1)],
)
def test_message_ingest_exits_with_status_one_on_preflight_error(
    isolated_ingest: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    preflight = MagicMock(side_effect=error)
    monkeypatch.setattr("memory_bank.db.check_ingest_preflight", preflight)
    router = MagicMock()
    with patch("memory_bank.router.resolve_router", return_value=router), pytest.raises(
        SystemExit
    ) as exc_info:
        _run_ingest_body(_StubMessageIngestor(), db_path=tmp_path / "db")
    assert exc_info.value.code == 1
    preflight.assert_called_once()
    router.upsert.assert_not_called()
