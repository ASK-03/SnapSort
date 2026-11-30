"""Serialized video indexing pipeline, crash-resumable checkpoints, settings, and H.264 proxy transcoding."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from fractions import Fraction
from typing import Callable

import av

from mcp_runtime import write_json_atomic_private
from video_decoder import apply_rotation, decode_video_frames
from video_faces import VideoFaceProcessor
from video_probe import compute_fast_hash, probe_video
from video_scenes import VideoSceneIndexer

logger = logging.getLogger(__name__)

VISION_MODEL_VER = "yunet-2023mar+sface-2021dec+clip-vitb32"
CHECKPOINT_INTERVAL_SEC = 300.0
VIDEO_SETTINGS_FILENAME = "video-settings.json"
DEFAULT_VIDEO_SETTINGS: dict[str, object] = {
    "tiny_faces_mode": False,
    "owner_face_id": None,
}


def video_settings_path(data_dir: str) -> str:
    return os.path.join(os.path.abspath(data_dir), VIDEO_SETTINGS_FILENAME)


def normalize_video_settings(raw: dict | None) -> dict[str, object]:
    out = dict(DEFAULT_VIDEO_SETTINGS)
    if isinstance(raw, dict):
        out["tiny_faces_mode"] = bool(raw.get("tiny_faces_mode", False))
        owner_raw = raw.get("owner_face_id")
        if owner_raw is None or owner_raw == "":
            out["owner_face_id"] = None
        else:
            try:
                out["owner_face_id"] = int(owner_raw)
            except (TypeError, ValueError):
                out["owner_face_id"] = None
    return out


def load_video_settings(data_dir: str) -> dict[str, object]:
    import json

    path = video_settings_path(data_dir)
    if not os.path.exists(path):
        return normalize_video_settings(None)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return normalize_video_settings(json.load(fh))
    except (OSError, ValueError):
        return normalize_video_settings(None)


def save_video_settings(data_dir: str, raw: dict) -> dict[str, object]:
    settings = normalize_video_settings(raw)
    write_json_atomic_private(video_settings_path(data_dir), settings)
    return settings


def _even_dim(val: float) -> int:
    rounded = max(2, int(round(val)))
    return rounded if rounded % 2 == 0 else rounded - 1


def transcode_h264_proxy(
    src_path: str,
    dst_path: str,
    max_height: int = 720,
    stop_event: threading.Event | None = None,
) -> str:
    """
    Transcode src_path into a 720p (max_height) H.264/AAC MP4 proxy preserving PTS timing.
    Writes atomically via a temporary file and os.replace().
    """
    os.makedirs(os.path.dirname(os.path.abspath(dst_path)), exist_ok=True)
    tmp_path = f"{dst_path}.tmp-{os.getpid()}-{threading.get_ident()}.mp4"

    meta = probe_video(src_path)
    rotation = meta.rotation

    try:
        with av.open(src_path) as in_container:
            if not in_container.streams.video:
                raise ValueError(f"No video stream in {src_path}")
            in_v = in_container.streams.video[0]
            in_v.thread_type = "AUTO"
            in_v.thread_count = 2

            raw_w = int(in_v.width or 1280)
            raw_h = int(in_v.height or 720)
            if rotation in (90, 270):
                disp_w, disp_h = raw_h, raw_w
            else:
                disp_w, disp_h = raw_w, raw_h

            if disp_h > max_height and disp_h > 0:
                scale = float(max_height) / float(disp_h)
                out_h = _even_dim(disp_h * scale)
                out_w = _even_dim(disp_w * scale)
            else:
                out_w = _even_dim(disp_w)
                out_h = _even_dim(disp_h)

            rate = in_v.average_rate or in_v.guessed_rate or Fraction(30, 1)
            if float(rate) <= 0:
                rate = Fraction(30, 1)

            in_a = in_container.streams.audio[0] if in_container.streams.audio else None

            with av.open(tmp_path, mode="w", format="mp4", options={"movflags": "faststart"}) as out_container:
                out_v = out_container.add_stream("libx264", rate=rate)
                out_v.width = out_w
                out_v.height = out_h
                out_v.pix_fmt = "yuv420p"
                out_v.options = {"preset": "veryfast", "crf": "23"}
                enc_tb = in_v.time_base if (in_v.time_base and float(in_v.time_base) > 0) else (Fraction(1, 1) / rate)
                out_v.time_base = enc_tb
                out_v.codec_context.time_base = enc_tb
                out_v.thread_count = 2

                out_a = None
                resampler = None
                if in_a is not None:
                    try:
                        a_rate = int(in_a.sample_rate or 44100)
                        out_a = out_container.add_stream("aac", rate=a_rate)
                        resampler = av.AudioResampler(format="fltp", layout="stereo", rate=a_rate)
                    except Exception as exc:
                        logger.debug("Skipping audio stream in proxy for %s: %s", src_path, exc)
                        out_a = None
                        resampler = None

                for packet in in_container.demux([s for s in (in_v, in_a) if s is not None]):
                    if stop_event is not None and stop_event.is_set():
                        raise InterruptedError("Proxy transcode cancelled")
                    if packet.stream.type == "video":
                        for frame in packet.decode():
                            if rotation:
                                rgb = apply_rotation(frame.to_ndarray(format="rgb24"), rotation)
                                out_frame = av.VideoFrame.from_ndarray(rgb, format="rgb24")
                                out_frame = out_frame.reformat(width=out_w, height=out_h, format="yuv420p")
                            else:
                                out_frame = frame.reformat(width=out_w, height=out_h, format="yuv420p")
                            if frame.pts is not None and in_v.time_base is not None and float(enc_tb) > 0:
                                out_frame.pts = int(round(frame.pts * float(in_v.time_base) / float(enc_tb)))
                            else:
                                out_frame.pts = frame.pts
                            for enc_pkt in out_v.encode(out_frame):
                                out_container.mux(enc_pkt)
                    elif packet.stream.type == "audio" and out_a is not None and resampler is not None:
                        try:
                            for a_frame in packet.decode():
                                for r_frame in resampler.resample(a_frame):
                                    for enc_pkt in out_a.encode(r_frame):
                                        out_container.mux(enc_pkt)
                        except Exception:
                            pass

                for enc_pkt in out_v.encode():
                    out_container.mux(enc_pkt)
                if out_a is not None:
                    try:
                        for enc_pkt in out_a.encode():
                            out_container.mux(enc_pkt)
                    except Exception:
                        pass

        os.replace(tmp_path, dst_path)
        return dst_path
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


class VideoIndexingManager:
    """Serialized CPU-budgeted video indexing & H.264 proxy transcoding manager."""

    def __init__(
        self,
        db,
        face_index,
        video_clip_index,
        clip_processor_getter: Callable,
        data_dir: str,
        save_indexes_cb: Callable[[], None],
        checkpoint_interval_sec: float = CHECKPOINT_INTERVAL_SEC,
        decode_threads: int = 1,
    ):
        self.db = db
        self.face_index = face_index
        self.video_clip_index = video_clip_index
        self._clip_processor_getter = clip_processor_getter
        self.data_dir = os.path.abspath(data_dir)
        self._save_indexes_cb = save_indexes_cb
        self.checkpoint_interval_sec = max(0.5, float(checkpoint_interval_sec))
        self.decode_threads = max(1, int(decode_threads))

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._queue_event = threading.Event()
        self._idle_event = threading.Event()
        self._idle_event.set()

        self._queue: deque[str] = deque()
        self._queued_set: set[str] = set()
        self._current_path: str | None = None
        self._current_video_id: int | None = None
        self._current_stage: str = "idle"
        self._current_progress: float = 0.0
        self._total_videos: int = 0
        self._completed_videos: int = 0
        self._failed_videos: int = 0

        self._proxy_queue: deque[int] = deque()
        self._proxy_queued_set: set[int] = set()
        self._proxy_event = threading.Event()
        self._proxy_jobs: dict[int, dict] = {}

        self._worker_thread = threading.Thread(
            target=self._worker_loop, name="snapsort-video-worker", daemon=True
        )
        self._proxy_thread = threading.Thread(
            target=self._proxy_loop, name="snapsort-video-proxy", daemon=True
        )
        self._worker_thread.start()
        self._proxy_thread.start()

    @property
    def is_indexing(self) -> bool:
        with self._lock:
            return self._current_path is not None or len(self._queue) > 0

    def enqueue_videos(self, paths: list[str]) -> int:
        added = 0
        with self._lock:
            if self._stop_event.is_set():
                return 0
            for raw_p in paths:
                p = os.path.realpath(raw_p)
                if p == self._current_path or p in self._queued_set:
                    continue
                self._queue.append(p)
                self._queued_set.add(p)
                self._total_videos += 1
                added += 1
            if added > 0:
                self._idle_event.clear()
                self._queue_event.set()
        return added

    def get_progress(self) -> dict:
        with self._lock:
            return {
                "is_indexing": self._current_path is not None or len(self._queue) > 0,
                "queued_videos": len(self._queue),
                "completed_videos": self._completed_videos,
                "failed_videos": self._failed_videos,
                "total_videos": self._total_videos,
                "current_video_id": self._current_video_id,
                "current_video_path": self._current_path,
                "current_stage": self._current_stage,
                "current_progress": round(self._current_progress, 4),
            }

    def wait_until_idle(self, timeout: float = 30.0) -> bool:
        return self._idle_event.wait(timeout=timeout)

    def enqueue_proxy(self, video_id: int) -> dict:
        vid = int(video_id)
        video = self.db.get_video(vid)
        if not video:
            return {"video_id": vid, "status": "not_found", "proxy_path": None}

        existing_proxy = video.get("proxy_path")
        if existing_proxy and os.path.exists(existing_proxy):
            status = {"video_id": vid, "status": "ready", "proxy_path": existing_proxy, "error": None}
            with self._lock:
                self._proxy_jobs[vid] = status
            return status

        with self._lock:
            if vid not in self._proxy_queued_set:
                self._proxy_queue.append(vid)
                self._proxy_queued_set.add(vid)
                self._proxy_jobs[vid] = {"video_id": vid, "status": "queued", "proxy_path": None, "error": None}
                self._proxy_event.set()
            return dict(self._proxy_jobs[vid])

    def get_proxy_status(self, video_id: int) -> dict:
        vid = int(video_id)
        video = self.db.get_video(vid)
        if video and video.get("proxy_path") and os.path.exists(video["proxy_path"]):
            return {"video_id": vid, "status": "ready", "proxy_path": video["proxy_path"], "error": None}
        with self._lock:
            if vid in self._proxy_jobs:
                return dict(self._proxy_jobs[vid])
        return {"video_id": vid, "status": "none", "proxy_path": None, "error": None}

    def shutdown(self, timeout: float = 10.0) -> None:
        self._stop_event.set()
        self._queue_event.set()
        self._proxy_event.set()
        deadline = time.monotonic() + max(0.5, float(timeout))
        for thr in (self._worker_thread, self._proxy_thread):
            rem = max(0.1, deadline - time.monotonic())
            if thr.is_alive():
                thr.join(timeout=rem)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            path: str | None = None
            with self._lock:
                if self._queue:
                    path = self._queue.popleft()
                    self._queued_set.discard(path)
                    self._current_path = path
                    self._current_video_id = None
                    self._current_stage = "probe"
                    self._current_progress = 0.0
                else:
                    self._idle_event.set()
                    self._queue_event.clear()

            if path is None:
                self._queue_event.wait(timeout=0.5)
                continue

            try:
                ok = self._index_single_video(path)
                with self._lock:
                    if ok:
                        self._completed_videos += 1
                    elif not self._stop_event.is_set():
                        self._failed_videos += 1
            except Exception as exc:
                logger.exception("Unexpected error indexing video %s: %s", path, exc)
                with self._lock:
                    if not self._stop_event.is_set():
                        self._failed_videos += 1
            finally:
                with self._lock:
                    self._current_path = None
                    self._current_video_id = None
                    self._current_stage = "idle"
                    self._current_progress = 0.0
                    if not self._queue:
                        self._idle_event.set()

    def _proxy_loop(self) -> None:
        while not self._stop_event.is_set():
            vid: int | None = None
            with self._lock:
                if self._proxy_queue:
                    vid = self._proxy_queue.popleft()
                    self._proxy_queued_set.discard(vid)
                    self._proxy_jobs[vid] = {"video_id": vid, "status": "transcoding", "proxy_path": None, "error": None}
                else:
                    self._proxy_event.clear()

            if vid is None:
                self._proxy_event.wait(timeout=0.5)
                continue

            video = self.db.get_video(vid)
            if not video or not os.path.exists(video["path"]):
                with self._lock:
                    self._proxy_jobs[vid] = {"video_id": vid, "status": "failed", "proxy_path": None, "error": "Source video missing"}
                continue

            dst_path = os.path.join(self.data_dir, "video_proxies", f"{vid}.mp4")
            try:
                self.db.upsert_video_job(vid, "proxy", "running", progress=0.0, checkpoint_sec=0.0)
                out_path = transcode_h264_proxy(
                    video["path"], dst_path, max_height=720, stop_event=self._stop_event
                )
                self.db.update_video_status(vid, status=video["status"], proxy_path=out_path)
                self.db.upsert_video_job(vid, "proxy", "done", progress=1.0, checkpoint_sec=0.0)
                with self._lock:
                    self._proxy_jobs[vid] = {"video_id": vid, "status": "ready", "proxy_path": out_path, "error": None}
            except InterruptedError:
                self.db.upsert_video_job(vid, "proxy", "paused", progress=0.0, checkpoint_sec=0.0)
                with self._lock:
                    self._proxy_jobs[vid] = {"video_id": vid, "status": "paused", "proxy_path": None, "error": None}
            except Exception as exc:
                logger.error("Proxy transcode failed for video %d: %s", vid, exc)
                self.db.upsert_video_job(vid, "proxy", "failed", progress=0.0, checkpoint_sec=0.0, error=str(exc))
                with self._lock:
                    self._proxy_jobs[vid] = {"video_id": vid, "status": "failed", "proxy_path": None, "error": str(exc)}

    def _index_single_video(self, path: str) -> bool:
        if not os.path.exists(path):
            logger.warning("Video disappeared before indexing: %s", path)
            return False

        fast_hash = compute_fast_hash(path)
        mtime = os.path.getmtime(path)
        meta = probe_video(path)

        existing_by_path = self.db.get_video_by_path(path)
        if existing_by_path is None:
            moved_from = self.db.get_video_by_hash(fast_hash)
            if moved_from and not os.path.exists(moved_from["path"]):
                self.db.update_video_path_and_mtime(moved_from["id"], path, mtime)
                existing_by_path = self.db.get_video(moved_from["id"])
                if (
                    existing_by_path
                    and existing_by_path["status"] in ("searchable", "complete")
                    and existing_by_path["vision_model_ver"] == VISION_MODEL_VER
                ):
                    return True

        prev_hash = existing_by_path["fast_hash"] if existing_by_path else None
        prev_model_ver = existing_by_path["vision_model_ver"] if existing_by_path else None
        prev_thumb = existing_by_path["thumb_path"] if existing_by_path else None

        video_id = self.db.upsert_video(
            path=path,
            fast_hash=fast_hash,
            mtime=mtime,
            duration=meta.duration,
            width=meta.width,
            height=meta.height,
            codec=meta.codec,
            rotation=meta.rotation,
            is_vfr=meta.is_vfr,
            has_audio=meta.has_audio,
            audio_offset=meta.audio_offset,
            status="probing",
        )
        with self._lock:
            self._current_video_id = video_id
            self._current_stage = "vision"

        self.db.upsert_video_job(video_id, "probe", "done", progress=1.0, checkpoint_sec=0.0)

        vision_job = self.db.get_video_job(video_id, "vision")
        start_sec = 0.0
        if (
            vision_job
            and vision_job["status"] in ("running", "paused", "failed")
            and float(vision_job["checkpoint_sec"]) > 0.0
            and prev_hash == fast_hash
            and prev_model_ver in (None, VISION_MODEL_VER)
        ):
            start_sec = float(vision_job["checkpoint_sec"])
            removed_kf_ids = self.db.clear_video_vision_data_after(video_id, start_sec)
            self.video_clip_index.remove_ids(removed_kf_ids)
        else:
            removed_kf_ids = self.db.clear_video_vision_data(video_id)
            self.video_clip_index.remove_ids(removed_kf_ids)

        settings = load_video_settings(self.data_dir)
        tiny_mode = bool(settings.get("tiny_faces_mode", False))
        long_side = 1280 if tiny_mode else 960
        min_face_px = 24 if tiny_mode else 32

        self.db.update_video_status(video_id, status="indexing", vision_model_ver=VISION_MODEL_VER)
        init_prog = min(0.99, start_sec / max(meta.duration, 1e-3)) if start_sec > 0 else 0.0
        self.db.upsert_video_job(video_id, "vision", "running", progress=init_prog, checkpoint_sec=start_sec)

        face_proc = VideoFaceProcessor(
            video_id, self.db, self.face_index, self.data_dir, min_face_px=min_face_px
        )
        scene_idx = VideoSceneIndexer(
            video_id, self.db, self.video_clip_index, self._clip_processor_getter(), self.data_dir
        )

        pending_cuts: list[float] = []
        last_checkpoint_t = start_sec
        last_t = start_sec
        duration_denom = max(float(meta.duration), 1e-3)

        try:
            for sample in decode_video_frames(
                path,
                target_fps=2.0,
                long_side=long_side,
                start_sec=start_sec,
                rotation=meta.rotation,
                decode_threads=self.decode_threads,
                cancel_event=self._stop_event,
                on_cut=pending_cuts.append,
            ):
                if self._stop_event.is_set():
                    break
                last_t = sample.t
                prog = min(0.99, max(0.0, last_t / duration_denom))
                with self._lock:
                    self._current_progress = prog

                if sample.want_face:
                    face_proc.process_frame(sample.t, sample.rgb, cut_before=sample.cut_before)
                if sample.want_clip:
                    scene_idx.process_frame(sample.t, sample.rgb)

                if (last_t - last_checkpoint_t) >= self.checkpoint_interval_sec:
                    if pending_cuts:
                        self.db.insert_video_cuts(video_id, pending_cuts)
                        pending_cuts.clear()
                    face_proc.finalize()
                    self._save_indexes_cb()
                    self.db.upsert_video_job(
                        video_id, "vision", "running", progress=prog, checkpoint_sec=last_t
                    )
                    last_checkpoint_t = last_t

            if self._stop_event.is_set():
                if pending_cuts:
                    self.db.insert_video_cuts(video_id, pending_cuts)
                    pending_cuts.clear()
                face_proc.finalize()
                self._save_indexes_cb()
                prog = min(0.99, max(0.0, last_t / duration_denom))
                self.db.upsert_video_job(
                    video_id, "vision", "paused", progress=prog, checkpoint_sec=last_t
                )
                self.db.update_video_status(
                    video_id,
                    status="paused",
                    vision_model_ver=VISION_MODEL_VER,
                    thumb_path=scene_idx.cover_thumb_path or prev_thumb,
                )
                return False

            if pending_cuts:
                self.db.insert_video_cuts(video_id, pending_cuts)
                pending_cuts.clear()
            face_proc.finalize()
            self._save_indexes_cb()

            cover_thumb = scene_idx.cover_thumb_path or prev_thumb
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self.db.update_video_status(
                video_id,
                status="searchable",
                error=None,
                vision_model_ver=VISION_MODEL_VER,
                thumb_path=cover_thumb,
                indexed_at=now_iso,
            )
            self.db.upsert_video_job(
                video_id, "vision", "done", progress=1.0, checkpoint_sec=meta.duration
            )
            return True
        except Exception as exc:
            logger.error("Video indexing failed for %s: %s", path, exc)
            prog = min(0.99, max(0.0, last_t / duration_denom))
            self.db.update_video_status(video_id, status="failed", error=str(exc))
            self.db.upsert_video_job(
                video_id,
                "vision",
                "failed",
                progress=prog,
                checkpoint_sec=last_checkpoint_t,
                error=str(exc),
            )
            return False
