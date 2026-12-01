from __future__ import annotations

import importlib.metadata
from pathlib import Path
from typing import TYPE_CHECKING

import rich_click as click
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.text import Text

# ---------------------------------------------------------------------------
# rich-click appearance
# ---------------------------------------------------------------------------

click.rich_click.USE_RICH_MARKUP = True
click.rich_click.SHOW_ARGUMENTS = True
click.rich_click.GROUP_ARGUMENTS_OPTIONS = False
click.rich_click.STYLE_OPTION = "bold cyan"
click.rich_click.STYLE_SWITCH = "bold cyan"
click.rich_click.STYLE_METAVAR = "dim"
click.rich_click.STYLE_HELPTEXT = ""
click.rich_click.STYLE_ERRORS_SUGGESTION = "italic dim"
click.rich_click.MAX_WIDTH = 100
click.rich_click.COLOR_SYSTEM = "auto"

click.rich_click.COMMAND_GROUPS = {
    "memory-bank": [
        {
            "name": "Ingestion",
            "commands": ["ingest"],
        },
        {
            "name": "Query & Manage",
            "commands": ["search", "sessions", "session", "stats", "delete", "ui", "distill", "migrate"],
        },
        {
            "name": "Integration",
            "commands": ["setup", "hooks", "mcp", "update"],
        },
    ],
    "memory-bank ingest": [
        {
            "name": "Sources",
            "commands": ["claude-code", "claude-desktop", "all", "custom"],
        }
    ],
}

click.rich_click.OPTION_GROUPS = {
    "memory-bank search": [
        {
            "name": "Filters",
            "options": [
                "--source", "--project", "--role", "--session",
                "--since", "--before", "--min-score", "--current-project",
                "--category",
            ],
        },
        {
            "name": "Output",
            "options": ["--limit", "--context", "--json", "--agent", "--snippet", "--dedupe"],
        },
        {
            "name": "Advanced",
            "options": ["--db", "--help"],
        },
    ],
    "memory-bank sessions": [
        {
            "name": "Filters",
            "options": ["--source", "--project", "--since", "--before"],
        },
        {
            "name": "Output",
            "options": ["--limit", "--json"],
        },
        {
            "name": "Advanced",
            "options": ["--db", "--help"],
        },
    ],
}

# ---------------------------------------------------------------------------

if TYPE_CHECKING:
    from .schema import IngestResult

console = Console()
BATCH_SIZE = 256
STATE_SAVE_INTERVAL = 50
CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}

ROLE_STYLES = {
    "user": "bold blue",
    "assistant": "bold green",
    "system": "bold yellow",
}


def _get_version() -> str:
    try:
        return importlib.metadata.version("memory-bank")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


# ---------------------------------------------------------------------------
# Root group
# ---------------------------------------------------------------------------


@click.group(context_settings=CONTEXT_SETTINGS, invoke_without_command=True)
@click.version_option(None, "--version", "-V", package_name="memory-bank", prog_name="memory-bank")
@click.pass_context
def cli(ctx):
    """[bold magenta]memory-bank[/bold magenta] — your local semantic memory for Claude chat histories.

    Ingest conversations from Claude Code or Claude Desktop into a local vector DB,
    then search them semantically — no cloud, no API calls, fully offline.
    """
    if ctx.invoked_subcommand is None:
        banner = Text.assemble(
            ("memory-bank", "bold magenta"),
            (f"  v{_get_version()}\n", "dim"),
            ("Search and ingest Claude chat histories into a local vector DB.", "italic"),
        )
        console.print(Panel(banner, border_style="magenta", padding=(0, 2)))
        console.print()
        click.echo(ctx.get_help())


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


PENDING_DIR = Path.home() / ".memory-bank" / "pending"


def _write_pending_marker(source: str) -> None:
    """Write a marker so the next successful ingest drains this source."""
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    (PENDING_DIR / source).touch()


def _drain_pending_markers(db_path: Path | None = None) -> None:
    """Re-run ingest for any sources that were queued by a previous lock collision."""
    if not PENDING_DIR.exists():
        return
    markers = list(PENDING_DIR.iterdir())
    if not markers:
        return

    from .ingestors.claude_code import ClaudeCodeIngestor

    # Only auto-detectable sources can be drained (others require a path argument)
    factories = {
        "claude-code": ClaudeCodeIngestor,
    }

    for marker in markers:
        source = marker.name
        factory = factories.get(source)
        if factory is None:
            console.print(f"[dim]Skipping pending marker for unknown source: {source}[/dim]")
            marker.unlink(missing_ok=True)
            continue
        console.print(f"[dim]Draining pending ingest for {source}…[/dim]")
        # Call the unlocked body: the caller already holds the ingest lock
        _run_ingest_body(factory(), db_path=db_path)
        # Only remove marker after successful ingest
        marker.unlink(missing_ok=True)


