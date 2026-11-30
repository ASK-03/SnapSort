import os
import sys
import tempfile
import unittest

import cv2
import numpy as np

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.dirname(_TESTS_DIR)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import db  # noqa: E402
import indexer  # noqa: E402
from video_faces import (  # noqa: E402
    FaceTrack,
    VideoFaceTracker,
    persist_closed_track,
    resolve_track_identity,
    score_face_quality,
)


def _dummy_face_row(x: float = 100, y: float = 100, w: float = 120, h: float = 120, score: float = 0.95, asym: float = 0.0) -> np.ndarray:
    re_x = x + w * 0.35
    le_x = x + w * 0.65
    eye_y = y + h * 0.38
    nose_x = x + w * (0.50 + asym)
    nose_y = y + h * 0.55
    return np.array(
        [x, y, w, h, re_x, eye_y, le_x, eye_y, nose_x, nose_y, x + w * 0.38, y + h * 0.75, x + w * 0.62, y + h * 0.75, score],
        dtype=np.float32,
    )


def _sharp_crop(luma: int = 130) -> np.ndarray:
    crop = np.full((112, 112, 3), luma, dtype=np.uint8)
    cv2.rectangle(crop, (20, 20), (92, 92), (min(255, luma + 60), max(0, luma - 50), luma), 3)
    cv2.circle(crop, (42, 46), 7, (20, 20, 20), -1)
    cv2.circle(crop, (70, 46), 7, (20, 20, 20), -1)
    return crop


class TestVideoFaces(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.database = db.Database(os.path.join(self.tmp.name, "faces.db"))
        self.face_idx = indexer.FaissIndex(os.path.join(self.tmp.name, "faces.index"))
        self.video_id = self.database.upsert_video(path="/tmp/test_faces.mp4", duration=30.0)

    def tearDown(self) -> None:
        self.database.close()
        self.tmp.cleanup()

    def test_quality_gate_rejects_dark_and_prefers_sharp_frontal(self) -> None:
        dark = np.full((112, 112, 3), 10, dtype=np.uint8)
        row = _dummy_face_row()
        self.assertIsNone(score_face_quality(dark, row, frame_w=960))

        sharp = _sharp_crop(130)
        blurry = cv2.GaussianBlur(sharp, (15, 15), 5.0)
        q_sharp = score_face_quality(sharp, _dummy_face_row(asym=0.0), frame_w=960)
        q_blur_turned = score_face_quality(blurry, _dummy_face_row(asym=0.25), frame_w=960)
        self.assertIsNotNone(q_sharp)
        self.assertIsNotNone(q_blur_turned)
        self.assertGreater(q_sharp, q_blur_turned)

    def test_tracker_continuity_cut_closure_and_crop_cap(self) -> None:
        tracker = VideoFaceTracker(max_missed=3)
        crop = _sharp_crop()
        # Continuous 14s track -> capped at 6 crops
        for step in range(28):
            t = step * 0.5
            x1 = 100.0 + step * 2.0
            closed = tracker.step(t, [((x1, 100.0, x1 + 100.0, 200.0), 0.7 + (step % 3) * 0.05, crop)])
            self.assertEqual(closed, [])

        # Shot cut closes immediately
        closed = tracker.step(14.5, [], cut_before=True)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].hit_count, 28)
        self.assertLessEqual(len(closed[0].kept_crops()), 6)
        self.assertGreaterEqual(len(closed[0].kept_crops()), 2)

        # Short track missing >3 samples closes
        tracker.step(15.0, [((50.0, 50.0, 150.0, 150.0), 0.8, crop)])
        for k in range(1, 5):
            closed = tracker.step(15.0 + k * 0.5, [])
        self.assertEqual(len(closed), 1)

    def test_identity_resolution_margin_and_new_cluster(self) -> None:
        v1 = np.zeros(128, dtype=np.float32)
        v1[0] = 1.0
        id1 = self.face_idx.add_vector(v1)
        self.database.ensure_face_exists(id1)

        crop = _sharp_crop()
        tr = FaceTrack(track_id=1, start_t=1.0, last_t=2.5, last_box=(0, 0, 100, 100))
        tr.add_sample(1.0, (0, 0, 100, 100), 0.8, crop)
        tr.add_sample(2.0, (0, 0, 100, 100), 0.8, crop)

        # Clear match to id1
        fid, score, _ = resolve_track_identity(tr, self.database, self.face_idx, embed_fn=lambda _: v1)
        self.assertEqual(fid, id1)
        self.assertGreater(score, 0.99)

        # Ambiguous match: second vector very close to query
        v2 = np.zeros(128, dtype=np.float32)
        v2[1] = 1.0
        id2 = self.face_idx.add_vector(v2)
        self.database.ensure_face_exists(id2)
        tie = np.zeros(128, dtype=np.float32)
        tie[0] = 0.71
        tie[1] = 0.704
        fid_tie, _, _ = resolve_track_identity(tr, self.database, self.face_idx, embed_fn=lambda _: tie)
        self.assertIsNone(fid_tie)

        # Orthogonal vector -> creates new cluster
        v3 = np.zeros(128, dtype=np.float32)
        v3[2] = 1.0
        fid_new, _, _ = resolve_track_identity(tr, self.database, self.face_idx, embed_fn=lambda _: v3)
        self.assertIsNotNone(fid_new)
        self.assertNotIn(fid_new, (id1, id2))

    def test_intervals_merge_faces_and_thumb_fallback(self) -> None:
        crop = _sharp_crop()
        self.database.ensure_face_exists(10)
        self.database.ensure_face_exists(11)

        t1 = FaceTrack(track_id=1, start_t=2.0, last_t=5.0, last_box=(0, 0, 80, 80))
        t1.add_sample(2.0, (0, 0, 80, 80), 0.85, crop)
        t1.add_sample(5.0, (0, 0, 80, 80), 0.85, crop)
        t2 = FaceTrack(track_id=2, start_t=7.5, last_t=10.0, last_box=(0, 0, 80, 80))
        t2.add_sample(7.5, (0, 0, 80, 80), 0.75, crop)
        t2.add_sample(10.0, (0, 0, 80, 80), 0.75, crop)
        t3 = FaceTrack(track_id=3, start_t=20.0, last_t=22.0, last_box=(0, 0, 80, 80))
        t3.add_sample(20.0, (0, 0, 80, 80), 0.90, crop)
        t3.add_sample(22.0, (0, 0, 80, 80), 0.90, crop)

        persist_closed_track(self.video_id, t1, 10, self.database, self.tmp.name)
        persist_closed_track(self.video_id, t2, 11, self.database, self.tmp.name)
        persist_closed_track(self.video_id, t3, 10, self.database, self.tmp.name)

        self.database.rebuild_person_intervals(self.video_id, merge_gap_sec=3.0)
        before = self.database.get_person_intervals_for_video(self.video_id)
        self.assertEqual(len(before), 3)

        # Merging 11 into 10 should merge [2.0, 5.5] and [7.5, 10.5] (gap 2.0 <= 3.0) into [2.0, 10.5]
        self.database.merge_faces(10, [11])
        after = self.database.get_person_intervals_for_video(self.video_id)
        self.assertEqual(len(after), 2)
        self.assertAlmostEqual(after[0]["start_sec"], 2.0)
        self.assertAlmostEqual(after[0]["end_sec"], 10.5)

        thumb = self.database.get_face_thumbnail(10)
        self.assertIsNotNone(thumb)
        self.assertTrue(os.path.exists(thumb))


if __name__ == "__main__":
    unittest.main()
