"""Cookie sources must degrade loudly: never a silent run without cookies."""

from __future__ import annotations

import base64
import json
from http.cookiejar import Cookie, MozillaCookieJar
from pathlib import Path

import pytest
import yt_dlp

from vk_meme_collector.cookies import (
    CookieSourceStatus,
    available_labels,
    normalize_choice,
    resolve_cookie_source,
)

EMPTY_JAR = 0
TWO_COOKIES = 2


def _cookie(domain: str, name: str, value: str) -> Cookie:
    """One cookie as yt-dlp's jar would hold it."""
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=domain.startswith("."),
        domain_initial_dot=domain.startswith("."),
        path="/",
        path_specified=True,
        secure=True,
        expires=1900000000,
        discard=False,
        comment=None,
        comment_url=None,
        rest={},
    )


def build_profile(root: Path, *, cookie_bytes: bytes = b"x" * 64) -> Path:
    """Minimal on-disk Chromium user-data directory."""
    network = root / "Default" / "Network"
    network.mkdir(parents=True, exist_ok=True)
    (network / "Cookies").write_bytes(b"SQLite format 3\x00" + cookie_bytes)
    encrypted = base64.b64encode(b"DPAPI" + b"k" * 32).decode()
    (root / "Local State").write_text(
        json.dumps({"os_crypt": {"encrypted_key": encrypted}}), encoding="utf8"
    )
    return root


def browsers_root(tmp_path: Path) -> Path:
    """Stand-in for %LOCALAPPDATA% holding one Yandex profile."""
    build_profile(tmp_path / "Yandex" / "YandexBrowser" / "User Data")
    return tmp_path


def test_disabled_choice_is_explicit_and_silent() -> None:
    source = resolve_cookie_source(None)

    assert source.status is CookieSourceStatus.DISABLED
    assert source.browser_spec is None
    assert source.notice() == ""


def test_missing_browser_reports_reason_instead_of_silence(tmp_path: Path) -> None:
    source = resolve_cookie_source(
        "edge", browsers_root=browsers_root(tmp_path), staging_root=tmp_path / "staging"
    )

    assert source.status is CookieSourceStatus.NOT_FOUND
    assert source.browser_spec is None
    assert "не установлен" in source.reason
    assert "Видео качаются без них" in source.notice()


def test_ready_source_hands_ytdlp_an_exported_file_not_the_browser(tmp_path: Path) -> None:
    """The browser must be read once; every later read must use the file."""
    root = browsers_root(tmp_path)
    calls: list[tuple[str, str]] = []

    def reader(spec: tuple[str, str], destination: Path) -> int:
        calls.append(spec)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text("# Netscape HTTP Cookie File\n", encoding="utf8")
        return TWO_COOKIES

    source = resolve_cookie_source(
        "yandex",
        browsers_root=root,
        staging_root=tmp_path / "staging",
        work_root=tmp_path / "work",
        reader=reader,
    )

    try:
        assert source.status is CookieSourceStatus.READY
        assert source.applied is True
        assert source.cookie_count == TWO_COOKIES
        assert len(calls) == 1, "the browser was read more than once"
        assert source.browser_spec is not None
        browser, profile = source.browser_spec
        assert browser == "chrome"  # yt-dlp has no "yandex"; a profile path is used
        assert Path(profile, "Local State").is_file()
        assert Path(profile, "Network", "Cookies").is_file()
        assert "загружено 2" in source.notice()
        assert source.cookie_file is not None and Path(source.cookie_file).is_file()
        assert source.options == {"cookiefile": source.cookie_file}
        assert "cookiesfrombrowser" not in source.options
    finally:
        source.close()


def test_exported_file_is_kept_where_a_restart_can_reuse_it(tmp_path: Path) -> None:
    root = browsers_root(tmp_path)

    def reader(spec: tuple[str, str], destination: Path) -> int:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text("# cookies\n", encoding="utf8")
        return TWO_COOKIES

    source = resolve_cookie_source(
        "yandex",
        browsers_root=root,
        staging_root=tmp_path / "staging",
        work_root=tmp_path / "output" / ".work",
        reader=reader,
    )

    try:
        assert source.cookie_file == str(tmp_path / "output" / ".work" / "cookies-yandex.txt")
    finally:
        source.close()


