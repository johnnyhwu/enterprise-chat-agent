"""v0.3.0 Multimodal Vision & Four-Lane Fast Upload Preprocessing.

Covers: ImagePart refs (never bytes in the tree), Step-0 security gate, Lanes A-D,
FastUploadIngestionAdapter storage, MultimodalVisionPlugin (crop-before-downscale,
rotate, render_document_page 4-page cap), Binary Write Guard + Unicode fallback, the
media budget policy (Golden Rules 1-3: tool-image turn eviction, 8 → 4 hysteresis with
latches, 1,500 tokens / image, zero-IO compaction), the wire adapter (hydration,
image-first, tool-image hoisting, text-only degradation) and cross-tenant isolation.
"""

from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

import openpyxl
import pymupdf
import pytest
from PIL import Image

from agent_harness.adapters.outbound import fast_upload_ingestion as fui
from agent_harness.adapters.outbound import media_processing as mp
from agent_harness.adapters.outbound.compaction_std import (
    NonDestructiveCompactionAdapter,
)
from agent_harness.adapters.outbound.compaction_std import (
    estimate_node_tokens as compaction_node_tokens,
)
from agent_harness.adapters.outbound.fast_upload_ingestion import (
    FastUploadIngestionAdapter,
    UploadTooLargeError,
    analyze_upload,
    compress_ranges,
)
from agent_harness.adapters.outbound.media_processing import (
    PillowMediaProcessor,
    UnsupportedMediaError,
    detect_magic_mime,
)
from agent_harness.adapters.outbound.minio_artifact import InMemoryArtifactStoreAdapter
from agent_harness.adapters.outbound.pg_session_tree import InMemorySessionStoreAdapter
from agent_harness.adapters.outbound.pydantic_ai_llm import (
    SEE_ATTACHED_IMAGE,
    TEXT_ONLY_HISTORY_NOTE,
    TOOL_IMAGES_HEADER,
    MockLLMAdapter,
    MockTurn,
    PydanticAIModelAdapter,
    estimate_request_tokens,
    hydrate_images,
    prepare_wire_images,
    to_pydantic_ai_messages,
)
from agent_harness.adapters.outbound.redis_bus import InMemoryRealtimeBusAdapter
from agent_harness.application.attachments import describe_attachment
from agent_harness.application.context_assembler import ContextAssembler, nodes_to_messages
from agent_harness.application.hook_bus import HookBus
from agent_harness.application.media_policy import (
    EVICTED_IMAGE_IDS_KEY,
    MediaBudgetPolicy,
    apply_media_policy,
    replay_user_image_latches,
)
from agent_harness.application.orchestrator import TurnOrchestrator, TurnOutcome
from agent_harness.application.queue_manager import PendingQueueManager
from agent_harness.application.tool_dispatcher import (
    ToolDispatcher,
    ToolInvocationContext,
    ToolRegistry,
)
from agent_harness.domain.artifact import AttachmentStatus, normalize_unicode_filename
from agent_harness.domain.auth import AuthContext, CapabilitySet
from agent_harness.domain.common import new_id
from agent_harness.domain.errors import NotFoundError, ValidationError
from agent_harness.domain.execution import IngestionJob
from agent_harness.domain.llm import (
    IMAGE_REFS_KEY,
    ImagePart,
    LLMMessage,
    LLMRequest,
    MessageRole,
)
from agent_harness.domain.session import NodeType, SessionNode, ToolCallRecord
from agent_harness.domain.skill import ToolDefinition
from agent_harness.ports.media import MediaProcessorPort
from agent_harness.tools.base import ToolOutput, schema
from agent_harness.tools.filesystem import FilesystemTools
from agent_harness.tools.vision import (
    MAX_RENDER_PAGES,
    MultimodalVisionPlugin,
    parse_page_spec,
)

ALICE = AuthContext(
    user_id="alice", sso_token="tok-a", capabilities=CapabilitySet(scopes=frozenset({"e"}))
)
BOB = AuthContext(
    user_id="bob", sso_token="tok-b", capabilities=CapabilitySet(scopes=frozenset({"e"}))
)
SID = new_id()
BRANCH = new_id()


# =============================================================================== fixtures


def png_bytes(size: tuple[int, int] = (64, 48), color: Any = (10, 120, 200), mode: str = "RGB"):
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, "PNG")
    return buf.getvalue()


def jpeg_with_orientation(size: tuple[int, int], orientation: int) -> bytes:
    im = Image.new("RGB", size, (200, 30, 30))
    exif = im.getexif()
    exif[0x0112] = orientation
    buf = io.BytesIO()
    im.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


def pdf_bytes(pages: int = 2, *, text_pages: Sequence[int] = (1,), table: bool = False) -> bytes:
    doc = pymupdf.open()
    for n in range(1, pages + 1):
        page = doc.new_page()
        if n in text_pages:
            page.insert_text((72, 300), f"Page {n}: quarterly revenue narrative for the demo.")
            if table and n == text_pages[0]:
                rows = [["Region", "Revenue"], ["North", "120"], ["South", "88"]]
                x0, y0, cw, rh = 72, 72, 150, 24
                for i in range(len(rows) + 1):
                    page.draw_line((x0, y0 + i * rh), (x0 + 2 * cw, y0 + i * rh))
                for j in range(3):
                    page.draw_line((x0 + j * cw, y0), (x0 + j * cw, y0 + len(rows) * rh))
                for i, row in enumerate(rows):
                    for j, cell in enumerate(row):
                        page.insert_text((x0 + j * cw + 6, y0 + i * rh + 16), cell)
        else:  # a "scanned" page: an image, no text layer
            page.insert_image(pymupdf.Rect(72, 72, 300, 300), stream=png_bytes((200, 200)))
    return doc.tobytes()


