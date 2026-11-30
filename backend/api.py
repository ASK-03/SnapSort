import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from PIL import Image, ImageEnhance, ImageOps
import pillow_heif
from pydantic import BaseModel, Field
import uvicorn

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from mcp_runtime import (
    APP_VERSION,
    BACKEND_LOCK_FILENAME,
    PROTOCOL_VERSION,
    FileLockError,
    file_lock,
    is_path_within_approved_roots,
    is_pid_alive,
    load_policy,
    read_audit_log,
    remove_runtime_info_if_matches,
    write_runtime_info,
)

pillow_heif.register_heif_opener()  # lets Image.open() decode .heic/.heif in the main process

logger = logging.getLogger(__name__)


def _parse_cli_arg(name: str, default: str) -> str:
    """Read --name VALUE from sys.argv, falling back to *default*."""
    if name in sys.argv:
        idx = sys.argv.index(name)
        if idx + 1 < len(sys.argv):
            return sys.argv[idx + 1]
    return default


def _parse_cli_flag(name: str) -> bool:
    return name in sys.argv


DATA_DIR = _parse_cli_arg(
    "--data-dir",
    os.environ.get("SNAPSORT_DATA_DIR", os.path.join(_BACKEND_DIR, "..", "data")),
)
MODELS_DIR = _parse_cli_arg(
    "--models-dir",
    os.environ.get("SNAPSORT_MODELS_DIR", os.path.join(_BACKEND_DIR, "..", "models")),
)
IS_HEADLESS = _parse_cli_flag("--headless") or os.environ.get("SNAPSORT_HEADLESS") == "1"
IDLE_TIMEOUT = int(_parse_cli_arg("--idle-timeout", os.environ.get("SNAPSORT_IDLE_TIMEOUT", "300")))
INSTANCE_ID = _parse_cli_arg("--instance-id", os.environ.get("SNAPSORT_INSTANCE_ID", str(uuid.uuid4())))
BIND_PORT = int(_parse_cli_arg("--port", os.environ.get("SNAPSORT_PORT", "8000")))

os.makedirs(DATA_DIR, exist_ok=True)
os.environ["SNAPSORT_DATA_DIR"] = os.path.abspath(DATA_DIR)
os.environ["SNAPSORT_MODELS_DIR"] = os.path.abspath(MODELS_DIR)

_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "testserver", "::1", "[::1]"}


def _publish_runtime_if_needed(app_instance: FastAPI) -> None:
    data_dir = app_instance.state.data_dir
    policy = load_policy(data_dir)
    if app_instance.state.mode == "headless" or policy["mcp_enabled"]:
        write_runtime_info(
            data_dir,
            {
                "version": 1,
                "mode": app_instance.state.mode,
                "app_version": APP_VERSION,
                "protocol_version": PROTOCOL_VERSION,
                "port": app_instance.state.port,
                "instance_id": app_instance.state.instance_id,
                "token": app_instance.state.token,
                "data_dir": os.path.realpath(data_dir),
                "pid": os.getpid(),
                "started_at": app_instance.state.started_at,
            },
        )
    else:
        remove_runtime_info_if_matches(data_dir, app_instance.state.instance_id)


async def _watchdog_loop(app_instance: FastAPI) -> None:
    try:
        while True:
            sleep_s = min(5.0, max(0.5, float(app_instance.state.idle_timeout) / 2.0))
            await asyncio.sleep(sleep_s)
            ctrl = getattr(app_instance.state, "controller", None)
            if ctrl is not None:
                ctrl.shutdown_idle_pool()

            if app_instance.state.desktop_attached and app_instance.state.desktop_pid:
                if not is_pid_alive(app_instance.state.desktop_pid):
                    logger.warning(
                        "Desktop PID %s exited unexpectedly; transitioning backend state",
                        app_instance.state.desktop_pid,
                    )
                    app_instance.state.desktop_attached = False
                    app_instance.state.desktop_pid = None
                    is_busy = bool(ctrl and (ctrl.is_scanning or ctrl.video_manager.is_indexing))
                    if is_busy:
                        app_instance.state.mode = "headless"
                        _publish_runtime_if_needed(app_instance)

            if not app_instance.state.desktop_attached:
                is_scanning = bool(ctrl and (ctrl.is_scanning or ctrl.video_manager.is_indexing))
                idle_elapsed = time.monotonic() - app_instance.state.last_activity_ts
                if not is_scanning and idle_elapsed >= app_instance.state.idle_timeout:
                    logger.info("Headless idle timeout (%ds) reached; shutting down", app_instance.state.idle_timeout)
                    srv = getattr(app_instance.state, "uvicorn_server", None)
                    if srv is not None:
                        srv.should_exit = True
                    break
    except asyncio.CancelledError:
        pass


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    data_dir = os.path.abspath(os.environ.get("SNAPSORT_DATA_DIR", DATA_DIR))
    os.makedirs(data_dir, exist_ok=True)
    os.environ["SNAPSORT_DATA_DIR"] = data_dir

    headless = _parse_cli_flag("--headless") or os.environ.get("SNAPSORT_HEADLESS") == "1"
    idle_timeout = int(os.environ.get("SNAPSORT_IDLE_TIMEOUT", str(IDLE_TIMEOUT)))
    instance_id = os.environ.get("SNAPSORT_INSTANCE_ID", INSTANCE_ID)
    token = os.environ.get("SNAPSORT_API_TOKEN") or secrets.token_urlsafe(32)
    port = int(os.environ.get("SNAPSORT_PORT", str(BIND_PORT)))
    desktop_pid_raw = os.environ.get("SNAPSORT_DESKTOP_PID")
    desktop_pid = int(desktop_pid_raw) if desktop_pid_raw and desktop_pid_raw.isdigit() else None

    lock_cm = file_lock(os.path.join(data_dir, BACKEND_LOCK_FILENAME), non_blocking=True)
    try:
        lock_cm.__enter__()
    except FileLockError:
        logger.error("Another SnapSort backend already holds %s", BACKEND_LOCK_FILENAME)
        raise RuntimeError("SnapSort backend lock is already held for this library")

    app_instance.state.data_dir = data_dir
    app_instance.state.instance_id = instance_id
    app_instance.state.token = token
    app_instance.state.port = port
    app_instance.state.idle_timeout = idle_timeout
    app_instance.state.mode = "headless" if headless else "desktop"
    app_instance.state.desktop_attached = not headless
    app_instance.state.desktop_pid = desktop_pid
    app_instance.state.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    app_instance.state.last_activity_ts = time.monotonic()
    app_instance.state.last_mcp_ts = 0.0
    app_instance.state.preview_timestamps = []
    app_instance.state.viewer_request = None

    from controller import Controller

    ctrl = Controller(data_dir=data_dir, headless=headless)
    app_instance.state.controller = ctrl
    _publish_runtime_if_needed(app_instance)

    watchdog_task = asyncio.create_task(_watchdog_loop(app_instance))
    try:
        yield
    finally:
        watchdog_task.cancel()
        try:
            await watchdog_task
        except asyncio.CancelledError:
            pass
        ctrl.shutdown()
        app_instance.state.controller = None
        remove_runtime_info_if_matches(data_dir, instance_id)
        lock_cm.__exit__(None, None, None)


app = FastAPI(title="SnapSort API", lifespan=lifespan)

# Strict loopback + packaged Electron file:// CORS policy
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^(https?://(localhost|127\.0\.0\.1)(:\d+)?|file://)$",
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-SnapSort-Client"],
)


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    host_header = (request.headers.get("host") or "").split(":")[0].lower()
    if host_header and host_header not in _ALLOWED_HOSTS:
        return JSONResponse({"detail": "Forbidden host header"}, status_code=403)

    if request.method != "OPTIONS" and (
        request.url.path.startswith("/api/") or request.url.path.startswith("/media/")
    ):
        expected = getattr(app.state, "token", None)
        auth_header = request.headers.get("authorization") or ""
        token_param = request.query_params.get("token") or ""
        supplied = None
        if auth_header.startswith("Bearer "):
            supplied = auth_header[7:]
        elif token_param:
            supplied = token_param

        if not expected or not supplied or not hmac.compare_digest(supplied, expected):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)

        now = time.monotonic()
        app.state.last_activity_ts = now
        if (
            request.headers.get("x-snapsort-client") == "mcp"
            or request.url.path.startswith("/api/mcp/")
        ):
            app.state.last_mcp_ts = now

    return await call_next(request)


def controller():
    ctrl = getattr(app.state, "controller", None)
    if ctrl is None:
        raise RuntimeError("Controller not initialised")
    return ctrl


def _preview_cache_dir() -> str:
    d = os.path.join(os.path.abspath(app.state.data_dir), "previews")
    os.makedirs(d, exist_ok=True)
    return d


class ScanRequest(BaseModel):
    folder_path: str


