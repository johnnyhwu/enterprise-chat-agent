"""Main Agent v0.3.0: MultimodalVisionPlugin mounted, LLM_SUPPORTS_VISION wiring, wire-time
hydration in LLM_MODE=mock, and the deterministic demo vision flow (zoom → inspect_image)."""

from __future__ import annotations

import io
import uuid

from main_agent_service.app import build_llm, create_main_agent_runtime
from main_agent_service.config import ServiceSettings
from main_agent_service.demo_llm import DemoScenarioRouter
from PIL import Image

from agent_harness.adapters.inbound.auth import mock_token
from agent_harness.adapters.outbound.fast_upload_ingestion import FastUploadIngestionAdapter
from agent_harness.adapters.outbound.minio_artifact import InMemoryArtifactStoreAdapter
from agent_harness.adapters.outbound.pg_session_tree import InMemorySessionStoreAdapter
from agent_harness.adapters.outbound.pydantic_ai_llm import MockLLMAdapter, PydanticAIModelAdapter
from agent_harness.application.orchestrator import TurnOutcome
from agent_harness.domain.llm import IMAGE_REFS_KEY, MessageRole
from agent_harness.domain.session import NodeType, SessionNode


def png(size: tuple[int, int] = (1600, 1200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (30, 160, 90)).save(buf, "PNG")
    return buf.getvalue()


def test_llm_supports_vision_env_and_build_llm_wiring() -> None:
    assert ServiceSettings.from_env({}).llm_supports_vision is True
    off = ServiceSettings.from_env({"LLM_SUPPORTS_VISION": "false"})
    assert off.llm_supports_vision is False
    arts = InMemoryArtifactStoreAdapter()
    mock = build_llm(off, artifacts=arts)
    assert isinstance(mock, MockLLMAdapter)
    assert mock.supports_vision is False and mock._artifacts is arts
    real = build_llm(
        ServiceSettings(llm_mode="litellm", llm_base_url="http://litellm.invalid/v1"),
        artifacts=arts,
    )
    assert isinstance(real, PydanticAIModelAdapter)
    assert real.supports_vision is True and real._artifacts is arts


def test_vision_plugin_and_fast_ingestion_are_mounted() -> None:
    service = create_main_agent_runtime(ServiceSettings(sandbox_mode="none"))
    names = set(service.runtime.registry.names())
    assert {"inspect_image", "render_document_page"} <= names
    assert any(p.plugin_id == "multimodal-vision" for p in service.runtime.plugins)
    assert isinstance(service.ports.ingestion, FastUploadIngestionAdapter)


async def test_demo_vision_flow_zooms_with_inspect_image_and_hydrates_bytes() -> None:
    sessions = InMemorySessionStoreAdapter()
    arts = InMemoryArtifactStoreAdapter(session_check=sessions.get_session)
    llm = MockLLMAdapter(rules=[DemoScenarioRouter()], record_requests=True, artifact_store=arts)
    service = create_main_agent_runtime(
        ServiceSettings(sandbox_mode="none"), llm=llm, sessions=sessions, artifacts=arts
    )
    auth = await service.agent.authenticator.authenticate(f"Bearer {mock_token('alice')}")
    sid = str(uuid.uuid4())
    await sessions.create_session(auth, session_id=sid)
    anchor = await sessions.append_node(
        auth,
        SessionNode(session_id=sid, node_type=NodeType.USER,
                    payload={"text": "[upload]", "upload_notice": True}),
    )  # fmt: skip
    up = await FastUploadIngestionAdapter(arts).ingest_bytes(
        auth, sid, anchor.branch_id, f"/uploads/{uuid.uuid4()}/board.png", png()
    )

    result = await service.runtime.orchestrator.run_turn(
        auth, sid, "zoom into the details please", attachment_ids=[up.artifact.artifact_id]
    )
    assert result.outcome is TurnOutcome.COMPLETED
    path = await sessions.get_active_path(auth, sid)
    tool = next(n for n in path if n.node_type is NodeType.TOOL_RESULT)
    assert tool.payload["tool_name"] == "inspect_image"
    assert "data" not in tool.payload[IMAGE_REFS_KEY][0]
    assert tool.payload[IMAGE_REFS_KEY][0]["region"] == [0, 0, 800, 600]
    second = llm.requests[1].messages
    tool_msg = next(m for m in second if m.role is MessageRole.TOOL)
    assert tool_msg.images and tool_msg.images[0].data  # tool image hydrated within the turn
    assert "I can see 1 attached image(s)" in result.final_text
    assert "board.png (1600x1200, image/jpeg" in result.final_text
    assert "bytes received" in result.final_text and "Zoomed view" in result.final_text

    # Bob can never see Alice's image, even by artifact id
    bob = await service.agent.authenticator.authenticate(f"Bearer {mock_token('bob')}")
    bob_sid = str(uuid.uuid4())
    await sessions.create_session(bob, session_id=bob_sid)
    try:
        leak = await service.runtime.orchestrator.run_turn(
            bob, bob_sid, "zoom", attachment_ids=[up.artifact.artifact_id]
        )
    except Exception as exc:  # rejected outright is acceptable
        assert "board.png" not in str(exc)
    else:
        assert "board.png" not in (leak.final_text or "")
        assert "bytes received" not in (leak.final_text or "")
        bob_path = await sessions.get_active_path(bob, bob_sid)
        assert all(not n.payload.get(IMAGE_REFS_KEY) for n in bob_path)
