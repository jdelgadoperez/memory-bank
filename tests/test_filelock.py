from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from memory_bank import cli
from memory_bank.filelock import IngestLockError, acquire_ingest_lock


def test_lock_acquired_and_released(tmp_path: Path) -> None:
    lock_path = tmp_path / "ingest.lock"
    with acquire_ingest_lock(lock_path):
        assert lock_path.exists()
    with acquire_ingest_lock(lock_path):
        pass


def test_lock_contention_raises(tmp_path: Path) -> None:
    lock_path = tmp_path / "ingest.lock"
    barrier = threading.Barrier(2, timeout=5)
    unexpected_acquisitions: list[str] = []

    def hold_lock() -> None:
        with acquire_ingest_lock(lock_path):
            barrier.wait()
            barrier.wait()

    def try_lock() -> None:
        barrier.wait()
        try:
            with acquire_ingest_lock(lock_path):
                unexpected_acquisitions.append("acquired while held")
        except IngestLockError:
            pass
        finally:
            barrier.wait()

    holder = threading.Thread(target=hold_lock)
    contender = threading.Thread(target=try_lock)
    holder.start()
    contender.start()
    holder.join(timeout=10)
    contender.join(timeout=10)
    assert not unexpected_acquisitions


def test_timeout_waits_for_release(tmp_path: Path) -> None:
    lock_path = tmp_path / "ingest.lock"
    acquired = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with acquire_ingest_lock(lock_path):
            acquired.set()
            release.wait(timeout=5)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert acquired.wait(timeout=5)
    threading.Timer(0.3, release.set).start()
    with acquire_ingest_lock(lock_path, timeout_seconds=5):
        pass
    holder.join(timeout=10)


def test_timeout_expires_when_lock_stays_held(tmp_path: Path) -> None:
    lock_path = tmp_path / "ingest.lock"
    with acquire_ingest_lock(lock_path):
        holder_released = threading.Event()
        outcome: list[type[BaseException]] = []

        def contend() -> None:
            try:
                with acquire_ingest_lock(lock_path, timeout_seconds=0.1):
                    pass
            except IngestLockError as error:
                outcome.append(type(error))
            holder_released.set()

        contender = threading.Thread(target=contend)
        contender.start()
        assert holder_released.wait(timeout=5)
        contender.join(timeout=5)
    assert outcome == [IngestLockError]


def test_drain_calls_body_not_wrapper(tmp_path: Path) -> None:
    """The drain path must not re-acquire the lock (re-entrancy bug)."""
    pending_dir = tmp_path / "pending"
    pending_dir.mkdir()
    marker = pending_dir / "claude-code"
    marker.touch()

    with (
        patch("memory_bank.cli.PENDING_DIR", pending_dir),
        patch("memory_bank.cli._run_ingest_body") as mock_body,
        patch("memory_bank.cli._run_ingest") as mock_wrapper,
    ):
        mock_body.return_value = MagicMock(total_found=0, inserted=0, skipped=0)
        cli._drain_pending_markers()
        mock_body.assert_called_once()
        mock_wrapper.assert_not_called()
    assert not marker.exists()


def test_run_ingest_queues_marker_when_lock_held(tmp_path: Path) -> None:
    pending_dir = tmp_path / "pending"
    ingestor = MagicMock()
    ingestor.source_name = "claude-code"

    with (
        patch("memory_bank.cli.PENDING_DIR", pending_dir),
        patch("memory_bank.cli._run_ingest_body") as mock_body,
        acquire_ingest_lock(),
    ):
        result = cli._run_ingest(ingestor)
        mock_body.assert_not_called()

    assert result.source == ingestor.source_name
    assert (pending_dir / ingestor.source_name).exists()


def test_run_ingest_drains_inside_lock(tmp_path: Path) -> None:
    ingestor = MagicMock()
    ingestor.source_name = "claude-code"
    lock_free_during_drain: list[bool] = []

    def drain_probe(db_path: Path | None = None) -> None:
        try:
            with acquire_ingest_lock():
                lock_free_during_drain.append(True)
        except IngestLockError:
            lock_free_during_drain.append(False)

    with (
        patch("memory_bank.cli._run_ingest_body") as mock_body,
        patch("memory_bank.cli._drain_pending_markers", side_effect=drain_probe),
    ):
        cli._run_ingest(ingestor)
        mock_body.assert_called_once()

    assert lock_free_during_drain == [False]


def test_distill_skips_cleanly_when_lock_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from click.testing import CliRunner

    from memory_bank.commands import distill as distill_module

    monkeypatch.setattr(distill_module, "LOCK_TIMEOUT_SECONDS", 0.1)
    with (
        acquire_ingest_lock(),
        patch.object(distill_module, "_run_distill") as mock_run,
    ):
        result = CliRunner().invoke(distill_module.distill, ["--dry-run"])

    assert result.exit_code == 0
    mock_run.assert_not_called()