class AttachRequest(BaseModel):
    desktop_pid: int | None = None


class McpScanRequest(BaseModel):
    folder_path: str
    wait_seconds: float = 0.0


class McpViewerItem(BaseModel):
    path: str
    timestamp_sec: float | None = None


class McpViewerOpenRequest(BaseModel):
    paths: list[str] | None = None
    items: list[McpViewerItem] | None = None
    timestamp_sec: float | None = None
    query: str | None = None


@app.get("/api/status")
async def get_status():
    """Health and identity check for Electron and MCP adapter."""
    ctrl = getattr(app.state, "controller", None)
    return {
        "status": "ok",
        "initialised": ctrl is not None,
        "instance_id": getattr(app.state, "instance_id", INSTANCE_ID),
        "data_dir": os.path.realpath(getattr(app.state, "data_dir", DATA_DIR)),
        "mode": getattr(app.state, "mode", "desktop"),
        "app_version": APP_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "desktop_attached": getattr(app.state, "desktop_attached", False),
        "indexing_in_progress": bool(ctrl and ctrl.is_scanning),
        "active_scan_id": ctrl.active_job_id if ctrl else None,
    }


@app.post("/api/client/attach")
async def attach_client(req: AttachRequest):
    """Attach Electron UI to a running backend instance."""
    app.state.desktop_attached = True
    app.state.desktop_pid = req.desktop_pid
    app.state.mode = "desktop"
    _publish_runtime_if_needed(app)
    ctrl = controller()
    return {
        "status": "attached",
        "mode": app.state.mode,
        "indexing_in_progress": ctrl.is_scanning,
        "active_scan_id": ctrl.active_job_id,
    }


@app.post("/api/client/heartbeat")
async def client_heartbeat():
    app.state.last_activity_ts = time.monotonic()
    return {"status": "ok"}


@app.post("/api/client/detach")
async def detach_client():
    """Detach Electron UI; keep running headless if a scan or headless MCP session is active."""
    app.state.desktop_attached = False
    app.state.desktop_pid = None
    ctrl = controller()
    policy = load_policy(app.state.data_dir)
    recent_mcp = (time.monotonic() - app.state.last_mcp_ts) < 30.0
    if ctrl.is_scanning or (policy["headless_enabled"] and recent_mcp):
        app.state.mode = "headless"
        _publish_runtime_if_needed(app)
        return {"action": "continuing_headless"}

    srv = getattr(app.state, "uvicorn_server", None)
    if srv is not None:
        srv.should_exit = True
    return {"action": "shutting_down"}


@app.post("/api/shutdown")
async def shutdown_backend():
    srv = getattr(app.state, "uvicorn_server", None)
    if srv is not None:
        srv.should_exit = True
    return {"status": "shutting_down"}


@app.post("/api/mcp/policy/sync")
async def sync_mcp_policy():
    """Re-read mcp-policy.json written by Electron UI and update discovery visibility."""
    policy = load_policy(app.state.data_dir)
    _publish_runtime_if_needed(app)
    return {"status": "ok", "policy": policy}


@app.post("/api/scan")
async def start_scan(req: ScanRequest):
    """Start or enqueue scanning a directory (for Electron UI)."""
    if not os.path.exists(req.folder_path) or not os.path.isdir(req.folder_path):
        raise HTTPException(status_code=400, detail="Invalid folder path")

    res = await asyncio.to_thread(controller().scan_folder, req.folder_path)
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])
    return res


@app.get("/api/progress")
async def get_progress(scan_id: str | None = None):
    """Get current or specific scanning progress."""
    ctrl = controller()
    job = ctrl.get_job_status(scan_id) if scan_id else ctrl.get_job_status(None)
    if scan_id and job.get("error"):
        raise HTTPException(status_code=404, detail=job["error"])
    return {
        "is_scanning": ctrl.is_scanning,
        "total_images": ctrl.total_images,
        "processed_images": ctrl.processed_images,
        "pending_tasks": ctrl.pending_tasks,
        "active_scan_id": ctrl.active_job_id,
        "job": job,
        "video_indexing": ctrl.video_manager.get_progress(),
    }


@app.get("/api/stats")
async def get_stats():
    """Get library statistics plus active scan state."""
    ctrl = controller()
    stats = ctrl.db.get_stats()
    return {
        **stats,
        "indexing_in_progress": ctrl.is_scanning,
        "video_indexing_in_progress": ctrl.video_manager.is_indexing,
        "active_scan_id": ctrl.active_job_id,
    }


@app.get("/api/images")
async def get_images(offset: int = 0, limit: int = 50):
    """Fetch paginated list of all images."""
    images = controller().db.get_all_images_paginated(offset, limit)
    return {"images": images}


@app.get("/api/images/faces")
async def get_faces_in_image(image_path: str):
    """Get all face IDs and names found in an indexed image."""
    ctrl = controller()
    resolved = None
    for candidate in (image_path, os.path.realpath(image_path)):
        if ctrl.db.get_image_id(candidate) is not None:
            resolved = candidate
            break
    if resolved is None:
        raise HTTPException(status_code=404, detail="Image not found in index")

    face_ids = ctrl.get_faces_in_image(resolved)
    result = []
    for fid in face_ids:
        name = ctrl.db.get_face_name(fid)
        result.append({"id": fid, "name": name})
    return {"faces": result}


class EditAdjustments(BaseModel):
    light: float = 0.0
    contrast: float = 0.0
    saturation: float = 0.0
    warmth: float = 0.0


class CropRect(BaseModel):
    x: float = 0.0
    y: float = 0.0
    w: float = 1.0
    h: float = 1.0


class SaveEditRequest(BaseModel):
    source_path: str
    mode: Literal["copy", "replace"] = "copy"
    crop: CropRect | None = None
    rotate_deg: int = 0
    flip_h: bool = False
    flip_v: bool = False
    straighten_deg: float = 0.0
    filter_preset: Literal["original", "vivid", "warm", "cool", "mono", "noir"] = "original"
    adjustments: EditAdjustments = Field(default_factory=EditAdjustments)


_FILTER_DELTAS: dict[str, dict[str, float | bool]] = {
    "original": {},
    "vivid": {"contrast": 15.0, "saturation": 35.0},
    "warm": {"warmth": 35.0, "saturation": 10.0},
    "cool": {"warmth": -35.0, "contrast": 8.0},
    "mono": {"grayscale": True, "contrast": 8.0},
    "noir": {"grayscale": True, "contrast": 35.0, "light": -8.0},
}

_EXT_TO_PIL_FORMAT = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
    ".webp": "WEBP",
    ".bmp": "BMP",
    ".tif": "TIFF",
    ".tiff": "TIFF",
}


def _next_edited_copy_path(real_path: str, ext: str) -> str:
    stem, _ = os.path.splitext(real_path)
    candidate = f"{stem}_edited{ext}"
    index = 2
    while os.path.exists(candidate):
        candidate = f"{stem}_edited_{index}{ext}"
        index += 1
    return candidate


def _extract_normalized_exif(img: Image.Image) -> bytes | None:
    raw_exif = img.info.get("exif")
    if not raw_exif:
        return None
    try:
        exif = img.getexif()
        exif[274] = 1  # Reset Orientation after applying exif_transpose to pixels
        return exif.tobytes()
    except Exception:
        return raw_exif


def _apply_tone_and_color(rgb: Image.Image, req: SaveEditRequest) -> Image.Image:
    preset = _FILTER_DELTAS.get(req.filter_preset, {})
    light = max(-100.0, min(100.0, req.adjustments.light + float(preset.get("light", 0.0))))
    contrast = max(-100.0, min(100.0, req.adjustments.contrast + float(preset.get("contrast", 0.0))))
    saturation = max(-100.0, min(100.0, req.adjustments.saturation + float(preset.get("saturation", 0.0))))
    warmth = max(-100.0, min(100.0, req.adjustments.warmth + float(preset.get("warmth", 0.0))))
    is_mono = bool(preset.get("grayscale", False))

    if is_mono:
        rgb = ImageOps.grayscale(rgb).convert("RGB")
    elif abs(saturation) > 0.01:
        rgb = ImageEnhance.Color(rgb).enhance(max(0.0, 1.0 + saturation / 100.0))

    if abs(light) > 0.01:
        rgb = ImageEnhance.Brightness(rgb).enhance(max(0.1, 1.0 + light / 100.0))

    if abs(contrast) > 0.01:
        rgb = ImageEnhance.Contrast(rgb).enhance(max(0.1, 1.0 + contrast / 100.0))

    if not is_mono and abs(warmth) > 0.01:
        r_gain = max(0.5, min(1.5, 1.0 + warmth / 180.0))
        b_gain = max(0.5, min(1.5, 1.0 - warmth / 180.0))
        r, g, b = rgb.split()
        r = r.point(lambda p: max(0, min(255, int(round(p * r_gain)))))
        b = b.point(lambda p: max(0, min(255, int(round(p * b_gain)))))
        rgb = Image.merge("RGB", (r, g, b))

    return rgb


