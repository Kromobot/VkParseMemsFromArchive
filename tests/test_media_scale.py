"""Регрессия: вертикальное видео 405x720 ломало libx264 и уходило в карантин.

Фильтр масштабирования не гарантировал чётные размеры, поэтому вертикальный
ролик 720x1280, сжатый под 1280x720, давал 405x720 -> «width not divisible
by 2» -> ffmpeg падал с -22 и видео попадало в карантин.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from vk_meme_collector.media import MediaProcessor

ffmpeg = pytest.importorskip("shutil").which("ffmpeg")
if ffmpeg is None:  # pragma: no cover - окружение без ffmpeg
    pytest.skip("ffmpeg не установлен", allow_module_level=True)


def _portrait_source(destination: Path, *, width: int, height: int) -> Path:
    completed = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=25:duration=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(destination),
        ],
        capture_output=True,
    )
    if completed.returncode != 0:
        pytest.skip(f"не удалось собрать исходник: {completed.stderr[:200]!r}")
    return destination


@pytest.mark.parametrize(
    ("width", "height"),
    [
        (720, 1280),  # вертикальный: давал 405x720 и падал
        (480, 852),  # вертикальный, другой аспект
        (1080, 1920),  # вертикальный HD
        (1280, 720),  # горизонтальный: работал и раньше
        (1079, 719),  # исходник сам по себе с нечётными сторонами
    ],
)
def test_portrait_video_is_compressed_instead_of_quarantined(
    tmp_path: Path, width: int, height: int
) -> None:
    source = _portrait_source(tmp_path / "source.mp4", width=width, height=height)
    processor = MediaProcessor(max_bytes=3_000_000)

    result = processor.prepare_video(source, tmp_path / "out.mp4")

    assert result.is_file() and result.stat().st_size > 0
    info = processor.probe_video(result)
    assert info.width % 2 == 0, "libx264 requires an even width"
    assert info.height % 2 == 0, "libx264 requires an even height"
    # The box is 1280x720 and the aspect ratio is preserved, so a portrait clip
    # legitimately keeps its height: the width is what gets capped.
    assert info.width <= 1280
    assert info.height <= 1280
    assert info.width <= width and info.height <= height, "no upscaling"
