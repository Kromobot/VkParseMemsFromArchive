from __future__ import annotations

import subprocess
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import Thread

import pytest
from PIL import Image
import yt_dlp

from vk_meme_collector.domain import CandidateKind, JobStatus, MediaCandidate
from vk_meme_collector.download import DirectDownloader, DownloadTooLarge
from vk_meme_collector.media import MediaProcessor
from vk_meme_collector.network import NetworkProbe
from vk_meme_collector.pipeline import (
    DownloadPipeline,
    RemoteVideoInfo,
    SharedCookieJar,
    YtDlpClient,
)
from vk_meme_collector.storage import CollectorStore


def jpeg_bytes() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (120, 80), "purple").save(buffer, "JPEG")
    return buffer.getvalue()


IMAGE_BYTES = jpeg_bytes()


@pytest.fixture(scope="session")
def tiny_video(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """A real, probeable MP4: ffmpeg and ffprobe must run for real, not on a stub."""
    path = tmp_path_factory.mktemp("video") / "tiny.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=15",
            "-t",
            "1.5",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path.read_bytes()


class PipelineHandler(BaseHTTPRequestHandler):
    def do_HEAD(self) -> None:  # noqa: N802
        if self.path.startswith("/image"):
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(IMAGE_BYTES)))
        elif self.path == "/article":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
        else:
            self.send_response(404)
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/image"):
            self.send_response(200)
            self.send_header("Content-Length", str(len(IMAGE_BYTES)))
            self.end_headers()
            self.wfile.write(IMAGE_BYTES)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


@dataclass
class LongVideoClient:
    def inspect(self, url: str) -> RemoteVideoInfo:
        return RemoteVideoInfo(duration=91.0, title="long", thumbnail_url=None, extension="mp4")

    def download(self, url: str, destination: Path, on_progress=None) -> Path:
        raise AssertionError("too-long video must not be downloaded")


def build_pipeline(tmp_path: Path, server_port: int) -> tuple[CollectorStore, DownloadPipeline]:
    store = CollectorStore(tmp_path / "state.sqlite3")
    probe = NetworkProbe(safe_checker=lambda url: True)
    pipeline = DownloadPipeline(
        store,
        tmp_path / "output",
        probe=probe,
        direct_downloader=DirectDownloader(
            max_bytes=50_000_000,
            safe_checker=lambda url: True,
        ),
        media_processor=MediaProcessor(max_bytes=3_000_000),
    )
    return store, pipeline


def test_a_quarantined_source_is_recompressed_without_downloading_it_again(
    tmp_path: Path,
) -> None:
    """A compression failure leaves a complete file: fetching it again wastes it.

    Hundreds of parked sources can add up to gigabytes, so a retry must reuse
    the local copy once ffprobe confirms it is readable video.
    """
    store = CollectorStore(tmp_path / "state.sqlite3")
    store.replace_archive(
        [], [MediaCandidate("clip", "https://vk.com/clip-1_2", CandidateKind.VIDEO, ())]
    )
    quarantine = tmp_path / "output" / "quarantine"
    quarantine.mkdir(parents=True, exist_ok=True)
    source = quarantine / "clip-source.mp4"
    _real_video(source)

    downloaded: list[str] = []

    class TrackingClient:
        def inspect(self, url: str) -> RemoteVideoInfo:
            return RemoteVideoInfo(duration=2.0, title="clip", thumbnail_url=None, extension="mp4")

        def download(self, url: str, destination: Path, on_progress=None) -> Path:
            downloaded.append(url)
            raise AssertionError("the parked source must be reused, not downloaded again")

    pipeline = DownloadPipeline(store, tmp_path / "output", video_client=TrackingClient())

    pipeline.process_candidate("clip")

    job = store.get_job("clip")
    assert job.status is JobStatus.READY, job.error
    assert downloaded == []
    assert job.local_path is not None and Path(job.local_path).is_file()
    assert not source.exists(), "the reused source is consumed, not left behind"


