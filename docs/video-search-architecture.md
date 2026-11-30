# SnapSort Text-to-Video Search Architecture & Pipeline

Local, offline-first text-to-video search, face tracking, semantic scene indexing, and MCP integration for SnapSort. All decoding (`PyAV`), vision inference (`YuNet`, `SFace`, `CLIP ViT-B/32` via `onnxruntime`), metadata (`SQLite WAL`), and vector search (`FAISS`) run strictly on-device.

---

## 1. Core Architectural Principles

1. **100% Offline & Privacy-First:** Zero cloud uploads, telemetry, or external inference calls.
2. **Single-Pass Streaming Decode:** Videos are decoded in one sequential pass via `PyAV` into an in-memory bounded queue (`queue_size=64`); raw frames are never written to disk.
3. **Unified Photo + Video Person Identities:** Video face tracks match against the same `faces.index` and `faces` / `face_merges` tables used by photos—naming or merging a person once applies everywhere.
4. **Resumable Serialized Indexing:** Long videos checkpoint atomically every `300.0` seconds (`CHECKPOINT_INTERVAL_SEC`) so crashes or restarts never lose progress.
5. **Hybrid Temporal-Overlap Search:** Natural queries like `"Abhishek jumping into the water"` or `"Chandler smiling"` split into person identity + visual action and intersect person intervals with CLIP scene windows.
6. **Strict MCP Privacy Boundaries:** AI clients access videos through a 13-tool `stdio` proxy (`backend/mcp_server.py`) with private on-screen viewing (`open_in_viewer`) by default and explicit user confirmation + server-side gating for `get_video_keyframe_preview`.

---

## 2. Whole-System Architecture

```mermaid
flowchart TB
  subgraph Desktop["Desktop App (Electron + React + Zustand)"]
    Gallery["Gallery & VideoGrid"]
    Viewer["VideoViewer + VideoTimeline"]
    McpOverlay["McpViewer (Private Option 1)"]
    SettingsUI["Settings (Video + MCP Policy)"]
    ElectronMain["desktop/electron/main.ts (Bearer Header + IPC)"]
  end

  subgraph Backend["Single-Owner FastAPI Backend (backend/api.py)"]
    Auth["Security Middleware (127.0.0.1 + Bearer Token)"]
    Routes["REST + Range 206 Streaming (/api/videos, /media/video)"]
    Controller["Controller (backend/controller.py)"]
    VideoMgr["VideoIndexingManager (backend/video_pipeline.py)"]
  end

  subgraph Engine["Local Vision & Search Engine (CPU ONNX)"]
    Probe["video_probe.py (PyAV + 1 MiB Fast Hash)"]
    Decoder["video_decoder.py (2 FPS, 960px, CutDetector)"]
    Faces["video_faces.py (YuNet + Quality Gate + Hungarian + SFace)"]
    Scenes["video_scenes.py (CLIP ViT-B/32 + 0.92 Cosine Dedup)"]
    Search["video_search.py (parse_video_query + Temporal Overlap)"]
  end

  subgraph Storage["On-Device Storage (data/)"]
    DB[("faces.db (SQLite WAL)")]
    FaceIdx[("faces.index (FAISS 128D)")]
    ClipIdx[("clip.index + video_clip.index (FAISS 512D)")]
    Thumbs["video_thumbs/ & video_proxies/"]
    Policy["mcp-policy.json + video-settings.json"]
  end

  subgraph MCP["AI Client Integration"]
    Agent["AI Client (agy / Claude / Cursor / VS Code)"]
    McpStdio["backend/mcp_server.py (13 stdio tools)"]
  end

  Gallery & Viewer & SettingsUI <--> ElectronMain
  ElectronMain <-->|"Loopback HTTP + Bearer"| Auth
  Auth --> Routes
  Routes --> Controller
  Routes --> Search
  Controller --> VideoMgr
  VideoMgr --> Probe --> Decoder
  Decoder --> Faces & Scenes
  Faces <--> FaceIdx
  Faces --> DB
  Scenes --> ClipIdx
  Scenes --> DB & Thumbs
  Search <--> DB & ClipIdx
  Agent <-->|"stdio JSON-RPC 2.0"| McpStdio
  McpStdio -->|"Loopback HTTP + Bearer"| Auth
  ElectronMain -.->|"Writes 0600 policy"| Policy
  ElectronMain <-->|"1s Poll / IPC mcp:open-viewer"| McpOverlay
```

