"""Qdrant vector DB wrapper — embedded or server mode with Docker auto-start."""
from __future__ import annotations

import hashlib
import math
import os
import re
import struct
import subprocess
import time
import urllib.request
import warnings
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Generator, Iterable, Iterator

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PointStruct,
    Range,
    VectorParams,
)

from .schema import ChatMessage

if TYPE_CHECKING:
    from .ingest_state import IngestState

COLLECTION = "chat_history"
EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"   # fast, 384-dim, runs locally via fastembed
VECTOR_SIZE = 384

DEFAULT_DB_PATH = Path.home() / ".memory-bank" / "qdrant"

QDRANT_DOCKER_URL = "http://localhost:6333"
QDRANT_CONTAINER_NAME = "memory-bank-qdrant"
# Pinned so new containers match the qdrant-client range in pyproject.toml.
# Bump both together; existing containers keep their image (see README
# "Upgrading the Qdrant server").
QDRANT_IMAGE = "qdrant/qdrant:v1.20.2"
LARGE_COLLECTION_THRESHOLD = 20_000


class DatabaseLockedError(Exception):
    """Raised when the Qdrant storage directory is locked by another process."""


def get_db_path() -> Path:
    env = os.environ.get("MEMORY_BANK_DB")
    return Path(env) if env else DEFAULT_DB_PATH


# ---------------------------------------------------------------------------
# Qdrant server detection and Docker auto-start
# ---------------------------------------------------------------------------

def _ping_qdrant(url: str = QDRANT_DOCKER_URL, timeout: float = 1.0) -> bool:
    """Return True if a genuine Qdrant server is reachable at *url*.

    Validates the response body to ensure it is actually Qdrant, not some other
    HTTP server that happens to be listening on the same port (e.g. a Python
    http.server that would accept GET / but reject qdrant_client PUT requests
    with 501).
    """
    # /healthz (Qdrant 1.x+) returns the literal text "healthz check passed"
    try:
        response = urllib.request.urlopen(f"{url}/healthz", timeout=timeout)
        body = response.read(64)
        if b"healthz" in body.lower():
            return True
    except urllib.error.HTTPError:
        pass  # endpoint absent on older Qdrant; fall through to root check
    except Exception:
        return False

    # Root endpoint returns {"title":"qdrant - vector search engine", ...}
    try:
        response = urllib.request.urlopen(f"{url}/", timeout=timeout)
        body = response.read(256)
        return b"qdrant" in body.lower()
    except Exception:
        return False


def _docker_daemon_running() -> bool:
    """Return True if the Docker daemon is available on this machine."""
    try:
        r = subprocess.run(
            ["docker", "info"], capture_output=True, timeout=2
        )
        return r.returncode == 0
    except Exception:
        return False


def _ensure_qdrant_container(storage_path: Path) -> bool:
    """Start the memory-bank-qdrant container, creating it if needed.

    Mounts *storage_path* at /qdrant/storage — the same directory embedded mode
    uses, but the formats differ (embedded: collection/*/storage.sqlite; server:
    collections/), so existing embedded data is NOT visible to the server and
    must be copied across with `memory-bank migrate`.
    Returns True if the server becomes reachable within ~15 s.
    """
    inspect = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Running}}", QDRANT_CONTAINER_NAME],
        capture_output=True, text=True,
    )
    if inspect.returncode == 0 and inspect.stdout.strip() == "true":
        return True  # already running

    if inspect.returncode == 0:
        # Container exists but stopped — ensure restart policy is set before starting
        subprocess.run(
            ["docker", "update", "--restart", "unless-stopped", QDRANT_CONTAINER_NAME],
            capture_output=True,
        )
        subprocess.run(["docker", "start", QDRANT_CONTAINER_NAME], capture_output=True)
    else:
        # Create and start a new container
        subprocess.run(
            [
                "docker", "run", "-d",
                "--name", QDRANT_CONTAINER_NAME,
                "-p", "6333:6333",
                "--restart", "unless-stopped",
                "-v", f"{storage_path}:/qdrant/storage:z",
                QDRANT_IMAGE,
            ],
            check=True,
            capture_output=True,
        )

    # Wait up to 15 s for the health endpoint
    for _ in range(30):
        if _ping_qdrant():
            return True
        time.sleep(0.5)
    return False


