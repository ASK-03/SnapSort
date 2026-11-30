import os
import sys
import tempfile
import unittest

import numpy as np

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.dirname(_TESTS_DIR)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import db  # noqa: E402
from clip_index import CLIPIndex  # noqa: E402
from clip_processor import CLIPProcessor  # noqa: E402
from video_scenes import VideoSceneIndexer  # noqa: E402


class _FakeClip:
    def __init__(self, vectors: list[np.ndarray]):
        self._vectors = vectors
        self._i = 0

    def embed_rgb_array(self, rgb: np.ndarray) -> np.ndarray:
        vec = self._vectors[self._i]
        self._i += 1
        return vec


class TestVideoScenes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.database = db.Database(os.path.join(self.tmp.name, "faces.db"))
        self.video_idx = CLIPIndex(os.path.join(self.tmp.name, "video_clip.index"))
        self.photo_idx = CLIPIndex(os.path.join(self.tmp.name, "clip.index"))
        self.video_id = self.database.upsert_video(path="/tmp/scene_test.mp4", duration=20.0)

    def tearDown(self) -> None:
        self.database.close()
        self.tmp.cleanup()

    def test_clip_index_reconstruct_and_remove(self) -> None:
        v1 = np.zeros(512, dtype=np.float32)
        v1[0] = 1.0
        v2 = np.zeros(512, dtype=np.float32)
        v2[1] = 1.0
        self.video_idx.add(101, v1)
        self.video_idx.add(102, v2)

        ids, mat = self.video_idx.reconstruct_many([102, 999, 101])
        self.assertEqual(ids, [102, 101])
        self.assertEqual(mat.shape, (2, 512))
        self.assertAlmostEqual(float(mat[0, 1]), 1.0, places=5)

        removed = self.video_idx.remove_ids([101])
        self.assertEqual(removed, 1)
        self.assertEqual(self.video_idx.ntotal, 1)

    def test_scene_dedup_thumbnails_and_photo_isolation(self) -> None:
        v_a1 = np.zeros(512, dtype=np.float32)
        v_a1[0] = 1.0
        v_a2 = np.zeros(512, dtype=np.float32)
        v_a2[0] = 0.99
        v_a2[1] = 0.14  # cos ~ 0.99 >= 0.92 -> should dedup
        v_b = np.zeros(512, dtype=np.float32)
        v_b[2] = 1.0  # orthogonal -> new keyframe

        fake_clip = _FakeClip([v_a1, v_a2, v_b])
        indexer = VideoSceneIndexer(
            video_id=self.video_id,
            db=self.database,
            video_clip_index=self.video_idx,
            clip_processor=fake_clip,
            data_dir=self.tmp.name,
        )

        frame = np.full((360, 640, 3), 120, dtype=np.uint8)
        kf1 = indexer.process_frame(0.5, frame)
        kf2 = indexer.process_frame(5.5, frame)
        kf3 = indexer.process_frame(10.5, frame)

        self.assertIsNotNone(kf1)
        self.assertIsNone(kf2)
        self.assertIsNotNone(kf3)
        self.assertEqual(self.video_idx.ntotal, 2)
        self.assertEqual(self.photo_idx.ntotal, 0)

        kfs = self.database.get_video_keyframes(self.video_id)
        self.assertEqual(len(kfs), 2)
        self.assertAlmostEqual(kfs[0]["span_end"], 8.0)  # extended from 5.5 + 2.5
        self.assertTrue(os.path.exists(kfs[0]["thumb_path"]))

    def test_real_clip_embed_rgb_array(self) -> None:
        proc = CLIPProcessor()
        rgb = np.full((240, 320, 3), 128, dtype=np.uint8)
        vec = proc.embed_rgb_array(rgb)
        self.assertEqual(vec.shape, (512,))
        self.assertAlmostEqual(float(np.linalg.norm(vec)), 1.0, places=4)


if __name__ == "__main__":
    unittest.main()