def _apply_edits_and_save(real_path: str, req: SaveEditRequest, db) -> str:
    _, orig_ext = os.path.splitext(real_path)
    ext_lower = orig_ext.lower()
    if req.mode == "replace" and ext_lower not in _EXT_TO_PIL_FORMAT:
        raise HTTPException(
            status_code=422,
            detail="Replace Original is not supported for this format; use Save as Copy instead.",
        )
    out_ext = orig_ext if ext_lower in _EXT_TO_PIL_FORMAT else ".jpg"
    out_format = _EXT_TO_PIL_FORMAT.get(out_ext.lower(), "JPEG")
    target_path = real_path if req.mode == "replace" else _next_edited_copy_path(real_path, out_ext)

    with Image.open(real_path) as opened:
        raw_exif = _extract_normalized_exif(opened)
        img = ImageOps.exif_transpose(opened)

        steps = (req.rotate_deg % 360) // 90
        if steps == 1:
            img = img.transpose(Image.Transpose.ROTATE_270)
        elif steps == 2:
            img = img.transpose(Image.Transpose.ROTATE_180)
        elif steps == 3:
            img = img.transpose(Image.Transpose.ROTATE_90)

        if req.flip_h:
            img = ImageOps.mirror(img)
        if req.flip_v:
            img = ImageOps.flip(img)

        straighten = max(-45.0, min(45.0, float(req.straighten_deg)))
        if abs(straighten) > 0.05:
            img = img.rotate(-straighten, resample=Image.Resampling.BICUBIC, expand=False)

        if req.crop is not None:
            cx = max(0.0, min(0.99, float(req.crop.x)))
            cy = max(0.0, min(0.99, float(req.crop.y)))
            cw = max(0.01, min(1.0 - cx, float(req.crop.w)))
            ch = max(0.01, min(1.0 - cy, float(req.crop.h)))
            if cx > 0.001 or cy > 0.001 or cw < 0.999 or ch < 0.999:
                width, height = img.size
                left = int(round(cx * width))
                top = int(round(cy * height))
                right = max(left + 1, int(round((cx + cw) * width)))
                bottom = max(top + 1, int(round((cy + ch) * height)))
                img = img.crop((left, top, right, bottom))

        has_alpha = img.mode == "RGBA" and out_format in ("PNG", "WEBP")
        alpha = img.getchannel("A") if has_alpha else None
        rgb = _apply_tone_and_color(img.convert("RGB"), req)
        out_img = rgb
        if alpha is not None:
            out_img = rgb.copy()
            out_img.putalpha(alpha)

        save_kwargs: dict[str, object] = {}
        if out_format in ("JPEG", "WEBP"):
            save_kwargs["quality"] = 95
        if raw_exif and out_format in ("JPEG", "PNG", "WEBP", "TIFF"):
            save_kwargs["exif"] = raw_exif

        target_ext = os.path.splitext(target_path)[1] or out_ext
        tmp_path = f"{target_path}.tmp-{os.getpid()}{target_ext}"
        try:
            try:
                out_img.save(tmp_path, format=out_format, **save_kwargs)
            except TypeError:
                save_kwargs.pop("exif", None)
                out_img.save(tmp_path, format=out_format, **save_kwargs)
            os.replace(tmp_path, target_path)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    if req.mode == "copy":
        db.insert_image(target_path)
    else:
        img_id = db.get_image_id(real_path)
        if img_id is not None and hasattr(db, "update_image_mtime"):
            db.update_image_mtime(img_id, os.path.getmtime(real_path))
    return target_path


@app.post("/api/images/save-copy")
async def save_edited_image(req: SaveEditRequest):
    """Apply non-destructive viewer edits to disk as a new copy or replace the original."""
    ctrl = controller()
    real_path = _resolve_indexed_path(req.source_path)
    try:
        saved_path = await asyncio.to_thread(_apply_edits_and_save, real_path, req, ctrl.db)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to save edited image %s: %s", real_path, exc)
        raise HTTPException(status_code=422, detail="Could not save edited photo")
    return {"status": "ok", "saved_path": saved_path, "mode": req.mode}


def _to_float(val) -> float | None:
    if val is None:
        return None
    try:
        if isinstance(val, tuple) and len(val) == 2:
            num, den = val
            return float(num) / float(den) if den else None
        return float(val)
    except Exception:
        return None


def _decode_gps_coord(dms, ref) -> float | None:
    if not isinstance(dms, (tuple, list)) or len(dms) != 3:
        return None
    d = _to_float(dms[0])
    m = _to_float(dms[1])
    s = _to_float(dms[2])
    if d is None or m is None or s is None:
        return None
    dec = d + m / 60.0 + s / 3600.0
    if isinstance(ref, bytes):
        ref = ref.decode("ascii", errors="ignore")
    if isinstance(ref, str) and ref.upper() in ("S", "W"):
        dec = -abs(dec)
    return round(dec, 5)


def _extract_image_metadata(real_path: str) -> dict[str, object]:
    stat = os.stat(real_path)
    modified_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _, ext = os.path.splitext(real_path)
    ext_fmt = ext.lstrip(".").upper() or "UNKNOWN"

    date_taken: str | None = None
    camera: str | None = None
    lens: str | None = None
    focal_length: str | None = None
    aperture: str | None = None
    shutter_speed: str | None = None
    iso: int | None = None
    latitude: float | None = None
    longitude: float | None = None
    location_label: str | None = None

    with Image.open(real_path) as img:
        fmt = (img.format or ext_fmt).upper()
        width, height = img.size
        exif = img.getexif()

        orientation = exif.get(274)
        if orientation in (5, 6, 7, 8):
            width, height = height, width

        make = str(exif.get(271) or "").strip()
        model = str(exif.get(272) or "").strip()
        if model and make and model.lower().startswith(make.lower()):
            camera = model
        elif make or model:
            camera = f"{make} {model}".strip()

        base_date = str(exif.get(306) or "").strip() or None

        try:
            exif_ifd = exif.get_ifd(0x8769)
        except Exception:
            exif_ifd = {}

        raw_dto = str(exif_ifd.get(36867) or "").strip() if exif_ifd else ""
        date_taken = raw_dto or base_date
        if exif_ifd:
            lens_raw = exif_ifd.get(42036)
            if lens_raw:
                lens = str(lens_raw).strip() or None

            fl = _to_float(exif_ifd.get(37386))
            if fl is not None and fl > 0:
                focal_length = f"{fl:g} mm"

            fn = _to_float(exif_ifd.get(33437))
            if fn is not None and fn > 0:
                aperture = f"f/{fn:g}"

            exp = _to_float(exif_ifd.get(33434))
            if exp is not None and exp > 0:
                if exp < 1.0:
                    denom = max(1, int(round(1.0 / exp)))
                    shutter_speed = f"1/{denom} s"
                else:
                    shutter_speed = f"{exp:g} s"

            iso_raw = exif_ifd.get(34855) or exif_ifd.get(34867)
            if isinstance(iso_raw, (tuple, list)) and iso_raw:
                iso_raw = iso_raw[0]
            if iso_raw is not None:
                try:
                    iso = int(iso_raw)
                except Exception:
                    iso = None

        try:
            gps_ifd = exif.get_ifd(0x8825)
        except Exception:
            gps_ifd = {}

        if gps_ifd:
            latitude = _decode_gps_coord(gps_ifd.get(2), gps_ifd.get(1))
            longitude = _decode_gps_coord(gps_ifd.get(4), gps_ifd.get(3))
            if latitude is not None and longitude is not None:
                lat_hem = "N" if latitude >= 0 else "S"
                lon_hem = "E" if longitude >= 0 else "W"
                location_label = f"{abs(latitude):.5f}° {lat_hem}, {abs(longitude):.5f}° {lon_hem}"

    megapixels = round((width * height) / 1_000_000, 1) if width and height else 0.0
    return {
        "filename": os.path.basename(real_path),
        "path": real_path,
        "format": fmt,
        "width": width,
        "height": height,
        "megapixels": megapixels,
        "file_size_bytes": stat.st_size,
        "modified_at": modified_at,
        "date_taken": date_taken,
        "camera": camera,
        "lens": lens,
        "focal_length": focal_length,
        "aperture": aperture,
        "shutter_speed": shutter_speed,
        "iso": iso,
        "latitude": latitude,
        "longitude": longitude,
        "location_label": location_label,
    }


