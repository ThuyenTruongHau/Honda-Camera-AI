"""Manual RTSP viewer: preserve aspect ratio with a 736 x 736 letterbox."""

import argparse
import logging
from pathlib import Path
import queue
import threading
from urllib.parse import urlsplit

import cv2
import numpy as np


SERVICE_ROOT = Path(__file__).resolve().parents[1]
MODEL_ENGINE_PATH = SERVICE_ROOT / "weights" / "ModelHNAE_12022601.engine"
INPUT_SIZE = 736
MAX_BATCH_SIZE = 4  # ModelHNAE_12022601.engine profile: batch 1..4.

# Dien RTSP tai day, hoac de trong de nhap khi chay chuong trinh.
ALL_SOURCES = [
    # "rtsp://USER:PASSWORD@CAMERA_IP:554/Streaming/Channels/101",
]

INFERENCE_CONFIG = {
    "conf": 0.4,
    "iou": 0.45,
    "imgsz": [INPUT_SIZE, INPUT_SIZE],
    "rect": False,
    "classes": [0],
    "verbose": False,
}

LOGGER = logging.getLogger("engine_viewer")
_OPEN_LOCK = threading.Lock()
WINDOW_NAME = "Engine - letterbox 736x736 (Q / Esc: exit)"


class CamThread(threading.Thread):
    """Keep only the latest native-resolution frame, reconnect on failure."""

    def __init__(self, url, index):
        super().__init__(daemon=True, name=f"camera-{index}")
        self.url = url
        self.cam_id = f"CAM {index}: {urlsplit(url).hostname or 'unknown'}"
        self.stop_event = threading.Event()
        self.frame_queue = queue.Queue(maxsize=1)

    def run(self):
        while not self.stop_event.is_set():
            cap = None
            try:
                # Serialize native FFmpeg opens; waiting remains cancellable.
                while not self.stop_event.is_set():
                    if _OPEN_LOCK.acquire(timeout=0.1):
                        break
                else:
                    return
                try:
                    if self.stop_event.is_set():
                        return
                    cap = cv2.VideoCapture(
                        self.url,
                        cv2.CAP_FFMPEG,
                        [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 4000,
                         cv2.CAP_PROP_READ_TIMEOUT_MSEC, 4000],
                    )
                finally:
                    _OPEN_LOCK.release()

                if not cap.isOpened():
                    LOGGER.warning("%s: cannot open stream; retry in 2s", self.cam_id)
                else:
                    LOGGER.info("%s: stream connected", self.cam_id)
                    while not self.stop_event.is_set():
                        ok, frame = cap.read()
                        if not ok or frame is None:
                            LOGGER.warning("%s: read failed; reconnecting", self.cam_id)
                            break
                        # No resize here: letterbox must receive the original frame.
                        if self.frame_queue.full():
                            try:
                                self.frame_queue.get_nowait()
                            except queue.Empty:
                                pass
                        self.frame_queue.put_nowait(frame)
            except Exception as exc:
                # Avoid printing credentials from RTSP URLs in exception messages.
                LOGGER.warning("%s: capture error (%s)", self.cam_id, type(exc).__name__)
            finally:
                if cap is not None:
                    cap.release()
            self.stop_event.wait(2)


def predict_frames(model, frames, letterbox, device):
    """Pad native frames to square; never send more than four images at once."""
    results = []
    for start in range(0, len(frames), MAX_BATCH_SIZE):
        batch = [letterbox(image=frame) for frame in frames[start:start + MAX_BATCH_SIZE]]
        results.extend(model.predict(batch, device=device, **INFERENCE_CONFIG))
    return results


