"""
Semantic search engine: CLIP text query -> FAISS candidates -> face-name reranking.

Supports:
  - Global CLIP search + face-name reranking
  - Pre-filtered subset search by person_id and/or canonical folder path
  - Lazy CLIPProcessor resolution via callable getter
"""
import logging
import re
import numpy as np
from rapidfuzz import fuzz

logger = logging.getLogger(__name__)

# Reranking score adjustments
_BONUS_ALL = 0.30    # all named entities present
_BONUS_SOME = 0.15   # at least one named entity present
_PENALTY = -0.50     # name given but not found in image

_IMAGE_FILLER_WORDS = {
    "a", "an", "the", "photo", "photos", "picture", "pictures",
    "pic", "pics", "image", "images", "of", "in", "at", "with",
    "and", "or", "show", "find",
}


class SearchEngine:
    def __init__(self, db, clip_index, clip_processor):
        self.db = db
        self.clip_index = clip_index
        self._clip_processor = clip_processor

    def _get_clip_processor(self):
        if callable(self._clip_processor):
            return self._clip_processor()
        return self._clip_processor

    def _resolve_canonical_fid(self, face_id: int) -> int:
        if hasattr(self.db, "resolve_face_id"):
            cid, _ = self.db.resolve_face_id(face_id)
            return int(cid)
        return int(face_id)

    def _extract_names_and_residual(self, query: str) -> tuple[dict[str, list[int]], list[str]]:
        """
        Directly find known database names and person aliases (including owner 'me'/'my'/'myself')
        in the query string, returning ({group_key: [face_id, ...]}, residual_words).
        """
        raw = query.strip()
        if not raw:
            return {}, []

        query_lower = raw.lower()
        query_word_list = re.findall(r"\b\w+\b", query_lower)
        query_words = set(query_word_list)

        name_to_fids: dict[str, list[int]] = {}
        cid_to_key: dict[int, str] = {}
        consumed_words: set[str] = set()

        def _add_match(group_key: str, cid: int) -> None:
            fids = name_to_fids.setdefault(group_key, [])
            if cid not in fids:
                fids.append(cid)
            cid_to_key.setdefault(cid, group_key)

        named_faces = self.db.get_all_named_faces() or []
        for face_id, face_name in named_faces:
            if not face_name or not face_name.strip():
                continue
            cid = self._resolve_canonical_fid(face_id)
            face_words = set(re.findall(r"\b\w+\b", face_name.lower()))
            overlap = face_words.intersection(query_words)
            if overlap:
                _add_match(face_name, cid)
                consumed_words.update(overlap)
                continue

            matched = False
            for fw in face_words:
                if len(fw) < 3:
                    continue
                for qw in query_words:
                    if fuzz.ratio(fw, qw) >= 85:
                        _add_match(face_name, cid)
                        consumed_words.add(qw)
                        matched = True
                        break
                if matched:
                    break

        aliases = self.db.get_all_person_aliases() if hasattr(self.db, "get_all_person_aliases") else []
        for face_id, alias in aliases or []:
            if not alias or not alias.strip():
                continue
            alias_lower = alias.strip().lower()
            cid = self._resolve_canonical_fid(face_id)
            group_key = cid_to_key.get(cid) or f"person:{cid}"

            if re.search(rf"\b{re.escape(alias_lower)}\b", query_lower):
                _add_match(group_key, cid)
                consumed_words.update(re.findall(r"\b\w+\b", alias_lower))
                continue

            if " " not in alias_lower and len(alias_lower) >= 3:
                for qw in query_words:
                    if len(qw) >= 3 and fuzz.ratio(alias_lower, qw) >= 85:
                        _add_match(group_key, cid)
                        consumed_words.add(qw)
                        break

        residual_words = [
            w for w in query_word_list
            if w not in consumed_words and w not in _IMAGE_FILLER_WORDS
        ]
        return name_to_fids, residual_words

    def _extract_and_resolve_names(self, query: str) -> dict[str, list[int]]:
        """
        Directly find known database names and aliases in the query string.
        Returns {face_name: [face_id, ...]}.
        """
        name_to_fids, _ = self._extract_names_and_residual(query)
        return name_to_fids

    def _face_bonus(self, image_id: int, name_to_fids: dict) -> float:
        """Compute score adjustment based on face-name presence in image."""
        if not name_to_fids:
            return 0.0

        face_ids_in_image = set(self.db.get_face_ids_for_image_id(image_id))
        all_names_present = True
        any_name_present = False

        for fids in name_to_fids.values():
            if any(fid in face_ids_in_image for fid in fids):
                any_name_present = True
            else:
                all_names_present = False

        if all_names_present and any_name_present:
            return _BONUS_ALL
        if any_name_present:
            return _BONUS_SOME
        return _PENALTY

    def _embed_query(self, query: str) -> np.ndarray:
        """Encode the user query directly without rewriting it into template phrases."""
        proc = self._get_clip_processor()
        return np.asarray(proc.embed_text(query.strip()), dtype="float32")

    def search_with_diagnostics(
        self,
        query: str,
        top_k: int = 20,
        min_score: float = 0.25,
        person_id: int | None = None,
        folder: str | None = None,
        offset: int = 0,
    ) -> tuple[list[tuple[str, float]], int, float | None]:
        """
        Semantic search with optional pre-candidate person/folder filtering and pagination.
        Returns ([(image_path, score), ...], total_matches, highest_below_threshold).
        """
        if not query or not query.strip():
            return [], 0, None

        safe_offset = max(0, int(offset))
        safe_top_k = max(1, int(top_k))

        allowed_ids: set[int] | None = None
        if person_id is not None:
            allowed_ids = self.db.get_image_ids_for_face(person_id)
        if folder is not None and folder.strip():
            folder_ids = self.db.get_image_ids_in_folder(folder.strip())
            allowed_ids = folder_ids if allowed_ids is None else (allowed_ids & folder_ids)

        if allowed_ids is not None and not allowed_ids:
            return [], 0, None

        use_name_rerank = person_id is None
        name_to_fids, residual_words = (
            self._extract_names_and_residual(query) if use_name_rerank else ({}, [])
        )
        names_found = list(name_to_fids.keys())
        logger.info(
            "Search: %r  person_id=%s folder=%s min_score=%.3f names_found=%s residual=%s",
            query,
            person_id,
            folder,
            min_score,
            names_found,
            residual_words,
        )

        # Collect image IDs matching all resolved people/aliases
        person_image_ids: set[int] | None = None
        if names_found:
            for fids in name_to_fids.values():
                group_ids: set[int] = set()
                for fid in fids:
                    group_ids |= set(self.db.get_image_ids_for_face(fid))
                person_image_ids = group_ids if person_image_ids is None else (person_image_ids & group_ids)
            if allowed_ids is not None and person_image_ids is not None:
                person_image_ids &= allowed_ids

        # Person/owner-only query (e.g. "me", "my photos", "Chandler"): return matching images directly
        if names_found and not residual_words:
            matched_ids = sorted(person_image_ids or set(), reverse=True)
            scored_paths: list[tuple[str, float]] = []
            for img_id in matched_ids:
                p = self.db.get_image_path(img_id)
                if p:
                    scored_paths.append((p, 1.0))
            total_matches = len(scored_paths)
            return scored_paths[safe_offset : safe_offset + safe_top_k], total_matches, None

        if self.clip_index.ntotal == 0:
            return [], 0, None

        query_emb = self._embed_query(query)
        k_fetch = max(50, (safe_offset + safe_top_k) * 3)

        if allowed_ids is not None:
            candidates = self.clip_index.search_subset(query_emb, allowed_ids, k=k_fetch)
        else:
            candidates = self.clip_index.search(query_emb, k=k_fetch)

        if person_image_ids:
            subset_candidates = self.clip_index.search_subset(query_emb, person_image_ids, k=k_fetch)
            candidates = list(candidates) + list(subset_candidates)

        scored: list[tuple[str, float]] = []
        seen_images: set[int] = set()
        highest_below: float | None = None

        for image_id, clip_score in candidates:
            if image_id in seen_images:
                continue
            seen_images.add(image_id)

            bonus = self._face_bonus(image_id, name_to_fids) if names_found else 0.0
            eff_min = max(0.16, min_score - 0.08) if bonus > 0 else min_score
            if clip_score < eff_min:
                if highest_below is None or clip_score > highest_below:
                    highest_below = float(clip_score)
                continue

            final_score = clip_score + bonus

            if names_found and final_score < 0.21:
                if highest_below is None or final_score > highest_below:
                    highest_below = float(final_score)
                continue

            path = self.db.get_image_path(image_id)
            if path:
                scored.append((path, float(final_score)))

        scored.sort(key=lambda x: x[1], reverse=True)
        total_matches = len(scored)
        page = scored[safe_offset : safe_offset + safe_top_k]
        return page, total_matches, (None if scored else highest_below)

    def search(
        self,
        query: str,
        top_k: int = 20,
        min_score: float = 0.25,
        person_id: int | None = None,
        folder: str | None = None,
    ) -> list[tuple[str, float]]:
        """
        Semantic search with optional pre-candidate person/folder filtering.
        Returns [(image_path, score), ...] sorted by descending score.
        """
        results, _, _ = self.search_with_diagnostics(
            query=query,
            top_k=top_k,
            min_score=min_score,
            person_id=person_id,
            folder=folder,
        )
        return results