def zip_bytes(members: dict[str, bytes], *, encrypt_flag: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    raw = bytearray(buf.getvalue())
    if encrypt_flag is not None:  # zipfile clears flag_bits on write: patch the headers
        target = encrypt_flag.encode()
        layout = ((b"PK\x03\x04", 6, 26, 30), (b"PK\x01\x02", 8, 28, 46))
        for sig, flag_off, len_off, name_off in layout:
            pos = raw.find(sig)
            while pos != -1:
                size = int.from_bytes(raw[pos + len_off : pos + len_off + 2], "little")
                if bytes(raw[pos + name_off : pos + name_off + size]) == target:
                    raw[pos + flag_off] |= 0x1
                pos = raw.find(sig, pos + 4)
    return bytes(raw)


W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
A_NS = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'


def docx_bytes(body: str) -> bytes:
    xml = f'<?xml version="1.0"?><w:document {W_NS}><w:body>{body}</w:body></w:document>'
    return zip_bytes({"[Content_Types].xml": b"<Types/>", "word/document.xml": xml.encode()})


def pptx_bytes(slides: dict[int, str]) -> bytes:
    members = {"[Content_Types].xml": b"<Types/>", "ppt/presentation.xml": b"<p/>"}
    for n, text in slides.items():
        members[f"ppt/slides/slide{n}.xml"] = (
            f"<p:sld xmlns:p='p' {A_NS}><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:sld>"
        ).encode()
    return zip_bytes(members)


def img(aid: str, *, source: str = "user", size: int = 100_000, **kw: Any) -> ImagePart:
    return ImagePart(
        artifact_id=aid, filename=f"{aid}.png", virtual_path=f"/uploads/{aid}.png",
        media_type="image/png", size_bytes=size, source=source, **kw,
    )  # fmt: skip


def ctx_for(auth: AuthContext, sid: str, branch: str, *, node_id: str | None = None):
    return ToolInvocationContext(
        auth=auth,
        session_id=sid,
        turn_id="turn-1",
        branch_id=branch,
        node_id=node_id,
        visible_node_ids=frozenset({node_id} if node_id else set()),
        visible_branch_ids=frozenset({branch}),
        tool_call_id="call-1",
    )


@dataclass
class World:
    store: InMemorySessionStoreAdapter
    arts: InMemoryArtifactStoreAdapter
    llm: MockLLMAdapter
    ingestion: FastUploadIngestionAdapter
    orch: TurnOrchestrator
    assembler: ContextAssembler


def make_world(script: Sequence[MockTurn] = (), *, supports_vision: bool = True) -> World:
    store = InMemorySessionStoreAdapter()
    arts = InMemoryArtifactStoreAdapter()
    bus = InMemoryRealtimeBusAdapter()
    llm = MockLLMAdapter(
        script=script, record_requests=True, artifact_store=arts, supports_vision=supports_vision
    )
    hooks = HookBus()
    registry = ToolRegistry()
    plugin = MultimodalVisionPlugin(arts, PillowMediaProcessor())
    for defn in plugin.manifest.tools:
        registry.register(defn, plugin.handlers[defn.name], plugin_id=plugin.plugin_id)
    assembler = ContextAssembler(store, base_system_prompt="You are helpful.")
    ingestion = FastUploadIngestionAdapter(arts, run_in_thread=False)
    orch = TurnOrchestrator(
        sessions=store,
        queue=PendingQueueManager(store, bus),
        assembler=assembler,
        dispatcher=ToolDispatcher(registry, hooks, arts),
        llm=llm,
        bus=bus,
        hooks=hooks,
        artifacts=arts,
        ingestion=ingestion,
    )
    return World(store, arts, llm, ingestion, orch, assembler)


async def upload(w: World, auth: AuthContext, sid: str, name: str, data: bytes):
    session = await w.store.get_session(auth, sid)
    if session.active_leaf_id is None:
        anchor = await w.store.append_node(
            auth,
            SessionNode(
                session_id=sid,
                node_type=NodeType.USER,
                payload={"text": f"[Uploaded file: {name}]", "upload_notice": True},
            ),
        )
        branch = anchor.branch_id
    else:
        branch = (await w.store.get_node(auth, sid, session.active_leaf_id)).branch_id
    return await w.ingestion.ingest_bytes(auth, sid, branch, f"/uploads/{new_id()}/{name}", data)


# =============================================================================== domain


def test_image_part_scale_note_and_byte_free_refs() -> None:
    scaled = ImagePart(
        "a1", filename="p.png", orig_width=4000, orig_height=3000, disp_width=1568,
        disp_height=1176, data=b"\x89PNG-bytes",
    )  # fmt: skip
    assert scaled.scale_note() == (
        "[Image p.png: original 4000x3000, displayed at 1568x1176. "
        "Multiply coordinates by 2.55 to map to original.]"
    )
    same = ImagePart("a2", virtual_path="/x.png", orig_width=10, orig_height=5, disp_width=10,
                     disp_height=5)  # fmt: skip
    assert same.scale_note() == "[Image /x.png: 10x5]"
    assert ImagePart("a3").scale_note() == ""
    ref = scaled.to_ref()
    assert "data" not in ref and json.dumps(ref)  # JSON-safe, never bytes
    back = ImagePart.from_ref(ref)
    assert back == replace(scaled, data=None) and back.data is None
    assert ImagePart.from_ref({"artifact_id": ""}) is None
    assert ImagePart.from_ref({"nope": 1}) is None
    region = ImagePart.from_ref({**ref, "region": [1, 2, 3, 4], "orig_width": True})
    assert region.region == (1, 2, 3, 4) and region.orig_width == 0


def test_normalize_unicode_filename_folds_macos_spaces() -> None:
    raw = "Screenshot 2026-12-13 at 10.00.00 AM copy.png"
    assert normalize_unicode_filename(raw) == "Screenshot 2026-12-13 at 10.00.00 AM copy.png"
    assert normalize_unicode_filename("Café.txt") == "Café.txt"  # NFD → NFC


# =============================================================================== Step 0 gate


def test_magic_bytes_override_spoofed_extension() -> None:
    png = png_bytes()
    assert detect_magic_mime(png, "report.pdf").mime == "image/png"
    assert analyze_upload(png, "report.pdf").lane == "image"
    assert analyze_upload(b"hello\nworld\n", "photo.png").lane == "text"
    assert detect_magic_mime(pdf_bytes(1), "notes.txt").mime == "application/pdf"
    assert detect_magic_mime(b"a,b\n1,2\n", "t.csv").lane == "tabular"
    assert detect_magic_mime(b"x\ty\n1\t2\n", "t.tsv").kind == "tsv"
    with pytest.raises(UnsupportedMediaError):
        detect_magic_mime(b"MZ\x90\x00" + b"\x00" * 60, "setup.txt")  # PE executable
    with pytest.raises(UnsupportedMediaError):
        detect_magic_mime(bytes(range(256)) * 4, "blob.bin")
    with pytest.raises(UnsupportedMediaError):
        detect_magic_mime(zip_bytes({"a.txt": b"x"}), "a.docx")  # plain zip, not OOXML


def test_size_cap_and_empty_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fui, "MAX_UPLOAD_BYTES", 10)
    with pytest.raises(UploadTooLargeError):
        analyze_upload(b"x" * 11, "a.txt")
    with pytest.raises(ValidationError):
        analyze_upload(b"", "a.txt")


def test_encrypted_pdf_rejected_but_owner_only_pdf_accepted() -> None:
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "secret text content on this page")
    locked = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="user", owner_pw="owner")
    with pytest.raises(ValidationError, match="password-protected; please unlock it"):
        analyze_upload(locked, "locked.pdf")
    owner_only = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="owner")
    assert analyze_upload(owner_only, "o.pdf").meta["pages"] == 1


def test_zip_bomb_member_count_and_encrypted_entry_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = "<w:p><w:r><w:t>hello</w:t></w:r></w:p>"
    big = docx_bytes(body)
    monkeypatch.setattr(mp, "ZIP_MAX_TOTAL_BYTES", 64)
    with pytest.raises(ValidationError, match="uncompressed size limit"):
        analyze_upload(big, "bomb.docx")
    monkeypatch.undo()
    monkeypatch.setattr(mp, "ZIP_MAX_MEMBER_BYTES", 32)
    with pytest.raises(ValidationError, match="too large"):
        analyze_upload(big, "bomb.docx")
    monkeypatch.undo()
    many = {f"word/m{i}.xml": b"x" for i in range(20)}
    many["word/document.xml"] = b"<w:document/>"
    monkeypatch.setattr(mp, "ZIP_MAX_MEMBERS", 10)
    with pytest.raises(ValidationError, match="too many members"):
        analyze_upload(zip_bytes(many), "many.docx")
    monkeypatch.undo()
    encrypted = zip_bytes(
        {"word/document.xml": b"<x/>", "word/secret.xml": b"y"}, encrypt_flag="word/secret.xml"
    )
    with pytest.raises(ValidationError, match="encrypted archive entries"):
        analyze_upload(encrypted, "enc.docx")


