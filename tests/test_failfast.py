from pathlib import Path
from unittest.mock import MagicMock

import pytest

from memory_bank.db import (
    LARGE_COLLECTION_THRESHOLD,
    DatabaseLockedError,
    EmbeddedTooLargeError,
    ServerUnreachableError,
    check_ingest_preflight,
)
from memory_bank.ingest_state import IngestState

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
