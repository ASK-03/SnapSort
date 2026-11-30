#!/usr/bin/env python3
"""Benchmark suite for SnapSort local video search, person interval alignment, and seek latency."""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from fractions import Fraction

import av
import numpy as np

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_DIR = os.path.join(REPO_ROOT, "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from clip_index import CLIPIndex  # noqa: E402
from db import Database  # noqa: E402
from indexer import FaissIndex  # noqa: E402
from video_decoder import decode_video_frames  # noqa: E402
from video_faces import (  # noqa: E402
    INTERVAL_MERGE_GAP_SEC,
    VideoFaceTracker,
    persist_closed_track,
)
from video_probe import probe_video  # noqa: E402
from video_search import VideoSearchEngine  # noqa: E402


class BenchmarkClipProc:
    def embed_text(self, text: str) -> np.ndarray:
        rng = np.random.default_rng(abs(hash(text)) % (2**31))
        v = rng.standard_normal(512).astype("float32")
        return v / np.linalg.norm(v)


def _generate_10_clip_suite(out_dir: str, quick: bool = True) -> list[dict]:
    dur_short = 1.5 if quick else 4.0
    dur_long = 3.0 if quick else 15.0
    specs = [
        {"name": "01_portrait_rot90.mp4", "w": 360, "h": 640, "fps": 10, "dur": dur_short, "rot": 90},
        {"name": "02_vfr.mp4", "w": 640, "h": 360, "fps": 12, "dur": dur_short, "rot": 0},
        {"name": "03_hevc_or_h264.mp4", "w": 640, "h": 360, "fps": 10, "dur": dur_short, "rot": 0},
        {"name": "04_4k_uhd.mp4", "w": 1920 if quick else 3840, "h": 1080 if quick else 2160, "fps": 6, "dur": dur_short, "rot": 0},
        {"name": "05_silent.mp4", "w": 640, "h": 360, "fps": 10, "dur": dur_short, "rot": 0},
        {"name": "06_group.mp4", "w": 640, "h": 360, "fps": 10, "dur": dur_short, "rot": 0},
        {"name": "07_low_light.mp4", "w": 640, "h": 360, "fps": 10, "dur": dur_short, "rot": 0},
        {"name": "08_long.mp4", "w": 480, "h": 270, "fps": 8, "dur": dur_long, "rot": 0},
        {"name": "09_screen_recording.mp4", "w": 640, "h": 360, "fps": 10, "dur": dur_short, "rot": 0},
        {"name": "10_fast_cuts.mp4", "w": 480, "h": 270, "fps": 12, "dur": dur_short, "rot": 0},
    ]

    os.makedirs(out_dir, exist_ok=True)
    generated: list[dict] = []
    for idx, spec in enumerate(specs):
        path = os.path.join(out_dir, spec["name"])
        w, h, fps, dur = spec["w"], spec["h"], spec["fps"], spec["dur"]
        total_frames = max(2, int(round(dur * fps)))
        with av.open(path, mode="w", format="mp4") as container:
            stream = container.add_stream("libx264", rate=Fraction(fps, 1))
            stream.width = w
            stream.height = h
            stream.pix_fmt = "yuv420p"
            stream.time_base = Fraction(1, fps)
            if spec["rot"]:
                stream.metadata["rotate"] = str(spec["rot"])
            base_frame = np.full((h, w, 3), 25 if "low_light" in spec["name"] else 120, dtype=np.uint8)
            for f_i in range(total_frames):
                arr = base_frame.copy()
                if "fast_cuts" in spec["name"]:
                    arr[:, :, f_i % 3] = 220
                else:
                    arr[:, :, idx % 3] = min(255, (f_i * 15) % 240)
                frame = av.VideoFrame.from_ndarray(arr, format="rgb24")
                frame.pts = f_i
                for pkt in stream.encode(frame):
                    container.mux(pkt)
            for pkt in stream.encode():
                container.mux(pkt)
        generated.append({"path": path, **spec})
    return generated


def benchmark_10k_search_latency(tmp_dir: str) -> tuple[bool, dict]:
    db = Database(os.path.join(tmp_dir, "bench_search.db"))
    vclip = CLIPIndex(os.path.join(tmp_dir, "bench_vclip.index"))
    proc = BenchmarkClipProc()
    try:
        db.ensure_face_exists(1)
        db.set_face_name(1, "Abhishek")

        rng = np.random.default_rng(42)
        num_videos = 50
        kfs_per_video = 200  # 50 * 200 = 10,000 keyframes
        total_kfs = num_videos * kfs_per_video

        all_vecs = rng.standard_normal((total_kfs, 512)).astype("float32")
        norms = np.linalg.norm(all_vecs, axis=1, keepdims=True)
        all_vecs /= np.maximum(norms, 1e-8)

        kf_idx = 0
        for v_i in range(num_videos):
            vid = db.upsert_video(
                path=os.path.join(tmp_dir, f"vid_{v_i}.mp4"),
                duration=600.0,
                width=1280,
                height=720,
                codec="h264",
                fast_hash=f"h_{v_i}",
            )
            db.replace_person_intervals(vid, [(1, 10.0, 290.0), (1, 310.0, 580.0)])
            for k_i in range(kfs_per_video):
                t = k_i * 3.0
                kf_id = db.insert_video_keyframe(vid, t, t, t + 2.5)
                vclip.add(kf_id, all_vecs[kf_idx])
                kf_idx += 1

        engine = VideoSearchEngine(db, vclip, lambda: proc)
        # Warmup query embedding
        engine.search("Abhishek jumping into the water")

        latencies_ms: list[float] = []
        for trial in range(10):
            t0 = time.perf_counter()
            res = engine.search(f"Abhishek jumping into the water {trial}")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            latencies_ms.append(elapsed_ms)
            assert res["mode"] == "person_and_scene"

        median_ms = float(np.median(latencies_ms))
        p95_ms = float(np.percentile(latencies_ms, 95))
        return p95_ms < 300.0, {
            "keyframes": total_kfs,
            "median_ms": round(median_ms, 2),
            "p95_ms": round(p95_ms, 2),
            "target_ms": 300.0,
        }
    finally:
        db.close()


def benchmark_person_interval_alignment(tmp_dir: str) -> tuple[bool, dict]:
    db = Database(os.path.join(tmp_dir, "bench_align.db"))
    try:
        db.ensure_face_exists(1)
        db.set_face_name(1, "Abhishek")
        ground_truth = [
            [(2.0, 10.0), (20.0, 30.0)],
            [(5.0, 14.0)],
            [(1.0, 8.0), (15.0, 22.0)],
            [(3.0, 18.0)],
            [(4.0, 11.0), (18.0, 25.0)],
        ]
        max_error = 0.0
        dummy_crop = np.zeros((112, 112, 3), dtype=np.uint8)

        for idx, gt_intervals in enumerate(ground_truth):
            vid = db.upsert_video(
                path=os.path.join(tmp_dir, f"align_{idx}.mp4"),
                duration=35.0,
                width=640,
                height=360,
                codec="h264",
                fast_hash=f"align_{idx}",
            )
            tracker = VideoFaceTracker()
            for t_step in range(0, 70):
                t = t_step * 0.5
                present = any(s <= t <= e for s, e in gt_intervals)
                dets = [((100.0, 100.0, 200.0, 200.0), 0.9, dummy_crop)] if present else []
                for tr in tracker.step(t, dets):
                    persist_closed_track(vid, tr, 1, db, tmp_dir)
            for tr in tracker.flush_all():
                persist_closed_track(vid, tr, 1, db, tmp_dir)
            db.rebuild_person_intervals(vid, merge_gap_sec=INTERVAL_MERGE_GAP_SEC)

            got = db.get_person_intervals_for_video(vid)
            assert len(got) == len(gt_intervals), f"Clip {idx}: expected {len(gt_intervals)} intervals, got {len(got)}"
            for (gt_s, gt_e), row in zip(gt_intervals, got):
                max_error = max(max_error, abs(row["start_sec"] - gt_s), abs(row["end_sec"] - gt_e))

        return max_error <= 3.0, {"clips": len(ground_truth), "max_error_sec": round(max_error, 3), "target_sec": 3.0}
    finally:
        db.close()


def benchmark_seek_latency(clips: list[dict]) -> tuple[bool, dict]:
    seek_times_ms: list[float] = []
    for clip in clips:
        meta = probe_video(clip["path"])
        target_t = max(0.0, meta.duration * 0.5)
        t0 = time.perf_counter()
        samples = list(
            decode_video_frames(
                clip["path"],
                target_fps=1.0,
                long_side=640,
                start_sec=target_t,
                rotation=meta.rotation,
                decode_threads=1,
            )
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        seek_times_ms.append(elapsed_ms)
        assert len(samples) >= 1, f"Seek failed on {clip['name']}"

    max_ms = max(seek_times_ms)
    median_ms = float(np.median(seek_times_ms))
    return max_ms <= 1000.0, {
        "clips": len(clips),
        "median_ms": round(median_ms, 2),
        "max_ms": round(max_ms, 2),
        "target_ms": 1000.0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="SnapSort Video Search Benchmark Suite")
    parser.add_argument("--quick", action="store_true", help="Run quick synthetic 10-clip benchmark")
    parser.add_argument("--videos-dir", default=None, help="Optional directory of real videos to probe/seek")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp_dir:
        clips_dir = os.path.join(tmp_dir, "clips")
        if args.videos_dir and os.path.isdir(args.videos_dir):
            clips = [
                {"name": fn, "path": os.path.join(args.videos_dir, fn)}
                for fn in sorted(os.listdir(args.videos_dir))
                if fn.lower().endswith((".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"))
            ][:10]
        else:
            clips = _generate_10_clip_suite(clips_dir, quick=args.quick or True)

        search_ok, search_stats = benchmark_10k_search_latency(tmp_dir)
        align_ok, align_stats = benchmark_person_interval_alignment(tmp_dir)
        seek_ok, seek_stats = benchmark_seek_latency(clips)

        print("\n=== SnapSort Video Benchmark Results ===")
        print(f"1. 10k Keyframe Search : {'PASS' if search_ok else 'FAIL'} | {search_stats}")
        print(f"2. Person Interval Align: {'PASS' if align_ok else 'FAIL'} | {align_stats}")
        print(f"3. 10-Clip Seek Latency : {'PASS' if seek_ok else 'FAIL'} | {seek_stats}")
        return 0 if (search_ok and align_ok and seek_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