def test_ooxml_xxe_and_entity_expansion_rejected() -> None:
    xxe = (
        b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        b"<w:document " + W_NS.encode() + b"><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p>"
        b"</w:body></w:document>"
    )
    data = zip_bytes({"[Content_Types].xml": b"<Types/>", "word/document.xml": xxe})
    with pytest.raises(ValidationError, match="forbidden XML construct"):
        analyze_upload(data, "evil.docx")


def test_corrupt_and_truncated_images_rejected() -> None:
    png = png_bytes((300, 300), (1, 2, 3))
    with pytest.raises(ValidationError):
        analyze_upload(png[: len(png) // 2], "half.png")
    with pytest.raises(ValidationError):
        analyze_upload(b"\x89PNG\r\n\x1a\n" + b"\x00" * 40, "garbage.png")
    jpeg = jpeg_with_orientation((200, 200), 1)
    with pytest.raises(ValidationError):
        analyze_upload(jpeg[:300], "cut.jpg")


def test_pixel_and_frame_bombs_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mp, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(ValidationError, match="too large"):
        analyze_upload(png_bytes((20, 20)), "big.png")
    monkeypatch.undo()
    frames = [Image.new("RGB", (8, 8), (i * 40, 0, 0)) for i in range(3)]
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:])
    monkeypatch.setattr(mp, "MAX_IMAGE_FRAMES", 2)
    with pytest.raises(ValidationError, match="frames"):
        analyze_upload(buf.getvalue(), "anim.gif")


# =============================================================================== Lanes A + B


def test_lane_a_text_counts_lines_bytes_and_encodings() -> None:
    a = analyze_upload(b"line1\nline2\nline3", "q.sql")
    assert a.lane == "text" and a.meta["lines"] == 3 and a.meta["bytes"] == 17
    bom = analyze_upload(b"\xef\xbb\xbf{\n}\n", "x.json")
    assert bom.meta["encoding"] == "utf-8" and bom.sniff.mime == "application/json"
    latin = analyze_upload("café crème\n".encode("latin-1"), "menu.log")
    assert latin.meta["encoding"] in ("cp1252", "latin-1")
    assert not a.files and a.display is None


def test_lane_b_csv_profile_types_nulls_and_samples() -> None:
    data = b"region,amount,active,note\nNorth,10,true,a\nSouth,32.5,false,\nEast,7,yes,c\n"
    a = analyze_upload(data, "sales.csv")
    assert a.lane == "tabular" and a.meta["rows"] == 3 and a.meta["cols"] == 4
    profile = a.files[0].data.decode()
    assert a.files[0].name == "profile.md"
    assert "| 1 | region | str | 0.0% |" in profile
    assert "| 2 | amount | float | 0.0% |" in profile
    assert "| 3 | active | bool | 0.0% |" in profile
    assert "| 4 | note | str | 33.3% |" in profile
    assert "| North | 10 | true | a |" in profile and "3 data rows" in profile
    tsv = analyze_upload(b"a\tb\n1\t2\n", "t.tsv")
    assert "TSV" in tsv.files[0].data.decode() and tsv.meta["rows"] == 1


def test_lane_b_csv_scan_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fui, "CSV_SCAN_ROWS", 5)
    data = b"n\n" + b"".join(f"{i}\n".encode() for i in range(20))
    a = analyze_upload(data, "big.csv")
    profile = a.files[0].data.decode()
    assert a.meta["rows"] == 20 and "Profiled rows: 5 (scan capped)" in profile


def test_lane_b_xlsx_skips_hidden_and_very_hidden_sheets() -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Revenue"
    ws.append(["quarter", "amount"])
    ws.append(["Q1", 120])
    ws.append(["Q2", 135.5])
    hidden = wb.create_sheet("Salaries")
    hidden.sheet_state = "hidden"
    hidden.append(["name", "salary"])
    very = wb.create_sheet("Secrets")
    very.sheet_state = "veryHidden"
    very.append(["token"])
    buf = io.BytesIO()
    wb.save(buf)
    a = analyze_upload(buf.getvalue(), "book.xlsx")
    profile = a.files[0].data.decode()
    assert a.meta["sheets"] == [{"name": "Revenue", "rows": 2, "cols": 2}]
    assert a.meta["hidden_sheets"] == ["Salaries", "Secrets"]
    assert "## Sheet: Revenue" in profile and "| Q1 | 120 |" in profile
    assert "salary" not in profile and "token" not in profile


def test_lane_b_sqlite_profile_is_read_only() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, region TEXT NOT NULL, amt REAL)")
    conn.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(i, "N", i * 1.5) for i in range(7)])
    conn.execute('CREATE TABLE "odd ""name""" (x)')
    conn.commit()
    data = conn.serialize()
    a = analyze_upload(data, "shop.db")
    profile = a.files[0].data.decode()
    assert a.meta["format"] == "sqlite"
    assert {"name": "orders", "rows": 7, "cols": 3} in a.meta["tables"]
    assert "## Table: orders" in profile and "Rows: 7" in profile and "| 0 | N | 0.0 |" in profile
    assert "first 5" in profile
    ro = fui._open_sqlite_readonly(data)
    with pytest.raises(sqlite3.Error):
        ro.execute("DELETE FROM orders")  # query_only: the profiler can never write
    ro.close()


# =============================================================================== Lane C


async def test_lane_c_exif_rotation_display_and_original_preserved() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)
    original = jpeg_with_orientation((4000, 3000), 6)  # stored landscape, shown portrait
    summary = await upload(w, ALICE, s.id, "photo.jpg", original)
    m = summary.meta
    assert summary.lane == "image" and summary.artifact.content_type == "image/jpeg"
    assert (m["orig_width"], m["orig_height"]) == (3000, 4000)  # EXIF applied
    assert max(m["disp_width"], m["disp_height"]) == 1568 and m["disp_width"] < m["disp_height"]
    assert m["display_media_type"] == "image/jpeg"
    assert await w.arts.get_bytes(ALICE, summary.artifact.artifact_id) == original
    display = await w.arts.get_bytes(ALICE, m["display_artifact_id"])
    with Image.open(io.BytesIO(display)) as im:
        assert im.size == (m["disp_width"], m["disp_height"]) and im.format == "JPEG"
    assert len(display) == m["display_size_bytes"]
    meta_ref = next(o for o in summary.outputs if o.virtual_path.endswith("/meta.json"))
    stored_meta = json.loads(await w.arts.get_bytes(ALICE, meta_ref.artifact_id))
    assert stored_meta["display_artifact_id"] == m["display_artifact_id"]
    assert stored_meta["lane"] == "image"


def test_lane_c_png_alpha_kept_and_small_png_reused() -> None:
    small = png_bytes((40, 30))
    a = analyze_upload(small, "tiny.png")
    assert a.display.data == small and a.display.content_type == "image/png"
    alpha = png_bytes((2400, 1200), (255, 0, 0, 100), mode="RGBA")
    b = analyze_upload(alpha, "logo.png")
    assert b.display.content_type == "image/png"
    assert (b.meta["disp_width"], b.meta["disp_height"]) == (1568, 784)
    opaque_big = png_bytes((2000, 2000))
    c = analyze_upload(opaque_big, "flat.png")
    assert c.display.content_type == "image/jpeg" and c.meta["disp_width"] == 1568


