"""LAN-only ROI editor. Camera URLs are resolved exclusively on the server."""
import threading

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.camera_catalog import SERVICE_ROOT
from services.cluster_runtime import ClusterError, get_runtime
from services.roi_editor import revision, save_camera, masked_rtsp

router = APIRouter(tags=["ROI"])
slots = threading.BoundedSemaphore(2)


class Rectangle(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(pattern=r"^(start_|end_)?[0-9]+$", max_length=128)
    x1: int = Field(ge=0, lt=640)
    y1: int = Field(ge=0, lt=480)
    x2: int = Field(gt=0, le=640)
    y2: int = Field(gt=0, le=480)

    @model_validator(mode="after")
    def valid(self):
        if self.x1 >= self.x2 or self.y1 >= self.y2:
            raise ValueError("Khung ROI phải có diện tích lớn hơn 0.")
        return self


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    roi: list[Rectangle] | None = Field(default=None, min_length=1)
    rtsp: str | None = Field(default=None, min_length=1, max_length=4096, repr=False)

    @model_validator(mode="after")
    def not_empty(self):
        if self.roi is None and self.rtsp is None:
            raise ValueError("Missing camera changes")
        return self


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
    if camera_id in runtime.groups.disabled:
        raise HTTPException(404, "Camera đã bị tắt trong catalog.")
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
                             roi=editor_regions(c["roi"]), revision=revision(c),
                             enabled=runtime.groups.active(cid), rtsp_display=masked_rtsp(c["camera_path"]))
                        for cid, c in runtime.catalog.items() if cid not in runtime.groups.disabled]}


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
def snapshot(source=Depends(camera), runtime=Depends(ready)):
    if not runtime.groups.active(source["camera_id"]):
        raise HTTPException(409, "Nhóm đang tắt. Không mở luồng RTSP.")
    if not source["camera_path"].lower().startswith(("rtsp://", "rtsps://")):
        raise HTTPException(422, "Camera chưa cấu hình RTSP.")
    if not slots.acquire(blocking=False):
        raise HTTPException(503, "Máy chủ đang lấy ảnh khác. Vui lòng thử lại.")
    try:
        data = snapshot_jpeg(source["camera_path"])
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "Lỗi chụp ảnh camera.") from None
    finally:
        slots.release()


@router.put("/api/roi/cameras/{camera_id}")
async def save(camera_id: str, edit: Edit, runtime=Depends(ready), source=Depends(camera)):
    regions = [r.model_dump() for r in edit.roi] if edit.roi is not None else None
    return await runtime.groups.write(save_camera, runtime, camera_id, edit.revision, regions, edit.rtsp)


@router.get("/api/roi/cameras/{camera_id}/status")
async def status(camera_id: str, runtime=Depends(ready), source=Depends(camera)):
    async with runtime.control:
        row = await runtime.repo.get_camera(camera_id)
        capture = runtime.groups.observation(row, runtime.clock())
        return {"revision": revision(source), "status": runtime.roi_status(row),
                "failed": bool(capture and capture.failed),
                "connected": bool(capture and capture.connected)}
