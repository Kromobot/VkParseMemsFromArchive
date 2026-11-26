from datetime import UTC, datetime
from pathlib import Path

from vk_meme_collector.domain import CandidateKind, Conversation, JobStatus, MediaCandidate, Occurrence
from vk_meme_collector.reports import ReportWriter
from vk_meme_collector.storage import CollectorStore


def test_report_escapes_chat_names_and_lists_failed_url(tmp_path: Path) -> None:
    store = CollectorStore(tmp_path / "state.sqlite3")
    url = "https://example.test/missing?x=1&y=2"
    candidate = MediaCandidate(
        "broken",
        url,
        CandidateKind.LINK,
        (Occurrence("chat", "1", "Аня", datetime(2026, 8, 1, tzinfo=UTC), url),),
    )
    store.replace_archive([Conversation("chat", "<Саша>", 1)], [candidate])
    store.set_status("broken", JobStatus.DEAD, error="HTTP 404")

    html_path, csv_path = ReportWriter(store, tmp_path / "output").write()

    html = html_path.read_text(encoding="utf-8")
    csv_text = csv_path.read_text(encoding="utf-8-sig")
    assert "&lt;Саша&gt;" in html
    assert "HTTP 404" in html
    assert url in csv_text
