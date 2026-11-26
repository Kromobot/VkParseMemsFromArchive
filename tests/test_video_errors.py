"""yt-dlp error text must drive the right job status - the reasons differ."""

from __future__ import annotations

import pytest

from vk_meme_collector.domain import JobStatus
from vk_meme_collector.pipeline import classify_video_error, clean_ytdlp_message


@pytest.mark.parametrize(
    "message",
    [
        "ERROR: [vk] Access restricted",
        "ERROR: [vk] Video only available to signed-in users",
        "ERROR: [vk] This video is only available for registered users",
        "ERROR: [vk] Video only available to followers",
        "ERROR: [vk] Sign in to confirm you are not a bot",
        "ERROR: Private video, use --cookies",
        "ERROR: [youtube] This video is only available to Music Premium members",
        "ERROR: [instagram] Requested content is not available, rate-limit reached or login required",
    ],
)
def test_restricted_or_signed_in_content_needs_login(message: str) -> None:
    assert classify_video_error(message) is JobStatus.AUTH_REQUIRED


@pytest.mark.parametrize(
    "message",
    [
        "ERROR: [youtube] 6h2OijqOJiM: Video unavailable",
        "ERROR: [vk] Video not found",
        "ERROR: This video has been removed",
        "ERROR: [vk] This clip was deleted and is unavailable",
        "ERROR: [vk] This video has been deleted and is no longer available",
        "ERROR: [vk] This clip is unavailable because the creator is blocked",
    ],
)
def test_missing_content_is_dead_not_unsupported(message: str) -> None:
    assert classify_video_error(message) is JobStatus.DEAD


@pytest.mark.parametrize(
    "message",
    [
        "ERROR: [youtube] AJ-cyrKSUcg: The page needs to be reloaded",
        "ERROR: [vk] Unable to extract data",
    ],
)
def test_extractor_failures_are_marked_for_retry(message: str) -> None:
    """A page that failed to load is not a verdict about the video itself."""
    assert classify_video_error(message) is JobStatus.INVALID_MEDIA


@pytest.mark.parametrize(
    "message",
    [
        "ERROR: Unsupported URL: https://example.test/page",
        "ERROR: [generic] No video formats found",
    ],
)
def test_genuinely_unsupported_stays_unsupported(message: str) -> None:
    assert classify_video_error(message) is JobStatus.UNSUPPORTED


def test_reason_survives_colour_codes() -> None:
    """yt-dlp wraps its errors in ANSI escapes; the status must still be right."""
    assert classify_video_error("\x1b[0;31mERROR:\x1b[0m [vk] Access restricted") is JobStatus.AUTH_REQUIRED


def test_message_is_cleaned_for_the_user() -> None:
    cleaned = clean_ytdlp_message("\x1b[0;31mERROR:\x1b[0m \x1b[0;31mERROR:\x1b[0m [vk] Access restricted")

    assert "\x1b" not in cleaned
    assert "0;31m" not in cleaned, "colour codes must go, not just the escape character"
    assert "ERROR:" not in cleaned
    assert cleaned == "[vk] Access restricted"


def test_unsupported_wins_only_when_nothing_else_matches() -> None:
    """A restricted video mentioning a format must still read as restricted."""
    assert classify_video_error("ERROR: [vk] Access restricted, no formats found") is JobStatus.AUTH_REQUIRED