def test_locked_cookie_database_asks_to_close_browser(tmp_path: Path, monkeypatch) -> None:
    root = browsers_root(tmp_path)

    def locked(*args: object, **kwargs: object) -> None:
        raise OSError(32, "The process cannot access the file")

    monkeypatch.setattr("vk_meme_collector.cookies._copy_shared", locked)
    monkeypatch.setattr("vk_meme_collector.cookies._browser_process_running", lambda adapter: False)

    source = resolve_cookie_source("yandex", browsers_root=root, staging_root=tmp_path / "staging")

    assert source.status is CookieSourceStatus.BROWSER_RUNNING
    assert source.browser_spec is None
    assert source.cookie_file is None
    assert "закройте" in source.reason.lower()


def test_running_process_is_named_because_closing_the_window_is_not_enough(
    tmp_path: Path, monkeypatch
) -> None:
    """Yandex and Chrome keep tray processes that hold the cookie file open."""
    root = browsers_root(tmp_path)

    def locked(*args: object, **kwargs: object) -> None:
        raise OSError(32, "The process cannot access the file")

    monkeypatch.setattr("vk_meme_collector.cookies._copy_shared", locked)
    monkeypatch.setattr("vk_meme_collector.cookies._browser_process_running", lambda adapter: True)

    source = resolve_cookie_source("yandex", browsers_root=root, staging_root=tmp_path / "staging")

    assert source.status is CookieSourceStatus.BROWSER_RUNNING
    assert "трее" in source.reason, "the user needs to be told where the process hides"


def test_app_bound_cookies_are_reported_not_fatal(tmp_path: Path) -> None:
    root = browsers_root(tmp_path)

    def explode(spec: tuple[str, str], destination: Path) -> int:
        raise yt_dlp.utils.DownloadError("ERROR: Failed to decrypt with DPAPI. See issue 10927")

    source = resolve_cookie_source(
        "yandex",
        browsers_root=root,
        staging_root=tmp_path / "staging",
        work_root=tmp_path / "work",
        reader=explode,
    )

    assert source.status is CookieSourceStatus.UNREADABLE
    assert source.browser_spec is None
    assert source.cookie_file is None
    assert "v20" in source.reason
    assert "10927" in source.reason
    assert "Видео качаются без них" in source.notice()


def _writer(count: int):
    def reader(spec: tuple[str, str], destination: Path) -> int:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text("# Netscape HTTP Cookie File\n", encoding="utf8")
        return count

    return reader


def test_empty_cookie_database_is_reported(tmp_path: Path) -> None:
    root = browsers_root(tmp_path)

    source = resolve_cookie_source(
        "yandex",
        browsers_root=root,
        staging_root=tmp_path / "staging",
        work_root=tmp_path / "work",
        reader=_writer(EMPTY_JAR),
    )

    assert source.status is CookieSourceStatus.EMPTY
    assert "войдите в ВК" in source.reason
    assert source.cookie_file is None, "an empty jar must not leave a cookie file behind"


def test_previously_staged_profile_is_reused(tmp_path: Path) -> None:
    root = browsers_root(tmp_path)
    staging = tmp_path / "staging"
    network = staging / "yandex" / "Network"
    network.mkdir(parents=True)
    (network / "Cookies").write_bytes(b"SQLite format 3\x00staged")
    (staging / "yandex" / "Local State").write_text(
        json.dumps({"os_crypt": {"encrypted_key": base64.b64encode(b"DPAPI" + b"k" * 32).decode()}}),
        encoding="utf8",
    )

    source = resolve_cookie_source(
        "yandex",
        browsers_root=root,
        staging_root=staging,
        work_root=tmp_path / "work",
        reader=_writer(TWO_COOKIES),
    )

    assert source.status is CookieSourceStatus.READY
    assert source.browser_spec == ("chrome", str(staging / "yandex"))
    assert source._temp_root is None  # staged copy is the user's, not ours to delete


def test_stray_file_in_staging_folder_is_not_a_profile(tmp_path: Path) -> None:
    root = browsers_root(tmp_path)
    staging = tmp_path / "staging"
    (staging / "yandex").mkdir(parents=True)
    (staging / "yandex" / "Cookies").write_bytes(b"leftover copy attempt")

    source = resolve_cookie_source(
        "yandex",
        browsers_root=root,
        staging_root=staging,
        work_root=tmp_path / "work",
        reader=_writer(TWO_COOKIES),
    )

    try:
        assert source.status is CookieSourceStatus.READY
        assert source.browser_spec is not None
        assert source.browser_spec[1] != str(staging / "yandex")
    finally:
        source.close()


def test_labels_list_installed_browsers_and_none(tmp_path: Path) -> None:
    labels = available_labels(browsers_root=browsers_root(tmp_path))

    assert labels == {"none": "Без cookies", "yandex": "Яндекс.Браузер"}


