"""Edit just one camera's ROI, preserving the rest of the source catalog."""
import asyncio
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from core.camera_catalog import Region, SERVICE_ROOT, load_camera_catalog, service_path
from services.cluster_runtime import ClusterError

BACKUPS = SERVICE_ROOT / "runtime" / "roi_backups"
CONFLICT = "Cấu hình đã thay đổi. Tải lại trang trước khi chỉnh tiếp."


def revision(regions):
    # Catalog parsing normalizes JSON integers to floats on startup.
    values = [Region.model_validate(r).model_dump() for r in regions]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def check_points(catalog, cid, regions):
    seen = set()
    for key, camera in catalog.items():
        for region in regions if key == cid else camera["roi"]:
            point = re.sub(r"^(start_|end_)", "", region["name"])
            if point in seen:
                raise ClusterError(422, f"Mã điểm {point} bị trùng trong danh sách camera.")
            seen.add(point)


def replace_regions(raw, data, index, regions):
    # Preserve BOM, CRLF, inline formatting and every unrelated byte. Verify
    # the result against the parsed object before accepting the text splice.
    cameras = data["cameras"] if isinstance(data, dict) else data
    cameras[index]["roi"] = regions
    text = raw.decode("utf-8")
    matches = list(re.finditer(r'"roi"\s*:\s*(?=\[)', text))
    if len(matches) == len(cameras):
        start = matches[index].end()
        _, end = json.JSONDecoder().raw_decode(text, start)
        newline = "\r\n" if "\r\n" in text else "\n"
        items = [json.dumps(r, ensure_ascii=False) for r in regions]
        block = "[" + newline + ("," + newline).join("        " + item for item in items) + newline + "      ]"
        updated = (text[:start] + block + text[end:]).encode("utf-8")
        if json.loads(updated) == data:
            return updated
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def prepare(runtime, cid, regions, path, temp):
    settings = runtime.config
    limits = settings.cluster_max_cameras, settings.cluster_max_rois_per_camera
    stat = path.stat()
    if stat.st_size > 8 * 1024 * 1024:
        raise ClusterError(422, "Tệp cấu hình vượt giới hạn kích thước.")
    raw = path.read_bytes()
    data = json.loads(raw)
    cameras = data["cameras"] if isinstance(data, dict) else data
    index = next((i for i, c in enumerate(cameras) if c.get("camera_id", c.get("_id")) == cid), None)
    if index is None or cameras[index].get("roi") != runtime.catalog[cid]["roi"]:
        raise ClusterError(409, CONFLICT)
    updated = replace_regions(raw, data, index, regions)
    with temp.open("wb") as output:
        output.write(updated)
        output.flush()
        os.fsync(output.fileno())
    # Avoid silently loading unrelated external edits or writing to an outdated camera.
    proposed = load_camera_catalog(str(temp), *limits)
    expected = [dict(c, roi=regions) if c["_id"] == cid else c for c in runtime.repo.catalog]
    if proposed != expected:
        raise ClusterError(409, CONFLICT)
    return backup_and_commit(path, temp, stat, raw)


def backup_and_commit(path, temp, stat, raw):
    BACKUPS.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=BACKUPS, prefix=path.stem + "-", suffix=".json", delete=False) as backup:
        backup.write(raw)
        backup.flush()
        os.fsync(backup.fileno())

    def commit():
        current = path.stat()
        if (current.st_ino, current.st_size, current.st_mtime_ns) != (stat.st_ino, stat.st_size, stat.st_mtime_ns):
            raise ClusterError(409, CONFLICT)
        os.replace(temp, path)

    return commit


async def save_regions(runtime, cid, expected_revision, regions):
    async with runtime.roi_lock:
        current = runtime.catalog[cid]["roi"]
        if revision(current) != expected_revision:
            raise ClusterError(409, CONFLICT)
        if len(regions) > runtime.config.cluster_max_rois_per_camera:
            raise ClusterError(422, "Số lượng ROI vượt giới hạn của camera.")
        check_points(runtime.catalog, cid, regions)
        if regions == current:
            return runtime.roi_status(await runtime.repo.get_camera(cid))
        path = service_path(runtime.config.cluster_camera_config_path)
        try:
            with tempfile.TemporaryDirectory(dir=path.parent, prefix=".roi-") as folder:
                temp = Path(folder) / "cameras.json"
                commit = await asyncio.to_thread(prepare, runtime, cid, regions, path, temp)
                return await runtime.apply_roi(cid, regions, commit)
        except OSError:
            raise ClusterError(500, "Không thể sao lưu hoặc ghi tệp cấu hình camera.") from None
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ClusterError(422, "Cấu hình camera không hợp lệ. Kiểm tra lại tệp JSON và ROI.") from None
