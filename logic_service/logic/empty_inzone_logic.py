import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager, suppress
from math import isfinite
from pathlib import Path

from services.POS_manager import pos_manager
from services.RCS_service import add_task
from services.Robot_manager import robot_service
from services.Task_manager import task_service
from shared.logger import get_logger


logger = get_logger("xt_inzone")
ZONE_DIR = Path(__file__).resolve().parents[1] / "config" / "zone_config"
SCAN_INTERVAL_SECONDS = 0.5


def is_in_zone(coordinates, zones):
    if not isinstance(coordinates, list) or len(coordinates) != 2:
        return False
    if not all(type(value) in (int, float) and isfinite(value) for value in coordinates):
        return False
    if coordinates == [-1000000, -1000000]:
        return False

    x, y = coordinates
    return any(
        min(zone["x1"], zone["x2"]) <= x <= max(zone["x1"], zone["x2"])
        and min(zone["y1"], zone["y2"]) <= y <= max(zone["y1"], zone["y2"])
        for zone in zones
    )


def select_xt(groups, waiting):
    matching_pt = []
    fallback_pt = []
    idle = []
    available = {}

    for group_id, scenario_id, scenario in groups:
        group_key = (group_id, scenario_id)
        available[group_key] = {
            source for source, (_, send_failed) in waiting[group_key].items() if not send_failed
        }
        if not available[group_key]:
            continue

        robots = robot_service.robots_by_group.get(group_id, {})
        now = time.monotonic()
        logger.info("XT SCAN scenario=%s queue_seconds=%s amr_area=%s", group_key, {
            source: round(now - first_seen, 1)
            for source, (first_seen, failed) in waiting[group_key].items() if not failed
        }, list(robots))
        for device_code, robot in robots.items():
            coordinates = robot.get("devicePostionRec")
            if not is_in_zone(coordinates, scenario["zone_checking"]):
                continue

            logger.info("XT IN_ZONE scenario=%s amr=%s xy=%s state=%s order=%s",
                        group_key, device_code, coordinates, robot.get("state"), robot.get("orderId"))
            if device_code in task_service.xt_robot_orders:
                logger.info('XT SKIP scenario=%s amr=%s reason="AMR đang được giữ cho lệnh XT" held_by=%s',
                            group_key, device_code, task_service.xt_robot_orders[device_code])
                continue
            if not robot.get("deviceName"):
                logger.info('XT SKIP scenario=%s amr=%s reason="Snapshot thiếu deviceName để chỉ định xe cho RCS"',
                            group_key, device_code)
                continue

            state = robot.get("state")
            if state not in ("InTask", "Idle"):
                logger.info('XT SKIP scenario=%s amr=%s reason="Trạng thái xe không phải InTask hoặc Idle" state=%s',
                            group_key, device_code, state)
                continue

            fallback_order = scenario["fallback_xt_order"]
            if state == "Idle":
                idle.append((group_key, device_code, robot, None, fallback_order))
                continue

            order_id = robot.get("orderId")
            if not isinstance(order_id, str) or not order_id.strip():
                logger.info('XT SKIP scenario=%s amr=%s reason="Xe InTask thiếu orderId hợp lệ" order=%s',
                            group_key, device_code, order_id)
                continue

            tracked = task_service.tracking_task.get(order_id)
            if tracked is None:
                logger.info('XT SKIP scenario=%s amr=%s reason="Không tìm thấy orderId trong tracking có thể lệnh gửi tay" order=%s',
                            group_key, device_code, order_id)
                continue
            if tracked.get("position_group") != group_id:
                logger.info('XT SKIP scenario=%s amr=%s reason="Area của lệnh đang chạy không khớp area đang xét(ô gửi bị lệch khu)" '
                            'order=%s tracked_group=%s',
                            group_key, device_code, order_id, tracked.get("position_group"))
                continue
            target = tracked.get("target_point")
            matching_sources = scenario["xt_by_pt_destination"].get(target)
            if not matching_sources:
                logger.info('XT SKIP scenario=%s amr=%s reason="Đích PT không có ô XT tương ứng trong kịch bản có thể do gửi lệnh bằng tay" target=%s',
                            group_key, device_code, target)
                continue
            matching_pt.append((group_key, device_code, robot, target, matching_sources))
            fallback_pt.append((group_key, device_code, robot, target, fallback_order))

    # Xét hết các xe đang cấp PT trước khi giao XT cho xe rảnh.
    selected_robots = set()
    for phase, candidates in (("PT", matching_pt), ("PT fallback", fallback_pt), ("Idle", idle)):
        for group_key, device_code, robot, target, sources in candidates:
            if device_code in selected_robots:
                continue
            logger.info("XT TRY scenario=%s phase=%s amr=%s pt=%s source_order=%s remaining=%s",
                        group_key, phase, device_code, target, sources, sorted(available[group_key]))
            for source in sources:
                if source in available[group_key]:
                    available[group_key].remove(source)
                    selected_robots.add(device_code)
                    yield (*group_key, robot, target, source, phase)
                    break