---

## 3. End-to-End User Flow

### 3.1 Desktop Search & Playback Flow

```mermaid
flowchart TD
  U1["1. User selects folder in SnapSort"] --> U2["2. Background queue indexes photos & probes videos"]
  U2 --> U3["3. Video becomes searchable progressively at checkpoints / completion"]
  U3 --> U4["4. User types natural query: 'Abhishek jumping into the water'"]
  U4 --> U5["5. VideoGrid displays matching videos with Best Timestamp + Matched Moment badge"]
  U5 --> U6["6. User clicks a video card"]
  U6 --> U7["7. VideoViewer opens & auto-seeks to matched timestamp (e.g. 00:50)"]
  U7 --> U8["8. User drags YouTube-style scrubber knob or clicks Person-Head intervals"]
  U8 --> U9["9. On-screen person lanes highlight; off-screen lanes dim; HUD shows live names"]
  U7 --> U10{"Browser decodes stream?"}
  U10 -->|"Yes (H.264/MP4/WebM)"| U11["Direct HTTP 206 Range playback"]
  U10 -->|"No (HEVC/unsupported codec)"| U12["Auto-transcode 720p H.264 proxy & hot-swap stream"]
```

### 3.2 Desktop & MCP Interaction Sequence

```mermaid
sequenceDiagram
  autonumber
  actor User
  participant UI as VideoGrid / VideoViewer
  participant API as FastAPI (api.py)
  participant Engine as VideoSearchEngine
  participant DB as SQLite + video_clip.index

  User->>UI: Enter query "Chandler smiling"
  UI->>API: GET /api/videos/search?q=Chandler+smiling
  API->>Engine: search_videos(query)
  Engine->>DB: parse_video_query -> resolve person_id (Chandler)
  Engine->>DB: Fetch person_intervals for Chandler
  Engine->>DB: Embed "smiling" -> FAISS search_subset on video_clip.index
  Engine->>Engine: Intersect Person Intervals ∩ Scene Moments -> rank hits
  Engine-->>API: Video results + best_timestamp + matched_moments
  API-->>UI: JSON results
  User->>UI: Click video card
  UI->>API: GET /api/videos/{id}/timeline?query=Chandler+smiling
  API-->>UI: Cuts, people intervals, keyframes, search_hits
  UI->>API: GET /media/video/{id} (HTTP Range: bytes=...)
  API-->>UI: 206 Partial Content stream
  User->>UI: Drag scrubber knob to new timestamp
  UI->>UI: Pause playback, throttle frame seeks (45ms), resume on drop
```

---

## 4. High-Level Processing Pipeline

```mermaid
flowchart LR
  S1["Stage 1: Discovery & Probe (video_probe.py)"] --> S2["Stage 2: Single-Pass Decode (video_decoder.py)"]
  S2 --> S3A["Stage 3A: Face Track & Cluster (video_faces.py)"]
  S2 --> S3B["Stage 3B: Scene Index & Dedup (video_scenes.py)"]
  S3A --> S4["Stage 4: Checkpoints & Atomic Save (video_pipeline.py)"]
  S3B --> S4
  S4 --> S5["Stage 5: Temporal Search (video_search.py)"]
  S5 --> S6["Stage 6: Range 206 Stream & MCP (api.py + mcp_server.py)"]
```

