"""Local model definitions; parsing never imports a GPU backend or loads weights."""
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


SERVICE_ROOT = Path(__file__).resolve().parents[1]


class ModelSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    weight_path: str = Field(min_length=1)
    batch_size: int = Field(ge=1)


def validate_models(definitions, batch_size=4):
    if not isinstance(definitions, dict) or not 1 <= len(definitions) <= 5:
        raise ValueError("Model catalog must define 1 to 5 models")
    result = {}
    try:
        for mid, raw in definitions.items():
            if not isinstance(mid, str) or not mid.strip() or mid != mid.strip() or len(mid) > 128:
                raise ValueError("Invalid model ID")
            if not isinstance(raw, dict):
                raise ValueError("Invalid model definition")
            result[mid] = ModelSpec.model_validate({"batch_size": batch_size, **raw}).model_dump()
    except Exception:
        raise ValueError("Invalid model configuration; check IDs, weight_path and batch_size") from None
    return result


def load_model_catalog(config):
    batch_size = config.get("cluster_inference_batch_size", 4)
    path = config.get("models_config_path", "")
    if not path:
        return validate_models({"default": {"weight_path": config["weight_path"]}}, batch_size)
    target = Path(path).expanduser()
    if not target.is_absolute():
        target = SERVICE_ROOT / target
    with target.open("rb") as source:
        raw = source.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("Model catalog exceeds file size limit")
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict) or set(data) != {"models"}:
        raise ValueError("Expected a models object in the model catalog")
    return validate_models(data["models"], batch_size)
