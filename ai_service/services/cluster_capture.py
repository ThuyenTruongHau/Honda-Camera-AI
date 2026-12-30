"""Dynamic RTSP threads; stop events are local to the AI controller."""
import queue
import threading
import time
from contextlib import contextmanager
from shared.logger import setup_logger
from core.inference_config import FRAME_SIZE


# FFmpeg's default OpenCV backend serializes open() inside each process. Keep
# that queue in Python so STOP/expired leases can cancel before entering C++.
_FFMPEG_OPEN_LOCK = threading.Lock()


def owns(authority, camera_id, epoch):
    current = authority.get(camera_id)
    return bool(current and current["epoch"] == epoch and current["deadline"] > time.monotonic())


@contextmanager
def _open_slot(opening, stop, authority, camera_id, epoch):
    acquired = []
    try:
        for gate in (opening, _FFMPEG_OPEN_LOCK):
            while not stop.is_set() and owns(authority, camera_id, epoch):
                if gate.acquire(timeout=0.1):
                    acquired.append(gate)
                    break
            else:
                yield False
                return
        yield not stop.is_set() and owns(authority, camera_id, epoch)
    finally:
        for gate in reversed(acquired):
            gate.release()


def capture_camera(assignment, authority, frames, stop, config, opening, camera_health=None):
    import cv2
    logger = setup_logger("camera_ai_service", config.get("log_level"), log_dir=config.get("log_dir"))
    cid, epoch = assignment["camera_id"], assignment["assignment_epoch"]
    key = (cid, epoch)
    cap = None
    attempts, frame_count, last_frame_at = 0, 0, None

    def update(status, **details):
        if camera_health is not None:
            camera_health[key] = {"status": status, "attempts": attempts, "progress_at": time.monotonic(),
                                  "frames_received": frame_count, "last_frame_at": last_frame_at, **details}

    try:
        while not stop.is_set() and owns(authority, cid, epoch):
            try:
                update("WAITING_TO_OPEN")
                with _open_slot(opening, stop, authority, cid, epoch) as allowed:
                    if not allowed:
                        break
                    attempts += 1
                    update("CONNECTING")
                    logger.info("RTSP_CONNECTING camera_id=%s epoch=%s attempt=%s", cid, epoch, attempts)
                    cap = cv2.VideoCapture(assignment["camera_path"], cv2.CAP_FFMPEG, [
                        cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, config["cluster_capture_open_timeout_ms"],
                        cv2.CAP_PROP_READ_TIMEOUT_MSEC, config["cluster_capture_read_timeout_ms"],
                    ])
                if not cap.isOpened():
                    update("OPEN_FAILED", error_type="OpenFailed")
                    logger.warning("RTSP_OPEN_FAILED camera_id=%s epoch=%s attempt=%s retry_seconds=%s", cid, epoch, attempts, config["cluster_source_retry_delay"])
                    cap.release()
                    cap = None
                    stop.wait(config["cluster_source_retry_delay"])
                    continue
                last_frame = 0.0
                last_status = 0.0
                first_frame = True
                while not stop.is_set() and owns(authority, cid, epoch):
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        update("READ_FAILED", error_type="ReadFailed")
                        logger.warning("RTSP_READ_FAILED camera_id=%s epoch=%s frames_received=%s", cid, epoch, frame_count)
                        break
                    now = time.monotonic()
                    if now - last_frame < 1.0 / config["target_fps"]:
                        continue
                    last_frame = now
                    frame_count += 1
                    last_frame_at = time.time()
                    if first_frame or now - last_status >= 1.0:
                        update("STREAMING")
                        last_status = now
                    if first_frame:
                        logger.info("RTSP_STREAMING camera_id=%s epoch=%s source_size=%sx%s output_size=%sx%s", cid, epoch, frame.shape[1], frame.shape[0], *FRAME_SIZE)
                        first_frame = False
                    item = {"camera_id": cid, "assignment_epoch": epoch,
                            "model_id": assignment.get("model_id", "default"),
                            "inference_group_id": assignment.get("inference_group_id", ""),
                            "group_id": str(assignment.get("group_id", "")),
                            "camera_name": assignment.get("camera_name") or cid,
                            "captured_at": time.time(), "roi": assignment["roi"],
                            "frame": cv2.resize(frame, FRAME_SIZE)}
                    if owns(authority, cid, epoch) and not stop.is_set():
                        frames[key] = item
                cap.release()
                cap = None
                if not stop.is_set():
                    stop.wait(config["cluster_source_retry_delay"])
            except Exception as exc:
                # Never put a stream URL or credentials in diagnostic messages.
                update("ERROR", error_type=type(exc).__name__)
                logger.error("RTSP_ERROR camera_id=%s epoch=%s error_type=%s reason=%s", cid, epoch, type(exc).__name__, exc)
                if cap is not None:
                    cap.release()
                    cap = None
                stop.wait(config["cluster_source_retry_delay"])
    finally:
        if cap is not None:
            cap.release()
        try:
            del frames[key]
        except KeyError:
            pass
        update("STOPPED")
        logger.info("RTSP_STOPPED camera_id=%s epoch=%s frames_received=%s", cid, epoch, frame_count)


def capture_process(commands, events, authority, frames, config, camera_health=None):
    logger = setup_logger("camera_ai_service", config.get("log_level"), log_dir=config.get("log_dir"))
    logger.info("CAPTURE_OPEN_POLICY cancellable_wait=True native_opens_per_process=1 source=%s", __file__)
    running = {}
    opening = threading.BoundedSemaphore(config["cluster_start_concurrency"])
    while True:
        for key, (thread, stop) in list(running.items()):
            if not thread.is_alive():
                events.put({"camera_id": key[0], "assignment_epoch": key[1], "status": "STOPPED"})
                running.pop(key)
        try:
            command = commands.get(timeout=0.1)
        except queue.Empty:
            continue
        action = command["action"]
        if action == "SHUTDOWN":
            for thread, stop in running.values():
                stop.set()
            for thread, stop in running.values():
                thread.join(timeout=0.1)
            return
        assignment = command["assignment"]
        key = (assignment["camera_id"], assignment["assignment_epoch"])
        if action == "STOP":
            if key in running:
                running[key][1].set()
            else:
                events.put({"camera_id": key[0], "assignment_epoch": key[1], "status": "STOPPED"})
        elif action == "START" and key not in running:
            # Never allow a second generation for the same camera in this process.
            if any(k[0] == key[0] for k in running):
                events.put({"camera_id": key[0], "assignment_epoch": key[1], "status": "FAILED"})
                continue
            stop = threading.Event()
            thread = threading.Thread(target=capture_camera,
                                      args=(assignment, authority, frames, stop, config, opening, camera_health), daemon=True)
            running[key] = (thread, stop)
            thread.start()