| Stage | Module | Input | Output | Key Constraint |
| --- | --- | --- | --- | --- |
| **1. Probe** | `backend/video_probe.py` | Video path | `VideoMetadata`, `1 MiB` fast hash | Handles moves/renames without re-indexing |
| **2. Decode** | `backend/video_decoder.py` | Container stream | `DecodedSample` @ `2 FPS`, `960px` | Bounded `queue_size=64`; zero disk frames |
| **3A. Faces** | `backend/video_faces.py` | RGB frames | `face_tracks`, `person_intervals` | Quality gate + Hungarian tracking + `faces.index` |
| **3B. Scenes** | `backend/video_scenes.py` | RGB frames | `video_keyframes`, `video_clip.index` | `0.92` cosine dedup + `256px` JPEG thumbs |
| **4. Persist** | `backend/video_pipeline.py` | DB & FAISS state | Crash-safe checkpoints every `300s` | `RLock` + temp + `fsync` + `os.replace()` |
| **5. Search** | `backend/video_search.py` | Natural text query | Ranked videos + `search_hits` | Person intervals ∩ CLIP scene windows |
| **6. Serve** | `backend/api.py`, `mcp_server.py` | HTTP / stdio JSON-RPC | `206` stream, `720p` proxy, 13 tools | Loopback + Bearer auth + MCP policy gate |

---

## 5. Low-Level Pipeline Deep Dive

### 5.1 Fast Probe & Single-Pass Decoder

Implemented in `backend/video_probe.py` and `backend/video_decoder.py`.

1. **Fast Content Identity (`compute_fast_hash`):** Hashes the first `512 KiB`, last `512 KiB` (`_FAST_HASH_BYTES = 1 MiB`), and file byte length instead of hashing multi-gigabyte files. Moved or renamed files keep their existing `videos` row via `update_video_path_and_mtime`.
2. **Metadata Probe (`probe_video`):** Extracts `duration`, `width`, `height`, `fps`, `codec`, `rotation` (`0/90/180/270`), and `start_time_sec` using `PyAV`.
3. **Producer-Consumer Decode (`decode_video_frames`):**
   - Runs `PyAV` on a producer thread with `stream.thread_type = "AUTO"` and `decode_threads = 1` (configurable in Video Settings).
   - Samples at `target_fps = 2.0` (`0.5s` step), normalizes rotation (`apply_rotation`), and scales down to `long_side = 960`.
   - Emits `DecodedSample(t, rgb, want_face, want_clip, cut_before)` into a bounded `queue.Queue(maxsize=64)` so memory stays flat on 4K files.
4. **Shot-Cut Detection (`CutDetector`):** Computes 32-bin histograms on `160×90` grayscale frames and detects a cut when L1 diff exceeds `min_diff = 0.15` and `mult = 3.0 × rolling_mean(window=30)` with `min_gap_sec = 1.0`.

```mermaid
flowchart LR
  File["Video File on Disk"] --> Hash["1 MiB Fast Hash + PyAV Probe"]
  Hash --> PyAV["PyAV Decode Thread (thread_count=1)"]
  PyAV --> Sample["2 FPS PTS Sampler + Rotation Fix + 960px Resize"]
  Sample --> Cut["CutDetector (160x90 32-bin Histogram)"]
  Sample --> Q["Bounded Queue (maxsize=64)"]
  Cut -->|"cut_before flag"| Q
  Q --> Consumer["Vision Consumer Thread"]
```

---

### 5.2 Face Quality Gating, Hungarian Tracking & Cluster Matching

Implemented in `backend/video_faces.py`.

```mermaid
flowchart TD
  F1["YuNet Face Detection on 960px Frame"] --> F2["5-Point Affine Alignment (align_face_crop)"]
  F2 --> F3{"Luminance Gate: 35.0 <= mean <= 245.0"}
  F3 -->|"Fail"| Drop["Discard Blurry/Black Frame Crop"]
  F3 -->|"Pass"| F4["Score Quality Q = 0.4*sharpness + 0.3*frontal + 0.2*det_score + 0.1*size"]
  F4 --> F5["Hungarian Assignment (linear_sum_assignment): IoU >= 0.30 or center <= 0.50*diag"]
  F5 --> F6["Keep top crops + 10s window crops per FaceTrack (max_missed=3)"]
  F6 -->|"Track closes"| F7["Average L2-normalized SFace 128D Embeddings"]
  F7 --> F8{"Match shared faces.index: sim >= 0.363 & margin >= 0.03"}
  F8 -->|"Match"| F9["Resolve via face_merges -> assign existing face_id"]
  F8 -->|"No match & hits >= 2 & Q >= 0.25"| F10["Create new face cluster + add to faces.index"]
  F9 & F10 --> F11["Merge same-person tracks within 3.0s -> person_intervals"]
```

