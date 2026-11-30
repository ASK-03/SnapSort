"""Video face detection, quality gating, Hungarian tracking, per-track SFace embedding, and interval building."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Callable

import cv2
import numpy as np
from scipy.optimize import linear_sum_assignment

from face_processing import align_face_crop, detect_faces_raw, embed_aligned_crop

logger = logging.getLogger(__name__)

MIN_LUMINANCE = 35.0
MAX_LUMINANCE = 245.0
QUALITY_WEIGHTS = (0.4, 0.3, 0.2, 0.1)  # sharpness, frontal, det_score, size
TRACK_IOU_THRESH = 0.30
TRACK_CENTER_RATIO = 0.50
TRACK_MAX_MISSED = 3
MATCH_COSINE_THRESHOLD = 0.363
MATCH_MARGIN = 0.03
NEW_CLUSTER_MIN_HITS = 2
NEW_CLUSTER_MIN_QUALITY = 0.25
INTERVAL_MERGE_GAP_SEC = 3.0
FACE_MODEL_VER = "yunet-2023mar+sface-2021dec"


def score_face_quality(
    aligned_bgr: np.ndarray,
    face_row: np.ndarray,
    frame_w: int,
) -> float | None:
    """
    Compute composite face quality score Q in [0, 1], or None if crop is too dark/bright.
    face_row follows YuNet format: [x, y, w, h, re_x, re_y, le_x, le_y, nose_x, nose_y, rm_x, rm_y, lm_x, lm_y, score].
    """
    gray = cv2.cvtColor(aligned_bgr, cv2.COLOR_BGR2GRAY)
    mean_luma = float(np.mean(gray))
    if mean_luma < MIN_LUMINANCE or mean_luma > MAX_LUMINANCE:
        return None

    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    sharpness = min(1.0, lap_var / 300.0)

    # Frontal pose from eye-nose symmetry & eye roll
    re_x, re_y = float(face_row[4]), float(face_row[5])
    le_x, le_y = float(face_row[6]), float(face_row[7])
    nose_x = float(face_row[8])
    eye_dx = abs(le_x - re_x)
    if eye_dx > 1e-3:
        mid_x = 0.5 * (re_x + le_x)
        yaw_asym = abs(nose_x - mid_x) / (0.5 * eye_dx)
        roll_ratio = abs(le_y - re_y) / eye_dx
        frontal = max(0.0, 1.0 - 0.6 * min(1.5, yaw_asym) - 0.4 * min(1.0, roll_ratio))
    else:
        frontal = 0.2

    det_score = max(0.0, min(1.0, float(face_row[14]) if len(face_row) > 14 else 0.85))
    fw = max(1.0, float(face_row[2]))
    size_score = min(1.0, fw / max(120.0, 0.15 * float(max(1, frame_w))))

    w_sharp, w_front, w_det, w_size = QUALITY_WEIGHTS
    q = w_sharp * sharpness + w_front * frontal + w_det * det_score + w_size * size_score
    return float(max(0.0, min(1.0, q)))


@dataclass
class FaceCropSample:
    t: float
    quality: float
    aligned_bgr: np.ndarray


@dataclass
class FaceTrack:
    track_id: int
    start_t: float
    last_t: float
    last_box: tuple[float, float, float, float]  # (x1, y1, x2, y2)
    missed: int = 0
    hit_count: int = 0
    best_quality: float = 0.0
    best_t: float = 0.0
    best_crop: np.ndarray | None = None
    top_crops: list[FaceCropSample] = field(default_factory=list)
    window_crops: dict[int, FaceCropSample] = field(default_factory=dict)

    def add_sample(self, t: float, box: tuple[float, float, float, float], quality: float, aligned_bgr: np.ndarray) -> None:
        self.last_t = t
        self.last_box = box
        self.missed = 0
        self.hit_count += 1

        if quality > self.best_quality or self.best_crop is None:
            self.best_quality = quality
            self.best_t = t
            self.best_crop = aligned_bgr

        sample = FaceCropSample(t=t, quality=quality, aligned_bgr=aligned_bgr)
        self.top_crops.append(sample)
        self.top_crops.sort(key=lambda s: s.quality, reverse=True)
        if len(self.top_crops) > 3:
            self.top_crops = self.top_crops[:3]

        bucket = int(max(0.0, t - self.start_t) // 10.0)
        prev = self.window_crops.get(bucket)
        if prev is None or quality > prev.quality:
            self.window_crops[bucket] = sample

    def kept_crops(self) -> list[FaceCropSample]:
        if (self.last_t - self.start_t) <= 10.0:
            return list(self.top_crops)
        combined = list(self.top_crops)
        seen_t = {round(s.t, 4) for s in combined}
        for b in sorted(self.window_crops):
            s = self.window_crops[b]
            if round(s.t, 4) not in seen_t:
                combined.append(s)
                seen_t.add(round(s.t, 4))
            if len(combined) >= 6:
                break
        return combined[:6]


def _box_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union > 0.0 else 0.0


def _center_dist(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ax = 0.5 * (a[0] + a[2])
    ay = 0.5 * (a[1] + a[3])
    bx = 0.5 * (b[0] + b[2])
    by = 0.5 * (b[1] + b[3])
    return float(np.hypot(ax - bx, ay - by))


class VideoFaceTracker:
    """Hungarian-assignment tracker over 2 FPS video samples."""

    def __init__(self, max_missed: int = TRACK_MAX_MISSED):
        self.max_missed = int(max_missed)
        self._next_id = 1
        self._open_tracks: list[FaceTrack] = []

    def step(
        self,
        t: float,
        detections: list[tuple[tuple[float, float, float, float], float, np.ndarray]],
        cut_before: bool = False,
    ) -> list[FaceTrack]:
        """
        Update tracker with detections [(box, quality, aligned_bgr), ...] at timestamp t.
        Returns list of tracks closed on this step.
        """
        closed: list[FaceTrack] = []
        if cut_before and self._open_tracks:
            closed.extend(self._open_tracks)
            self._open_tracks = []

        if not self._open_tracks:
            for box, q, crop in detections:
                tr = FaceTrack(track_id=self._next_id, start_t=t, last_t=t, last_box=box)
                self._next_id += 1
                tr.add_sample(t, box, q, crop)
                self._open_tracks.append(tr)
            return closed

        if not detections:
            remaining: list[FaceTrack] = []
            for tr in self._open_tracks:
                tr.missed += 1
                if tr.missed > self.max_missed:
                    closed.append(tr)
                else:
                    remaining.append(tr)
            self._open_tracks = remaining
            return closed

        n_tr = len(self._open_tracks)
        n_det = len(detections)
        cost = np.full((n_tr, n_det), 1e6, dtype=np.float64)
        valid = np.zeros((n_tr, n_det), dtype=bool)

        for i, tr in enumerate(self._open_tracks):
            tr_w = max(1.0, tr.last_box[2] - tr.last_box[0])
            for j, (box, _, _) in enumerate(detections):
                iou = _box_iou(tr.last_box, box)
                cdist = _center_dist(tr.last_box, box)
                if iou >= TRACK_IOU_THRESH or cdist <= TRACK_CENTER_RATIO * tr_w:
                    valid[i, j] = True
                    cost[i, j] = (1.0 - iou) + 0.1 * (cdist / tr_w)

        row_ind, col_ind = linear_sum_assignment(cost)
        matched_tracks: set[int] = set()
        matched_dets: set[int] = set()

        for r, c in zip(row_ind, col_ind):
            if valid[r, c]:
                matched_tracks.add(r)
                matched_dets.add(c)
                box, q, crop = detections[c]
                self._open_tracks[r].add_sample(t, box, q, crop)

        remaining = []
        for idx, tr in enumerate(self._open_tracks):
            if idx in matched_tracks:
                remaining.append(tr)
            else:
                tr.missed += 1
                if tr.missed > self.max_missed:
                    closed.append(tr)
                else:
                    remaining.append(tr)
        self._open_tracks = remaining

        for j, (box, q, crop) in enumerate(detections):
            if j not in matched_dets:
                tr = FaceTrack(track_id=self._next_id, start_t=t, last_t=t, last_box=box)
                self._next_id += 1
                tr.add_sample(t, box, q, crop)
                self._open_tracks.append(tr)

        return closed

    def flush_all(self) -> list[FaceTrack]:
        closed = list(self._open_tracks)
        self._open_tracks = []
        return closed


def resolve_track_identity(
    track: FaceTrack,
    db,
    face_index,
    embed_fn: Callable[[np.ndarray], np.ndarray] | None = None,
) -> tuple[int | None, float, np.ndarray | None]:
    """
    Compute quality-weighted SFace embedding for a closed track and match against faces.index.
    Returns (canonical_face_id | None, best_score, track_embedding).
    """
    samples = track.kept_crops()
    if not samples:
        return None, 0.0, None

    fn = embed_fn or embed_aligned_crop
    weighted_sum: np.ndarray | None = None
    weight_total = 0.0
    for sample in samples:
        emb = np.asarray(fn(sample.aligned_bgr), dtype=np.float32).ravel()
        n = float(np.linalg.norm(emb))
        if n > 0:
            emb = emb / n
        w = max(0.05, float(sample.quality))
        weighted_sum = emb * w if weighted_sum is None else weighted_sum + emb * w
        weight_total += w

    if weighted_sum is None or weight_total <= 0.0:
        return None, 0.0, None

    track_emb = (weighted_sum / weight_total).astype(np.float32)
    norm = float(np.linalg.norm(track_emb))
    if norm <= 0.0:
        return None, 0.0, None
    track_emb /= norm

    candidates = face_index.search_top_k(track_emb, k=8)
    canonical_scores: dict[int, float] = {}
    for raw_id, score in candidates:
        cid, _ = db.resolve_face_id(raw_id)
        prev = canonical_scores.get(cid)
        if prev is None or score > prev:
            canonical_scores[cid] = float(score)

    ranked = sorted(canonical_scores.items(), key=lambda x: x[1], reverse=True)
    if ranked:
        best_id, best_score = ranked[0]
        if best_score >= MATCH_COSINE_THRESHOLD:
            if len(ranked) > 1:
                second_score = ranked[1][1]
                if (best_score - second_score) < MATCH_MARGIN:
                    return None, best_score, track_emb
            db.ensure_face_exists(best_id)
            return int(best_id), best_score, track_emb

    best_seen = ranked[0][1] if ranked else 0.0
    if track.hit_count >= NEW_CLUSTER_MIN_HITS and track.best_quality >= NEW_CLUSTER_MIN_QUALITY:
        new_id = face_index.add_vector(track_emb)
        db.ensure_face_exists(new_id)
        return int(new_id), 1.0, track_emb

    return None, best_seen, track_emb


def persist_closed_track(
    video_id: int,
    track: FaceTrack,
    face_id: int | None,
    db,
    data_dir: str,
) -> int:
    """Save closed track to face_tracks and write an 80x80 JPEG thumbnail."""
    track_id = db.insert_face_track(
        video_id=video_id,
        face_id=face_id,
        start_sec=track.start_t,
        end_sec=track.last_t + 0.5,
        quality=track.best_quality,
        best_t=track.best_t,
        thumb_path=None,
        model_ver=FACE_MODEL_VER,
    )
    if track.best_crop is not None:
        thumb_dir = os.path.join(os.path.abspath(data_dir), "thumbnails")
        os.makedirs(thumb_dir, exist_ok=True)
        thumb_path = os.path.join(thumb_dir, f"track_{track_id}.jpg")
        resized = cv2.resize(track.best_crop, (80, 80), interpolation=cv2.INTER_AREA)
        cv2.imwrite(thumb_path, resized, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        db.update_face_track_thumb(track_id, thumb_path)
    return track_id


class VideoFaceProcessor:
    """Stateful per-video face detection, tracking, and interval builder."""

    def __init__(self, video_id: int, db, face_index, data_dir: str, min_face_px: int = 32):
        self.video_id = int(video_id)
        self.db = db
        self.face_index = face_index
        self.data_dir = os.path.abspath(data_dir)
        self.min_face_px = int(min_face_px)
        self.tracker = VideoFaceTracker()
        self.track_count = 0

    def process_frame(self, t: float, rgb: np.ndarray, cut_before: bool = False) -> None:
        h, w = rgb.shape[:2]
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        raw_faces = detect_faces_raw(bgr, min_face_px=self.min_face_px, max_faces=20)

        detections: list[tuple[tuple[float, float, float, float], float, np.ndarray]] = []
        for row in raw_faces:
            aligned = align_face_crop(bgr, row)
            q = score_face_quality(aligned, row, frame_w=w)
            if q is None:
                continue
            x, y, fw, fh = float(row[0]), float(row[1]), float(row[2]), float(row[3])
            box = (max(0.0, x), max(0.0, y), min(float(w), x + fw), min(float(h), y + fh))
            detections.append((box, q, aligned))

        closed = self.tracker.step(t, detections, cut_before=cut_before)
        for tr in closed:
            self._commit_track(tr)

    def _commit_track(self, track: FaceTrack) -> None:
        face_id, _, _ = resolve_track_identity(track, self.db, self.face_index)
        persist_closed_track(self.video_id, track, face_id, self.db, self.data_dir)
        self.track_count += 1

    def finalize(self) -> int:
        for tr in self.tracker.flush_all():
            self._commit_track(tr)
        return self.db.rebuild_person_intervals(self.video_id, merge_gap_sec=INTERVAL_MERGE_GAP_SEC)
