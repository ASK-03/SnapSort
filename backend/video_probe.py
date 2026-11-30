"""Video metadata probing and fast file hashing using PyAV."""

from __future__ import annotations

import hashlib
import math
import os
import struct
from dataclasses import dataclass

import av

_FAST_HASH_BYTES = 1024 * 1024  # 1 MiB


@dataclass(frozen=True)
class VideoMetadata:
    duration: float
    width: int
    height: int
    codec: str | None
    rotation: int
    is_vfr: bool
    has_audio: bool
    audio_offset: float


def compute_fast_hash(path: str) -> str:
    """Compute SHA-256 of '<file_size>:' + first 1 MiB of file."""
    size = os.path.getsize(path)
    h = hashlib.sha256()
    h.update(f"{size}:".encode("utf-8"))
    with open(path, "rb") as fh:
        h.update(fh.read(_FAST_HASH_BYTES))
    return h.hexdigest()


def _normalize_rotation(raw: int | float | str | None) -> int:
    if raw is None:
        return 0
    try:
        deg = int(round(float(raw))) % 360
    except (TypeError, ValueError):
        return 0
    # Snap to nearest 90-degree step
    snapped = (round(deg / 90.0) * 90) % 360
    return int(snapped) if snapped in (0, 90, 180, 270) else 0


def _rotation_from_display_matrix(raw: bytes) -> int:
    if len(raw) < 36:
        return 0
    m = struct.unpack("<9i", raw[:36])
    a = m[0] / 65536.0
    b = m[1] / 65536.0
    if abs(a) < 1e-6 and abs(b) < 1e-6:
        return 0
    return _normalize_rotation(math.degrees(math.atan2(b, a)))


def _extract_rotation(
    video_stream: av.video.stream.VideoStream,
    container: av.container.InputContainer | None = None,
) -> int:
    meta_rot = video_stream.metadata.get("rotate") if video_stream.metadata else None
    if meta_rot is not None:
        rot = _normalize_rotation(meta_rot)
        if rot:
            return rot

    for side_data in getattr(video_stream, "side_data", ()) or ():
        stype = str(getattr(side_data, "type", "")).upper()
        if "DISPLAYMATRIX" in stype:
            # PyAV DisplayMatrix side_data exposes .rotation (or similar) in some builds
            rot_attr = getattr(side_data, "rotation", None)
            if rot_attr is not None:
                return _normalize_rotation(-rot_attr if rot_attr < 0 else rot_attr)
            try:
                rot = _rotation_from_display_matrix(bytes(side_data))
                if rot:
                    return rot
            except Exception:
                pass

    if container is not None:
        try:
            for frame in container.decode(video=0):
                dm = frame.side_data.get("DISPLAYMATRIX") if getattr(frame, "side_data", None) is not None else None
                if dm is not None:
                    rot = _rotation_from_display_matrix(bytes(dm))
                    if rot:
                        return rot
                break
        except Exception:
            pass
    return 0


def _stream_start_sec(stream) -> float | None:
    if stream.start_time is not None and stream.time_base is not None:
        return float(stream.start_time * stream.time_base)
    return None


def probe_video(path: str) -> VideoMetadata:
    """Probe container and stream metadata for a video file using PyAV."""
    with av.open(path) as container:
        if not container.streams.video:
            raise ValueError(f"No video stream found in {path}")

        vstream = container.streams.video[0]
        width = int(vstream.width or 0)
        height = int(vstream.height or 0)
        codec = getattr(vstream.codec_context, "name", None) or getattr(vstream, "name", None)
        rotation = _extract_rotation(vstream, container=container)

        duration = 0.0
        if container.duration is not None:
            duration = max(0.0, float(container.duration) / float(av.time_base))
        elif vstream.duration is not None and vstream.time_base is not None:
            duration = max(0.0, float(vstream.duration * vstream.time_base))

        is_vfr = False
        avg_rate = getattr(vstream, "average_rate", None)
        guessed_rate = getattr(vstream, "guessed_rate", None)
        if avg_rate and guessed_rate:
            avg_f = float(avg_rate)
            guess_f = float(guessed_rate)
            if avg_f > 0 and guess_f > 0:
                rel_diff = abs(avg_f - guess_f) / max(avg_f, guess_f)
                is_vfr = rel_diff > 0.02 and not math.isclose(avg_f, guess_f, rel_tol=0.02)

        has_audio = len(container.streams.audio) > 0
        audio_offset = 0.0
        if has_audio:
            v_start = _stream_start_sec(vstream)
            a_start = _stream_start_sec(container.streams.audio[0])
            if v_start is not None and a_start is not None:
                audio_offset = round(a_start - v_start, 6)

        return VideoMetadata(
            duration=round(duration, 6),
            width=width,
            height=height,
            codec=str(codec) if codec else None,
            rotation=rotation,
            is_vfr=is_vfr,
            has_audio=has_audio,
            audio_offset=audio_offset,
        )
