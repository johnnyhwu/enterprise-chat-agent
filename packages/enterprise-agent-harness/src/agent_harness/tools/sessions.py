"""Cross-session tools: list_sessions, search_sessions, read_session.

Scoping comes exclusively from ``ctx.auth`` → ``SessionStorePort`` (which enforces
``user_id = auth.user_id`` and RLS). None of these tools accept a user identifier.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from agent_harness.domain.errors import NotFoundError
from agent_harness.domain.session import NodeType, Session, SessionNode
from agent_harness.domain.skill import ToolDefinition
from agent_harness.ports.storage import SessionStorePort
from agent_harness.tools.base import (
    BuiltinTool,
    ToolContext,
    ToolOutput,
    error,
    opt_int,
    req_str,
    schema,
)

MAX_NODE_CHARS = 4_000


def _fmt_session(s: Session) -> str:
    updated = s.updated_at.isoformat() if s.updated_at else "-"
    return f"{s.id}\t{s.title}\t{s.status}\t{updated}"


def _node_text(node: SessionNode) -> str:
    payload = node.payload
    text = payload.get("text") if isinstance(payload.get("text"), str) else None
    if text is None:
        text = payload.get("content") if isinstance(payload.get("content"), str) else None
    if text is None:
        text = json.dumps(dict(payload), ensure_ascii=False, default=str)
    if len(text) > MAX_NODE_CHARS:
        text = text[:MAX_NODE_CHARS] + " …[truncated]"
    return text


class SessionTools:
    def __init__(self, sessions: SessionStorePort) -> None:
        self._sessions = sessions

    async def list_sessions(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        limit = opt_int(args, "limit", 20, lo=1, hi=100) or 20
        offset = opt_int(args, "offset", 0, lo=0) or 0
        sessions = await self._sessions.list_sessions(ctx.auth, limit=limit, offset=offset)
        if not sessions:
            return ToolOutput(content="(no sessions)")
        return ToolOutput(
            content="session_id\ttitle\tstatus\tupdated_at\n"
            + "\n".join(_fmt_session(s) for s in sessions)
        )

    async def search_sessions(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        query = req_str(args, "query", max_len=500)
        limit = opt_int(args, "limit", 10, lo=1, hi=50) or 10
        hits = await self._sessions.search_sessions(ctx.auth, query, limit=limit)
        if not hits:
            return ToolOutput(content=f"(no sessions match {query!r})")
        return ToolOutput(content="\n".join(_fmt_session(s) for s in hits))

    async def read_session(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        session_id = req_str(args, "session_id", max_len=64)
        max_nodes = opt_int(args, "max_nodes", 50, lo=1, hi=500) or 50
        try:
            session = await self._sessions.get_session(ctx.auth, session_id)
            nodes = await self._sessions.read_session(ctx.auth, session_id, max_nodes=max_nodes)
        except NotFoundError:
            # identical message whether missing or owned by someone else
            return error(f"session not found: {session_id}")
        lines = [f"# {session.title} ({session.id})"]
        for node in nodes:
            if node.node_type in (NodeType.GUARDRAIL_BLOCKED,):
                continue
            lines.append(f"[{node.node_type}] {_node_text(node)}")
        return ToolOutput(content="\n".join(lines))

    def tools(self) -> list[BuiltinTool]:
        return [
            BuiltinTool(
                ToolDefinition(
                    "list_sessions",
                    "List your own previous chat sessions (most recent first).",
                    schema(
                        {
                            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                            "offset": {"type": "integer", "minimum": 0},
                        }
                    ),
                ),
                self.list_sessions,
                parallel_safe=True,
            ),
            BuiltinTool(
                ToolDefinition(
                    "search_sessions",
                    "Search your own previous sessions by title or message content.",
                    schema(
                        {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1}},
                        ["query"],
                    ),
                ),
                self.search_sessions,
                parallel_safe=True,
            ),
            BuiltinTool(
                ToolDefinition(
                    "read_session",
                    "Read the active conversation of one of your own previous sessions.",
                    schema(
                        {
                            "session_id": {"type": "string"},
                            "max_nodes": {"type": "integer", "minimum": 1, "maximum": 500},
                        },
                        ["session_id"],
                    ),
                ),
                self.read_session,
                parallel_safe=True,
            ),
        ]
