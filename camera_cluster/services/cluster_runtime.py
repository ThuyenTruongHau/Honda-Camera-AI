"""One master, one control lock, four fields per camera and lease-only handover."""
import asyncio
import logging
import time
from collections import Counter
from repositories.cluster_repository import RamClusterRepository
from core.camera_catalog import service_path
from repositories.camera_repository import CameraDatabase
from services.group_control import ClusterError, GroupControl
from core.local_master_session import LocalMasterSession


class ClusterRuntime:
    def __init__(self, repository, settings, clock=time.time, startup_delay=0, database=None, groups=None):
        self.repo, self.config, self.clock = repository, settings, clock
        self.catalog, self.workers = {}, {}
        self.control = asyncio.Lock()
        self.groups = GroupControl(self, database, groups)
        self.eligible = set()
        self.balancing = False
        self.confirmed_epochs = {}
        self.master_until = 0.0
        self.healthy = False
        self.task = None
        self.failure_reason = None
        self.startup_delay = startup_delay
        self.recovery_until = 0.0
        self.local_session = None

    def require_ready(self):
        if not self.healthy or self.clock() >= self.master_until:
            raise ClusterError(503, "Cluster controller unavailable")

    async def _save_camera(self, row, reason=None):
        await self.repo.save_camera(row)
        if reason:
            await self.repo.event(dict(row, at=self.clock(), reason=reason))

    async def _revoke(self, row, reason):
        # Keep the old expiry as the handover barrier. Never issue an overlapping lease.
        # A group can be switched off while a rebalance/re-registration is draining.
        if row["owner_worker_id"] and row["lease_expires_at"] > self.clock():
            self.groups.pending[row["camera_id"]] = (row["owner_worker_id"], row["lease_expires_at"])
        row["owner_worker_id"] = None
        await self._save_camera(row, reason)

    async def start(self, background=True):
        now = self.clock()
        self.recovery_until = now + self.startup_delay
        for raw in await self.repo.load_catalog():
            cid = str(raw["_id"])
            if cid in self.catalog:
                raise ValueError("Camera IDs must be unique")
            self.catalog[cid] = {k: v for k, v in raw.items() if k not in ("_id", "enabled")}
            self.catalog[cid]["camera_id"] = cid
            self.groups.add(raw)
            await self._save_camera({
                "camera_id": cid, "owner_worker_id": None,
                "assignment_epoch": self.repo.epoch_base,
                "lease_expires_at": self.recovery_until,
            }, "master_start")
        self.master_until = self.clock() + 30
        self.healthy = True
        if background:
            self.task = asyncio.create_task(self._loop())

    async def stop(self):
        self.healthy = False
        if self.groups.writes:
            await asyncio.gather(*self.groups.writes, return_exceptions=True)
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        try:
            await self.repo.close()
        finally:
            if self.local_session:
                self.local_session.close()
                self.local_session = None

    async def _loop(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.healthy = False
                self.failure_reason = type(exc).__name__
                logging.getLogger("camera_cluster").error("Cluster controller stopped: %s", self.failure_reason)
                return
            await asyncio.sleep(self.config.cluster_tick_seconds)

    def _worker(self, worker_id):
        worker = self.workers.get(worker_id)
        if worker is None:
            raise ClusterError(409, "Register this worker before sending data")
        return worker

    async def register(self, data):
        async with self.control:
            self.require_ready()
            # Register always means empty local state. Also safe when a lost reply is retried.
            for row in await self.repo.list_cameras():
                if row["owner_worker_id"] == data.worker_id:
                    await self._revoke(row, "worker_register")
            self.workers[data.worker_id] = {
                "worker_id": data.worker_id, "last_seen": self.clock(),
                "ready": False, "ready_since": None, "online_since": None,
            }
            return await self._response(data.worker_id)

    async def heartbeat(self, data):
        async with self.control:
            self.require_ready()
            worker = self._worker(data.worker_id)
            now = self.clock()
            online = worker["last_seen"] + self.config.cluster_lease_seconds > now
            previous_ready = worker["ready_since"] if online else None
            previous_online = worker["online_since"] if online else None
            worker.update(last_seen=now, ready=data.ready,
                          online_since=previous_online if previous_online is not None else now,
                          ready_since=(previous_ready if previous_ready is not None else now) if data.ready else None)
            claims = {(c.camera_id, c.assignment_epoch) for c in data.cameras}
            self.groups.observe(data, now)
            for row in await self.repo.list_cameras():
                # Runtime readiness is diagnostic; a live worker keeps its leases
                # while recovering inference/capture locally.
                if (row["owner_worker_id"] == data.worker_id
                        and self.groups.active(row["camera_id"])
                        and row["lease_expires_at"] > now
                        and (row["camera_id"], row["assignment_epoch"]) in claims):
                    self.confirmed_epochs[row["camera_id"]] = row["assignment_epoch"]
                    row["lease_expires_at"] = now + self.config.cluster_lease_seconds
                    await self._save_camera(row)
            return await self._response(data.worker_id)

    def roi_status(self, row):
        if not self.groups.active(row["camera_id"]):
            return "disabled"
        if row["owner_worker_id"] is None or row["lease_expires_at"] <= self.clock():
            return "unassigned"
        if self.confirmed_epochs.get(row["camera_id"]) == row["assignment_epoch"]:
            return "confirmed"
        return "waiting"

    async def apply_camera(self, cid, changes):
        # Database work finished outside control. Read the current owner under lock.
        async with self.control:
            row = await self.repo.get_camera(cid)
            assigned = self.roi_status(row) in ("confirmed", "waiting")
            if assigned:
                # Keep the same worker and expiry. Only a claim for the new epoch
                # can renew the lease. Never reset the handover barrier.
                row["assignment_epoch"] += 1
                self.repo.validate_camera(row)
            source = next(camera for camera in self.repo.catalog if camera["_id"] == cid)
            self.catalog[cid].update(changes)
            source.update(changes)
            if assigned:
                await self._save_camera(row, "camera_updated")
            return self.roi_status(row)

    async def _response(self, worker_id):
        now = self.clock()
        assignments = [dict(self.catalog[row["camera_id"]], **row)
                       for row in await self.repo.list_cameras()
                       if row["owner_worker_id"] == worker_id and row["lease_expires_at"] > now
                       and self.groups.active(row["camera_id"])]
        return {"worker_id": worker_id, "server_time": self.clock(),
                "capture_groups": sorted(gid for gid, ids in self.groups.members.items()
                                         if any(cid not in self.groups.disabled for cid in ids)),
                "heartbeat_interval": self.config.cluster_heartbeat_interval, "assignments": assignments}

    async def tick(self):
        async with self.control:
            self.require_ready()
            now = self.clock()
            self.master_until = now + 30
            eligible = sorted(wid for wid, w in self.workers.items()
                              if w["last_seen"] + self.config.cluster_lease_seconds > now
                              and w["online_since"] is not None
                              and now - w["online_since"] >= self.config.cluster_recovery_delay)
            rows = [r for r in await self.repo.list_cameras() if self.groups.active(r["camera_id"])]
            # A smaller catalog alone must never displace a healthy camera.
            # Rebalance only after a worker joins/recovers, across as many ticks
            # as needed to respect the existing movement budget.
            if self.eligible != set(eligible):
                self.balancing = bool(set(eligible) - self.eligible)
                self.eligible = set(eligible)
            for row in rows:
                if row["owner_worker_id"] is not None and row["lease_expires_at"] <= now:
                    await self._revoke(row, "lease_expired")
            if not eligible:
                return
            counts = Counter(r["owner_worker_id"] for r in rows if r["owner_worker_id"] is not None)
            targets = {w: len(rows) // len(eligible) + (i < len(rows) % len(eligible))
                       for i, w in enumerate(eligible)}
            for row in sorted(rows, key=lambda r: r["camera_id"]):
                if row["owner_worker_id"] is not None or row["lease_expires_at"] > now:
                    continue
                target = min(eligible, key=lambda w: (counts[w], w))
                self.groups.pending.pop(row["camera_id"], None)
                row.update(owner_worker_id=target, assignment_epoch=row["assignment_epoch"] + 1,
                           lease_expires_at=now + self.config.cluster_lease_seconds)
                await self._save_camera(row, "assigned")
                counts[target] += 1
            if not self.balancing:
                return
            budget = self.config.cluster_rebalance_batch
            for row in sorted(rows, key=lambda r: r["camera_id"], reverse=True):
                owner = row["owner_worker_id"]
                if not budget or owner is None or counts[owner] <= targets.get(owner, 0):
                    continue
                await self._revoke(row, "rebalance")
                counts[owner] -= 1
                budget -= 1
            self.balancing = any(counts[w] > targets[w] for w in eligible)

    async def state(self):
        async with self.control:
            self.require_ready()
            return {"healthy": self.healthy, "storage": "ram",
                    "startup_recovery_until": self.recovery_until,
                    "history_size": len(self.repo.events), "history_limit": self.repo.events.maxlen,
                    "workers": list(self.workers.values()), "cameras": await self.repo.list_cameras()}


_runtime = None


def get_runtime():
    if _runtime is None:
        raise ClusterError(503, "Cluster mode is not running")
    return _runtime


async def start_runtime(settings, *, clock=time.time, background=True):
    global _runtime
    if service_path(settings.cluster_camera_config_path) == service_path(settings.cluster_boot_state_path):
        raise ValueError("Camera config and boot state must use different files")
    database = CameraDatabase(settings)
    if database.path in (service_path(settings.cluster_camera_config_path), service_path(settings.cluster_boot_state_path)):
        raise ValueError("Database, import source and boot state must use different paths")
    if not database.path.is_file():
        raise RuntimeError("Missing SQLite catalog. Run python catalog_cli.py import before starting the master.")
    session = LocalMasterSession(settings.cluster_boot_state_path)
    session.open()
    try:
        cameras, groups = await asyncio.to_thread(database.boot)
    except BaseException:
        session.close()
        raise
    runtime = ClusterRuntime(RamClusterRepository(cameras, epoch_base=session.epoch_base,
                                                 history_limit=settings.cluster_history_limit),
                             settings, clock=clock, startup_delay=settings.cluster_lease_seconds,
                             database=database, groups=groups)
    runtime.local_session = session
    try:
        await runtime.start(background=background)
    except BaseException:
        try:
            await runtime.repo.close()
        finally:
            session.close()
        raise
    _runtime = runtime
    return runtime
