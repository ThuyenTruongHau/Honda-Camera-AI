"""Editor inputs. An empty camera_path on update retains the stored URL."""
from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Rectangle(StrictInput):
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


class DraftCamera(StrictInput):
    model_config = ConfigDict(str_strip_whitespace=True)
    camera_id: str = Field(pattern=r"^[a-zA-Z0-9_-][a-zA-Z0-9_.-]*$", max_length=128)
    camera_name: str = Field(min_length=1, max_length=128)
    camera_path: str = Field(max_length=2048)
    enabled: bool
    config_version: int = Field(ge=1)
    inference_group_id: str = Field(max_length=128)
    group_id: str = Field(min_length=1, max_length=128)
    roi: list[Rectangle] = Field(min_length=1)


class Revision(StrictInput):
    revision: str


class Preview(Revision):
    camera_path: str = Field(max_length=2048)
    original_id: str = ""


class SaveDraft(Revision):
    camera: DraftCamera
    original_id: str = ""
    preview_key: str = Field(default="", pattern=r"^[0-9a-f]{0,64}$")


class RemoveDraft(Revision):
    camera_id: str
