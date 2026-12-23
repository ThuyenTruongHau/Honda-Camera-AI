"""Offline import/restore to new files, online backup/export to local disk."""
import argparse
from collections import Counter
import json
import sqlite3

from core.camera_catalog import read_catalog, service_path
from core.config import Settings
from repositories.camera_repository import CameraDatabase, copy_database, validated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="Database path relative to camera_cluster or absolute")
    sub = parser.add_subparsers(dest="command", required=True)
    for action in ("check", "import"):
        sub.add_parser(action).add_argument("source", nargs="?")
    sub.add_parser("backup")
    sub.add_parser("export").add_argument("target")
    sub.add_parser("restore").add_argument("source")
    args = parser.parse_args()
    config = Settings()
    if args.db:
        config.cluster_database_path = args.db
    db = CameraDatabase(config)
    if db.path == service_path(config.cluster_boot_state_path):
        parser.error("Database and boot state must use different paths")
    if args.command == "backup":
        print(db.backup())
        return
    if args.command in ("check", "import"):
        data = read_catalog(args.source or config.cluster_camera_config_path)
        original = validated(data, db.limits)
        if args.command == "import":
            db.create(data)
            data = db.export()
            if validated(data, db.limits) != original:
                raise ValueError("Catalog round-trip mismatch")
    elif args.command == "restore":
        copy_database(service_path(args.source), db.path)
        data = db.export()
    else:
        data = db.export()
        target = service_path(args.target)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("x", encoding="utf-8") as output:
            json.dump(data, output, ensure_ascii=False, indent=2)
    cameras = validated(data, db.limits)
    print(f"{len(cameras)} cameras, {sum(len(c['roi']) for c in cameras)} ROI")
    print(dict(Counter(str(c["group_id"]) for c in cameras)))


if __name__ == "__main__":
    try:
        main()
    except FileExistsError:
        raise SystemExit("Target exists. Use a new path. No overwrite.") from None
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise SystemExit(f"{type(exc).__name__}: check catalog, file paths, schema and permissions") from None