def test_an_unreadable_quarantined_source_is_not_reused(tmp_path: Path) -> None:
    """A truncated leftover must not become a broken download: fetch it again."""
    store = CollectorStore(tmp_path / "state.sqlite3")
    store.replace_archive(
        [], [MediaCandidate("clip", "https://vk.com/clip-1_2", CandidateKind.VIDEO, ())]
    )
    quarantine = tmp_path / "output" / "quarantine"
    quarantine.mkdir(parents=True, exist_ok=True)
    broken = quarantine / "clip-source.mp4"
    broken.write_bytes(b"not a video at all")

    downloaded: list[str] = []

    class TrackingClient:
        def inspect(self, url: str) -> RemoteVideoInfo:
            return RemoteVideoInfo(duration=2.0, title="clip", thumbnail_url=None, extension="mp4")

        def download(self, url: str, destination: Path, on_progress=None) -> Path:
            downloaded.append(url)
            target = Path(destination).with_suffix(".mp4")
            target.parent.mkdir(parents=True, exist_ok=True)
            _real_video(target)
            return target

    pipeline = DownloadPipeline(store, tmp_path / "output", video_client=TrackingClient())

    pipeline.process_candidate("clip")

    assert downloaded == ["https://vk.com/clip-1_2"]
    assert store.get_job("clip").status is JobStatus.READY
    assert not broken.exists(), "the unreadable leftover must be cleaned up"


def _real_video(destination: Path) -> Path:
    """A short real video, so ffprobe and the encoder both accept it."""
    completed = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=1",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(destination),
        ],
        capture_output=True,
    )
    if completed.returncode != 0:
        pytest.skip(f"ffmpeg недоступен: {completed.stderr[:200]!r}")
    return destination


def test_pipeline_validates_plain_link_without_downloading(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), PipelineHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        store, pipeline = build_pipeline(tmp_path, server.server_port)
        url = f"http://127.0.0.1:{server.server_port}/article"
        store.replace_archive([], [MediaCandidate("link", url, CandidateKind.LINK, ())])

        pipeline.process_candidate("link")
    finally:
        server.shutdown()
        thread.join()

    job = store.get_job("link")
    assert job.status is JobStatus.READY
    assert job.local_path is None


def test_pipeline_stores_one_file_for_equal_images_from_different_urls(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), PipelineHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        store, pipeline = build_pipeline(tmp_path, server.server_port)
        first_url = f"http://127.0.0.1:{server.server_port}/image-a.jpg"
        second_url = f"http://127.0.0.1:{server.server_port}/image-b.jpg"
        store.replace_archive(
            [],
            [
                MediaCandidate("first", first_url, CandidateKind.IMAGE, ()),
                MediaCandidate("second", second_url, CandidateKind.IMAGE, ()),
            ],
        )

        pipeline.process_candidate("first")
        pipeline.process_candidate("second")
    finally:
        server.shutdown()
        thread.join()

    first = store.get_job("first")
    second = store.get_job("second")
    assert first.status is JobStatus.READY
    assert second.status is JobStatus.DUPLICATE
    assert first.local_path == second.local_path
    assert len(list((tmp_path / "output" / "images").iterdir())) == 1


def test_pipeline_skips_video_over_ninety_seconds_before_download(tmp_path: Path) -> None:
    store = CollectorStore(tmp_path / "state.sqlite3")
    url = "https://video.example.test/watch/1"
    store.replace_archive([], [MediaCandidate("video", url, CandidateKind.VIDEO, ())])
    pipeline = DownloadPipeline(
        store,
        tmp_path / "output",
        video_client=LongVideoClient(),
    )

    pipeline.process_candidate("video")

    assert store.get_job("video").status is JobStatus.TOO_LONG


def test_ytdlp_rejects_and_removes_oversized_result(tmp_path: Path) -> None:
    downloaded = tmp_path / "video.mp4"
    downloaded.write_bytes(b"x" * 11)
    client = YtDlpClient(max_source_bytes=10)

    try:
        client._checked_output(downloaded)
    except DownloadTooLarge:
        pass
    else:
        raise AssertionError("oversized yt-dlp output was accepted")

    assert not downloaded.exists()


