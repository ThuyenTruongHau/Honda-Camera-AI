from fastapi import APIRouter, Header, HTTPException
from schemas.cluster import RegisterRequest, HeartbeatRequest
from services.cluster_runtime import get_runtime, ClusterError

router = APIRouter(prefix="/cluster", tags=["Camera cluster"])


async def invoke(action, data, **options):
    try:
        return await getattr(get_runtime(), action)(data, **options)
    except ClusterError as exc:
        raise HTTPException(exc.status, exc.message) from exc


@router.post("/register")
async def register(data: RegisterRequest):
    return await invoke("register", data)


@router.post("/heartbeat")
async def heartbeat(data: HeartbeatRequest, x_camera_preview: str | None = Header(default=None)):
    return await invoke("heartbeat", data, preview_capable=x_camera_preview == "1",
                        monitor_capable=x_camera_preview in ("0", "1"))


@router.get("/state")
async def state():
    try:
        return await get_runtime().state()
    except ClusterError as exc:
        raise HTTPException(exc.status, exc.message) from exc