@app.get("/api/images/metadata")
async def get_image_metadata(path: str):
    """Return file dimensions, EXIF camera settings, and GPS coordinates for an indexed image."""
    real_path = _resolve_indexed_path(path)
    try:
        return await asyncio.to_thread(_extract_image_metadata, real_path)
    except Exception as exc:
        logger.error("Failed to read metadata for %s: %s", real_path, exc)
        raise HTTPException(status_code=422, detail="Could not inspect photo metadata")


@app.get("/api/faces")
async def get_faces(name: str | None = None, limit: int | None = None, offset: int = 0):
    """Fetch face clusters with distinct photo counts and optional filtering/pagination."""
    clamped_limit = max(1, min(100, limit)) if limit is not None else None
    faces = controller().db.get_all_faces_with_counts(
        name_filter=name,
        limit=clamped_limit,
        offset=max(0, offset),
        include_video_counts=True,
    )
    return {"faces": faces}


@app.get("/api/faces/{face_id}/images")
async def get_images_for_face(
    face_id: int,
    folder: str | None = None,
    limit: int | None = None,
    offset: int = 0,
):
    """Fetch indexed images containing a specific person, resolving merged cluster IDs."""
    ctrl = controller()
    canonical_id, was_merged = ctrl.db.resolve_face_id(face_id)
    if not ctrl.db.face_exists(canonical_id):
        raise HTTPException(status_code=404, detail=f"Unknown face cluster ID: {face_id}")

    clamped_limit = max(1, min(100, limit)) if limit is not None else None
    safe_offset = max(0, offset)
    images = ctrl.get_images_for_face(
        canonical_id,
        folder=folder,
        limit=clamped_limit,
        offset=safe_offset,
    )
    if folder is None:
        total = len(ctrl.db.get_image_ids_for_face(canonical_id))
    else:
        total = len(ctrl.get_images_for_face(canonical_id, folder=folder))
    has_more = (safe_offset + len(images)) < total if clamped_limit is not None else False
    return {
        "images": images,
        "returned": len(images),
        "total": total,
        "offset": safe_offset,
        "has_more": has_more,
        "face_id": canonical_id,
        "merged_from": face_id if was_merged else None,
    }


class RenameRequest(BaseModel):
    name: str


@app.put("/api/faces/{face_id}")
async def rename_face(face_id: int, req: RenameRequest):
    """Rename a face cluster."""
    controller().rename_face(face_id, req.name)
    return {"status": "ok"}


class MergeRequest(BaseModel):
    primary_id: int
    other_ids: list[int]


@app.post("/api/faces/merge")
async def merge_faces(req: MergeRequest):
    """Merge multiple face clusters together."""
    controller().merge_face_ids(req.primary_id, req.other_ids)
    return {"status": "ok"}


@app.get("/api/search")
async def search_images(
    q: str,
    person_id: int | None = None,
    person_name: str | None = None,
    folder: str | None = None,
    limit: int = 20,
    offset: int = 0,
    min_score: float | None = None,
    include_meta: bool = False,
):
    """Semantic text, person-filtered, and folder-filtered search."""
    ctrl = controller()
    safe_offset = max(0, int(offset))
    max_limit = 20 if include_meta else 100
    clamped_limit = max(1, min(max_limit, int(limit)))
    policy = load_policy(app.state.data_dir)
    stats = ctrl.db.get_stats()
    resolved_person_id = None

    preview_options = {
        "can_open_in_viewer": bool(policy["allow_viewer_open"]),
        "desktop_running": bool(app.state.desktop_attached),
        "can_launch_app": bool(policy["allow_launch_desktop"]),
        "can_fetch_preview": bool(policy["allow_previews"]),
        "max_preview_images": int(policy["max_preview_images"]),
    }

    if person_id is not None:
        resolved_person_id, _ = ctrl.db.resolve_face_id(person_id)
        if not ctrl.db.face_exists(resolved_person_id):
            raise HTTPException(status_code=404, detail=f"Unknown face cluster ID: {person_id}")
    elif person_name and person_name.strip():
        clean_pname = person_name.strip()
        matches = ctrl.db.get_all_faces_with_counts(name_filter=clean_pname, limit=20)
        if not matches:
            alias_fids: list[int] = []
            for fid, alias in ctrl.db.get_all_person_aliases():
                if alias and alias.strip().lower() == clean_pname.lower():
                    cid, _ = ctrl.db.resolve_face_id(fid)
                    if cid not in alias_fids:
                        alias_fids.append(cid)
            if len(alias_fids) == 1:
                resolved_person_id = alias_fids[0]
            elif len(alias_fids) > 1:
                matches = [
                    {"id": cid, "name": ctrl.db.get_face_name(cid) or f"Person {cid}"}
                    for cid in alias_fids
                ]
        if not matches and resolved_person_id is None:
            if not include_meta:
                return []
            return {
                "query": q,
                "results": [],
                "returned": 0,
                "total_matches": 0,
                "offset": safe_offset,
                "has_more": False,
                "status": "person_not_found",
                "hint": (
                    f"No indexed person matches '{clean_pname}'. "
                    "Ask the user to name them in SnapSort's People view."
                ),
                "preview_options": preview_options,
            }
        if len(matches) > 1:
            if not include_meta:
                return []
            return {
                "query": q,
                "results": [],
                "returned": 0,
                "total_matches": 0,
                "offset": safe_offset,
                "has_more": False,
                "status": "disambiguation_required",
                "matching_people": matches,
                "hint": (
                    f"Multiple named face clusters match '{clean_pname}'. "
                    "Ask the user which person_id to search."
                ),
                "preview_options": preview_options,
            }
        if resolved_person_id is None:
            resolved_person_id = matches[0]["id"]

    if min_score is not None:
        effective_min = max(0.0, min(1.0, float(min_score)))
    elif include_meta:
        effective_min = 0.20 if resolved_person_id is not None else 0.22
    else:
        effective_min = 0.25

    results, total_matches, _ = await asyncio.to_thread(
        ctrl.search_with_diagnostics,
        q,
        top_k=clamped_limit,
        person_id=resolved_person_id,
        folder=folder,
        min_score=effective_min,
        offset=safe_offset,
    )
    items = [{"path": path, "score": float(score)} for path, score in results]
    if not include_meta:
        return items

    status = "ok"
    hint: str | None = None
    if not items:
        if stats["photos"] == 0 or stats["clip_indexed_photos"] == 0:
            status = "empty_library"
            hint = (
                "No indexed photos are searchable yet. Call get_library_overview once to inspect "
                "folder status or ask the user to scan a folder in SnapSort."
            )
        elif folder and ctrl.db.count_images_in_folder(folder) == 0:
            status = "folder_empty"
            hint = (
                f"No indexed photos found in '{folder}'. Stop searching this folder and tell "
                "the user to add or scan photos in an approved folder."
            )
        else:
            status = "no_matches"
            if resolved_person_id is not None:
                hint = (
                    "No scene matches were found for that person. Do not keep retrying rephrased queries—"
                    "you can call get_person_images(person_id) or report this to the user."
                )
            else:
                hint = (
                    "No matching photos were found. Do not loop over rephrased queries—report this to the user."
                )

    return {
        "query": q,
        "results": items,
        "returned": len(items),
        "total_matches": total_matches,
        "offset": safe_offset,
        "has_more": (safe_offset + len(items)) < total_matches,
        "status": status,
        "hint": hint,
        "preview_options": preview_options,
    }


class AddAliasRequest(BaseModel):
    alias: str


@app.get("/api/videos")
async def get_videos(offset: int = 0, limit: int = 50):
    """Fetch paginated list of indexed videos."""
    ctrl = controller()
    safe_offset = max(0, int(offset))
    safe_limit = max(1, min(100, int(limit)))
    videos = ctrl.db.get_all_videos_paginated(offset=safe_offset, limit=safe_limit)
    total = ctrl.db.count_videos()
    return {
        "videos": videos,
        "total": total,
        "offset": safe_offset,
        "limit": safe_limit,
    }


@app.get("/api/videos/search")
async def search_videos(
    q: str = "",
    person_id: int | None = None,
    limit: int = 20,
    offset: int = 0,
    min_score: float = 0.20,
):
    """Search videos using natural language query, person filter, or combination."""
    ctrl = controller()
    safe_offset = max(0, int(offset))
    safe_limit = max(1, min(50, int(limit)))
    results = ctrl.video_search_engine.search(
        query=q,
        person_filter=person_id,
        top_k=safe_limit,
        min_score=min_score,
        offset=safe_offset,
    )
    return results


@app.get("/api/videos/{video_id}/timeline")
async def get_video_timeline(video_id: int, q: str | None = None):
    """Fetch complete timeline payload for a video in the in-app viewer."""
    ctrl = controller()
    timeline = ctrl.video_search_engine.build_video_timeline(video_id=video_id, query=q)
    if not timeline or not timeline.get("video"):
        raise HTTPException(status_code=404, detail="Video not found")
    return timeline


