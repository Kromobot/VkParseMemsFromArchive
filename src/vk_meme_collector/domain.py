"""Stable domain types shared by archive, pipeline, storage, and UI layers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class CandidateKind(StrEnum):
    IMAGE = "image"
    ANIMATION = "animation"
    VIDEO = "video"
    LINK = "link"
    UNKNOWN = "unknown"


class JobStatus(StrEnum):
    QUEUED = "queued"
    CHECKING = "checking"
    DOWNLOADING = "downloading"
    COMPRESSING = "compressing"
    READY = "ready"
    DUPLICATE = "duplicate"
    DEAD = "dead"
    AUTH_REQUIRED = "auth_required"
    GEO_BLOCKED = "geo_blocked"
    RATE_LIMITED = "rate_limited"
    UNSUPPORTED = "unsupported"
    TOO_LONG = "too_long"
    TOO_LARGE = "too_large"
    INVALID_MEDIA = "invalid_media"
    QUARANTINED = "quarantined"


@dataclass(frozen=True, slots=True)
class Conversation:
    conversation_id: str
    title: str
    message_count: int = 0

    def __post_init__(self) -> None:
        if not self.title.strip():
            raise ValueError("conversation title must not be blank")


@dataclass(frozen=True, slots=True)
class Occurrence:
    conversation_id: str
    message_id: str
    sender: str
    sent_at: datetime
    source_url: str


@dataclass(frozen=True, slots=True)
class MediaCandidate:
    candidate_id: str
    canonical_url: str
    kind: CandidateKind
    occurrences: tuple[Occurrence, ...]
    status: JobStatus = field(default=JobStatus.QUEUED)
    title: str = ""
    thumbnail_url: str | None = None

