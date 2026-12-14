"""Zero-trust artifact storage (spec §8.1): MinIO primary + PostgreSQL fallback.

Layout::

    users/{auth.user_id}/sessions/{session_id}/branches/{branch_id}/artifacts/{artifact_id}/{name}

* Metadata always lives in PG ``artifacts`` (RLS + explicit ``user_id`` filters).
* Small objects (< 64 KiB) may be inlined into ``artifact_blobs`` (``inline_small_objects``).
* When MinIO errors or times out on PUT, objects up to 10 MiB transparently fall back
  to ``artifact_blobs``; larger objects fail with :class:`AdapterUnavailableError`.
* Every read / presign re-checks ownership; foreign artifacts are *not found*.

:class:`MinioWithPgFallbackAdapter` composes an :class:`ObjectStorage` and an
:class:`ArtifactMetadataStore`. :class:`InMemoryArtifactStoreAdapter` uses the same
logic with in-memory twins plus a ``simulate_minio_outage`` switch, so the fallback
path is exercised deterministically in tests.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import logging
import mimetypes
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Protocol

from agent_harness.adapters.outbound._common import (
    AdapterUnavailableError,
    require_auth,
    require_uuid,
    tenant_transaction,
)
from agent_harness.domain.artifact import (
    INLINE_BLOB_THRESHOLD_BYTES,
    PG_BLOB_MAX_BYTES,
    ArtifactRef,
    AttachmentStatus,
    PresignedTicket,
    StorageBackend,
    TicketMethod,
    build_object_key,
    normalize_virtual_path,
    object_key_prefix,
)
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import is_uuid, new_id, utcnow
from agent_harness.domain.errors import (
    ArtifactNotFoundError,
    SessionNotFoundError,
    ValidationError,
)

__all__ = [
    "ArtifactMetadataStore",
    "InMemoryArtifactMetadataStore",
    "InMemoryArtifactStoreAdapter",
    "InMemoryObjectStorage",
    "MAX_READ_TICKET_TTL",
    "MAX_UPLOAD_TICKET_TTL",
    "MinioObjectStorage",
    "MinioWithPgFallbackAdapter",
    "ObjectStorage",
    "PgArtifactMetadataStore",
]

logger = logging.getLogger(__name__)

MAX_UPLOAD_TICKET_TTL = 300  # spec §8.1: 5-minute single-object PUT
MAX_READ_TICKET_TTL = 120  # spec §8.1: 2-minute single-object GET
DEFAULT_MAX_OBJECT_BYTES = 512 * 1024 * 1024
_FILENAME_BAD = re.compile(r"[^\w.\-() ]+", re.UNICODE)


def safe_filename(name: str) -> str:
    """Reduce an arbitrary name to one safe object-key segment."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if ord(ch) >= 0x20)
    base = _FILENAME_BAD.sub("_", base).strip(" .")
    return (base or "file")[:200]


def guess_content_type(path: str) -> str:
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


# =============================================================================================
# Object storage
# =============================================================================================


class ObjectStorage(Protocol):
    async def put_object(self, key: str, data: bytes, content_type: str) -> None: ...

    async def get_object(self, key: str) -> bytes: ...

    async def remove_object(self, key: str) -> None: ...

    def presigned_get(self, key: str, ttl: timedelta) -> str: ...

    def presigned_put(self, key: str, ttl: timedelta) -> str: ...


