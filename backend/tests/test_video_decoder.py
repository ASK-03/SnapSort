import os
import struct
import subprocess
import sys
import tempfile
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.dirname(_TESTS_DIR)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import db  # noqa: E402
from video_decoder import apply_rotation, decode_video_frames  # noqa: E402
from video_probe import _rotation_from_display_matrix, compute_fast_hash, probe_video  # noqa: E402


def _run_ffmpeg(args: list[str]) -> None:
    subprocess.run(
        ["ffmpeg", "-y", *args],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class TestVideoDecoderAndSchema(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "faces.db")
        self.database = db.Database(self.db_path)

    def tearDown(self) -> None:
        self.database.close()
        self.tmp.cleanup()

    def test_landscape_cfr_probe_and_pts_sampling(self) -> None:
        clip = os.path.join(self.tmp.name, "cfr.mp4")
        _run_ffmpeg([
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=4",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", clip,
        ])

        meta = probe_video(clip)
        self.assertGreaterEqual(meta.duration, 3.8)
        self.assertEqual(meta.width, 640)
        self.assertEqual(meta.height, 360)
        self.assertFalse(meta.has_audio)
        self.assertEqual(meta.rotation, 0)

        fhash = compute_fast_hash(clip)
        self.assertEqual(len(fhash), 64)

        samples = list(decode_video_frames(clip, target_fps=2.0, long_side=320, rotation=meta.rotation))
        self.assertGreaterEqual(len(samples), 7)
        self.assertLessEqual(len(samples), 9)
        for i in range(1, len(samples)):
            self.assertGreater(samples[i].t, samples[i - 1].t)
            self.assertAlmostEqual(samples[i].t - samples[i - 1].t, 0.5, delta=0.15)
        self.assertEqual(samples[0].rgb.shape[:2], (180, 320))
        self.assertTrue(all(s.want_face for s in samples))

    def test_portrait_rotation_handling(self) -> None:
        clip = os.path.join(self.tmp.name, "portrait.mp4")
        _run_ffmpeg([
            "-display_rotation", "90",
            "-f", "lavfi", "-i", "color=c=teal:s=320x240:d=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", clip,
        ])
        meta = probe_video(clip)
        samples = list(decode_video_frames(clip, target_fps=2.0, long_side=960, rotation=meta.rotation))
        self.assertGreaterEqual(len(samples), 3)
        h, w = samples[0].rgb.shape[:2]
        self.assertGreater(h, w)

        # Also verify explicit rotation helper when metadata carries 90 deg
        import numpy as np
        arr = np.zeros((240, 320, 3), dtype=np.uint8)
        rot = apply_rotation(arr, 90)
        self.assertEqual(rot.shape[:2], (320, 240))

    def test_two_shot_cut_detection_and_want_clip(self) -> None:
        p1 = os.path.join(self.tmp.name, "part1.mp4")
        p2 = os.path.join(self.tmp.name, "part2.mp4")
        merged = os.path.join(self.tmp.name, "two_shot.mp4")
        _run_ffmpeg([
            "-f", "lavfi", "-i", "color=c=black:s=320x180:d=3:r=24",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", p1,
        ])
        _run_ffmpeg([
            "-f", "lavfi", "-i", "color=c=white:s=320x180:d=3:r=24",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", p2,
        ])
        _run_ffmpeg([
            "-i", p1, "-i", p2,
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", merged,
        ])

        cuts: list[float] = []
        samples = list(decode_video_frames(merged, target_fps=2.0, on_cut=cuts.append))
        self.assertTrue(any(abs(c - 3.0) <= 0.6 for c in cuts), f"Expected cut near 3.0s, got {cuts}")
        self.assertTrue(any(s.want_clip and s.t >= 3.4 for s in samples))

    def test_video_db_crud_and_stats(self) -> None:
        vid = self.database.upsert_video(
            path="/tmp/demo_video.mp4",
            fast_hash="abc123",
            mtime=100.0,
            duration=42.5,
            width=1920,
            height=1080,
            codec="h264",
            rotation=0,
            is_vfr=False,
            has_audio=True,
            audio_offset=0.02,
            status="queued",
        )
        self.assertGreater(vid, 0)
        self.assertEqual(self.database.get_video_by_hash("abc123")["id"], vid)

        self.database.insert_video_cuts(vid, [2.5, 10.0])
        self.assertEqual(self.database.get_video_cuts(vid), [2.5, 10.0])

        self.database.upsert_video_job(vid, "vision", "running", progress=0.5, checkpoint_sec=20.0)
        job = self.database.get_video_job(vid, "vision")
        self.assertEqual(job["checkpoint_sec"], 20.0)

        self.database.update_video_status(vid, "searchable")
        stats = self.database.get_stats()
        self.assertEqual(stats["videos"], 1)
        self.assertEqual(stats["indexed_videos"], 1)

        self.database.clear_video_vision_data(vid)
        self.assertEqual(self.database.get_video_cuts(vid), [])

    def test_rotation_from_display_matrix(self) -> None:
        cases = [
            ((65536, 0, 0, 0, 65536, 0, 0, 0, 1073741824), 0),
            ((0, 65536, 0, -65536, 0, 0, 0, 0, 1073741824), 90),
            ((-65536, 0, 0, 0, -65536, 0, 0, 0, 1073741824), 180),
            ((0, -65536, 0, 65536, 0, 0, 0, 0, 1073741824), 270),
        ]
        for matrix, expected in cases:
            raw = struct.pack("<9i", *matrix)
            self.assertEqual(_rotation_from_display_matrix(raw), expected)


if __name__ == "__main__":
    unittest.main()
