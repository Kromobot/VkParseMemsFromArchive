"""End-to-end validation, download, compression, and exact deduplication."""

from __future__ import annotations

import os
import re
import shutil
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import urlsplit

import yt_dlp

from .cookies import VK_SESSION_COOKIE, _without_cookie
from .domain import CandidateKind, JobStatus
from .download import DirectDownloader, DownloadTooLarge
from .media import (
    MediaProcessingError,
    MediaProcessor,
    create_video_thumbnail,
    perceptual_hash_image,
    sha256_file,
    video_fingerprint,
)
from .network import NetworkProbe
from .storage import CollectorStore


@dataclass(frozen=True, slots=True)
class RemoteVideoInfo:
    duration: float
    title: str
    thumbnail_url: str | None
    extension: str


@dataclass(frozen=True, slots=True)
class UiEvent:
    candidate_id: str
    status: JobStatus
    progress: float
    message: str = ""


class VideoClient(Protocol):
    def inspect(self, url: str) -> RemoteVideoInfo: ...

    def download(
        self,
        url: str,
        destination: Path,
        on_progress: Callable[[float], None] | None = None,
    ) -> Path: ...


class SharedCookieJar:
    """Loads a cookie jar once and hands the same object to every client.

    yt-dlp resolves ``cookiefile`` and ``cookiesfrombrowser`` lazily, once per
    :class:`yt_dlp.YoutubeDL` instance, and this project builds one instance per
    video. Reading a browser ten times a second is wasteful, and the exported
    file turned out to be an unreliable hand-off: a cookie value containing a
    newline merges two records and yt-dlp then rejects the whole file with
    "too many values to unpack". Keeping the jar in memory removes the file from
    the path entirely.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jars: dict[tuple[object, ...], object] = {}
        self._errors: dict[tuple[object, ...], Exception] = {}
        self.loads = 0

    @staticmethod
    def _key(options: Mapping[str, object]) -> tuple[object, ...] | None:
        """Identity of the cookie source, deliberately ignoring file times.

        A jar that already exists in memory is its own identity: two clients
        built from the same source share it, clients built from a refreshed
        source do not. The export is rewritten whenever the user refreshes
        cookies, so a modification time in the key made the cache miss on every
        call.
        """
        provided = options.get("_cookie_jar")
        if provided is not None:
            return ("jar", id(provided))
        cookie_file = options.get("cookiefile")
        if cookie_file:
            return ("file", str(cookie_file))
        spec = options.get("cookiesfrombrowser")
        if spec:
            return ("browser", *(str(part) for part in spec))  # type: ignore[union-attr]
        return None

    def wrap(self, options: Mapping[str, object]) -> "yt_dlp.YoutubeDL":
        """A YoutubeDL whose ``cookiejar`` is a jar shared with its siblings."""
        merged = dict(options)
        shared = bool(merged.pop("_shared_cookie_jar", False))
        provided = merged.pop("_cookie_jar", None)
        client = yt_dlp.YoutubeDL(merged)
        if not shared:
            return client
        key = self._key({"_cookie_jar": provided} if provided is not None else merged)
        if key is None:
            return client

        with self._lock:
            failure = self._errors.get(key)
            if failure is not None:
                raise failure
            jar = self._jars.get(key)
            if jar is None:
                # A jar read once by the cookie layer never touches the file or
                # the browser again; only a bare file or browser spec is lazy.
                jar = provided
                if jar is None:
                    try:
                        jar = client.cookiejar  # loads from the browser or the file
                    except Exception as error:  # noqa: BLE001 - re-raised for the caller
                        self._errors[key] = error
                        raise
                self._jars[key] = jar
                self.loads += 1
            client.__dict__["cookiejar"] = jar
        return client


class YtDlpClient:
    """yt-dlp adapter that can be told to stop using a cookie jar that broke."""

    accepts_cookies = True

    def __init__(
        self,
        browser: str | None = None,
        max_source_bytes: int = 200_000_000,
        *,
        cookie_source: Mapping[str, object] | None = None,
        jar_cache: SharedCookieJar | None = None,
    ) -> None:
        self.browser = browser
        self.max_source_bytes = max_source_bytes
        self.cookie_source = dict(cookie_source or {})
        self.cookies_enabled = bool(self.browser) or bool(self.cookie_source)
        self._jar_cache = jar_cache or SharedCookieJar()

    def _cookie_options(self) -> dict[str, object]:
        """Cookie options for yt-dlp: an in-memory jar beats a cookie file.

        The jar was read once by the cookie layer, so handing it over directly
        keeps every client off the disk and off the browser. ``cookiefile`` is
        deliberately *not* passed alongside the jar: yt-dlp writes refreshed
        cookies back to that path, and a file written while other workers read
        it is exactly what used to break the run. A bare cookie file is still
        honoured for callers that have nothing but a path.
        """
        jar = self.cookie_source.get("_cookie_jar")
        if jar is not None:
            return {"_cookie_jar": jar}
        cookie_file = self.cookie_source.get("cookiefile")
        if cookie_file:
            return {"cookiefile": cookie_file}
        return {}

    def _options(self) -> dict[str, object]:
        options: dict[str, object] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "socket_timeout": 20,
            "retries": 3,
        }
        if self.cookies_enabled:
            options |= self._cookie_options()
            if "cookiesfrombrowser" not in options and "_cookie_jar" not in options:
                if not options.get("cookiefile") and self.browser:
                    options["cookiesfrombrowser"] = (self.browser,)
            options["_shared_cookie_jar"] = True
        return options

    def _client(self, options: Mapping[str, object] | None = None) -> "yt_dlp.YoutubeDL":
        return self._jar_cache.wrap(options if options is not None else self._options())

    def accept_cookies(self, enabled: bool) -> None:
        """Drop cookies for the rest of the run after the jar failed to load."""
        self.cookies_enabled = enabled
        if not enabled:
            self.cookie_source = {}

    def accept_cookies_source(self, options: Mapping[str, object]) -> None:
        """Swap in a different cookie source, keeping cookies in play."""
        self.cookie_source = dict(options)
        self.cookies_enabled = True

    def inspect(self, url: str) -> RemoteVideoInfo:
        client = self._client(self._options() | {"skip_download": True})
        info = client.extract_info(url, download=False)
        if info is None:
            raise RuntimeError("yt-dlp returned no metadata")
        return RemoteVideoInfo(
            duration=float(info.get("duration") or 0),
            title=str(info.get("title") or ""),
            thumbnail_url=info.get("thumbnail"),
            extension=str(info.get("ext") or "mp4"),
        )

    def _checked_output(self, path: Path) -> Path:
        if path.stat().st_size > self.max_source_bytes:
            path.unlink(missing_ok=True)
            raise DownloadTooLarge(f"source exceeds {self.max_source_bytes} bytes")
        return path

    def download(
        self,
        url: str,
        destination: Path,
        on_progress: Callable[[float], None] | None = None,
    ) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)

        def hook(payload: dict[str, object]) -> None:
            if not on_progress:
                return
            if payload.get("status") == "finished":
                on_progress(1.0)
                return
            downloaded = float(payload.get("downloaded_bytes") or 0)
            total = float(payload.get("total_bytes") or payload.get("total_bytes_estimate") or 0)
            if total:
                on_progress(min(0.999, downloaded / total))

        client = self._client(
            self._options()
            | {
                "format": "bv*[height<=720]+ba/b[height<=720]/b",
                "merge_output_format": "mp4",
                "max_filesize": self.max_source_bytes,
                "outtmpl": str(destination) + ".%(ext)s",
                "progress_hooks": [hook],
            }
        )
        info = client.extract_info(url, download=True)
        requested = (info or {}).get("requested_downloads") or []
        for item in requested:
            filepath = item.get("filepath")
            if filepath and Path(filepath).is_file():
                return self._checked_output(Path(filepath))
        candidates = [path for path in destination.parent.glob(destination.name + ".*") if path.suffix != ".part"]
        if not candidates:
            raise RuntimeError("yt-dlp did not create an output file")
        return self._checked_output(max(candidates, key=lambda path: path.stat().st_mtime))


class DownloadPipeline:
    def __init__(
        self,
        store: CollectorStore,
        output_root: str | Path,
        *,
        probe: NetworkProbe | None = None,
        direct_downloader: DirectDownloader | None = None,
        media_processor: MediaProcessor | None = None,
        video_client: VideoClient | None = None,
        event_sink: Callable[[UiEvent], None] | None = None,
        max_video_duration: float = 90.0,
        cookie_source: Mapping[str, object] | None = None,
        max_workers: int = 1,
        pause_gate: Callable[[], bool] | None = None,
    ) -> None:
        self.store = store
        self.output_root = Path(output_root)
        self.probe = probe or NetworkProbe()
        self.direct_downloader = direct_downloader or DirectDownloader(50_000_000)
        self.media_processor = media_processor or MediaProcessor()
        self.video_client = video_client or YtDlpClient(cookie_source=cookie_source)
        self.event_sink = event_sink or (lambda event: None)
        self.max_video_duration = max_video_duration
        # Returns False when the run was stopped while a worker was waiting.
        self._pause_gate = pause_gate or (lambda: True)
        self._cookie_note = ""
        self._cookie_source = dict(cookie_source or {})
        self._tried_without_session = False
        self.max_workers = max(1, max_workers)
        # ffmpeg is the real bottleneck: one encoder at a time wastes every extra
        # worker, so the gate scales with the pool instead of staying at 1.
        self._ffmpeg_gate = threading.Semaphore(max(1, min(max_ffmpeg_workers(), max_workers)))
        for directory in ("images", "animations", "videos", "quarantine", ".work", ".thumbnails"):
            (self.output_root / directory).mkdir(parents=True, exist_ok=True)
        self.sweep_work_directory()

    def sweep_work_directory(self, older_than_hours: float = 2.0) -> int:
        """Delete leftovers of interrupted work from ``.work``.

        A killed download, a crashed ffmpeg or a process stopped mid-merge all
        leave ``.part``, two-pass statistics and intermediate streams behind.
        Only files older than the cutoff are touched, so a run in progress is
        never disturbed.
        """
        cutoff = time.time() - older_than_hours * 3600
        removed = 0
        work = self.output_root / ".work"
        for path in work.iterdir() if work.is_dir() else ():
            if not path.is_file() or path.name.startswith("cookies-"):
                continue
            try:
                if path.stat().st_mtime >= cutoff:
                    continue
                path.unlink()
                removed += 1
            except OSError:
                continue
        return removed

    def cookie_statement(self) -> str:
        """Why cookies are not in use, if that happened; empty when all is well."""
        if not self._cookie_note:
            return ""
        return f"Cookies не применены: {self._cookie_note}. Видео качаются без них."

    def _drop_cookies(self, exc: Exception) -> bool:
        """Stop using a cookie jar that VK refuses, and say so once."""
        if not getattr(self.video_client, "accepts_cookies", False):
            return False
        if not getattr(self.video_client, "cookies_enabled", False):
            return False
        detail = " ".join(str(exc).split())[:200]

        # A dead VK session is the case that matters: sending it makes VK refuse
        # every video, while the same request without it is served normally. So
        # try the cookie file minus the session before giving up on cookies.
        stripped = self._cookie_source_without_session()
        if stripped is not None:
            self.video_client.accept_cookies_source(stripped)  # type: ignore[attr-defined]
            if not self._cookie_note:
                self._cookie_note = f"{detail} (сессия ВК отброшена)"
            return True

        self.video_client.accept_cookies(False)  # type: ignore[attr-defined]
        if not self._cookie_note:
            self._cookie_note = detail
        return True

    def _cookie_source_without_session(self) -> dict[str, object] | None:
        """The same cookies minus the VK session, filtered in memory.

        No cookie file is written here on purpose: this path fires mid-run, when
        ten workers are asking yt-dlp for the jar, and a file rewritten under a
        concurrent reader is what produced the intermittent "invalid Netscape
        format cookies file" failures.
        """
        if self._tried_without_session:
            return None
        self._tried_without_session = True
        jar = self._cookie_source.get("_cookie_jar")
        if jar is None:
            return None
        stripped = _without_cookie(jar, VK_SESSION_COOKIE)
        if len(stripped) <= 0 or len(stripped) == len(jar):  # type: ignore[arg-type]
            return None
        return {"_cookie_jar": stripped}

    def _video_call(self, call: Callable[[], object]) -> object:
        """Run one yt-dlp step, degrading from an unreadable cookie jar to none."""
        try:
            return call()
        except yt_dlp.utils.DownloadError as exc:
            if not self._drop_cookies(exc):
                raise
            return call()

    def _status(
        self,
        candidate_id: str,
        status: JobStatus,
        progress: float = 0.0,
        message: str = "",
        local_path: str | None = None,
    ) -> None:
        self.store.set_status(candidate_id, status, progress=progress, local_path=local_path, error=message or None)
        self.event_sink(UiEvent(candidate_id, status, progress, message))

    def process_candidate(self, candidate_id: str) -> None:
        candidate = self.store.get_candidate(candidate_id)
        if candidate.status in {JobStatus.READY, JobStatus.DUPLICATE}:
            return
        # Nothing is touched while the run is paused: a worker that already holds
        # a candidate leaves it queued, and the coordinator hands it out again
        # after resume. A download already in progress is allowed to finish
        # rather than throwing away the bytes it has.
        if not self._pause_gate():
            return
        self._status(candidate_id, JobStatus.CHECKING, 0.0)
        try:
            if candidate.kind is CandidateKind.LINK:
                result = self.probe.probe(candidate.canonical_url)
                self._status(candidate_id, result.status, 1.0, result.error or "")
                return
            if candidate.kind is CandidateKind.VIDEO:
                self._process_video(candidate_id, candidate.canonical_url)
                return
            self._process_direct_visual(candidate_id, candidate.canonical_url, candidate.kind)
        except DownloadTooLarge as exc:
            self._status(candidate_id, JobStatus.TOO_LARGE, 0.0, str(exc))
        except yt_dlp.utils.DownloadError as exc:
            status = classify_video_error(str(exc))
            message = clean_ytdlp_message(str(exc))
            if self._cookie_note:
                message = f"{message} (cookies не применены: {self._cookie_note})"
            self._status(candidate_id, status, 0.0, message)
        except Exception as exc:  # isolate one bad archive entry from the rest of the queue
            self._status(candidate_id, JobStatus.INVALID_MEDIA, 0.0, str(exc))

    def _process_direct_visual(self, candidate_id: str, url: str, kind: CandidateKind) -> None:
        result = self.probe.probe(url)
        if result.status is not JobStatus.READY:
            self._status(candidate_id, result.status, 0.0, result.error or "")
            return
        suffix = _suffix_for_url(result.final_url, result.content_type, kind)
        source = self.output_root / ".work" / f"{candidate_id}-source{suffix}"
        self._status(candidate_id, JobStatus.DOWNLOADING, 0.0)
        self.direct_downloader.download(
            result.final_url,
            source,
            lambda value: self._status(candidate_id, JobStatus.DOWNLOADING, value),
        )
        self._status(candidate_id, JobStatus.COMPRESSING, 0.0)
        try:
            if kind is CandidateKind.ANIMATION and source.stat().st_size > self.media_processor.max_bytes:
                with self._ffmpeg_gate:
                    prepared = self.media_processor.prepare_video(
                        source, self.output_root / ".work" / f"{candidate_id}-prepared.mp4"
                    )
                    self._finalize(candidate_id, prepared, "animations", video=True)
            else:
                prepared_suffix = suffix if source.stat().st_size <= self.media_processor.max_bytes else ".jpg"
                prepared = self.media_processor.prepare_image(
                    source, self.output_root / ".work" / f"{candidate_id}-prepared{prepared_suffix}"
                )
                self._finalize(candidate_id, prepared, "animations" if kind is CandidateKind.ANIMATION else "images")
        except MediaProcessingError as exc:
            quarantine = self.output_root / "quarantine" / source.name
            source.replace(quarantine)
            self._status(candidate_id, JobStatus.QUARANTINED, 1.0, str(exc), str(quarantine))
        finally:
            source.unlink(missing_ok=True)

    def _process_video(self, candidate_id: str, url: str) -> None:
        info = self._video_call(lambda: self.video_client.inspect(url))
        assert isinstance(info, RemoteVideoInfo)
        self.store.update_candidate_metadata(
            candidate_id, title=info.title, thumbnail_url=info.thumbnail_url
        )
        if info.duration <= 0:
            self._status(candidate_id, JobStatus.INVALID_MEDIA, 0.0, "video duration is unknown")
            return
        if info.duration > self.max_video_duration:
            self._status(
                candidate_id,
                JobStatus.TOO_LONG,
                1.0,
                f"duration {info.duration:.1f}s exceeds {self.max_video_duration:.0f}s",
            )
            return
        self._status(candidate_id, JobStatus.DOWNLOADING, 0.0)
        source = self._reusable_source(candidate_id) or self._video_call(
            lambda: self.video_client.download(
                url,
                self.output_root / ".work" / f"{candidate_id}-source",
                lambda value: self._status(candidate_id, JobStatus.DOWNLOADING, value),
            )
        )
        assert isinstance(source, Path)
        self._status(candidate_id, JobStatus.COMPRESSING, 0.0)
        try:
            with self._ffmpeg_gate:
                prepared = self.media_processor.prepare_video(
                    source, self.output_root / ".work" / f"{candidate_id}-prepared.mp4"
                )
                self._finalize(candidate_id, prepared, "videos", video=True)
        except MediaProcessingError as exc:
            quarantine = self.output_root / "quarantine" / source.name
            source.replace(quarantine)
            self._status(candidate_id, JobStatus.QUARANTINED, 1.0, str(exc), str(quarantine))
        finally:
            source.unlink(missing_ok=True)

    def _reusable_source(self, candidate_id: str) -> Path | None:
        """The already-downloaded file of a video that only failed at compression.

        A compression failure parks a complete source in ``quarantine``. When the
        object is retried there is nothing to fetch again, and hundreds of those
        files can add up to gigabytes, so the copy is reused once ffprobe
        confirms it is a readable video. An unreadable leftover is deleted: it
        would only produce a broken result.
        """
        quarantined = sorted((self.output_root / "quarantine").glob(f"{candidate_id}-source.*"))
        for path in quarantined:
            if not path.is_file() or path.stat().st_size <= 0:
                continue
            try:
                self.media_processor.probe_video(path)
            except Exception:  # noqa: BLE001 - anything unreadable is not evidence
                path.unlink(missing_ok=True)
                continue
            return path
        return None

    def _finalize(self, candidate_id: str, prepared: Path, directory: str, *, video: bool = False) -> None:
        content_hash = sha256_file(prepared)
        fingerprint = video_fingerprint(prepared, self.media_processor) if video else perceptual_hash_image(prepared)
        final = self.output_root / directory / f"{content_hash[:20]}{prepared.suffix.lower()}"
        if final.exists():
            prepared.unlink(missing_ok=True)
        else:
            prepared.replace(final)
        if video:
            create_video_thumbnail(
                final,
                self.output_root / ".thumbnails" / f"{candidate_id}.jpg",
                self.media_processor,
            )
        duplicate_path = self.store.finalize_content(
            candidate_id, content_hash, str(final), fingerprint, final.stat().st_size
        )
        if duplicate_path and Path(duplicate_path) != final:
            final.unlink(missing_ok=True)
        self.event_sink(UiEvent(candidate_id, self.store.get_job(candidate_id).status, 1.0))


def max_ffmpeg_workers() -> int:
    """Leave room for the app and the user's other work while encoding."""
    return max(1, (os.cpu_count() or 4) - 2)


