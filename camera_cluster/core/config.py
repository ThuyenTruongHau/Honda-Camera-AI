"""Configuration for the independent camera allocation service."""
from pathlib import Path
from ipaddress import IPv4Network
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=Path(__file__).resolve().parents[1] / ".env",
                                     case_sensitive=False, extra="ignore")
    app_host: str = "0.0.0.0"
    app_port: int = Field(default=8002, ge=1, le=65535)
    app_debug: bool = False
    log_level: str = "INFO"
    cluster_camera_config_path: str = "config/cameras.json"
    cluster_group_config_path: str = "config/camera_groups.json"
    cluster_group_reload_interval: float = Field(default=2, gt=0)
    cluster_preview_enabled: bool = True
    cluster_preview_max_fps: int = Field(default=5, ge=1, le=15)
    cluster_preview_jpeg_quality: int = Field(default=75, ge=20, le=95)
    cluster_preview_max_cameras: int = Field(default=3, ge=1, le=16)
    cluster_preview_timeout: float = Field(default=10, gt=0, le=120)
    cluster_preview_max_age: float = Field(default=3, gt=0, le=30)
    cluster_boot_state_path: str = "runtime/cluster_boot.json"
    cluster_max_cameras: int = Field(default=1000, ge=1)
    cluster_max_rois_per_camera: int = Field(default=256, ge=1)
    cluster_history_limit: int = Field(default=1000, ge=0)
    cluster_heartbeat_interval: float = Field(default=3.0, gt=0)
    cluster_lease_seconds: float = Field(default=15.0, gt=0)
    cluster_tick_seconds: float = Field(default=1.0, gt=0)
    cluster_recovery_delay: float = Field(default=10.0, ge=0)
    cluster_rebalance_batch: int = Field(default=10, ge=1)
    cluster_camera_activation_batch: int = Field(default=3, ge=1)
    cluster_camera_activation_interval: float = Field(default=10, gt=0)
    cluster_rtsp_networks: list[IPv4Network] = Field(
        default=["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"])
    cluster_rtsp_ports: list[int] = Field(default=[554, 322, 8554])

    @model_validator(mode="after")
    def validate_runtime(self):
        if self.app_debug:
            raise ValueError("Camera coordinator requires one process and APP_DEBUG=false")
        if self.cluster_lease_seconds <= self.cluster_heartbeat_interval * 2:
            raise ValueError("Lease must exceed two heartbeat intervals")
        if not self.cluster_camera_config_path.strip() or not self.cluster_boot_state_path.strip():
            raise ValueError("Camera config and boot state paths are required")
        return self
