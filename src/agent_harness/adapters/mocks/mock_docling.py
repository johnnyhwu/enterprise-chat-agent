"""``MockDocumentIngestionAdapter``: stand-in for the Docling worker (spec §8.2).

``submit`` marks the uploaded artifact ``processing`` and converts it in the background
into a virtual folder on the same session/branch::

    /uploads/{artifact_id}/index.md            (title, page count, outline, image list)
    /uploads/{artifact_id}/pages/page_{n}.md
    /uploads/{artifact_id}/images/stub.png

then marks the source artifact ``ready`` (or ``failed``). ``wait_ready`` lets the
``PreRunHook`` block until conversion finishes.

Extraction is intentionally light but real where cheap: DOCX paragraphs, PPTX slides
and XLSX shared strings are read from the OOXML zip; PDFs use page markers and literal
``(text) Tj`` strings. Anything unreadable still produces a stub page.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import re
import zipfile
from collections.abc import Callable

from agent_harness.adapters.outbound._common import require_auth
from agent_harness.domain.artifact import AttachmentStatus
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import ArtifactNotFoundError, ValidationError
from agent_harness.domain.execution import IngestionJob
from agent_harness.ports.storage import ArtifactStorePort

__all__ = ["SUPPORTED_EXTENSIONS", "MockDocumentIngestionAdapter", "extract_pages"]

SUPPORTED_EXTENSIONS = (".pdf", ".docx", ".pptx", ".xlsx")
MAX_PAGES = 200

# 1x1 transparent PNG.
STUB_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
)

_XML_TEXT = re.compile(r"<(?:w|a):t[^>]*>([^<]*)</(?:w|a):t>")
_XML_PARA = re.compile(r"</(?:w|a):p>")
_SST_TEXT = re.compile(r"<t[^>]*>([^<]*)</t>")
_PDF_PAGE = re.compile(rb"/Type\s*/Page(?!s)")
_PDF_TJ = re.compile(rb"\(((?:[^()\\]|\\.)*)\)\s*Tj")


def _xml_paragraphs(xml: str) -> list[str]:
    paragraphs = []
    for chunk in _XML_PARA.split(xml):
        text = "".join(_XML_TEXT.findall(chunk)).strip()
        if text:
            paragraphs.append(text)
    return paragraphs


def _slide_number(name: str) -> int:
    digits = re.findall(r"\d+", name)
    return int(digits[-1]) if digits else 0


def extract_pages(filename: str, data: bytes) -> list[str]:
    """Return page texts (best effort, never raises for malformed input)."""
    ext = filename.lower().rsplit(".", 1)[-1]
    pages: list[str] = []
    try:
        if ext in ("docx", "pptx", "xlsx"):
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = zf.namelist()
                if ext == "docx" and "word/document.xml" in names:
                    paras = _xml_paragraphs(zf.read("word/document.xml").decode("utf-8", "replace"))
                    pages = ["\n\n".join(paras[i : i + 30]) for i in range(0, len(paras), 30)]
                elif ext == "pptx":
                    slides = sorted(
                        (n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                        key=_slide_number,
                    )
                    pages = [
                        "\n\n".join(_xml_paragraphs(zf.read(n).decode("utf-8", "replace")))
                        for n in slides
                    ]
                elif ext == "xlsx" and "xl/sharedStrings.xml" in names:
                    strings = _SST_TEXT.findall(
                        zf.read("xl/sharedStrings.xml").decode("utf-8", "replace")
                    )
                    pages = ["\n".join(s for s in strings if s.strip())]
        elif ext == "pdf":
            count = max(1, len(_PDF_PAGE.findall(data)))
            texts = [m.decode("latin-1", "replace") for m in _PDF_TJ.findall(data)]
            pages = [""] * count
            for i, text in enumerate(texts):
                pages[min(i, count - 1)] += text + "\n"
    except (zipfile.BadZipFile, KeyError, ValueError):
        pages = []
    pages = [p.strip() or "(no extractable text)" for p in pages][:MAX_PAGES]
    return pages or ["(no extractable text)"]


class MockDocumentIngestionAdapter:
    """``DocumentIngestionPort`` that converts uploads in-process."""

    def __init__(
        self,
        artifact_store: ArtifactStorePort,
        *,
        processing_delay_seconds: float = 0.0,
        extractor: Callable[[str, bytes], list[str]] = extract_pages,
    ) -> None:
        self._store = artifact_store
        self._delay = processing_delay_seconds
        self._extract = extractor
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._done: dict[str, asyncio.Event] = {}
        self.outputs: dict[str, list[str]] = {}

    async def submit(self, auth: AuthContext, job: IngestionJob) -> str:
        require_auth(auth)
        ref = await self._store.get_ref(auth, job.artifact_id)  # tenant-checked
        if ref.session_id != job.session_id or ref.branch_id != job.branch_id:
            raise ArtifactNotFoundError(job.artifact_id)
        if not ref.virtual_path.lower().endswith(SUPPORTED_EXTENSIONS):
            raise ValidationError(
                f"unsupported document type for ingestion: {ref.virtual_path.rsplit('/', 1)[-1]}"
            )
        if job.artifact_id in self._tasks and not self._tasks[job.artifact_id].done():
            return job.job_id
        await self._store.set_ingest_status(auth, job.artifact_id, AttachmentStatus.PROCESSING)
        self._done[job.artifact_id] = asyncio.Event()
        self._tasks[job.artifact_id] = asyncio.create_task(self._convert(auth, job))
        return job.job_id

    async def _convert(self, auth: AuthContext, job: IngestionJob) -> None:
        aid = job.artifact_id
        try:
            if self._delay:
                await asyncio.sleep(self._delay)
            ref = await self._store.get_ref(auth, aid)
            data = await self._store.get_bytes(auth, aid)
            filename = ref.virtual_path.rsplit("/", 1)[-1]
            pages = self._extract(filename, data)
            base = f"/uploads/{aid}"
            written: list[str] = []

            async def put(path: str, payload: bytes, ctype: str) -> None:
                await self._store.put_bytes(
                    auth, job.session_id, job.branch_id, path, payload, ctype
                )
                written.append(path)

            for n, text in enumerate(pages, start=1):
                body = f"# {filename} — page {n}\n\n{text}\n"
                await put(f"{base}/pages/page_{n}.md", body.encode("utf-8"), "text/markdown")
            await put(f"{base}/images/stub.png", STUB_PNG, "image/png")
            outline = "\n".join(
                f"- [Page {n}](pages/page_{n}.md): {(t.splitlines() or [''])[0][:80]}"
                for n, t in enumerate(pages, start=1)
            )
            index = (
                f"# {filename}\n\n"
                f"- Source artifact: {aid}\n- Total pages: {len(pages)}\n\n"
                f"## Pages\n{outline}\n\n## Images\n- [stub.png](images/stub.png)\n"
            )
            await put(f"{base}/index.md", index.encode("utf-8"), "text/markdown")
            self.outputs[aid] = written
            await self._store.set_ingest_status(auth, aid, AttachmentStatus.READY)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await self._store.set_ingest_status(auth, aid, AttachmentStatus.FAILED)
            raise
        except Exception:
            with contextlib.suppress(Exception):
                await self._store.set_ingest_status(auth, aid, AttachmentStatus.FAILED)
        finally:
            event = self._done.get(aid)
            if event is not None:
                event.set()

    async def wait_ready(
        self, auth: AuthContext, artifact_id: str, *, timeout_seconds: float
    ) -> bool:
        require_auth(auth)
        ref = await self._store.get_ref(auth, artifact_id)  # tenant check first
        if ref.ingest_status is AttachmentStatus.READY:
            return True
        event = self._done.get(artifact_id)
        if event is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), timeout=timeout_seconds)
        ref = await self._store.get_ref(auth, artifact_id)
        return ref.ingest_status is AttachmentStatus.READY

    async def aclose(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
