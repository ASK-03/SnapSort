import os
import sys
import tempfile
import time
import unittest
from fractions import Fraction
from unittest.mock import patch

import av
import numpy as np
from fastapi.testclient import TestClient

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.abspath(os.path.join(_TESTS_DIR, ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import api  # noqa: E402
from clip_index import CLIPIndex  # noqa: E402
from db import Database  # noqa: E402
from indexer import FaissIndex  # noqa: E402
from mcp_test_helpers import MODELS_DIR  # noqa: E402
from video_pipeline import VISION_MODEL_VER, VideoIndexingManager  # noqa: E402
from video_probe import probe_video  # noqa: E402
from video_search import VideoSearchEngine, parse_video_query  # noqa: E402


class DeterministicStubClip:
    def _vec_for_rgb(self, rgb: np.ndarray) -> np.ndarray:
        mean_rgb = rgb.mean(axis=(0, 1))
        vec = np.zeros(512, dtype="float32")
        vec[0] = float(mean_rgb[0]) + 1.0
        vec[1] = float(mean_rgb[1]) + 1.0
        vec[2] = float(mean_rgb[2]) + 1.0
        return vec / np.linalg.norm(vec)

    def embed_rgb_array(self, rgb: np.ndarray) -> np.ndarray:
        return self._vec_for_rgb(rgb)

    def embed_text(self, text: str) -> np.ndarray:
        vec = np.zeros(512, dtype="float32")
        if "blue" in text.lower() or "water" in text.lower():
            vec[2] = 1.0
        else:
            vec[0] = 1.0
        return vec


def make_synthetic_mp4(
    path: str,
    width: int = 320,
    height: int = 180,
    fps: int = 10,
    duration_sec: float = 4.0,
    scene_switch_sec: float | None = 2.0,
) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    total_frames = max(1, int(round(duration_sec * fps)))
    with av.open(path, mode="w", format="mp4") as container:
        stream = container.add_stream("libx264", rate=Fraction(fps, 1))
        stream.width = width
        stream.height = height
        stream.pix_fmt = "yuv420p"
        stream.time_base = Fraction(1, fps)
        for i in range(total_frames):
            t = i / float(fps)
            arr = np.zeros((height, width, 3), dtype=np.uint8)
            if scene_switch_sec is not None and t >= scene_switch_sec:
                arr[:, :, 2] = 220  # blue water scene
            else:
                arr[:, :, 0] = 220  # red opening scene
            frame = av.VideoFrame.from_ndarray(arr, format="rgb24")
            frame.pts = i
            for pkt in stream.encode(frame):
                container.mux(pkt)
        for pkt in stream.encode():
            container.mux(pkt)
    return path


class TestVideoPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.tmp.name, "data")
        self.media_dir = os.path.join(self.tmp.name, "media")
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.media_dir, exist_ok=True)
        self.db = Database(os.path.join(self.data_dir, "faces.db"))
        self.face_idx = FaissIndex(os.path.join(self.data_dir, "faces.index"))
        self.vclip_idx = CLIPIndex(os.path.join(self.data_dir, "video_clip.index"))
        self.stub_clip = DeterministicStubClip()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _save_all(self) -> None:
        self.face_idx.save()
        self.vclip_idx.save()

    def test_end_to_end_indexing_and_search(self):
        vid_path = make_synthetic_mp4(
            os.path.join(self.media_dir, "jump_clip.mp4"),
            duration_sec=4.0,
            scene_switch_sec=2.0,
        )
        mgr = VideoIndexingManager(
            self.db,
            self.face_idx,
            self.vclip_idx,
            lambda: self.stub_clip,
            self.data_dir,
            self._save_all,
            checkpoint_interval_sec=300.0,
        )
        try:
            self.assertEqual(mgr.enqueue_videos([vid_path]), 1)
            self.assertTrue(mgr.wait_until_idle(timeout=20.0))
            prog = mgr.get_progress()
            self.assertEqual(prog["completed_videos"], 1)
            self.assertEqual(prog["failed_videos"], 0)
        finally:
            mgr.shutdown()

        video = self.db.get_video_by_path(os.path.realpath(vid_path))
        self.assertIsNotNone(video)
        self.assertEqual(video["status"], "searchable")
        self.assertEqual(video["vision_model_ver"], VISION_MODEL_VER)
        self.assertTrue(video["thumb_path"] and os.path.exists(video["thumb_path"]))
        kfs = self.db.get_video_keyframes(video["id"])
        self.assertGreaterEqual(len(kfs), 2)
        self.assertEqual(self.vclip_idx.ntotal, len(kfs))

        engine = VideoSearchEngine(self.db, self.vclip_idx, lambda: self.stub_clip)
        res = engine.search("blue water")
        self.assertEqual(res["total_matches"], 1)
        self.assertEqual(res["videos"][0]["id"], video["id"])

    def test_checkpoint_pause_and_resume_no_duplicates(self):
        vid_path = make_synthetic_mp4(
            os.path.join(self.media_dir, "long_checkpoint.mp4"),
            duration_sec=8.0,
            fps=8,
            scene_switch_sec=4.0,
        )
        mgr1 = VideoIndexingManager(
            self.db,
            self.face_idx,
            self.vclip_idx,
            lambda: self.stub_clip,
            self.data_dir,
            self._save_all,
            checkpoint_interval_sec=1.5,
        )
        mgr1.enqueue_videos([vid_path])

        # Wait until at least one checkpoint is persisted, then shut down mid-video
        deadline = time.monotonic() + 15.0
        checkpointed = False
        while time.monotonic() < deadline:
            v = self.db.get_video_by_path(os.path.realpath(vid_path))
            if v:
                job = self.db.get_video_job(v["id"], "vision")
                if job and float(job["checkpoint_sec"]) >= 1.5:
                    checkpointed = True
                    break
            time.sleep(0.05)

        mgr1.shutdown(timeout=10.0)
        self.assertTrue(checkpointed, "Expected at least one checkpoint before shutdown")

        v_mid = self.db.get_video_by_path(os.path.realpath(vid_path))
        job_mid = self.db.get_video_job(v_mid["id"], "vision")
        self.assertEqual(job_mid["status"], "paused")
        self.assertGreater(float(job_mid["checkpoint_sec"]), 0.0)

        # Resume in a new manager
        mgr2 = VideoIndexingManager(
            self.db,
            self.face_idx,
            self.vclip_idx,
            lambda: self.stub_clip,
            self.data_dir,
            self._save_all,
            checkpoint_interval_sec=1.5,
        )
        try:
            mgr2.enqueue_videos([vid_path])
            self.assertTrue(mgr2.wait_until_idle(timeout=20.0))
        finally:
            mgr2.shutdown()

        v_done = self.db.get_video_by_path(os.path.realpath(vid_path))
        self.assertEqual(v_done["status"], "searchable")
        kfs = self.db.get_video_keyframes(v_done["id"])
        # Keyframes should be strictly ordered with no duplicate timestamps
        timestamps = [round(k["t"], 3) for k in kfs]
        self.assertEqual(timestamps, sorted(set(timestamps)))
        self.assertEqual(self.vclip_idx.ntotal, len(kfs))

    def test_api_scan_settings_owner_me_and_proxy_streaming(self):
        vid_path = make_synthetic_mp4(
            os.path.join(self.media_dir, "hd_clip.mp4"),
            width=1280,
            height=960,
            fps=10,
            duration_sec=2.0,
            scene_switch_sec=1.0,
        )
        token = "phase6-test-token"
        headers = {"Authorization": f"Bearer {token}"}
        with patch.dict(
            os.environ,
            {
                "SNAPSORT_DATA_DIR": self.data_dir,
                "SNAPSORT_MODELS_DIR": MODELS_DIR,
                "SNAPSORT_API_TOKEN": token,
                "SNAPSORT_INSTANCE_ID": "inst-phase6",
                "SNAPSORT_HEADLESS": "0",
            },
        ):
            with TestClient(api.app) as client:
                ctrl = api.controller()
                ctrl._clip_proc = self.stub_clip
                ctrl.db.ensure_face_exists(7)
                ctrl.db.set_face_name(7, "Abhishek")

                # Update video settings: tiny_faces_mode + owner_face_id -> "me" resolves to 7
                r_put = client.put(
                    "/api/settings/video",
                    json={"tiny_faces_mode": True, "owner_face_id": 7},
                    headers=headers,
                )
                self.assertEqual(r_put.status_code, 200)
                self.assertTrue(r_put.json()["tiny_faces_mode"])
                self.assertEqual(r_put.json()["owner_face_id"], 7)

                r_get = client.get("/api/settings/video", headers=headers)
                self.assertEqual(r_get.status_code, 200)
                self.assertEqual(r_get.json()["owner_face_id"], 7)

                parsed = parse_video_query("me jumping into the water", ctrl.db)
                self.assertEqual(parsed.mode, "person_and_scene")
                self.assertIn(7, parsed.person_ids)

                # Scan folder discovers video & exposes video_indexing on /api/progress
                r_scan = client.post(
                    "/api/scan",
                    json={"folder_path": self.media_dir},
                    headers=headers,
                )
                self.assertEqual(r_scan.status_code, 200)
                self.assertEqual(r_scan.json()["total_videos"], 1)
                self.assertTrue(ctrl.video_manager.wait_until_idle(timeout=20.0))

                r_prog = client.get("/api/progress", headers=headers)
                self.assertEqual(r_prog.status_code, 200)
                self.assertIn("video_indexing", r_prog.json())
                self.assertEqual(r_prog.json()["video_indexing"]["completed_videos"], 1)

                v_rec = ctrl.db.get_video_by_path(os.path.realpath(vid_path))
                self.assertIsNotNone(v_rec)
                vid_id = v_rec["id"]

                # Trigger 720p H.264 proxy transcoding
                r_proxy = client.post(f"/api/videos/{vid_id}/proxy", headers=headers)
                self.assertEqual(r_proxy.status_code, 200)
                deadline = time.monotonic() + 20.0
                proxy_status = r_proxy.json()
                while proxy_status["status"] in ("queued", "transcoding") and time.monotonic() < deadline:
                    time.sleep(0.1)
                    proxy_status = client.get(f"/api/videos/{vid_id}/proxy", headers=headers).json()
                self.assertEqual(proxy_status["status"], "ready")
                proxy_path = proxy_status["proxy_path"]
                self.assertTrue(proxy_path and os.path.exists(proxy_path))

                proxy_meta = probe_video(proxy_path)
                self.assertEqual(proxy_meta.codec, "h264")
                self.assertLessEqual(proxy_meta.height, 720)
                self.assertLess(abs(proxy_meta.duration - v_rec["duration"]), 0.25)

                # Verify Range 206 streaming on proxy=1
                r_stream = client.get(
                    f"/media/video/{vid_id}?proxy=1",
                    headers={**headers, "Range": "bytes=0-1023"},
                )
                self.assertEqual(r_stream.status_code, 206)
                self.assertEqual(len(r_stream.content), 1024)


if __name__ == "__main__":
    unittest.main()
