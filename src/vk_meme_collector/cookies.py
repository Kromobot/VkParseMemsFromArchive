"""Resolve browser cookies into a form yt-dlp accepts, without silent failures.

Why this module exists
----------------------
yt-dlp only knows a fixed list of Chromium browsers and none of them is
Yandex Browser. It *does* accept a filesystem path instead of a profile name, so
Yandex cookies can be served from a prepared profile copy.

Two hard facts were measured on this machine (see ``.artifacts`` evidence):

* Chromium-family browsers hold ``Network/Cookies`` open with **no sharing** for
  as long as they run, so the file cannot be copied while the browser is up -
  not even with ``FILE_SHARE_READ``.
* Modern Chromium writes cookie values with **App-Bound Encryption** (prefix
  ``v20``). yt-dlp can only decrypt ``v10``, and instead of skipping such a
  cookie it raises ``DownloadError`` *while loading the jar*, which aborts the
  whole extraction before a single byte is downloaded.

Therefore cookies are read **once per run**, validated up front, and a failure
is reported as a reason the user can act on - never by silently downloading
without them.
"""

from __future__ import annotations

import copy
import ctypes
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path

import yt_dlp
import yt_dlp.cookies as yt_cookies
import requests

try:  # Windows-only, kept optional so the module stays importable elsewhere
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None  # type: ignore[assignment]

DEFAULT_STAGING_ROOT = Path(
    os.environ.get("LOCALAPPDATA", str(Path.home()))
) / "VK-Meme-Collector" / "cookies"

# The exported cookie file lives with the collection, so a restarted app can
# reuse it without touching the browser again.
DEFAULT_WORK_ROOT = Path.cwd() / "output" / ".work"

_OPERATION_ABORTED = 740
_ERROR_SEMANTICS = {32, 33, 5, 740}
INVALID_HANDLE = ctypes.c_void_p(-1).value


class CookieSourceStatus(StrEnum):
    """Outcome of trying to make browser cookies available to yt-dlp."""

    READY = "ready"
    DISABLED = "disabled"
    NOT_FOUND = "not_found"
    BROWSER_RUNNING = "browser_running"
    EMPTY = "empty"
    UNREADABLE = "unreadable"


_NO_REASON = {
    CookieSourceStatus.READY,
    CookieSourceStatus.DISABLED,
}


