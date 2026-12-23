"""Camera edits share the same write queue as group switches."""
import hashlib
import json
import re
from urllib.parse import urlsplit

from services.cluster_runtime import ClusterError


def revision(camera):
    contents = [camera["camera_id"], camera["config_version"], camera["roi"]]
    return hashlib.sha256(json.dumps(contents, sort_keys=True).encode()).hexdigest()


def masked_rtsp(value):
    try:
        url = urlsplit(value)
        if url.scheme not in ("rtsp", "rtsps") or not url.hostname or url.port == 0:
            return None
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        port = f":{url.port}" if url.port else ""
        return f"{url.scheme}://{host}{port}/…"
    except ValueError:
        return None


def check_points(runtime, cid, regions):
    seen = set()
    for key, camera in runtime.catalog.items():
        if key in runtime.groups.disabled:
            continue
        for region in regions if key == cid else camera["roi"]:
            point = re.sub(r"^(start_|end_)", "", region["name"])
            if point in seen:
                raise ClusterError(422, f"Mã điểm {point} bị trùng trong danh sách camera.")
            seen.add(point)


async def save_camera(runtime, cid, expected, regions, path):
    current = runtime.catalog[cid]
    if revision(current) != expected:
        raise ClusterError(409, "Cấu hình đã thay đổi. Tải lại trang trước khi chỉnh tiếp.")
    updates = {}
    if regions is not None and regions != current["roi"]:
        if len(regions) > runtime.config.cluster_max_rois_per_camera:
            raise ClusterError(422, "Số lượng ROI vượt giới hạn.")
        check_points(runtime, cid, regions)
        updates["roi"] = regions
    if path is not None and path != current["camera_path"]:
        if (not masked_rtsp(path) or any(ch.isspace() or ord(ch) < 32 for ch in path)
                or "\\" in path or "#" in path):
            raise ClusterError(422, "URL RTSP không hợp lệ. Dùng rtsp:// hoặc rtsps://.")
        updates["camera_path"] = path
    if updates:
        version = current["config_version"]
        updates["config_version"] = version + 1
        await runtime.groups.query("edit", cid, version, updates.get("roi"), updates.get("camera_path"))
        status = await runtime.apply_camera(cid, updates)
    else:
        status = runtime.roi_status(await runtime.repo.get_camera(cid))
    return {"revision": revision(current), "status": status, "rtsp_display": masked_rtsp(current["camera_path"])}
