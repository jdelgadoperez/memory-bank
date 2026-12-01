from __future__ import annotations

import json
from pathlib import Path

import pytest

from memory_bank.ingest_state import STATE_VERSION, IngestState
from memory_bank.ingestors.claude_code import ClaudeCodeIngestor
from memory_bank.schema import ChatMessage

NEURAL_SOURCE = "neural:test-model"


def make_line(role: str, content: str, timestamp: str) -> str:
    return json.dumps(
        {"type": role, "message": {"role": role, "content": content}, "timestamp": timestamp}
    ) + "\n"


def commit_current(state: IngestState, path: Path, embed_source: str = NEURAL_SOURCE) -> int:
    stat = path.stat()
    state.commit_file(path, stat.st_mtime, stat.st_size, stat.st_size, embed_source)
    return stat.st_size


def reload_state(state_path: Path) -> IngestState:
    reloaded = IngestState(state_path)
    reloaded.load()
    return reloaded


def test_unchanged_file_skipped(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state = IngestState(state_path)
    session_file = tmp_path / "a.jsonl"
    session_file.write_text(make_line("user", "hi", "t1"))
    commit_current(state, session_file)
    state.save()

    should_process, _ = reload_state(state_path).needs_ingest(session_file)

    assert not should_process


def test_appended_file_reads_from_offset(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state = IngestState(state_path)
    session_file = tmp_path / "a.jsonl"
    session_file.write_text(make_line("user", "one", "t1"))
    committed_size = commit_current(state, session_file)
    state.save()
    with open(session_file, "a") as handle:
        handle.write(make_line("user", "two", "t2"))

    should_process, offset = reload_state(state_path).needs_ingest(session_file)

    assert should_process
    assert offset == committed_size


def test_truncated_file_fully_reprocessed(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state = IngestState(state_path)
    session_file = tmp_path / "a.jsonl"
    session_file.write_text(make_line("user", "one", "t1") + make_line("user", "two", "t2"))
    commit_current(state, session_file)
    state.save()
    session_file.write_text(make_line("user", "x", "t"))

    should_process, offset = reload_state(state_path).needs_ingest(session_file)

    assert should_process
    assert offset == 0


def test_hash_fallback_does_not_commit(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state = IngestState(state_path)
    session_file = tmp_path / "a.jsonl"
    session_file.write_text(make_line("user", "one", "t1"))
    commit_current(state, session_file, embed_source="hash")
    state.save()

    should_process, _ = reload_state(state_path).needs_ingest(session_file)

    assert should_process


def test_db_identity_change_clears_state(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state = IngestState(state_path)
    session_file = tmp_path / "a.jsonl"
    session_file.write_text(make_line("user", "one", "t1"))
    state.set_db_identity("embedded:/old/path")
    commit_current(state, session_file)
    state.save()

    reloaded = reload_state(state_path)
    reloaded.set_db_identity("server:http://localhost:6333")
    should_process, _ = reloaded.needs_ingest(session_file)

    assert should_process


def test_first_db_identity_keeps_state(tmp_path: Path) -> None:
    state = IngestState(tmp_path / "state.json")
    session_file = tmp_path / "a.jsonl"
    session_file.write_text(make_line("user", "one", "t1"))
    commit_current(state, session_file)

    state.set_db_identity("embedded:/some/path")
    should_process, _ = state.needs_ingest(session_file)

    assert not should_process


def test_state_version_mismatch_clears(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"version": STATE_VERSION + 1, "files": {"x": {}}}))

    state = reload_state(state_file)

    assert state._files == {}


def test_new_file_needs_ingest(tmp_path: Path) -> None:
    session_file = tmp_path / "a.jsonl"
    session_file.write_text(make_line("user", "one", "t1"))

    should_process, offset = IngestState(tmp_path / "state.json").needs_ingest(session_file)

    assert should_process
    assert offset == 0


def test_point_count_persists(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    expected_count = len(str(tmp_path)) * 7
    state = IngestState(state_path)
    state.set_point_count(expected_count)
    state.save()

    assert reload_state(state_path).get_point_count() == expected_count


def test_save_is_atomic_and_leaves_no_temporary_file(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    IngestState(state_path).save()

    assert state_path.exists()
    assert not state_path.with_suffix(".tmp").exists()


def test_clear_forgets_files(tmp_path: Path) -> None:
    state = IngestState(tmp_path / "state.json")
    session_file = tmp_path / "a.jsonl"
    session_file.write_text(make_line("user", "one", "t1"))
    commit_current(state, session_file)

    state.clear()
    should_process, _ = state.needs_ingest(session_file)

    assert should_process


def test_reparsing_yields_identical_message_ids(tmp_path: Path) -> None:
    session_file = tmp_path / "test.jsonl"
    session_file.write_text(make_line("user", "hello", "2024-01-01T00:00:00"))
    ingestor = ClaudeCodeIngestor(claude_dir=tmp_path)

    first_messages, _ = ingestor.parse_file(session_file)
    second_messages, _ = ingestor.parse_file(session_file)

    assert [m.id for m in first_messages] == [m.id for m in second_messages]


def test_parse_file_offset_tracks_complete_lines(tmp_path: Path) -> None:
    session_file = tmp_path / "test.jsonl"
    first_line = make_line("user", "hello", "2024-01-01T00:00:00")
    second_line = make_line("assistant", "hi", "2024-01-01T00:00:01")
    partial_line = '{"type":"user","message":{"role'
    session_file.write_text(first_line + second_line + partial_line)
    ingestor = ClaudeCodeIngestor(claude_dir=tmp_path)

    messages, end_offset = ingestor.parse_file(session_file)

    assert len(messages) == len([first_line, second_line])
    assert end_offset == len(first_line.encode()) + len(second_line.encode())


def test_parse_file_resumes_from_offset(tmp_path: Path) -> None:
    session_file = tmp_path / "test.jsonl"
    first_line = make_line("user", "hello", "2024-01-01T00:00:00")
    second_line = make_line("user", "world", "2024-01-01T00:00:01")
    session_file.write_text(first_line + second_line)
    ingestor = ClaudeCodeIngestor(claude_dir=tmp_path)

    messages, end_offset = ingestor.parse_file(session_file, offset=len(first_line.encode()))

    assert [m.content for m in messages] == ["world"]
    assert end_offset == session_file.stat().st_size


def test_parse_file_invalid_json_still_advances_offset(tmp_path: Path) -> None:
    session_file = tmp_path / "test.jsonl"
    bad_line = "this is not json\n"
    session_file.write_text(bad_line)
    ingestor = ClaudeCodeIngestor(claude_dir=tmp_path)

    messages, end_offset = ingestor.parse_file(session_file)

    assert messages == []
    assert end_offset == len(bad_line.encode())


def test_parse_file_append_then_resume(tmp_path: Path) -> None:
    session_file = tmp_path / "test.jsonl"
    contents = ["first", "second", "third"]
    lines = [make_line("user", text, f"2024-01-01T00:00:0{index}") for index, text in enumerate(contents)]
    ingestor = ClaudeCodeIngestor(claude_dir=tmp_path)

    session_file.write_text(lines[0])
    first_messages, first_offset = ingestor.parse_file(session_file)

    split_at = len(lines[2]) // 2
    with open(session_file, "a") as handle:
        handle.write(lines[1] + lines[2][:split_at])
    second_messages, second_offset = ingestor.parse_file(session_file, offset=first_offset)

    with open(session_file, "a") as handle:
        handle.write(lines[2][split_at:])
    third_messages, _ = ingestor.parse_file(session_file, offset=second_offset)

    collected = [m.content for m in first_messages + second_messages + third_messages]
    assert collected == contents


def test_parse_file_handles_multibyte_offsets(tmp_path: Path) -> None:
    session_file = tmp_path / "test.jsonl"
    first_line = make_line("user", "héllo wörld ✓", "2024-01-01T00:00:00")
    second_line = make_line("user", "after", "2024-01-01T00:00:01")
    session_file.write_text(first_line + second_line, encoding="utf-8")
    ingestor = ClaudeCodeIngestor(claude_dir=tmp_path)

    _, first_offset = ingestor.parse_file(session_file, offset=0)
    messages, _ = ingestor.parse_file(session_file, offset=len(first_line.encode("utf-8")))

    assert first_offset == session_file.stat().st_size
    assert [m.content for m in messages] == ["after"]


class FakeDatabase:
    def __init__(self, embed_source: str) -> None:
        self._embed_source = embed_source
        self.mode = "embedded"
        self._url = None
        self.path = Path("/fake/db")


class FakeRouter:
    def __init__(self, embed_source: str = NEURAL_SOURCE) -> None:
        self._db = FakeDatabase(embed_source)
        self.upserted: list[ChatMessage] = []

    def upsert(self, messages: list[ChatMessage]) -> tuple[int, int]:
        self.upserted.extend(messages)
        return len(messages), 0

    def close(self) -> None:
        pass


def run_incremental(claude_dir: Path, router: FakeRouter, full: bool = False):
    from memory_bank.cli import _run_incremental_ingest
    from memory_bank.schema import IngestResult

    ingestor = ClaudeCodeIngestor(claude_dir=claude_dir)
    return _run_incremental_ingest(
        ingestor, router, IngestResult(source=ingestor.source_name), full=full
    )


@pytest.fixture
def claude_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("CLAUDE_PROJECTS_DIR", raising=False)
    directory = tmp_path / "projects" / "-proj"
    directory.mkdir(parents=True)
    return directory.parent


def test_incremental_ingest_skips_unchanged_files(claude_dir: Path) -> None:
    session_file = claude_dir / "-proj" / "s1.jsonl"
    session_file.write_text(make_line("user", "one", "t1"))

    first_router = FakeRouter()
    run_incremental(claude_dir, first_router)
    second_router = FakeRouter()
    run_incremental(claude_dir, second_router)

    assert len(first_router.upserted) == 1
    assert second_router.upserted == []


def test_incremental_ingest_only_sends_appended_messages(claude_dir: Path) -> None:
    session_file = claude_dir / "-proj" / "s1.jsonl"
    session_file.write_text(make_line("user", "one", "t1"))
    run_incremental(claude_dir, FakeRouter())
    with open(session_file, "a") as handle:
        handle.write(make_line("user", "two", "t2"))

    router = FakeRouter()
    run_incremental(claude_dir, router)

    assert [m.content for m in router.upserted] == ["two"]


def test_full_flag_reprocesses_unchanged_files(claude_dir: Path) -> None:
    session_file = claude_dir / "-proj" / "s1.jsonl"
    session_file.write_text(make_line("user", "one", "t1"))
    run_incremental(claude_dir, FakeRouter())

    router = FakeRouter()
    run_incremental(claude_dir, router, full=True)

    assert len(router.upserted) == 1


def test_hash_embedded_files_are_retried_next_run(claude_dir: Path) -> None:
    session_file = claude_dir / "-proj" / "s1.jsonl"
    session_file.write_text(make_line("user", "one", "t1"))
    run_incremental(claude_dir, FakeRouter(embed_source="hash"))

    router = FakeRouter()
    run_incremental(claude_dir, router)

    assert len(router.upserted) == 1


def test_files_without_http_confirmation_are_not_committed(claude_dir: Path) -> None:
    session_file = claude_dir / "-proj" / "s1.jsonl"
    session_file.write_text(make_line("user", "one", "t1"))

    class HttpLikeRouter(FakeRouter):
        def __init__(self) -> None:
            super().__init__()
            del self._db

    run_incremental(claude_dir, HttpLikeRouter())

    router = FakeRouter()
    run_incremental(claude_dir, router)
    assert len(router.upserted) == 1
