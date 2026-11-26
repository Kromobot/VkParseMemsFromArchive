import random
import subprocess
from pathlib import Path

from PIL import Image

from vk_meme_collector.media import (
    MediaProcessor,
    create_video_thumbnail,
    sha256_file,
    video_fingerprint,
)


def test_image_compression_produces_decodable_file_under_limit(tmp_path: Path) -> None:
    source = tmp_path / "source.png"
    randomizer = random.Random(1234)
    pixels = bytes(randomizer.randrange(256) for _ in range(900 * 900 * 3))
    Image.frombytes("RGB", (900, 900), pixels).save(source, format="PNG")
    destination = tmp_path / "compressed.jpg"

    result = MediaProcessor(max_bytes=120_000).prepare_image(source, destination)

    assert result.stat().st_size <= 120_000
    with Image.open(result) as image:
        image.verify()


def test_sha256_identifies_equal_content_at_different_paths(tmp_path: Path) -> None:
    first = tmp_path / "first.bin"
    second = tmp_path / "second.bin"
    first.write_bytes(b"same meme")
    second.write_bytes(b"same meme")

    assert sha256_file(first) == sha256_file(second)


def test_large_transparent_png_keeps_alpha_when_compressed(tmp_path: Path) -> None:
    source = tmp_path / "transparent.png"
    randomizer = random.Random(55)
    pixels = bytes(randomizer.randrange(256) for _ in range(250 * 250 * 4))
    Image.frombytes("RGBA", (250, 250), pixels).save(source, "PNG")

    result = MediaProcessor(max_bytes=25_000).prepare_image(source, tmp_path / "prepared.jpg")

    assert result.suffix == ".webp"
    assert result.stat().st_size <= 25_000
    with Image.open(result) as image:
        assert "A" in image.getbands()


def test_video_probe_and_compression_use_real_ffmpeg(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:sample_rate=44100",
            "-t",
            "3",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
        capture_output=True,
    )
    destination = tmp_path / "compressed.mp4"
    processor = MediaProcessor(max_bytes=350_000)

    info = processor.probe_video(source)
    result = processor.prepare_video(source, destination)

    assert 2.9 <= info.duration <= 3.1
    assert result.stat().st_size <= 350_000
    assert processor.probe_video(result).duration > 0
    assert video_fingerprint(result, processor).count(":") == 3
    thumbnail = create_video_thumbnail(result, tmp_path / "thumb.jpg", processor)
    with Image.open(thumbnail) as image:
        assert image.width <= 320
        assert image.height <= 180
