"""Zero-trust artifact model (spec §8.1, §8.2)."""

from __future__ import annotations

import posixpath
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from agent_harness.domain.auth import validate_user_id
from agent_harness.domain.errors import PathTraversalError, ValidationError

MAX_VIRTUAL_PATH_LEN = 1024
INLINE_BLOB_THRESHOLD_BYTES = 64 * 1024
PG_BLOB_MAX_BYTES = 10 * 1024 * 1024


class AttachmentStatus(StrEnum):
    UPLOADING = "uploading"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class StorageBackend(StrEnum):
    MINIO = "minio"
    PG_BLOB = "pg_blob"


class TicketMethod(StrEnum):
    GET = "GET"
    PUT = "PUT"


class EvidenceSourceType(StrEnum):
    TKMS = "tkms"
    DOMAIN_AGENT = "domain_agent"
    USER_UPLOAD = "user_upload"


def normalize_virtual_path(path: str) -> str:
    """Normalise a session-workspace path and reject any escape attempt.

    Relative paths are anchored at ``/``. ``..`` segments, backslashes, NUL and
    control characters are rejected outright (we never "resolve" them silently).
    """
    if not isinstance(path, str) or not path.strip():
        raise PathTraversalError("virtual path must be a non-empty string")
    if len(path) > MAX_VIRTUAL_PATH_LEN:
        raise PathTraversalError("virtual path too long")
    if "\\" in path or any(ord(ch) < 0x20 for ch in path):
        raise PathTraversalError("virtual path contains forbidden characters")
    segments = path.split("/")
    if any(seg == ".." for seg in segments):
        raise PathTraversalError("'..' segments are not allowed in virtual paths")
    normalized = posixpath.normpath("/" + path.lstrip("/"))
    if normalized == "/":
        raise PathTraversalError("virtual path must name a file")
    return normalized


#: workspace subtrees that hold immutable user uploads (originals + lane descriptors);
#: no writer (file tools, sandbox write-back) may create or replace anything under them
READ_ONLY_PREFIXES: tuple[str, ...] = ("/uploads/",)


def is_read_only_virtual_path(path: str) -> bool:
    """``True`` for an already-normalised path inside a read-only subtree (or its root)."""
    return any(path == p.rstrip("/") or path.startswith(p) for p in READ_ONLY_PREFIXES)


#: macOS inserts NARROW NO-BREAK SPACE (U+202F) in screenshot names ("10.00.00\u202fAM"),
#: and NBSP (U+00A0) is common in office exports; models type a normal ASCII space.
_UNICODE_SPACES = str.maketrans({"\u202f": " ", "\u00a0": " "})


def normalize_unicode_filename(name: str) -> str:
    """NFC-normalise and replace U+202F / U+00A0 with an ASCII space."""
    return unicodedata.normalize("NFC", name).translate(_UNICODE_SPACES)


def _safe_segment(value: str, label: str) -> str:
    if not value or "/" in value or "\\" in value or value in (".", ".."):
        raise ValidationError(f"invalid {label} for object key")
    return value


def build_object_key(
    *, user_id: str, session_id: str, branch_id: str, artifact_id: str, filename: str
) -> str:
    """``users/{user_id}/sessions/{session_id}/branches/{branch_id}/artifacts/{artifact_id}/{filename}``."""
    validate_user_id(user_id)
    return (
        f"users/{user_id}/sessions/{_safe_segment(session_id, 'session_id')}"
        f"/branches/{_safe_segment(branch_id, 'branch_id')}"
        f"/artifacts/{_safe_segment(artifact_id, 'artifact_id')}"
        f"/{_safe_segment(filename, 'filename')}"
    )


def object_key_prefix(*, user_id: str, session_id: str, branch_id: str) -> str:
    validate_user_id(user_id)
    return f"users/{user_id}/sessions/{session_id}/branches/{branch_id}/"


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    artifact_id: str
    user_id: str
    session_id: str
    branch_id: str
    virtual_path: str
    storage_backend: StorageBackend
    content_type: str
    size_bytes: int
    sha256: str
    expires_at: datetime
    object_key: str | None = None
    node_id: str | None = None
    ingest_status: AttachmentStatus = AttachmentStatus.READY
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "virtual_path", normalize_virtual_path(self.virtual_path))
        if self.size_bytes < 0:
            raise ValidationError("size_bytes must be >= 0")
        if len(self.sha256) != 64:
            raise ValidationError("sha256 must be a 64-char hex digest")
        if self.object_key is not None and not self.object_key.startswith(
            object_key_prefix(
                user_id=self.user_id, session_id=self.session_id, branch_id=self.branch_id
            )
        ):
            raise ValidationError("object_key escapes the user/session/branch prefix")


@dataclass(frozen=True, slots=True)
class PresignedTicket:
    """Single-object, short-lived presigned URL (no LIST, no cross-key access)."""

    url: str
    method: TicketMethod
    object_key: str
    expires_at: datetime
    artifact_id: str | None = None


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    """One entry of the per-turn EvidencePool used for Source References."""

    source_type: EvidenceSourceType
    source_title: str
    source_locator: str
    excerpt: str
    turn_id: str | None = None
    tool_call_id: str | None = None
