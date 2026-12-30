"""Read-only monitoring and short-lived, lease-scoped JPEG uploads."""
import asyncio
from collections import Counter

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from api.roi import camera, ready

router = APIRouter(tags=["Camera monitor"])
MAX_JPEG = 512 * 1024


def describe(runtime, row, now):
    cid = row["camera_id"]
    camera_info = runtime.catalog[cid]
    status = runtime.roi_status(row)
    wid = row["owner_worker_id"]
    worker = runtime.workers.get(wid, {})
    epoch = row["assignment_epoch"]
    silent = bool(worker and now - worker["last_seen"] > 3 * runtime.config.cluster_heartbeat_interval)
    if status == "disabled" and row["lease_expires_at"] > now:
        status = "stopping"
    if status == "confirmed" and (silent or (cid, epoch) not in runtime.last_claims.get(wid, ())):
        status = "waiting"
    connected = detecting = None
    health = runtime.camera_health.get(cid)
    if status == "confirmed" and health and now - health[0] <= 3 * runtime.config.cluster_heartbeat_interval:
        connected, detecting = health[1:]
    return dict(camera_id=cid, camera_name=camera_info.get("camera_name") or cid,
                group_id=str(camera_info.get("group_id", 0)), model_id=camera_info.get("model_id", "default"),
                worker_id=wid, assignment_epoch=epoch, status=status, connected=connected,
                detecting=detecting, worker_silent=silent, preview_capable=worker.get("preview_capable", False))


@router.get("/api/camera-groups")
async def groups(runtime=Depends(ready)):
    async with runtime.control:
        now = runtime.clock()
        cameras = [describe(runtime, row, now) for row in await runtime.repo.list_cameras()]
        disabled = Counter(map(str, runtime.disabled_cameras.values()))
        metrics = {}
        for gid in sorted(set(disabled) | {c["group_id"] for c in cameras} | runtime.activation.disabled_groups):
            metrics[gid] = dict(group_id=gid, enabled=gid not in runtime.activation.disabled_groups,
                                total=disabled[gid], individually_disabled=disabled[gid],
                                assigned=0, confirmed=0, connected=0, detecting=0, queued=0, stopping=0)
        for c in cameras:
            group = metrics[c["group_id"]]
            group["total"] += 1
            group["assigned"] += c["status"] in ("waiting", "confirmed")
            group["confirmed"] += c["status"] == "confirmed"
            group["connected"] += c["connected"] is True
            group["detecting"] += c["detecting"] is True
            group["queued"] += c["status"] == "queued"
            group["stopping"] += c["status"] == "stopping"
        workers = []
        for wid, worker in sorted(runtime.workers.items()):
            assigned = [c for c in cameras if c["worker_id"] == wid and c["status"] in ("waiting", "confirmed")]
            workers.append(dict(worker_id=wid, assigned=len(assigned),
                                confirmed=sum(c["status"] == "confirmed" for c in assigned),
                                connected=sum(c["connected"] is True for c in assigned),
                                detecting=sum(c["detecting"] is True for c in assigned),
                                heartbeat_age=round(max(0, now - worker["last_seen"]), 1)))
        return dict(groups=list(metrics.values()), workers=workers, cameras=cameras, config_error=runtime.groups.error,
                    preview_enabled=runtime.config.cluster_preview_enabled,
                    preview_limit=runtime.config.cluster_preview_max_cameras,
                    watching=list(runtime.preview.channels))


@router.get("/api/preview/{camera_id}/status")
async def status(camera_id: str, source=Depends(camera), runtime=Depends(ready)):
    async with runtime.control:
        now = runtime.clock()
        info = describe(runtime, await runtime.repo.get_camera(camera_id), now)
        hub = runtime.preview
        ch = hub.channels.get(camera_id)
        state = info["status"]
        if not runtime.config.cluster_preview_enabled:
            state = "unavailable"
        elif state in ("confirmed", "waiting"):
            if info["worker_silent"]:
                state = "worker_silent"
            elif not info["preview_capable"]:
                state = "unsupported"
            elif hub.latest(camera_id, now):
                state = "streaming"
            elif not ch and len(hub.channels) >= runtime.config.cluster_preview_max_cameras:
                state = "limit"
            elif ch and ch.received_at:
                state = "stale"
            elif info["connected"] is False:
                state = "rtsp_error"
            else:
                state = "connecting" if ch else "idle"
        return dict(info, preview=state, viewers=ch.viewers if ch else 0,
                    layers=ch.layers if ch else None, fps=ch.fps() if state == "streaming" else 0,
                    age=round(max(0, now - ch.captured_at), 2) if ch and ch.jpeg else None)