@dataclass(frozen=True, slots=True)
class CookieSource:
    """A cookie source resolved exactly once, then reused for every video.

    The browser is read once and the jar is kept **in memory**: that object is
    what every ``YoutubeDL`` instance receives. yt-dlp re-reads
    ``cookiesfrombrowser`` for each instance - and this client builds one per
    video - so keeping only the browser spec meant thousands of extra database
    reads and a "Loading cookie N/M" progress bar thousands of times over.

    Going through a cookie file instead is not just slower, it is unsafe: the
    file is re-read per client while a failed session makes us rewrite it, and
    ``http.cookiejar`` takes no lock, so a reader regularly caught a half-written
    file ("invalid Netscape format cookies file", "invalid length N"). The file
    is still written on disk for the user to inspect, but nothing depends on it.
    """

    label: str
    status: CookieSourceStatus
    reason: str = ""
    browser_spec: tuple[str, str] | None = None
    profile_dir: str | None = None
    cookie_file: str | None = None
    cookie_count: int = 0
    session_valid: bool | None = None
    session_dropped: bool = False
    cookie_jar: object | None = field(default=None, repr=False, compare=False)
    _temp_root: str | None = field(default=None, repr=False, compare=False)

    def __hash__(self) -> int:
        # Identity of the source, not of the jar: the jar itself may be
        # unhashable, and it is excluded from equality as well.
        return hash((self.label, self.status, self.cookie_file))

    @property
    def applied(self) -> bool:
        return self.status is CookieSourceStatus.READY and (
            self.cookie_jar is not None
            or self.cookie_file is not None
            or self.browser_spec is not None
        )

    @property
    def options(self) -> dict[str, object]:
        """yt-dlp options: the in-memory jar first, then file and browser."""
        if self.cookie_jar is not None:
            return {"_cookie_jar": self.cookie_jar}
        if self.cookie_file:
            return {"cookiefile": self.cookie_file}
        if self.browser_spec:
            return {"cookiesfrombrowser": self.browser_spec}
        return {}

    def notice(self) -> str:
        """One user-facing sentence; empty when there is nothing to warn about."""
        if self.status is CookieSourceStatus.DISABLED:
            return ""
        if self.status is not CookieSourceStatus.READY:
            return f"Cookies не применены ({self.label}): {self.reason}. Видео качаются без них."
        base = f"Cookies: {self.label}, загружено {self.cookie_count}"
        if self.session_dropped:
            return f"{base}. Сессия ВК не принята и отброшена — доступны только открытые видео"
        if self.session_valid is False:
            return f"{base}. ВК не принимает эту сессию — доступны только открытые видео"
        return base

    def without_session(self) -> "CookieSource":
        """The same source with a dead VK session removed, still in memory.

        VK refuses everything while a dead ``remixsid`` is sent and serves video
        normally once it is gone, so the session has to go. The jar is filtered
        in place of writing a stripped cookie file: that file was read per client
        while being rewritten here, which is what produced the intermittent
        "invalid Netscape format cookies file" failures.
        """
        if self.cookie_jar is None:
            return self
        stripped = _without_cookie(self.cookie_jar, VK_SESSION_COOKIE)
        try:
            # The session can be stored more than once (different domains or
            # paths), so count what actually went away instead of assuming one.
            removed = max(0, len(self.cookie_jar) - len(stripped))  # type: ignore[arg-type]
        except TypeError:
            removed = 1
        return replace(
            self,
            cookie_jar=stripped,
            cookie_count=max(0, self.cookie_count - removed),
            cookie_file=None,
            session_valid=None,
            session_dropped=True,
        )

    def write_cookie_file(self, destination: Path) -> str | None:
        """Keep the jar on disk for inspection; the run never reads it back."""
        if self.cookie_jar is None:
            return None
        try:
            write_cookie_file(self.cookie_jar, destination)
        except (OSError, yt_dlp.utils.YoutubeDLError):
            return None
        return str(destination)

    def close(self) -> None:
        if self._temp_root:
            shutil.rmtree(self._temp_root, ignore_errors=True)
            object.__setattr__(self, "_temp_root", None)


@dataclass(frozen=True, slots=True)
class _Adapter:
    name: str
    label: str
    root: Path
    is_available: Callable[[], bool]
    executable: str = ""


def _default_browsers_root() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home())))


def _adapters(browsers_root: Path | None = None) -> tuple[_Adapter, ...]:
    """Chromium user-data directories worth trying, best first.

    ``browsers_root`` is a stand-in for ``%LOCALAPPDATA%`` and exists so tests do
    not touch the real profiles; the real location is always searched as well.
    """
    roots = [browsers_root] if browsers_root is not None else []
    if browsers_root is None or browsers_root == _default_browsers_root():
        roots.append(_default_browsers_root())

    adapters: list[_Adapter] = []
    seen: set[tuple[str, str]] = set()
    for root in roots:
        for name, label, relative, executable in (
            ("yandex", "Яндекс.Браузер", "Yandex/YandexBrowser/User Data", "browser.exe"),
            ("chrome", "Google Chrome", "Google/Chrome/User Data", "chrome.exe"),
            ("edge", "Microsoft Edge", "Microsoft/Edge/User Data", "msedge.exe"),
        ):
            user_data = root / relative
            key = (name, str(user_data))
            if key in seen or not user_data.is_dir():
                continue
            seen.add(key)
            adapters.append(_Adapter(name, label, user_data, _always_available, executable))
    return tuple(adapters)


def _always_available() -> bool:
    return True


def available_labels(browsers_root: Path | None = None) -> dict[str, str]:
    """Map browser id to a readable label, plus ``none``, for installed browsers."""
    labels = {"none": "Без cookies"}
    for adapter in _adapters(browsers_root):
        if adapter.is_available():
            labels[adapter.name] = adapter.label
    return labels


def normalize_choice(choice: str | None, browsers_root: Path | None = None) -> str | None:
    """Accept a browser id, a readable label, or ``None``/«Без cookies»."""
    if choice is None:
        return None
    stripped = choice.strip()
    if not stripped or stripped in {"Без cookies", "none"}:
        return None
    for adapter in _adapters(browsers_root):
        if stripped in {adapter.name, adapter.label}:
            return adapter.name
    return stripped.lower()


