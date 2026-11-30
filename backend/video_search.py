"""
Video search engine: natural language query parser, temporal overlap matching,
moment clustering, and video timeline builder.

Supports:
  - Person-only search (e.g. "Abhishek", "videos of Maya")
  - Scene-only search (e.g. "sunset on the beach", "car drifting in snow")
  - Person + Scene search (e.g. "Abhishek jumping into the water")
    -> Finds moments where the target person appears AND the visual scene matches.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Callable

import numpy as np
from rapidfuzz import fuzz

from mcp_runtime import is_path_within_approved_roots

logger = logging.getLogger(__name__)

# Temporal moment clustering constants
MOMENT_EXPAND_SEC = 2.0
MOMENT_MERGE_GAP_SEC = 4.0
DEFAULT_MIN_SCORE = 0.20
RELATIVE_THRESHOLD_DELTA = 0.06

# Common English stop words / filler phrases when stripping connectors
_CONNECTOR_PATTERN = re.compile(
    r"^\s*(?:is|are|was|were|in|at|with|and|who\s+is|who\s+are|during|while|on|showing|doing|having)\s+",
    re.IGNORECASE,
)
_FILLER_WORDS = {
    "a", "an", "the", "video", "videos", "clip", "clips", "photo", "photos",
    "picture", "pictures", "of", "in", "at", "with", "and", "or", "me", "show",
}


@dataclass
class ParsedVideoQuery:
    raw_query: str
    person_names: list[str] = field(default_factory=list)
    person_ids: list[int] = field(default_factory=list)
    scene_query: str = ""
    mode: str = "scene_only"  # "person_only" | "scene_only" | "person_and_scene"


def parse_video_query(query: str, db) -> ParsedVideoQuery:
    """
    Parse a user query into person identities and residual scene query.
    Recognizes named faces and aliases in SnapSort's database.
    Maps 'me'/'my' to owner if an alias exists.
    """
    raw = query.strip()
    if not raw:
        return ParsedVideoQuery(raw_query="")

    # Gather all known names and aliases: (canonical_id, text)
    known_targets: list[tuple[int, str]] = []
    named_faces = db.get_all_named_faces()
    for fid, name in named_faces:
        if name and name.strip():
            cid, _ = db.resolve_face_id(fid)
            known_targets.append((cid, name.strip()))

    aliases = db.get_all_person_aliases()
    for fid, alias in aliases:
        if alias and alias.strip():
            cid, _ = db.resolve_face_id(fid)
            known_targets.append((cid, alias.strip()))

    # Sort candidates by string length descending (longest names match first)
    known_targets.sort(key=lambda item: len(item[1]), reverse=True)

    matched_names: list[str] = []
    matched_fids: list[int] = []
    seen_fids: set[int] = set()

    # Track ranges of the query string consumed by matched person names
    consumed_spans: list[tuple[int, int]] = []
    lower_query = raw.lower()

    for fid, candidate_text in known_targets:
        if fid in seen_fids:
            continue
        c_text_lower = candidate_text.lower()

        # Word-boundary exact regex match
        pattern = rf"\b{re.escape(c_text_lower)}\b"
        match = re.search(pattern, lower_query)
        if match:
            matched_names.append(candidate_text)
            matched_fids.append(fid)
            seen_fids.add(fid)
            consumed_spans.append(match.span())
            continue

        # Possessive matching (e.g. "Abhishek's birthday")
        possessive_pattern = rf"\b{re.escape(c_text_lower)}'s\b"
        match = re.search(possessive_pattern, lower_query)
        if match:
            matched_names.append(candidate_text)
            matched_fids.append(fid)
            seen_fids.add(fid)
            consumed_spans.append(match.span())
            continue

        # Fuzzy match for single-word names of sufficient length
        if " " not in c_text_lower and len(c_text_lower) >= 3:
            for word_match in re.finditer(r"\b\w+\b", lower_query):
                word = word_match.group()
                if len(word) >= 3 and fuzz.ratio(c_text_lower, word) >= 88:
                    matched_names.append(candidate_text)
                    matched_fids.append(fid)
                    seen_fids.add(fid)
                    consumed_spans.append(word_match.span())
                    break

    # Build residual text by removing consumed name spans
    if consumed_spans:
        # Merge overlapping spans
        consumed_spans.sort(key=lambda s: s[0])
        cleaned_chars: list[str] = []
        last_idx = 0
        for start, end in consumed_spans:
            cleaned_chars.append(raw[last_idx:start])
            last_idx = max(last_idx, end)
        cleaned_chars.append(raw[last_idx:])
        residual = "".join(cleaned_chars)
    else:
        residual = raw

    # Strip boundary connectors while keeping internal action phrasing
    cleaned_scene = residual.strip()
    # Remove leading connectors like "is jumping into water", "with", "in"
    cleaned_scene = _CONNECTOR_PATTERN.sub("", cleaned_scene).strip()
    # Remove leading/trailing punctuation and quotes
    cleaned_scene = re.sub(r"^[,\.;:\-\"'\s]+|[,\.;:\-\"'\s]+$", "", cleaned_scene).strip()

    # Determine mode
    tokens = [w.lower() for w in re.findall(r"\b\w+\b", cleaned_scene)]
    meaningful_tokens = [w for w in tokens if w not in _FILLER_WORDS]

    if matched_fids and not meaningful_tokens:
        mode = "person_only"
        scene_query = ""
    elif matched_fids and meaningful_tokens:
        mode = "person_and_scene"
        scene_query = cleaned_scene
    else:
        mode = "scene_only"
        scene_query = raw

    return ParsedVideoQuery(
        raw_query=raw,
        person_names=matched_names,
        person_ids=matched_fids,
        scene_query=scene_query,
        mode=mode,
    )


class VideoSearchEngine:
    """
    Search engine for video keyframe scenes and person interval moments.
    """

    def __init__(self, db, video_clip_index, clip_processor_getter: Callable):
        self.db = db
        self.video_clip_index = video_clip_index
        self._clip_processor_getter = clip_processor_getter

    def _get_clip_processor(self):
        if callable(self._clip_processor_getter):
            return self._clip_processor_getter()
        return self._clip_processor_getter

    def _embed_text(self, text: str) -> np.ndarray:
        proc = self._get_clip_processor()
        return np.asarray(proc.embed_text(text.strip()), dtype="float32")

    @staticmethod
    def _is_video_allowed(
        video_rec: dict | None,
        folder: str | None = None,
        approved_roots: list[str] | None = None,
    ) -> bool:
        if not video_rec or not video_rec.get("path"):
            return False
        v_path = video_rec["path"]
        if approved_roots is not None and len(approved_roots) > 0:
            if not is_path_within_approved_roots(v_path, approved_roots):
                return False
        if folder is not None and folder.strip():
            if not is_path_within_approved_roots(v_path, [folder.strip()]):
                return False
        return True

    def search(
        self,
        query: str,
        person_filter: int | None = None,
        top_k: int = 20,
        min_score: float = DEFAULT_MIN_SCORE,
        offset: int = 0,
        folder: str | None = None,
        approved_roots: list[str] | None = None,
    ) -> dict:
        """
        Execute video search across indexed keyframes and person tracks.
        """
        parsed = parse_video_query(query, self.db)

        # Allow caller to inject or override person filter
        if person_filter is not None:
            cid, _ = self.db.resolve_face_id(person_filter)
            if cid not in parsed.person_ids:
                parsed.person_ids.append(cid)
            if parsed.mode == "scene_only":
                tokens = [w.lower() for w in re.findall(r"\b\w+\b", parsed.scene_query)]
                meaningful = [w for w in tokens if w not in _FILLER_WORDS]
                parsed.mode = "person_and_scene" if meaningful else "person_only"

        logger.info(
            "Video search: query=%r mode=%s person_ids=%s scene_query=%r folder=%r",
            query,
            parsed.mode,
            parsed.person_ids,
            parsed.scene_query,
            folder,
        )

        if parsed.mode == "person_only":
            return self._search_person_only(
                parsed,
                top_k=top_k,
                offset=offset,
                folder=folder,
                approved_roots=approved_roots,
            )
        elif parsed.mode == "person_and_scene":
            return self._search_person_and_scene(
                parsed,
                top_k=top_k,
                min_score=min_score,
                offset=offset,
                folder=folder,
                approved_roots=approved_roots,
            )
        else:
            return self._search_scene_only(
                parsed,
                top_k=top_k,
                min_score=min_score,
                offset=offset,
                folder=folder,
                approved_roots=approved_roots,
            )

    # ------------------------------------------------------------------
    # Person-only search
    # ------------------------------------------------------------------
    def _search_person_only(
        self,
        parsed: ParsedVideoQuery,
        top_k: int = 20,
        offset: int = 0,
        folder: str | None = None,
        approved_roots: list[str] | None = None,
    ) -> dict:
        safe_top_k = max(1, int(top_k))
        safe_offset = max(0, int(offset))

        target_fids = parsed.person_ids
        if not target_fids:
            return {"videos": [], "total_matches": 0, "mode": parsed.mode, "query": parsed.raw_query}

        # Collect videos where any of the target faces appear
        video_intervals: dict[int, list[dict]] = {}
        for fid in target_fids:
            with self.db.lock:
                c = self.db.conn.cursor()
                c.execute(
                    "SELECT video_id, start_sec, end_sec FROM person_intervals WHERE face_id = ?",
                    (int(fid),),
                )
                for vid, s, e in c.fetchall():
                    video_intervals.setdefault(int(vid), []).append(
                        {"start_sec": float(s), "end_sec": float(e)}
                    )

        if not video_intervals:
            return {"videos": [], "total_matches": 0, "mode": parsed.mode, "query": parsed.raw_query}

        # Rank videos by total screen time of the target person (filter unauthorized before paginating)
        ranked_vids = []
        video_cache: dict[int, dict] = {}
        for vid, intvs in video_intervals.items():
            video_rec = self.db.get_video(vid)
            if not self._is_video_allowed(video_rec, folder=folder, approved_roots=approved_roots):
                continue
            video_cache[vid] = video_rec
            total_sec = sum(max(0.0, i["end_sec"] - i["start_sec"]) for i in intvs)
            ranked_vids.append((vid, total_sec))

        ranked_vids.sort(key=lambda item: item[1], reverse=True)
        total_matches = len(ranked_vids)
        page_vids = ranked_vids[safe_offset : safe_offset + safe_top_k]

        results = []
        for vid, total_sec in page_vids:
            video_rec = video_cache.get(vid)
            if not video_rec:
                continue
            intvs = video_intervals.get(vid, [])
            moments = self._build_person_only_moments(vid, intvs)
            people = self.db.get_people_in_video(vid)

            results.append({
                "id": vid,
                "path": video_rec["path"],
                "filename": video_rec["filename"],
                "duration": video_rec["duration"],
                "width": video_rec["width"],
                "height": video_rec["height"],
                "fps": video_rec["fps"],
                "codec": video_rec["codec"],
                "thumb_path": video_rec["thumb_path"],
                "proxy_path": video_rec["proxy_path"],
                "score": 1.0,
                "total_person_sec": round(total_sec, 2),
                "moments": moments,
                "people": people,
            })

        return {
            "videos": results,
            "total_matches": total_matches,
            "mode": parsed.mode,
            "query": parsed.raw_query,
            "person_names": parsed.person_names,
        }

    def _build_person_only_moments(self, video_id: int, intervals: list[dict]) -> list[dict]:
        """Convert person intervals into clickable moments with thumbnails from face tracks."""
        moments = []
        sorted_intvs = sorted(intervals, key=lambda x: x["start_sec"])
        for idx, item in enumerate(sorted_intvs[:10]):
            start = round(item["start_sec"], 2)
            end = round(item["end_sec"], 2)
            mid = round((start + end) / 2.0, 2)
            # Find best thumb from face tracks
            with self.db.lock:
                c = self.db.conn.cursor()
                c.execute(
                    "SELECT thumb_path FROM face_tracks WHERE video_id = ? AND start_sec <= ? AND end_sec >= ? AND thumb_path IS NOT NULL LIMIT 1",
                    (int(video_id), end, start),
                )
                r = c.fetchone()
                thumb = r[0] if r else None

            moments.append({
                "start_sec": start,
                "end_sec": end,
                "best_timestamp": mid,
                "score": 1.0,
                "kf_id": None,
                "thumb_path": thumb,
            })
        return moments

    # ------------------------------------------------------------------
    # Scene-only search
    # ------------------------------------------------------------------
    def _search_scene_only(
        self,
        parsed: ParsedVideoQuery,
        top_k: int = 20,
        min_score: float = DEFAULT_MIN_SCORE,
        offset: int = 0,
        folder: str | None = None,
        approved_roots: list[str] | None = None,
    ) -> dict:
        safe_top_k = max(1, int(top_k))
        safe_offset = max(0, int(offset))

        if self.video_clip_index.ntotal == 0 or not parsed.scene_query:
            return {"videos": [], "total_matches": 0, "mode": parsed.mode, "query": parsed.raw_query}

        query_emb = self._embed_text(parsed.scene_query)
        k_fetch = max(100, (safe_offset + safe_top_k) * 10)
        candidates = self.video_clip_index.search(query_emb, k=k_fetch)

        if not candidates:
            return {"videos": [], "total_matches": 0, "mode": parsed.mode, "query": parsed.raw_query}

        kf_ids = [kf_id for kf_id, _ in candidates]
        kf_score_map = {kf_id: score for kf_id, score in candidates}
        keyframes = self.db.get_video_keyframes_by_ids(kf_ids)

        # Group keyframes by video_id
        video_kf_map: dict[int, list[dict]] = {}
        for kf in keyframes:
            kid = kf["id"]
            kf["score"] = kf_score_map.get(kid, 0.0)
            video_kf_map.setdefault(kf["video_id"], []).append(kf)

        video_moments: dict[int, list[dict]] = {}
        video_scores: dict[int, float] = {}
        video_cache: dict[int, dict] = {}

        for vid, kfs in video_kf_map.items():
            video_rec = self.db.get_video(vid)
            if not self._is_video_allowed(video_rec, folder=folder, approved_roots=approved_roots):
                continue
            video_cache[vid] = video_rec
            duration = video_rec["duration"] if video_rec else 100000.0
            moments = self._cluster_keyframes_into_moments(kfs, duration, min_score=min_score)
            if moments:
                video_moments[vid] = moments
                video_scores[vid] = max(m["score"] for m in moments)

        ranked = sorted(video_scores.items(), key=lambda x: x[1], reverse=True)
        total_matches = len(ranked)
        page_items = ranked[safe_offset : safe_offset + safe_top_k]

        results = []
        for vid, score in page_items:
            video_rec = video_cache.get(vid)
            if not video_rec:
                continue
            people = self.db.get_people_in_video(vid)
            results.append({
                "id": vid,
                "path": video_rec["path"],
                "filename": video_rec["filename"],
                "duration": video_rec["duration"],
                "width": video_rec["width"],
                "height": video_rec["height"],
                "fps": video_rec["fps"],
                "codec": video_rec["codec"],
                "thumb_path": video_rec["thumb_path"],
                "proxy_path": video_rec["proxy_path"],
                "score": round(score, 4),
                "moments": video_moments.get(vid, []),
                "people": people,
            })

        return {
            "videos": results,
            "total_matches": total_matches,
            "mode": parsed.mode,
            "query": parsed.raw_query,
            "scene_query": parsed.scene_query,
        }

    # ------------------------------------------------------------------
    # Person + Scene search
    # ------------------------------------------------------------------
    def _search_person_and_scene(
        self,
        parsed: ParsedVideoQuery,
        top_k: int = 20,
        min_score: float = DEFAULT_MIN_SCORE,
        offset: int = 0,
        folder: str | None = None,
        approved_roots: list[str] | None = None,
    ) -> dict:
        safe_top_k = max(1, int(top_k))
        safe_offset = max(0, int(offset))

        target_fids = parsed.person_ids
        if not target_fids or self.video_clip_index.ntotal == 0 or not parsed.scene_query:
            return {"videos": [], "total_matches": 0, "mode": parsed.mode, "query": parsed.raw_query}

        # 1. Fetch all person intervals for target people (filtered to allowed videos)
        person_intervals_by_video: dict[int, list[tuple[float, float]]] = {}
        video_cache: dict[int, dict] = {}
        disallowed_vids: set[int] = set()
        for fid in target_fids:
            with self.db.lock:
                c = self.db.conn.cursor()
                c.execute(
                    "SELECT video_id, start_sec, end_sec FROM person_intervals WHERE face_id = ?",
                    (int(fid),),
                )
                for raw_vid, s, e in c.fetchall():
                    vid = int(raw_vid)
                    if vid in disallowed_vids:
                        continue
                    if vid not in video_cache:
                        video_rec = self.db.get_video(vid)
                        if not self._is_video_allowed(video_rec, folder=folder, approved_roots=approved_roots):
                            disallowed_vids.add(vid)
                            continue
                        video_cache[vid] = video_rec
                    person_intervals_by_video.setdefault(vid, []).append((float(s), float(e)))

        if not person_intervals_by_video:
            return {"videos": [], "total_matches": 0, "mode": parsed.mode, "query": parsed.raw_query}

        # 2. Find candidate keyframes overlapping the person intervals
        candidate_kfs_by_vid: dict[int, list[dict]] = {}
        all_candidate_ids: list[int] = []

        for vid, intervals in person_intervals_by_video.items():
            all_kfs = self.db.get_video_keyframes(vid)
            # Filter keyframes that overlap ANY of this video's person intervals
            for kf in all_kfs:
                k_start = kf["span_start"]
                k_end = kf["span_end"]
                overlaps = any(
                    k_start <= intv_end and k_end >= intv_start
                    for intv_start, intv_end in intervals
                )
                if overlaps:
                    candidate_kfs_by_vid.setdefault(vid, []).append(kf)
                    all_candidate_ids.append(kf["id"])

        if not all_candidate_ids:
            return {"videos": [], "total_matches": 0, "mode": parsed.mode, "query": parsed.raw_query}

        query_emb = self._embed_text(parsed.scene_query)
        kf_score_map: dict[int, float] = {}

        # 3. Vector scoring: exact numpy dot product if <= 20,000, else FAISS search_subset
        if len(all_candidate_ids) <= 20000:
            valid_ids, matrix = self.video_clip_index.reconstruct_many(all_candidate_ids)
            if len(valid_ids) > 0:
                scores = matrix @ query_emb
                for kid, sc in zip(valid_ids, scores):
                    kf_score_map[kid] = float(sc)
        else:
            subset_hits = self.video_clip_index.search_subset(
                query_emb, set(all_candidate_ids), k=len(all_candidate_ids)
            )
            for kid, sc in subset_hits:
                kf_score_map[kid] = float(sc)

        if not kf_score_map:
            return {"videos": [], "total_matches": 0, "mode": parsed.mode, "query": parsed.raw_query}

        # 4. Adaptive thresholding: max(top_candidate - 0.06, min_score)
        max_candidate_score = max(kf_score_map.values())
        effective_threshold = max(max_candidate_score - RELATIVE_THRESHOLD_DELTA, min_score)

        # 5. Cluster keyframes into moments clamped to person intervals
        video_moments: dict[int, list[dict]] = {}
        video_scores: dict[int, float] = {}

        for vid, kfs in candidate_kfs_by_vid.items():
            for kf in kfs:
                kf["score"] = kf_score_map.get(kf["id"], 0.0)

            filtered_kfs = [kf for kf in kfs if kf["score"] >= effective_threshold]
            if not filtered_kfs:
                continue

            video_rec = self.db.get_video(vid)
            duration = video_rec["duration"] if video_rec else 100000.0
            intervals = person_intervals_by_video[vid]

            moments = self._cluster_keyframes_clamped(
                filtered_kfs, intervals, duration=duration
            )
            if moments:
                video_moments[vid] = moments
                video_scores[vid] = max(m["score"] for m in moments)

        ranked = sorted(video_scores.items(), key=lambda x: x[1], reverse=True)
        total_matches = len(ranked)
        page_items = ranked[safe_offset : safe_offset + safe_top_k]

        results = []
        for vid, score in page_items:
            video_rec = self.db.get_video(vid)
            if not video_rec:
                continue
            people = self.db.get_people_in_video(vid)
            results.append({
                "id": vid,
                "path": video_rec["path"],
                "filename": video_rec["filename"],
                "duration": video_rec["duration"],
                "width": video_rec["width"],
                "height": video_rec["height"],
                "fps": video_rec["fps"],
                "codec": video_rec["codec"],
                "thumb_path": video_rec["thumb_path"],
                "proxy_path": video_rec["proxy_path"],
                "score": round(score, 4),
                "moments": video_moments.get(vid, []),
                "people": people,
            })

        return {
            "videos": results,
            "total_matches": total_matches,
            "mode": parsed.mode,
            "query": parsed.raw_query,
            "scene_query": parsed.scene_query,
            "person_names": parsed.person_names,
        }

    # ------------------------------------------------------------------
    # Moment clustering utilities
    # ------------------------------------------------------------------
    def _cluster_keyframes_into_moments(
        self,
        keyframes: list[dict],
        duration: float,
        min_score: float = DEFAULT_MIN_SCORE,
    ) -> list[dict]:
        """
        Group keyframes into moments by expanding +-2s and merging gaps <= 4s.
        """
        valid = [kf for kf in keyframes if kf.get("score", 0.0) >= min_score]
        if not valid:
            return []

        # Sort by timestamp
        valid.sort(key=lambda k: k["t"])

        clusters: list[list[dict]] = []
        for kf in valid:
            k_start = max(0.0, kf["span_start"] - MOMENT_EXPAND_SEC)
            k_end = min(duration, kf["span_end"] + MOMENT_EXPAND_SEC)

            if not clusters:
                clusters.append([kf])
            else:
                last_cluster = clusters[-1]
                last_end = min(duration, max(k["span_end"] for k in last_cluster) + MOMENT_EXPAND_SEC)
                if (k_start - last_end) <= MOMENT_MERGE_GAP_SEC:
                    last_cluster.append(kf)
                else:
                    clusters.append([kf])

        moments = []
        for cluster in clusters:
            best_kf = max(cluster, key=lambda k: k["score"])
            start_sec = round(max(0.0, min(k["span_start"] for k in cluster) - MOMENT_EXPAND_SEC), 2)
            end_sec = round(min(duration, max(k["span_end"] for k in cluster) + MOMENT_EXPAND_SEC), 2)
            moments.append({
                "start_sec": start_sec,
                "end_sec": end_sec,
                "best_timestamp": round(best_kf["t"], 2),
                "score": round(best_kf["score"], 4),
                "kf_id": best_kf["id"],
                "thumb_path": best_kf["thumb_path"],
            })

        # Sort moments by score descending
        moments.sort(key=lambda m: m["score"], reverse=True)
        return moments

    def _cluster_keyframes_clamped(
        self,
        keyframes: list[dict],
        person_intervals: list[tuple[float, float]],
        duration: float,
    ) -> list[dict]:
        """
        Group keyframes into moments and strictly clamp them to person intervals.
        Ensures search results only highlight segments where the person is present.
        """
        base_moments = self._cluster_keyframes_into_moments(keyframes, duration, min_score=-1.0)
        clamped_moments = []

        for m in base_moments:
            m_start = m["start_sec"]
            m_end = m["end_sec"]

            # Intersect with person intervals
            for p_start, p_end in person_intervals:
                overlap_start = max(m_start, p_start)
                overlap_end = min(m_end, p_end)
                if overlap_end > overlap_start:
                    clamped_moments.append({
                        "start_sec": round(overlap_start, 2),
                        "end_sec": round(overlap_end, 2),
                        "best_timestamp": m["best_timestamp"] if (overlap_start <= m["best_timestamp"] <= overlap_end) else round((overlap_start + overlap_end) / 2.0, 2),
                        "score": m["score"],
                        "kf_id": m["kf_id"],
                        "thumb_path": m["thumb_path"],
                    })

        clamped_moments.sort(key=lambda x: x["score"], reverse=True)
        return clamped_moments

    # ------------------------------------------------------------------
    # In-app viewer timeline builder
    # ------------------------------------------------------------------
    def build_video_timeline(self, video_id: int, query: str | None = None) -> dict:
        """
        Build complete timeline payload for the video viewer.
        Includes video info, cuts, people with interval tracks, keyframes,
        and query search hits if query is provided.
        """
        video = self.db.get_video(video_id)
        if not video:
            return {}

        cuts = self.db.get_video_cuts(video_id)
        people = self.db.get_people_in_video(video_id)
        keyframes = self.db.get_video_keyframes(video_id)

        search_hits: list[dict] = []
        if query and query.strip():
            # Run targeted search evaluation across library and extract hits for this video
            total_vids = max(50, self.db.count_videos())
            search_res = self.search(
                query=query.strip(),
                top_k=total_vids,
                min_score=DEFAULT_MIN_SCORE,
            )
            for v in search_res.get("videos", []):
                if v["id"] == video_id:
                    for m in v.get("moments", []):
                        search_hits.append({
                            "start_sec": m["start_sec"],
                            "end_sec": m["end_sec"],
                            "best_timestamp": m["best_timestamp"],
                            "score": m["score"],
                            "label": f"{int(m['score'] * 100)}% match",
                            "thumb_path": m.get("thumb_path"),
                        })
                    break

        return {
            "video": video,
            "duration": video["duration"],
            "cuts": cuts,
            "people": people,
            "keyframes": keyframes,
            "search_hits": search_hits,
        }