# Phrases yt-dlp uses for content the account cannot reach, in English and in
# the wording its extractors use ("Access restricted", "signed-in users").
_AUTH_PHRASES = (
    "access restricted",
    "signed-in",
    "sign in",
    "sign-in",
    "logged in",
    "logged-in",
    "login",
    "log in",
    "registered users",
    "available to followers",
    "subscribers only",
    "private",
    "cookies",
    "members only",
    "premium members",
    "not a bot",
    "confirm your age",
    "age-restricted",
    "authentication",
    "unauthorized",
    "forbidden",
)

_DEAD_PHRASES = (
    "video unavailable",
    "this video is unavailable",
    "video not found",
    "not found",
    "has been removed",
    "no longer available",
    "deleted",
    "does not exist",
    "removed by the uploader",
    "creator is blocked",
)

# Transient extractor failures: worth another attempt rather than a verdict.
_RETRY_PHRASES = (
    "needs to be reloaded",
    "unable to extract",
    "temporary failure",
    "connection reset",
    "timed out",
)


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def clean_ytdlp_message(message: str) -> str:
    """Strip ANSI colour codes and the doubled ERROR prefix yt-dlp emits."""
    text = " ".join(_ANSI.sub("", message).split())
    while text.startswith("ERROR:"):
        text = text[len("ERROR:") :].strip()
    return text


def classify_video_error(message: str) -> JobStatus:
    """Which job status a yt-dlp failure deserves.

    "Access restricted" and "only available to signed-in users" used to fall
    through to "Не поддерживается", which told the user the material is
    unsupported when in fact the account simply is not signed in. Content that
    disappeared is separated from content that never existed as a video.
    """
    lowered = clean_ytdlp_message(message).lower()
    if any(phrase in lowered for phrase in _AUTH_PHRASES):
        return JobStatus.AUTH_REQUIRED
    if any(phrase in lowered for phrase in _DEAD_PHRASES):
        return JobStatus.DEAD
    if any(phrase in lowered for phrase in _RETRY_PHRASES):
        # The extractor failed, not the video: a retry may well succeed.
        return JobStatus.INVALID_MEDIA
    return JobStatus.UNSUPPORTED


def _suffix_for_url(url: str, content_type: str, kind: CandidateKind) -> str:
    suffix = PurePosixPath(urlsplit(url).path).suffix.lower()
    if 1 < len(suffix) <= 6:
        return suffix
    by_type = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "video/mp4": ".mp4",
        "video/webm": ".webm",
    }
    return by_type.get(content_type, ".gif" if kind is CandidateKind.ANIMATION else ".jpg")
