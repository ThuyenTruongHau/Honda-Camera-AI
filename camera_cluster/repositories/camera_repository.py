"""SQLite holds configuration only. Do not call from the heartbeat or tick loop."""
import json
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from uuid import uuid4

from core.camera_catalog import service_path, validate_catalog

SCHEMA = """
CREATE TABLE config_metadata(schema_version INTEGER, catalog_version INTEGER, revision INTEGER);
CREATE TABLE camera_groups(group_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL, version INTEGER NOT NULL);
CREATE TABLE inference_groups(id TEXT PRIMARY KEY, model_id TEXT NOT NULL);
CREATE TABLE cameras(
    camera_id TEXT PRIMARY KEY, camera_name TEXT NOT NULL, camera_path TEXT NOT NULL,
    group_id TEXT REFERENCES camera_groups(group_id), group_value TEXT NOT NULL,
    inference_group_id TEXT REFERENCES inference_groups(id), enabled INTEGER NOT NULL,
    config_version INTEGER NOT NULL);
CREATE TABLE camera_rois(
    camera_id TEXT REFERENCES cameras(camera_id), ordinal INTEGER, name TEXT NOT NULL,
    x1 REAL, y1 REAL, x2 REAL, y2 REAL, PRIMARY KEY(camera_id, ordinal));
CREATE TABLE config_history(
    revision INTEGER PRIMARY KEY, at REAL NOT NULL, action TEXT, target TEXT, version INTEGER);
"""


class VersionConflict(Exception):
    pass


def validated(data, limits):
    cameras = validate_catalog(data, *limits, include_disabled=True)
    for c in cameras:
        gid = c["group_id"]
        if type(gid) not in (str, int) or not str(gid).strip() or "/" in str(gid) or str(gid) in (".", ".."):
            raise ValueError("Invalid group_id")
        if c["enabled"] and any(not re.fullmatch(r"(?:start_|end_)?[0-9]+", r["name"]) for r in c["roi"]):
            raise ValueError("ROI IDs must be numeric after removing start_ or end_")
    return cameras


def record(db, action, target, version):
    db.execute("UPDATE config_metadata SET revision=revision+1")
    db.execute("INSERT INTO config_history SELECT revision, ?, ?, ?, ? FROM config_metadata",
               (time.time(), action, target, version))


def insert_regions(db, cid, regions):
    db.executemany("INSERT INTO camera_rois VALUES (?,?,?,?,?,?,?)",
                   ((cid, i, r["name"], r["x1"], r["y1"], r["x2"], r["y2"]) for i, r in enumerate(regions)))