def _resolve_qdrant_url(storage_path: Path) -> str | None:
    """Determine the Qdrant server URL to use, or None for embedded mode.

    Priority:
      1. QDRANT_URL env var — explicit override (custom server / Qdrant Cloud)
      2. localhost:6333 already responding — use it (user running Qdrant manually)
      3. Docker daemon available — start memory-bank-qdrant container and use it
      4. None — fall back to embedded mode
    """
    env_url = os.environ.get("QDRANT_URL")
    if env_url:
        return env_url

    if _ping_qdrant():
        return QDRANT_DOCKER_URL

    if _docker_daemon_running():
        from rich.console import Console
        Console(stderr=True).print(
            "[dim]→ Starting Qdrant via Docker "
            f"({QDRANT_CONTAINER_NAME} on localhost:6333)…[/dim]"
        )
        if _ensure_qdrant_container(storage_path):
            return QDRANT_DOCKER_URL
        Console(stderr=True).print(
            "[yellow]⚠ Docker container failed to start — "
            "falling back to embedded Qdrant.[/yellow]"
        )

    return None  # embedded fallback


class ServerUnreachableError(Exception):
    """Raised when QDRANT_URL is explicitly set but the server does not respond."""

    def __init__(self, url: str) -> None:
        self.url = url
        super().__init__(
            f"Qdrant server at {url} is unreachable. "
            "Set QDRANT_URL to a reachable server or unset it for embedded mode."
        )


class EmbeddedTooLargeError(Exception):
    """Raised when embedded mode would load a very large collection into RAM."""

    def __init__(self, count: int, threshold: int) -> None:
        self.count = count
        self.threshold = threshold
        super().__init__(
            f"Collection has {count:,} points (>{threshold:,}). "
            "Embedded mode would load it all into RAM. "
            "Start a Qdrant server or set MEMORY_BANK_ALLOW_EMBEDDED=1 to proceed."
        )


def _embedded_point_count(db_path: Path) -> int | None:
    """Count points via SQLite without loading the collection; None if unreadable."""
    import sqlite3

    try:
        with EmbeddedReader(db_path) as reader:
            return reader.count()
    except DatabaseLockedError:
        return None
    except (FileNotFoundError, sqlite3.OperationalError):
        return 0


def check_ingest_preflight(db_path: Path | None, state: IngestState) -> None:
    """Fail fast before an ingest if it cannot reach a sensible backend.

    Only ingest calls this: search, recall and MCP go through
    ``_resolve_qdrant_url`` and must keep their silent embedded fallback.
    """
    explicit_url = os.environ.get("QDRANT_URL")
    if explicit_url:
        if not _ping_qdrant(explicit_url):
            raise ServerUnreachableError(explicit_url)
        return

    if _ping_qdrant() or _docker_daemon_running():
        return

    if os.environ.get("MEMORY_BANK_ALLOW_EMBEDDED", "").strip().lower() in {"1", "true", "yes"}:
        return

    count = state.get_point_count()
    if count < LARGE_COLLECTION_THRESHOLD:
        # The state count can drift low (it only tracks inserts since it was
        # last seeded), so verify against the store before trusting it.
        embedded_count = _embedded_point_count(db_path or get_db_path())
        if embedded_count is None:
            return
        count = max(count, embedded_count)

    if count > LARGE_COLLECTION_THRESHOLD:
        raise EmbeddedTooLargeError(count, LARGE_COLLECTION_THRESHOLD)


def ensure_collection(client: QdrantClient, *, server: bool) -> None:
    """Create the chat_history collection if missing, plus payload indexes on a server."""
    existing = {c.name for c in client.get_collections().collections}
    if COLLECTION not in existing:
        client.create_collection(
            collection_name=COLLECTION,
            vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
        )
    # Payload indexes speed up filtered queries and only work in server mode.
    if server:
        from qdrant_client.models import PayloadSchemaType
        for field in ("source", "project", "role", "session_id", "category"):
            try:
                client.create_payload_index(
                    collection_name=COLLECTION,
                    field_name=field,
                    field_schema=PayloadSchemaType.KEYWORD,
                )
            except Exception as exc:
                # Qdrant raises when the index already exists — safe to ignore.
                # Re-raise anything that doesn't look like an "already exists" error.
                if "already exists" not in str(exc).lower():
                    raise


# Qdrant's default optimizers.indexing_threshold (KB). Restored after a bulk
# upload; see copy_points().
DEFAULT_INDEXING_THRESHOLD = 10_000


