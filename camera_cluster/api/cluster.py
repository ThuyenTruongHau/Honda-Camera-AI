from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from schemas.cluster import RegisterRequest, HeartbeatRequest
from services.cluster_runtime import get_runtime, ClusterError

router = APIRouter(prefix="/cluster", tags=["Camera cluster"])


class Switch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool
    expected_version: int = Field(ge=1)


@router.get("/groups")
async def groups(response: Response):
    response.headers["Cache-Control"] = "no-store"
    runtime = get_runtime()
    runtime.require_ready()
    return await runtime.groups.summary()


@router.get("/groups/{group_id}")
async def detail(group_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return (await get_runtime().groups.summary(group_id))["groups"][0]


@router.put("/groups/{group_id}")
async def toggle(group_id: str, data: Switch, response: Response):
    control = get_runtime().groups
    result = await control.write(control.toggle, group_id, data.enabled, data.expected_version)
    if result["status"] not in ("RUNNING", "DISABLED"):
        response.status_code = 202
    return result


@router.get("/config/history")
async def history(limit: int = Query(default=50, ge=1, le=500)):
    return await get_runtime().groups.query("history", limit)


@router.post("/config/backup", status_code=201)
async def backup():
    control = get_runtime().groups
    path = await control.write(control.query, "backup")
    return {"filename": path.name}


async def invoke(action, data):
    try:
        return await getattr(get_runtime(), action)(data)
    except ClusterError as exc:
        raise HTTPException(exc.status, exc.message) from exc


@router.post("/register")
async def register(data: RegisterRequest):
    return await invoke("register", data)


@router.post("/heartbeat")
async def heartbeat(data: HeartbeatRequest):
    return await invoke("heartbeat", data)


@router.get("/state")
async def state():
    try:
        return await get_runtime().state()
    except ClusterError as exc:
        raise HTTPException(exc.status, exc.message) from exc