def test_lane_c_display_respects_base64_budget_with_quality_ladder() -> None:
    noise = Image.effect_noise((1568, 1568), 120).convert("RGB")
    encoded = mp.normalize_image(noise, max_bytes=200_000)
    assert encoded.media_type == "image/jpeg" and mp.base64_len(len(encoded.data)) <= 200_000


def test_lane_c_svg_is_validated_not_rasterised() -> None:
    svg = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'
    a = analyze_upload(svg, "icon.svg")
    assert a.lane == "image" and a.meta["vector"] is True and a.display is None
    bomb = b'<!DOCTYPE s [<!ENTITY a "aaaa">]><svg xmlns="http://www.w3.org/2000/svg">&a;</svg>'
    with pytest.raises(ValidationError):
        analyze_upload(bomb, "bomb.svg")


# =============================================================================== Lane D


def test_lane_d_pdf_tables_pages_and_scanned_gap_map() -> None:
    a = analyze_upload(pdf_bytes(5, text_pages=(1, 4), table=True), "report.pdf")
    assert a.lane == "document" and a.meta["pages"] == 5
    assert a.meta["scanned_pages"] == [2, 3, 5]
    files = {f.name: f.data.decode() for f in a.files}
    assert "|Region|Revenue|" in files["pages/page_1.md"].replace(" ", "")
    assert "|North|120|" in files["pages/page_1.md"].replace(" ", "")
    index = files["index.md"]
    assert "[EXTRACTION COVERAGE WARNING]" in index and "pages 2-3, 5" in index
    assert "render_document_page" in index and 'pages="2-3"' in index
    assert "(pages/page_2.md) ⚠ scanned/low-text" in index
    assert set(files) == {f"pages/page_{n}.md" for n in range(1, 6)} | {"index.md"}
    clean = analyze_upload(pdf_bytes(1, text_pages=(1,)), "clean.pdf")
    clean_index = next(f for f in clean.files if f.name == "index.md").data.decode()
    assert "COVERAGE WARNING" not in clean_index and clean.meta["scanned_pages"] == []


def test_lane_d_pdf_page_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fui, "MAX_PAGES", 3)
    a = analyze_upload(pdf_bytes(5, text_pages=range(1, 6)), "long.pdf")
    assert a.meta["pages"] == 5 and a.meta["extracted_pages"] == 3
    assert "first 3 extracted" in next(f for f in a.files if f.name == "index.md").data.decode()


def test_lane_d_pdf_falls_back_to_plain_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fui, "_pdf_markdown", lambda doc, count: [""] * count)
    a = analyze_upload(pdf_bytes(1, text_pages=(1,)), "x.pdf")
    page = next(f for f in a.files if f.name == "pages/page_1.md").data.decode()
    assert "quarterly revenue narrative" in page


def test_lane_d_docx_and_pptx_safe_extraction() -> None:
    body = (
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Summary</w:t></w:r></w:p>'
        "<w:p><w:r><w:t>Revenue grew.</w:t></w:r></w:p>"
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Region</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Amt</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>North</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>120</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    )
    d = analyze_upload(docx_bytes(body), "memo.docx")
    page = next(f for f in d.files if f.name == "pages/page_1.md").data.decode()
    assert "# Summary" in page and "Revenue grew." in page and "| North | 120 |" in page
    p = analyze_upload(pptx_bytes({10: "Ten", 2: "Two", 1: "One"}), "deck.pptx")
    pages = {f.name: f.data.decode() for f in p.files}
    assert "One" in pages["pages/page_1.md"] and "Two" in pages["pages/page_2.md"]
    assert "Ten" in pages["pages/page_3.md"]  # numeric (not lexicographic) slide order
    assert p.meta["pages"] == 3 and "Total slides: 3" in pages["index.md"]


def test_compress_ranges() -> None:
    assert compress_ranges([7, 1, 2, 3, 9, 10]) == "1-3, 7, 9-10"
    assert compress_ranges([]) == ""


# =============================================================================== adapter


async def test_ingest_stores_nothing_when_rejected_and_is_tenant_scoped() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)
    with pytest.raises(ValidationError):
        await upload(w, ALICE, s.id, "bad.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 50)
    branch = (await w.store.get_active_path(ALICE, s.id))[0].branch_id
    assert await w.arts.list_visible(ALICE, s.id, [branch]) == []
    ok = await upload(w, ALICE, s.id, "a.csv", b"x,y\n1,2\n")
    assert ok.meta["profile_path"] == f"/uploads/{ok.artifact.artifact_id}/profile.md"
    with pytest.raises(NotFoundError):
        await w.arts.get_bytes(BOB, ok.artifact.artifact_id)


async def test_ingestion_port_submit_and_wait_ready() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)
    anchor = await w.store.append_node(
        ALICE, SessionNode(session_id=s.id, node_type=NodeType.USER, payload={"text": "x"})
    )
    ref = await w.arts.put_bytes(
        ALICE, s.id, anchor.branch_id, "/uploads/u1/r.pdf", pdf_bytes(2), "application/pdf"
    )
    job = IngestionJob(job_id="j1", artifact_id=ref.artifact_id, session_id=s.id,
                       branch_id=anchor.branch_id, source_ticket=None)  # fmt: skip
    with pytest.raises(NotFoundError):
        await w.ingestion.submit(BOB, job)  # Bob cannot process Alice's artifact
    assert await w.ingestion.submit(ALICE, job) == "j1"
    assert await w.ingestion.wait_ready(ALICE, ref.artifact_id, timeout_seconds=0.1)
    outputs = await w.arts.list_visible(ALICE, s.id, [anchor.branch_id], prefix="/uploads/")
    assert f"/uploads/{ref.artifact_id}/index.md" in {o.virtual_path for o in outputs}
    bad = await w.arts.put_bytes(
        ALICE, s.id, anchor.branch_id, "/uploads/u2/x.png", b"\x89PNG\r\n\x1a\n" + b"\0" * 9, "x"
    )
    bad_job = replace(job, job_id="j2", artifact_id=bad.artifact_id)
    with pytest.raises(ValidationError):
        await w.ingestion.submit(ALICE, bad_job)
    assert (await w.arts.get_ref(ALICE, bad.artifact_id)).ingest_status is AttachmentStatus.FAILED