class EmbeddedReader:
    """Stream points out of an embedded store without loading it into memory.

    ``QdrantClient(path=...)`` reads the entire collection into RAM on open
    (every payload plus every vector as Python objects) and re-sorts all IDs on
    each ``scroll`` call, which is quadratic over a full copy. This reads the
    SQLite file qdrant-client writes (``collection/<name>/storage.sqlite``,
    one pickled ``PointStruct`` per row) a batch at a time instead, holding the
    same ``.lock`` qdrant-client uses so nothing else writes meanwhile.

    Use as a context manager; raises DatabaseLockedError if another process
    has the store open.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self.sqlite_path = self.path / "collection" / COLLECTION / "storage.sqlite"
        self._lock_file = None
        self._conn = None

    def __enter__(self) -> EmbeddedReader:
        import sqlite3

        import portalocker

        lock_path = self.path / ".lock"
        if lock_path.exists():
            self._lock_file = open(lock_path, "r+")
            try:
                portalocker.lock(
                    self._lock_file,
                    portalocker.LockFlags.EXCLUSIVE | portalocker.LockFlags.NON_BLOCKING,
                )
            except portalocker.exceptions.LockException as exc:
                self._lock_file.close()
                self._lock_file = None
                raise DatabaseLockedError(
                    f"The embedded store at {self.path} is in use by another process."
                ) from exc
        if self.sqlite_path.exists():
            self._conn = sqlite3.connect(f"file:{self.sqlite_path}?mode=ro", uri=True)
        return self

    def __exit__(self, *exc) -> None:
        if self._conn is not None:
            self._conn.close()
        if self._lock_file is not None:
            import portalocker

            portalocker.unlock(self._lock_file)
            self._lock_file.close()

    def count(self) -> int:
        """Row count: exact unless an older qdrant-client left duplicate rows."""
        if self._conn is None:
            return 0
        return self._conn.execute("SELECT COUNT(*) FROM points").fetchone()[0]

    def batches(self, batch_size: int = 256) -> Iterator[list[PointStruct]]:
        """Yield points in batches, newest row first, skipping superseded duplicates."""
        import pickle

        from qdrant_client.local.utils import normalize_point_id

        if self._conn is None:
            return
        seen: set = set()
        cursor = self._conn.execute("SELECT point FROM points ORDER BY rowid DESC")
        while rows := cursor.fetchmany(batch_size):
            batch = []
            for (blob,) in rows:
                point = pickle.loads(blob)
                pid = normalize_point_id(point.id)
                if pid in seen:
                    continue  # an older row for a point already yielded
                seen.add(pid)
                batch.append(PointStruct(id=pid, vector=point.vector, payload=point.payload))
            if batch:
                yield batch


def iter_client_batches(client: QdrantClient, batch_size: int = 256) -> Iterator[list[PointStruct]]:
    """Yield the collection's points in batches via scroll (for a server source)."""
    offset = None
    while True:
        points, offset = client.scroll(
            collection_name=COLLECTION,
            limit=batch_size,
            offset=offset,
            with_payload=True,
            with_vectors=True,
        )
        if points:
            yield [PointStruct(id=p.id, vector=p.vector, payload=p.payload) for p in points]
        if offset is None:
            break


def copy_points(
    batches: Iterable[list[PointStruct]],
    dst: QdrantClient,
    *,
    dst_is_server: bool,
    on_batch: Callable[[int], None] | None = None,
    pause: float = 0.0,
) -> int:
    """Upsert every batch from *batches* into the chat_history collection of *dst*.

    Vectors and payloads are written as given, so nothing is re-embedded and
    soft-deleted points stay soft-deleted. Points are keyed by message ID, so
    this merges into whatever *dst* already holds: a point present in both is
    overwritten, and re-running is safe.

    On a server destination, HNSW indexing is switched off for the duration
    (Qdrant's recommended bulk-upload setup) so the server isn't rebuilding
    its index on every core while the upload runs; it's restored afterwards,
    even on error or Ctrl+C, and Qdrant then indexes once in the background.
    Each upsert waits for the server to apply it, which keeps the client from
    racing ahead. *pause* adds a sleep between batches to throttle further.

    Calls ``on_batch(n)`` after each batch of *n* points is written.
    Returns the number of points copied.
    """
    from qdrant_client.models import OptimizersConfigDiff

    ensure_collection(dst, server=dst_is_server)

    restore_threshold = None
    if dst_is_server:
        current = dst.get_collection(COLLECTION).config.optimizer_config.indexing_threshold
        # 0 means a previous run was killed before it could restore — use the default.
        restore_threshold = current or DEFAULT_INDEXING_THRESHOLD
        dst.update_collection(
            collection_name=COLLECTION,
            optimizers_config=OptimizersConfigDiff(indexing_threshold=0),
        )

    copied = 0
    try:
        for batch in batches:
            dst.upsert(collection_name=COLLECTION, points=batch, wait=True)
            copied += len(batch)
            if on_batch is not None:
                on_batch(len(batch))
            if pause:
                time.sleep(pause)
    finally:
        if restore_threshold is not None:
            dst.update_collection(
                collection_name=COLLECTION,
                optimizers_config=OptimizersConfigDiff(indexing_threshold=restore_threshold),
            )
    return copied


