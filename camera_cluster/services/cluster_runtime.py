"""One master, one control lock, four fields per camera and lease-only handover."""
import asyncio
import logging
import time
from collections import Counter
from repositories.cluster_repository import RamClusterRepository
from core.camera_catalog import load_camera_catalog, service_path
from core.camera_state import ActivationQueue
from core.group_control import GroupControl
from services.preview import PreviewHub
from core.local_master_session import LocalMasterSession


class ClusterError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message
        super().__init__(message)


class ClusterRuntime:
    def __init__(self, repository, settings, clock=time.time, startup_delay=0):
        self.repo, self.config, self.clock = repository, settings, clock
        self.catalog, self.workers = {}, {}
        self.control = asyncio.Lock()
        self.roi_lock = asyncio.Lock()
        self.activation = ActivationQueue(settings)
        self.groups = GroupControl(settings)
        self.preview = PreviewHub(settings)
        self.camera_health = {}
        self.disabled_cameras = {}
        self.eligible = ()
        self.rebalancing = False
        self.last_batch = []
        self.confirmed_epochs = {}
        self.last_claims = {}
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
        self.preview.invalidate(row["camera_id"])
        self.camera_health.pop(row["camera_id"], None)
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
            await self._save_camera({
                "camera_id": cid, "owner_worker_id": None,
                "assignment_epoch": self.repo.epoch_base,
                "lease_expires_at": self.recovery_until,
            }, "master_start")
        self.activation.restore(self.catalog)
        self.groups.check_at = now + self.groups.interval
        switches = self.groups.load()
        if switches is None and not self.activation.path.exists() and self.groups.error != "FileNotFoundError":
            raise ValueError("Invalid initial camera group configuration")
        await self._switch_groups(switches, await self.repo.list_cameras())
        self.master_until = self.clock() + 30
        self.healthy = True
        if background:
            self.task = asyncio.create_task(self._loop())

    async def stop(self):
        self.healthy = False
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
            self.last_claims.pop(data.worker_id, None)
            self.workers[data.worker_id] = {
                "worker_id": data.worker_id, "last_seen": self.clock(),
                "ready": False, "ready_since": None, "online_since": None,
            }
            return await self._response(data.worker_id)

    async def heartbeat(self, data, preview_capable=False, monitor_capable=False):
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
            reports = {(c.camera_id, c.assignment_epoch): c for c in data.cameras}
            worker["preview_capable"] = preview_capable
            self.last_claims[data.worker_id] = claims
            for row in await self.repo.list_cameras():
                # Runtime readiness is diagnostic; a live worker keeps its leases
                # while recovering inference/capture locally.
                if (row["owner_worker_id"] == data.worker_id
                        and row["lease_expires_at"] > now
                        and (row["camera_id"], row["assignment_epoch"]) in claims):
                    self.confirmed_epochs[row["camera_id"]] = row["assignment_epoch"]
                    claim = reports[row["camera_id"], row["assignment_epoch"]]
                    self.camera_health[row["camera_id"]] = (now, claim.connected, claim.detecting)
                    row["lease_expires_at"] = now + self.config.cluster_lease_seconds
                    await self._save_camera(row)
            reply = await self._response(data.worker_id)
            if preview_capable:
                reply["preview_requests"] = self.preview.requests(reply["assignments"], reply["server_time"])
            elif monitor_capable:
                reply["preview_requests"] = []
            return reply

    def group_disabled(self, cid):
        return str(self.catalog[cid].get("group_id", 0)) in self.activation.disabled_groups

    async def _switch_groups(self, disabled, rows):
        queue = self.activation
        if disabled is None or disabled == queue.disabled_groups:
            return
        old = queue.disabled_groups
        stopped = {cid for cid, c in self.catalog.items() if str(c.get("group_id", 0)) in disabled}
        pending = [cid for cid in queue.pending if cid not in stopped]
        for cid, camera in self.catalog.items():
            if str(camera.get("group_id", 0)) in old - disabled and cid not in pending:
                pending.append(cid)
        try:
            await asyncio.to_thread(queue.persist, pending, queue.next_at, disabled)
        except OSError:
            self.groups.error = "ActivationWriteFailed"
            if not self.healthy:
                raise
            logging.getLogger("camera_cluster").error("GROUP_SWITCH_FAILED unable to save activation queue")
            return
        queue.disabled_groups, queue.pending = disabled, pending
        self.last_batch = [cid for cid in self.last_batch if cid not in stopped]
        for row in rows:
            if row["camera_id"] in stopped:
                self.preview.invalidate(row["camera_id"])
                if row["owner_worker_id"] is not None:
                    await self._revoke(row, "group_disabled")
        logging.getLogger("camera_cluster").info("GROUP_SWITCH disabled=%s pending=%d", sorted(disabled), len(pending))

    def roi_status(self, row):
        if self.group_disabled(row["camera_id"]):
            return "disabled"
        if row["camera_id"] in self.activation.pending:
            return "queued"
        if row["owner_worker_id"] is None or row["lease_expires_at"] <= self.clock():
            return "unassigned"
        if self.confirmed_epochs.get(row["camera_id"]) == row["assignment_epoch"]:
            return "confirmed"
        return "waiting"

    async def apply_roi(self, cid, regions, commit):
        # The caller serializes edits. File validation and backups run outside control.
        async with self.control:
            self.require_ready()
            row = await self.repo.get_camera(cid)
            assigned = self.roi_status(row) in ("waiting", "confirmed")
            if assigned:
                # Keep the same worker and expiry. Only a claim for the new epoch
                # can renew the lease. Never reset the handover barrier.
                row["assignment_epoch"] += 1
                self.repo.validate_camera(row)
            source = next(camera for camera in self.repo.catalog if camera["_id"] == cid)
            commit()
            self.preview.invalidate(cid)
            self.camera_health.pop(cid, None)
            self.catalog[cid]["roi"] = regions
            source["roi"] = regions
            if assigned:
                await self._save_camera(row, "roi_updated")
            return self.roi_status(row)

    async def add_cameras(self, cameras, commit):
        """Prepare both RAM views before the atomic catalog replacement."""
        async with self.control:
            self.require_ready()
            sources, rows = self.repo.prepare_additions(cameras, self.recovery_until)
            catalog = self.catalog.copy()
            pending = self.activation.pending.copy()
            for camera in cameras:
                cid = camera["_id"]
                catalog[cid] = {k: v for k, v in camera.items() if k not in ("_id", "enabled")}
                catalog[cid]["camera_id"] = cid
                if str(camera.get("group_id", 0)) not in self.activation.disabled_groups:
                    pending.append(cid)
            if cameras:
                await asyncio.to_thread(self.activation.persist, pending, self.activation.next_at)
            self.require_ready()
            commit()
            # No I/O or suspension between commit and publishing the prepared state.
            self.repo.catalog, self.repo.rows = sources, rows
            self.catalog, self.activation.pending = catalog, pending
            return sum(c["_id"] in pending for c in cameras)

    async def _release_batch(self, now, rows):
        queue = self.activation
        if not queue.pending or now < max(queue.next_at, self.recovery_until):
            return
        by_id = {r["camera_id"]: r for r in rows}
        # Give the last batch time to claim its leases. An offline RTSP source
        # must not halt activation indefinitely.
        if now < queue.next_at + 2 * self.config.cluster_heartbeat_interval and any(
                self.roi_status(by_id[cid]) != "confirmed" for cid in self.last_batch):
            return
        release = [cid for cid in queue.pending if by_id[cid]["lease_expires_at"] <= now]
        release = release[:self.config.cluster_camera_activation_batch]
        if not release:
            return
        remaining = [cid for cid in queue.pending if cid not in release]
        next_at = now + self.config.cluster_camera_activation_interval
        try:
            await asyncio.to_thread(queue.persist, remaining, next_at)
        except OSError:
            logging.getLogger("camera_cluster").error("Cannot save camera activation progress")
            return
        queue.pending, queue.next_at = remaining, next_at
        self.last_batch = release

    async def _response(self, worker_id):
        now = self.clock()
        assignments = [dict(self.catalog[row["camera_id"]], **row)
                       for row in await self.repo.list_cameras()
                       if row["owner_worker_id"] == worker_id and row["lease_expires_at"] > now]
        return {"worker_id": worker_id, "server_time": self.clock(),
                "heartbeat_interval": self.config.cluster_heartbeat_interval, "assignments": assignments}

    async def tick(self):
        switches = None
        if self.clock() >= self.groups.check_at:
            self.groups.check_at = self.clock() + self.groups.interval
            switches = await asyncio.to_thread(self.groups.load)
        async with self.control:
            self.require_ready()
            now = self.clock()
            self.master_until = now + 30
            eligible = sorted(wid for wid, w in self.workers.items()
                              if w["last_seen"] + self.config.cluster_lease_seconds > now
                              and w["online_since"] is not None
                              and now - w["online_since"] >= self.config.cluster_recovery_delay)
            rows = await self.repo.list_cameras()
            await self._switch_groups(switches, rows)
            if tuple(eligible) != self.eligible:
                self.eligible = tuple(eligible)
                self.rebalancing = True
            for row in rows:
                if row["owner_worker_id"] is not None and row["lease_expires_at"] <= now:
                    await self._revoke(row, "lease_expired")
            if not eligible:
                return
            # Waiting cameras must not affect worker targets or the rebalance budget.
            await self._release_batch(now, rows)
            pending = set(self.activation.pending)
            rows = [r for r in rows if r["camera_id"] not in pending and not self.group_disabled(r["camera_id"])]
            counts = Counter(r["owner_worker_id"] for r in rows if r["owner_worker_id"] is not None)
            targets = {w: len(rows) // len(eligible) + (i < len(rows) % len(eligible))
                       for i, w in enumerate(eligible)}
            for row in sorted(rows, key=lambda r: r["camera_id"]):
                if row["owner_worker_id"] is not None or row["lease_expires_at"] > now:
                    continue
                candidates = [w for w in eligible if counts[w] < targets[w]]
                if not candidates:
                    break
                target = min(candidates, key=lambda w: (counts[w], w))
                row.update(owner_worker_id=target, assignment_epoch=row["assignment_epoch"] + 1,
                           lease_expires_at=now + self.config.cluster_lease_seconds)
                await self._save_camera(row, "assigned")
                counts[target] += 1
            # Group switches alone must never move an unrelated, live camera.
            if not self.rebalancing:
                return
            budget = self.config.cluster_rebalance_batch
            for row in sorted(rows, key=lambda r: r["camera_id"], reverse=True):
                owner = row["owner_worker_id"]
                if not budget or owner is None or counts[owner] <= targets.get(owner, 0):
                    continue
                await self._revoke(row, "rebalance")
                counts[owner] -= 1
                budget -= 1
            self.rebalancing = any(count > targets.get(wid, 0) for wid, count in counts.items())


    async def state(self):
        async with self.control:
            self.require_ready()
            rows = await self.repo.list_cameras()
            now = self.clock()
            workers = []
            for wid, worker in self.workers.items():
                assigned = [r for r in rows if r["owner_worker_id"] == wid and r["lease_expires_at"] > now]
                claims = self.last_claims.get(wid, set())
                missing = [r["camera_id"] for r in assigned
                           if (r["camera_id"], r["assignment_epoch"]) not in claims]
                workers.append(dict(worker, assigned_count=len(assigned), confirmed_count=len(assigned) - len(missing),
                                    missing_claims=missing))
            return {"healthy": self.healthy, "storage": "ram",
                    "disabled_groups": sorted(self.activation.disabled_groups),
                    "group_config_error": self.groups.error, "queued": len(self.activation.pending),
                    "epoch_base": self.repo.epoch_base,
                    "startup_recovery_until": self.recovery_until,
                    "history_size": len(self.repo.events), "history_limit": self.repo.events.maxlen,
                    "workers": workers, "cameras": rows}


_runtime = None


def get_runtime():
    if _runtime is None:
        raise ClusterError(503, "Cluster mode is not running")
    return _runtime


async def start_runtime(settings, *, clock=time.time, background=True):
    global _runtime
    if service_path(settings.cluster_camera_config_path) == service_path(settings.cluster_boot_state_path):
        raise ValueError("Camera config and boot state must use different files")
    catalog = await asyncio.to_thread(load_camera_catalog, settings.cluster_camera_config_path,
                                     settings.cluster_max_cameras, settings.cluster_max_rois_per_camera,
                                     include_disabled=True)
    cameras = [c for c in catalog if c["enabled"]]
    session = LocalMasterSession(settings.cluster_boot_state_path)
    session.open()
    runtime = ClusterRuntime(RamClusterRepository(cameras, epoch_base=session.epoch_base,
                                                 history_limit=settings.cluster_history_limit),
                             settings, clock=clock, startup_delay=settings.cluster_lease_seconds)
    runtime.local_session = session
    runtime.disabled_cameras = {c["_id"]: c["group_id"] for c in catalog if not c["enabled"]}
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
