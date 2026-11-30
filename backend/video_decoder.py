"""Single-pass PyAV video decoder with PTS timing, rotation fix, cut detection, and bounded queue."""

from __future__ import annotations

import logging
import queue
import threading
from collections import deque
from dataclasses import dataclass
from typing import Callable, Iterator

import av
import cv2
import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class DecodedSample:
    t: float
    rgb: np.ndarray
    want_face: bool
    want_clip: bool
    cut_before: bool


class CutDetector:
    """Lightweight 160x90 grayscale histogram diff detector for shot boundaries."""

    def __init__(self, min_gap_sec: float = 1.0, window: int = 30, mult: float = 3.0, min_diff: float = 0.15):
        self.min_gap_sec = float(min_gap_sec)
        self.mult = float(mult)
        self.min_diff = float(min_diff)
        self._diffs: deque[float] = deque(maxlen=window)
        self._prev_hist: np.ndarray | None = None
        self._last_cut_t: float = -1e9

    def update(self, rgb_or_gray: np.ndarray, t: float, is_gray: bool = False) -> bool:
        small = cv2.resize(rgb_or_gray, (160, 90), interpolation=cv2.INTER_AREA)
        gray = small if is_gray else cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)
        hist = cv2.calcHist([gray], [0], None, [32], [0, 256]).ravel().astype(np.float32)
        total = float(hist.sum())
        if total > 0:
            hist /= total

        if self._prev_hist is None:
            self._prev_hist = hist
            return False

        diff = float(np.abs(hist - self._prev_hist).sum())
        self._prev_hist = hist

        is_cut = False
        if len(self._diffs) >= 5 and (t - self._last_cut_t) >= self.min_gap_sec:
            rolling_mean = float(np.mean(self._diffs))
            if diff > self.min_diff and diff > self.mult * max(rolling_mean, 1e-4):
                is_cut = True
                self._last_cut_t = t

        self._diffs.append(diff)
        return is_cut


def apply_rotation(rgb: np.ndarray, rotation: int) -> np.ndarray:
    """Rotate an RGB image clockwise by rotation degrees (0, 90, 180, 270)."""
    rot = rotation % 360
    if rot == 90:
        return cv2.rotate(rgb, cv2.ROTATE_90_CLOCKWISE)
    if rot == 180:
        return cv2.rotate(rgb, cv2.ROTATE_180)
    if rot == 270:
        return cv2.rotate(rgb, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return rgb


def _resize_long_side(rgb: np.ndarray, long_side: int) -> np.ndarray:
    h, w = rgb.shape[:2]
    cur_max = max(h, w)
    if cur_max <= long_side or cur_max == 0:
        return rgb
    scale = long_side / float(cur_max)
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    return cv2.resize(rgb, (new_w, new_h), interpolation=cv2.INTER_AREA)


def decode_video_frames(
    path: str,
    target_fps: float = 2.0,
    long_side: int = 960,
    start_sec: float = 0.0,
    rotation: int = 0,
    queue_size: int = 64,
    on_cut: Callable[[float], None] | None = None,
    decode_threads: int = 1,
    cancel_event: threading.Event | None = None,
) -> Iterator[DecodedSample]:
    """
    Decode video in one pass using PyAV on a producer thread, yielding DecodedSample
    objects from a bounded queue. Never writes raw frames to disk.
    """
    sample_step = 1.0 / max(0.1, float(target_fps))
    q: queue.Queue[DecodedSample | BaseException | None] = queue.Queue(maxsize=max(2, int(queue_size)))
    stop_event = threading.Event()

    def _cancelled() -> bool:
        return stop_event.is_set() or (cancel_event is not None and cancel_event.is_set())

    def _producer() -> None:
        try:
            with av.open(path) as container:
                if not container.streams.video:
                    raise ValueError(f"No video stream in {path}")
                stream = container.streams.video[0]
                stream.thread_type = "AUTO"
                stream.thread_count = max(1, int(decode_threads))
                tb = float(stream.time_base) if stream.time_base is not None else 1.0

                if start_sec > 0.0 and stream.time_base is not None:
                    target_pts = int(start_sec / tb)
                    container.seek(target_pts, stream=stream, backward=True, any_frame=False)

                cut_det = CutDetector()
                next_t = float(start_sec)
                last_cut_t = float(start_sec)
                clip_pending_after_cut = True
                next_clip_t = float(start_sec) + 0.5
                pending_cut_flag = False
                fallback_idx = 0

                for frame in container.decode(stream):
                    if _cancelled():
                        break

                    if frame.pts is not None:
                        t = float(frame.pts) * tb
                    else:
                        fps_est = float(stream.average_rate) if stream.average_rate else 30.0
                        t = fallback_idx / fps_est
                    fallback_idx += 1

                    if t < start_sec - 0.05:
                        continue

                    # Cheap luma plane check for cut detection on every frame
                    luma = frame.to_ndarray(format="gray")
                    if cut_det.update(luma, t, is_gray=True):
                        last_cut_t = t
                        clip_pending_after_cut = True
                        next_clip_t = t + 0.5
                        pending_cut_flag = True
                        if on_cut is not None:
                            on_cut(t)

                    if t + 1e-6 < next_t:
                        continue

                    while next_t <= t + 1e-6:
                        next_t += sample_step

                    rgb = frame.to_ndarray(format="rgb24")
                    if rotation:
                        rgb = apply_rotation(rgb, rotation)
                    rgb = _resize_long_side(rgb, long_side)

                    want_clip = False
                    if clip_pending_after_cut and t >= last_cut_t + 0.5 - 1e-6:
                        want_clip = True
                        clip_pending_after_cut = False
                        next_clip_t = t + 5.0
                    elif not clip_pending_after_cut and t >= next_clip_t - 1e-6:
                        want_clip = True
                        next_clip_t = t + 5.0

                    sample = DecodedSample(
                        t=round(t, 6),
                        rgb=rgb,
                        want_face=True,
                        want_clip=want_clip,
                        cut_before=pending_cut_flag,
                    )
                    pending_cut_flag = False

                    while not _cancelled():
                        try:
                            q.put(sample, timeout=0.2)
                            break
                        except queue.Full:
                            continue
        except BaseException as exc:  # noqa: BLE001
            q.put(exc)
        finally:
            q.put(None)

    thread = threading.Thread(target=_producer, daemon=True)
    thread.start()
    try:
        while True:
            item = q.get()
            if item is None:
                break
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        stop_event.set()
        while thread.is_alive():
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            thread.join(timeout=0.1)