def make_grid(handlers, latest):
    columns = min(3, len(handlers))
    rows = (len(handlers) + columns - 1) // columns
    grid = np.zeros((rows * INPUT_SIZE, columns * INPUT_SIZE, 3), dtype=np.uint8)
    for index, handler in enumerate(handlers):
        tile = latest[index]
        tile = tile.copy() if tile is not None else np.zeros(
            (INPUT_SIZE, INPUT_SIZE, 3), dtype=np.uint8
        )
        cv2.putText(tile, handler.cam_id, (15, 35), cv2.FONT_HERSHEY_SIMPLEX,
                    0.7, (0, 255, 0), 2)
        if latest[index] is None:
            cv2.putText(tile, "Waiting for frame...", (15, 75),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 200, 255), 2)
        y, x = divmod(index, columns)
        grid[y * INPUT_SIZE:(y + 1) * INPUT_SIZE,
             x * INPUT_SIZE:(x + 1) * INPUT_SIZE] = tile
    scale = min(1.0, 1600 / grid.shape[1], 900 / grid.shape[0])
    if scale < 1:
        grid = cv2.resize(grid, (round(grid.shape[1] * scale), round(grid.shape[0] * scale)))
    return grid


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=str(MODEL_ENGINE_PATH),
                        help="Engine filename inside ai_service/weights, or an absolute path")
    parser.add_argument("--source", action="append", help="RTSP URL; repeat for more cameras")
    parser.add_argument("--device", type=int, default=0, help="CUDA GPU index (default: 0)")
    return parser.parse_args()


def main():
    args = parse_args()
    model_path = Path(args.model)
    if not model_path.is_absolute():
        model_path = SERVICE_ROOT / "weights" / model_path
    if not model_path.is_file():
        raise FileNotFoundError(f"Engine not found: {model_path}")

    sources = args.source if args.source is not None else list(ALL_SOURCES)
    if not sources:
        print("Nhap RTSP tung camera. De trong va Enter de bat dau.", flush=True)
        while True:
            source = input(f"RTSP cam {len(sources) + 1}: ").strip()
            if not source:
                break
            sources.append(source)
    if not sources:
        raise ValueError("Chua nhap RTSP camera.")
    for source in sources:
        if urlsplit(source).scheme.lower() not in {"rtsp", "rtsps"}:
            raise ValueError("Camera sources must be RTSP URLs.")

    # Lazy imports let --help work without TensorRT/CUDA installed.
    import torch
    import tensorrt  # noqa: F401 -- fail clearly if the engine runtime is missing.
    from ultralytics import YOLO
    from ultralytics.data.augment import LetterBox

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is unavailable; a TensorRT engine requires an NVIDIA GPU.")
    LOGGER.info("Loading %s on GPU %s; input 736x736; max batch 4", model_path, args.device)
    model = YOLO(str(model_path), task="detect")
    letterbox = LetterBox(new_shape=(INPUT_SIZE, INPUT_SIZE), auto=False, scale_fill=False)
    # Initialize the backend before starting capture threads.
    predict_frames(model, [np.full((INPUT_SIZE, INPUT_SIZE, 3), 114, dtype=np.uint8)],
                   letterbox, args.device)

    handlers = [CamThread(url, i + 1) for i, url in enumerate(sources)]
    latest = [None] * len(handlers)
    try:
        cv2.namedWindow(WINDOW_NAME, cv2.WINDOW_AUTOSIZE)
        for handler in handlers:
            handler.start()
        LOGGER.info("Viewer ready. Q or Esc to exit.")
        while True:
            frames, indices = [], []
            for index, handler in enumerate(handlers):
                try:
                    frames.append(handler.frame_queue.get_nowait())
                    indices.append(index)
                except queue.Empty:
                    pass
            if frames:
                results = predict_frames(model, frames, letterbox, args.device)
                for index, result in zip(indices, results):
                    # Results use coordinates of the padded 736x736 input.
                    latest[index] = result.plot()
            cv2.imshow(WINDOW_NAME, make_grid(handlers, latest))
            if cv2.waitKey(10) & 0xFF in (27, ord("q"), ord("Q")):
                break
            if cv2.getWindowProperty(WINDOW_NAME, cv2.WND_PROP_VISIBLE) < 1:
                break
    finally:
        for handler in handlers:
            handler.stop_event.set()
        for handler in handlers:
            if handler.ident is not None:
                handler.join(timeout=5)
        cv2.destroyAllWindows()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        LOGGER.error("%s: %s", type(exc).__name__, exc)
        raise SystemExit(1)
