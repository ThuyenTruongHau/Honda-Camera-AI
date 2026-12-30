"""One shared draft list per catalog. All operations use the ROI editor lock."""
import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
from ipaddress import IPv4Address
from pathlib import Path
from urllib.parse import urlsplit

from core.camera_catalog import load_camera_catalog, service_path
from core.camera_state import editor_directory, write_json
from schemas.roi import DraftCamera
from services.cluster_runtime import ClusterError
from services.roi_editor import CONFLICT, backup_and_commit

PREVIEW_SECRET = secrets.token_bytes(32)
MAX_BYTES = 8 * 1024 * 1024


def preview_key(url):
    return hmac.digest(PREVIEW_SECRET, url.encode(), "sha256").hex()


def endpoint(url):
    source = urlsplit(url)
    return (source.hostname, source.port or (322 if source.scheme == "rtsps" else 554),
            source.path or "/", source.query)


def check_url(url, settings):
    try:
        source = urlsplit(url)
        host = IPv4Address(source.hostname)
        port = source.port if source.port is not None else (322 if source.scheme == "rtsps" else 554)
        if (source.scheme not in ("rtsp", "rtsps") or source.fragment or not 0 < port <= 65535
                or re.search(r"[\s\\\x00-\x1f\x7f]", url) or source.netloc.endswith(":")):
            raise ValueError()
    except (ValueError, TypeError):
        raise ClusterError(422, "Nhập URL RTSP hợp lệ với địa chỉ IPv4 của camera.") from None
    if port not in settings.cluster_rtsp_ports or not any(host in net for net in settings.cluster_rtsp_networks):
        raise ClusterError(422, "IP hoặc cổng RTSP nằm ngoài phạm vi được phép trên Master.")


def camera_id(camera):
    return camera.get("camera_id", camera.get("_id"))


def check_new(settings, groups, existing, additions):
    if len(existing) + len(additions) > settings.cluster_max_cameras:
        raise ClusterError(422, "Số camera vượt giới hạn của Master.")
    ids = {camera_id(c) for c in existing}
    urls = set()
    for c in existing:
        try:
            urls.add(endpoint(c["camera_path"]))
        except ValueError:
            pass  # Older catalogs accept other camera source formats.
    points = {re.sub(r"^(start_|end_)", "", r["name"]) for c in existing for r in c["roi"]}
    for c in additions:
        cid = c["camera_id"]
        if cid in ids:
            raise ClusterError(422, f"{cid} · ID camera đã tồn tại.")
        ids.add(cid)
        check_url(c["camera_path"], settings)
        key = endpoint(c["camera_path"])
        if key in urls:
            raise ClusterError(422, f"{cid} · Luồng RTSP đã tồn tại.")
        urls.add(key)
        if c["inference_group_id"] not in (groups or [""]):
            raise ClusterError(422, f"{cid} · Nhóm inference không hợp lệ.")
        if len(c["roi"]) > settings.cluster_max_rois_per_camera:
            raise ClusterError(422, f"{cid} · Quá nhiều ROI.")
        for r in c["roi"]:
            point = re.sub(r"^(start_|end_)", "", r["name"])
            if point in points:
                raise ClusterError(422, f"{cid} · Mã điểm {point} đã được sử dụng.")
            points.add(point)


