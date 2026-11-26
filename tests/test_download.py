from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from vk_meme_collector.download import DirectDownloader, DownloadTooLarge


PAYLOAD = b"meme-bytes" * 100


class DownloadHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib handler contract
        self.send_response(200)
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.end_headers()
        self.wfile.write(PAYLOAD)

    def log_message(self, format: str, *args: object) -> None:
        return


def test_direct_download_is_atomic_and_reports_progress(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), DownloadHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    progress: list[float] = []
    destination = tmp_path / "meme.bin"
    try:
        result = DirectDownloader(max_bytes=10_000, safe_checker=lambda url: True).download(
            f"http://127.0.0.1:{server.server_port}/meme",
            destination,
            progress.append,
        )
    finally:
        server.shutdown()
        thread.join()

    assert result.read_bytes() == PAYLOAD
    assert not destination.with_suffix(".bin.part").exists()
    assert progress[-1] == 1.0


def test_direct_download_removes_partial_file_when_limit_is_exceeded(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), DownloadHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    destination = tmp_path / "meme.bin"
    try:
        try:
            DirectDownloader(max_bytes=100, safe_checker=lambda url: True).download(
                f"http://127.0.0.1:{server.server_port}/meme", destination
            )
        except DownloadTooLarge:
            pass
        else:
            raise AssertionError("oversized response was downloaded")
    finally:
        server.shutdown()
        thread.join()

    assert not destination.exists()
    assert not destination.with_suffix(".bin.part").exists()


def test_direct_download_rechecks_every_get_redirect(tmp_path: Path) -> None:
    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(302)
            self.send_header("Location", "/private-target")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    destination = tmp_path / "meme.bin"
    checker = lambda url: not url.endswith("/private-target")
    try:
        try:
            DirectDownloader(max_bytes=10_000, safe_checker=checker).download(
                f"http://127.0.0.1:{server.server_port}/redirect", destination
            )
        except Exception as exc:
            assert "unsafe" in str(exc).lower()
        else:
            raise AssertionError("GET redirect reached a blocked destination")
    finally:
        server.shutdown()
        thread.join()