def test_describe_attachment_notes_per_lane() -> None:
    from agent_harness.domain.artifact import ArtifactRef, StorageBackend
    from agent_harness.domain.common import utcnow

    ref = ArtifactRef(
        artifact_id="a1", user_id="alice", session_id="s", branch_id="b",
        virtual_path="/uploads/u/p.png", storage_backend=StorageBackend.MINIO,
        content_type="image/png", size_bytes=10, sha256="0" * 64, expires_at=utcnow(),
    )  # fmt: skip
    note, image = describe_attachment(ref, None)
    assert note == "Attached file: /uploads/u/p.png" and image is None
    note, image = describe_attachment(
        ref,
        {"lane": "image", "display_artifact_id": "d1", "display_media_type": "image/jpeg",
         "orig_width": 4000, "orig_height": 3000, "disp_width": 1568, "disp_height": 1176,
         "display_size_bytes": 9},
    )  # fmt: skip
    assert image.wire_artifact_id == "d1" and image.media_type == "image/jpeg"
    assert "(4000x3000)" in note and note.startswith("Attached file: /uploads/u/p.png")
    note, _ = describe_attachment(
        ref, {"lane": "tabular", "profile_path": "/uploads/a1/profile.md", "rows": 3, "cols": 2}
    )
    assert "profile: /uploads/a1/profile.md" in note and "3 rows x 2 cols" in note
    note, _ = describe_attachment(
        ref, {"lane": "document", "index_path": "/uploads/a1/index.md", "pages": 5,
              "scanned_pages": [2, 3]},
    )  # fmt: skip
    assert "index: /uploads/a1/index.md" in note and "2 scanned" in note
    assert "render_document_page" in note
    note, image = describe_attachment(ref, {"lane": "image", "vector": True})
    assert image is None and "vector image" in note


# =============================================================================== vision plugin


async def _vision_setup(name: str, data: bytes, content_type: str = "image/png"):
    arts = InMemoryArtifactStoreAdapter()
    sid, branch = SID, BRANCH
    path = f"/uploads/u1/{name}"
    ref = await arts.put_bytes(ALICE, sid, branch, path, data, content_type)
    plugin = MultimodalVisionPlugin(arts, PillowMediaProcessor())
    return plugin, ctx_for(ALICE, sid, branch), path, ref, arts


def test_processor_satisfies_port() -> None:
    assert isinstance(PillowMediaProcessor(), MediaProcessorPort)


async def test_inspect_image_crop_before_downscale_and_scale_note() -> None:
    big = Image.new("RGB", (6000, 4000), (255, 255, 255))
    for x in range(1000, 1004):  # a 4 px black line: survives only at full resolution
        for y in range(1000, 1400):
            big.putpixel((x, y), (0, 0, 0))
    buf = io.BytesIO()
    big.save(buf, "PNG")
    plugin, ctx, path, _, _ = await _vision_setup("plan.png", buf.getvalue())

    full = await plugin.inspect_image(ctx, {"path": path})
    assert not full.is_error and len(full.images) == 1
    whole = full.images[0]
    assert (whole.orig_width, whole.orig_height) == (6000, 4000)
    assert (whole.disp_width, whole.disp_height) == (1568, 1045)
    assert "Multiply displayed coordinates by 3.83" in full.content
    assert whole.scale_note().startswith("[Image /uploads/u1/plan.png: original 6000x4000")

    crop = await plugin.inspect_image(ctx, {"path": path, "region": [900, 1100, 1200, 1300]})
    part = crop.images[0]
    assert part.region == (900, 1100, 1200, 1300) and part.source == "tool"
    assert (part.orig_width, part.orig_height) == (300, 200) == (part.disp_width, part.disp_height)
    with Image.open(io.BytesIO(part.data)) as im:
        rgb = im.convert("RGB")
        assert rgb.size == (300, 200)
        assert max(rgb.getpixel((101, 50))) < 80  # line at x=1000..1003 → crop x=100..103
    assert "(900 + x*1.00, 1100 + y*1.00)" in crop.content
    assert part.data is not None and part.artifact_id == ""


async def test_inspect_image_rotate_bounds_and_errors() -> None:
    plugin, ctx, path, _, _ = await _vision_setup("doc.png", png_bytes((400, 100)))
    rotated = await plugin.inspect_image(ctx, {"path": path, "rotate": 90})
    assert (rotated.images[0].disp_width, rotated.images[0].disp_height) == (100, 400)
    assert "Rotated 90 degrees clockwise" in rotated.content
    out = await plugin.inspect_image(ctx, {"path": path, "region": [0, 0, 500, 50]})
    assert out.is_error and "outside the image bounds" in out.content and not out.images
    out = await plugin.inspect_image(ctx, {"path": path, "region": [10, 10, 5, 50]})
    assert out.is_error
    with pytest.raises(ValidationError):
        await plugin.inspect_image(ctx, {"path": path, "rotate": 45})
    with pytest.raises(ValidationError):
        await plugin.inspect_image(ctx, {"path": path, "region": [1, 2, 3]})
    missing = await plugin.inspect_image(ctx, {"path": "/uploads/u1/nope.png"})
    assert missing.is_error and "file not found" in missing.content


async def test_inspect_image_unicode_fallback_and_tenant_isolation() -> None:
    name = "Screenshot 10.00.00 AM.png"
    plugin, ctx, path, _, _ = await _vision_setup(name, png_bytes())
    typed = "/uploads/u1/Screenshot 10.00.00 AM.png"  # what the model types
    out = await plugin.inspect_image(ctx, {"path": typed})
    assert not out.is_error and out.images[0].virtual_path == path
    bob_ctx = ctx_for(BOB, SID, BRANCH)
    leaked = await plugin.inspect_image(bob_ctx, {"path": path})
    assert leaked.is_error and not leaked.images


async def test_render_document_page_caps_pages_and_clamps_dpi() -> None:
    plugin, ctx, path, _, _ = await _vision_setup(
        "r.pdf", pdf_bytes(6, text_pages=range(1, 7)), "application/pdf"
    )
    out = await plugin.render_document_page(ctx, {"path": path, "pages": "1-6", "dpi": 1000})
    assert len(out.images) == MAX_RENDER_PAGES == 4
    assert "at 200 dpi" in out.content and "5, 6 were NOT rendered" in out.content
    assert out.metadata["pages"] == [1, 2, 3, 4]
    page = out.images[0]
    assert page.virtual_path == f"{path}#page=1" and page.media_type == "image/jpeg"
    assert max(page.disp_width, page.disp_height) <= 1568
    low = await plugin.render_document_page(ctx, {"path": path, "pages": "2,5", "dpi": 10})
    assert "at 72 dpi" in low.content and len(low.images) == 2
    with pytest.raises(ValidationError):
        await plugin.render_document_page(ctx, {"path": path, "pages": "9"})
    with pytest.raises(ValidationError):
        await plugin.render_document_page(ctx, {"path": path, "pages": "x-y"})
    plugin2, ctx2, png_path, _, _ = await _vision_setup("p.png", png_bytes())
    not_pdf = await plugin2.render_document_page(ctx2, {"path": png_path})
    assert not_pdf.is_error and "not a PDF" in not_pdf.content


def test_parse_page_spec() -> None:
    assert parse_page_spec("7", 10) == [7]
    assert parse_page_spec("1-3", 10) == [1, 2, 3]
    assert parse_page_spec("2,5, 2", 10) == [2, 5]
    for bad in ("0", "3-1", "", "a"):
        with pytest.raises(ValidationError):
            parse_page_spec(bad, 10)


# =============================================================================== filesystem