class CookieFailingClient:
    """Fails the way yt-dlp does when it cannot read the browser cookie jar.

    Known to the pipeline through ``accepts_cookies``/``use_cookies``, which is
    the same contract the real client exposes.
    """

    accepts_cookies = True
    cookies_enabled = True

    def __init__(self, *, fail_times: int = 1000, payload: bytes = b"video") -> None:
        self.fail_times = fail_times
        self.payload = payload
        self.attempts: list[bool] = []

    def _maybe_fail(self) -> None:
        self.attempts.append(self.cookies_enabled)
        if self.cookies_enabled and self.attempts.count(True) <= self.fail_times:
            raise yt_dlp.utils.DownloadError(
                "ERROR: Failed to decrypt with DPAPI. See https://github.com/yt-dlp/yt-dlp/issues/10927"
            )

    def accept_cookies(self, enabled: bool) -> None:
        self.cookies_enabled = enabled

    def inspect(self, url: str) -> RemoteVideoInfo:
        self._maybe_fail()
        return RemoteVideoInfo(duration=12.0, title="clip", thumbnail_url=None, extension="mp4")

    def download(self, url: str, destination: Path, on_progress=None) -> Path:
        self._maybe_fail()
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.payload)
        return destination


def test_video_download_survives_unreadable_cookies(
    tmp_path: Path, monkeypatch, tiny_video: bytes
) -> None:
    """A broken cookie jar must not cost us the video - and must not be silent."""
    store = CollectorStore(tmp_path / "state.sqlite3")
    url = "https://vk.com/clip-1_2"
    store.replace_archive([], [MediaCandidate("clip", url, CandidateKind.VIDEO, ())])
    client = CookieFailingClient(payload=tiny_video)
    monkeypatch.setattr("vk_meme_collector.pipeline.video_fingerprint", lambda path, processor: "fp")
    pipeline = DownloadPipeline(
        store,
        tmp_path / "output",
        video_client=client,
        cookie_source={"cookiesfrombrowser": ("chrome", "C:/staged/yandex")},
    )

    pipeline.process_candidate("clip")

    job = store.get_job("clip")
    assert job.status is JobStatus.READY
    assert job.local_path is not None
    assert client.attempts == [True, False, False]  # cookies, then inspect and download without
    assert list((tmp_path / "output" / "videos").iterdir())
    notice = pipeline.cookie_statement()
    assert "Cookies не применены" in notice and "без них" in notice


def test_video_without_cookie_problem_reports_nothing(tmp_path: Path, tiny_video: bytes) -> None:
    store = CollectorStore(tmp_path / "state.sqlite3")
    store.replace_archive(
        [], [MediaCandidate("clip", "https://vk.com/clip-1_2", CandidateKind.VIDEO, ())]
    )
    client = CookieFailingClient(fail_times=0, payload=tiny_video)
    pipeline = DownloadPipeline(store, tmp_path / "output", video_client=client)

    pipeline.process_candidate("clip")

    assert store.get_job("clip").status is JobStatus.READY
    assert pipeline.cookie_statement() == ""


def test_login_required_video_is_reported_as_needing_login(tmp_path: Path) -> None:
    """Without cookies a private video is an auth problem, not 'unsupported'."""

    class PrivateClient(CookieFailingClient):
        def inspect(self, url: str) -> RemoteVideoInfo:
            raise yt_dlp.utils.DownloadError(
                "ERROR: [vk] Sign in to confirm you are not a bot. Use --cookies"
            )

    store = CollectorStore(tmp_path / "state.sqlite3")
    store.replace_archive(
        [], [MediaCandidate("clip", "https://vk.com/clip-1_2", CandidateKind.VIDEO, ())]
    )
    pipeline = DownloadPipeline(store, tmp_path / "output", video_client=PrivateClient())

    pipeline.process_candidate("clip")

    job = store.get_job("clip")
    assert job.status is JobStatus.AUTH_REQUIRED
    assert "Sign in" in (job.error or "")


