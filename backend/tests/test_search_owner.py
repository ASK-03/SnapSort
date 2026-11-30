import os
import sys
import tempfile
import unittest

import numpy as np
from fastapi.testclient import TestClient

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.dirname(_TESTS_DIR)
for _p in (_TESTS_DIR, _BACKEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import api  # noqa: E402
from clip_index import CLIPIndex  # noqa: E402
from controller import Controller  # noqa: E402
from db import Database  # noqa: E402
from mcp_test_helpers import StubClipProcessor, make_jpeg  # noqa: E402
from search_engine import SearchEngine  # noqa: E402


class TestImageSearchOwnerIdentity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.tmp.name, "data")
        self.models_dir = os.path.join(self.tmp.name, "models")
        self.photos_dir = os.path.join(self.tmp.name, "photos")
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.models_dir, exist_ok=True)
        os.makedirs(self.photos_dir, exist_ok=True)

        self.db = Database(os.path.join(self.data_dir, "faces.db"))
        self.clip_idx = CLIPIndex(os.path.join(self.data_dir, "clip.index"))
        self.stub_clip = StubClipProcessor()
        self.engine = SearchEngine(self.db, self.clip_idx, self.stub_clip)

        self.owner_beach = os.path.join(self.photos_dir, "owner_beach.jpg")
        self.owner_smiling = os.path.join(self.photos_dir, "owner_smiling.jpg")
        self.other_beach = os.path.join(self.photos_dir, "other_beach.jpg")
        for p in (self.owner_beach, self.owner_smiling, self.other_beach):
            make_jpeg(p)

        self.id_owner_beach = self.db.insert_image(self.owner_beach)
        self.id_owner_smiling = self.db.insert_image(self.owner_smiling)
        self.id_other_beach = self.db.insert_image(self.other_beach)

        self.db.insert_occurrences_batch([
            (self.owner_beach, 1, (0, 0, 10, 10)),
            (self.owner_smiling, 1, (0, 0, 10, 10)),
            (self.other_beach, 2, (0, 0, 10, 10)),
        ])
        self.db.set_face_name(1, "Abhishek")
        self.db.set_face_name(2, "Chandler")
        self.db.set_owner_aliases(1)

        # Anchor stub CLIP vectors along axis 0 ("beach") and axis 1 ("smiling")
        v_beach = np.zeros(512, dtype="float32")
        v_beach[0] = 1.0
        v_smile = np.zeros(512, dtype="float32")
        v_smile[1] = 1.0
        self.clip_idx.add(self.id_owner_beach, v_beach)
        self.clip_idx.add(self.id_owner_smiling, v_smile)
        self.clip_idx.add(self.id_other_beach, v_beach)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_owner_only_queries(self) -> None:
        for q in ("me", "my photos", "photos of me", "myself"):
            hits = [p for p, _ in self.engine.search(q, top_k=10)]
            self.assertEqual(set(hits), {self.owner_beach, self.owner_smiling}, f"Failed for {q!r}")
            self.assertNotIn(self.other_beach, hits)

    def test_owner_hybrid_query_boosts_owner(self) -> None:
        hits = self.engine.search("me smiling", top_k=10, min_score=0.20)
        paths = [p for p, _ in hits]
        self.assertIn(self.owner_smiling, paths)
        self.assertEqual(paths[0], self.owner_smiling)

    def test_short_alias_word_boundary(self) -> None:
        for q in ("men", "camera", "may"):
            names = self.engine._extract_and_resolve_names(q)
            self.assertEqual(names, {}, f"Unexpected alias match for {q!r}: {names}")

    def test_clear_owner_disables_me(self) -> None:
        self.db.set_owner_aliases(None)
        names = self.engine._extract_and_resolve_names("me")
        self.assertEqual(names, {})


class TestApiSearchPersonNameAlias(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.tmp.name, "data")
        self.models_dir = os.path.join(self.tmp.name, "models")
        self.photos_dir = os.path.join(self.tmp.name, "photos")
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.models_dir, exist_ok=True)
        os.makedirs(self.photos_dir, exist_ok=True)

        self._orig_controller = getattr(api.app.state, "controller", None)
        self._orig_data_dir = getattr(api.app.state, "data_dir", None)
        self._orig_token = getattr(api.app.state, "token", None)

        ctrl = Controller(data_dir=self.data_dir)
        ctrl._clip_proc = StubClipProcessor()
        api.app.state.controller = ctrl
        api.app.state.data_dir = self.data_dir
        api.app.state.token = "test-owner-token"
        api.app.state.desktop_attached = False
        self.client = TestClient(api.app)

    def tearDown(self) -> None:
        ctrl = getattr(api.app.state, "controller", None)
        if ctrl is not None:
            ctrl.shutdown()
        api.app.state.controller = self._orig_controller
        api.app.state.data_dir = self._orig_data_dir
        api.app.state.token = self._orig_token
        self.tmp.cleanup()

    def test_api_search_person_name_me(self) -> None:
        ctrl = api.controller()
        p_owner = os.path.join(self.photos_dir, "me_beach.jpg")
        p_other = os.path.join(self.photos_dir, "other_beach.jpg")
        make_jpeg(p_owner)
        make_jpeg(p_other)
        id_owner = ctrl.db.insert_image(p_owner)
        id_other = ctrl.db.insert_image(p_other)
        ctrl.db.insert_occurrences_batch([
            (p_owner, 1, (0, 0, 10, 10)),
            (p_other, 2, (0, 0, 10, 10)),
        ])
        ctrl.db.set_face_name(1, "Abhishek")
        ctrl.db.set_face_name(2, "Chandler")
        ctrl.db.set_owner_aliases(1)

        vec = np.zeros(512, dtype="float32")
        vec[0] = 1.0
        ctrl.clip_index.add(id_owner, vec)
        ctrl.clip_index.add(id_other, vec)
        ctrl.db.mark_clip_indexed(id_owner)
        ctrl.db.mark_clip_indexed(id_other)

        resp = self.client.get(
            "/api/search",
            params={"q": "beach", "person_name": "me", "include_meta": "true"},
            headers={"Authorization": "Bearer test-owner-token"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual([r["path"] for r in data["results"]], [p_owner])


if __name__ == "__main__":
    unittest.main()
