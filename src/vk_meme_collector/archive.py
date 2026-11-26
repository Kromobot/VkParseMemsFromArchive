"""Read VK's HTML data-export archive without extracting it to disk."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Tag

from .domain import CandidateKind, Conversation, MediaCandidate, Occurrence

_PAGE_RE = re.compile(r"(?:^|/)messages/([^/]+)/messages\d+\.html$", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_HEADER_DATE_RE = re.compile(
    r"^(?P<sender>.*?),\s*(?P<day>\d{1,2})\s+(?P<month>[а-яё]+)\s+"
    r"(?P<year>\d{4})\s+в\s+(?P<hour>\d{1,2}):(?P<minute>\d{2}):(?P<second>\d{2})$",
    re.IGNORECASE,
)
_MONTHS = {
    "янв": 1,
    "фев": 2,
    "мар": 3,
    "апр": 4,
    "май": 5,
    "мая": 5,
    "июн": 6,
    "июл": 7,
    "авг": 8,
    "сен": 9,
    "сент": 9,
    "окт": 10,
    "ноя": 11,
    "дек": 12,
}
_TRACKING_KEYS = {"fbclid", "gclid", "yclid", "_openstat", "mc_cid", "mc_eid"}
_VIDEO_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "youtu.be",
    "rutube.ru",
    "www.rutube.ru",
    "tiktok.com",
    "www.tiktok.com",
    "instagram.com",
    "www.instagram.com",
    "vkvideo.ru",
    "www.vkvideo.ru",
    "coub.com",
}

ProgressCallback = Callable[[int, int], None]


def canonicalize_url(value: str) -> str:
    """Normalize a URL for source-level deduplication without removing access keys."""
    value = value.strip().rstrip(".,;:!?)]}")
    parts = urlsplit(value)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ValueError(f"unsupported URL: {value}")
    host = parts.hostname.lower()
    if parts.port and not ((parts.scheme == "http" and parts.port == 80) or (parts.scheme == "https" and parts.port == 443)):
        host = f"{host}:{parts.port}"
    if host in {"vk.com", "www.vk.com", "m.vk.com"} and parts.path.rstrip("/") == "/away.php":
        target = dict(parse_qsl(parts.query)).get("to")
        if target:
            return canonicalize_url(unquote(target))
    query = []
    for key, item in parse_qsl(parts.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered.startswith("utm_") or lowered in _TRACKING_KEYS:
            continue
        query.append((key, item))
    query.sort(key=lambda pair: (pair[0].lower(), pair[1]))
    normalized_path = quote(unquote(parts.path or "/"), safe="/%:@!$&'()*+,;=-._~")
    return urlunsplit((parts.scheme.lower(), host, normalized_path, urlencode(query, doseq=True), ""))


def infer_kind(url: str) -> CandidateKind:
    parts = urlsplit(url)
    path = parts.path.lower()
    suffix = PurePosixPath(path).suffix
    if suffix in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".avif"}:
        return CandidateKind.IMAGE
    if suffix in {".gif", ".apng"}:
        return CandidateKind.ANIMATION
    if suffix in {".mp4", ".webm", ".mov", ".mkv", ".m4v"}:
        return CandidateKind.VIDEO
    if parts.hostname and parts.hostname.lower() in _VIDEO_HOSTS:
        return CandidateKind.VIDEO
    if parts.hostname and parts.hostname.lower().endswith("vk.com") and path.startswith(("/video", "/clip")):
        return CandidateKind.VIDEO
    if parts.hostname and parts.hostname.lower().endswith("vk.com") and path.startswith("/photo"):
        return CandidateKind.IMAGE
    return CandidateKind.LINK


class VkArchiveReader:
    """Adapter for the `messages/index-messages.html` VK export shape."""

    def __init__(self, archive_path: str | Path) -> None:
        self.archive_path = Path(archive_path)

    def _open(self) -> ZipFile:
        if not self.archive_path.is_file():
            raise ValueError(f"archive not found: {self.archive_path}")
        try:
            archive = ZipFile(self.archive_path)
        except BadZipFile as exc:
            raise ValueError("selected file is not a readable ZIP archive") from exc
        if not any(name.lower().endswith("messages/index-messages.html") for name in archive.namelist()):
            archive.close()
            raise ValueError(
                "VK messages index was not found; expected messages/index-messages.html in the ZIP"
            )
        return archive

    def scan(self, progress: ProgressCallback | None = None) -> list[Conversation]:
        with self._open() as archive:
            pages = self._conversation_pages(archive)
            conversations = []
            total_pages = sum(len(names) for names in pages.values())
            completed_pages = 0
            for conversation_id, names in sorted(pages.items(), key=lambda item: item[0]):
                title = conversation_id
                message_count = 0
                for name in sorted(names, key=_page_sort_key):
                    soup = BeautifulSoup(archive.read(name), "html.parser")
                    crumbs = soup.select(".ui_crumb")
                    if crumbs:
                        possible_title = crumbs[-1].get_text(" ", strip=True)
                        if possible_title and possible_title.lower() != "messages":
                            title = possible_title
                    message_count += len(soup.select(".item"))
                    completed_pages += 1
                    if progress is not None:
                        progress(completed_pages, total_pages)
                conversations.append(Conversation(conversation_id, title, message_count))
            return conversations

    def iter_candidates(
        self,
        conversation_ids: set[str],
        progress: ProgressCallback | None = None,
    ) -> list[MediaCandidate]:
        grouped: dict[str, list[Occurrence]] = defaultdict(list)
        kinds: dict[str, CandidateKind] = {}
        with self._open() as archive:
            pages = self._conversation_pages(archive)
            total_pages = sum(len(pages.get(item, [])) for item in conversation_ids)
            completed_pages = 0
            for conversation_id in sorted(conversation_ids):
                for name in sorted(pages.get(conversation_id, []), key=_page_sort_key):
                    soup = BeautifulSoup(archive.read(name), "html.parser")
                    for index, item in enumerate(soup.select(".item")):
                        sender, sent_at = _parse_header(item)
                        message_id = f"{name}:{index}"
                        for source_url, hinted_kind in _urls_from_item(item):
                            try:
                                canonical = canonicalize_url(source_url)
                            except ValueError:
                                continue
                            grouped[canonical].append(
                                Occurrence(conversation_id, message_id, sender, sent_at, source_url)
                            )
                            kind = hinted_kind if hinted_kind is not CandidateKind.UNKNOWN else infer_kind(canonical)
                            if kinds.get(canonical, CandidateKind.LINK) is CandidateKind.LINK or kind is not CandidateKind.LINK:
                                kinds[canonical] = kind
                    completed_pages += 1
                    if progress is not None:
                        progress(completed_pages, total_pages)
        candidates = []
        for canonical in sorted(grouped):
            identifier = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
            candidates.append(
                MediaCandidate(identifier, canonical, kinds.get(canonical, CandidateKind.LINK), tuple(grouped[canonical]))
            )
        return candidates

    @staticmethod
    def _conversation_pages(archive: ZipFile) -> dict[str, list[str]]:
        pages: dict[str, list[str]] = defaultdict(list)
        for name in archive.namelist():
            normalized = name.replace("\\", "/")
            match = _PAGE_RE.search(normalized)
            if match:
                pages[match.group(1)].append(name)
        return pages


def _page_sort_key(name: str) -> tuple[int, str]:
    match = re.search(r"messages(\d+)\.html$", name, re.IGNORECASE)
    return (int(match.group(1)) if match else 0, name)


def _parse_header(item: Tag) -> tuple[str, datetime]:
    header = item.select_one(".message__header")
    text = header.get_text(" ", strip=True) if header else "Неизвестный отправитель"
    match = _HEADER_DATE_RE.match(text)
    if not match:
        return text or "Неизвестный отправитель", datetime.fromtimestamp(0, ZoneInfo("Europe/Moscow"))
    month_key = match.group("month").lower().rstrip(".")
    month = _MONTHS.get(month_key[:3], _MONTHS.get(month_key, 1))
    return match.group("sender").strip(), datetime(
        int(match.group("year")),
        month,
        int(match.group("day")),
        int(match.group("hour")),
        int(match.group("minute")),
        int(match.group("second")),
        tzinfo=ZoneInfo("Europe/Moscow"),
    )


def _urls_from_item(item: Tag) -> list[tuple[str, CandidateKind]]:
    urls: list[tuple[str, CandidateKind]] = []
    header = item.select_one(".message__header")
    for anchor in item.find_all("a", href=True):
        if header is not None and (anchor is header or header in anchor.parents):
            continue
        urls.append((str(anchor["href"]), _attachment_kind_hint(anchor)))
    text_parts = []
    for text in item.stripped_strings:
        if header is not None and text in header.stripped_strings:
            continue
        text_parts.append(text)
    for match in _URL_RE.finditer(" ".join(text_parts)):
        urls.append((match.group(0), CandidateKind.UNKNOWN))
    deduplicated: dict[str, CandidateKind] = {}
    for url, kind in urls:
        previous = deduplicated.get(url, CandidateKind.UNKNOWN)
        deduplicated[url] = kind if kind is not CandidateKind.UNKNOWN else previous
    return list(deduplicated.items())


def _attachment_kind_hint(anchor: Tag) -> CandidateKind:
    context = anchor.get_text(" ", strip=True)
    attachment = anchor.find_parent(class_="attachment")
    if attachment is not None:
        context += " " + attachment.get_text(" ", strip=True)
    lowered = context.lower()
    if any(word in lowered for word in ("видеозап", "видео", "клип", ".mp4", ".webm")):
        return CandidateKind.VIDEO
    if any(word in lowered for word in ("gif", "гиф", "анимац", ".apng")):
        return CandidateKind.ANIMATION
    if any(word in lowered for word in ("фотограф", "изображен", ".jpg", ".jpeg", ".png", ".webp")):
        return CandidateKind.IMAGE
    return CandidateKind.UNKNOWN