@app.get("/api/videos/{video_id}/faces")
async def get_video_faces(video_id: int):
    """Fetch all persons detected in a video and their appearance intervals."""
    ctrl = controller()
    video = ctrl.db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    people = ctrl.db.get_people_in_video(video_id)
    return {"video_id": video_id, "people": people}


@app.get("/api/faces/{face_id}/videos")
async def get_videos_for_face(face_id: int, offset: int = 0, limit: int = 50):
    """Fetch videos where a specific person appears."""
    ctrl = controller()
    safe_offset = max(0, int(offset))
    safe_limit = max(1, min(100, int(limit)))
    videos = ctrl.db.get_videos_for_person(face_id, offset=safe_offset, limit=safe_limit)
    return {"face_id": face_id, "videos": videos}


@app.get("/api/faces/{face_id}/aliases")
async def get_face_aliases(face_id: int):
    """Get all aliases for a person."""
    ctrl = controller()
    aliases = ctrl.db.get_person_aliases(face_id)
    return {"face_id": face_id, "aliases": aliases}


@app.post("/api/faces/{face_id}/aliases")
async def add_face_alias(face_id: int, req: AddAliasRequest):
    """Add a new alias (nickname, relationship) for a person."""
    ctrl = controller()
    alias = req.alias.strip()
    if not alias:
        raise HTTPException(status_code=400, detail="Alias cannot be empty")
    ctrl.db.add_person_alias(face_id, alias)
    aliases = ctrl.db.get_person_aliases(face_id)
    return {"status": "ok", "face_id": face_id, "aliases": aliases}


class VideoSettingsRequest(BaseModel):
    tiny_faces_mode: bool | None = None
    owner_face_id: int | None = None
    clear_owner: bool = False


@app.get("/api/settings/video")
async def get_video_settings():
    """Get persisted video indexing settings (tiny_faces_mode, owner_face_id)."""
    return controller().get_video_settings()


@app.put("/api/settings/video")
async def update_video_settings(req: VideoSettingsRequest):
    """Persist video indexing settings and sync owner 'me'/'my' aliases."""
    ctrl = controller()
    if req.owner_face_id is not None and not req.clear_owner:
        cid, _ = ctrl.db.resolve_face_id(req.owner_face_id)
        if not ctrl.db.face_exists(cid):
            raise HTTPException(status_code=404, detail=f"Unknown face cluster ID: {req.owner_face_id}")
    return ctrl.update_video_settings(
        tiny_faces_mode=req.tiny_faces_mode,
        owner_face_id=req.owner_face_id,
        clear_owner=req.clear_owner,
    )


@app.post("/api/videos/{video_id}/proxy")
async def request_video_proxy(video_id: int):
    """Enqueue background 720p H.264 proxy transcoding for browser playback fallback."""
    ctrl = controller()
    if not ctrl.db.get_video(video_id):
        raise HTTPException(status_code=404, detail="Video not found")
    return ctrl.video_manager.enqueue_proxy(video_id)


@app.get("/api/videos/{video_id}/proxy")
async def get_video_proxy_status(video_id: int):
    """Check status of H.264 proxy transcoding for a video."""
    ctrl = controller()
    if not ctrl.db.get_video(video_id):
        raise HTTPException(status_code=404, detail="Video not found")
    return ctrl.video_manager.get_proxy_status(video_id)


def _resolve_indexed_path(path: str) -> str:
    """Confirm 'path' is already known to the DB and exists on disk before serving."""
    db = controller().db
    for candidate in (path, os.path.realpath(path)):
        if db.get_image_id(candidate) is None:
            continue
        if not os.path.exists(candidate):
            raise HTTPException(status_code=404, detail="File unavailable (moved or drive not mounted)")
        return candidate
    raise HTTPException(status_code=404, detail="Image not found")


def _resolve_indexed_media(path: str) -> tuple[str, Literal["image", "video"], int | None]:
    """Resolve an indexed image or video path and verify it exists on disk."""
    db = controller().db
    for candidate in (path, os.path.realpath(path)):
        if db.get_image_id(candidate) is not None:
            if not os.path.exists(candidate):
                raise HTTPException(status_code=404, detail="File unavailable (moved or drive not mounted)")
            return candidate, "image", None
        vid = db.get_video_by_path(candidate)
        if vid is not None:
            if not os.path.exists(candidate):
                raise HTTPException(status_code=404, detail="File unavailable (moved or drive not mounted)")
            return candidate, "video", int(vid["id"])
    raise HTTPException(status_code=404, detail="Media file not found")


_BROWSER_UNSAFE_EXTS = (".heic", ".heif", ".tif", ".tiff")


@app.get("/media/image")
async def serve_image(path: str):
    real_path = _resolve_indexed_path(path)
    if real_path.lower().endswith(_BROWSER_UNSAFE_EXTS):
        cache_path = await asyncio.to_thread(generate_preview, real_path, 4096)
        return FileResponse(cache_path, media_type="image/jpeg")
    return FileResponse(real_path)


def generate_preview(path: str, size: int) -> str:
    """Render a downscaled, EXIF-stripped JPEG preview to cache and return its path."""
    mtime = os.path.getmtime(path)
    cache_dir = _preview_cache_dir()
    key = hashlib.sha1(f"{path}:{mtime}:{size}".encode()).hexdigest()
    cache_path = os.path.join(cache_dir, f"{key}.jpg")
    if os.path.exists(cache_path):
        return cache_path

    with Image.open(path) as img:
        img = ImageOps.exif_transpose(img)
        img.thumbnail((size, size))
        tmp_path = f"{cache_path}.tmp-{os.getpid()}"
        # Re-encoding without exif= strips GPS and camera metadata
        img.convert("RGB").save(tmp_path, format="JPEG", quality=75)
        os.replace(tmp_path, cache_path)
    return cache_path


@app.get("/media/preview")
async def serve_preview(path: str, size: int = 400):
    real_path = _resolve_indexed_path(path)
    try:
        cache_path = await asyncio.to_thread(generate_preview, real_path, size)
        return FileResponse(cache_path, media_type="image/jpeg")
    except Exception as e:
        logger.error("Preview generation failed for %s: %s", real_path, e)
        raise HTTPException(status_code=422, detail="Could not generate preview")


@app.get("/media/thumbnail/{face_id}")
async def serve_thumbnail(face_id: int):
    """Serve the generated thumbnail for a face."""
    path = controller().db.get_face_thumbnail(face_id)
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    return FileResponse(path)


def range_requests_response(
    file_path: str, range_header: str | None, content_type: str = "video/mp4"
) -> Response:
    """Serve a file supporting HTTP Range requests (206 Partial Content)."""
    file_size = os.path.getsize(file_path)
    if not range_header:
        return FileResponse(file_path, media_type=content_type)

    range_match = re.match(r"bytes=(\d+)-(\d+)?", range_header.strip())
    if not range_match:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})

    start = int(range_match.group(1))
    end = int(range_match.group(2)) if range_match.group(2) else file_size - 1
    if start >= file_size or end >= file_size or start > end:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})

    chunk_size = end - start + 1

    def iterfile():
        with open(file_path, "rb") as f:
            f.seek(start)
            remaining = chunk_size
            while remaining > 0:
                read_len = min(64 * 1024, remaining)
                data = f.read(read_len)
                if not data:
                    break
                remaining -= len(data)
                yield data

    headers = {
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(chunk_size),
        "Content-Type": content_type,
    }
    return StreamingResponse(iterfile(), status_code=206, headers=headers)


@app.get("/media/video/{video_id}")
async def serve_video(video_id: int, request: Request, proxy: bool = False):
    """Serve video content with HTTP 206 Range streaming support for HTML5 video seeking."""
    ctrl = controller()
    video = ctrl.db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")

    target_path = video["path"]
    if proxy and video.get("proxy_path") and os.path.exists(video["proxy_path"]):
        target_path = video["proxy_path"]
    elif not os.path.exists(target_path) and video.get("proxy_path") and os.path.exists(video["proxy_path"]):
        target_path = video["proxy_path"]

    if not os.path.exists(target_path):
        raise HTTPException(status_code=404, detail="Video file not found on disk")

    ext = os.path.splitext(target_path)[1].lower()
    content_type = "video/webm" if ext == ".webm" else "video/mp4"
    range_header = request.headers.get("range")
    return range_requests_response(target_path, range_header, content_type=content_type)


@app.get("/media/video-thumb/{kf_id}")
async def serve_video_keyframe_thumb(kf_id: int):
    """Serve keyframe thumbnail image."""
    ctrl = controller()
    kf = ctrl.db.get_video_keyframe(kf_id)
    if not kf or not kf.get("thumb_path") or not os.path.exists(kf["thumb_path"]):
        raise HTTPException(status_code=404, detail="Keyframe thumbnail not found")
    return FileResponse(kf["thumb_path"], media_type="image/jpeg")