@pytest.mark.parametrize(
    ("choice", "expected"),
    [(None, None), ("", None), ("none", None), ("Без cookies", None), ("Яндекс.Браузер", "yandex"), ("edge", "edge")],
)
def test_choice_normalization(choice: str | None, expected: str | None) -> None:
    assert normalize_choice(choice) == expected


def test_close_removes_prepared_profile_and_is_idempotent(tmp_path: Path) -> None:
    root = browsers_root(tmp_path)
    source = resolve_cookie_source(
        "yandex", browsers_root=root, staging_root=tmp_path / "staging", validator=lambda spec: TWO_COOKIES
    )
    profile = Path(str(source.profile_dir))

    source.close()
    source.close()

    assert not profile.exists()
    assert source._temp_root is None


def test_a_dead_vk_session_is_dropped_from_the_cookie_file(tmp_path: Path) -> None:
    """Sending a dead remixsid makes VK refuse every video; removing it fixes that.

    Measured against VK: with the cookie the video endpoint returns 866 bytes of
    stub, without it the full player payload. No other cookie matters.
    """
    from vk_meme_collector.cookies import CookieSource, CookieSourceStatus, copy_cookie_file

    original = tmp_path / "cookies.txt"
    original.write_text(
        "# Netscape HTTP Cookie File\n"
        ".vk.com\tTRUE\t/\tTRUE\t1900000000\tremixsid\tdead-session\n"
        ".vk.com\tTRUE\t/\tTRUE\t1900000000\tremixlang\t3\n"
        ".youtube.com\tTRUE\t/\tTRUE\t1900000000\tSID\tyoutube-session\n",
        encoding="utf8",
    )
    stripped = tmp_path / "cookies-vk-anonymous.txt"

    kept = copy_cookie_file(original, stripped, drop=("remixsid",))

    text = stripped.read_text(encoding="utf8")
    assert kept == 2
    assert "remixsid" not in text
    assert "remixlang" in text, "unrelated VK cookies must survive"
    assert "youtube-session" in text, "cookies of other sites must survive"
    assert text.startswith("# Netscape HTTP Cookie File")

    # The run itself no longer writes that file: it filters the jar in memory,
    # because a file rewritten under concurrent readers is what broke the run.
    jar = MozillaCookieJar()
    for domain, name, value in (
        (".vk.com", "remixsid", "dead-session"),
        (".vk.com", "remixlang", "3"),
        (".youtube.com", "SID", "youtube-session"),
    ):
        jar.set_cookie(_cookie(domain, name, value))
    source = CookieSource(
        label="X",
        status=CookieSourceStatus.READY,
        cookie_file=str(original),
        cookie_count=3,
        cookie_jar=jar,
    )

    result = source.without_session()

    assert result is not source
    assert result.session_dropped
    assert result.session_valid is None
    assert result.cookie_count == 2
    assert set(result.options) == {"_cookie_jar"}, "no cookie file may stay in play"
    kept_names = {cookie.name for cookie in result.cookie_jar}
    assert "remixsid" not in kept_names
    assert kept_names == {"remixlang", "SID"}, "unrelated cookies must survive"
    assert {cookie.name for cookie in jar} == {"remixsid", "remixlang", "SID"}, (
        "the original jar must not be mutated: ten workers still use it"
    )

    # A jar on disk is still offered, but only as a mirror for the user.
    mirror = result.write_cookie_file(tmp_path / "mirror.txt")
    assert mirror is not None
    assert "remixsid" not in Path(mirror).read_text(encoding="utf8")


def test_a_source_without_a_jar_cannot_drop_a_session(tmp_path: Path) -> None:
    from vk_meme_collector.cookies import CookieSource, CookieSourceStatus

    source = CookieSource(
        label="X",
        status=CookieSourceStatus.READY,
        cookie_file=str(tmp_path / "cookies.txt"),
        cookie_count=3,
    )

    assert source.without_session() is source
    assert source.write_cookie_file(tmp_path / "mirror.txt") is None
    assert not (tmp_path / "mirror.txt").exists()


def test_a_dropped_session_is_reported_without_claiming_login(tmp_path: Path) -> None:
    from vk_meme_collector.cookies import CookieSource, CookieSourceStatus

    source = CookieSource(
        label="Яндекс.Браузер",
        status=CookieSourceStatus.READY,
        cookie_file=str(tmp_path / "c.txt"),
        cookie_count=3060,
        session_dropped=True,
    )

    notice = source.notice()

    assert "3060" in notice
    assert "отброшена" in notice
    assert "только открытые" in notice