**Exact Constants (`backend/video_faces.py`):**
- `MIN_LUMINANCE = 35.0`, `MAX_LUMINANCE = 245.0`
- `QUALITY_WEIGHTS = (0.4, 0.3, 0.2, 0.1)` (sharpness via Laplacian variance, eye-nose symmetry frontality, YuNet detection confidence, face width ratio)
- `TRACK_IOU_THRESH = 0.30`, `TRACK_CENTER_RATIO = 0.50`, `TRACK_MAX_MISSED = 3`
- `MATCH_COSINE_THRESHOLD = 0.363`, `MATCH_MARGIN = 0.03`
- `NEW_CLUSTER_MIN_HITS = 2`, `NEW_CLUSTER_MIN_QUALITY = 0.25`
- `INTERVAL_MERGE_GAP_SEC = 3.0`

---

### 5.3 Semantic Scene Indexing & Cosine Deduplication

Implemented in `backend/video_scenes.py`.

1. **CLIP Embedding (`VideoSceneIndexer.process_frame`):** Computes a `512D` L2-normalized `CLIP ViT-B/32` vector (`clip_processor.embed_rgb_array`) for each sampled frame.
2. **Cosine Deduplication (`SCENE_DEDUP_COSINE = 0.92`):** If `dot(vec, _last_vec) >= 0.92`, the frame is skipped from FAISS and instead extends the previous keyframe's `span_end` to `t + 2.5s` (`KEYFRAME_SPAN_PAD = 2.5`). Static shots collapse into a single keyframe.
3. **Thumbnailing & Cover Selection:** Distinct keyframes are saved as `256px`-wide JPEG (`quality=78`, atomic temp + `os.replace()`) in `data/video_thumbs/<video_id>/<kf_id>.jpg` and added to `video_clip.index`. If keyframe #1 is dark (`mean < 20.0`), keyframe #2 replaces it as `cover_thumb_path`.

---

### 5.4 Hybrid Temporal-Overlap Query Engine

Implemented in `backend/video_search.py`.

```mermaid
flowchart TD
  Q["Natural Query: 'Abhishek jumping into the water'"] --> Parse["parse_video_query(query, db)"]
  Parse -->|"Match faces.name + person_aliases + face_merges"| Mode{"Query Classification"}
  Mode -->|"person_only (e.g. 'Chandler')"| M1["Score = 1.0, return merged person_intervals"]
  Mode -->|"scene_only (e.g. 'people in coffee shop')"| M2["Embed query -> FAISS search_subset on video_clip.index"]
  Mode -->|"person_and_scene (e.g. 'Chandler smiling')"| M3["Strip person tokens & filler -> embed scene phrase"]
  M3 --> FHit["Fetch person_intervals for target face_id"]
  M3 --> SHit["FAISS search_subset on candidate videos' keyframes"]
  FHit & SHit --> Intersect["Temporal Overlap: [iv.start-2s, iv.end+2s] ∩ [kf.span_start-2s, kf.span_end+2s]"]
  Intersect --> Merge["Merge hits within 4.0s gap -> pick best_timestamp"]
  M1 & M2 & Merge --> Rank["Threshold filter (min=0.20, delta=0.06) + Rank videos"]
```

**Key Search Parameters (`backend/video_search.py`):**
- `MOMENT_EXPAND_SEC = 2.0`: Expands person/keyframe boundaries by ±2.0s before intersection so slightly staggered action & face frames still align.
- `MOMENT_MERGE_GAP_SEC = 4.0`: Merges adjacent matching moments into clean chapters.
- `DEFAULT_MIN_SCORE = 0.20`, `RELATIVE_THRESHOLD_DELTA = 0.06`: Filters low-confidence CLIP noise while keeping near-top matches.

---

### 5.5 Resumable Checkpoints, Settings & H.264 Proxy Fallback

Implemented in `backend/video_pipeline.py`.

