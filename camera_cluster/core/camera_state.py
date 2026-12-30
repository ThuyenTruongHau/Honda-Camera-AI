"""Local editor files are isolated by the configured catalog, including in tests."""
import hashlib
import json
import os
import tempfile
from pathlib import Path

from core.camera_catalog import service_path


def editor_directory(settings):
    catalog = service_path(settings.cluster_camera_config_path)
    key = hashlib.sha256(os.path.normcase(str(catalog)).encode()).hexdigest()[:16]
    return service_path(settings.cluster_boot_state_path).parent / "camera_drafts" / key


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as out:
            temp = Path(out.name)
            json.dump(value, out, ensure_ascii=False, indent=2, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


class ActivationQueue:
    """Persist only IDs and the next release time, never credentials or leases."""
    def __init__(self, settings):
        self.path = editor_directory(settings) / "activation.json"
        self.pending = []
        self.disabled_groups = set()
        self.next_at = 0

    def restore(self, catalog):
        if self.path.exists():
            data = json.loads(self.path.read_bytes())
            # An interrupted apply may have staged IDs before replacing the catalog.
            self.pending = [cid for cid in data["pending"] if cid in catalog]
            self.next_at = float(data["next_at"])
            self.disabled_groups = set(data.get("disabled_groups", []))

    def persist(self, pending, next_at, disabled=None):
        groups = self.disabled_groups if disabled is None else disabled
        write_json(self.path, dict(pending=pending, next_at=next_at, disabled_groups=sorted(groups)))
