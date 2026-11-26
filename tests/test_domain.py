from datetime import UTC, datetime

from vk_meme_collector.domain import (
    CandidateKind,
    Conversation,
    JobStatus,
    MediaCandidate,
    Occurrence,
)


def test_media_candidate_keeps_every_dialog_occurrence_for_one_source() -> None:
    first = Occurrence(
        conversation_id="chat-1",
        message_id="100",
        sender="Саша",
        sent_at=datetime(2026, 8, 27, 10, 30, tzinfo=UTC),
        source_url="https://example.test/meme.jpg",
    )
    second = Occurrence(
        conversation_id="chat-2",
        message_id="200",
        sender="Аня",
        sent_at=datetime(2026, 8, 27, 11, 0, tzinfo=UTC),
        source_url="https://example.test/meme.jpg?utm_source=vk",
    )

    candidate = MediaCandidate(
        candidate_id="candidate-1",
        canonical_url="https://example.test/meme.jpg",
        kind=CandidateKind.IMAGE,
        occurrences=(first, second),
    )

    assert candidate.status is JobStatus.QUEUED
    assert [item.conversation_id for item in candidate.occurrences] == ["chat-1", "chat-2"]


def test_conversation_rejects_blank_title() -> None:
    try:
        Conversation(conversation_id="chat-1", title="   ")
    except ValueError as exc:
        assert str(exc) == "conversation title must not be blank"
    else:
        raise AssertionError("blank conversation title was accepted")
