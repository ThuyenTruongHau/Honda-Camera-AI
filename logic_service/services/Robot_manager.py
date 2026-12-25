from shared.logger import get_logger
from typing import Dict
import os
import json
from time import monotonic

logger = get_logger("logic_service")


class RobotService:
    def __init__(self) -> None:
        self.robot_group_configs = {}
        self.robots_by_group = {}

    def update_snapshot(self, group_id, reports):
        allowed_robots = self.robot_group_configs.get(group_id, [])
        allowed_codes = {r.get("deviceCode") for r in allowed_robots if r.get("deviceCode")}
        allowed_names = {r.get("deviceName") for r in allowed_robots if r.get("deviceName")}
        filtered_reports = []

        for report in reports:
            device_code = report.get("deviceCode")
            device_name = report.get("deviceName")
            if device_code:
                if device_code in allowed_codes:
                    filtered_reports.append(report)
            elif device_name and device_name in allowed_names:
                filtered_reports.append(report)

        received_at = monotonic()
        self.robots_by_group[group_id] = {
            report.get("deviceCode") or report.get("deviceName"):
            {**report, "received_at": received_at}
            for report in filtered_reports
        }

        if len(filtered_reports) != len(reports):
            logger.info(
                "RCS FILTER group=%s received=%s kept=%s ignored=%s",
                group_id, len(reports), len(filtered_reports),
                len(reports) - len(filtered_reports),
            )

    def load_robot_configs(self):
        config_dir = "config/robot_config"
        if not os.path.exists(config_dir):
            logger.error("The config path does not exist")
            return

        for filename in os.listdir(config_dir):
            if not filename.lower().endswith("_robot.json"):
                continue

            path = os.path.join(config_dir, filename)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    content = json.load(f)

                group_id = filename[:-len("_robot.json")]
                self.robot_group_configs[group_id] = (
                    content if isinstance(content, list) else list(content.values())
                )
            except Exception as e:
                logger.error("Could not load %s: %s", filename, e)

        logger.info("Loaded all robot group config files")


robot_service = RobotService()
