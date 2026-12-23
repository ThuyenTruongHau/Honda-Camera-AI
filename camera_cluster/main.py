"""Camera management only: no inference, detection ingest, POS or robot API."""
import logging
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from api.cluster import router
from api.roi import router as roi_router
from fastapi.staticfiles import StaticFiles
from core.camera_catalog import SERVICE_ROOT
from core.config import Settings
from services.cluster_runtime import ClusterError, get_runtime, start_runtime


@asynccontextmanager
async def lifespan(app):
    settings = Settings()
    if int(os.environ.get("WEB_CONCURRENCY", "1")) != 1:
        raise RuntimeError("Camera coordinator supports exactly one application worker")
    logging.basicConfig(level=settings.log_level.upper())
    runtime = await start_runtime(settings)
    app.state.runtime = runtime
    try:
        yield
    finally:
        await runtime.stop()


app = FastAPI(title="Camera Cluster Coordinator", version="1.0.0", lifespan=lifespan)
app.include_router(router)
app.include_router(roi_router)
app.mount("/roi/assets", StaticFiles(directory=SERVICE_ROOT / "web"), name="roi_assets")


@app.exception_handler(ClusterError)
async def cluster_error(request, exc):
    return JSONResponse({"detail": exc.message}, status_code=exc.status)


@app.exception_handler(RequestValidationError)
async def invalid_input(request, exc):
    # Pydantic error.input may contain a full RTSP URL, including credentials.
    if not request.url.path.startswith("/api/roi/"):
        return await request_validation_exception_handler(request, exc)
    return JSONResponse({"detail": "Dữ liệu không hợp lệ. Kiểm tra lại các trường."}, status_code=422)


@app.get("/groups", include_in_schema=False)
async def groups_page():
    return FileResponse(SERVICE_ROOT / "web" / "groups.html", headers={"Cache-Control": "no-cache"})


@app.get("/")
async def root():
    return {"service": "camera_cluster", "role": "camera allocation"}


@app.get("/health")
async def health():
    try:
        get_runtime().require_ready()
    except ClusterError as exc:
        raise HTTPException(exc.status, exc.message) from exc
    return {"status": "healthy"}


if __name__ == "__main__":
    import uvicorn
    settings = Settings()
    uvicorn.run("main:app", host=settings.app_host, port=settings.app_port, reload=False, workers=1)