async def test_binary_write_guard_and_read_file_unicode_fallback() -> None:
    arts = InMemoryArtifactStoreAdapter()
    fs = FilesystemTools(arts)
    ctx = ctx_for(ALICE, SID, BRANCH)
    for target in ("/outputs/report.pdf", "/outputs/chart.PNG", "/outputs/x.xlsx", "/o/a.db"):
        with pytest.raises(ValidationError, match="opaque binary format"):
            await fs.write_file(ctx, {"path": target, "content": "oops"})
    with pytest.raises(ValidationError, match="opaque binary format"):
        await fs.apply_patch(ctx, {"path": "/outputs/m.docx", "old_text": "a", "new_text": "b"})
    ok = await fs.write_file(ctx, {"path": "/outputs/notes.md", "content": "hello"})
    assert not ok.is_error
    await arts.put_bytes(
        ALICE, SID, BRANCH, "/uploads/u/Meeting notes.txt", b"agenda", "text/plain"
    )
    read = await fs.read_file(ctx, {"path": "/uploads/u/Meeting notes.txt"})
    assert read.content == "agenda" and read.metadata["virtual_path"].endswith(" notes.txt")
    await arts.put_bytes(ALICE, SID, BRANCH, "/u/a b.txt", b"1", "text/plain")
    await arts.put_bytes(ALICE, SID, BRANCH, "/u/a b.txt", b"2", "text/plain")
    ambiguous = await fs.read_file(ctx, {"path": "/u/a b.txt"})
    assert ambiguous.is_error  # two candidates: never guess


# =============================================================================== dispatcher


async def test_dispatcher_persists_tool_images_as_refs_never_bytes() -> None:
    arts = InMemoryArtifactStoreAdapter()
    payload = b"\x89PNG-fake-image-bytes" * 50

    async def snap(ctx: Any, args: Any) -> ToolOutput:
        return ToolOutput(
            content="snapshot taken",
            images=(ImagePart("", media_type="image/png", filename="s.png", data=payload,
                              orig_width=10, orig_height=10, disp_width=10, disp_height=10),),
        )  # fmt: skip

    registry = ToolRegistry()
    registry.register(ToolDefinition("snap", "take a snapshot", schema({})), snap)
    dispatcher = ToolDispatcher(registry, HookBus(), arts)
    ctx = ctx_for(ALICE, SID, BRANCH)
    res = await dispatcher.dispatch(ctx, ToolCallRecord("call-9", "snap", {}))
    node_payload = res.node_payload()
    refs = node_payload[IMAGE_REFS_KEY]
    assert len(refs) == 1 and "data" not in refs[0] and refs[0]["source"] == "tool"
    encoded = json.dumps(node_payload)
    assert "PNG-fake" not in encoded and len(encoded) < 2_000
    assert await arts.get_bytes(ALICE, refs[0]["artifact_id"]) == payload
    assert refs[0]["virtual_path"].startswith("/.tool_images/turn-1/call-9_1.png")
    no_store = ToolDispatcher(registry, HookBus(), None)
    dropped = await no_store.dispatch(ctx, ToolCallRecord("call-8", "snap", {}))
    assert IMAGE_REFS_KEY not in dropped.node_payload()
    assert "could not be attached" in dropped.record.content


# =============================================================================== media policy


def _user(*images: ImagePart, text: str = "q") -> LLMMessage:
    return LLMMessage(MessageRole.USER, text, images=images)


def _tool(*images: ImagePart, call: str = "c1") -> LLMMessage:
    return LLMMessage(MessageRole.TOOL, "result", tool_call_id=call, name="inspect_image",
                      images=images)  # fmt: skip


def test_golden_rule_1_tool_images_live_for_current_turn_only() -> None:
    policy = MediaBudgetPolicy()
    msgs = [
        LLMMessage(MessageRole.SYSTEM, "sys"),
        _user(text="turn 1"),
        LLMMessage(MessageRole.ASSISTANT, "", tool_calls=(ToolCallRecord("c1", "x", {}),)),
        _tool(img("t1", source="tool")),
        _user(text="turn 2"),
        LLMMessage(MessageRole.ASSISTANT, "", tool_calls=(ToolCallRecord("c2", "x", {}),)),
        _tool(img("t2", source="tool"), call="c2"),
    ]
    within, _ = apply_media_policy(msgs, current_turn_start_idx=1, policy=policy)
    assert within[3].images and within[6].images and within == msgs
    nxt, latched = apply_media_policy(msgs, current_turn_start_idx=4, policy=policy)
    assert nxt[3].images == () and latched == set()
    assert nxt[3].content.endswith(
        "[Tool image omitted from prior turn: /uploads/t1.png. "
        "Call inspect_image or render_document_page again if needed.]"
    )
    assert nxt[6].images == msgs[6].images  # current-turn tool image stays live
    assert msgs[3].images  # input never mutated


def test_golden_rule_2_hysteresis_8_to_4_with_latches() -> None:
    policy = MediaBudgetPolicy()
    history: list[LLMMessage] = [LLMMessage(MessageRole.SYSTEM, "sys")]
    previous: list[LLMMessage] | None = None
    latched: set[str] = set()
    evicted_at: dict[int, set[str]] = {}
    for turn in range(1, 15):
        history.append(_user(img(f"u{turn}"), text=f"turn {turn}"))
        steps = [m.images for m in history if m.role is MessageRole.USER]
        seed = replay_user_image_latches(steps[:-1], policy)
        out, latched = apply_media_policy(
            history, current_turn_start_idx=len(history) - 1, policy=policy,
            latched_evicted_ids=seed,
        )  # fmt: skip
        assert latched == replay_user_image_latches(steps, policy)  # replay is consistent
        evicted_at[turn] = latched - seed
        if previous is not None and not evicted_at[turn]:
            assert out[: len(previous)] == previous  # zero churn: KV-cache prefix intact
        previous = out
        active = [i.artifact_id for m in out for i in m.images]
        if turn <= 8:
            assert latched == set() and len(active) == turn
            assert all(a is b for a, b in zip(out, history, strict=True))  # untouched objects
        elif turn == 9:
            assert latched == {"u1", "u2", "u3", "u4", "u5"} and active == ["u6", "u7", "u8", "u9"]
            assert "was evicted to save context" in out[1].content
            assert "call inspect_image('/uploads/u1.png')" in out[1].content
        elif turn <= 13:
            assert evicted_at[turn] == set() and len(active) == turn - 5
    assert evicted_at[14] == {"u6", "u7", "u8", "u9", "u10"}  # next batch at 9 active again


def test_golden_rule_2_byte_trigger() -> None:
    policy = MediaBudgetPolicy()
    mib = 1024 * 1024
    msgs = [_user(img("a", size=7 * mib)), _user(img("b", size=7 * mib)),
            _user(img("c", size=7 * mib))]  # fmt: skip
    out, latched = apply_media_policy(msgs, current_turn_start_idx=2, policy=policy)
    assert latched == {"a", "b"} and [m.images for m in out][2] == msgs[2].images
    under, none = apply_media_policy(msgs[:2], current_turn_start_idx=1, policy=policy)
    assert none == set() and under == msgs[:2]
    with pytest.raises(ValueError):
        MediaBudgetPolicy(user_image_trigger_count=2, user_image_target_count=3)


def test_golden_rule_3_token_estimate_never_counts_bytes() -> None:
    huge = img("h", data=b"x" * 3_000_000)
    with_image = LLMRequest(messages=(_user(huge),))
    without = LLMRequest(messages=(_user(),))
    assert estimate_request_tokens(with_image) - estimate_request_tokens(without) == 1_500
    assembler = ContextAssembler(InMemorySessionStoreAdapter(), base_system_prompt="s")
    assert assembler.estimate_tokens(with_image) - assembler.estimate_tokens(without) == 1_500
    user_node = SessionNode(session_id="s", node_type=NodeType.USER,
                            payload={"text": "q", IMAGE_REFS_KEY: [huge.to_ref()]})  # fmt: skip
    plain = SessionNode(session_id="s", node_type=NodeType.USER, payload={"text": "q"})
    assert assembler.estimate_node_tokens(user_node) - assembler.estimate_node_tokens(plain) == 1500
    assert compaction_node_tokens(user_node) >= 1_500 + compaction_node_tokens(plain) - 50