def copy_collection(
    src: QdrantClient,
    dst: QdrantClient,
    *,
    dst_is_server: bool,
    batch_size: int = 256,
    on_batch: Callable[[int], None] | None = None,
) -> int:
    """Copy *src*'s chat_history collection into *dst* (see copy_points)."""
    return copy_points(
        iter_client_batches(src, batch_size), dst, dst_is_server=dst_is_server, on_batch=on_batch
    )


def parse_time_expr(expr: str) -> str:
    """
    Parse a time expression to an ISO 8601 UTC string.

    Accepts:
      - Relative: "7d", "30d", "2w", "1y"
      - Absolute: "2025-01-01", "2025-01-01T12:00:00", or any dateutil-parseable string
    Returns an ISO 8601 string like "2025-01-01T00:00:00+00:00".
    """
    expr = expr.strip()
    m = re.fullmatch(r"(\d+)([hdwmy])", expr, re.IGNORECASE)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        if unit == "h":
            dt = datetime.now(timezone.utc) - timedelta(hours=n)
            return dt.isoformat()
        delta_map = {"d": 1, "w": 7, "m": 30, "y": 365}
        dt = datetime.now(timezone.utc) - timedelta(days=n * delta_map[unit])
        return dt.isoformat()
    # Absolute date — parse with dateutil
    from dateutil import parser as dtp
    dt = dtp.parse(expr)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _load_embedder():
    """
    Load fastembed TextEmbedding. Downloads the model on first use (~25 MB from HuggingFace).
    Returns None if the network is unavailable or model download fails.
    """
    try:
        from fastembed import TextEmbedding
        return TextEmbedding(EMBEDDING_MODEL)
    except Exception:
        return None


