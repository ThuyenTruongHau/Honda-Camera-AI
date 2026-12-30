"""Inference process. GPU imports stay out of the controller and CPU-only tests."""
import time
from collections import Counter
from core.model_catalog import load_model_catalog
from services.cluster_capture import owns
from core.point_contract import END_POINT_EMPTY, normalize_point_id
from core.roi_geometry import DETECTION_CONFIDENCE_THRESHOLD, ROI_OVERLAP_THRESHOLD, roi_overlap_ratio
from core.inference_config import ALLOWED_CLASS_NAMES, INFERENCE_CONFIG
from shared.logger import setup_logger
from shared.diagnostics import DetectionEvidence
from services.preview import PreviewWriter
from shared.model_runtime import load_detection_model
from shared.model_pool import ModelPool


def labels_for_rois(boxes, names, rois):
    regions = [(normalize_point_id(roi["name"]), roi) for roi in rois]
    regions = [(name, roi) for name, roi in regions if name != END_POINT_EMPTY]
    labels = {name: "trong" for name, roi in regions}
    for x1, y1, x2, y2, confidence, class_id in boxes:
        # Both model names map to the same occupied label for logic_service.
        if (not confidence > DETECTION_CONFIDENCE_THRESHOLD
                or class_id != 0 or names[0] not in ALLOWED_CLASS_NAMES):
            continue
        for name, roi in regions:
            if roi_overlap_ratio((x1, y1, x2, y2), roi) > ROI_OVERLAP_THRESHOLD:
                labels[name] = "hang"
    return labels


def publish_result(item, labels, authority, results):
    key = (item["camera_id"], item["assignment_epoch"])
    if (not owns(authority, *key)
            or item.get("model_id", "default") != authority.get(key[0], {}).get("model_id", "default")):
        return False
    # captured_at is local scheduling state, never part of the HTTP payload.
    snapshot = {k: item[k] for k in ("camera_id", "assignment_epoch", "captured_at")}
    points = {normalize_point_id(name): {"label": label, "group_id": str(item.get("group_id", ""))}
              for name, label in labels.items()
              if normalize_point_id(name) != END_POINT_EMPTY and label in ("hang", "trong")}
    snapshot.update(points=points)
    results[key] = snapshot
    return True


def select_batch(frames, authority, processed, last_selected, config, available_models=None):
    candidates = []
    now = time.time()
    for key in list(frames.keys()):
        item = frames.get(key)
        grant = authority.get(key[0], {})
        if (item and grant.get("epoch") == key[1] and grant["deadline"] > time.monotonic()
                and item.get("model_id", "default") == grant.get("model_id", "default")
                and (available_models is None or item.get("model_id", "default") in available_models)
                and item["captured_at"] > processed.get(key, 0)
                and now - item["captured_at"] <= config["cluster_max_frame_age"]):
            candidates.append(dict(item, preview=grant["preview"]) if grant.get("preview") else item)
    # A busy source can replace its latest frame on every pass. Scheduling by
    # observation age alone could starve it forever behind slower sources.
    candidates.sort(key=lambda item: (last_selected.get((item["camera_id"], item["assignment_epoch"]), 0), item["camera_id"]))
    if not candidates:
        return []
    model_id = candidates[0].get("model_id", "default")
    limit = config.get("models", {}).get(model_id, {}).get("batch_size", config.get("cluster_inference_batch_size", 4))
    return [item for item in candidates if item.get("model_id", "default") == model_id][:limit]


def infer_batch(model, device, batch, authority, results, evidence, preview=None):
    predictions = model.predict([item["frame"] for item in batch], device=device, **INFERENCE_CONFIG)
    if len(predictions) != len(batch):
        raise ValueError("Inference must return one result per frame")
    for item, prediction in zip(batch, predictions):
        boxes = prediction.boxes.data.tolist() if prediction.boxes is not None else []
        labels = labels_for_rois(boxes, prediction.names, item["roi"])
        if publish_result(item, labels, authority, results):
            if preview and item.get("preview"):
                try:
                    preview.offer(item, boxes, prediction.names, labels)
                except Exception:
                    # A dropped preview must never mark a loaded model as failed.
                    pass
            evidence.record(item["camera_id"], item["frame"], boxes, prediction.names,
                            item["roi"], labels,
                            camera_name=item.get("camera_name") or item["camera_id"])


def detector_process(authority, frames, results, health, stop, config, preview_slots=None):
    logger = setup_logger("camera_ai_service", config.get("log_level"), log_dir=config.get("log_dir"))
    evidence = DetectionEvidence(config)
    preview = PreviewWriter(preview_slots) if preview_slots else None
    health.update(ready=False, initialized=False, busy_since=0.0, error=False,
                  loading_since=0.0, loading_model_id="")
    pool = None
    try:
        import ultralytics
        import torch
        import cv2
        logger.info("MODEL_ENV torch=%s ultralytics=%s opencv=%s cuda_available=%s", torch.__version__, ultralytics.__version__, cv2.__version__, torch.cuda.is_available())
        config = dict(config)
        config["models"] = config.get("models") or load_model_catalog(config)
        pool = ModelPool(config["models"], health, load_detection_model,
                         config.get("model_idle_unload_seconds", 60), config.get("model_retry_seconds", 10))
        health["initialized"] = True
        processed, last_selected = {}, {}
        selection_round = 0
        while not stop.is_set():
            counts = Counter(value.get("model_id", "default") for cid, value in list(authority.items())
                             if owns(authority, cid, value["epoch"]))
            pool.sync(counts)
            batch = select_batch(frames, authority, processed, last_selected, config, pool.loaded)
            if not batch:
                time.sleep(0.02)
                continue
            health["busy_since"] = time.monotonic()
            mid = batch[0].get("model_id", "default")
            selection_round += 1
            try:
                infer_batch(*pool.loaded[mid], batch, authority, results, evidence, preview)
                for item in batch:
                    key = (item["camera_id"], item["assignment_epoch"])
                    processed[key] = item["captured_at"]
                    last_selected[key] = selection_round
            except Exception as exc:
                pool.fail(mid, exc)
                pool.publish(counts)
            finally:
                health["busy_since"] = 0.0
            for key in list(processed):
                if not owns(authority, *key):
                    processed.pop(key, None)
                    last_selected.pop(key, None)
            evidence.prune({key[0] for key in processed})
    except Exception as exc:
        logger.error("MODEL_FAILED error_type=%s reason=%s", type(exc).__name__, exc)
        health.update(error=True, ready=False, busy_since=0.0,
                      error_type=type(exc).__name__, error_message=str(exc))
    finally:
        if pool is not None:
            pool.close()
        health["ready"] = False
        health["initialized"] = False