class MinioObjectStorage:
    """Async facade over the (blocking) ``minio.Minio`` client.

    Construct the client with an explicit ``region`` so presigning never needs a
    network round trip. Only the Main Agent / BFF hold these credentials.
    """

    def __init__(self, client: Any, bucket: str) -> None:
        self._client = client
        self._bucket = bucket
        self._bucket_ready = False

    def _ensure_bucket_sync(self) -> None:
        if self._bucket_ready:
            return
        if (
            hasattr(self._client, "bucket_exists")
            and hasattr(self._client, "make_bucket")
            and not self._client.bucket_exists(self._bucket)
        ):
            self._client.make_bucket(self._bucket)
        self._bucket_ready = True

    async def put_object(self, key: str, data: bytes, content_type: str) -> None:
        import io

        def _put() -> None:
            self._ensure_bucket_sync()
            self._client.put_object(
                self._bucket,
                key,
                io.BytesIO(data),
                len(data),
                content_type=content_type,
            )

        await asyncio.to_thread(_put)

    async def get_object(self, key: str) -> bytes:
        def _read() -> bytes:
            response = self._client.get_object(self._bucket, key)
            try:
                return response.read()
            finally:
                response.close()
                response.release_conn()

        return await asyncio.to_thread(_read)

    async def remove_object(self, key: str) -> None:
        await asyncio.to_thread(self._client.remove_object, self._bucket, key)

    def presigned_get(self, key: str, ttl: timedelta) -> str:
        return self._client.presigned_get_object(self._bucket, key, expires=ttl)

    def presigned_put(self, key: str, ttl: timedelta) -> str:
        return self._client.presigned_put_object(self._bucket, key, expires=ttl)


class InMemoryObjectStorage:
    """MinIO twin. ``outage = True`` makes every data operation fail."""

    def __init__(self, bucket: str = "agent-artifacts") -> None:
        self.bucket = bucket
        self.outage = False
        self.objects: dict[str, tuple[bytes, str]] = {}

    def _check(self) -> None:
        if self.outage:
            raise AdapterUnavailableError("simulated MinIO outage")

    async def put_object(self, key: str, data: bytes, content_type: str) -> None:
        self._check()
        self.objects[key] = (bytes(data), content_type)

    async def get_object(self, key: str) -> bytes:
        self._check()
        if key not in self.objects:
            raise ArtifactNotFoundError(key)
        return self.objects[key][0]

    async def remove_object(self, key: str) -> None:
        self._check()
        self.objects.pop(key, None)

    def presigned_get(self, key: str, ttl: timedelta) -> str:
        return f"memory://{self.bucket}/{key}?method=GET&ttl={int(ttl.total_seconds())}"

    def presigned_put(self, key: str, ttl: timedelta) -> str:
        return f"memory://{self.bucket}/{key}?method=PUT&ttl={int(ttl.total_seconds())}"


# =============================================================================================
# Metadata store
# =============================================================================================


class ArtifactMetadataStore(Protocol):
    async def ensure_session_owned(self, auth: AuthContext, session_id: str) -> None: ...

    async def insert(self, auth: AuthContext, ref: ArtifactRef, blob: bytes | None) -> ArtifactRef:
        """Insert metadata (+ optional PG blob) atomically after an ownership check."""
        ...

    async def get(self, auth: AuthContext, artifact_id: str) -> ArtifactRef: ...

    async def get_blob(self, auth: AuthContext, artifact_id: str) -> bytes: ...

    async def list_for_branches(
        self, auth: AuthContext, session_id: str, branch_ids: Sequence[str]
    ) -> list[ArtifactRef]: ...

    async def set_status(
        self, auth: AuthContext, artifact_id: str, status: AttachmentStatus
    ) -> ArtifactRef: ...


_ARTIFACT_COLS = (
    "id, session_id, user_id, branch_id, node_id, virtual_path, storage_backend, object_key, "
    "content_type, size_bytes, sha256, ingest_status, expires_at, created_at"
)


def _row_to_ref(row: Mapping[str, Any]) -> ArtifactRef:
    def s(v: Any) -> str | None:
        return None if v is None else str(v)

    return ArtifactRef(
        artifact_id=str(row["id"]),
        user_id=row["user_id"],
        session_id=str(row["session_id"]),
        branch_id=str(row["branch_id"]),
        virtual_path=row["virtual_path"],
        storage_backend=StorageBackend(row["storage_backend"]),
        content_type=row["content_type"],
        size_bytes=int(row["size_bytes"]),
        sha256=row["sha256"],
        expires_at=row["expires_at"],
        object_key=s(row["object_key"]),
        node_id=s(row["node_id"]),
        ingest_status=AttachmentStatus(row["ingest_status"]),
        created_at=row.get("created_at"),
    )


