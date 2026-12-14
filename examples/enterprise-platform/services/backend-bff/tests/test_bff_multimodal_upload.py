"""BFF v0.3.0: synchronous Four-Lane upload endpoint, Step-0 rejections (400 / 413 / 415),
lane-aware responses, inline image content for ``<img loading="lazy">``, derived-output
hiding, image refs on the USER node (never base64) and cross-tenant isolation."""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator
from typing import Any

import pymupdf
import pytest
from PIL import Image
from test_backend_bff import ALICE, BOB, Harness, _close, _make

from agent_harness.adapters.outbound import media_processing as mp


def png(size: tuple[int, int] = (2400, 1200), color: Any = (20, 90, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def pdf(pages: int = 3, text_pages: tuple[int, ...] = (1,)) -> bytes:
    doc = pymupdf.open()
    for n in range(1, pages + 1):
        page = doc.new_page()
        if n in text_pages:
            page.insert_text((72, 72), f"Page {n} has a full sentence of extractable text.")
    return doc.tobytes()


@pytest.fixture
async def h() -> AsyncIterator[Harness]:
    harness = await _make()
    yield harness
    await _close(harness)


async def _upload(h: Harness, sid: str, name: str, data: bytes, headers=ALICE) -> Any:
    return await h.client.post(
        f"/api/v1/sessions/{sid}/uploads", headers=headers, files={"file": (name, data, "x/y")}
    )


async def test_image_upload_is_ready_with_display_and_inline_content(h: Harness) -> None:
    sid = await h.session()
    r = await _upload(h, sid, "diagram.png", png())
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["lane"] == "image" and body["status"] == "ready" and body["route"] == "direct"
    assert (body["orig_width"], body["orig_height"]) == (2400, 1200)
    assert (body["disp_width"], body["disp_height"]) == (1568, 784)
    assert body["artifact"]["content_type"] == "image/png"  # sniffed, not the client's x/y
    display_id = body["display_artifact_id"]
    assert display_id and body["summary"].startswith("Image 2400x1200")

    url = f"/api/v1/sessions/{sid}/artifacts/{display_id}/content"
    r = await h.client.get(url, headers=ALICE)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.headers["content-disposition"].startswith("inline")
    assert r.headers["cache-control"] == "private, max-age=3600"
    assert r.headers["x-content-type-options"] == "nosniff"
    with Image.open(io.BytesIO(r.content)) as im:
        assert im.size == (1568, 784)
    legacy = await h.client.get(
        f"/api/v1/sessions/{sid}/artifacts/{body['artifact_id']}",
        headers=ALICE,
        params={"download": "true", "inline": "1"},
    )
    assert legacy.headers["content-disposition"].startswith("inline")
    assert legacy.content == png()  # the original is preserved byte-for-byte

    # strictly authenticated + tenant-checked
    assert (await h.client.get(url)).status_code == 401
    assert (await h.client.get(url, headers=BOB)).status_code == 404
    bob_sid = await h.session(BOB)
    bob_url = f"/api/v1/sessions/{bob_sid}/artifacts/{display_id}/content"
    assert (await h.client.get(bob_url, headers=BOB)).status_code == 404

    status = (await h.client.get(f"/api/v1/sessions/{sid}/uploads/{body['artifact_id']}",
                                 headers=ALICE)).json()  # fmt: skip
    assert status["lane"] == "image" and status["meta"]["display_artifact_id"] == display_id


async def test_non_raster_content_never_served_inline(h: Harness) -> None:
    sid = await h.session()
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    r = await _upload(h, sid, "x.svg", svg)
    assert r.status_code == 201 and r.json()["lane"] == "image"
    aid = r.json()["artifact_id"]
    content = await h.client.get(f"/api/v1/sessions/{sid}/artifacts/{aid}/content", headers=ALICE)
    assert content.headers["content-disposition"].startswith("attachment")  # no inline SVG XSS
    assert content.headers["cache-control"] == "private, no-store"
    assert "sandbox" in content.headers["content-security-policy"]


async def test_step0_rejections_map_to_http_codes_and_store_nothing(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = await h.session()
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "confidential")
    locked = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="u", owner_pw="o")
    r = await _upload(h, sid, "locked.pdf", locked)
    assert r.status_code == 400 and "password-protected" in r.json()["detail"]
    full = png((300, 300))
    r = await _upload(h, sid, "broken.png", full[: len(full) // 2])
    assert r.status_code == 400
    r = await _upload(h, sid, "tool.exe", b"MZ\x90\x00" + b"\x00" * 64)
    assert r.status_code == 415
    r = await _upload(h, sid, "invoice.pdf", b"\x00\x01\x02\x03" * 100)
    assert r.status_code == 415
    monkeypatch.setattr(mp, "ZIP_MAX_TOTAL_BYTES", 16)
    word = io.BytesIO()
    import zipfile

    with zipfile.ZipFile(word, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", "<w:document>" + "x" * 1000 + "</w:document>")
    r = await _upload(h, sid, "bomb.docx", word.getvalue())
    assert r.status_code == 400 and "uncompressed size limit" in r.json()["detail"]
    # nothing was stored and the session was not even anchored
    tree = await h.tree(sid)
    assert tree["active_path"] == []
    listed = await h.client.get(
        f"/api/v1/sessions/{sid}/artifacts", headers=ALICE, params={"include_derived": "true"}
    )
    assert listed.json()["artifacts"] == []


async def test_tabular_upload_profile_and_derived_outputs_hidden(h: Harness) -> None:
    sid = await h.session()
    r = await _upload(h, sid, "sales.csv", b"region,amount\nNorth,10\nSouth,32\n")
    body = r.json()
    aid = body["artifact_id"]
    assert r.status_code == 201 and body["lane"] == "tabular"
    assert body["profile_path"] == f"/uploads/{aid}/profile.md" and body["rows"] == 2
    listed = (await h.client.get(f"/api/v1/sessions/{sid}/artifacts", headers=ALICE)).json()
    assert [a["id"] for a in listed["artifacts"]] == [aid]
    every = (
        await h.client.get(
            f"/api/v1/sessions/{sid}/artifacts", headers=ALICE, params={"include_derived": "1"}
        )
    ).json()
    paths = {a["virtual_path"] for a in every["artifacts"]}
    assert {f"/uploads/{aid}/profile.md", f"/uploads/{aid}/meta.json"} <= paths
    profile = next(a for a in every["artifacts"] if a["virtual_path"].endswith("profile.md"))
    preview = (
        await h.client.get(f"/api/v1/sessions/{sid}/artifacts/{profile['id']}", headers=ALICE)
    ).json()["preview"]
    assert "| North | 10 |" in preview


async def test_document_upload_reports_pages_and_scanned_gap(h: Harness) -> None:
    sid = await h.session()
    r = await _upload(h, sid, "report.pdf", pdf(4, text_pages=(1, 2)))
    body = r.json()
    assert r.status_code == 201 and body["lane"] == "document"
    assert body["pages"] == 4 and body["scanned_pages"] == [3, 4]
    assert body["index_path"] == f"/uploads/{body['artifact_id']}/index.md"
    index = next(o for o in body["outputs"] if o["virtual_path"] == body["index_path"])
    text = (
        await h.client.get(f"/api/v1/sessions/{sid}/artifacts/{index['id']}", headers=ALICE)
    ).json()["preview"]
    assert "[EXTRACTION COVERAGE WARNING]" in text and "pages 3-4" in text


async def test_message_with_image_attachment_persists_refs_not_base64(h: Harness) -> None:
    sid = await h.session()
    data = png((1200, 800))
    up = (await _upload(h, sid, "photo.png", data)).json()
    csv = (await _upload(h, sid, "t.csv", b"a,b\n1,2\n")).json()
    turn_id = await h.send(
        sid, "describe the photo", attachment_ids=[up["artifact_id"], csv["artifact_id"]]
    )
    await h.events(sid, turn_id=turn_id)
    await h.dispatcher.wait_idle(sid)
    tree = await h.tree(sid)
    user = next(n for n in tree["active_path"] if n["payload"].get("attachment_ids"))
    refs = user["payload"]["image_refs"]
    assert len(refs) == 1 and refs[0]["artifact_id"] == up["artifact_id"]
    assert refs[0]["display_artifact_id"] == up["display_artifact_id"]
    assert refs[0]["orig_width"] == 1200 and "data" not in refs[0]
    raw = json.dumps(user["payload"])
    assert len(raw) < 4_000 and "iVBOR" not in raw  # no base64 PNG anywhere in the node
    text = user["payload"]["text"]
    assert f"profile: /uploads/{csv['artifact_id']}/profile.md" in text  # no round-trip needed
    final = [n for n in tree["active_path"] if n["node_type"] == "assistant"][-1]
    # the in-process Main Agent's mock LLM actually received the hydrated display image
    assert "Mock vision: I can see 1 user image(s): photo.png 1200x800" in final["payload"]["text"]
    assert "bytes loaded" in final["payload"]["text"]


async def test_macos_filename_is_normalised_on_upload(h: Harness) -> None:
    sid = await h.session()
    r = await _upload(h, sid, "Screenshot 10.00.00 AM.png", png((40, 40)))
    assert r.status_code == 201
    assert r.json()["virtual_path"].endswith("/Screenshot 10.00.00 AM.png")


async def test_legacy_mock_ingestion_mode_still_supported() -> None:
    import dataclasses

    from test_backend_bff import SETTINGS

    harness = await _make(settings=dataclasses.replace(SETTINGS, ingestion_mode="mock"))
    try:
        sid = await harness.session()
        r = await _upload(harness, sid, "a.csv", b"x,y\n1,2\n")
        assert r.status_code == 201 and "lane" not in r.json()
    finally:
        await _close(harness)