class CameraDatabase:
    def __init__(self, settings):
        self.path = service_path(settings.cluster_database_path)
        self.limits = settings.cluster_max_cameras, settings.cluster_max_rois_per_camera

    @contextmanager
    def connection(self, write=False):
        # mode=rw prevents a missing file silently becoming an empty catalog.
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if db.execute("SELECT schema_version FROM config_metadata").fetchone()[0] != 1:
                    raise sqlite3.DatabaseError("Unsupported schema")
                yield db

    def create(self, data):
        cameras = validated(data, self.limits)
        version = data["schema_version"] if isinstance(data, dict) else 1
        models = data["inference_groups"] if version == 2 else {}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=False)
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript("BEGIN;" + SCHEMA)
                db.execute("INSERT INTO config_metadata VALUES (1,?,0)", (version,))
                db.executemany("INSERT INTO inference_groups VALUES (?,?)",
                               [(g, model["model_id"].strip()) for g, model in models.items()])
                for c in cameras:
                    gid, cid = str(c["group_id"]), c["_id"]
                    db.execute("INSERT OR IGNORE INTO camera_groups VALUES (?,1,1)", (gid,))
                    db.execute("INSERT INTO cameras VALUES (?,?,?,?,?,?,?,?)",
                               (cid, c["camera_name"], c["camera_path"], gid, json.dumps(c["group_id"]),
                                c["inference_group_id"] or None, c["enabled"], c["config_version"]))
                    insert_regions(db, cid, c["roi"])
                record(db, "import", "catalog", version)
        except Exception:
            self.path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _catalog(db):
        version = db.execute("SELECT catalog_version FROM config_metadata").fetchone()[0]
        result = {"schema_version": version, "cameras": []}
        if version == 2:
            result["inference_groups"] = {gid: {"model_id": model} for gid, model in
                                          db.execute("SELECT id, model_id FROM inference_groups")}
        regions = {}
        for r in db.execute("SELECT camera_id,name,x1,y1,x2,y2 FROM camera_rois ORDER BY camera_id,ordinal"):
            item = dict(r)
            cid = item.pop("camera_id")
            regions.setdefault(cid, []).append(item)
        for row in db.execute("SELECT * FROM cameras ORDER BY rowid"):
            c = dict(row)
            gid = json.loads(c.pop("group_value"))
            if c["group_id"] != str(gid):
                raise ValueError("Group mismatch")
            c.update(enabled=bool(c["enabled"]), group_id=gid, roi=regions.get(c["camera_id"], []))
            if version == 1:
                del c["inference_group_id"]
            result["cameras"].append(c)
        return result

    def export(self):
        with self.connection() as db:
            data = self._catalog(db)
            validated(data, self.limits)
            return data

    def boot(self):
        with self.connection(write=True) as db:
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Invalid camera references")
            cameras = validated(self._catalog(db), self.limits)
            groups = {}
            for gid, enabled, version in db.execute("SELECT * FROM camera_groups").fetchall():
                if not enabled:
                    version += 1
                    db.execute("UPDATE camera_groups SET enabled=1,version=? WHERE group_id=?", (version, gid))
                    record(db, "boot_enable", gid, version)
                groups[gid] = {"enabled": True, "version": version}
            return cameras, groups

    def toggle(self, gid, enabled, expected):
        with self.connection(write=True) as db:
            changed = db.execute("UPDATE camera_groups SET enabled=?,version=version+1 WHERE group_id=? AND version=?",
                                 (enabled, gid, expected))
            if changed.rowcount != 1:
                raise VersionConflict()
            record(db, "enable" if enabled else "disable", gid, expected + 1)

    def edit(self, cid, expected, regions, path):
        with self.connection(write=True) as db:
            changed = db.execute("""UPDATE cameras SET camera_path=COALESCE(?,camera_path),
                                 config_version=config_version+1 WHERE camera_id=? AND config_version=?""",
                                 (path, cid, expected))
            if changed.rowcount != 1:
                raise VersionConflict()
            if regions is not None:
                db.execute("DELETE FROM camera_rois WHERE camera_id=?", (cid,))
                insert_regions(db, cid, regions)
            action = "roi_rtsp" if path and regions else "rtsp" if path else "roi"
            record(db, action, cid, expected + 1)

    def history(self, limit):
        with self.connection() as db:
            return [dict(r) for r in db.execute("SELECT * FROM config_history ORDER BY revision DESC LIMIT ?", (limit,))]

    def backup(self):
        folder = self.path.parent / "backups"
        target = folder / (time.strftime("camera-%Y%m%d-%H%M%S-") + uuid4().hex[:8] + ".db")
        copy_database(self.path, target)
        return target


def copy_database(source, target):
    """SQLite online backup also includes committed changes in the WAL."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=1)) as src:
        if src.execute("SELECT schema_version FROM config_metadata").fetchone()[0] != 1:
            raise ValueError("Unknown database version")
        target.touch(exist_ok=False)
        try:
            with closing(sqlite3.connect(target)) as dst:
                deadline = time.monotonic() + 30

                def check_timeout(status, remaining, total):
                    if time.monotonic() > deadline:
                        raise TimeoutError("Backup timed out")

                src.backup(dst, pages=128, progress=check_timeout)
                if dst.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise ValueError("Integrity check failed")
        except Exception:
            target.unlink(missing_ok=True)
            raise