@app.get("/media/video-cover/{video_id}")
async def serve_video_cover(video_id: int):
    """Serve cover thumbnail for a video."""
    ctrl = controller()
    video = ctrl.db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")

    thumb = video.get("thumb_path")
    if not thumb or not os.path.exists(thumb):
        kfs = ctrl.db.get_video_keyframes(video_id)
        for k in kfs:
            if k.get("thumb_path") and os.path.exists(k["thumb_path"]):
                thumb = k["thumb_path"]
                break

    if not thumb or not os.path.exists(thumb):
        raise HTTPException(status_code=404, detail="Video cover not found")
    return FileResponse(thumb, media_type="image/jpeg")


# ---------------------------------------------------------------------------
# MCP Policy-Gated Endpoints
# ---------------------------------------------------------------------------

def _require_mcp_policy() -> dict:
    policy = load_policy(app.state.data_dir)
    if not policy["mcp_enabled"]:
        raise HTTPException(status_code=403, detail="SnapSort MCP access is disabled in Settings")
    if app.state.mode == "headless" and not policy["headless_enabled"]:
        raise HTTPException(status_code=403, detail="Headless MCP access is disabled in Settings")
    return policy


def _preview_options_from_policy(policy: dict) -> dict:
    return {
        "can_open_in_viewer": bool(policy["allow_viewer_open"]),
        "desktop_running": bool(app.state.desktop_attached),
        "can_launch_app": bool(policy["allow_launch_desktop"]),
        "can_fetch_preview": bool(policy["allow_previews"]),
        "max_preview_images": int(policy["max_preview_images"]),
    }


def _enforce_preview_rate_limit(policy: dict) -> None:
    max_preview = int(policy["max_preview_images"])
    now = time.monotonic()
    recent = [t for t in app.state.preview_timestamps if (now - t) < 60.0]
    if len(recent) >= max_preview:
        app.state.preview_timestamps = recent
        raise HTTPException(
            status_code=429,
            detail=(
                f"Preview limit reached (max {max_preview} images). Use open_in_viewer to show "
                "photos privately in SnapSort, or wait before requesting more."
            ),
        )
    recent.append(now)
    app.state.preview_timestamps = recent


def _folder_has_supported_files(folder: str) -> bool:
    """Return True as soon as one supported image file is found under folder."""
    from controller import Controller

    if not os.path.isdir(folder):
        return False
    for _, _, files in os.walk(folder):
        for fn in files:
            if fn.lower().endswith(Controller.SUPPORTED_EXTENSIONS):
                return True
    return False


def _folder_has_supported_videos(folder: str) -> bool:
    """Return True as soon as one supported video file is found under folder."""
    from controller import Controller

    if not os.path.isdir(folder):
        return False
    for _, _, files in os.walk(folder):
        for fn in files:
            if fn.lower().endswith(Controller.SUPPORTED_VIDEO_EXTENSIONS):
                return True
    return False


async def _build_approved_folders_payload(policy: dict, ctrl) -> dict:
    """Inspect user-approved roots and compute folder statuses + actionable guidance."""
    folders = []
    for root in policy["approved_roots"]:
        exists = os.path.isdir(root)
        indexed_images = ctrl.db.count_images_in_folder(root)
        indexed_videos = ctrl.db.count_videos_in_folder(root)
        has_images = indexed_images > 0 or (exists and await asyncio.to_thread(_folder_has_supported_files, root))
        has_videos = indexed_videos > 0 or (exists and await asyncio.to_thread(_folder_has_supported_videos, root))
        has_files = has_images or has_videos
        total_indexed = indexed_images + indexed_videos
        if not exists:
            folder_status = "folder_unavailable"
        elif not has_files and total_indexed == 0:
            folder_status = "empty_folder"
        elif total_indexed == 0 and has_files:
            folder_status = "needs_scan" if policy["allow_agent_scan"] else "needs_user_scan"
        else:
            folder_status = "ready"
        folders.append(
            {
                "path": root,
                "exists": exists,
                "indexed_images": indexed_images,
                "indexed_videos": indexed_videos,
                "has_supported_files": has_files,
                "has_supported_videos": has_videos,
                "status": folder_status,
            }
        )

    if not folders:
        top_status = "no_approved_folders"
        action_required = (
            "No approved folders are configured in SnapSort. Stop and tell the user to open "
            "SnapSort -> Settings -> MCP & AI Agent Access -> Approved Folders and click 'Add Folder'."
        )
    elif all(f["status"] in ("empty_folder", "folder_unavailable") for f in folders):
        top_status = "no_images_in_approved_folders"
        action_required = (
            "The approved folder(s) contain no supported photos or videos (or are unavailable). "
            "Stop retrying and tell the user to add media or approve a folder with media in SnapSort Settings -> Approved Folders."
        )
    elif all((f["indexed_images"] + f["indexed_videos"]) == 0 for f in folders) and any(f["status"] == "needs_user_scan" for f in folders):
        top_status = "needs_user_scan"
        action_required = (
            "Approved folders contain unindexed media, but Agent Folder Scanning is disabled. "
            "Tell the user to scan the folder in SnapSort or enable 'Allow Agent Folder Scanning' in Settings."
        )
    elif all((f["indexed_images"] + f["indexed_videos"]) == 0 for f in folders) and any(f["status"] == "needs_scan" for f in folders):
        top_status = "needs_scan"
        action_required = (
            "Approved folders contain unindexed media. Call scan_folder on an approved root to index them."
        )
    else:
        top_status = "ok"
        action_required = None

    return {
        "status": top_status,
        "action_required": action_required,
        "folders": folders,
        "allow_agent_scan": policy["allow_agent_scan"],
        "allow_previews": policy["allow_previews"],
        "indexing_in_progress": ctrl.is_scanning,
        "active_scan_id": ctrl.active_job_id,
    }


@app.get("/api/mcp/folders")
async def mcp_list_approved_folders():
    policy = _require_mcp_policy()
    return await _build_approved_folders_payload(policy, controller())


@app.get("/api/mcp/overview")
async def mcp_overview(
    name_filter: str | None = None,
    people_limit: int = 20,
    people_offset: int = 0,
):
    """Single-call orientation returning library stats, approved folders, named people, and preview capabilities."""
    policy = _require_mcp_policy()
    ctrl = controller()
    folders_payload = await _build_approved_folders_payload(policy, ctrl)
    stats = ctrl.db.get_stats()
    clamped_people = max(1, min(50, int(people_limit)))
    safe_offset = max(0, int(people_offset))
    people_rows = ctrl.db.get_all_faces_with_counts(
        name_filter=name_filter,
        limit=clamped_people + 1,
        offset=safe_offset,
        include_video_counts=True,
    )
    has_more_people = len(people_rows) > clamped_people
    return {
        "status": folders_payload["status"],
        "action_required": folders_payload["action_required"],
        "stats": {
            "photos": stats["photos"],
            "people": stats["people"],
            "videos": stats["videos"],
            "indexed_videos": stats["indexed_videos"],
            "indexing_in_progress": ctrl.is_scanning,
        },
        "folders": folders_payload["folders"],
        "people": people_rows[:clamped_people],
        "has_more_people": has_more_people,
        "capabilities": {
            "viewer_enabled": bool(policy["allow_viewer_open"]),
            "desktop_running": bool(app.state.desktop_attached),
            "can_launch_app": bool(policy["allow_launch_desktop"]),
            "allow_previews": bool(policy["allow_previews"]),
            "max_preview_images": int(policy["max_preview_images"]),
            "allow_agent_scan": bool(policy["allow_agent_scan"]),
        },
    }


@app.get("/api/mcp/folders/images")
async def mcp_list_folder_images(folder: str, limit: int = 20, offset: int = 0):
    policy = _require_mcp_policy()
    if not is_path_within_approved_roots(folder, policy["approved_roots"]):
        raise HTTPException(status_code=403, detail="Folder is not within user-approved library roots")
    real_folder = os.path.realpath(folder)
    ctrl = controller()
    clamped_limit = max(1, min(100, limit))
    safe_offset = max(0, offset)
    images = ctrl.db.get_images_in_folder_paginated(
        real_folder,
        limit=clamped_limit,
        offset=safe_offset,
    )
    total = ctrl.db.count_images_in_folder(real_folder)
    status = "ok"
    action_required: str | None = None
    if not images:
        if not os.path.isdir(real_folder):
            status = "folder_unavailable"
            action_required = f"Folder '{real_folder}' is unavailable on disk. Tell the user to check the folder or drive."
        elif not await asyncio.to_thread(_folder_has_supported_files, real_folder):
            status = "empty_folder"
            action_required = (
                f"Approved folder '{real_folder}' contains no supported photos. "
                "Stop and tell the user to add photos or approve a different folder in SnapSort Settings."
            )
        elif policy["allow_agent_scan"]:
            status = "needs_scan"
            action_required = f"Folder '{real_folder}' has unindexed photos. Call scan_folder to index them."
        else:
            status = "needs_user_scan"
            action_required = (
                f"Folder '{real_folder}' has unindexed photos, and Agent Folder Scanning is disabled. "
                "Tell the user to scan the folder in SnapSort or enable 'Allow Agent Folder Scanning' in Settings."
            )
    return {
        "images": images,
        "returned": len(images),
        "total": total,
        "offset": safe_offset,
        "has_more": (safe_offset + len(images)) < total,
        "folder": real_folder,
        "status": status,
        "action_required": action_required,
    }


