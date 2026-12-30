"""Group switches live outside the camera catalog. Never rewrite per-camera flags."""
import json
import logging

from core.camera_catalog import service_path


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def read_groups(path):
    with path.open("rb") as source:
        raw = source.read(65537)
    if len(raw) > 65536:
        raise ValueError("Group configuration too large")
    data = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(data, dict) or set(data) != {"groups"} or not isinstance(data["groups"], dict):
        raise ValueError("Expected groups object")
    disabled = set()
    for name, cfg in data["groups"].items():
        if (not name or name != name.strip() or not isinstance(cfg, dict)
                or set(cfg) != {"enabled"} or type(cfg["enabled"]) is not bool):
            raise ValueError("Each group needs a boolean enabled flag")
        if not cfg["enabled"]:
            disabled.add(name)
    return disabled


class GroupControl:
    def __init__(self, settings):
        self.path = service_path(settings.cluster_group_config_path)
        self.interval = settings.cluster_group_reload_interval
        self.check_at = 0
        self.error = None

    def load(self):
        try:
            groups = read_groups(self.path)
        except (ValueError, OSError, RecursionError) as exc:
            if self.error != type(exc).__name__:
                logging.getLogger("camera_cluster").warning(
                    "GROUP_CONFIG_INVALID path=%s error=%s keeping previous switches", self.path, type(exc).__name__)
            self.error = type(exc).__name__
            return None
        self.error = None
        return groups
