import os
import shutil
import sys
import tempfile
import unittest
import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient

from api import app
from clip_index import CLIPIndex
from db import Database
from video_search import (
    VideoSearchEngine,
    parse_video_query,
    ParsedVideoQuery,
)


class DummyClipProc:
    def __init__(self, dim=512):
        self.dim = dim

    def embed_text(self, text: str) -> np.ndarray:
        # Deterministic pseudo-embedding based on string hash
        np.random.seed(abs(hash(text)) % (2**31))
        vec = np.random.randn(self.dim).astype("float32")
        return vec / np.linalg.norm(vec)


class TestVideoSearchAndAPI(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "faces.db")
        self.index_path = os.path.join(self.temp_dir, "video_clip.index")
        self.db = Database(self.db_path)
        self.clip_idx = CLIPIndex(self.index_path)
        self.clip_proc = DummyClipProc()
        self.engine = VideoSearchEngine(self.db, self.clip_idx, lambda: self.clip_proc)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_query_parser(self):
        # Setup persons in DB
        self.db.ensure_face_exists(1)
        self.db.set_face_name(1, "Abhishek")
        self.db.ensure_face_exists(2)
        self.db.set_face_name(2, "Maya")
        self.db.add_person_alias(1, "Abhi")

        # 1. Person only
        q1 = parse_video_query("Abhishek", self.db)
        self.assertEqual(q1.mode, "person_only")
        self.assertIn(1, q1.person_ids)

        # 2. Scene only
        q2 = parse_video_query("sunset over snowy mountains", self.db)
        self.assertEqual(q2.mode, "scene_only")
        self.assertEqual(q2.person_ids, [])
        self.assertEqual(q2.scene_query, "sunset over snowy mountains")

        # 3. Person + Scene
        q3 = parse_video_query("Abhishek jumping into the water", self.db)
        self.assertEqual(q3.mode, "person_and_scene")
        self.assertIn(1, q3.person_ids)
        self.assertEqual(q3.scene_query, "jumping into the water")

        # 4. Alias matching
        q4 = parse_video_query("Abhi running in the park", self.db)
        self.assertEqual(q4.mode, "person_and_scene")
        self.assertIn(1, q4.person_ids)
        self.assertEqual(q4.scene_query, "running in the park")

        # 5. Boundary connectors stripped
        q5 = parse_video_query("Maya is dancing at a party", self.db)
        self.assertEqual(q5.mode, "person_and_scene")
        self.assertIn(2, q5.person_ids)
        self.assertEqual(q5.scene_query, "dancing at a party")

    def test_temporal_overlap_search(self):
        # Create person
        self.db.ensure_face_exists(1)
        self.db.set_face_name(1, "Abhishek")

        # Video 1: Abhishek appears [10.0, 30.0], jumping happens at 20.0
        v1_id = self.db.upsert_video(
            path=os.path.join(self.temp_dir, "v1.mp4"),
            duration=60.0,
            width=1920,
            height=1080,
            codec="h264",
            fast_hash="hash_v1",
        )
        self.db.replace_person_intervals(v1_id, [(1, 10.0, 30.0)])

        # Video 2: Abhishek appears [40.0, 50.0], jumping scene at 10.0 (NO TEMPORAL OVERLAP)
        v2_id = self.db.upsert_video(
            path=os.path.join(self.temp_dir, "v2.mp4"),
            duration=60.0,
            width=1920,
            height=1080,
            codec="h264",
            fast_hash="hash_v2",
        )
        self.db.replace_person_intervals(v2_id, [(1, 40.0, 50.0)])

        jump_vec = self.clip_proc.embed_text("jumping into the water")
        other_vec = self.clip_proc.embed_text("sitting quietly indoors")

        # Keyframe in v1 at 20.0 (inside Abhishek interval [10, 30])
        kf1_id = self.db.insert_video_keyframe(v1_id, 20.0, 18.0, 22.0)
        self.clip_idx.add(kf1_id, jump_vec)

        # Keyframe in v2 at 10.0 (OUTSIDE Abhishek interval [40, 50])
        kf2_id = self.db.insert_video_keyframe(v2_id, 10.0, 8.0, 12.0)
        self.clip_idx.add(kf2_id, jump_vec)

        # Keyframe in v2 at 45.0 (INSIDE Abhishek interval, but sitting quietly)
        kf3_id = self.db.insert_video_keyframe(v2_id, 45.0, 43.0, 47.0)
        self.clip_idx.add(kf3_id, other_vec)

        # Execute search for "Abhishek jumping into the water"
        res = self.engine.search("Abhishek jumping into the water")
        self.assertEqual(res["mode"], "person_and_scene")

        # Video 1 must match with top score because of true temporal overlap!
        matching_vids = [v["id"] for v in res["videos"]]
        self.assertIn(v1_id, matching_vids)

        v1_result = next(v for v in res["videos"] if v["id"] == v1_id)
        self.assertGreater(v1_result["score"], 0.90)
        self.assertTrue(len(v1_result["moments"]) > 0)
        moment = v1_result["moments"][0]
        # Moment must be strictly clamped within Abhishek's interval [10.0, 30.0]
        self.assertGreaterEqual(moment["start_sec"], 10.0)
        self.assertLessEqual(moment["end_sec"], 30.0)

        # Video 2 has jumping at 10.0, but Abhishek is only there at [40, 50].
        # It should NOT match jumping during Abhishek's presence!
        if v2_id in matching_vids:
            v2_result = next(v for v in res["videos"] if v["id"] == v2_id)
            self.assertLess(v2_result["score"], v1_result["score"])

    def test_timeline_builder(self):
        v_id = self.db.upsert_video(
            path=os.path.join(self.temp_dir, "clip.mp4"),
            duration=120.0,
            width=1280,
            height=720,
            codec="h264",
            fast_hash="hash_clip",
        )
        self.db.insert_video_cuts(v_id, [15.5, 45.0, 90.2])
        self.db.ensure_face_exists(1)
        self.db.set_face_name(1, "Abhishek")
        self.db.replace_person_intervals(v_id, [(1, 10.0, 25.0), (1, 50.0, 75.0)])

        tl = self.engine.build_video_timeline(v_id)
        self.assertEqual(tl["video"]["id"], v_id)
        self.assertEqual(tl["cuts"], [15.5, 45.0, 90.2])
        self.assertEqual(len(tl["people"]), 1)
        self.assertEqual(tl["people"][0]["name"], "Abhishek")
        self.assertEqual(len(tl["people"][0]["intervals"]), 2)

    def test_api_routes_and_streaming(self):
        # Create dummy video file
        vid_file = os.path.join(self.temp_dir, "test_stream.mp4")
        content = b"X" * 1024 * 100  # 100 KB dummy binary
        with open(vid_file, "wb") as f:
            f.write(content)

        # Create dummy thumb
        thumb_file = os.path.join(self.temp_dir, "thumb.jpg")
        with open(thumb_file, "wb") as f:
            f.write(b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"0" * 200)

        v_id = self.db.upsert_video(
            path=vid_file,
            duration=10.0,
            width=640,
            height=360,
            codec="h264",
            fast_hash="fast_hash_stream",
        )
        self.db.update_video_status(v_id, status="searchable", thumb_path=thumb_file)
        kf_id = self.db.insert_video_keyframe(v_id, 2.0, 0.0, 4.0, thumb_path=thumb_file)

        # Configure app state
        app.state.data_dir = self.temp_dir
        app.state.token = "test-token-1234"
        app.state.desktop_attached = False

        # Set mock controller
        class MockController:
            def __init__(self, db, engine):
                self.db = db
                self.video_search_engine = engine

        app.state.controller = MockController(self.db, self.engine)

        client = TestClient(app)
        headers = {"Authorization": "Bearer test-token-1234"}

        # 1. GET /api/videos
        r = client.get("/api/videos", headers=headers)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["videos"][0]["id"], v_id)

        # 2. GET /api/videos/{video_id}/timeline
        r = client.get(f"/api/videos/{v_id}/timeline", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["video"]["id"], v_id)

        # 3. GET /api/faces/{face_id}/aliases and POST
        r = client.post(f"/api/faces/1/aliases", json={"alias": "Chief"}, headers=headers)
        self.assertEqual(r.status_code, 200)
        r = client.get(f"/api/faces/1/aliases", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Chief", r.json()["aliases"])

        # 4. HTTP 206 Range request video streaming
        range_headers = {**headers, "Range": "bytes=0-1023"}
        r = client.get(f"/media/video/{v_id}", headers=range_headers)
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.headers.get("content-range"), "bytes 0-1023/102400")
        self.assertEqual(len(r.content), 1024)

        # 5. Video thumbnail
        r = client.get(f"/media/video-thumb/{kf_id}", headers=headers)
        self.assertEqual(r.status_code, 200)

        # 6. Video cover
        r = client.get(f"/media/video-cover/{v_id}", headers=headers)
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