def test_duration_limit_is_read_from_the_pipeline_setting(tmp_path: Path) -> None:
    store = CollectorStore(tmp_path / "state.sqlite3")
    store.replace_archive(
        [], [MediaCandidate("clip", "https://vk.com/clip-1_2", CandidateKind.VIDEO, ())]
    )
    pipeline = DownloadPipeline(
        store, tmp_path / "output", video_client=LongVideoClient(), max_video_duration=120.0
    )

    pipeline.process_candidate("clip")

    assert store.get_job("clip").status is not JobStatus.TOO_LONG


def test_ffmpeg_gate_scales_with_workers(tmp_path: Path) -> None:
    """One encoder at a time was the real bottleneck; the gate must not stay 1."""

    def gate(workers: int) -> int:
        pipeline = DownloadPipeline(
            CollectorStore(tmp_path / f"state-{workers}.sqlite3"),
            tmp_path / f"output-{workers}",
            video_client=LongVideoClient(),
            max_workers=workers,
        )
        return pipeline._ffmpeg_gate._value  # noqa: SLF001 - the point of the test

    assert gate(1) == 1
    assert gate(4) == 4
    assert gate(10) > 1
    assert gate(10) <= 10


def test_ffmpeg_gate_never_exceeds_the_machine(tmp_path: Path) -> None:
    from vk_meme_collector.pipeline import max_ffmpeg_workers

    ceiling = max_ffmpeg_workers()
    assert ceiling >= 1

    pipeline = DownloadPipeline(
        CollectorStore(tmp_path / "state.sqlite3"),
        tmp_path / "output",
        video_client=LongVideoClient(),
        max_workers=512,
    )

    assert pipeline._ffmpeg_gate._value <= ceiling  # noqa: SLF001


def _cookie_file(tmp_path: Path) -> Path:
    path = tmp_path / "cookies.txt"
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        ".vk.com\tTRUE\t/\tTRUE\t1900000000\tremixsid\tsession\n"
        ".vk.com\tTRUE\t/\tTRUE\t1900000000\tremixlang\t3\n",
        encoding="utf8",
    )
    return path


def test_the_cookie_file_is_read_once_for_many_clients(tmp_path: Path) -> None:
    """One yt-dlp instance is built per video, so the jar must be shared.

    Reading the export per video was both slow and fragile: the file is
    rewritten on every cookie refresh, and a cookie value containing a newline
    makes yt-dlp drop or reject records.
    """
    cache = SharedCookieJar()
    client = YtDlpClient(
        cookie_source={"cookiefile": str(_cookie_file(tmp_path))},
        jar_cache=cache,
    )

    jars = []
    for _ in range(6):
        with client._client() as instance:  # noqa: SLF001
            jars.append(instance.cookiejar)

    assert cache.loads == 1, "the cookie file must be parsed once, not per video"
    assert len({id(jar) for jar in jars}) == 1
    assert {cookie.name for cookie in jars[0]} == {"remixsid", "remixlang"}


def test_a_refreshed_cookie_file_is_used_by_a_new_cache(tmp_path: Path) -> None:
    """The user can press "Обновить куки" mid-session; the new file must win."""
    path = _cookie_file(tmp_path)
    first = SharedCookieJar()
    client = YtDlpClient(cookie_source={"cookiefile": str(path)}, jar_cache=first)
    with client._client() as instance:  # noqa: SLF001
        assert len(list(instance.cookiejar)) == 2

    path.write_text(
        "# Netscape HTTP Cookie File\n"
        ".vk.com\tTRUE\t/\tTRUE\t1900000000\tremixlang\t3\n",
        encoding="utf8",
    )
    refreshed = SharedCookieJar()
    client_after = YtDlpClient(cookie_source={"cookiefile": str(path)}, jar_cache=refreshed)
    with client_after._client() as instance:  # noqa: SLF001
        assert {cookie.name for cookie in instance.cookiejar} == {"remixlang"}


def test_dropping_cookies_stops_using_the_shared_jar(tmp_path: Path) -> None:
    cache = SharedCookieJar()
    client = YtDlpClient(
        cookie_source={"cookiefile": str(_cookie_file(tmp_path))},
        jar_cache=cache,
    )

    client.accept_cookies(False)

    options = client._options()  # noqa: SLF001
    assert "cookiefile" not in options
    assert "_shared_cookie_jar" not in options