def load_cookie_count(browser_spec: tuple[str, str]) -> int:
    """Read the jar exactly the way yt-dlp will, raising its own errors."""
    jar = yt_cookies.load_cookies(None, (*browser_spec, None, None), yt_dlp.YoutubeDL({"quiet": True}))
    return len(jar)


def staging_target(browser_id: str = "yandex", staging_root: Path | None = None) -> tuple[Path, Path]:
    """Where to put a manual copy, and which file to copy first."""
    adapter = next(
        (item for item in _adapters(None) if item.name == browser_id),
        _Adapter(browser_id, browser_id, Path(), _always_available),
    )
    return (staging_root or DEFAULT_STAGING_ROOT) / browser_id, adapter.root / "Local State"


def prepare_staging(browser_id: str = "yandex", staging_root: Path | None = None) -> tuple[Path, str]:
    """Create the prepared-profile folder and explain, in Russian, what to copy.

    Chromium browsers hold ``Network/Cookies`` with no sharing while they run, so
    the copy may have to be made by hand. This makes that copy a two-step job
    with an obvious destination instead of guesswork.
    """
    root = staging_root or DEFAULT_STAGING_ROOT
    stage, local_state = staging_target(browser_id, root)
    (stage / "Network").mkdir(parents=True, exist_ok=True)
    source_dir = local_state.parent if str(local_state.parent) not in {"", "."} else "папка профиля браузера"
    steps = (
        "Закройте браузер и нажмите «Обновить куки» ещё раз — приложение скопирует файлы само.\n\n"
        "Если закрыть браузер нельзя, скопируйте два файла вручную:\n"
        f"1) {local_state}\n      →  {stage / 'Local State'}\n"
        f"2) {source_dir / 'Default' / 'Network' / 'Cookies'}\n      →  {stage / 'Network' / 'Cookies'}\n\n"
        "После копирования нажмите «Запустить»."
    )
    return stage, steps


# VK's session cookie. Measured: sending it while it is dead makes VK refuse
# *every* video with 866 bytes of stub, while sending no session at all returns
# the full player payload. Dropping it turns "Access restricted" everywhere back
# into working downloads.
VK_SESSION_COOKIE = "remixsid"