async def test_compaction_flattens_images_to_names_with_zero_io() -> None:
    """The compactor has no ArtifactStore at all; refs to artifacts that do not exist
    anywhere still summarise fine, and the summarizer sees names, never pixels."""
    llm = MockLLMAdapter(record_requests=True)
    adapter = NonDestructiveCompactionAdapter(llm, keep_recent_tokens=1)
    sid = new_id()
    nodes: list[SessionNode] = []
    parent = None
    specs = [
        (NodeType.USER, {"text": "look at this", IMAGE_REFS_KEY: [img("u1").to_ref()]}),
        (NodeType.ASSISTANT, {"text": "", "tool_calls": [
            {"tool_call_id": "c", "tool_name": "inspect_image", "arguments": {}}]}),
        (NodeType.TOOL_RESULT, {"tool_call_id": "c", "tool_name": "inspect_image",
                                "content": "ok", IMAGE_REFS_KEY: [
                                    img("t1", source="tool").to_ref()]}),
        (NodeType.ASSISTANT, {"text": "it is a chart"}),
        (NodeType.USER, {"text": "next question"}),
        (NodeType.ASSISTANT, {"text": "answer"}),
    ]  # fmt: skip
    for kind, payload in specs:
        n = SessionNode(session_id=sid, node_type=kind, payload=payload, parent_id=parent,
                        user_id="alice")  # fmt: skip
        nodes.append(n)
        parent = n.id
    transcript = adapter._transcript(nodes)
    assert "[user] look at this [image: u1.png]" in transcript
    assert "[tool_result inspect_image] ok [image: t1.png]" in transcript
    node = await adapter.compact(ALICE, sid, nodes)
    assert node.node_type is NodeType.COMPACTION
    sent = [m for r in llm.requests for m in r.messages]
    assert sent and all(not m.images for m in sent)  # never pixels to the summarizer
    assert any("[image: u1.png]" in m.content for m in sent)


# =============================================================================== assembler + orchestrator


async def test_user_image_ref_flows_to_llm_and_is_hydrated_never_persisted_as_bytes() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)
    up = await upload(w, ALICE, s.id, "photo.png", png_bytes((2000, 1000)))
    result = await w.orch.run_turn(
        ALICE, s.id, "what is in this picture?", attachment_ids=[up.artifact.artifact_id]
    )
    assert result.outcome is TurnOutcome.COMPLETED
    path = await w.store.get_active_path(ALICE, s.id)
    user_node = next(n for n in path if n.payload.get("attachment_ids"))
    refs = user_node.payload[IMAGE_REFS_KEY]
    assert refs[0]["artifact_id"] == up.artifact.artifact_id
    assert refs[0]["display_artifact_id"] == up.meta["display_artifact_id"]
    assert "data" not in refs[0] and len(json.dumps(dict(user_node.payload))) < 3_000
    assert "image (2000x1000), shown inline" in user_node.payload["text"]
    last_user = [m for m in w.llm.requests[0].messages if m.role is MessageRole.USER][-1]
    image = last_user.images[0]
    display = await w.arts.get_bytes(ALICE, up.meta["display_artifact_id"])
    assert image.data == display  # hydrated from the DISPLAY rendition at wire time
    assert "Mock vision: I can see 1 user image(s): photo.png 2000x1000" in result.final_text


async def test_tool_image_survives_within_turn_and_is_evicted_next_turn() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)
    up = await upload(w, ALICE, s.id, "chart.png", png_bytes((800, 600)))
    call = ToolCallRecord("call_zoom", "inspect_image",
                          {"path": up.artifact.virtual_path, "region": [0, 0, 400, 300]})  # fmt: skip
    w.llm.enqueue(MockTurn(tool_calls=(call,)), MockTurn(text="zoomed"), MockTurn(text="t2"))
    await w.orch.run_turn(ALICE, s.id, "zoom in", attachment_ids=[up.artifact.artifact_id])
    second = w.llm.requests[1].messages
    tool_msg = next(m for m in second if m.role is MessageRole.TOOL)
    assert len(tool_msg.images) == 1 and tool_msg.images[0].data  # live within the turn
    assert tool_msg.images[0].region == (0, 0, 400, 300)
    stored = next(n for n in await w.store.get_active_path(ALICE, s.id)
                  if n.node_type is NodeType.TOOL_RESULT)  # fmt: skip
    assert "data" not in stored.payload[IMAGE_REFS_KEY][0]

    await w.orch.run_turn(ALICE, s.id, "thanks")
    third = w.llm.requests[2].messages
    old_tool = next(m for m in third if m.role is MessageRole.TOOL)
    assert old_tool.images == ()
    assert "[Tool image omitted from prior turn: /uploads/" in old_tool.content
    first_user = next(m for m in third if m.role is MessageRole.USER and m.images)
    assert first_user.images[0].artifact_id == up.artifact.artifact_id  # user image stays


async def test_latches_survive_compaction_boundary() -> None:
    store = InMemorySessionStoreAdapter()
    s = await store.create_session(ALICE)
    parent = None
    for i in range(1, 10):
        n = await store.append_node(
            ALICE,
            SessionNode(session_id=s.id, parent_id=parent, node_type=NodeType.USER,
                        payload={"text": f"t{i}", "turn_id": f"turn{i}",
                                 IMAGE_REFS_KEY: [img(f"u{i}").to_ref()]}),
        )  # fmt: skip
        parent = n.id
    assembler = ContextAssembler(store, base_system_prompt="sys")
    prefix = assembler.render_prefix(ALICE, memory_snapshot="")
    ctx = await assembler.assemble(ALICE, s.id, prefix)
    assert ctx.evicted_image_ids == frozenset({"u1", "u2", "u3", "u4", "u5"})
    path = await store.get_active_path(ALICE, s.id)
    comp = await store.append_node(
        ALICE,
        SessionNode(session_id=s.id, parent_id=parent, node_type=NodeType.COMPACTION,
                    first_kept_id=path[3].id,  # keep u4..u9 (u4, u5 were evicted)
                    payload={"summary": "earlier", EVICTED_IMAGE_IDS_KEY: sorted(
                        ctx.evicted_image_ids)}),
    )  # fmt: skip
    after = await assembler.assemble(ALICE, s.id, prefix, leaf_id=comp.id)
    live = [i.artifact_id for m in after.request.messages for i in m.images]
    assert live == ["u6", "u7", "u8", "u9"]  # u4/u5 never flip back in after compaction


def test_nodes_to_messages_marks_current_turn_start() -> None:
    def n(kind: NodeType, payload: dict[str, Any]) -> SessionNode:
        return SessionNode(session_id="s", node_type=kind, payload=payload)

    nodes = [
        n(NodeType.USER, {"text": "a", "turn_id": "t1"}),
        n(NodeType.ASSISTANT, {"text": "b", "turn_id": "t1"}),
        n(NodeType.USER, {"text": "c", "turn_id": "t2"}),
        n(NodeType.USER, {"text": "injected", "turn_id": "t2", "injected": True}),
    ]
    marker: list[int] = []
    msgs = nodes_to_messages(nodes, turn_marker=marker)
    assert marker == [2] and msgs[2].content == "c"
    marker = []
    nodes_to_messages(nodes[1:2], turn_marker=marker)
    assert marker == [0]  # no user node in view: all current