1. **Serialized Video Queue (`VideoIndexingManager`):** Processes one video at a time on a background worker thread with `threading.Event` cancellation on shutdown or folder removal.
2. **300-Second Checkpoints (`CHECKPOINT_INTERVAL_SEC = 300.0`):** Flushes SQLite WAL + `faces.index` + `video_clip.index` (`temp + fsync + os.replace()`) and updates `checkpoint_sec` in `videos`.
3. **Crash Recovery:** On resume, `clear_video_vision_data_after(video_id, checkpoint_sec)` rolls back any partial uncommitted tail after `checkpoint_sec` and restarts PyAV decode at `checkpoint_sec`.
4. **Automatic 720p H.264 Proxy (`transcode_h264_proxy`):** If Chromium/Electron cannot decode a file (e.g., HEVC/MKV/MOV), `VideoViewer` triggers `POST /api/videos/{id}/proxy`. PyAV transcodes a `720p` `libx264` (`faststart`) MP4 into `data/video_proxies/<video_id>.mp4` while preserving PTS timestamps and draining buffered encoder packets.

---

### 5.6 Database Schema & Storage Layout

```mermaid
erDiagram
  videos ||--o{ video_cuts : "has"
  videos ||--o{ video_keyframes : "has"
  videos ||--o{ face_tracks : "has"
  videos ||--o{ person_intervals : "has"
  videos ||--o{ video_jobs : "tracks"
  faces ||--o{ face_tracks : "identifies"
  faces ||--o{ person_intervals : "summarizes"
  faces ||--o{ person_aliases : "aliases"
  faces ||--o{ face_merges : "merges"

  videos {
    int id PK
    text path
    text fast_hash
    real duration
    text codec
    text status
    real checkpoint_sec
    text proxy_path
  }
  video_keyframes {
    int id PK
    int video_id FK
    real t
    real span_start
    real span_end
    text thumb_path
  }
  face_tracks {
    int id PK
    int video_id FK
    int face_id FK
    real start_sec
    real end_sec
    real quality
    text thumb_path
  }
  person_intervals {
    int id PK
    int video_id FK
    int face_id FK
    real start_sec
    real end_sec
    real best_t
  }
```

**Vector Index Files (`data/`):**
- `faces.index` — Shared 128D SFace index for both photos and video face tracks.
- `clip.index` — 512D CLIP index for photos.
- `video_clip.index` — 512D CLIP index for deduplicated `video_keyframes.id`.

---

### 5.7 REST API, Streaming & MCP Tools

| Surface | Endpoint / Tool | Purpose |
| --- | --- | --- |
| **Gallery & Search** | `GET /api/videos`, `GET /api/videos/search` | List indexed videos or run hybrid temporal search |
| **Timeline & Faces** | `GET /api/videos/{id}/timeline`, `GET /api/videos/{id}/faces` | Cuts, person intervals, keyframes, search hits |
| **Media Streaming** | `GET /media/video/{id}` | HTTP `206 Partial Content` byte-range streaming |
| **Proxy & Settings** | `POST/GET /api/videos/{id}/proxy`, `GET/PUT /api/settings/video` | H.264 proxy transcode & video indexing settings |
| **MCP Tools (4 new + 1 upgraded)** | `search_videos`, `get_person_videos`, `get_video_timeline`, `get_video_keyframe_preview`, `open_in_viewer` | 13 total stdio MCP tools with Option 1 private viewer (`timestamp_sec`) & Option 2 opt-in preview |

---

## 6. Verified Performance & Live Results

1. **Benchmark (`scripts/benchmark_video.py --quick`):**
   - `10,000`-keyframe synthetic search latency: **`114.16 ms` p95** (target `< 300 ms`).
   - Timestamp alignment error: **`0.5 s`** (target `<= 3.0 s`).
   - Random byte-range seek latency: **`77.47 ms` max** (target `<= 1000 ms`).
2. **Live Verification (`4` *Friends* Clips via `mcp_server.py`):**
   - Person-only queries (`"Chandler"`, `"Rachel"`): **`5.53 ms` – `5.65 ms`**.
   - Hybrid / semantic queries (`"Ross couch"`, `"Chandler smiling"`, `"people in coffee shop"`): **`38.67 ms` – `55.06 ms`**.
   - Security audit: `get_video_keyframe_preview(user_confirmed_preview=False)` blocked with `isError=True`; `13/13` MCP tools verified.
