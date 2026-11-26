"""The image cache must stay bounded: Tk bitmaps are a limited Windows resource."""

from __future__ import annotations

from pathlib import Path

import pytest

from vk_meme_collector.app import ImageCache, diagnose, write_crash_dump


def test_cache_evicts_the_least_recently_used_entry() -> None:
    cache = ImageCache(limit=3)

    for index in range(5):
        cache.put(f"k{index}", f"image{index}")

    assert len(cache) == 3
    assert cache.get("k0") is None
    assert cache.get("k1") is None
    assert cache.get("k4") == "image4"


def test_cache_keeps_recently_used_entries() -> None:
    cache = ImageCache(limit=2)
    cache.put("first", 1)
    cache.put("second", 2)

    cache.get("first")  # touch it, so "second" becomes the oldest

    cache.put("third", 3)

    assert cache.get("first") == 1
    assert cache.get("second") is None
    assert cache.get("third") == 3


def test_pinned_placeholders_survive_eviction() -> None:
    """Placeholders are shared by every row, so losing one breaks the table."""
    cache = ImageCache(limit=2)
    cache.pin("placeholder:video", "video-bitmap")

    for index in range(10):
        cache.put(f"k{index}", index)

    assert cache.get("placeholder:video") == "video-bitmap"


def test_clear_keeps_pinned_entries() -> None:
    cache = ImageCache(limit=10)
    cache.pin("placeholder:image", "kept")
    cache.put("thumb", "dropped")

    cache.clear()

    assert cache.get("placeholder:image") == "kept"
    assert cache.get("thumb") is None
    assert len(cache) == 1


def test_crash_dump_records_reason_and_diagnostics(tmp_path: Path) -> None:
    try:
        raise MemoryError("Fail to allocate bitmap")
    except MemoryError as error:
        dump = write_crash_dump(error, tmp_path)

    assert dump is not None and dump.is_file()
    text = dump.read_text(encoding="utf8")
    assert "Fail to allocate bitmap" in text
    assert "MemoryError" in text
    assert "потоков" in text


def test_crash_dump_appends_so_earlier_failures_survive(tmp_path: Path) -> None:
    write_crash_dump(RuntimeError("первый"), tmp_path)
    write_crash_dump(RuntimeError("второй"), tmp_path)

    text = (tmp_path / "crash.log").read_text(encoding="utf8")

    assert "первый" in text and "второй" in text


def test_diagnostics_do_not_raise() -> None:
    report = diagnose()

    assert "потоков" in report
    assert "GDI-объектов" in report or "не удалось измерить" in report
