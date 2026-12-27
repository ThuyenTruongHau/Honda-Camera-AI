"""Four-field camera ownership in RAM; the runtime serializes every operation."""
import copy
from collections import deque
from core.local_master_session import EPOCH_STRIDE


OWNERSHIP_FIELDS = {"camera_id", "owner_worker_id", "assignment_epoch", "lease_expires_at"}


class RamClusterRepository:
    def __init__(self, cameras=(), *, epoch_base=0, history_limit=1000):
        self.catalog = copy.deepcopy(list(cameras))
        self.rows = {}
        self.epoch_base = epoch_base
        self.events = deque(maxlen=history_limit)

    async def load_catalog(self):
        return copy.deepcopy(self.catalog)

    async def list_cameras(self):
        return copy.deepcopy(list(self.rows.values()))

    async def get_camera(self, camera_id):
        return copy.deepcopy(self.rows.get(camera_id))

    def validate_camera(self, row):
        if set(row) != OWNERSHIP_FIELDS:
            raise ValueError("Camera ownership must contain exactly four fields")
        if not self.epoch_base <= row["assignment_epoch"] < self.epoch_base + EPOCH_STRIDE:
            raise RuntimeError("Camera epoch range exhausted; restart master for a new generation")

    async def save_camera(self, row):
        self.validate_camera(row)
        self.rows[row["camera_id"]] = copy.deepcopy(row)

    def prepare_additions(self, cameras, recovery_until):
        catalog = self.catalog + copy.deepcopy(cameras)
        rows = self.rows.copy()
        for camera in cameras:
            cid = camera["_id"]
            if cid in rows:
                raise ValueError("Duplicate camera ID")
            row = dict(camera_id=cid, owner_worker_id=None, assignment_epoch=self.epoch_base,
                       lease_expires_at=recovery_until)
            self.validate_camera(row)
            rows[cid] = row
        return catalog, rows

    async def event(self, event):
        self.events.append(copy.deepcopy(event))

    async def close(self):
        pass