@app.post("/api/mcp/scan")
async def mcp_scan_folder(req: McpScanRequest):
    policy = _require_mcp_policy()
    if not policy["allow_agent_scan"]:
        raise HTTPException(status_code=403, detail="Agent folder scanning is disabled in Settings")
    if not is_path_within_approved_roots(req.folder_path, policy["approved_roots"]):
        raise HTTPException(status_code=403, detail="Folder is not within user-approved library roots")

    real_folder = os.path.realpath(req.folder_path)
    if not os.path.exists(real_folder) or not os.path.isdir(real_folder):
        raise HTTPException(status_code=400, detail="Folder unavailable or drive not mounted")

    ctrl = controller()
    max_cap = policy["max_headless_scan_images"] if app.state.mode == "headless" else None
    max_video_cap = policy["max_headless_scan_videos"] if app.state.mode == "headless" else None
    job = await asyncio.to_thread(
        ctrl.enqueue_scan,
        real_folder,
        approved_roots=policy["approved_roots"],
        max_new_images=max_cap,
        max_new_videos=max_video_cap,
    )
    if job.get("error") and job.get("status") != "failed":
        raise HTTPException(status_code=400, detail=job["error"])

    if req.wait_seconds and req.wait_seconds > 0 and job.get("scan_id") and job.get("status") in ("queued", "indexing"):
        job = await asyncio.to_thread(ctrl.wait_for_job, job["scan_id"], req.wait_seconds) or job
    return job


@app.post("/api/mcp/viewer/open")
async def mcp_open_viewer(req: McpViewerOpenRequest):
    policy = _require_mcp_policy()
    if not policy["allow_viewer_open"]:
        raise HTTPException(status_code=403, detail="Opening SnapSort viewer is disabled in Settings")

    raw_entries: list[tuple[str, float | None]] = []
    if req.items:
        for item in req.items:
            ts = item.timestamp_sec if item.timestamp_sec is not None else req.timestamp_sec
            raw_entries.append((item.path, ts))
    elif req.paths:
        for p in req.paths:
            raw_entries.append((p, req.timestamp_sec))

    if not raw_entries:
        raise HTTPException(status_code=400, detail="Provide at least 1 media path or item to open in viewer")
    if len(raw_entries) > 20:
        raise HTTPException(status_code=400, detail="Cannot open more than 20 media items in the viewer at once")

    valid_paths: list[str] = []
    valid_items: list[dict] = []
    seen_paths: set[str] = set()
    seen_entries: set[tuple[str, float | None]] = set()
    for p, ts in raw_entries:
        if ts is not None and float(ts) < 0:
            raise HTTPException(status_code=400, detail="timestamp_sec must be >= 0")
        real_p, media_type, video_id = _resolve_indexed_media(p)
        if policy["approved_roots"] and not is_path_within_approved_roots(real_p, policy["approved_roots"]):
            raise HTTPException(status_code=403, detail="Media file is outside approved library roots")
        ts_val = round(float(ts), 3) if ts is not None else None
        key = (real_p, ts_val)
        if key in seen_entries:
            continue
        seen_entries.add(key)
        if real_p not in seen_paths:
            seen_paths.add(real_p)
            valid_paths.append(real_p)
        valid_items.append(
            {
                "path": real_p,
                "media_type": media_type,
                "video_id": video_id,
                "timestamp_sec": ts_val,
            }
        )

    clean_query = req.query.strip() if isinstance(req.query, str) and req.query.strip() else None
    first_ts = valid_items[0]["timestamp_sec"] if valid_items else None
    app.state.viewer_request = {
        "id": str(uuid.uuid4()),
        "paths": valid_paths,
        "items": valid_items,
        "timestamp_sec": first_ts,
        "query": clean_query,
        "created_at": time.time(),
    }
    desktop_running = bool(app.state.desktop_attached)
    return {
        "status": "opened" if desktop_running else "app_not_running",
        "desktop_running": desktop_running,
        "can_launch_app": bool(policy["allow_launch_desktop"]),
        "count": len(valid_items),
        "paths": valid_paths,
        "items": valid_items,
        "timestamp_sec": first_ts,
    }


@app.get("/api/client/viewer/pending")
async def consume_pending_viewer_request():
    """Consume the latest pending viewer request for the Electron desktop app."""
    req = getattr(app.state, "viewer_request", None)
    app.state.viewer_request = None
    return {"request": req}


@app.get("/api/mcp/preview")
async def mcp_preview(path: str, max_size: int = 1024):
    policy = _require_mcp_policy()
    if not policy["allow_previews"]:
        raise HTTPException(status_code=403, detail="Visual previews are disabled in Settings")

    _enforce_preview_rate_limit(policy)

    real_path = _resolve_indexed_path(path)
    if policy["approved_roots"] and not is_path_within_approved_roots(real_path, policy["approved_roots"]):
        raise HTTPException(status_code=403, detail="Image is outside approved library roots")

    size = max(64, min(1024, int(max_size)))
    try:
        cache_path = await asyncio.to_thread(generate_preview, real_path, size)
        if os.path.getsize(cache_path) > 2 * 1024 * 1024:
            cache_path = await asyncio.to_thread(generate_preview, real_path, min(512, size))
        return FileResponse(cache_path, media_type="image/jpeg")
    except Exception as exc:
        logger.error("MCP preview failed for %s: %s", real_path, exc)
        raise HTTPException(status_code=422, detail="Could not generate preview")


def _extract_video_frame_preview(video_path: str, timestamp_sec: float, size: int) -> str:
    """Decode a single frame near timestamp_sec via PyAV and save an EXIF-stripped JPEG."""
    import av

    mtime = os.path.getmtime(video_path)
    cache_dir = _preview_cache_dir()
    key = hashlib.sha1(f"vframe:{video_path}:{mtime}:{round(timestamp_sec, 2)}:{size}".encode()).hexdigest()
    cache_path = os.path.join(cache_dir, f"{key}.jpg")
    if os.path.exists(cache_path):
        return cache_path

    with av.open(video_path) as container:
        v_streams = [s for s in container.streams if s.type == "video"]
        if not v_streams:
            raise ValueError("No video stream")
        stream = v_streams[0]
        if timestamp_sec > 0 and stream.time_base:
            pts_target = int(timestamp_sec / float(stream.time_base))
            container.seek(max(0, pts_target), stream=stream, backward=True)
        for frame in container.decode(video=0):
            img = frame.to_image()
            img.thumbnail((size, size))
            tmp_path = f"{cache_path}.tmp-{os.getpid()}"
            img.convert("RGB").save(tmp_path, format="JPEG", quality=75)
            os.replace(tmp_path, cache_path)
            return cache_path
    raise ValueError("Could not decode video frame")


