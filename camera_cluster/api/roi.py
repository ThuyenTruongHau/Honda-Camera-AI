"""LAN-only ROI editor. Stored camera URLs never return to the browser."""
import asyncio
import threading
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from core.camera_catalog import SERVICE_ROOT
from schemas.roi import Preview, Rectangle, RemoveDraft, Revision, SaveDraft
from services.camera_drafts import DraftList, apply_drafts, check_url, preview_key
from services.cluster_runtime import ClusterError, get_runtime
from services.roi_editor import revision, save_regions

router = APIRouter(tags=["ROI"])
slots = threading.BoundedSemaphore(2)


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    roi: list[Rectangle] = Field(min_length=1)


async def ready(response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        runtime = get_runtime()
        runtime.require_ready()
        return runtime
    except ClusterError as exc:
        raise HTTPException(exc.status, exc.message) from exc


async def camera(camera_id: str, runtime=Depends(ready)):
    if camera_id not in runtime.catalog:
        raise HTTPException(404, "Không tìm thấy camera.")
    return runtime.catalog[camera_id]


@router.get("/roi", include_in_schema=False)
async def editor():
    return FileResponse(SERVICE_ROOT / "web" / "index.html", headers={"Cache-Control": "no-cache"})


def editor_regions(regions):
    # Round-trip whole pixel values through the strict edit API. Don't round
    # fractional coordinates from legacy catalogs without an explicit edit.
    return [{k: int(v) if isinstance(v, float) and v.is_integer() else v
             for k, v in region.items()} for region in regions]


@router.get("/api/roi/cameras")
async def cameras(runtime=Depends(ready)):
    return {"max_rois": runtime.config.cluster_max_rois_per_camera,
            "cameras": [dict(camera_id=cid, camera_name=c["camera_name"], group_id=c["group_id"],
                             group_disabled=runtime.group_disabled(cid),
                             roi=editor_regions(c["roi"]), revision=revision(c["roi"]))
                        for cid, c in runtime.catalog.items()]}


def snapshot_jpeg(url):
    import cv2
    cap = cv2.VideoCapture()
    try:
        if not cap.open(url, cv2.CAP_FFMPEG, [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000,
            cv2.CAP_PROP_READ_TIMEOUT_MSEC, 10000,
        ]):
            raise HTTPException(502, "Không kết nối được camera. Hãy kiểm tra mạng và thử lại.")
        ok, frame = cap.read()
        if not ok or frame is None:
            raise HTTPException(502, "Không đọc được ảnh từ camera.")
        ok, encoded = cv2.imencode(".jpg", cv2.resize(frame, (640, 480)))
        if not ok:
            raise HTTPException(502, "Không mã hóa được ảnh.")
        return encoded.tobytes()
    finally:
        cap.release()


@router.get("/api/roi/cameras/{camera_id}/snapshot", response_class=Response)
async def snapshot(camera_id: str, source=Depends(camera), runtime=Depends(ready)):
    if runtime.group_disabled(camera_id):
        raise HTTPException(409, "Nhóm camera đang tắt.")
    if not source["camera_path"].lower().startswith(("rtsp://", "rtsps://")):
        raise HTTPException(422, "Camera chưa cấu hình RTSP.")
    return await asyncio.to_thread(capture, source["camera_path"])


def capture(url):
    if not slots.acquire(blocking=False):
        raise HTTPException(503, "Máy chủ đang lấy ảnh khác. Vui lòng thử lại.")
    try:
        data = snapshot_jpeg(url)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "Lỗi chụp ảnh camera.") from None
    finally:
        slots.release()


@asynccontextmanager
async def drafts(runtime, revision=None):
    try:
        async with runtime.roi_lock:
            runtime.require_ready()
            yield await asyncio.to_thread(DraftList, runtime.config, revision)
    except ClusterError as exc:
        raise HTTPException(exc.status, exc.message) from exc
    except OSError:
        raise HTTPException(500, "Không thể đọc, sao lưu hoặc ghi cấu hình camera.") from None
    except (ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(422, "Kiểm tra lại tệp cấu hình và danh sách chờ.") from None


@router.get("/api/roi/drafts")
async def list_drafts(runtime=Depends(ready)):
    async with drafts(runtime) as batch:
        return batch.public()


@router.post("/api/roi/drafts/preview", response_class=Response)
async def preview(data: Preview, runtime=Depends(ready)):
    async with drafts(runtime, data.revision) as batch:
        url = data.camera_path or batch.items[batch.index(data.original_id)]["camera_path"]
        check_url(url, runtime.config)
    # A slow RTSP connection must never hold the editor or scheduler locks.
    response = await asyncio.to_thread(capture, url)
    if data.camera_path:
        response.headers["X-Preview-Key"] = preview_key(url)
    return response


@router.put("/api/roi/drafts")
async def save_draft(data: SaveDraft, runtime=Depends(ready)):
    async with drafts(runtime, data.revision) as batch:
        await asyncio.to_thread(batch.save, data)
        return batch.public()


@router.post("/api/roi/drafts/remove")
async def remove_draft(data: RemoveDraft, runtime=Depends(ready)):
    async with drafts(runtime, data.revision) as batch:
        batch.items.pop(batch.index(data.camera_id))
        await asyncio.to_thread(batch.write)
        return batch.public()


@router.post("/api/roi/drafts/apply")
async def apply_batch(data: Revision, runtime=Depends(ready)):
    async with drafts(runtime, data.revision) as batch:
        return await apply_drafts(runtime, batch)


@router.put("/api/roi/cameras/{camera_id}")
async def save(camera_id: str, edit: Edit, runtime=Depends(ready), source=Depends(camera)):
    regions = [r.model_dump() for r in edit.roi]
    try:
        status = await save_regions(runtime, camera_id, edit.revision, regions)
    except ClusterError as exc:
        raise HTTPException(exc.status, exc.message) from exc
    return {"revision": revision(regions), "status": status}


@router.get("/api/roi/cameras/{camera_id}/status")
async def status(camera_id: str, runtime=Depends(ready), source=Depends(camera)):
    async with runtime.control:
        row = await runtime.repo.get_camera(camera_id)
        return {"revision": revision(source["roi"]), "status": runtime.roi_status(row)}
