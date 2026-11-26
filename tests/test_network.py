from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from vk_meme_collector.domain import JobStatus
from vk_meme_collector.network import NetworkProbe, is_safe_public_url


class ProbeHandler(BaseHTTPRequestHandler):
    def do_HEAD(self) -> None:  # noqa: N802 - stdlib handler contract
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/image.jpg")
            self.end_headers()
            return
        if self.path == "/image.jpg":
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", "1234")
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


def test_safe_url_blocks_private_and_non_http_destinations() -> None:
    private_resolver = lambda host: ["127.0.0.1"]
    public_resolver = lambda host: ["93.184.216.34"]

    assert not is_safe_public_url("file:///C:/secret.txt", resolver=public_resolver)
    assert not is_safe_public_url("http://internal.test/a", resolver=private_resolver)
    assert is_safe_public_url("https://example.test/a", resolver=public_resolver)


def test_probe_follows_redirect_and_classifies_media() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), ProbeHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = NetworkProbe(safe_checker=lambda url: True).probe(
            f"http://127.0.0.1:{server.server_port}/redirect"
        )
    finally:
        server.shutdown()
        thread.join()

    assert result.status is JobStatus.READY
    assert result.content_type == "image/jpeg"
    assert result.content_length == 1234
    assert result.final_url.endswith("/image.jpg")


def test_probe_maps_missing_resource_to_dead() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), ProbeHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = NetworkProbe(safe_checker=lambda url: True).probe(
            f"http://127.0.0.1:{server.server_port}/missing"
        )
    finally:
        server.shutdown()
        thread.join()

    assert result.status is JobStatus.DEAD

