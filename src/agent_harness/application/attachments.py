"""Attachment context for user turns (pure Python, ports only).

An ingestion adapter (e.g. ``FastUploadIngestionAdapter``) may write a small JSON
descriptor next to its outputs at ``/uploads/{artifact_id}/meta.json`` with a ``lane``:

* ``image``    → the user message gets a byte-free ``ImagePart`` reference (the model
  sees the normalised display rendition at wire time);
* ``tabular``  → a note pointing at ``profile.md`` (schema, types, sample rows);
* ``document`` → a note pointing at ``index.md`` (+ the scanned-page warning count);
* ``text``     → a plain "Attached file" note.

Attachments without a descriptor (legacy / mock ingestion) keep the plain note, so
this module is a pure enhancement and never fails a turn: unreadable descriptors are
ignored.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from agent_harness.domain.artifact import ArtifactRef
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.llm import ImagePart
from agent_harness.ports.storage import ArtifactStorePort

__all__ = ["UPLOAD_META_FILENAME", "describe_attachment", "load_upload_meta", "upload_meta_path"]

logger = logging.getLogger(__name__)

UPLOAD_META_FILENAME = "meta.json"
MAX_META_BYTES = 256 * 1024


def upload_meta_path(artifact_id: str) -> str:
    return f"/uploads/{artifact_id}/{UPLOAD_META_FILENAME}"


async def load_upload_meta(
    artifacts: ArtifactStorePort, auth: AuthContext, ref: ArtifactRef
) -> dict[str, Any] | None:
    """The lane descriptor written for ``ref`` by the ingestion adapter, if any."""
    path = upload_meta_path(ref.artifact_id)
    try:
        refs = await artifacts.list_visible(auth, ref.session_id, [ref.branch_id], prefix=path)
        match = next(
            (
                r
                for r in refs
                if r.virtual_path == path
                and r.user_id == auth.user_id
                and r.session_id == ref.session_id
            ),
            None,
        )
        if match is None or match.size_bytes > MAX_META_BYTES:
            return None
        meta = json.loads((await artifacts.get_bytes(auth, match.artifact_id)).decode("utf-8"))
    except Exception:  # a broken descriptor must never break the turn
        logger.warning("unreadable upload descriptor for %s", ref.artifact_id, exc_info=True)
        return None
    return meta if isinstance(meta, dict) else None


def _int(meta: Mapping[str, Any], key: str) -> int:
    value = meta.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def describe_attachment(
    ref: ArtifactRef, meta: Mapping[str, Any] | None
) -> tuple[str, ImagePart | None]:
    """``(note, image)`` for one READY attachment (``image`` only for the image lane)."""
    path = ref.virtual_path
    filename = path.rsplit("/", 1)[-1]
    lane = meta.get("lane") if isinstance(meta, Mapping) else None
    if meta is None or not isinstance(lane, str):
        return f"Attached file: {path}", None
    if lane == "image":
        display = meta.get("display_artifact_id")
        media_type = meta.get("display_media_type")
        if not isinstance(display, str) or not display:
            # vector (SVG) or otherwise non-raster: providers only accept PNG/JPEG here
            return f"Attached file: {path} — vector image (use read_file to view its source)", None
        image = ImagePart(
            artifact_id=ref.artifact_id,
            display_artifact_id=display if isinstance(display, str) and display else None,
            media_type=media_type if isinstance(media_type, str) else ref.content_type,
            filename=filename,
            virtual_path=path,
            orig_width=_int(meta, "orig_width"),
            orig_height=_int(meta, "orig_height"),
            disp_width=_int(meta, "disp_width"),
            disp_height=_int(meta, "disp_height"),
            size_bytes=_int(meta, "display_size_bytes") or ref.size_bytes,
            source="user",
        )
        dims = (
            f" ({image.orig_width}x{image.orig_height})"
            if image.orig_width and image.orig_height
            else ""
        )
        return f"Attached file: {path} — image{dims}, shown inline", image
    if lane == "tabular":
        profile = meta.get("profile_path")
        rows = _int(meta, "rows")
        cols = _int(meta, "cols")
        shape = f"{rows} rows x {cols} cols; " if rows or cols else ""
        hint = f"profile: {profile} (read it first)" if isinstance(profile, str) else ""
        return f"Attached file: {path} — tabular data ({shape}{hint})".replace("; )", ")"), None
    if lane == "document":
        index = meta.get("index_path")
        pages = _int(meta, "pages")
        scanned = meta.get("scanned_pages")
        n_scanned = len(scanned) if isinstance(scanned, list) else 0
        parts = [f"{pages} pages" if pages else "document"]
        if isinstance(index, str):
            parts.append(f"index: {index} (read it first)")
        if n_scanned:
            parts.append(
                f"{n_scanned} scanned/low-text page(s): use render_document_page to view them"
            )
        return f"Attached file: {path} — document ({'; '.join(parts)})", None
    if lane == "text":
        lines = _int(meta, "lines")
        suffix = f" — text ({lines} lines)" if lines else ""
        return f"Attached file: {path}{suffix}", None
    return f"Attached file: {path}", None
