from pydantic_settings import BaseSettings
from dotenv import load_dotenv

load_dotenv()

class Settings(BaseSettings):
    # CORS
    cors_origins: str = "http://localhost:3000"
    
    # Environment
    app_env: str = "development"
    app_debug: bool = True
    app_host: str = "0.0.0.0"
    app_port: int = 8001
    
    # Logging
    log_level: str = "INFO"

    # RCS
    ics_host: str = "192.168.50.39"
    area_id_by_group: dict[str, int] = {"MSWE": 1, "MS2": 4}
    robot_poll_interval: float = 1.0
    ai_data_stale_seconds: float = 30.0

    # Service
    time_recognition: int = 30

    class Config:
        env_file = ".env"
        case_sensitive = False
        extra = "ignore"

settings = Settings()