def _run_ingest(
    ingestor,
    db_path: Path | None = None,
    _drain: bool = True,
    full: bool = False,
) -> IngestResult:
    from .filelock import IngestLockError, acquire_ingest_lock
    from .schema import IngestResult

    try:
        with acquire_ingest_lock():
            result = _run_ingest_body(ingestor, db_path=db_path, full=full)
            if _drain:
                _drain_pending_markers(db_path=db_path)
    except IngestLockError:
        _write_pending_marker(ingestor.source_name)
        console.print(
            f"[yellow]Another ingest is running. Ingest for {ingestor.source_name} "
            "queued — will run on next invocation.[/yellow]"
        )
        return IngestResult(source=ingestor.source_name)
    return result


def _run_ingest_body(
    ingestor,
    db_path: Path | None = None,
    full: bool = False,
) -> IngestResult:
    from .db import DatabaseLockedError
    from .router import resolve_router
    from .schema import IngestResult

    source = ingestor.source_name
    result = IngestResult(source=source)

    errors = ingestor.validate()
    if errors:
        for e in errors:
            console.print(f"[bold red]Error:[/bold red] {e}")
        return result

    router = resolve_router(db_path=db_path)

    # Purge soft-deleted records older than 90 days
    try:
        if hasattr(router, "_db"):
            purged = router._db.purge_expired(days=90)
            if purged:
                console.print(f"[dim]Purged {purged} expired soft-deleted records.[/dim]")
    except Exception:
        pass  # purge failure never blocks ingest

    if type(router).__name__ == "HttpRouter":
        route_label = "via UI server"
    elif getattr(getattr(router, "_db", None), "_url", None):
        route_label = "server (Docker)"
    else:
        route_label = "embedded"
    console.print(f"[dim]Ingest mode: {route_label}[/dim]")

    from .categorizer import categorize

    console.print(
        f"[dim]Scanning [cyan]{source}[/cyan] — "
        "first run downloads the embedding model (~25 MB)[/dim]"
    )

    if hasattr(ingestor, "iter_files"):
        return _run_incremental_ingest(ingestor, router, result, full=full)

    try:
        with Progress(
            SpinnerColumn(),
            TextColumn("[bold magenta]{task.description}[/bold magenta]"),
            TextColumn("[dim]·[/dim]"),
            TextColumn("{task.completed:>6} messages"),
            TextColumn("[dim]({task.fields[ins]} new, {task.fields[skp]} skipped)[/dim]"),
            TimeElapsedColumn(),
            console=console,
            transient=False,
        ) as progress:
            task = progress.add_task(
                f"Ingesting [cyan]{source}[/cyan]",
                total=None,
                ins=0,
                skp=0,
            )
            batch: list = []
            for msg in ingestor.iter_messages():
                result.total_found += 1
                if msg.role == "assistant" and "category" not in msg.metadata:
                    cat = categorize(msg.content)
                    if cat:
                        msg.metadata["category"] = cat
                batch.append(msg)
                progress.advance(task)
                if len(batch) >= BATCH_SIZE:
                    ins, skp = router.upsert(batch)
                    result.inserted += ins
                    result.skipped += skp
                    batch = []
                    progress.update(task, ins=result.inserted, skp=result.skipped)

            if batch:
                ins, skp = router.upsert(batch)
                result.inserted += ins
                result.skipped += skp
                progress.update(task, ins=result.inserted, skp=result.skipped)
    except DatabaseLockedError:
        _write_pending_marker(source)
        console.print(
            f"[yellow]DB is locked. Ingest for {source} queued — "
            f"will run on next invocation.[/yellow]"
        )
        return result

    router.close()

    console.print(
        f"[bold green]✓[/bold green] [cyan]{source}[/cyan]: "
        f"found [bold]{result.total_found}[/bold] messages, "
        f"[cyan]{result.inserted}[/cyan] inserted, "
        f"[dim]{result.skipped} duplicates skipped[/dim]"
    )

    return result


def _router_identity(router) -> str:
    """Identify the backing store so state is invalidated when it changes."""
    database = getattr(router, "_db", None)
    if database is None:
        return ""
    return f"{database.mode}:{database._url or database.path}"