def write_cookie_file(jar: object, destination: Path) -> None:
    """Write a jar to a Netscape cookie file **atomically**.

    ``http.cookiejar`` takes no lock when reading, so a reader that arrives while
    the file is being truncated and rewritten parses a fragment and rejects the
    whole file. Measured on this machine: with two writers and four readers on
    one path, 76 of 183 reads in six seconds failed. Writing to a sibling file
    and renaming it makes readers see either the old file or the new one.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle, staging = tempfile.mkstemp(
        dir=str(destination.parent), prefix=f".{destination.name}.", suffix=".tmp"
    )
    os.close(handle)
    staging_path = Path(staging)
    try:
        jar.save(str(staging_path), ignore_discard=True, ignore_expires=True)  # type: ignore[attr-defined]
        os.replace(staging_path, destination)
    except BaseException:
        staging_path.unlink(missing_ok=True)
        raise


def _without_cookie(jar: object, name: str) -> object:
    """A copy of the jar without one cookie name, VK session included."""
    target = getattr(jar, "_cookies", None)
    if target is None:
        return jar
    kept = [
        cookie
        for domain_cookies in target.values()
        for path_cookies in domain_cookies.values()
        for cookie in path_cookies.values()
        if getattr(cookie, "name", None) != name
    ]
    try:
        clone = copy.copy(jar)
    except copy.Error:
        return jar
    clone.clear()
    seen: set[tuple[str, str, str]] = set()
    for cookie in kept:
        # Name and domain are not unique: the same cookie can exist on several
        # paths, and collapsing those silently dropped real cookies.
        key = (cookie.domain, cookie.path, cookie.name)
        if key in seen:
            continue
        seen.add(key)
        clone.set_cookie(cookie)
    return clone


def copy_cookie_file(source: Path, destination: Path, *, drop: tuple[str, ...]) -> int:
    """Write a copy of a cookie file without the named cookies.

    Kept for callers that hold a file rather than a jar; anything that also has
    the jar should filter it in memory instead (see ``CookieSource.without_session``).
    """
    kept = 0
    lines = ["# Netscape HTTP Cookie File", ""]
    for line in Path(source).read_text(encoding="utf8").splitlines():
        if not line:
            continue
        if line.startswith("#") and not line.startswith("#HttpOnly_"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7 and parts[5] in drop:
            continue
        lines.append(line)
        kept += 1
    _write_text_atomically("\n".join(lines) + "\n", destination)
    return kept


def _write_text_atomically(text: str, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle, staging = tempfile.mkstemp(
        dir=str(destination.parent), prefix=f".{destination.name}.", suffix=".tmp"
    )
    staging_path = Path(staging)
    try:
        with os.fdopen(handle, "w", encoding="utf8", newline="\n") as stream:
            stream.write(text)
        os.replace(staging_path, destination)
    except BaseException:
        staging_path.unlink(missing_ok=True)
        raise


def check_vk_session(cookie_file: str | Path, *, timeout: float = 25.0) -> bool | None:
    """Will VK serve a video to this session?

    Measured on this machine: VK answers ``al_video.php`` with a full payload
    when no session cookie is sent, but with a tiny stub when a dead session is
    present. Content then looks like "Access restricted" on every video instead
    of like a stale login.

    Deliberately asks for an actual video: checking "am I logged in" was
    unreliable, because VK keeps serving a personalised shell to a session it
    will not use for video. Returns None when the probe is inconclusive.
    """
    try:
        cookies = _read_cookie_file(Path(cookie_file))
    except OSError:
        return None
    if not cookies:
        return None

    def ask(cookie_names: dict[str, str]) -> str:
        session = requests.Session()
        session.trust_env = False
        session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "ru-RU,ru;q=0.9",
                "Referer": "https://vk.com/",
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        for name, value in cookie_names.items():
            session.cookies.set(name, value, domain=".vk.com")
        return session.post(
            "https://vk.com/al_video.php",
            data={"act": "show", "video": "-226930919_456244028", "al": 1},
            timeout=timeout,
        ).text

    try:
        with_session = ask(cookies)
        without_session = ask(
            {name: value for name, value in cookies.items() if name != VK_SESSION_COOKIE}
        )
    except requests.RequestException:
        return None
    # The probe clip must be reachable at all, otherwise nothing can be told.
    if "mvData" not in without_session and "url480" not in without_session:
        return None
    return "mvData" in with_session or "url480" in with_session


def _read_cookie_file(path: Path) -> dict[str, str]:
    jar: dict[str, str] = {}
    for line in path.read_text(encoding="utf8").splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7 and "vk." in parts[0]:
            jar[parts[5]] = parts[6]
    return jar


def resolve_cookie_source(
    choice: str | None,
    *,
    browsers_root: Path | None = None,
    staging_root: Path | None = None,
    work_root: Path | None = None,
    validator: Callable[[tuple[str, str]], tuple[object, int]] | None = None,
    reader: Callable[[tuple[str, str], Path], tuple[object, int]] | None = None,
    session_checker: Callable[[str], bool | None] | None = None,
) -> CookieSource:
    """Turn a UI choice into a validated cookie source, or a reason why not.

    The browser is contacted **once**: the jar is exported to a cookie file and
    every later consumer reads that file. Never raises for an unusable source:
    the caller gets a status plus a reason, so the run continues without cookies
    but says so out loud.
    """
    browser_id = normalize_choice(choice, browsers_root)
    if browser_id is None:
        return CookieSource(label="Без cookies", status=CookieSourceStatus.DISABLED)

    adapter = next((item for item in _adapters(browsers_root) if item.name == browser_id), None)
    if adapter is None:
        return CookieSource(
            label=str(choice),
            status=CookieSourceStatus.NOT_FOUND,
            reason="такой браузер не установлен на этом компьютере",
        )

    stage = (staging_root or DEFAULT_STAGING_ROOT) / adapter.name
    export = _export_path(adapter, work_root)
    local_state = adapter.root / "Local State"
    if _staged_profile_ready(stage):
        return _validated(
            adapter=adapter,
            spec=("chrome", str(stage)),
            export=export,
            validator=validator,
            reader=reader,
            session_checker=session_checker,
        )
    if not local_state.is_file():
        return CookieSource(
            label=adapter.label,
            status=CookieSourceStatus.NOT_FOUND,
            reason="не найдена папка профиля браузера",
        )

    prepared: CookieSource | None = None
    try:
        _clear_our_staging(stage)
        prepared = _prepare_profile(adapter=adapter, stage=stage)
        if prepared.status is not CookieSourceStatus.READY:
            return prepared
        assert prepared.browser_spec is not None
        return _validated(
            adapter=adapter,
            spec=prepared.browser_spec,
            export=export,
            validator=validator,
            reader=reader,
            session_checker=session_checker,
            temp_root=prepared._temp_root,
        )
    except OSError:
        if prepared is not None:
            prepared.close()
        return CookieSource(
            label=adapter.label,
            status=CookieSourceStatus.BROWSER_RUNNING,
            reason=_running_reason(adapter),
        )


def _export_path(adapter: _Adapter, work_root: Path | None) -> Path:
    root = work_root or DEFAULT_WORK_ROOT
    root.mkdir(parents=True, exist_ok=True)
    return root / f"cookies-{adapter.name}.txt"


def export_cookie_file(spec: tuple[str, str], destination: Path) -> tuple[object, int]:
    """Read the browser jar once, keep it in memory, mirror it to disk.

    Returns the jar itself along with the cookie count, so every later consumer
    can reuse the object instead of re-reading a file. Raises whatever yt-dlp
    raises, so the caller can tell "browser busy" from "values unreadable".
    """
    jar = yt_cookies.load_cookies(None, (*spec, None, None), yt_dlp.YoutubeDL({"quiet": True}))
    count = len(jar)
    write_cookie_file(jar, destination)
    return jar, count


def _running_reason(adapter: _Adapter) -> str:
    """Blame the browser process, and say how to find it if no window is open."""
    if _browser_process_running(adapter):
        # A closed window is not a closed browser: Chromium keeps background
        # processes in the tray, and they hold the lock just as firmly.
        return (
            "браузер запущен и удерживает файл cookies; закрыть окно недостаточно — "
            "выйдите из браузера полностью (значок в трее, затем «Выход»)"
        )
    return "браузер запущен и удерживает файл cookies; закройте его и запустите снова"


def _browser_process_running(adapter: _Adapter) -> bool:
    """Best-effort check whether any process of this browser is still alive."""
    if os.name != "nt" or not adapter.executable:
        return False
    try:
        completed = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {adapter.executable}", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return adapter.executable.lower() in completed.stdout.lower()


def _validated(
    *,
    adapter: _Adapter,
    spec: tuple[str, str],
    export: Path,
    validator: Callable[[tuple[str, str]], tuple[object, int]] | None,
    reader: Callable[[tuple[str, str], Path], tuple[object, int]] | None = None,
    session_checker: Callable[[str], bool | None] | None = None,
    temp_root: str | None = None,
) -> CookieSource:
    """Read the jar once, keep it in memory, and never read the browser again."""
    check = reader or export_cookie_file
    jar: object | None = None
    try:
        loaded = check(spec, export)
    except yt_dlp.utils.DownloadError as exc:
        return CookieSource(
            label=adapter.label,
            status=CookieSourceStatus.UNREADABLE,
            reason=(
                "значения cookies зашифрованы App-Bound Encryption (v20), "
                f"которую yt-dlp не умеет читать: {_first_line(exc)}"
            ),
            _temp_root=temp_root,
        )
    except (PermissionError, OSError) as exc:
        return CookieSource(
            label=adapter.label,
            status=CookieSourceStatus.BROWSER_RUNNING,
            reason=f"cookies заняты запущенным браузером: {_first_line(exc)}",
            _temp_root=temp_root,
        )
    except yt_dlp.utils.YoutubeDLError as exc:
        return CookieSource(
            label=adapter.label,
            status=CookieSourceStatus.UNREADABLE,
            reason=f"не удалось прочитать cookies: {_first_line(exc)}",
            _temp_root=temp_root,
        )
    if isinstance(loaded, tuple):
        jar, count = loaded
    else:  # a plain reader (tests) reports the count only
        count = loaded
    if count <= 0:
        export.unlink(missing_ok=True)
        return CookieSource(
            label=adapter.label,
            status=CookieSourceStatus.EMPTY,
            reason="в браузере нет сохранённых cookies (войдите в ВК в этом браузере)",
            _temp_root=temp_root,
        )
    check_session = session_checker or check_vk_session
    session_valid: bool | None = None
    try:
        session_valid = check_session(str(export))
    except Exception:  # noqa: BLE001 - a session probe must never fail the run
        session_valid = None
    return CookieSource(
        label=adapter.label,
        status=CookieSourceStatus.READY,
        browser_spec=spec,
        profile_dir=spec[1],
        cookie_file=str(export),
        cookie_count=count,
        session_valid=session_valid,
        cookie_jar=jar,
        _temp_root=temp_root,
    )


def _prepare_profile(adapter: _Adapter, stage: Path) -> CookieSource:
    """Copy Local State plus the freshest cookie database into a staging profile."""
    local_state = adapter.root / "Local State"
    cookies_db = _newest(adapter.root, "Cookies")
    if cookies_db is None:
        return CookieSource(
            label=adapter.label,
            status=CookieSourceStatus.NOT_FOUND,
            reason="в профиле браузера нет базы cookies",
        )
    if not _has_encrypted_key(local_state):
        return CookieSource(
            label=adapter.label,
            status=CookieSourceStatus.UNREADABLE,
            reason="в Local State нет ключа шифрования cookies",
        )

    root = Path(tempfile.mkdtemp(prefix=f"vk-cookies-{adapter.name}-"))
    payload = root / "profile"
    network = payload / "Network"
    network.mkdir(parents=True, exist_ok=True)
    _copy_shared(local_state, payload / "Local State")
    _copy_shared(cookies_db, network / "Cookies")
    for suffix in ("-wal", "-shm"):
        extra = cookies_db.with_name(cookies_db.name + suffix)
        if extra.is_file():
            with suppress(OSError):
                _copy_shared(extra, network / extra.name)
    return CookieSource(
        label=adapter.label,
        status=CookieSourceStatus.READY,
        browser_spec=("chrome", str(payload)),
        profile_dir=str(payload),
        _temp_root=str(root),
    )


def _staged_profile_ready(stage: Path) -> bool:
    """True when the user (or a previous run) already staged a usable profile.

    Deliberately does not descend into subdirectories: a stray file somewhere
    below the staging folder must not be mistaken for a ready profile.
    """
    return _has_encrypted_key(stage / "Local State") and (stage / "Network" / "Cookies").is_file()


def _clear_our_staging(stage: Path) -> None:
    """Refresh only what a failed copy of ours left behind, never user files."""
    for name in ("Local State", "Cookies", "Cookies-wal", "Cookies-shm"):
        for path in stage.rglob(name):
            if not path.is_file():
                continue
            if path.parent == stage or (path.parent.name == "Network" and path.parent.parent == stage):
                path.unlink(missing_ok=True)


def _newest(root: Path, filename: str) -> Path | None:
    if not root.is_dir():
        return None
    found = [path for path in root.rglob(filename) if path.is_file()]
    return max(found, key=lambda path: path.stat().st_mtime, default=None)


def _has_encrypted_key(local_state: Path) -> bool:
    try:
        import json

        return bool(json.loads(local_state.read_text(encoding="utf8")).get("os_crypt", {}).get("encrypted_key"))
    except (OSError, ValueError):
        return False


def _copy_shared(source: Path, destination: Path) -> None:
    """Copy a file another process holds open, sharing read and write.

    Chromium takes ``Network/Cookies`` with no sharing at all, so this still
    fails while the browser runs - by design, and reported as such.
    """
    if os.name != "nt":
        shutil.copy2(source, destination)
        return

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # argtypes matter: without them the returned HANDLE is truncated to 32 bits.
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.CreateFileW(
        str(source),
        0x80000000,  # GENERIC_READ
        0x00000001 | 0x00000002 | 0x00000004,  # share read/write/delete
        None,
        3,  # OPEN_EXISTING
        0x02000000,  # FILE_FLAG_SEQUENTIAL_SCAN
        None,
    )
    if not handle or handle == INVALID_HANDLE:
        error = ctypes.get_last_error()
        raise OSError(
            _OPERATION_ABORTED if error in _ERROR_SEMANTICS else error,
            os.strerror(error),
            str(source),
        )
    # A Windows HANDLE is not a C runtime file descriptor: translate it, and let
    # closing the descriptor close the handle.
    descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    with open(descriptor, "rb", closefd=True) as reader, destination.open("wb") as writer:
        shutil.copyfileobj(reader, writer, 1024 * 1024)
    shutil.copystat(source, destination)


def _first_line(exc: BaseException) -> str:
    text = str(exc).replace("\x1b[0;31m", "").replace("\x1b[0m", "").strip()
    line = next((item.strip() for item in text.splitlines() if item.strip()), text)
    return line.removeprefix("ERROR:").strip()[:200]