@router.put("/api/preview/{camera_id}/layers")
async def change_layers(camera_id: str, layers: str = Query(pattern="^[01]{3}$"),
                        source=Depends(camera), runtime=Depends(ready)):
    ch = runtime.preview.channels.get(camera_id)
    if not ch:
        raise HTTPException(409, "Chưa mở luồng xem.")
    if ch.layers != layers:
        ch.layers = layers
        ch.invalidate()
    return {"layers": ch.layers}


@router.get("/api/preview/{camera_id}/stream")
async def stream(request: Request, camera_id: str, layers: str = Query("111", pattern="^[01]{3}$"),
                 source=Depends(camera), runtime=Depends(ready)):
    hub = runtime.preview
    if not runtime.config.cluster_preview_enabled or runtime.group_disabled(camera_id):
        raise HTTPException(409, "Đã tắt xem camera.")
    ch = hub.subscribe(camera_id, layers)
    if ch is None:
        raise HTTPException(429, "Đã đủ số luồng xem.")

    async def frames():
        last = None
        # For ASGI 2.4 Starlette relies on send() raising on disconnect. An
        # offline camera may never send a first frame, so also poll in that case.
        spec = tuple(map(int, request.scope.get("asgi", {}).get("spec_version", "2.0").split(".")))
        while (runtime.healthy and runtime.clock() < runtime.master_until
               and not runtime.group_disabled(camera_id) and hub.channels.get(camera_id) is ch):
            if spec >= (2, 4) and await request.is_disconnected():
                break
            frame = hub.latest(camera_id, runtime.clock())
            if frame and frame is not last:
                last = frame
                yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                       + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
            await asyncio.sleep(.05)

    # Cover cancellation even before the first frame is available.
    class Subscription(StreamingResponse):
        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                hub.unsubscribe(camera_id, ch)

    return Subscription(frames(), media_type="multipart/x-mixed-replace; boundary=frame",
                        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.get("/api/preview/{camera_id}/snapshot", response_class=Response)
async def snapshot(camera_id: str, source=Depends(camera), runtime=Depends(ready)):
    jpeg = runtime.preview.latest(camera_id, runtime.clock())
    if not jpeg or runtime.group_disabled(camera_id):
        raise HTTPException(409, "Chưa có ảnh nhận diện mới.")
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/cluster/preview/frame", status_code=204)
async def receive_frame(request: Request, camera_id: str, worker_id: str, assignment_epoch: int,
                        captured_at: float, x_preview_ticket: str = Header(pattern="^[a-f0-9]{32}$"),
                        runtime=Depends(ready)):
    if camera_id not in runtime.preview.channels or runtime.group_disabled(camera_id):
        raise HTTPException(409, "Preview closed")
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > MAX_JPEG:
            raise HTTPException(413, "JPEG too large")
        payload.extend(chunk)
    if not payload.startswith(b"\xff\xd8\xff") or not payload.endswith(b"\xff\xd9"):
        raise HTTPException(400, "Expected JPEG")
    async with runtime.control:
        now = runtime.clock()
        row = await runtime.repo.get_camera(camera_id)
        owner = worker_id, assignment_epoch
        if ((row["owner_worker_id"], row["assignment_epoch"]) != owner
                or row["lease_expires_at"] <= now or runtime.group_disabled(camera_id)
                or not runtime.preview.receive(camera_id, owner, x_preview_ticket, captured_at, bytes(payload), now)):
            raise HTTPException(409, "Expired preview")
    return Response(status_code=204)