def _run_incremental_ingest(
    ingestor,
    router,
    result: IngestResult,
    full: bool = False,
) -> IngestResult:
    """Ingest only new or appended files, tracked via IngestState."""
    from pathlib import Path as FilePath

    from .categorizer import categorize
    from .db import DatabaseLockedError
    from .ingest_state import HASH_EMBED_SOURCE_PREFIX, IngestState

    source = ingestor.source_name
    state = IngestState()
    state.load()
    identity = _router_identity(router)
    if identity:
        state.set_db_identity(identity)

    files_to_process: list[tuple[FilePath, int, bool, str, str]] = []
    for path, is_subagent, agent_type, parent_session_id in ingestor.iter_files():
        should_process, offset = (True, 0) if full else state.needs_ingest(path)
        if should_process:
            files_to_process.append((path, offset, is_subagent, agent_type, parent_session_id))

    if not files_to_process:
        console.print("[dim]0 files changed, nothing to ingest[/dim]")
        state.save()
        router.close()
        return result

    # Only a direct DB tells us how vectors were embedded; via the UI server we
    # cannot confirm that, so progress is not recorded.
    can_commit = hasattr(router, "_db")
    pending_commits: list[tuple[FilePath, float, int, int]] = []
    files_since_save = 0
    batch: list = []

    def flush(progress, task) -> None:
        nonlocal batch, pending_commits, files_since_save
        used_hash_embeddings = False
        for start in range(0, len(batch), BATCH_SIZE):
            inserted, skipped = router.upsert(batch[start : start + BATCH_SIZE])
            result.inserted += inserted
            result.skipped += skipped
            embed_source = getattr(getattr(router, "_db", None), "_embed_source", "")
            if embed_source.startswith(HASH_EMBED_SOURCE_PREFIX):
                used_hash_embeddings = True
        batch = []
        progress.update(task, ins=result.inserted, skp=result.skipped)
        if can_commit:
            embed_source = HASH_EMBED_SOURCE_PREFIX if used_hash_embeddings else "committed"
            for path, mtime, size, end_offset in pending_commits:
                state.commit_file(path, mtime, size, end_offset, embed_source)
                files_since_save += 1
        pending_commits = []
        if files_since_save >= STATE_SAVE_INTERVAL:
            state.save()
            files_since_save = 0

    try:
        with Progress(
            SpinnerColumn(),
            TextColumn("[bold magenta]{task.description}[/bold magenta]"),
            TextColumn("[dim]·[/dim]"),
            TextColumn("{task.completed:>6} messages"),
            TextColumn("[dim]({task.fields[ins]} new, {task.fields[skp]} skipped)[/dim]"),
            TimeElapsedColumn(),
            console=console,
            transient=False,
        ) as progress:
            task = progress.add_task(
                f"Ingesting [cyan]{source}[/cyan] ({len(files_to_process)} files)",
                total=None,
                ins=0,
                skp=0,
            )
            for path, offset, is_subagent, agent_type, parent_session_id in files_to_process:
                try:
                    stat = path.stat()
                except OSError:
                    continue
                messages, end_offset = ingestor.parse_file(
                    path,
                    offset=offset,
                    is_subagent=is_subagent,
                    agent_type=agent_type,
                    parent_session_id=parent_session_id,
                )
                for message in messages:
                    result.total_found += 1
                    if message.role == "assistant" and "category" not in message.metadata:
                        category = categorize(message.content)
                        if category:
                            message.metadata["category"] = category
                    batch.append(message)
                    progress.advance(task)
                pending_commits.append((path, stat.st_mtime, stat.st_size, end_offset))
                if len(batch) >= BATCH_SIZE or len(pending_commits) >= STATE_SAVE_INTERVAL:
                    flush(progress, task)
            flush(progress, task)
    except DatabaseLockedError:
        _write_pending_marker(source)
        console.print(
            f"[yellow]DB is locked. Ingest for {source} queued — "
            f"will run on next invocation.[/yellow]"
        )
        return result
    finally:
        state.save()

    router.close()

    console.print(
        f"[bold green]✓[/bold green] [cyan]{source}[/cyan]: "
        f"found [bold]{result.total_found}[/bold] messages, "
        f"[cyan]{result.inserted}[/cyan] inserted, "
        f"[dim]{result.skipped} duplicates skipped[/dim]"
    )
    return result


# ---------------------------------------------------------------------------
# Register command groups
# ---------------------------------------------------------------------------

from memory_bank.commands import (  # noqa: E402, F401
    distill,
    hooks,
    ingest,
    manage,
    mcp,
    migrate,
    search,
    setup,
    update,
)
from memory_bank.ui import server  # noqa: E402, F401