async def send_xt(group_id, scenario, route, robot=None):
    source, destination = route["from"], route["to"]
    prefix = "X" if robot is None else "Z"
    order_id = f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
    detail = {"taskPath": f"{source},{destination}"}
    tracked = {"position": source, "position_group": group_id}

    if robot is None:
        model_code = scenario["process_code_XT"]
        priority = 6
    else:
        model_code = scenario["process_code_inzone"]
        priority = 4
        device_code = robot["deviceCode"]
        detail["assignRobotIds"] = robot["deviceName"]
        tracked["device_code"] = device_code
        task_service.xt_robot_orders[device_code] = order_id

    payload = {
        "modelProcessCode": model_code,
        "fromSystem": "Thadosoft",
        "orderId": order_id,
        "priority": priority,
        "taskOrderDetail": [detail],
    }

    if not await add_task(payload, log=logger):
        if robot is not None:
            task_service.xt_robot_orders.pop(device_code, None)
        logger.info("XT RESULT order=%s source=%s send_failed=true released_amr=%s",
                    order_id, source, tracked.get("device_code"))
        return False

    await pos_manager.block_point(source, group_id)
    await task_service.track_for_task(order_id, tracked)
    logger.info("XT RESULT order=%s source=%s blocked=true held_amr=%s",
                order_id, source, tracked.get("device_code"))
    return True


async def scan_xt(groups):
    waiting = {}
    sources_by_group = {}
    scenarios = {}
    routes = {}
    for group_id, scenario_id, scenario in groups:
        group_key = (group_id, scenario_id)
        waiting[group_key] = {}
        scenarios[group_key] = scenario
        routes[group_key] = {route["from"]: route for route in scenario["xt_routes"]}
        sources = sources_by_group.setdefault(group_id, [])
        sources.extend(routes[group_key])

    scan_number = 0
    while True:
        scan_number += 1
        started_at = time.monotonic()
        sent_count = 0
        logger.info("XT SCAN_BEGIN scan=%s dispatch=%s", scan_number, pos_manager.dispatch_enabled)
        states_by_group = {}
        for group_id, sources in sources_by_group.items():
            if not robot_service.robots_by_group.get(group_id):
                logger.info("Khong thấy robot nào trong arrea group=%s", group_id)

            states = await pos_manager.get_state(sources, group_id)
            states_by_group[group_id] = dict(zip(sources, states))

        now = time.monotonic()
        for group_id, scenario_id, scenario in groups:
            pending = waiting[group_id, scenario_id]
            states = states_by_group[group_id]
            for route in scenario["xt_routes"]:
                source = route["from"]
                state = states[source]
                destination = route["to"]
                timeout = route["timeout"]
                if state != "hang":
                    if pending.pop(source, None) is not None:
                        logger.info("XT het trang thai hang nen bo khoi queue group=%s scenario=%s route=%s,%s state=%s",
                                    group_id, scenario_id, source, destination, state)
                    continue

                if source not in pending:
                    pending[source] = (now, False)
                    logger.info("XT xep vao hang doi group=%s scenario=%s route=%s,%s timeout=%ss",
                                group_id, scenario_id, source, destination, timeout)

                first_seen, send_failed = pending[source]
                if not send_failed and now - first_seen >= timeout and pos_manager.dispatch_enabled:
                    sent_count += 1
                    logger.info("XT timeout scan=%s seq=%s group=%s scenario=%s route=%s,%s waited=%.1fs timeout=%ss",
                                scan_number, sent_count, group_id, scenario_id, source, destination,
                                now - first_seen, timeout)
                    if await send_xt(group_id, scenario, route):
                        pending.pop(source)
                    else:
                        pending[source] = (first_seen, True)

        if pos_manager.dispatch_enabled:
            for group_id, scenario_id, robot, target, source, phase in select_xt(groups, waiting):
                if not pos_manager.dispatch_enabled:
                    break

                group_key = (group_id, scenario_id)
                pending = waiting[group_key]
                first_seen, _ = pending[source]
                route = routes[group_key][source]
                sent_count += 1
                logger.info("XT chon scan=%s seq=%s group=%s scenario=%s amr=%s dich_pt=%s o_xt=%s luot=%s waited=%.1fs",
                            scan_number, sent_count, group_id, scenario_id, robot["deviceCode"], target, source,
                            phase, time.monotonic() - first_seen)
                if await send_xt(group_id, scenarios[group_key], route, robot):
                    pending.pop(source)
                else:
                    pending[source] = (first_seen, True)

        logger.info("XT SCAN_END scan=%s elapsed_ms=%.0f send_count=%s sleep_seconds=%s",
                    scan_number, (time.monotonic() - started_at) * 1000, sent_count, SCAN_INTERVAL_SECONDS)
        await asyncio.sleep(SCAN_INTERVAL_SECONDS)


@asynccontextmanager
async def empty_inzone_worker():
    groups = []
    for path in sorted(ZONE_DIR.glob("*.json")):
        group_id = path.stem.removesuffix("_zone")
        scenarios = json.loads(path.read_text(encoding="utf-8-sig"))
        for scenario_id, scenario in scenarios.items():
            if scenario.get("xt_routes"):
                groups.append((group_id, scenario_id, scenario))

    task = asyncio.create_task(scan_xt(groups))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
