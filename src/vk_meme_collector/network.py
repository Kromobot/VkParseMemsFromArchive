"""Safe, non-executing URL availability checks."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import requests

from .domain import JobStatus


@dataclass(frozen=True, slots=True)
class ProbeResult:
    status: JobStatus
    final_url: str
    content_type: str = ""
    content_length: int | None = None
    error: str | None = None


def _resolve_host(host: str) -> Iterable[str]:
    return {item[4][0] for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}


def is_safe_public_url(
    url: str,
    *,
    resolver: Callable[[str], Iterable[str]] = _resolve_host,
) -> bool:
    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        return False
    try:
        addresses = list(resolver(parts.hostname))
    except (OSError, ValueError):
        return False
    if not addresses:
        return False
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


class NetworkProbe:
    def __init__(
        self,
        *,
        safe_checker: Callable[[str], bool] = is_safe_public_url,
        timeout: float = 15.0,
        max_redirects: int = 5,
        session: requests.Session | None = None,
    ) -> None:
        self.safe_checker = safe_checker
        self.timeout = timeout
        self.max_redirects = max_redirects
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", "VK-Meme-Collector/0.1 (+local archive tool)")

    def probe(self, url: str) -> ProbeResult:
        current = url
        try:
            for redirect_count in range(self.max_redirects + 1):
                if not self.safe_checker(current):
                    return ProbeResult(JobStatus.UNSUPPORTED, current, error="unsafe or non-public URL")
                response = self.session.head(current, allow_redirects=False, timeout=self.timeout)
                if response.status_code in {405, 501}:
                    response.close()
                    response = self.session.get(
                        current,
                        allow_redirects=False,
                        timeout=self.timeout,
                        stream=True,
                        headers={"Range": "bytes=0-0"},
                    )
                if response.is_redirect or response.is_permanent_redirect:
                    location = response.headers.get("Location")
                    response.close()
                    if not location:
                        return ProbeResult(JobStatus.DEAD, current, error="redirect without Location")
                    if redirect_count == self.max_redirects:
                        return ProbeResult(JobStatus.UNSUPPORTED, current, error="too many redirects")
                    current = urljoin(current, location)
                    continue
                result = _result_from_response(response, current)
                response.close()
                return result
        except requests.Timeout as exc:
            return ProbeResult(JobStatus.DEAD, current, error=f"timeout: {exc}")
        except requests.RequestException as exc:
            return ProbeResult(JobStatus.DEAD, current, error=str(exc))
        return ProbeResult(JobStatus.UNSUPPORTED, current, error="redirect loop")


def _result_from_response(response: requests.Response, url: str) -> ProbeResult:
    code = response.status_code
    length_value = response.headers.get("Content-Length")
    try:
        length = int(length_value) if length_value else None
    except ValueError:
        length = None
    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
    if 200 <= code < 400:
        status = JobStatus.READY
    elif code in {401, 403}:
        status = JobStatus.AUTH_REQUIRED
    elif code in {404, 410}:
        status = JobStatus.DEAD
    elif code == 429:
        status = JobStatus.RATE_LIMITED
    elif code == 451:
        status = JobStatus.GEO_BLOCKED
    else:
        status = JobStatus.UNSUPPORTED
    error = None if status is JobStatus.READY else f"HTTP {code}"
    return ProbeResult(status, url, content_type, length, error)