def _hash_embed(text: str, dim: int = VECTOR_SIZE) -> list[float]:
    """
    Offline fallback: deterministic hash-based embedding.
    Not as accurate as neural embeddings but works without internet access.
    Splits text into trigrams, hashes them, and accumulates into a float vector.
    """
    vec = [0.0] * dim
    words = text.lower().split()
    tokens = words + [a + b for a, b in zip(words, words[1:])]
    if not tokens:
        tokens = [text[:64]]
    for token in tokens:
        digest = hashlib.sha256(token.encode()).digest()
        for i in range(0, min(len(digest), dim * 4), 4):
            idx = (i // 4) % dim
            val = struct.unpack_from("<f", digest, i % (len(digest) - 3))[0]
            if math.isfinite(val):
                vec[idx] += val
    # L2 normalize
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


class MemoryDB:
    """Qdrant collection wrapper supporting embedded and server (Docker) mode.

    On construction, ``_resolve_qdrant_url`` checks for a running Qdrant server
    and auto-starts a Docker container if Docker is available.  If neither is
    possible, embedded mode is used as a fallback.

    The Qdrant client is opened and closed per operation via ``_connect()``,
    allowing the CLI and UI server to share storage without holding long locks.
    The fastembed model is cached on the instance so it only loads once.
    """

    def __init__(self, path: Path | None = None):
        self.path = path or get_db_path()
        self.path.mkdir(parents=True, exist_ok=True)
        self._url: str | None = _resolve_qdrant_url(self.path)
        self._embedder = None   # loaded on first call to _embed()
        self._embedder_loaded = False
        self._embed_source = ""  # provenance of the most recent _embed() call
        self._collections_verified = False

    @property
    def mode(self) -> str:
        """Return 'server' or 'embedded'."""
        return "server" if self._url else "embedded"

    @contextmanager
    def _connect(self) -> Generator[QdrantClient, None, None]:
        """Acquire the Qdrant client for the duration of an operation."""
        client: QdrantClient | None = None
        try:
            if self._url:
                client = QdrantClient(url=self._url, timeout=30)
            else:
                # Embedded mode — intercept the 20k UserWarning and surface it cleanly
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    try:
                        client = QdrantClient(path=str(self.path))
                    except RuntimeError as exc:
                        if "already accessed by another instance" in str(exc):
                            raise DatabaseLockedError(
                                f"Database is locked by another process.\n"
                                f"Storage path: {self.path}\n"
                                f"If the UI server is running, stop it with "
                                f"'memory-bank ui stop' or Ctrl+C,\n"
                                f"or use the UI's built-in search at http://127.0.0.1:6333."
                            ) from exc
                        raise
                for w in caught:
                    if (
                        issubclass(w.category, UserWarning)
                        and "Local mode is not recommended" in str(w.message)
                    ):
                        from rich.console import Console
                        Console(stderr=True).print(
                            "[yellow]⚠ Collection exceeds 20k points — embedded Qdrant "
                            "may be slow. Install Docker to enable automatic server mode.[/yellow]"
                        )
                    else:
                        warnings.warn_explicit(
                            w.message, w.category, w.filename, w.lineno
                        )
            if not self._collections_verified:
                self._ensure_collection(client)
                self._collections_verified = True
            yield client
        finally:
            if client is not None:
                client.close()

    def _ensure_collection(self, client: QdrantClient) -> None:
        ensure_collection(client, server=bool(self._url))

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def upsert(self, messages: list[ChatMessage]) -> tuple[int, int]:
        """Insert messages that don't exist yet. Returns (inserted, skipped)."""
        if not messages:
            return 0, 0

        # Check which IDs already exist (brief lock)
        with self._connect() as client:
            existing_ids = self._existing_ids(client, {m.id for m in messages})

        new_msgs = [m for m in messages if m.id not in existing_ids]

        if not new_msgs:
            return 0, len(messages)

        # Embed outside the lock — this is the slow part
        texts = [m.content for m in new_msgs]
        vectors = self._embed(texts)

        # Record which embedder produced each vector. Hash-fallback vectors are
        # not comparable to neural vectors in the same cosine space, so tagging
        # provenance makes a mixed collection diagnosable (and lets a future
        # re-embed pass find and upgrade the offline-ingested points).
        points = [
            PointStruct(
                id=_id_to_uint(m.id),
                vector=vec,
                payload={**m.to_payload(), "embed_model": self._embed_source},
            )
            for m, vec in zip(new_msgs, vectors)
        ]

        # Write points (brief lock)
        with self._connect() as client:
            client.upsert(collection_name=COLLECTION, points=points)

        return len(new_msgs), len(messages) - len(new_msgs)

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def search(
        self,
        query: str,
        limit: int = 10,
        source: str | None = None,
        project: str | None = None,
        role: str | None = None,
        session_id: str | None = None,
        since: str | None = None,
        before: str | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Semantic search with optional metadata and time filters.

        ``since`` and ``before`` are ISO 8601 strings (use :func:`parse_time_expr`
        to convert human-friendly expressions first).  Timestamps are stored as
        ISO strings so comparison is lexicographic — which works correctly as long
        as all timestamps share the same format (guaranteed by the ingestors).
        """
        # Embed outside the lock
        query_vec = self._embed([query])[0]
        flt = self._build_filter(
            source=source, project=project, role=role, session_id=session_id,
            category=category,
        )

        # When time filters are active, over-fetch to compensate for post-filtering.
        fetch_limit = limit * 8 if (since or before) else limit

        with self._connect() as client:
            response = client.query_points(
                collection_name=COLLECTION,
                query=query_vec,
                query_filter=flt,
                limit=fetch_limit,
                with_payload=True,
            )

        results = [{"score": r.score, **r.payload} for r in response.points]

        # Post-filter by timestamp (ISO string lexicographic comparison is correct
        # for consistently-formatted timestamps from our ingestors).
        if since:
            results = [r for r in results if (r.get("timestamp") or "") >= since]
        if before:
            results = [r for r in results if (r.get("timestamp") or "") <= before]

        return results[:limit]

    # ------------------------------------------------------------------
    # Context fetch (for --context N in search)
    # ------------------------------------------------------------------

    def get_context(
        self,
        session_id: str,
        timestamp: str,
        n: int = 3,
    ) -> list[dict[str, Any]]:
        """
        Return the N messages before and N messages after *timestamp* within
        *session_id*, ordered chronologically.  The matched message itself is
        NOT included (the caller already has it).
        """
        all_msgs = self.get_session(session_id)
        if not all_msgs:
            return []

        timestamps = [m.get("timestamp", "") for m in all_msgs]
        # Find the index of the closest message
        try:
            idx = timestamps.index(timestamp)
        except ValueError:
            # Timestamp not found exactly — parse and find nearest by time delta.
            def _ts_seconds(ts: str) -> float:
                try:
                    from dateutil import parser as dtp
                    return dtp.parse(ts).timestamp()
                except Exception:
                    return 0.0
            target_sec = _ts_seconds(timestamp)
            idx = min(range(len(timestamps)), key=lambda i: abs(_ts_seconds(timestamps[i]) - target_sec))

        start = max(0, idx - n)
        end = min(len(all_msgs), idx + n + 1)
        return [m for i, m in enumerate(all_msgs[start:end]) if (start + i) != idx]

    # ------------------------------------------------------------------
    # Session operations
    # ------------------------------------------------------------------

    def get_session(self, session_id: str) -> list[dict[str, Any]]:
        """Return all messages from a session, sorted chronologically."""
        flt = Filter(
            must=[FieldCondition(key="session_id", match=MatchValue(value=session_id))],
            must_not=[FieldCondition(key="is_deleted", match=MatchValue(value=True))],
        )
        records: list[dict[str, Any]] = []
        with self._connect() as client:
            offset = None
            while True:
                batch, offset = client.scroll(
                    collection_name=COLLECTION,
                    scroll_filter=flt,
                    limit=500,
                    offset=offset,
                    with_payload=True,
                )
                records.extend(r.payload for r in batch)
                if offset is None:
                    break
        records.sort(key=lambda r: r.get("timestamp", ""))
        return records

    def list_sessions(
        self,
        source: str | None = None,
        project: str | None = None,
        since: str | None = None,
        before: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        List all sessions with metadata (id, project, source, date, message count).
        Returns sessions sorted newest-first.
        """
        flt = self._build_filter(source=source, project=project)

        sessions: dict[str, dict[str, Any]] = {}
        with self._connect() as client:
            offset = None
            while True:
                batch, offset = client.scroll(
                    collection_name=COLLECTION,
                    scroll_filter=flt,
                    limit=1000,
                    offset=offset,
                    with_payload=[
                        "session_id", "source", "project", "timestamp",
                        "role", "content", "model", "git_branch",
                    ],
                )
                for r in batch:
                    p = r.payload
                    ts = p.get("timestamp", "")
                    # Apply time filters
                    if since and ts < since:
                        continue
                    if before and ts > before:
                        continue
                    sid = p.get("session_id", "")
                    if sid not in sessions:
                        sessions[sid] = {
                            "session_id": sid,
                            "source": p.get("source", ""),
                            "project": p.get("project", ""),
                            "first_ts": ts,
                            "last_ts": ts,
                            "message_count": 0,
                            "title": "",
                            "title_ts": "",
                            "model": "",
                        }
                    s = sessions[sid]
                    s["message_count"] += 1
                    if ts < s["first_ts"]:
                        s["first_ts"] = ts
                    if ts > s["last_ts"]:
                        s["last_ts"] = ts
                    # Grab title from chronologically first user message
                    if p.get("role") == "user" and ts and (not s["title_ts"] or ts < s["title_ts"]):
                        text = (p.get("content") or "").strip()
                        if text:
                            s["title"] = text[:120] + ("..." if len(text) > 120 else "")
                            s["title_ts"] = ts
                    # Grab model from first message that has it
                    if not s["model"] and p.get("model"):
                        s["model"] = p["model"]
                if offset is None:
                    break

        result = sorted(sessions.values(), key=lambda s: s["last_ts"], reverse=True)
        if limit:
            result = result[:limit]
        for s in result:
            s.pop("title_ts", None)
        return result

    def list_summarized_session_ids(self, since: str | None = None) -> set[str]:
        """Return session_ids that already have a stored summary record."""
        flt = self._build_filter(role="summary")
        session_ids: set[str] = set()
        with self._connect() as client:
            offset = None
            while True:
                batch, offset = client.scroll(
                    collection_name=COLLECTION,
                    scroll_filter=flt,
                    limit=500,
                    offset=offset,
                    with_payload=["session_id", "timestamp"],
                )
                for r in batch:
                    if since and r.payload.get("timestamp", "") < since:
                        continue
                    session_ids.add(r.payload.get("session_id", ""))
                if offset is None:
                    break
        return session_ids

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        with self._connect() as client:
            flt = self._build_filter()
            count = client.count(COLLECTION, count_filter=flt).count

            # Count by source via scroll
            source_counts: dict[str, int] = {}
            offset = None
            while True:
                records, offset = client.scroll(
                    collection_name=COLLECTION,
                    scroll_filter=flt,
                    limit=1000,
                    offset=offset,
                    with_payload=["source"],
                )
                for r in records:
                    src = r.payload.get("source", "unknown")
                    source_counts[src] = source_counts.get(src, 0) + 1
                if offset is None:
                    break

        if not self._embedder_loaded:
            self._embedder = _load_embedder()
            self._embedder_loaded = True
        embedding_status = "neural (BAAI/bge-small-en-v1.5)" if self._embedder else "hash-based fallback (offline)"
        return {
            "total_messages": count,
            "by_source": source_counts,
            "db_path": str(self.path),
            "collection": COLLECTION,
            "embedding_model": embedding_status,
        }

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------

    def delete_by_source(self, source: str, hard: bool = False) -> int:
        """Delete all messages from a given source. Soft delete by default; hard=True removes permanently."""
        if hard:
            with self._connect() as client:
                before_count = client.count(COLLECTION).count
                client.delete(
                    collection_name=COLLECTION,
                    points_selector=Filter(
                        must=[FieldCondition(key="source", match=MatchValue(value=source))]
                    ),
                )
                after_count = client.count(COLLECTION).count
            return before_count - after_count

        deleted_at = datetime.now(timezone.utc).isoformat()
        to_update: list[int] = []
        with self._connect() as client:
            offset = None
            while True:
                batch, offset = client.scroll(
                    collection_name=COLLECTION,
                    scroll_filter=Filter(
                        must=[FieldCondition(key="source", match=MatchValue(value=source))],
                        must_not=[FieldCondition(key="is_deleted", match=MatchValue(value=True))],
                    ),
                    limit=1000,
                    offset=offset,
                    with_payload=False,
                    with_vectors=False,
                )
                to_update.extend(r.id for r in batch)
                if offset is None:
                    break

        if not to_update:
            return 0

        with self._connect() as client:
            client.set_payload(
                collection_name=COLLECTION,
                payload={"is_deleted": True, "deleted_at": deleted_at},
                points=to_update,
            )
        return len(to_update)

    def delete_before(
        self,
        timestamp_iso: str,
        source: str | None = None,
        hard: bool = False,
    ) -> int:
        """
        Delete messages with timestamp < *timestamp_iso*.
        Optionally scope to a single source. Soft delete by default; hard=True removes permanently.
        """
        must: list[FieldCondition] = []
        if source:
            must.append(FieldCondition(key="source", match=MatchValue(value=source)))

        if hard:
            to_delete: list[int] = []
            flt = Filter(must=must)
            with self._connect() as client:
                offset = None
                while True:
                    batch, offset = client.scroll(
                        collection_name=COLLECTION,
                        scroll_filter=flt,
                        limit=1000,
                        offset=offset,
                        with_payload=["timestamp"],
                        with_vectors=False,
                    )
                    for r in batch:
                        if r.payload.get("timestamp", "") < timestamp_iso:
                            to_delete.append(r.id)
                    if offset is None:
                        break
            if not to_delete:
                return 0
            with self._connect() as client:
                for i in range(0, len(to_delete), 1000):
                    client.delete(
                        collection_name=COLLECTION,
                        points_selector=to_delete[i : i + 1000],
                    )
            return len(to_delete)

        # Soft delete path
        deleted_at = datetime.now(timezone.utc).isoformat()
        to_update: list[int] = []
        flt = Filter(
            must=must,
            must_not=[FieldCondition(key="is_deleted", match=MatchValue(value=True))],
        )
        with self._connect() as client:
            offset = None
            while True:
                batch, offset = client.scroll(
                    collection_name=COLLECTION,
                    scroll_filter=flt,
                    limit=1000,
                    offset=offset,
                    with_payload=["timestamp"],
                    with_vectors=False,
                )
                for r in batch:
                    if r.payload.get("timestamp", "") < timestamp_iso:
                        to_update.append(r.id)
                if offset is None:
                    break

        if not to_update:
            return 0

        with self._connect() as client:
            client.set_payload(
                collection_name=COLLECTION,
                payload={"is_deleted": True, "deleted_at": deleted_at},
                points=to_update,
            )
        return len(to_update)

    def delete_session(
        self,
        session_id: str,
        *,
        exclude_role: str | None = None,
        hard: bool = False,
    ) -> int:
        """
        Delete every message belonging to *session_id*.

        `exclude_role` keeps records of that role — used by distill --replace-raw so
        the summary written for a session survives the deletion of its raw messages.
        Soft delete by default; hard=True removes permanently.
        """
        must: list[FieldCondition] = [
            FieldCondition(key="session_id", match=MatchValue(value=session_id))
        ]
        must_not: list[FieldCondition] = []
        if exclude_role:
            must_not.append(FieldCondition(key="role", match=MatchValue(value=exclude_role)))

        if hard:
            flt = Filter(must=must, must_not=must_not or None)
            to_delete: list[int] = []
            with self._connect() as client:
                offset = None
                while True:
                    batch, offset = client.scroll(
                        collection_name=COLLECTION,
                        scroll_filter=flt,
                        limit=1000,
                        offset=offset,
                        with_payload=False,
                        with_vectors=False,
                    )
                    to_delete.extend(r.id for r in batch)
                    if offset is None:
                        break

            if not to_delete:
                return 0

            with self._connect() as client:
                for i in range(0, len(to_delete), 1000):
                    client.delete(
                        collection_name=COLLECTION,
                        points_selector=to_delete[i : i + 1000],
                    )
            return len(to_delete)

        # Soft delete path — skip anything already soft-deleted so repeat runs
        # don't reset deleted_at and restart the 90-day purge clock.
        deleted_at = datetime.now(timezone.utc).isoformat()
        flt = Filter(
            must=must,
            must_not=must_not
            + [FieldCondition(key="is_deleted", match=MatchValue(value=True))],
        )
        to_update: list[int] = []
        with self._connect() as client:
            offset = None
            while True:
                batch, offset = client.scroll(
                    collection_name=COLLECTION,
                    scroll_filter=flt,
                    limit=1000,
                    offset=offset,
                    with_payload=False,
                    with_vectors=False,
                )
                to_update.extend(r.id for r in batch)
                if offset is None:
                    break

        if not to_update:
            return 0

        with self._connect() as client:
            client.set_payload(
                collection_name=COLLECTION,
                payload={"is_deleted": True, "deleted_at": deleted_at},
                points=to_update,
            )
        return len(to_update)

    def purge_expired(self, days: int = 90) -> int:
        """Hard-delete points that were soft-deleted more than `days` days ago."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        to_delete: list[int] = []

        with self._connect() as client:
            offset = None
            while True:
                batch, offset = client.scroll(
                    collection_name=COLLECTION,
                    scroll_filter=Filter(
                        must=[FieldCondition(key="is_deleted", match=MatchValue(value=True))]
                    ),
                    limit=1000,
                    offset=offset,
                    with_payload=["deleted_at"],
                    with_vectors=False,
                )
                for r in batch:
                    deleted_at = r.payload.get("deleted_at", "")
                    if deleted_at and deleted_at < cutoff:
                        to_delete.append(r.id)
                if offset is None:
                    break

        if not to_delete:
            return 0

        with self._connect() as client:
            for i in range(0, len(to_delete), 1000):
                client.delete(
                    collection_name=COLLECTION,
                    points_selector=to_delete[i : i + 1000],
                )
        return len(to_delete)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _embed(self, texts: list[str]) -> list[list[float]]:
        if not self._embedder_loaded:
            self._embedder = _load_embedder()
            self._embedder_loaded = True
            if self._embedder is None:
                import sys
                print(
                    "[warning] fastembed model unavailable (no internet?). "
                    "Using hash-based fallback embeddings — semantic search quality will be reduced, "
                    "and these vectors are not comparable to neural ones in the same collection. "
                    "Because ingest de-duplicates by content, simply re-running ingest once online "
                    "will NOT upgrade these points — delete the offline-ingested data and re-ingest "
                    "(e.g. 'memory-bank delete <source>' then ingest) to get full quality.",
                    file=sys.stderr,
                )
        if self._embedder is not None:
            self._embed_source = f"neural:{EMBEDDING_MODEL}"
            return [vec.tolist() for vec in self._embedder.embed(texts)]
        self._embed_source = "hash"
        return [_hash_embed(t) for t in texts]

    def _existing_ids(self, client: QdrantClient, ids: set[str]) -> set[str]:
        uint_ids = [_id_to_uint(i) for i in ids]
        results = client.retrieve(
            collection_name=COLLECTION,
            ids=uint_ids,
            with_payload=["id"],
        )
        return {r.payload["id"] for r in results}

    def _build_filter(self, **kwargs: str | None) -> Filter:
        must = [
            FieldCondition(key=k, match=MatchValue(value=v))
            for k, v in kwargs.items()
            if v is not None
        ]
        must_not = [FieldCondition(key="is_deleted", match=MatchValue(value=True))]
        return Filter(must=must, must_not=must_not)


def _id_to_uint(hex_id: str) -> int:
    """Convert a 64-char hex SHA-256 to a uint64 by taking the first 16 hex chars."""
    return int(hex_id[:16], 16)
