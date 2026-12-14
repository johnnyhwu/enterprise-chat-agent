"""Media budget & KV-cache governance for images in the LLM context (pure Python).

Images are expensive (≈1,500 tokens each) and — unlike text — cannot be summarised in
place, so the harness governs them with three deterministic rules:

Golden Rule 1 — tool images live for one turn
    Images returned by tools (``inspect_image`` crops, ``render_document_page`` renders)
    stay visible for every iteration of the turn that produced them. In later turns they
    are replaced by a short text note telling the model how to get them back. Prior-turn
    messages therefore never change *again* after their turn ends.

Golden Rule 2 — user images use hysteresis (8 → 4, 16 MiB → 8 MiB)
    User uploads stay untouched while the active set is within the *trigger* budget
    (count ≤ 8 and bytes ≤ 16 MiB): the message prefix is byte-identical, so the
    provider KV cache keeps hitting. Only when a trigger is exceeded are the OLDEST user
    images evicted in one batch, down to the *target* (count ≤ 4 and bytes ≤ 8 MiB). An
    evicted image is *latched*: it stays evicted forever (no flip-flop), and its slot
    gets an anti-hallucination placeholder so the model does not "remember" pixels it
    can no longer see.

Golden Rule 3 — images cost a fixed token estimate
    Token estimation adds ``image_token_estimate`` (1,500) per live image and never
    counts base64 bytes; compaction transcripts show ``[image: <name>]`` and never read
    the ArtifactStore.

Latches are reconstructed deterministically from the (append-only) session path with
:func:`replay_user_image_latches`, seeded by the ``evicted_image_ids`` stored on the
latest compaction node — so every stateless pod computes the same view.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from agent_harness.domain.llm import ImagePart, LLMMessage, MessageRole

__all__ = [
    "EVICTED_IMAGE_IDS_KEY",
    "MediaBudgetPolicy",
    "apply_media_policy",
    "evicted_user_image_note",
    "image_tokens",
    "omitted_tool_image_note",
    "replay_user_image_latches",
    "select_user_image_evictions",
]

#: compaction-node payload key carrying the latched evicted user-image artifact ids
EVICTED_IMAGE_IDS_KEY = "evicted_image_ids"


@dataclass(frozen=True, slots=True)
class MediaBudgetPolicy:
    image_token_estimate: int = 1_500
    user_image_trigger_count: int = 8
    user_image_target_count: int = 4
    user_image_trigger_bytes: int = 16 * 1024 * 1024
    user_image_target_bytes: int = 8 * 1024 * 1024

    def __post_init__(self) -> None:
        if self.image_token_estimate < 0:
            raise ValueError("image_token_estimate must be >= 0")
        if not 0 <= self.user_image_target_count <= self.user_image_trigger_count:
            raise ValueError("need 0 <= user_image_target_count <= user_image_trigger_count")
        if not 0 <= self.user_image_target_bytes <= self.user_image_trigger_bytes:
            raise ValueError("need 0 <= user_image_target_bytes <= user_image_trigger_bytes")


def omitted_tool_image_note(image: ImagePart) -> str:
    return (
        f"[Tool image omitted from prior turn: {image.label}. "
        "Call inspect_image or render_document_page again if needed.]"
    )


def evicted_user_image_note(image: ImagePart) -> str:
    return (
        f"[This image ({image.label}) was evicted to save context and is no longer visible. "
        "Do not guess its contents from memory; "
        f"call inspect_image('{image.label}') if you need to see it again.]"
    )


def image_tokens(count: int, policy: MediaBudgetPolicy | None = None) -> int:
    return count * (policy or MediaBudgetPolicy()).image_token_estimate


def _with_notes(msg: LLMMessage, keep: tuple[ImagePart, ...], notes: Sequence[str]) -> LLMMessage:
    if not notes:
        return dataclasses.replace(msg, images=keep)
    body = "\n".join(notes)
    content = f"{msg.content}\n{body}" if msg.content else body
    return dataclasses.replace(msg, content=content, images=keep)


def select_user_image_evictions(active: Sequence[ImagePart], policy: MediaBudgetPolicy) -> set[str]:
    """Hysteresis core: ids to evict from the chronologically ordered ``active`` list.

    Nothing is evicted while count and bytes are within the trigger budget; otherwise
    the oldest images go until count and bytes are within the target budget.
    """
    count = len(active)
    total = sum(max(0, img.size_bytes) for img in active)
    if count <= policy.user_image_trigger_count and total <= policy.user_image_trigger_bytes:
        return set()
    evicted: set[str] = set()
    for img in active:
        if count <= policy.user_image_target_count and total <= policy.user_image_target_bytes:
            break
        evicted.add(img.artifact_id)
        count -= 1
        total -= max(0, img.size_bytes)
    return evicted


def replay_user_image_latches(
    steps: Iterable[Sequence[ImagePart]],
    policy: MediaBudgetPolicy,
    seed: Iterable[str] = (),
) -> set[str]:
    """Rebuild the latched set by replaying user-image arrivals in order.

    ``steps`` is one entry per user message (its images, in order). After each arrival
    the hysteresis rule is evaluated exactly as :func:`apply_media_policy` would have at
    that moment, so replaying a path prefix always yields the same latches.
    """
    latched = set(seed)
    active: list[ImagePart] = []
    for images in steps:
        active.extend(img for img in images if img.artifact_id not in latched)
        evict = select_user_image_evictions(active, policy)
        if evict:
            latched |= evict
            active = [img for img in active if img.artifact_id not in latched]
    return latched


def apply_media_policy(
    messages: list[LLMMessage],
    *,
    current_turn_start_idx: int,
    policy: MediaBudgetPolicy,
    latched_evicted_ids: set[str] | None = None,
) -> tuple[list[LLMMessage], set[str]]:
    """Apply Golden Rules 1 and 2; returns ``(messages, new_latched_evicted_ids)``.

    The input list is not mutated. Messages whose images are unaffected are returned
    as the very same objects (byte-identical prefix).
    """
    out = list(messages)
    latched = set(latched_evicted_ids or ())

    # Rule 1: prior-turn tool images become a deterministic note
    for i, msg in enumerate(out):
        if i >= current_turn_start_idx:
            break
        if msg.role is MessageRole.TOOL and msg.images:
            out[i] = _with_notes(msg, (), [omitted_tool_image_note(img) for img in msg.images])

    # Rule 2a: strip already-latched user images
    for i, msg in enumerate(out):
        if msg.role is not MessageRole.USER or not msg.images:
            continue
        if not any(img.artifact_id in latched for img in msg.images):
            continue
        keep = tuple(img for img in msg.images if img.artifact_id not in latched)
        notes = [evicted_user_image_note(img) for img in msg.images if img.artifact_id in latched]
        out[i] = _with_notes(msg, keep, notes)

    # Rule 2b: hysteresis over the remaining active user images
    active = [img for msg in out if msg.role is MessageRole.USER for img in msg.images]
    evict = select_user_image_evictions(active, policy)
    if evict:
        latched |= evict
        for i, msg in enumerate(out):
            if msg.role is not MessageRole.USER or not msg.images:
                continue
            if not any(img.artifact_id in evict for img in msg.images):
                continue
            keep = tuple(img for img in msg.images if img.artifact_id not in evict)
            notes = [evicted_user_image_note(img) for img in msg.images if img.artifact_id in evict]
            out[i] = _with_notes(msg, keep, notes)
    return out, latched
