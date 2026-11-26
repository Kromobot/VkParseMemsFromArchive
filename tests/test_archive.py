from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from vk_meme_collector.archive import VkArchiveReader
from vk_meme_collector.domain import CandidateKind


INDEX_HTML = """
<html><body>
  <a href="123/messages0.html">Саша</a>
  <a href="456/messages0.html">Аня</a>
</body></html>
"""

SASHA_HTML = """
<html><body>
  <div class="ui_crumb">Messages</div><div class="ui_crumb">Саша</div>
  <div class="item">
    <div class="message__header"><a href="https://vk.com/id1">Саша</a>, 27 авг 2026 в 14:22:00</div>
    <div class="message">Смотри <a href="https://example.test/meme.jpg?utm_source=vk#photo">мем</a></div>
    <a class="attachment__link" href="https://vk.com/video-1_2">Видеозапись</a>
    <div class="attachment"><div class="attachment__description">Фотография</div><a class="attachment__link" href="https://vk.com/photo-1_3">Открыть</a></div>
  </div>
  <div class="item">
    <div class="message__header">Вы, 27 авг 2026 в 14:30:00</div>
    <div class="message">Дубль https://example.test/meme.jpg?fbclid=tracking</div>
  </div>
</body></html>
"""

ANYA_HTML = """
<html><body>
  <div class="ui_crumb">Messages</div><div class="ui_crumb">Аня</div>
  <div class="item">
    <div class="message__header">Аня, 26 авг 2026 в 10:00:00</div>
    <div class="message"><a href="https://example.test/article">Статья</a></div>
  </div>
</body></html>
"""


def make_archive(path: Path) -> None:
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr("messages/index-messages.html", INDEX_HTML)
        archive.writestr("messages/123/messages0.html", SASHA_HTML)
        archive.writestr("messages/456/messages0.html", ANYA_HTML)


def test_scan_reads_dialogs_from_official_html_shape(tmp_path: Path) -> None:
    archive_path = tmp_path / "vk.zip"
    make_archive(archive_path)

    conversations = VkArchiveReader(archive_path).scan()

    assert [(item.conversation_id, item.title, item.message_count) for item in conversations] == [
        ("123", "Саша", 2),
        ("456", "Аня", 1),
    ]


def test_scan_reports_page_progress(tmp_path: Path) -> None:
    archive_path = tmp_path / "vk.zip"
    make_archive(archive_path)
    progress: list[tuple[int, int]] = []

    VkArchiveReader(archive_path).scan(lambda done, total: progress.append((done, total)))

    assert progress == [(1, 2), (2, 2)]


def test_candidates_merge_tracking_variants_and_keep_occurrences(tmp_path: Path) -> None:
    archive_path = tmp_path / "vk.zip"
    make_archive(archive_path)

    candidates = list(VkArchiveReader(archive_path).iter_candidates({"123"}))

    image = next(item for item in candidates if item.kind is CandidateKind.IMAGE)
    video = next(item for item in candidates if item.kind is CandidateKind.VIDEO)
    vk_photo = next(item for item in candidates if item.canonical_url == "https://vk.com/photo-1_3")
    assert image.canonical_url == "https://example.test/meme.jpg"
    assert len(image.occurrences) == 2
    assert video.canonical_url == "https://vk.com/video-1_2"
    assert vk_photo.kind is CandidateKind.IMAGE


def test_candidate_import_reports_selected_page_progress(tmp_path: Path) -> None:
    archive_path = tmp_path / "vk.zip"
    make_archive(archive_path)
    progress: list[tuple[int, int]] = []

    VkArchiveReader(archive_path).iter_candidates(
        {"123"}, lambda done, total: progress.append((done, total))
    )

    assert progress == [(1, 1)]


def test_unknown_zip_shape_reports_actionable_error(tmp_path: Path) -> None:
    archive_path = tmp_path / "unknown.zip"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("readme.txt", "nothing here")

    try:
        VkArchiveReader(archive_path).scan()
    except ValueError as exc:
        assert "messages/index-messages.html" in str(exc)
    else:
        raise AssertionError("unknown archive shape was silently accepted")
