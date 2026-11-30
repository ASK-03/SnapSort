"""Keyframe scene embedding, cosine deduplication, thumbnailing, and video_clip.index updates."""

from __future__ import annotations

import os

import numpy as np
from PIL import Image

SCENE_DEDUP_COSINE = 0.92
KEYFRAME_SPAN_PAD = 2.5
THUMB_WIDTH = 256


class VideoSceneIndexer:
    """Indexes deduplicated video keyframes into SQLite and video_clip.index in memory."""

    def __init__(
        self,
        video_id: int,
        db,
        video_clip_index,
        clip_processor,
        data_dir: str,
        dedup_cosine: float = SCENE_DEDUP_COSINE,
    ):
        self.video_id = int(video_id)
        self.db = db
        self.video_clip_index = video_clip_index
        self.clip_processor = clip_processor
        self.data_dir = os.path.abspath(data_dir)
        self.dedup_cosine = float(dedup_cosine)

        self._last_vec: np.ndarray | None = None
        self._last_kf_id: int | None = None
        self.keyframe_count = 0
        self.cover_thumb_path: str | None = None

    def _save_thumb(self, kf_id: int, rgb: np.ndarray) -> str:
        thumb_dir = os.path.join(self.data_dir, "video_thumbs", str(self.video_id))
        os.makedirs(thumb_dir, exist_ok=True)
        out_path = os.path.join(thumb_dir, f"{kf_id}.jpg")
        img = Image.fromarray(rgb).convert("RGB")
        w, h = img.size
        if w > THUMB_WIDTH and w > 0:
            new_h = max(1, int(round(h * (THUMB_WIDTH / float(w)))))
            img = img.resize((THUMB_WIDTH, new_h), Image.Resampling.LANCZOS)
        tmp_path = f"{out_path}.tmp-{os.getpid()}"
        img.save(tmp_path, format="JPEG", quality=78)
        os.replace(tmp_path, out_path)
        return out_path

    def process_frame(self, t: float, rgb: np.ndarray) -> int | None:
        vec = np.asarray(self.clip_processor.embed_rgb_array(rgb), dtype="float32").ravel()
        norm = float(np.linalg.norm(vec))
        if norm > 0:
            vec = vec / norm

        if self._last_vec is not None and self._last_kf_id is not None:
            sim = float(np.dot(vec, self._last_vec))
            if sim >= self.dedup_cosine:
                self.db.extend_video_keyframe_span(self._last_kf_id, t + KEYFRAME_SPAN_PAD)
                return None

        kf_id = self.db.insert_video_keyframe(
            video_id=self.video_id,
            t=t,
            span_start=t,
            span_end=t + KEYFRAME_SPAN_PAD,
            thumb_path=None,
        )
        thumb_path = self._save_thumb(kf_id, rgb)
        self.db.update_video_keyframe_thumb(kf_id, thumb_path)
        self.video_clip_index.add(kf_id, vec)

        self._last_vec = vec
        self._last_kf_id = kf_id
        self.keyframe_count += 1

        if self.cover_thumb_path is None:
            self.cover_thumb_path = thumb_path
        elif float(np.mean(rgb)) >= 20.0 and self.keyframe_count == 2:
            # Prefer a non-dark frame if the very first keyframe was a fade-in from black
            self.cover_thumb_path = thumb_path

        return kf_id
