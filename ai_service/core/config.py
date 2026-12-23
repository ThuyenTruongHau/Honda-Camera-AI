from pathlib import Path

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env",
        case_sensitive=False,
        extra="ignore",
    )

    # HTTP server
    app_debug: bool = False
    app_host: str = "0.0.0.0"
    app_port: int = 8000

    # Logging and local snapshots
    log_level: str = "INFO"
    log_dir: str = "logs"
    camera_summary_interval: float = Field(default=15.0, gt=0)
    detection_log_interval: float = Field(default=10.0, gt=0)
    debug_save_snapshots: bool = False
    debug_snapshot_interval: float = Field(default=30.0, gt=0)
    debug_snapshot_dir: str = "logs/snapshots"

    # Camera capture and inference
    num_process: int = 4
    capture_group_processes: dict[str, int] = Field(default_factory=dict)
    weight_path: str = "weights/ModelHN_170926.engine"
    # Empty keeps the legacy default model from WEIGHT_PATH.
    models_config_path: str = ""
    model_idle_unload_seconds: float = Field(default=60.0, ge=0)
    model_retry_seconds: float = Field(default=10.0, gt=0)
    target_fps: float = 5.0

    # Camera assignments come from the coordinator's JSON catalog.
    worker_id: str = Field(min_length=1, max_length=128)
    cluster_url: str = Field(default="http://127.0.0.1:8002", validation_alias=AliasChoices("CLUSTER_URL", "MASTER_URL", "cluster_url"))
    ai_data_url: str = "http://127.0.0.1:8001/ai-data"
    cluster_heartbeat_interval: float = Field(default=3.0, gt=0)
    cluster_http_timeout: float = Field(default=2.0, gt=0)
    cluster_lease_margin: float = Field(default=1.0, ge=0)
    cluster_max_frame_age: float = Field(default=3.0, gt=0)
    cluster_report_interval: float = Field(default=1.0, gt=0)
    cluster_report_batch_size: int = Field(default=32, ge=1)
    cluster_inference_batch_size: int = Field(default=4, ge=1)
    cluster_inference_timeout: float = Field(default=10.0, gt=0)
    cluster_model_start_timeout: float = Field(default=120.0, gt=0)
    cluster_capture_open_timeout_ms: int = Field(default=4000, ge=1)
    cluster_capture_read_timeout_ms: int = Field(default=4000, ge=1)
    cluster_camera_stop_timeout: float = Field(default=6.0, gt=0)
    cluster_start_concurrency: int = Field(default=8, ge=1)
    cluster_source_retry_delay: float = Field(default=2.0, gt=0)
    cluster_process_restart_delay: float = Field(default=3.0, gt=0)

    @model_validator(mode="after")
    def validate_runtime(self):
        if self.app_debug:
            raise ValueError("Cluster AI requires APP_DEBUG=false")
        if not self.worker_id.strip():
            raise ValueError("Cluster AI requires WORKER_ID")
        if self.num_process < 1 or self.target_fps <= 0:
            raise ValueError("NUM_PROCESS and TARGET_FPS must be positive")
        if self.capture_group_processes and (
                sum(self.capture_group_processes.values()) != self.num_process
                or any(n < 1 for n in self.capture_group_processes.values())):
            raise ValueError("CAPTURE_GROUP_PROCESSES must divide NUM_PROCESS into positive counts")
        if not self.cluster_url.startswith(("http://", "https://")):
            raise ValueError("CLUSTER_URL must be an HTTP(S) base URL")
        if self.ai_data_url and not self.ai_data_url.startswith(("http://", "https://")):
            raise ValueError("AI_DATA_URL must be an HTTP(S) endpoint or empty")
        return self
