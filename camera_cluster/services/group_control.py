"""Serialized configuration writes, independent of the heartbeat lock."""
import asyncio
import sqlite3

from repositories.camera_repository import VersionConflict


class ClusterError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message
        super().__init__(message)


class GroupControl:
    def __init__(self, runtime, db, groups):
        self.runtime, self.db = runtime, db
        self.states = groups or {}
        self.members = {}
        self.disabled = set()
        self.pending = {}
        self.inventory = {}
        self.config_lock = asyncio.Lock()
        self.database_ok = db is not None
        self.writes = set()

    def add(self, camera):
        gid, cid = str(camera.get("group_id", 0)), camera["_id"]
        self.states.setdefault(gid, {"enabled": True, "version": 1})
        self.members.setdefault(gid, []).append(cid)
        if not camera.get("enabled", True):
            self.disabled.add(cid)

    def active(self, cid):
        gid = str(self.runtime.catalog[cid].get("group_id", 0))
        return cid not in self.disabled and self.states[gid]["enabled"]

    def observe(self, data, now):
        if data.captures is None:
            return
        entries = {(c.camera_id, c.assignment_epoch): c for c in data.captures}
        self.inventory[data.worker_id] = (now, entries)
        # A worker sends a complete inventory after applying its previous response.
        # Include older epochs: a preceding ROI edit may still be stopping.
        present = {c.camera_id for c in data.captures} | {c.camera_id for c in data.cameras}
        for cid, (owner, _) in list(self.pending.items()):
            if owner == data.worker_id and cid not in present:
                self.pending.pop(cid)

    async def query(self, method, *args):
        if not self.db:
            raise ClusterError(503, "Chưa kết nối cơ sở dữ liệu.")
        try:
            result = await asyncio.to_thread(getattr(self.db, method), *args)
        except VersionConflict:
            raise ClusterError(409, "Cấu hình đã thay đổi. Hãy tải lại trang.") from None
        except (sqlite3.Error, OSError, ValueError):
            self.database_ok = False
            raise ClusterError(503, "Không thể truy cập SQLite. Kiểm tra cơ sở dữ liệu.") from None
        if method != "history":
            self.database_ok = True
        return result

    async def write(self, operation, *args):
        # A disconnected browser must not cancel the RAM update after COMMIT.
        async def run():
            async with self.config_lock:
                self.runtime.require_ready()
                return await operation(*args)

        task = asyncio.create_task(run())
        self.writes.add(task)
        task.add_done_callback(self.writes.discard)
        return await asyncio.shield(task)

    async def toggle(self, gid, enabled, expected):
        state = self.states.get(gid)
        if state is None:
            raise ClusterError(404, "Không tìm thấy nhóm.")
        if expected != state["version"]:
            raise ClusterError(409, "Trạng thái đã thay đổi. Hãy tải lại trang.")
        if state["enabled"] != enabled:
            await self.query("toggle", gid, enabled, expected)
            rt = self.runtime
            async with rt.control:
                state.update(enabled=enabled, version=expected + 1)
                rt.balancing = False
                if not enabled:
                    for cid in self.members[gid]:
                        row = await rt.repo.get_camera(cid)
                        if row["owner_worker_id"] is not None:
                            await rt._revoke(row, "group_disabled")
        return (await self.summary(gid))["groups"][0]

    def observation(self, row, now):
        timestamp, entries = self.inventory.get(row["owner_worker_id"], (0, {}))
        if now - timestamp > 3 * self.runtime.config.cluster_heartbeat_interval:
            return None
        return entries.get((row["camera_id"], row["assignment_epoch"]))

    async def summary(self, only=None):
        rt = self.runtime
        async with rt.control:
            if only is not None and only not in self.states:
                raise ClusterError(404, "Không tìm thấy nhóm.")
            now = rt.clock()
            rows = {r["camera_id"]: r for r in await rt.repo.list_cameras()}
            online = sum(w["last_seen"] + rt.config.cluster_lease_seconds > now for w in rt.workers.values())
            groups = []
            for gid in sorted(self.states):
                if only is not None and gid != only:
                    continue
                state = self.states[gid]
                ids = [cid for cid in self.members[gid] if cid not in self.disabled]
                assigned = connected = detecting = failed = waiting = stopping = overdue = 0
                wait_until = now
                for cid in ids:
                    row = rows[cid]
                    if row["owner_worker_id"] is not None and row["lease_expires_at"] > now:
                        assigned += 1
                        capture = self.observation(row, now)
                        if capture:
                            connected += capture.connected
                            detecting += capture.detecting
                            failed += capture.failed
                        elif rt.confirmed_epochs.get(cid) == row["assignment_epoch"]:
                            failed += 1
                    elif row["lease_expires_at"] > now:
                        waiting += 1
                        wait_until = max(wait_until, row["lease_expires_at"])
                    if cid in self.pending:
                        stopping += 1
                        overdue += self.pending[cid][1] <= now
                if not state["enabled"]:
                    status = "DEGRADED" if overdue else "DISABLING" if stopping else "DISABLED"
                elif not online and ids:
                    status = "OFFLINE"
                elif failed:
                    status = "DEGRADED"
                elif detecting < len(ids):
                    status = "ENABLING"
                else:
                    status = "RUNNING"
                groups.append(dict(group_id=gid, **state, status=status, camera_count=len(ids),
                                   roi_count=sum(len(rt.catalog[cid]["roi"]) for cid in ids),
                                   assigned=assigned, connected=connected, detecting=detecting,
                                   failed=failed, pending_stop=stopping, waiting_lease=waiting,
                                   lease_remaining=max(0, round(wait_until - now, 1))))
            return dict(groups=groups, workers_online=online, workers_registered=len(rt.workers),
                        database_ok=self.database_ok, server_time=now)