# =============================================================================== wire adapter


def test_image_first_ordering_and_empty_text_placeholder() -> None:
    from pydantic_ai.messages import BinaryContent, ModelRequest, UserPromptPart

    a = img("a", data=b"AAA", orig_width=3000, orig_height=2000, disp_width=1500,
            disp_height=1000)  # fmt: skip
    b = img("b", data=b"BBB")
    out = to_pydantic_ai_messages(
        [LLMMessage(MessageRole.SYSTEM, "sys"), _user(a, b, text="compare these")]
    )
    part = next(p for p in out[0].parts if isinstance(p, UserPromptPart))
    assert isinstance(out[0], ModelRequest)
    assert [type(c) for c in part.content] == [BinaryContent, BinaryContent, str]
    assert part.content[0].data == b"AAA" and part.content[1].data == b"BBB"
    assert part.content[2].endswith("compare these")
    assert "Multiply coordinates by 2.00" in part.content[2]
    only = to_pydantic_ai_messages([_user(img("c", data=b"C"), text="")])
    content = only[0].parts[0].content
    assert content[-1] == SEE_ATTACHED_IMAGE and isinstance(content[0], BinaryContent)


def test_tool_images_are_hoisted_after_all_tool_returns() -> None:
    from pydantic_ai.messages import BinaryContent, ToolReturnPart, UserPromptPart

    calls = (ToolCallRecord("c1", "inspect_image", {}), ToolCallRecord("c2", "exec", {}))
    msgs = [
        _user(text="go"),
        LLMMessage(MessageRole.ASSISTANT, "", tool_calls=calls),
        _tool(img("t1", source="tool", data=b"T1", orig_width=10, orig_height=10)),
        LLMMessage(MessageRole.TOOL, "exec ok", tool_call_id="c2", name="exec"),
    ]
    out = to_pydantic_ai_messages(msgs)
    parts = out[-1].parts
    assert [type(p) for p in parts] == [ToolReturnPart, ToolReturnPart, UserPromptPart]
    assert parts[0].content == "result"  # tool return keeps text only (no image on role=tool)
    hoisted = parts[2].content
    assert hoisted[0] == TOOL_IMAGES_HEADER and isinstance(hoisted[1], BinaryContent)
    assert hoisted[1].data == b"T1" and hoisted[2].startswith("[Image /uploads/t1.png: 10x10]")


async def test_text_only_degradation_is_lossless_and_wording_differs() -> None:
    history = _user(img("old", orig_width=10, orig_height=10), text="earlier")
    current = _user(replace(img("new"), filename="cat.png", orig_width=640, orig_height=480),
                    text="what is this?")  # fmt: skip
    tool = _tool(img("t", source="tool"))
    msgs = (history, LLMMessage(MessageRole.ASSISTANT, "ok"), current,
            LLMMessage(MessageRole.ASSISTANT, "", tool_calls=(ToolCallRecord("c1", "x", {}),)),
            tool)  # fmt: skip
    out = await prepare_wire_images(msgs, auth=ALICE, store=None, supports_vision=False)
    assert all(not m.images for m in out)
    assert out[0].content == f"earlier\n{TEXT_ONLY_HISTORY_NOTE}"
    assert out[2].content == (
        'what is this?\n[User attached image "cat.png" (640x480), but the current model does '
        "not support vision. Inform the user clearly that you cannot view images with this model.]"
    )
    assert "Tool image omitted: current model is text-only" in out[4].content
    assert msgs[0].images and msgs[2].images  # history objects untouched


async def test_hydration_prefers_display_and_degrades_gracefully() -> None:
    arts = InMemoryArtifactStoreAdapter()
    orig = await arts.put_bytes(ALICE, SID, BRANCH, "/uploads/u/x.png", b"ORIGINAL", "image/png")
    disp = await arts.put_bytes(
        ALICE, SID, BRANCH, "/uploads/a/display.jpg", b"DISPLAY", "image/jpeg"
    )
    ref = ImagePart(orig.artifact_id, display_artifact_id=disp.artifact_id, virtual_path="/x.png")
    ready, notes = await hydrate_images(arts, ALICE, [ref])
    assert ready[0].data == b"DISPLAY" and notes == []
    only_orig = replace(ref, display_artifact_id="00000000-0000-0000-0000-000000000000")
    ready, _ = await hydrate_images(arts, ALICE, [only_orig])
    assert ready[0].data == b"ORIGINAL"  # display missing → original
    ready, notes = await hydrate_images(arts, BOB, [ref])  # cross-tenant: nothing leaks
    assert ready == () and notes == ["[Image unavailable: /x.png]"]
    ready, notes = await hydrate_images(None, ALICE, [ref])
    assert ready == () and notes == ["[Image unavailable: /x.png]"]
    out = await prepare_wire_images([_user(ref)], auth=BOB, store=arts, supports_vision=True)
    assert out[0].images == () and "[Image unavailable: /x.png]" in out[0].content


async def test_pydantic_ai_adapter_hydrates_and_sends_image_first() -> None:
    from pydantic_ai.messages import BinaryContent, ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    seen: list[Any] = []

    def model_fn(messages: list[Any], info: AgentInfo) -> ModelResponse:
        seen.extend(messages)
        return ModelResponse(parts=[TextPart(content="I see a blue square")])

    arts = InMemoryArtifactStoreAdapter()
    ref = await arts.put_bytes(ALICE, SID, BRANCH, "/uploads/u/x.png", png_bytes(), "image/png")
    adapter = PydanticAIModelAdapter(FunctionModel(model_fn), artifact_store=arts, max_retries=0)
    req = LLMRequest(messages=(LLMMessage(MessageRole.SYSTEM, "sys"),
                               _user(ImagePart(ref.artifact_id, media_type="image/png"),
                                     text="describe")))  # fmt: skip
    resp = await adapter.complete(ALICE, req)
    assert resp.content == "I see a blue square"
    user_part = next(p for m in seen for p in m.parts if isinstance(p, UserPromptPart))
    assert isinstance(user_part.content[0], BinaryContent)
    assert user_part.content[0].data == png_bytes() and user_part.content[-1] == "describe"
    assert req.messages[1].images[0].data is None  # the caller's request is not mutated
    blind = PydanticAIModelAdapter(FunctionModel(model_fn), artifact_store=arts,
                                   supports_vision=False, max_retries=0)  # fmt: skip
    seen.clear()
    await blind.complete(ALICE, req)
    text_only = next(p for m in seen for p in m.parts if isinstance(p, UserPromptPart))
    assert isinstance(text_only.content, str) and "does not support vision" in text_only.content


def test_sanitize_merge_keeps_images_of_consecutive_user_messages() -> None:
    from agent_harness.application.resilience import sanitize_wire_messages

    merged = sanitize_wire_messages([_user(img("a"), text="one"), _user(img("b"), text="two")])
    assert len(merged) == 1 and [i.artifact_id for i in merged[0].images] == ["a", "b"]