class DraftList:
    def __init__(self, settings, revision=None):
        self.settings = settings
        self.path = service_path(settings.cluster_camera_config_path)
        self.file = editor_directory(settings) / "pending_cameras.json"
        self.stat = self.path.stat()
        if self.stat.st_size > MAX_BYTES:
            raise ClusterError(422, "Tệp cấu hình vượt giới hạn kích thước.")
        self.raw = self.path.read_bytes()
        self.data = json.loads(self.raw)
        self.catalog = self.data if isinstance(self.data, list) else self.data["cameras"]
        self.groups = list(self.data.get("inference_groups", {})) if isinstance(self.data, dict) else []
        self.revision, self.items = "0", []
        if self.file.exists():
            state = json.loads(self.file.read_bytes())
            self.revision = state["revision"]
            self.items = [DraftCamera.model_validate(c).model_dump() for c in state["cameras"]]
            # A crash after os.replace but before cleanup must not replay the batch.
            known = {camera_id(c): c["camera_path"] for c in self.catalog}
            if self.items and all(known.get(c["camera_id"]) == c["camera_path"] for c in self.items):
                self.items, self.revision = [], "0"
        if revision is not None and self.revision != revision:
            raise ClusterError(409, "Danh sách chờ đã thay đổi. Hãy tải lại trang trước khi tiếp tục.")

    def public(self):
        drafts = []
        for c in self.items:
            host, port, _, _ = endpoint(c["camera_path"])
            entry = {k: v for k, v in c.items() if k != "camera_path"}
            drafts.append(dict(entry, address=f"{host}:{port}"))
        return dict(revision=self.revision, cameras=drafts, inference_groups=self.groups,
                    catalog_count=len(self.catalog))

    def index(self, cid):
        for i, camera in enumerate(self.items):
            if camera["camera_id"] == cid:
                return i
        raise ClusterError(409, CONFLICT)

    def save(self, edit):
        camera = edit.camera.model_dump()
        i = self.index(edit.original_id) if edit.original_id else len(self.items)
        if not camera["camera_path"] and i < len(self.items):
            camera["camera_path"] = self.items[i]["camera_path"]
        elif not hmac.compare_digest(edit.preview_key, preview_key(camera["camera_path"])):
            raise ClusterError(422, "Hãy lấy ảnh thành công từ URL mới trước khi lưu nháp.")
        others = self.items[:i] + self.items[i + 1:]
        check_new(self.settings, self.groups, self.catalog + others, [camera])
        self.items[i:i + 1] = [camera]
        self.write()

    def write(self):
        self.revision = secrets.token_hex(16)
        write_json(self.file, dict(revision=self.revision, cameras=self.items))

    def prepare(self, runtime, temp):
        if not self.items:
            raise ClusterError(409, "Không có camera chờ áp dụng.")
        check_new(self.settings, self.groups, self.catalog, self.items)
        # The only outer array in either supported schema is the camera list.
        # Preserve the original formatting and verify the splice before commit.
        text = self.raw.decode("utf-8")
        end = text.rfind("]")
        nl = "\r\n" if "\r\n" in text else "\n"
        indent = "  " if isinstance(self.data, list) else "    "
        blocks = [nl.join(indent + line for line in json.dumps(c, ensure_ascii=False, indent=2).split("\n"))
                  for c in self.items]
        result = (text[:end].rstrip() + ("," if self.catalog else "") + nl +
                  ("," + nl).join(blocks) + nl + indent[2:] + text[end:]).encode()
        self.catalog.extend(self.items)
        if len(result) > MAX_BYTES or json.loads(result) != self.data:
            raise ClusterError(422, "Không thể ghép camera vào tệp cấu hình. Kiểm tra định dạng và kích thước.")
        with temp.open("wb") as out:
            out.write(result)
            out.flush()
            os.fsync(out.fileno())
        proposed = load_camera_catalog(temp, self.settings.cluster_max_cameras,
                                       self.settings.cluster_max_rois_per_camera)
        count = len(runtime.repo.catalog)
        if (proposed[:count] != runtime.repo.catalog or
                [c["_id"] for c in proposed[count:]] != [c["camera_id"] for c in self.items if c["enabled"]]):
            raise ClusterError(409, CONFLICT)
        return proposed[count:], backup_and_commit(self.path, temp, self.stat, self.raw)


async def apply_drafts(runtime, drafts):
    with tempfile.TemporaryDirectory(dir=drafts.path.parent, prefix=".camera-") as folder:
        additions, commit = await asyncio.to_thread(drafts.prepare, runtime, Path(folder) / "cameras.json")
        queued = await runtime.add_cameras(additions, commit)
        runtime.disabled_cameras.update({c["camera_id"]: c["group_id"] for c in drafts.items if not c["enabled"]})
    try:
        drafts.file.unlink(missing_ok=True)
    except OSError:
        logging.getLogger("camera_cluster").warning("Applied draft file pending cleanup")
    return dict(added=len(drafts.items), enabled=queued)
