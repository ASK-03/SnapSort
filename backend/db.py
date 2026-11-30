import logging
import os
import sqlite3
import threading
import time
from PIL import Image

logger = logging.getLogger(__name__)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _folder_match_clause(folder: str, column: str = "images.path") -> tuple[str, list[str]]:
    """Build a SQL WHERE clause matching exact folder path or descendants."""
    variants: list[str] = []
    for candidate in (os.path.abspath(folder), os.path.realpath(folder)):
        cleaned = candidate.rstrip(os.sep) or candidate
        if cleaned not in variants:
            variants.append(cleaned)

    clauses: list[str] = []
    params: list[str] = []
    for root in variants:
        prefix = (root if root.endswith(os.sep) else root + os.sep)
        clauses.append(f"({column} = ? OR {column} LIKE ? ESCAPE '\\')")
        params.extend([root, f"{_escape_like(prefix)}%"])
    return "(" + " OR ".join(clauses) + ")", params


class Database:
    def __init__(self, db_path: str):
        logger.info("Opening database: %s", db_path)
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.lock = threading.RLock()
        self._configure_pragmas()
        self._init_schema()

    def _configure_pragmas(self):
        with self.lock:
            c = self.conn.cursor()
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=5000")
            c.execute("PRAGMA synchronous=NORMAL")
            self.conn.commit()

    def _init_schema(self):
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "CREATE TABLE IF NOT EXISTS images ("
                "  id INTEGER PRIMARY KEY, "
                "  path TEXT UNIQUE, "
                "  modified REAL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS faces ("
                "  id INTEGER PRIMARY KEY, "
                "  last_seen REAL, "
                "  name TEXT DEFAULT NULL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS occurrences ("
                "  image_id INTEGER, "
                "  face_id INTEGER, "
                "  x1 INTEGER, y1 INTEGER, x2 INTEGER, y2 INTEGER)"
            )
            # Tracks which images have a CLIP embedding in the FAISS index
            c.execute(
                "CREATE TABLE IF NOT EXISTS clip_status ("
                "  image_id INTEGER PRIMARY KEY, "
                "  indexed INTEGER DEFAULT 0, "
                "  FOREIGN KEY (image_id) REFERENCES images(id))"
            )
            # Tracks merged cluster redirects so stale FAISS IDs never resurrect
            c.execute(
                "CREATE TABLE IF NOT EXISTS face_merges ("
                "  old_id INTEGER PRIMARY KEY, "
                "  primary_id INTEGER NOT NULL)"
            )
            c.execute("CREATE INDEX IF NOT EXISTS idx_occ_face  ON occurrences(image_id, face_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_occ_image ON occurrences(face_id, image_id)")
            # Video search tables
            c.execute(
                "CREATE TABLE IF NOT EXISTS videos ("
                "  id INTEGER PRIMARY KEY, "
                "  path TEXT UNIQUE NOT NULL, "
                "  fast_hash TEXT, "
                "  mtime REAL, "
                "  duration REAL DEFAULT 0, "
                "  width INTEGER DEFAULT 0, "
                "  height INTEGER DEFAULT 0, "
                "  codec TEXT, "
                "  rotation INTEGER DEFAULT 0, "
                "  is_vfr INTEGER DEFAULT 0, "
                "  has_audio INTEGER DEFAULT 0, "
                "  audio_offset REAL DEFAULT 0.0, "
                "  status TEXT DEFAULT 'queued', "
                "  vision_model_ver TEXT, "
                "  thumb_path TEXT, "
                "  proxy_path TEXT, "
                "  error TEXT, "
                "  indexed_at TEXT)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS video_cuts ("
                "  video_id INTEGER NOT NULL, "
                "  t REAL NOT NULL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS video_keyframes ("
                "  id INTEGER PRIMARY KEY, "
                "  video_id INTEGER NOT NULL, "
                "  t REAL NOT NULL, "
                "  span_start REAL NOT NULL, "
                "  span_end REAL NOT NULL, "
                "  thumb_path TEXT)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS face_tracks ("
                "  id INTEGER PRIMARY KEY, "
                "  video_id INTEGER NOT NULL, "
                "  face_id INTEGER, "
                "  start_sec REAL NOT NULL, "
                "  end_sec REAL NOT NULL, "
                "  quality REAL DEFAULT 0.0, "
                "  best_t REAL DEFAULT 0.0, "
                "  thumb_path TEXT, "
                "  model_ver TEXT)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS person_intervals ("
                "  video_id INTEGER NOT NULL, "
                "  face_id INTEGER NOT NULL, "
                "  start_sec REAL NOT NULL, "
                "  end_sec REAL NOT NULL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS person_aliases ("
                "  face_id INTEGER NOT NULL, "
                "  alias TEXT NOT NULL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS video_jobs ("
                "  video_id INTEGER NOT NULL, "
                "  stage TEXT NOT NULL, "
                "  status TEXT NOT NULL, "
                "  progress REAL DEFAULT 0.0, "
                "  checkpoint_sec REAL DEFAULT 0.0, "
                "  error TEXT, "
                "  updated_at TEXT, "
                "  PRIMARY KEY (video_id, stage))"
            )
            c.execute("CREATE INDEX IF NOT EXISTS idx_vkf_video_span ON video_keyframes(video_id, span_start, span_end)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_vcuts_video ON video_cuts(video_id, t)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_ftracks_video_face ON face_tracks(video_id, face_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_pi_face ON person_intervals(face_id, video_id, start_sec)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_pi_video ON person_intervals(video_id, start_sec)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_aliases_face ON person_aliases(face_id, alias)")
            # Migrate: add name column if it doesn't exist yet
            try:
                c.execute("ALTER TABLE faces ADD COLUMN name TEXT DEFAULT NULL")
            except Exception:
                pass  # column already exists
            self.conn.commit()

    def close(self):
        with self.lock:
            if self.conn is not None:
                self.conn.close()
                self.conn = None  # type: ignore

    # ------------------------------------------------------------------
    # Face merge redirects
    # ------------------------------------------------------------------

    def resolve_face_id(self, face_id: int) -> tuple[int, bool]:
        """Follow face_merges redirects; return (canonical_id, was_merged)."""
        with self.lock:
            c = self.conn.cursor()
            current = int(face_id)
            visited: set[int] = set()
            was_merged = False
            while current not in visited:
                visited.add(current)
                c.execute("SELECT primary_id FROM face_merges WHERE old_id = ?", (current,))
                row = c.fetchone()
                if not row:
                    break
                current = int(row[0])
                was_merged = True
            return current, was_merged

    def face_exists(self, face_id: int) -> bool:
        """Return True if face_id (or its merged canonical target) exists in faces."""
        canonical_id, _ = self.resolve_face_id(face_id)
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT 1 FROM faces WHERE id = ?", (canonical_id,))
            return c.fetchone() is not None

    def insert_occurrences_batch(self, items: list[tuple[str, int, tuple]]):
        """Insert all faces for one or more images in a single transaction."""
        if not items:
            return

        with self.lock:
            c = self.conn.cursor()
            now = time.time()
            for image_path, raw_face_id, box in items:
                face_id, _ = self.resolve_face_id(raw_face_id)

                # 1) images table
                c.execute(
                    "INSERT OR IGNORE INTO images(path, modified) VALUES(?, ?)",
                    (image_path, os.path.getmtime(image_path)),
                )
                c.execute("SELECT id FROM images WHERE path = ?", (image_path,))
                img_id = c.fetchone()[0]

                # 2) faces table
                c.execute(
                    "INSERT OR IGNORE INTO faces(id, last_seen) VALUES(?, ?)",
                    (face_id, now),
                )
                c.execute(
                    "UPDATE faces SET last_seen = ? WHERE id = ?",
                    (now, face_id),
                )

                # 3) occurrences table
                x1, y1, x2, y2 = box
                c.execute(
                    "INSERT INTO occurrences(image_id, face_id, x1, y1, x2, y2) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    (img_id, face_id, x1, y1, x2, y2),
                )
            self.conn.commit()  # ONE commit for entire batch

    # ------------------------------------------------------------------
    # Image ID helpers (needed by CLIPIndex and mtime re-indexing)
    # ------------------------------------------------------------------

    def insert_image(self, image_path: str) -> int:
        """Insert an image if it doesn't exist, returning its ID."""
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "INSERT OR IGNORE INTO images(path, modified) VALUES(?, ?)",
                (image_path, os.path.getmtime(image_path)),
            )
            self.conn.commit()
            c.execute("SELECT id FROM images WHERE path = ?", (image_path,))
            return c.fetchone()[0]

    def update_image_mtime(self, image_id: int, modified: float) -> None:
        with self.lock:
            c = self.conn.cursor()
            c.execute("UPDATE images SET modified = ? WHERE id = ?", (modified, image_id))
            self.conn.commit()

    def clear_occurrences_for_image(self, image_id: int) -> None:
        with self.lock:
            c = self.conn.cursor()
            c.execute("DELETE FROM occurrences WHERE image_id = ?", (image_id,))
            self.conn.commit()

    def get_image_id(self, image_path: str) -> int | None:
        """Return the SQLite id for an image path, or None if not found."""
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT id FROM images WHERE path = ?", (image_path,))
            row = c.fetchone()
            return row[0] if row else None

    def get_image_path(self, image_id: int) -> str | None:
        """Return the path for an image id, or None if not found."""
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT path FROM images WHERE id = ?", (image_id,))
            row = c.fetchone()
            return row[0] if row else None

    def get_face_ids_for_image_id(self, image_id: int) -> list[int]:
        """Return all face_ids in an image by numeric image_id."""
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT DISTINCT face_id FROM occurrences WHERE image_id = ?", (image_id,))
            return [r[0] for r in c.fetchall()]

    def mark_clip_indexed(self, image_id: int):
        """Record that image_id has been added to the CLIP FAISS index."""
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "INSERT OR REPLACE INTO clip_status(image_id, indexed) VALUES(?, 1)",
                (image_id,),
            )
            self.conn.commit()

    def reconcile_clip_status(self, indexed_clip_ids: set[int]) -> int:
        """Remove clip_status rows whose IDs are missing from clip.index."""
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT image_id FROM clip_status WHERE indexed = 1")
            db_ids = {int(r[0]) for r in c.fetchall()}
            stale = sorted(db_ids - set(indexed_clip_ids))
            if not stale:
                return 0
            placeholders = ",".join("?" for _ in stale)
            c.execute(f"DELETE FROM clip_status WHERE image_id IN ({placeholders})", stale)
            self.conn.commit()
            logger.warning("Reconciled %d stale clip_status rows missing from clip.index", len(stale))
            return len(stale)

    # ------------------------------------------------------------------
    # Face naming (for search reranking & MCP people lookup)
    # ------------------------------------------------------------------

    def set_face_name(self, face_id: int, name: str | None):
        """Assign or clear a human-readable name for a face cluster."""
        canonical_id, _ = self.resolve_face_id(face_id)
        with self.lock:
            c = self.conn.cursor()
            c.execute("UPDATE faces SET name = ? WHERE id = ?", (name, canonical_id))
            self.conn.commit()

    def get_face_name(self, face_id: int) -> str | None:
        canonical_id, _ = self.resolve_face_id(face_id)
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT name FROM faces WHERE id = ?", (canonical_id,))
            row = c.fetchone()
            return row[0] if row else None

    def get_all_named_faces(self) -> list[tuple[int, str]]:
        """Return [(face_id, name), ...] for all faces that have a name."""
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT id, name FROM faces WHERE name IS NOT NULL AND name != ''")
            return c.fetchall()

    def get_all_faces_with_counts(
        self,
        name_filter: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        include_video_counts: bool = False,
    ) -> list[dict]:
        """Return faces with names and distinct photo counts, with optional filtering/pagination."""
        with self.lock:
            c = self.conn.cursor()
            params: list[object] = []
            where_sql = ""
            if name_filter is not None and name_filter.strip():
                where_sql = "WHERE LOWER(f.name) LIKE LOWER(?) ESCAPE '\\' "
                params.append(f"%{_escape_like(name_filter.strip())}%")

            limit_sql = ""
            if limit is not None:
                limit_sql = "LIMIT ? OFFSET ?"
                params.extend([int(limit), max(0, int(offset))])

            if include_video_counts:
                c.execute(
                    f"""
                    SELECT f.id, f.name,
                           COUNT(DISTINCT o.image_id) AS photo_count,
                           (SELECT COUNT(DISTINCT pi.video_id) FROM person_intervals pi WHERE pi.face_id = f.id) AS video_count
                    FROM faces f
                    LEFT JOIN occurrences o ON f.id = o.face_id
                    {where_sql}
                    GROUP BY f.id
                    ORDER BY f.id
                    {limit_sql}
                    """,
                    params,
                )
                return [{"id": r[0], "name": r[1], "count": r[2], "video_count": int(r[3] or 0)} for r in c.fetchall()]
            else:
                c.execute(
                    f"""
                    SELECT f.id, f.name, COUNT(DISTINCT o.image_id) AS photo_count
                    FROM faces f
                    LEFT JOIN occurrences o ON f.id = o.face_id
                    {where_sql}
                    GROUP BY f.id
                    ORDER BY f.id
                    {limit_sql}
                    """,
                    params,
                )
                return [{"id": r[0], "name": r[1], "count": r[2]} for r in c.fetchall()]

    def get_faces_in_image(self, image_path: str):
        """Return a list of distinct face_ids found in 'image_path'."""
        if not image_path:
            return []

        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT id FROM images WHERE path = ?", (image_path,))
            row = c.fetchone()
            if not row:
                return []
            img_id = row[0]

            c.execute(
                "SELECT DISTINCT face_id FROM occurrences WHERE image_id = ? ORDER BY face_id",
                (img_id,),
            )
            return [r[0] for r in c.fetchall()]

    def get_images_with_face(
        self,
        face_id: int,
        folder: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[str]:
        """Return distinct image paths containing 'face_id' in stable order."""
        if face_id is None:
            return []
        canonical_id, _ = self.resolve_face_id(face_id)

        with self.lock:
            c = self.conn.cursor()
            clauses = ["occurrences.face_id = ?"]
            params: list[object] = [canonical_id]

            if folder is not None and folder.strip():
                folder_sql, folder_params = _folder_match_clause(folder.strip())
                clauses.append(folder_sql)
                params.extend(folder_params)

            limit_sql = ""
            if limit is not None:
                limit_sql = "LIMIT ? OFFSET ?"
                params.extend([int(limit), max(0, int(offset))])

            where_sql = " AND ".join(clauses)
            c.execute(
                f"""
                SELECT DISTINCT images.path
                FROM occurrences
                JOIN images ON occurrences.image_id = images.id
                WHERE {where_sql}
                ORDER BY images.id
                {limit_sql}
                """,
                params,
            )
            return [r[0] for r in c.fetchall()]

    def get_image_ids_for_face(self, face_id: int) -> set[int]:
        """Return all distinct image IDs containing face_id (after merge resolution)."""
        canonical_id, _ = self.resolve_face_id(face_id)
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT DISTINCT image_id FROM occurrences WHERE face_id = ?",
                (canonical_id,),
            )
            return {int(r[0]) for r in c.fetchall()}

    def get_image_ids_in_folder(self, folder: str) -> set[int]:
        """Return all indexed image IDs under folder."""
        folder_sql, folder_params = _folder_match_clause(folder)
        with self.lock:
            c = self.conn.cursor()
            c.execute(f"SELECT id FROM images WHERE {folder_sql}", folder_params)
            return {int(r[0]) for r in c.fetchall()}

    def get_images_in_folder_paginated(
        self,
        folder: str,
        limit: int = 20,
        offset: int = 0,
    ) -> list[str]:
        """Return paginated indexed image paths under folder."""
        folder_sql, folder_params = _folder_match_clause(folder)
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                f"SELECT path FROM images WHERE {folder_sql} ORDER BY id LIMIT ? OFFSET ?",
                [*folder_params, int(limit), max(0, int(offset))],
            )
            return [r[0] for r in c.fetchall()]

    def count_images_in_folder(self, folder: str) -> int:
        folder_sql, folder_params = _folder_match_clause(folder)
        with self.lock:
            c = self.conn.cursor()
            c.execute(f"SELECT COUNT(*) FROM images WHERE {folder_sql}", folder_params)
            return int(c.fetchone()[0])

    def count_videos_in_folder(self, folder: str) -> int:
        folder_sql, folder_params = _folder_match_clause(folder, column="videos.path")
        with self.lock:
            c = self.conn.cursor()
            c.execute(f"SELECT COUNT(*) FROM videos WHERE {folder_sql}", folder_params)
            return int(c.fetchone()[0])

    def get_processed_images(self) -> set[str]:
        """Return a set of paths for all images already recorded in images."""
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT path FROM images")
            return {r[0] for r in c.fetchall()}

    def get_processed_images_with_mtime(self) -> dict[str, float]:
        """Return {path: modified_mtime} for all indexed images."""
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT path, COALESCE(modified, 0.0) FROM images")
            return {r[0]: float(r[1]) for r in c.fetchall()}

    def get_processed_images_meta(self) -> dict[str, tuple[int, float]]:
        """Return {path: (image_id, modified_mtime)} for all indexed images."""
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT id, path, COALESCE(modified, 0.0) FROM images")
            return {r[1]: (int(r[0]), float(r[2])) for r in c.fetchall()}

    def get_clip_indexed_image_ids(self) -> set[int]:
        """Return all image_ids marked as indexed in clip_status."""
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT image_id FROM clip_status WHERE indexed = 1")
            return {int(r[0]) for r in c.fetchall()}

    def get_all_images_paginated(self, offset: int = 0, limit: int = 50) -> list[str]:
        """Return a paginated list of image paths from the database, ordered by ID."""
        query = "SELECT path FROM images ORDER BY id LIMIT ? OFFSET ?"
        with self.lock:
            c = self.conn.cursor()
            c.execute(query, (limit, offset))
            return [r[0] for r in c.fetchall()]

    def get_stats(self):
        with self.lock:
            c = self.conn.cursor()
            total_images = c.execute("SELECT COUNT(*) FROM images").fetchone()[0]
            total_faces = c.execute("SELECT COUNT(DISTINCT id) FROM faces").fetchone()[0]
            total_people = c.execute(
                "SELECT COUNT(DISTINCT name) FROM faces WHERE name IS NOT NULL AND name != ''"
            ).fetchone()[0]
            clip_indexed = c.execute("SELECT COUNT(*) FROM clip_status WHERE indexed = 1").fetchone()[0]
            total_videos = c.execute("SELECT COUNT(*) FROM videos").fetchone()[0]
            indexed_videos = c.execute(
                "SELECT COUNT(*) FROM videos WHERE status IN ('searchable', 'complete')"
            ).fetchone()[0]
            total_keyframes = c.execute("SELECT COUNT(*) FROM video_keyframes").fetchone()[0]
            return {
                "photos": total_images,
                "faces": total_faces,
                "people": total_people,
                "clip_indexed_photos": clip_indexed,
                "videos": total_videos,
                "indexed_videos": indexed_videos,
                "video_keyframes": total_keyframes,
            }

    def get_face_thumbnail(self, face_id: int):
        """Return path to the 80x80 thumbnail PNG for face_id (generating lazily)."""
        canonical_id, _ = self.resolve_face_id(face_id)
        data_dir = os.environ.get("SNAPSORT_DATA_DIR", "data")
        thumb_dir = os.path.join(data_dir, "thumbnails")
        os.makedirs(thumb_dir, exist_ok=True)
        path = os.path.join(thumb_dir, f"face_{canonical_id}.png")

        if os.path.exists(path):
            return path

        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT images.path, x1, y1, x2, y2 "
                "FROM occurrences "
                "JOIN images ON occurrences.image_id = images.id "
                "WHERE face_id = ? "
                "ORDER BY images.modified DESC "
                "LIMIT 1",
                (canonical_id,),
            )
            row = c.fetchone()
            if not row:
                c.execute(
                    "SELECT thumb_path FROM face_tracks "
                    "WHERE face_id = ? AND thumb_path IS NOT NULL "
                    "ORDER BY quality DESC LIMIT 1",
                    (canonical_id,),
                )
                vt_row = c.fetchone()
                if vt_row and vt_row[0] and os.path.exists(vt_row[0]):
                    return vt_row[0]
                return None

            img_path, x1, y1, x2, y2 = row

        try:
            from PIL import ImageOps

            img = Image.open(img_path).convert("RGB")
            img = ImageOps.exif_transpose(img)
            w, h = img.size
            face_w = x2 - x1
            face_h = y2 - y1

            pad_w = int(face_w * 0.3)
            pad_h = int(face_h * 0.3)

            nx1 = max(0, x1 - pad_w)
            ny1 = max(0, y1 - int(pad_h * 1.5))
            nx2 = min(w, x2 + pad_w)
            ny2 = min(h, y2 + pad_h)

            crop = img.crop((nx1, ny1, nx2, ny2)).resize((80, 80))
            crop.save(path)
            return path
        except Exception as e:
            logger.error("Failed to generate thumbnail for face %d: %s", canonical_id, e)
            return None

    def merge_faces(self, primary_id: int, other_ids: list[int]):
        """
        Merge every ID in other_ids into primary_id:
         1) Resolve primary_id and filter out self-merges
         2) Persist face_merges redirects (updating chained redirects too)
         3) Redirect occurrences.face_id -> canonical primary_id
         4) Delete merged-out face rows from faces
        """
        if not other_ids:
            return

        canonical_primary, _ = self.resolve_face_id(primary_id)
        cleaned_others = sorted({int(fid) for fid in other_ids if int(fid) != canonical_primary})
        if not cleaned_others:
            return

        placeholders = ",".join("?" for _ in cleaned_others)
        with self.lock:
            c = self.conn.cursor()

            # 1) Redirect occurrences -> canonical_primary
            c.execute(
                f"UPDATE occurrences SET face_id = ? WHERE face_id IN ({placeholders})",
                [canonical_primary, *cleaned_others],
            )

            # 1b) Redirect video face_tracks & person_aliases and collect affected videos
            c.execute(
                f"SELECT DISTINCT video_id FROM face_tracks WHERE face_id IN ({placeholders}) OR face_id = ?",
                [*cleaned_others, canonical_primary],
            )
            affected_video_ids = [int(r[0]) for r in c.fetchall()]
            c.execute(
                f"UPDATE face_tracks SET face_id = ? WHERE face_id IN ({placeholders})",
                [canonical_primary, *cleaned_others],
            )
            c.execute(
                f"UPDATE person_aliases SET face_id = ? WHERE face_id IN ({placeholders})",
                [canonical_primary, *cleaned_others],
            )

            # 2) Update any prior redirects that pointed into cleaned_others
            c.execute(
                f"UPDATE face_merges SET primary_id = ? WHERE primary_id IN ({placeholders})",
                [canonical_primary, *cleaned_others],
            )

            # 3) Record new redirects
            for old_id in cleaned_others:
                c.execute(
                    "INSERT OR REPLACE INTO face_merges(old_id, primary_id) VALUES(?, ?)",
                    (old_id, canonical_primary),
                )

            # 4) Remove merged-out face rows from 'faces' table
            c.execute(f"DELETE FROM faces WHERE id IN ({placeholders})", cleaned_others)

            for vid in affected_video_ids:
                self._rebuild_person_intervals_locked(c, vid)

            self.conn.commit()
        logger.info("DB: Merged faces %s into %d", cleaned_others, canonical_primary)

    # ------------------------------------------------------------------
    # Video indexing & search CRUD
    # ------------------------------------------------------------------

    def upsert_video(
        self,
        path: str,
        fast_hash: str | None = None,
        mtime: float | None = None,
        duration: float = 0.0,
        width: int = 0,
        height: int = 0,
        codec: str | None = None,
        rotation: int = 0,
        is_vfr: bool = False,
        has_audio: bool = False,
        audio_offset: float = 0.0,
        status: str = "queued",
    ) -> int:
        """Insert or update a video row and return its numeric ID."""
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                """
                INSERT INTO videos(
                    path, fast_hash, mtime, duration, width, height, codec,
                    rotation, is_vfr, has_audio, audio_offset, status
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    fast_hash=excluded.fast_hash,
                    mtime=excluded.mtime,
                    duration=excluded.duration,
                    width=excluded.width,
                    height=excluded.height,
                    codec=excluded.codec,
                    rotation=excluded.rotation,
                    is_vfr=excluded.is_vfr,
                    has_audio=excluded.has_audio,
                    audio_offset=excluded.audio_offset,
                    status=excluded.status
                """,
                (
                    path,
                    fast_hash,
                    mtime,
                    float(duration),
                    int(width),
                    int(height),
                    codec,
                    int(rotation),
                    1 if is_vfr else 0,
                    1 if has_audio else 0,
                    float(audio_offset),
                    status,
                ),
            )
            self.conn.commit()
            c.execute("SELECT id FROM videos WHERE path = ?", (path,))
            return int(c.fetchone()[0])

    def _row_to_video_dict(self, row: tuple) -> dict:
        path = row[1]
        return {
            "id": int(row[0]),
            "path": path,
            "filename": os.path.basename(path) if path else "",
            "fast_hash": row[2],
            "mtime": row[3],
            "duration": float(row[4] or 0.0),
            "width": int(row[5] or 0),
            "height": int(row[6] or 0),
            "fps": 30.0,
            "codec": row[7],
            "rotation": int(row[8] or 0),
            "is_vfr": bool(row[9]),
            "has_audio": bool(row[10]),
            "audio_offset": float(row[11] or 0.0),
            "status": row[12],
            "vision_model_ver": row[13],
            "thumb_path": row[14],
            "proxy_path": row[15],
            "error": row[16],
            "indexed_at": row[17],
        }

    def get_video(self, video_id: int) -> dict | None:
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT id, path, fast_hash, mtime, duration, width, height, codec, "
                "rotation, is_vfr, has_audio, audio_offset, status, vision_model_ver, "
                "thumb_path, proxy_path, error, indexed_at FROM videos WHERE id = ?",
                (int(video_id),),
            )
            row = c.fetchone()
            return self._row_to_video_dict(row) if row else None

    def get_video_by_path(self, path: str) -> dict | None:
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT id, path, fast_hash, mtime, duration, width, height, codec, "
                "rotation, is_vfr, has_audio, audio_offset, status, vision_model_ver, "
                "thumb_path, proxy_path, error, indexed_at FROM videos WHERE path = ?",
                (path,),
            )
            row = c.fetchone()
            return self._row_to_video_dict(row) if row else None

    def get_video_by_hash(self, fast_hash: str) -> dict | None:
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT id, path, fast_hash, mtime, duration, width, height, codec, "
                "rotation, is_vfr, has_audio, audio_offset, status, vision_model_ver, "
                "thumb_path, proxy_path, error, indexed_at FROM videos WHERE fast_hash = ?",
                (fast_hash,),
            )
            row = c.fetchone()
            return self._row_to_video_dict(row) if row else None

    def update_video_status(
        self,
        video_id: int,
        status: str,
        error: str | None = None,
        vision_model_ver: str | None = None,
        thumb_path: str | None = None,
        proxy_path: str | None = None,
        indexed_at: str | None = None,
    ) -> None:
        with self.lock:
            c = self.conn.cursor()
            fields = ["status = ?", "error = ?"]
            params: list[object] = [status, error]
            if vision_model_ver is not None:
                fields.append("vision_model_ver = ?")
                params.append(vision_model_ver)
            if thumb_path is not None:
                fields.append("thumb_path = ?")
                params.append(thumb_path)
            if proxy_path is not None:
                fields.append("proxy_path = ?")
                params.append(proxy_path)
            if indexed_at is not None:
                fields.append("indexed_at = ?")
                params.append(indexed_at)
            params.append(int(video_id))
            c.execute(f"UPDATE videos SET {', '.join(fields)} WHERE id = ?", params)
            self.conn.commit()

    def clear_video_vision_data(self, video_id: int) -> list[int]:
        """Remove cuts, keyframes, face tracks, and person intervals for a video; return removed keyframe IDs."""
        vid = int(video_id)
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT id FROM video_keyframes WHERE video_id = ?", (vid,))
            kf_ids = [int(r[0]) for r in c.fetchall()]
            c.execute("DELETE FROM video_cuts WHERE video_id = ?", (vid,))
            c.execute("DELETE FROM video_keyframes WHERE video_id = ?", (vid,))
            c.execute("DELETE FROM face_tracks WHERE video_id = ?", (vid,))
            c.execute("DELETE FROM person_intervals WHERE video_id = ?", (vid,))
            self.conn.commit()
            return kf_ids

    def clear_video_vision_data_after(self, video_id: int, since_sec: float) -> list[int]:
        """Remove cuts, keyframes, and face tracks at/after since_sec for checkpoint resume."""
        vid = int(video_id)
        cutoff = float(since_sec)
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT id FROM video_keyframes WHERE video_id = ? AND t >= ?",
                (vid, cutoff),
            )
            kf_ids = [int(r[0]) for r in c.fetchall()]
            c.execute("DELETE FROM video_cuts WHERE video_id = ? AND t >= ?", (vid, cutoff))
            c.execute("DELETE FROM video_keyframes WHERE video_id = ? AND t >= ?", (vid, cutoff))
            c.execute("DELETE FROM face_tracks WHERE video_id = ? AND start_sec >= ?", (vid, cutoff))
            self.conn.commit()
            return kf_ids

    def get_videos_meta(self) -> dict[str, dict]:
        """Return {path: {id, mtime, fast_hash, status, vision_model_ver}} for all videos."""
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT id, path, COALESCE(mtime, 0.0), fast_hash, status, vision_model_ver FROM videos"
            )
            return {
                r[1]: {
                    "id": int(r[0]),
                    "mtime": float(r[2]),
                    "fast_hash": r[3],
                    "status": r[4],
                    "vision_model_ver": r[5],
                }
                for r in c.fetchall()
            }

    def update_video_path_and_mtime(self, video_id: int, new_path: str, new_mtime: float) -> None:
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "UPDATE videos SET path = ?, mtime = ? WHERE id = ?",
                (new_path, float(new_mtime), int(video_id)),
            )
            self.conn.commit()

    def set_owner_aliases(self, owner_face_id: int | None) -> None:
        """Bind ('me', 'my', 'myself') aliases to owner_face_id, or clear them if None."""
        canonical_id: int | None = None
        if owner_face_id is not None:
            canonical_id, _ = self.resolve_face_id(owner_face_id)
        with self.lock:
            c = self.conn.cursor()
            c.execute("DELETE FROM person_aliases WHERE LOWER(alias) IN ('me', 'my', 'myself')")
            if canonical_id is not None:
                c.executemany(
                    "INSERT INTO person_aliases(face_id, alias) VALUES(?, ?)",
                    [(canonical_id, a) for a in ("me", "my", "myself")],
                )
            self.conn.commit()

    def insert_video_cuts(self, video_id: int, cuts: list[float]) -> None:
        if not cuts:
            return
        vid = int(video_id)
        with self.lock:
            c = self.conn.cursor()
            c.executemany(
                "INSERT INTO video_cuts(video_id, t) VALUES(?, ?)",
                [(vid, float(t)) for t in cuts],
            )
            self.conn.commit()

    def get_video_cuts(self, video_id: int) -> list[float]:
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT t FROM video_cuts WHERE video_id = ? ORDER BY t", (int(video_id),))
            return [float(r[0]) for r in c.fetchall()]

    def upsert_video_job(
        self,
        video_id: int,
        stage: str,
        status: str,
        progress: float = 0.0,
        checkpoint_sec: float = 0.0,
        error: str | None = None,
    ) -> None:
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                """
                INSERT INTO video_jobs(video_id, stage, status, progress, checkpoint_sec, error, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_id, stage) DO UPDATE SET
                    status=excluded.status,
                    progress=excluded.progress,
                    checkpoint_sec=excluded.checkpoint_sec,
                    error=excluded.error,
                    updated_at=excluded.updated_at
                """,
                (int(video_id), stage, status, float(progress), float(checkpoint_sec), error, now_iso),
            )
            self.conn.commit()

    def get_video_job(self, video_id: int, stage: str) -> dict | None:
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT video_id, stage, status, progress, checkpoint_sec, error, updated_at "
                "FROM video_jobs WHERE video_id = ? AND stage = ?",
                (int(video_id), stage),
            )
            row = c.fetchone()
            if not row:
                return None
            return {
                "video_id": int(row[0]),
                "stage": row[1],
                "status": row[2],
                "progress": float(row[3] or 0.0),
                "checkpoint_sec": float(row[4] or 0.0),
                "error": row[5],
                "updated_at": row[6],
            }

    def get_all_videos_paginated(self, offset: int = 0, limit: int = 50) -> list[dict]:
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT id, path, fast_hash, mtime, duration, width, height, codec, "
                "rotation, is_vfr, has_audio, audio_offset, status, vision_model_ver, "
                "thumb_path, proxy_path, error, indexed_at FROM videos ORDER BY id LIMIT ? OFFSET ?",
                (int(limit), max(0, int(offset))),
            )
            return [self._row_to_video_dict(r) for r in c.fetchall()]

    def count_videos(self) -> int:
        with self.lock:
            c = self.conn.cursor()
            return int(c.execute("SELECT COUNT(*) FROM videos").fetchone()[0])

    # ------------------------------------------------------------------
    # Video face tracks, person intervals & keyframes
    # ------------------------------------------------------------------

    def ensure_face_exists(self, face_id: int) -> None:
        now = time.time()
        with self.lock:
            c = self.conn.cursor()
            c.execute("INSERT OR IGNORE INTO faces(id, last_seen) VALUES(?, ?)", (int(face_id), now))
            c.execute("UPDATE faces SET last_seen = ? WHERE id = ?", (now, int(face_id)))
            self.conn.commit()

    def insert_face_track(
        self,
        video_id: int,
        face_id: int | None,
        start_sec: float,
        end_sec: float,
        quality: float,
        best_t: float,
        thumb_path: str | None,
        model_ver: str,
    ) -> int:
        resolved = self.resolve_face_id(face_id)[0] if face_id is not None else None
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                """
                INSERT INTO face_tracks(
                    video_id, face_id, start_sec, end_sec, quality, best_t, thumb_path, model_ver
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(video_id),
                    resolved,
                    float(start_sec),
                    float(end_sec),
                    float(quality),
                    float(best_t),
                    thumb_path,
                    model_ver,
                ),
            )
            track_id = int(c.lastrowid)
            self.conn.commit()
            return track_id

    def update_face_track_thumb(self, track_id: int, thumb_path: str) -> None:
        with self.lock:
            c = self.conn.cursor()
            c.execute("UPDATE face_tracks SET thumb_path = ? WHERE id = ?", (thumb_path, int(track_id)))
            self.conn.commit()

    def get_face_tracks_for_video(self, video_id: int) -> list[dict]:
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT id, video_id, face_id, start_sec, end_sec, quality, best_t, thumb_path, model_ver "
                "FROM face_tracks WHERE video_id = ? ORDER BY start_sec",
                (int(video_id),),
            )
            return [
                {
                    "id": int(r[0]),
                    "video_id": int(r[1]),
                    "face_id": int(r[2]) if r[2] is not None else None,
                    "start_sec": float(r[3]),
                    "end_sec": float(r[4]),
                    "quality": float(r[5] or 0.0),
                    "best_t": float(r[6] or 0.0),
                    "thumb_path": r[7],
                    "model_ver": r[8],
                }
                for r in c.fetchall()
            ]

    def replace_person_intervals(self, video_id: int, intervals: list[tuple[int, float, float]]) -> None:
        vid = int(video_id)
        with self.lock:
            c = self.conn.cursor()
            c.execute("DELETE FROM person_intervals WHERE video_id = ?", (vid,))
            if intervals:
                c.executemany(
                    "INSERT INTO person_intervals(video_id, face_id, start_sec, end_sec) VALUES(?, ?, ?, ?)",
                    [(vid, int(fid), float(s), float(e)) for fid, s, e in intervals],
                )
            self.conn.commit()

    def get_person_intervals_for_video(self, video_id: int) -> list[dict]:
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT video_id, face_id, start_sec, end_sec "
                "FROM person_intervals WHERE video_id = ? ORDER BY face_id, start_sec",
                (int(video_id),),
            )
            return [
                {
                    "video_id": int(r[0]),
                    "face_id": int(r[1]),
                    "start_sec": float(r[2]),
                    "end_sec": float(r[3]),
                }
                for r in c.fetchall()
            ]

    def _rebuild_person_intervals_locked(
        self,
        cursor: sqlite3.Cursor,
        video_id: int,
        merge_gap_sec: float = 3.0,
    ) -> int:
        vid = int(video_id)
        cursor.execute(
            "SELECT face_id, start_sec, end_sec FROM face_tracks "
            "WHERE video_id = ? AND face_id IS NOT NULL ORDER BY face_id, start_sec",
            (vid,),
        )
        rows = cursor.fetchall()
        merged: list[tuple[int, int, float, float]] = []
        for raw_fid, s, e in rows:
            fid = int(raw_fid)
            start = float(s)
            end = float(e)
            if merged and merged[-1][1] == fid and (start - merged[-1][3]) <= merge_gap_sec:
                prev_vid, prev_fid, prev_s, prev_e = merged[-1]
                merged[-1] = (prev_vid, prev_fid, prev_s, max(prev_e, end))
            else:
                merged.append((vid, fid, start, end))

        cursor.execute("DELETE FROM person_intervals WHERE video_id = ?", (vid,))
        if merged:
            cursor.executemany(
                "INSERT INTO person_intervals(video_id, face_id, start_sec, end_sec) VALUES(?, ?, ?, ?)",
                merged,
            )
        return len(merged)

    def rebuild_person_intervals(self, video_id: int, merge_gap_sec: float = 3.0) -> int:
        with self.lock:
            c = self.conn.cursor()
            count = self._rebuild_person_intervals_locked(c, video_id, merge_gap_sec=merge_gap_sec)
            self.conn.commit()
            return count

    def insert_video_keyframe(
        self,
        video_id: int,
        t: float,
        span_start: float,
        span_end: float,
        thumb_path: str | None = None,
    ) -> int:
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "INSERT INTO video_keyframes(video_id, t, span_start, span_end, thumb_path) "
                "VALUES(?, ?, ?, ?, ?)",
                (int(video_id), float(t), float(span_start), float(span_end), thumb_path),
            )
            kf_id = int(c.lastrowid)
            self.conn.commit()
            return kf_id

    def update_video_keyframe_thumb(self, kf_id: int, thumb_path: str) -> None:
        with self.lock:
            c = self.conn.cursor()
            c.execute("UPDATE video_keyframes SET thumb_path = ? WHERE id = ?", (thumb_path, int(kf_id)))
            self.conn.commit()

    def extend_video_keyframe_span(self, kf_id: int, new_span_end: float) -> None:
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "UPDATE video_keyframes SET span_end = MAX(span_end, ?) WHERE id = ?",
                (float(new_span_end), int(kf_id)),
            )
            self.conn.commit()

    def get_video_keyframes(self, video_id: int) -> list[dict]:
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT id, video_id, t, span_start, span_end, thumb_path "
                "FROM video_keyframes WHERE video_id = ? ORDER BY t",
                (int(video_id),),
            )
            return [
                {
                    "id": int(r[0]),
                    "video_id": int(r[1]),
                    "t": float(r[2]),
                    "span_start": float(r[3]),
                    "span_end": float(r[4]),
                    "thumb_path": r[5],
                }
                for r in c.fetchall()
            ]

    def get_video_keyframe(self, kf_id: int) -> dict | None:
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT id, video_id, t, span_start, span_end, thumb_path "
                "FROM video_keyframes WHERE id = ?",
                (int(kf_id),),
            )
            r = c.fetchone()
            if not r:
                return None
            return {
                "id": int(r[0]),
                "video_id": int(r[1]),
                "t": float(r[2]),
                "span_start": float(r[3]),
                "span_end": float(r[4]),
                "thumb_path": r[5],
            }

    def get_video_keyframes_by_ids(self, kf_ids: list[int]) -> list[dict]:
        if not kf_ids:
            return []
        with self.lock:
            c = self.conn.cursor()
            placeholders = ",".join("?" for _ in kf_ids)
            c.execute(
                f"SELECT id, video_id, t, span_start, span_end, thumb_path "
                f"FROM video_keyframes WHERE id IN ({placeholders})",
                [int(k) for k in kf_ids],
            )
            return [
                {
                    "id": int(r[0]),
                    "video_id": int(r[1]),
                    "t": float(r[2]),
                    "span_start": float(r[3]),
                    "span_end": float(r[4]),
                    "thumb_path": r[5],
                }
                for r in c.fetchall()
            ]

    def count_video_keyframes(self) -> int:
        with self.lock:
            c = self.conn.cursor()
            return int(c.execute("SELECT COUNT(*) FROM video_keyframes").fetchone()[0])

    def add_person_alias(self, face_id: int, alias: str) -> None:
        cleaned = alias.strip()
        if not cleaned:
            return
        canonical_id, _ = self.resolve_face_id(face_id)
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "INSERT OR IGNORE INTO person_aliases(face_id, alias) VALUES(?, ?)",
                (canonical_id, cleaned),
            )
            self.conn.commit()

    def get_person_aliases(self, face_id: int) -> list[str]:
        canonical_id, _ = self.resolve_face_id(face_id)
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                "SELECT alias FROM person_aliases WHERE face_id = ? ORDER BY alias",
                (canonical_id,),
            )
            return [r[0] for r in c.fetchall()]

    def get_all_person_aliases(self) -> list[tuple[int, str]]:
        with self.lock:
            c = self.conn.cursor()
            c.execute("SELECT face_id, alias FROM person_aliases ORDER BY alias")
            return [(int(r[0]), str(r[1])) for r in c.fetchall()]

    def get_people_in_video(self, video_id: int) -> list[dict]:
        with self.lock:
            c = self.conn.cursor()
            # Group intervals by face_id
            c.execute(
                """
                SELECT pi.face_id, f.name,
                       MIN(pi.start_sec) as first_seen,
                       SUM(pi.end_sec - pi.start_sec) as total_sec,
                       COUNT(pi.start_sec) as segment_count
                FROM person_intervals pi
                LEFT JOIN faces f ON f.id = pi.face_id
                WHERE pi.video_id = ?
                GROUP BY pi.face_id
                ORDER BY total_sec DESC
                """,
                (int(video_id),),
            )
            rows = c.fetchall()
            people: list[dict] = []
            for r in rows:
                fid = int(r[0])
                # Fetch intervals for this face
                c.execute(
                    "SELECT start_sec, end_sec FROM person_intervals WHERE video_id = ? AND face_id = ? ORDER BY start_sec",
                    (int(video_id), fid),
                )
                intvs = [{"start_sec": float(row[0]), "end_sec": float(row[1])} for row in c.fetchall()]
                # Check face_tracks for thumbnail in this video
                c.execute(
                    "SELECT thumb_path FROM face_tracks WHERE video_id = ? AND face_id = ? AND thumb_path IS NOT NULL LIMIT 1",
                    (int(video_id), fid),
                )
                t_row = c.fetchone()
                thumb = t_row[0] if t_row else None

                people.append({
                    "face_id": fid,
                    "name": r[1] or f"Person {fid}",
                    "thumb_path": thumb,
                    "total_sec": round(float(r[3]), 2),
                    "first_seen": round(float(r[2]), 2),
                    "segment_count": int(r[4]),
                    "intervals": intvs,
                })
            return people

    def get_videos_for_person(
        self,
        face_id: int,
        offset: int = 0,
        limit: int = 50,
        folder: str | None = None,
    ) -> list[dict]:
        canonical_id, _ = self.resolve_face_id(face_id)
        where_extra = ""
        params: list[object] = [canonical_id]
        if folder is not None and folder.strip():
            folder_sql, folder_params = _folder_match_clause(folder.strip(), column="v.path")
            where_extra = f" AND ({folder_sql})"
            params.extend(folder_params)
        params.extend([int(limit), max(0, int(offset))])

        with self.lock:
            c = self.conn.cursor()
            c.execute(
                f"""
                SELECT v.id, v.path, v.duration, v.width, v.height,
                       v.codec, v.thumb_path, v.proxy_path,
                       SUM(pi.end_sec - pi.start_sec) as total_sec,
                       COUNT(pi.start_sec) as interval_count
                FROM person_intervals pi
                JOIN videos v ON v.id = pi.video_id
                WHERE pi.face_id = ?{where_extra}
                GROUP BY v.id
                ORDER BY total_sec DESC
                LIMIT ? OFFSET ?
                """,
                params,
            )
            results: list[dict] = []
            for r in c.fetchall():
                vid = int(r[0])
                v_path = r[1]
                c.execute(
                    "SELECT start_sec, end_sec FROM person_intervals WHERE video_id = ? AND face_id = ? ORDER BY start_sec",
                    (vid, canonical_id),
                )
                intvs = [{"start_sec": float(row[0]), "end_sec": float(row[1])} for row in c.fetchall()]
                results.append({
                    "id": vid,
                    "path": v_path,
                    "filename": os.path.basename(v_path) if v_path else "",
                    "duration": float(r[2] or 0.0),
                    "width": int(r[3] or 0),
                    "height": int(r[4] or 0),
                    "fps": 30.0,
                    "codec": r[5],
                    "thumb_path": r[6],
                    "proxy_path": r[7],
                    "total_sec": round(float(r[8] or 0.0), 2),
                    "interval_count": int(r[9]),
                    "intervals": intvs,
                })
            return results

    def count_videos_for_person(self, face_id: int, folder: str | None = None) -> int:
        canonical_id, _ = self.resolve_face_id(face_id)
        where_extra = ""
        params: list[object] = [canonical_id]
        if folder is not None and folder.strip():
            folder_sql, folder_params = _folder_match_clause(folder.strip(), column="v.path")
            where_extra = f" AND ({folder_sql})"
            params.extend(folder_params)
        with self.lock:
            c = self.conn.cursor()
            c.execute(
                f"""
                SELECT COUNT(DISTINCT pi.video_id)
                FROM person_intervals pi
                JOIN videos v ON v.id = pi.video_id
                WHERE pi.face_id = ?{where_extra}
                """,
                params,
            )
            return int(c.fetchone()[0])
