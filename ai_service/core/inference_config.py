"""YOLO prediction options for the camera inference process."""

FRAME_SIZE = (640, 480)  # OpenCV uses (width, height).
ALLOWED_CLASS_NAMES = ("hang", "shelf")

INFERENCE_CONFIG = {
    "conf": 0.4,
    "iou": 0.45,
    "imgsz": [480, 640],
    "classes": [0],
    "verbose": False,
}
