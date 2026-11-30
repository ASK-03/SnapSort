import base64
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from mcp_test_helpers import (  # noqa: E402
    MODELS_DIR,
    StdioMcpClient,
    StubClipProcessor,
    http_json,
    make_jpeg,
    shutdown_backend_from_runtime,
)

import api  # noqa: E402
from mcp_runtime import load_policy, read_runtime_info, save_policy  # noqa: E402


class TestMcpVideoIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.tmp.name, "data")
        self.approved_dir = os.path.join(self.tmp.name, "approved")
        self.outside_dir = os.path.join(self.tmp.name, "outside")
        for d in (self.data_dir, self.approved_dir, self.outside_dir):
            os.makedirs(d, exist_ok=True)
        self.token = "video-mcp-test-token"
        self.instance_id = "inst-video-mcp-001"

    def tearDown(self) -> None:
        shutdown_backend_from_runtime(self.data_dir)
        self.tmp.cleanup()

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def _seed_videos(self, ctrl, stub_clip: StubClipProcessor) -> dict[str, int | str]:
        approved_video = os.path.join(self.approved_dir, "goa_jump.mp4")
        outside_video = os.path.join(self.outside_dir, "secret_beach.mp4")
        for p in (approved_video, outside_video):
            with open(p, "wb") as fh:
                fh.write(b"0" * 4096)

        thumb_ok = os.path.join(self.data_dir, "video_thumbs", "kf_ok.jpg")
        thumb_out = os.path.join(self.data_dir, "video_thumbs", "kf_out.jpg")
        make_jpeg(thumb_ok, color=(30, 140, 220), size=(320, 180), with_exif=True)
        make_jpeg(thumb_out, color=(120, 40, 40), size=(320, 180), with_exif=True)

        ctrl.db.ensure_face_exists(1)
        ctrl.db.set_face_name(1, "Abhishek")

        v_ok_id = ctrl.db.upsert_video(
            path=approved_video,
            duration=90.0,
            width=1920,
            height=1080,
            codec="h264",
            fast_hash="hash_ok",
        )
        ctrl.db.update_video_status(v_ok_id, status="searchable", thumb_path=thumb_ok)
        ctrl.db.insert_video_cuts(v_ok_id, [12.0, 48.0])
        ctrl.db.replace_person_intervals(v_ok_id, [(1, 15.0, 35.0)])
        kf_ok_id = ctrl.db.insert_video_keyframe(v_ok_id, 20.5, 18.0, 23.0, thumb_path=thumb_ok)

        v_out_id = ctrl.db.upsert_video(
            path=outside_video,
            duration=60.0,
            width=1920,
            height=1080,
            codec="h264",
            fast_hash="hash_out",
        )
        ctrl.db.update_video_status(v_out_id, status="searchable", thumb_path=thumb_out)
        ctrl.db.replace_person_intervals(v_out_id, [(1, 5.0, 25.0)])
        kf_out_id = ctrl.db.insert_video_keyframe(v_out_id, 10.0, 8.0, 12.0, thumb_path=thumb_out)

        beach_vec = stub_clip.embed_text("beach")
        ctrl.video_clip_index.add(kf_ok_id, beach_vec)
        ctrl.video_clip_index.add(kf_out_id, beach_vec)

        return {
            "approved_video": approved_video,
            "outside_video": outside_video,
            "v_ok_id": v_ok_id,
            "v_out_id": v_out_id,
            "kf_ok_id": kf_ok_id,
            "kf_out_id": kf_out_id,
        }

    def test_policy_max_headless_scan_videos_defaults_and_bounds(self):
        default_pol = load_policy(self.data_dir)
        self.assertEqual(default_pol["max_headless_scan_videos"], 50)

        saved_low = save_policy(self.data_dir, {"max_headless_scan_videos": 0})
        self.assertEqual(saved_low["max_headless_scan_videos"], 1)

        saved_high = save_policy(self.data_dir, {"max_headless_scan_videos": 99999})
        self.assertEqual(saved_high["max_headless_scan_videos"], 10000)

        saved_ok = save_policy(self.data_dir, {"max_headless_scan_videos": 75})
        self.assertEqual(saved_ok["max_headless_scan_videos"], 75)

    def test_mcp_video_endpoints_security_and_previews(self):
        save_policy(
            self.data_dir,
            {
                "mcp_enabled": True,
                "headless_enabled": True,
                "allow_viewer_open": True,
                "allow_previews": False,
                "max_preview_images": 2,
                "approved_roots": [self.approved_dir],
            },
        )
        env_patch = patch.dict(
            os.environ,
            {
                "SNAPSORT_DATA_DIR": self.data_dir,
                "SNAPSORT_MODELS_DIR": MODELS_DIR,
                "SNAPSORT_API_TOKEN": self.token,
                "SNAPSORT_INSTANCE_ID": self.instance_id,
                "SNAPSORT_HEADLESS": "0",
            },
        )
        env_patch.start()
        try:
            with TestClient(api.app) as client:
                ctrl = api.controller()
                stub_clip = StubClipProcessor()
                ctrl._clip_proc = stub_clip
                seeded = self._seed_videos(ctrl, stub_clip)

                # Overview reports video counts + per-folder indexed_videos
                r_ov = client.get("/api/mcp/overview", headers=self._auth())
                self.assertEqual(r_ov.status_code, 200)
                ov = r_ov.json()
                self.assertEqual(ov["status"], "ok")
                self.assertEqual(ov["stats"]["videos"], 2)
                self.assertEqual(ov["stats"]["indexed_videos"], 2)
                self.assertEqual(ov["folders"][0]["indexed_videos"], 1)

                # search_videos hides outside video & validates folder
                r_search = client.get(
                    "/api/mcp/videos/search",
                    params={"q": "Abhishek beach"},
                    headers=self._auth(),
                )
                self.assertEqual(r_search.status_code, 200)
                s_data = r_search.json()
                self.assertEqual(s_data["total_matches"], 1)
                self.assertEqual(len(s_data["results"]), 1)
                self.assertEqual(s_data["results"][0]["video_id"], seeded["v_ok_id"])

                r_bad_folder = client.get(
                    "/api/mcp/videos/search",
                    params={"q": "beach", "folder": self.outside_dir},
                    headers=self._auth(),
                )
                self.assertEqual(r_bad_folder.status_code, 403)

                # get_person_videos filters to approved_roots
                r_pvid = client.get("/api/mcp/faces/1/videos", headers=self._auth())
                self.assertEqual(r_pvid.status_code, 200)
                pv_data = r_pvid.json()
                self.assertEqual(pv_data["total"], 1)
                self.assertEqual(pv_data["videos"][0]["video_id"], seeded["v_ok_id"])

                # get_video_timeline succeeds for approved, 403 for outside
                r_tl = client.get(
                    f"/api/mcp/videos/{seeded['v_ok_id']}/timeline",
                    params={"q": "Abhishek beach"},
                    headers=self._auth(),
                )
                self.assertEqual(r_tl.status_code, 200)
                tl = r_tl.json()
                self.assertEqual(tl["cuts"], [12.0, 48.0])
                self.assertEqual(len(tl["search_hits"]), 1)

                r_tl_out = client.get(
                    f"/api/mcp/videos/{seeded['v_out_id']}/timeline",
                    headers=self._auth(),
                )
                self.assertEqual(r_tl_out.status_code, 403)

                # Video preview denied when allow_previews=False
                r_prev_off = client.get(
                    "/api/mcp/video-preview",
                    params={"kf_id": seeded["kf_ok_id"]},
                    headers=self._auth(),
                )
                self.assertEqual(r_prev_off.status_code, 403)

                # Enable previews -> approved keyframe succeeds (EXIF stripped), outside 403, rate limit 429
                save_policy(
                    self.data_dir,
                    {
                        "mcp_enabled": True,
                        "headless_enabled": True,
                        "allow_viewer_open": True,
                        "allow_previews": True,
                        "max_preview_images": 2,
                        "approved_roots": [self.approved_dir],
                    },
                )
                r_prev_out = client.get(
                    "/api/mcp/video-preview",
                    params={"kf_id": seeded["kf_out_id"]},
                    headers=self._auth(),
                )
                self.assertEqual(r_prev_out.status_code, 403)

                r_prev_1 = client.get(
                    "/api/mcp/video-preview",
                    params={"kf_id": seeded["kf_ok_id"], "max_size": 256},
                    headers=self._auth(),
                )
                self.assertEqual(r_prev_1.status_code, 200)
                with Image.open(io.BytesIO(r_prev_1.content)) as im:
                    self.assertEqual(len(im.getexif()), 0)

                # Third call within 60s hits max_preview_images=2 -> 429
                r_prev_3 = client.get(
                    "/api/mcp/video-preview",
                    params={"video_id": seeded["v_ok_id"], "timestamp_sec": 20.5},
                    headers=self._auth(),
                )
                self.assertEqual(r_prev_3.status_code, 429)

                # open_in_viewer supports timestamp_sec and items, rejects negative timestamp and outside video
                r_open_neg = client.post(
                    "/api/mcp/viewer/open",
                    json={"paths": [seeded["approved_video"]], "timestamp_sec": -1.0},
                    headers=self._auth(),
                )
                self.assertEqual(r_open_neg.status_code, 400)

                r_open_out = client.post(
                    "/api/mcp/viewer/open",
                    json={"paths": [seeded["outside_video"]], "timestamp_sec": 5.0},
                    headers=self._auth(),
                )
                self.assertEqual(r_open_out.status_code, 403)

                r_open_ok = client.post(
                    "/api/mcp/viewer/open",
                    json={
                        "items": [{"path": seeded["approved_video"], "timestamp_sec": 20.5}],
                        "query": "Abhishek beach",
                    },
                    headers=self._auth(),
                )
                self.assertEqual(r_open_ok.status_code, 200)
                open_data = r_open_ok.json()
                self.assertEqual(open_data["timestamp_sec"], 20.5)
                self.assertEqual(open_data["items"][0]["media_type"], "video")
                self.assertEqual(open_data["items"][0]["video_id"], seeded["v_ok_id"])

                r_pend = client.get("/api/client/viewer/pending", headers=self._auth())
                self.assertEqual(r_pend.status_code, 200)
                pend_req = r_pend.json()["request"]
                self.assertEqual(pend_req["timestamp_sec"], 20.5)
                self.assertEqual(pend_req["items"][0]["timestamp_sec"], 20.5)
        finally:
            env_patch.stop()

    def test_stdio_mcp_video_tools_e2e(self):
        save_policy(
            self.data_dir,
            {
                "mcp_enabled": True,
                "headless_enabled": True,
                "allow_viewer_open": True,
                "allow_previews": True,
                "max_preview_images": 5,
                "approved_roots": [self.approved_dir],
            },
        )
        with StdioMcpClient(self.data_dir, MODELS_DIR, idle_timeout=60) as client:
            init_resp = client.initialize()
            instructions = init_resp["result"]["instructions"]
            self.assertIn("search_videos", instructions)
            self.assertIn("get_video_keyframe_preview", instructions)

            tools = {t["name"]: t for t in client.list_tools()}
            for tool_name in (
                "search_videos",
                "get_person_videos",
                "get_video_timeline",
                "get_video_keyframe_preview",
            ):
                self.assertIn(tool_name, tools)
                self.assertTrue(tools[tool_name]["annotations"]["readOnlyHint"])
                self.assertFalse(tools[tool_name]["annotations"]["destructiveHint"])

            # Spawn/ensure backend via get_library_overview, then seed video DB directly
            r_ov = client.call_tool("get_library_overview")
            self.assertFalse(r_ov["isError"], r_ov)
            info = read_runtime_info(self.data_dir)
            self.assertIsNotNone(info)

            # Seed directly into the shared SQLite + video_clip.index while testing get_person_videos & timeline
            from clip_index import CLIPIndex
            from db import Database

            db = Database(os.path.join(self.data_dir, "faces.db"))
            v_clip = CLIPIndex(os.path.join(self.data_dir, "video_clip.index"))
            try:
                vid_path = os.path.join(self.approved_dir, "stdio_clip.mp4")
                with open(vid_path, "wb") as fh:
                    fh.write(b"1" * 2048)
                thumb_path = os.path.join(self.data_dir, "video_thumbs", "stdio_kf.jpg")
                make_jpeg(thumb_path, color=(10, 200, 100), size=(240, 160), with_exif=True)
                db.ensure_face_exists(1)
                db.set_face_name(1, "Abhishek")
                vid_id = db.upsert_video(
                    path=vid_path,
                    duration=45.0,
                    width=1280,
                    height=720,
                    codec="h264",
                    fast_hash="hash_stdio",
                )
                db.update_video_status(vid_id, status="searchable", thumb_path=thumb_path)
                db.replace_person_intervals(vid_id, [(1, 5.0, 20.0)])
                kf_id = db.insert_video_keyframe(vid_id, 12.5, 10.0, 15.0, thumb_path=thumb_path)
                vec = np.zeros(512, dtype="float32")
                vec[0] = 1.0
                v_clip.add(kf_id, vec)
                v_clip.save()
            finally:
                db.close()

            # get_person_videos
            r_pv = client.call_tool("get_person_videos", {"person_id": 1})
            self.assertFalse(r_pv["isError"], r_pv)
            pv_data = json.loads(r_pv["content"][0]["text"])
            self.assertEqual(pv_data["total"], 1)
            self.assertEqual(pv_data["videos"][0]["video_id"], vid_id)

            # get_video_timeline
            r_tl = client.call_tool("get_video_timeline", {"video_id": vid_id})
            self.assertFalse(r_tl["isError"], r_tl)
            tl_data = json.loads(r_tl["content"][0]["text"])
            self.assertEqual(tl_data["video"]["id"], vid_id)

            # get_video_keyframe_preview rejects without user_confirmed_preview=true
            r_prev_deny = client.call_tool("get_video_keyframe_preview", {"kf_id": kf_id, "user_confirmed_preview": False})
            self.assertTrue(r_prev_deny["isError"])

            r_prev_ok = client.call_tool(
                "get_video_keyframe_preview",
                {"kf_id": kf_id, "user_confirmed_preview": True, "max_size": 256},
            )
            self.assertFalse(r_prev_ok["isError"], r_prev_ok)
            img_item = r_prev_ok["content"][0]
            self.assertEqual(img_item["type"], "image")
            raw_bytes = base64.b64decode(img_item["data"])
            with Image.open(io.BytesIO(raw_bytes)) as im:
                self.assertEqual(len(im.getexif()), 0)

            # Attach desktop and call open_in_viewer with timestamp_sec
            _, attach_resp = http_json(
                int(info["port"]),
                str(info["token"]),
                "POST",
                "/api/client/attach",
                {"desktop_pid": os.getpid()},
            )
            self.assertEqual(attach_resp["mode"], "desktop")

            r_open = client.call_tool(
                "open_in_viewer",
                {"paths": [vid_path], "timestamp_sec": 12.5, "query": "Abhishek"},
            )
            self.assertFalse(r_open["isError"], r_open)
            open_res = json.loads(r_open["content"][0]["text"])
            self.assertEqual(open_res["status"], "opened")
            self.assertEqual(open_res["timestamp_sec"], 12.5)


if __name__ == "__main__":
    unittest.main()
