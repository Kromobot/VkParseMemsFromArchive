"""Validate, fingerprint, and constrain visual media for easy sharing."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import imagehash
from PIL import Image, UnidentifiedImageError


class MediaProcessingError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class VideoInfo:
    duration: float
    width: int
    height: int
    codec: str


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def perceptual_hash_image(path: str | Path) -> str:
    with Image.open(path) as image:
        image.seek(0)
        return str(imagehash.phash(image.convert("RGB")))


def video_fingerprint(path: str | Path, processor: "MediaProcessor") -> str:
    """Create a duration-aware fingerprint from three representative frames."""
    info = processor.probe_video(path)
    hashes: list[str] = []
    for ratio in (0.1, 0.5, 0.9):
        timestamp = max(0.0, info.duration * ratio)
        try:
            completed = subprocess.run(
                [
                    processor.ffmpeg,
                    "-v",
                    "error",
                    "-ss",
                    f"{timestamp:.3f}",
                    "-i",
                    str(path),
                    "-frames:v",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "png",
                    "pipe:1",
                ],
                check=True,
                capture_output=True,
            )
            with Image.open(BytesIO(completed.stdout)) as frame:
                hashes.append(str(imagehash.phash(frame.convert("RGB"))))
        except (OSError, subprocess.CalledProcessError, UnidentifiedImageError) as exc:
            raise MediaProcessingError(f"video fingerprint failed: {exc}") from exc
    return f"{round(info.duration, 1)}:" + ":".join(hashes)


def create_video_thumbnail(
    path: str | Path,
    destination: str | Path,
    processor: "MediaProcessor",
) -> Path:
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    info = processor.probe_video(path)
    timestamp = min(max(0.0, info.duration * 0.25), 5.0)
    try:
        subprocess.run(
            [
                processor.ffmpeg,
                "-y",
                "-v",
                "error",
                "-ss",
                f"{timestamp:.3f}",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                "scale=320:180:force_original_aspect_ratio=decrease",
                "-q:v",
                "4",
                str(destination),
            ],
            check=True,
            capture_output=True,
        )
        with Image.open(destination) as image:
            image.verify()
    except (OSError, subprocess.CalledProcessError, UnidentifiedImageError) as exc:
        destination.unlink(missing_ok=True)
        raise MediaProcessingError(f"thumbnail generation failed: {exc}") from exc
    return destination


class MediaProcessor:
    def __init__(
        self,
        *,
        max_bytes: int = 3_000_000,
        ffmpeg: str = "ffmpeg",
        ffprobe: str = "ffprobe",
    ) -> None:
        self.max_bytes = max_bytes
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe

    def prepare_image(self, source: str | Path, destination: str | Path) -> Path:
        source = Path(source)
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with Image.open(source) as opened:
                opened.verify()
            if source.stat().st_size <= self.max_bytes:
                shutil.copy2(source, destination)
                self._verify_image(destination)
                return destination
            with Image.open(source) as opened:
                has_alpha = "A" in opened.getbands() or "transparency" in opened.info
                image = opened.convert("RGBA" if has_alpha else "RGB")
                actual_destination = destination.with_suffix(".webp") if has_alpha else destination
                for scale in (1.0, 0.8, 0.6, 0.45, 0.32):
                    width = max(64, round(image.width * scale))
                    height = max(64, round(image.height * scale))
                    resized = image if scale == 1.0 else image.resize((width, height), Image.Resampling.LANCZOS)
                    for quality in (85, 70, 55, 40, 28):
                        buffer = BytesIO()
                        if has_alpha:
                            resized.save(buffer, format="WEBP", quality=quality, method=4)
                        else:
                            resized.save(buffer, format="JPEG", quality=quality, optimize=True, progressive=True)
                        if buffer.tell() <= self.max_bytes:
                            actual_destination.write_bytes(buffer.getvalue())
                            self._verify_image(actual_destination)
                            return actual_destination
        except (OSError, UnidentifiedImageError) as exc:
            raise MediaProcessingError(f"invalid image: {exc}") from exc
        raise MediaProcessingError(f"image cannot be reduced below {self.max_bytes} bytes")

    @staticmethod
    def _verify_image(path: Path) -> None:
        try:
            with Image.open(path) as image:
                image.verify()
        except (OSError, UnidentifiedImageError) as exc:
            path.unlink(missing_ok=True)
            raise MediaProcessingError(f"output image is invalid: {exc}") from exc

    def probe_video(self, path: str | Path) -> VideoInfo:
        try:
            completed = subprocess.run(
                [
                    self.ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration:stream=codec_type,codec_name,width,height",
                    "-of",
                    "json",
                    str(path),
                ],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise MediaProcessingError(f"ffprobe failed: {exc}") from exc
        payload = json.loads(completed.stdout)
        video_stream = next((stream for stream in payload.get("streams", []) if stream.get("codec_type") == "video"), None)
        if not video_stream:
            raise MediaProcessingError("file has no video stream")
        return VideoInfo(
            duration=float(payload.get("format", {}).get("duration") or 0),
            width=int(video_stream.get("width") or 0),
            height=int(video_stream.get("height") or 0),
            codec=str(video_stream.get("codec_name") or ""),
        )

    def prepare_video(self, source: str | Path, destination: str | Path) -> Path:
        source = Path(source)
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        info = self.probe_video(source)
        if info.duration <= 0:
            raise MediaProcessingError("video duration is unknown")
        if source.stat().st_size <= self.max_bytes and source.suffix.lower() == destination.suffix.lower():
            shutil.copy2(source, destination)
            self.probe_video(destination)
            return destination
        total_bitrate = max(180_000, int(self.max_bytes * 8 * 0.90 / info.duration))
        audio_bitrate = 48_000
        video_bitrate = max(120_000, total_bitrate - audio_bitrate)
        # ffmpeg writes two-pass statistics next to the output, and the output
        # name is the same for every candidate. Without a per-thread suffix two
        # workers encoding at the same time would write the same pass files.
        passlog = destination.parent / f".{destination.stem}-pass-{os.getpid()}-{threading.get_ident()}"
        # `force_original_aspect_ratio=decrease` alone does not guarantee even
        # dimensions, and libx264 refuses an odd width: a vertical 720x1280 clip
        # scaled to fit 1280x720 came out 405x720, ffmpeg died with "width not
        # divisible by 2" / -22, and the whole video was quarantined. Portrait
        # material is common in the collection, so the divisor is not optional.
        scale = (
            "scale=w='min(iw,1280)':h='min(ih,720)'"
            ":force_original_aspect_ratio=decrease:force_divisible_by=2"
        )
        try:
            for _attempt in range(3):
                destination.unlink(missing_ok=True)
                first = [
                    self.ffmpeg,
                    "-y",
                    "-i",
                    str(source),
                    "-vf",
                    scale,
                    "-c:v",
                    "libx264",
                    "-preset",
                    "medium",
                    "-b:v",
                    str(video_bitrate),
                    "-pix_fmt",
                    "yuv420p",
                    "-an",
                    "-pass",
                    "1",
                    "-passlogfile",
                    str(passlog),
                    "-f",
                    "mp4",
                    "NUL",
                ]
                second = [
                    self.ffmpeg,
                    "-y",
                    "-i",
                    str(source),
                    "-vf",
                    scale,
                    "-c:v",
                    "libx264",
                    "-preset",
                    "medium",
                    "-b:v",
                    str(video_bitrate),
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "48k",
                    "-movflags",
                    "+faststart",
                    "-pass",
                    "2",
                    "-passlogfile",
                    str(passlog),
                    str(destination),
                ]
                subprocess.run(first, check=True, capture_output=True)
                subprocess.run(second, check=True, capture_output=True)
                if destination.stat().st_size <= self.max_bytes:
                    self.probe_video(destination)
                    return destination
                video_bitrate = max(100_000, int(video_bitrate * 0.82))
        except (OSError, subprocess.CalledProcessError) as exc:
            destination.unlink(missing_ok=True)
            raise MediaProcessingError(f"ffmpeg failed: {exc}") from exc
        finally:
            for path in passlog.parent.glob(passlog.name + "*"):
                path.unlink(missing_ok=True)
        destination.unlink(missing_ok=True)
        raise MediaProcessingError(f"video cannot be reduced below {self.max_bytes} bytes")