class PgArtifactMetadataStore:
    """``artifacts`` / ``artifact_blobs`` over asyncpg; every tx sets the RLS tenant first."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def ensure_session_owned(self, auth: AuthContext, session_id: str) -> None:
        async with tenant_transaction(self._pool, auth) as conn:
            await self._check_session(conn, auth, session_id)

    @staticmethod
    async def _check_session(conn: Any, auth: AuthContext, session_id: str) -> None:
        sid = require_uuid(session_id, SessionNotFoundError)
        found = await conn.fetchval(
            "SELECT 1 FROM sessions WHERE id = $1 AND user_id = $2", sid, auth.user_id
        )
        if not found:
            raise SessionNotFoundError(session_id)

    async def insert(self, auth: AuthContext, ref: ArtifactRef, blob: bytes | None) -> ArtifactRef:
        async with tenant_transaction(self._pool, auth) as conn:
            await self._check_session(conn, auth, ref.session_id)
            created_at = await conn.fetchval(
                "INSERT INTO artifacts (id, session_id, user_id, branch_id, node_id, virtual_path, "
                "storage_backend, object_key, content_type, size_bytes, sha256, ingest_status, "
                "expires_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13) "
                "RETURNING created_at",
                ref.artifact_id,
                ref.session_id,
                auth.user_id,
                ref.branch_id,
                ref.node_id,
                ref.virtual_path,
                ref.storage_backend.value,
                ref.object_key,
                ref.content_type,
                ref.size_bytes,
                ref.sha256,
                ref.ingest_status.value,
                ref.expires_at,
            )
            if blob is not None:
                await conn.execute(
                    "INSERT INTO artifact_blobs (artifact_id, user_id, data) VALUES ($1, $2, $3)",
                    ref.artifact_id,
                    auth.user_id,
                    blob,
                )
        return dataclasses.replace(ref, created_at=created_at)

    async def get(self, auth: AuthContext, artifact_id: str) -> ArtifactRef:
        aid = require_uuid(artifact_id, ArtifactNotFoundError)
        async with tenant_transaction(self._pool, auth) as conn:
            row = await conn.fetchrow(
                f"SELECT {_ARTIFACT_COLS} FROM artifacts WHERE id = $1 AND user_id = $2",
                aid,
                auth.user_id,
            )
        if row is None:
            raise ArtifactNotFoundError(artifact_id)
        return _row_to_ref(row)

    async def get_blob(self, auth: AuthContext, artifact_id: str) -> bytes:
        aid = require_uuid(artifact_id, ArtifactNotFoundError)
        async with tenant_transaction(self._pool, auth) as conn:
            data = await conn.fetchval(
                "SELECT data FROM artifact_blobs WHERE artifact_id = $1 AND user_id = $2",
                aid,
                auth.user_id,
            )
        if data is None:
            raise ArtifactNotFoundError(artifact_id)
        return bytes(data)

    async def list_for_branches(
        self, auth: AuthContext, session_id: str, branch_ids: Sequence[str]
    ) -> list[ArtifactRef]:
        sid = require_uuid(session_id, SessionNotFoundError)
        bids = [b for b in branch_ids if is_uuid(b)]
        if not bids:
            return []
        async with tenant_transaction(self._pool, auth) as conn:
            rows = await conn.fetch(
                f"SELECT {_ARTIFACT_COLS} FROM artifacts WHERE user_id = $1 AND session_id = $2 "
                "AND branch_id = ANY($3::uuid[]) AND expires_at > now() "
                "ORDER BY created_at ASC, id ASC",
                auth.user_id,
                sid,
                bids,
            )
        return [_row_to_ref(r) for r in rows]

    async def set_status(
        self, auth: AuthContext, artifact_id: str, status: AttachmentStatus
    ) -> ArtifactRef:
        aid = require_uuid(artifact_id, ArtifactNotFoundError)
        async with tenant_transaction(self._pool, auth) as conn:
            row = await conn.fetchrow(
                f"UPDATE artifacts SET ingest_status = $3 WHERE id = $1 AND user_id = $2 "
                f"RETURNING {_ARTIFACT_COLS}",
                aid,
                auth.user_id,
                AttachmentStatus(status).value,
            )
        if row is None:
            raise ArtifactNotFoundError(artifact_id)
        return _row_to_ref(row)


SessionOwnershipCheck = Callable[[AuthContext, str], Awaitable[None]]


class InMemoryArtifactMetadataStore:
    """Twin of :class:`PgArtifactMetadataStore`; emulates RLS and the 10 MiB blob CHECK.

    ``session_check`` (e.g. ``session_store.get_session``) enforces session ownership;
    without it any well-formed session id is accepted.
    """

    def __init__(self, session_check: SessionOwnershipCheck | None = None) -> None:
        self._session_check = session_check
        self._rows: dict[str, ArtifactRef] = {}
        self._blobs: dict[str, tuple[str, bytes]] = {}
        self._order: dict[str, int] = {}
        self._lock = asyncio.Lock()

    async def ensure_session_owned(self, auth: AuthContext, session_id: str) -> None:
        require_auth(auth)
        require_uuid(session_id, SessionNotFoundError)
        if self._session_check is not None:
            await self._session_check(auth, session_id)

    async def insert(self, auth: AuthContext, ref: ArtifactRef, blob: bytes | None) -> ArtifactRef:
        await self.ensure_session_owned(auth, ref.session_id)
        if ref.user_id != auth.user_id:
            raise ValidationError("row user_id must match the caller (RLS WITH CHECK)")
        if blob is not None and len(blob) > PG_BLOB_MAX_BYTES:
            raise ValidationError("artifact_blobs row exceeds the 10 MiB CHECK constraint")
        async with self._lock:
            if ref.artifact_id in self._rows:
                raise ValidationError("duplicate artifact id")
            stored = dataclasses.replace(ref, created_at=utcnow())
            self._rows[ref.artifact_id] = stored
            self._order[ref.artifact_id] = len(self._order)
            if blob is not None:
                self._blobs[ref.artifact_id] = (auth.user_id, bytes(blob))
        return stored

    def _owned(self, auth: AuthContext, artifact_id: str) -> ArtifactRef:
        require_auth(auth)
        row = self._rows.get(artifact_id)
        if row is None or row.user_id != auth.user_id:
            raise ArtifactNotFoundError(artifact_id)
        return row

    async def get(self, auth: AuthContext, artifact_id: str) -> ArtifactRef:
        return self._owned(auth, artifact_id)

    async def get_blob(self, auth: AuthContext, artifact_id: str) -> bytes:
        self._owned(auth, artifact_id)
        owner, data = self._blobs.get(artifact_id, (None, None))
        if data is None or owner != auth.user_id:
            raise ArtifactNotFoundError(artifact_id)
        return data

    async def list_for_branches(
        self, auth: AuthContext, session_id: str, branch_ids: Sequence[str]
    ) -> list[ArtifactRef]:
        require_auth(auth)
        wanted = set(branch_ids)
        now = utcnow()
        rows = [
            r
            for r in self._rows.values()
            if r.user_id == auth.user_id
            and r.session_id == session_id
            and r.branch_id in wanted
            and r.expires_at > now
        ]
        return sorted(rows, key=lambda r: self._order[r.artifact_id])

    async def set_status(
        self, auth: AuthContext, artifact_id: str, status: AttachmentStatus
    ) -> ArtifactRef:
        row = self._owned(auth, artifact_id)
        updated = dataclasses.replace(row, ingest_status=AttachmentStatus(status))
        self._rows[artifact_id] = updated
        return updated


# =============================================================================================
# Adapter
# =============================================================================================

FallbackCallback = Callable[[str, BaseException], None]


class MinioWithPgFallbackAdapter:
    """``ArtifactStorePort``: MinIO primary, transparent PG ``artifact_blobs`` fallback."""

    def __init__(
        self,
        storage: ObjectStorage,
        metadata: ArtifactMetadataStore,
        *,
        inline_small_objects: bool = True,
        inline_threshold_bytes: int = INLINE_BLOB_THRESHOLD_BYTES,
        pg_blob_max_bytes: int = PG_BLOB_MAX_BYTES,
        max_object_bytes: int = DEFAULT_MAX_OBJECT_BYTES,
        retention: timedelta = timedelta(days=30),
        minio_timeout_seconds: float = 10.0,
        pg_blob_download_base: str = "/api/v1/artifacts",
        on_fallback: FallbackCallback | None = None,
    ) -> None:
        self._storage = storage
        self._meta = metadata
        self._inline = inline_small_objects
        self._inline_threshold = inline_threshold_bytes
        self._pg_max = min(pg_blob_max_bytes, PG_BLOB_MAX_BYTES)
        self._max_object = max_object_bytes
        self._retention = retention
        self._timeout = minio_timeout_seconds
        self._download_base = pg_blob_download_base.rstrip("/")
        self._on_fallback = on_fallback
        self.fallback_count = 0

    # -- writes --------------------------------------------------------------------------

    async def put_bytes(
        self,
        auth: AuthContext,
        session_id: str,
        branch_id: str,
        virtual_path: str,
        data: bytes,
        content_type: str,
        *,
        node_id: str | None = None,
    ) -> ArtifactRef:
        require_auth(auth)
        require_uuid(session_id, SessionNotFoundError)
        require_uuid(branch_id, ValidationError)
        if node_id is not None:
            require_uuid(node_id, ValidationError)
        path = normalize_virtual_path(virtual_path)
        data = bytes(data)
        if len(data) > self._max_object:
            raise ValidationError(f"artifact exceeds {self._max_object} bytes")
        # Fail fast (before any MinIO write) when the session is not the caller's.
        await self._meta.ensure_session_owned(auth, session_id)

        artifact_id = new_id()
        base = dict(
            artifact_id=artifact_id,
            user_id=auth.user_id,
            session_id=session_id,
            branch_id=branch_id,
            virtual_path=path,
            content_type=content_type or guess_content_type(path),
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            expires_at=utcnow() + self._retention,
            node_id=node_id,
        )

        if self._inline and len(data) < self._inline_threshold:
            ref = ArtifactRef(storage_backend=StorageBackend.PG_BLOB, **base)
            return await self._meta.insert(auth, ref, data)

        key = build_object_key(
            user_id=auth.user_id,
            session_id=session_id,
            branch_id=branch_id,
            artifact_id=artifact_id,
            filename=safe_filename(path),
        )
        try:
            await asyncio.wait_for(
                self._storage.put_object(key, data, base["content_type"]), timeout=self._timeout
            )
        except Exception as exc:
            if len(data) > self._pg_max:
                raise AdapterUnavailableError(
                    f"MinIO unavailable and object exceeds the {self._pg_max}-byte PG fallback cap"
                ) from exc
            self._alert(key, exc)
            ref = ArtifactRef(storage_backend=StorageBackend.PG_BLOB, **base)
            return await self._meta.insert(auth, ref, data)

        ref = ArtifactRef(storage_backend=StorageBackend.MINIO, object_key=key, **base)
        try:
            return await self._meta.insert(auth, ref, None)
        except BaseException:
            try:  # best effort: do not leave an orphaned object behind
                await self._storage.remove_object(key)
            except Exception:  # pragma: no cover - logging only
                logger.warning("failed to remove orphaned object %s", key)
            raise

    def _alert(self, key: str, exc: BaseException) -> None:
        self.fallback_count += 1
        logger.warning("MinIO PUT failed for %s; falling back to PG artifact_blobs: %r", key, exc)
        if self._on_fallback is not None:
            self._on_fallback(key, exc)

    async def register_uploaded_object(
        self,
        auth: AuthContext,
        ticket: PresignedTicket,
        *,
        session_id: str,
        branch_id: str,
        virtual_path: str,
        content_type: str | None = None,
        node_id: str | None = None,
    ) -> ArtifactRef:
        """Record metadata for an object a downstream service PUT via an upload ticket."""
        require_auth(auth)
        if ticket.method is not TicketMethod.PUT or ticket.artifact_id is None:
            raise ValidationError("not an upload ticket")
        prefix = object_key_prefix(user_id=auth.user_id, session_id=session_id, branch_id=branch_id)
        expected = f"{prefix}artifacts/{ticket.artifact_id}/"
        if not ticket.object_key.startswith(expected):
            raise ArtifactNotFoundError(ticket.artifact_id)
        await self._meta.ensure_session_owned(auth, session_id)
        try:
            data = await self._storage.get_object(ticket.object_key)
        except ArtifactNotFoundError:
            raise
        except Exception as exc:
            raise AdapterUnavailableError("MinIO unavailable") from exc
        path = normalize_virtual_path(virtual_path)
        ref = ArtifactRef(
            artifact_id=ticket.artifact_id,
            user_id=auth.user_id,
            session_id=session_id,
            branch_id=branch_id,
            virtual_path=path,
            storage_backend=StorageBackend.MINIO,
            content_type=content_type or guess_content_type(path),
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            expires_at=utcnow() + self._retention,
            object_key=ticket.object_key,
            node_id=node_id,
        )
        return await self._meta.insert(auth, ref, None)

    async def set_ingest_status(
        self, auth: AuthContext, artifact_id: str, status: AttachmentStatus
    ) -> ArtifactRef:
        return await self._meta.set_status(auth, artifact_id, status)

    # -- reads ---------------------------------------------------------------------------

    async def get_ref(self, auth: AuthContext, artifact_id: str) -> ArtifactRef:
        return await self._meta.get(auth, artifact_id)

    async def get_bytes(self, auth: AuthContext, artifact_id: str) -> bytes:
        ref = await self._meta.get(auth, artifact_id)
        if ref.storage_backend is StorageBackend.PG_BLOB:
            return await self._meta.get_blob(auth, artifact_id)
        self._assert_key_owned(auth, ref)
        try:
            data = await asyncio.wait_for(
                self._storage.get_object(ref.object_key or ""), timeout=self._timeout
            )
        except ArtifactNotFoundError:
            raise ArtifactNotFoundError(artifact_id) from None
        except Exception as exc:
            raise AdapterUnavailableError(f"MinIO unavailable reading {artifact_id}") from exc
        if hashlib.sha256(data).hexdigest() != ref.sha256:
            raise AdapterUnavailableError(f"integrity check failed for artifact {artifact_id}")
        return data

    async def list_visible(
        self, auth: AuthContext, session_id: str, branch_ids: Sequence[str], *, prefix: str = "/"
    ) -> list[ArtifactRef]:
        """Latest artifact per virtual path on the given branch chain, under ``prefix``."""
        require_auth(auth)
        rows = await self._meta.list_for_branches(auth, session_id, branch_ids)
        norm = "/" if prefix.strip() in ("", "/") else normalize_virtual_path(prefix)
        latest: dict[str, ArtifactRef] = {}
        for ref in rows:  # creation order: later writes shadow earlier ones
            p = ref.virtual_path
            if norm == "/" or p == norm or p.startswith(norm.rstrip("/") + "/"):
                latest[p] = ref
        return sorted(latest.values(), key=lambda r: r.virtual_path)

    # -- tickets -------------------------------------------------------------------------

    async def issue_scoped_upload_ticket(
        self,
        auth: AuthContext,
        session_id: str,
        branch_id: str,
        filename: str,
        ttl_seconds: int = MAX_UPLOAD_TICKET_TTL,
    ) -> PresignedTicket:
        require_auth(auth)
        require_uuid(branch_id, ValidationError)
        await self._meta.ensure_session_owned(auth, session_id)
        ttl = _clamp_ttl(ttl_seconds, MAX_UPLOAD_TICKET_TTL)
        artifact_id = new_id()
        key = build_object_key(
            user_id=auth.user_id,
            session_id=session_id,
            branch_id=branch_id,
            artifact_id=artifact_id,
            filename=safe_filename(filename),
        )
        return PresignedTicket(
            url=self._storage.presigned_put(key, timedelta(seconds=ttl)),
            method=TicketMethod.PUT,
            object_key=key,
            expires_at=utcnow() + timedelta(seconds=ttl),
            artifact_id=artifact_id,
        )

    async def issue_scoped_read_url(
        self, auth: AuthContext, artifact_id: str, ttl_seconds: int = MAX_READ_TICKET_TTL
    ) -> PresignedTicket:
        ref = await self._meta.get(auth, artifact_id)
        ttl = _clamp_ttl(ttl_seconds, MAX_READ_TICKET_TTL)
        expires_at = utcnow() + timedelta(seconds=ttl)
        if ref.storage_backend is StorageBackend.PG_BLOB:
            # PG blobs cannot be presigned: the BFF streams them after re-checking ownership.
            return PresignedTicket(
                url=f"{self._download_base}/{ref.artifact_id}/download",
                method=TicketMethod.GET,
                object_key=f"pg_blob/{ref.artifact_id}",
                expires_at=expires_at,
                artifact_id=ref.artifact_id,
            )
        self._assert_key_owned(auth, ref)
        key = ref.object_key or ""
        return PresignedTicket(
            url=self._storage.presigned_get(key, timedelta(seconds=ttl)),
            method=TicketMethod.GET,
            object_key=key,
            expires_at=expires_at,
            artifact_id=ref.artifact_id,
        )

    @staticmethod
    def _assert_key_owned(auth: AuthContext, ref: ArtifactRef) -> None:
        prefix = object_key_prefix(
            user_id=auth.user_id, session_id=ref.session_id, branch_id=ref.branch_id
        )
        if not ref.object_key or not ref.object_key.startswith(prefix):
            raise ArtifactNotFoundError(ref.artifact_id)


def _clamp_ttl(ttl_seconds: int, maximum: int) -> int:
    if ttl_seconds <= 0:
        raise ValidationError("ttl_seconds must be > 0")
    return min(int(ttl_seconds), maximum)


class InMemoryArtifactStoreAdapter(MinioWithPgFallbackAdapter):
    """Dependency-free ``ArtifactStorePort`` with the exact production fallback logic."""

    def __init__(
        self,
        *,
        session_check: SessionOwnershipCheck | None = None,
        inline_small_objects: bool = True,
        on_fallback: FallbackCallback | None = None,
        **kwargs: Any,
    ) -> None:
        self.object_storage = InMemoryObjectStorage()
        self.metadata = InMemoryArtifactMetadataStore(session_check)
        super().__init__(
            self.object_storage,
            self.metadata,
            inline_small_objects=inline_small_objects,
            on_fallback=on_fallback,
            **kwargs,
        )

    @property
    def simulate_minio_outage(self) -> bool:
        return self.object_storage.outage

    @simulate_minio_outage.setter
    def simulate_minio_outage(self, value: bool) -> None:
        self.object_storage.outage = bool(value)

    async def simulate_presigned_put(self, ticket: PresignedTicket, data: bytes) -> None:
        """What a Domain Agent / Docling worker does with an upload ticket."""
        if ticket.method is not TicketMethod.PUT:
            raise ValidationError("ticket does not allow PUT")
        if ticket.expires_at <= datetime.now(ticket.expires_at.tzinfo):
            raise ValidationError("ticket expired")
        await self.object_storage.put_object(ticket.object_key, data, "application/octet-stream")
