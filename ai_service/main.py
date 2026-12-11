import logging

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
from shared.logger import setup_logger
from core.config import Settings
from services.cluster_runtime import ClusterAIService

logger = logging.getLogger("camera_ai_service")

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events"""
    settings = Settings()
    setup_logger("camera_ai_service", settings.log_level, "ai", settings.log_dir)
    logger.info("Starting CameraAI Service...")
    ai_service = ClusterAIService(settings)
    app.state.ai_service = ai_service

    try:
        logger.info("Initializing Camera Detector...")
        await ai_service.start()
        logger.info("AI service is running on")
        yield
    except Exception as exc:
        logger.error("SERVICE_START_FAILED error_type=%s", type(exc).__name__)
        raise
    finally:
        logger.info("Shutting down Camera Detector...")
        await ai_service.stop()
        logger.info("AI_service stopped")

# Create FastAPI app
app = FastAPI(
    title="Camera AI Service",
    description="AI-powered camera service",
    version="1.0.0",
    lifespan=lifespan
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
async def root():
    return {"message": "Camera AI Service API", "version": "1.0.0"}

@app.get("/health")
async def health_check():
    service = getattr(app.state, "ai_service", None)
    if not service or not service.ready():
        detail = (service.health.get("error_message") or service.health.get("error_type") or "AI model or capture runtime is not ready") if service and service.manager else "AI runtime is starting"
        raise HTTPException(503, detail)
    return {"status": "healthy", "registered": service.registered,
            "cameras": len(service.assignments), "stopping": len(service.stopping)}


@app.get("/diagnostics/cameras")
async def camera_diagnostics():
    service = getattr(app.state, "ai_service", None)
    if service is None or not service.manager:
        raise HTTPException(503, "AI runtime is starting or stopped")
    return service.diagnostics()

if __name__ == "__main__":
    import uvicorn
    settings = Settings()
    uvicorn.run(
        "main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=settings.app_debug
    )
