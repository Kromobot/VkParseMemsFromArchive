"""Atomic direct-file downloads with strict source-size limits."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from urllib.parse import urljoin

import requests

from .network import is_safe_public_url


class DownloadError(RuntimeError):
    pass


class DownloadTooLarge(DownloadError):
    pass


class DirectDownloader:
    def __init__(
        self,
        max_bytes: int,
        *,
        timeout: tuple[float, float] = (15.0, 60.0),
        session: requests.Session | None = None,
        safe_checker: Callable[[str], bool] = is_safe_public_url,
        max_redirects: int = 5,
    ) -> None:
        self.max_bytes = max_bytes
        self.timeout = timeout
        self.session = session or requests.Session()
        self.safe_checker = safe_checker
        self.max_redirects = max_redirects
        self.session.headers.setdefault("User-Agent", "VK-Meme-Collector/0.1 (+local archive tool)")

    def download(
        self,
        url: str,
        destination: str | Path,
        on_progress: Callable[[float], None] | None = None,
    ) -> Path:
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        partial = destination.with_suffix(destination.suffix + ".part")
        partial.unlink(missing_ok=True)
        try:
            current = url
            response = None
            for redirect_count in range(self.max_redirects + 1):
                if not self.safe_checker(current):
                    raise DownloadError(f"unsafe or non-public download URL: {current}")
                response = self.session.get(
                    current, stream=True, timeout=self.timeout, allow_redirects=False
                )
                if response.is_redirect or response.is_permanent_redirect:
                    location = response.headers.get("Location")
                    response.close()
                    if not location:
                        raise DownloadError("redirect without Location")
                    if redirect_count == self.max_redirects:
                        raise DownloadError("too many download redirects")
                    current = urljoin(current, location)
                    continue
                break
            if response is None:
                raise DownloadError("download did not return a response")
            with response:
                response.raise_for_status()
                declared = response.headers.get("Content-Length")
                if declared and int(declared) > self.max_bytes:
                    raise DownloadTooLarge(f"source exceeds {self.max_bytes} bytes")
                downloaded = 0
                with partial.open("wb") as output:
                    for chunk in response.iter_content(chunk_size=128 * 1024):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > self.max_bytes:
                            raise DownloadTooLarge(f"source exceeds {self.max_bytes} bytes")
                        output.write(chunk)
                        if on_progress:
                            total = int(declared) if declared else self.max_bytes
                            on_progress(min(0.999, downloaded / max(1, total)))
            partial.replace(destination)
            if on_progress:
                on_progress(1.0)
            return destination
        except Exception:
            partial.unlink(missing_ok=True)
            destination.unlink(missing_ok=True)
            raise