@app.get("/api/mcp/videos/search")
async def mcp_search_videos(
    q: str,
    person_name: str | None = None,
    person_id: int | None = None,
    folder: str | None = None,
    limit: int = 5,
    offset: int = 0,
    min_score: float = 0.20,
):
    """Policy- and approved-roots-gated video search for MCP clients."""
    policy = _require_mcp_policy()
    if folder and folder.strip() and policy["approved_roots"]:
        if not is_path_within_approved_roots(folder.strip(), policy["approved_roots"]):
            raise HTTPException(status_code=403, detail="Folder is not within user-approved library roots")

    ctrl = controller()
    safe_offset = max(0, int(offset))
    clamped_limit = max(1, min(20, int(limit)))
    preview_options = _preview_options_from_policy(policy)

    resolved_person_id = None
    if person_id is not None:
        resolved_person_id, _ = ctrl.db.resolve_face_id(person_id)
        if not ctrl.db.face_exists(resolved_person_id):
            raise HTTPException(status_code=404, detail=f"Unknown face cluster ID: {person_id}")
    elif person_name and person_name.strip():
        matches = ctrl.db.get_all_faces_with_counts(name_filter=person_name.strip(), limit=20)
        if not matches:
            return {
                "query": q,
                "mode": "person_not_found",
                "results": [],
                "returned": 0,
                "total_matches": 0,
                "offset": safe_offset,
                "has_more": False,
                "status": "person_not_found",
                "hint": (
                    f"No indexed person matches '{person_name.strip()}'. "
                    "Ask the user to name them in SnapSort's People view."
                ),
                "preview_options": preview_options,
            }
        if len(matches) > 1:
            return {
                "query": q,
                "mode": "disambiguation_required",
                "results": [],
                "returned": 0,
                "total_matches": 0,
                "offset": safe_offset,
                "has_more": False,
                "status": "disambiguation_required",
                "matching_people": matches,
                "hint": (
                    f"Multiple named face clusters match '{person_name.strip()}'. "
                    "Ask the user which person_id to search."
                ),
                "preview_options": preview_options,
            }
        resolved_person_id = matches[0]["id"]

    effective_min = max(0.0, min(1.0, float(min_score)))
    approved_roots = policy["approved_roots"] or None
    search_res = await asyncio.to_thread(
        ctrl.video_search_engine.search,
        q,
        person_filter=resolved_person_id,
        top_k=clamped_limit,
        min_score=effective_min,
        offset=safe_offset,
        folder=folder,
        approved_roots=approved_roots,
    )

    items = []
    for v in search_res.get("videos", []):
        items.append(
            {
                "video_id": v["id"],
                "path": v["path"],
                "filename": v["filename"],
                "duration": v["duration"],
                "score": v["score"],
                "moments": [
                    {
                        "start_sec": m["start_sec"],
                        "end_sec": m["end_sec"],
                        "best_timestamp": m["best_timestamp"],
                        "score": m["score"],
                        "kf_id": m.get("kf_id"),
                    }
                    for m in v.get("moments", [])
                ],
                "people": [
                    {
                        "face_id": p["face_id"],
                        "name": p["name"],
                        "total_sec": p["total_sec"],
                    }
                    for p in v.get("people", [])
                ],
            }
        )

    total_matches = int(search_res.get("total_matches", len(items)))
    stats = ctrl.db.get_stats()
    status = "ok"
    hint: str | None = None
    if not items:
        if stats["videos"] == 0 or stats["indexed_videos"] == 0:
            status = "empty_library"
            hint = (
                "No indexed videos are searchable yet. Call get_library_overview once to inspect "
                "folder status or ask the user to scan a folder in SnapSort."
            )
        else:
            status = "no_matches"
            hint = "No matching video moments were found. Do not loop over rephrased queries—report this to the user."

    return {
        "query": q,
        "mode": search_res.get("mode", "scene_only"),
        "results": items,
        "returned": len(items),
        "total_matches": total_matches,
        "offset": safe_offset,
        "has_more": (safe_offset + len(items)) < total_matches,
        "status": status,
        "hint": hint,
        "preview_options": preview_options,
    }


@app.get("/api/mcp/faces/{face_id}/videos")
async def mcp_get_videos_for_face(
    face_id: int,
    folder: str | None = None,
    limit: int = 5,
    offset: int = 0,
):
    """Policy- and approved-roots-gated person video listing for MCP clients."""
    policy = _require_mcp_policy()
    if folder and folder.strip() and policy["approved_roots"]:
        if not is_path_within_approved_roots(folder.strip(), policy["approved_roots"]):
            raise HTTPException(status_code=403, detail="Folder is not within user-approved library roots")

    ctrl = controller()
    canonical_id, _ = ctrl.db.resolve_face_id(face_id)
    if not ctrl.db.face_exists(canonical_id):
        raise HTTPException(status_code=404, detail=f"Unknown face cluster ID: {face_id}")

    safe_offset = max(0, int(offset))
    clamped_limit = max(1, min(20, int(limit)))
    all_videos = ctrl.db.get_videos_for_person(
        canonical_id,
        offset=0,
        limit=100000,
        folder=folder,
    )
    if policy["approved_roots"]:
        all_videos = [
            v for v in all_videos if is_path_within_approved_roots(v["path"], policy["approved_roots"])
        ]

    total = len(all_videos)
    page_videos = [
        {
            "video_id": v["id"],
            "path": v["path"],
            "filename": v["filename"],
            "duration": v["duration"],
            "total_sec": v["total_sec"],
            "intervals": v["intervals"],
        }
        for v in all_videos[safe_offset : safe_offset + clamped_limit]
    ]
    return {
        "face_id": canonical_id,
        "name": ctrl.db.get_face_name(canonical_id),
        "videos": page_videos,
        "returned": len(page_videos),
        "total": total,
        "offset": safe_offset,
        "has_more": (safe_offset + len(page_videos)) < total,
        "preview_options": _preview_options_from_policy(policy),
    }


@app.get("/api/mcp/videos/{video_id}/timeline")
async def mcp_get_video_timeline(video_id: int, q: str | None = None):
    """Policy- and approved-roots-gated video timeline endpoint for MCP clients."""
    policy = _require_mcp_policy()
    ctrl = controller()
    video = ctrl.db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    if policy["approved_roots"] and not is_path_within_approved_roots(video["path"], policy["approved_roots"]):
        raise HTTPException(status_code=403, detail="Video is outside approved library roots")
    timeline = await asyncio.to_thread(ctrl.video_search_engine.build_video_timeline, video_id, q)
    if not timeline or not timeline.get("video"):
        raise HTTPException(status_code=404, detail="Video not found")
    return timeline


@app.get("/api/mcp/video-preview")
async def mcp_video_preview(
    video_id: int | None = None,
    kf_id: int | None = None,
    timestamp_sec: float | None = None,
    max_size: int = 512,
):
    """Serve a downscaled EXIF-stripped JPEG preview for a video keyframe under strict policy gates."""
    policy = _require_mcp_policy()
    if not policy["allow_previews"]:
        raise HTTPException(status_code=403, detail="Visual previews are disabled in Settings")

    _enforce_preview_rate_limit(policy)

    ctrl = controller()
    kf = None
    video = None
    if kf_id is not None:
        kf = ctrl.db.get_video_keyframe(kf_id)
        if not kf:
            raise HTTPException(status_code=404, detail="Video keyframe not found")
        video = ctrl.db.get_video(kf["video_id"])
    elif video_id is not None:
        video = ctrl.db.get_video(video_id)
        if not video:
            raise HTTPException(status_code=404, detail="Video not found")
        kfs = ctrl.db.get_video_keyframes(video_id)
        if kfs:
            if timestamp_sec is not None:
                kf = min(kfs, key=lambda k: abs(float(k["t"]) - float(timestamp_sec)))
            else:
                kf = kfs[0]
    else:
        raise HTTPException(status_code=400, detail="Provide kf_id or video_id")

    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    if policy["approved_roots"] and not is_path_within_approved_roots(video["path"], policy["approved_roots"]):
        raise HTTPException(status_code=403, detail="Video is outside approved library roots")

    size = max(64, min(1024, int(max_size)))
    source_thumb = None
    if kf and kf.get("thumb_path") and os.path.exists(kf["thumb_path"]):
        source_thumb = kf["thumb_path"]
    elif video.get("thumb_path") and os.path.exists(video["thumb_path"]):
        source_thumb = video["thumb_path"]

    try:
        if source_thumb:
            cache_path = await asyncio.to_thread(generate_preview, source_thumb, size)
            if os.path.getsize(cache_path) > 2 * 1024 * 1024:
                cache_path = await asyncio.to_thread(generate_preview, source_thumb, min(512, size))
        elif os.path.exists(video["path"]):
            target_t = float(timestamp_sec) if timestamp_sec is not None else (float(kf["t"]) if kf else 0.0)
            cache_path = await asyncio.to_thread(_extract_video_frame_preview, video["path"], target_t, size)
        else:
            raise HTTPException(status_code=404, detail="No keyframe thumbnail or video file available for preview")
        return FileResponse(cache_path, media_type="image/jpeg")
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("MCP video preview failed for video_id=%s kf_id=%s: %s", video_id, kf_id, exc)
        raise HTTPException(status_code=422, detail="Could not generate video preview")


@app.get("/api/mcp/audit")
async def mcp_audit(limit: int = 50):
    return {"entries": read_audit_log(app.state.data_dir, limit=max(1, min(200, limit)))}


@app.post("/api/mcp/revoke")
async def mcp_revoke():
    """Stop headless backend or rotate token and remove runtime discovery file."""
    remove_runtime_info_if_matches(app.state.data_dir, app.state.instance_id)
    app.state.token = secrets.token_urlsafe(32)
    if app.state.mode == "headless" or not app.state.desktop_attached:
        srv = getattr(app.state, "uvicorn_server", None)
        if srv is not None:
            srv.should_exit = True
        return {"status": "stopping_headless"}
    return {"status": "revoked"}


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    try:
        multiprocessing.set_start_method("spawn")
    except RuntimeError:
        pass

    config = uvicorn.Config(app, host="127.0.0.1", port=BIND_PORT, reload=False, log_level="info")
    server = uvicorn.Server(config)
    app.state.uvicorn_server = server
    server.run()
