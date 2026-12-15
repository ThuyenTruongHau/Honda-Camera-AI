from typing import Dict, Any, List
import time
import asyncio
from shared.logger import get_logger
from fastapi import APIRouter, Request, HTTPException
from services.POS_manager import pos_manager
from services.Task_manager import task_service
from services.Robot_manager import robot_service

logger = get_logger("logic_service")
router = APIRouter()

@router.post("/ai-data")
async def receive_data(payload: Dict):
    try:
        hang_by_area = {}
        for point, info in payload.items():
            if isinstance(info, dict) and info.get("label") == "hang":
                area = str(info.get("group_id") or "(thiếu group_id)")
                hang_by_area.setdefault(area, []).append(point)
        for area, points in hang_by_area.items():
            logger.info("AI DATA area=%s | Đang có hàng tại: %s", area, ", ".join(points))
        await pos_manager.update_state(payload)
        return {"status": "success", "message": "Data updated", "active_hang": sum(len(points) for points in hang_by_area.values())}
    except Exception as e:
        logger.error(f"Error updating state: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/request-ai")
async def active_proc(request: Request):
    try:
        payload = await request.json()
        response = await pos_manager.active_request(payload)
        return response
    except Exception as e:
        logger.error(f"Error updating state: {e}")
        return {"status": "error", "data": str(e)}

@router.post("/task-status")
async def receive_task_status(request: Request):
    payload = await request.json()
    order_id = payload.get("orderId")
    logger.info("RCS CALLBACK orderId=%s status=%s subtask=%s subtask_status=%s",
                order_id, payload.get("status"), payload.get("subTaskSeq"),
                payload.get("subTaskStatus"))
    asyncio.create_task(task_service.unlock_task(payload))

    return {"status": "success", "data": None}

@router.post("/robot-zone")
async def receive_robot_zone(request: Request):
    payloads = await request.json()
    if not isinstance(payloads, list):
        payloads = [payloads]

    for payload in payloads:
        try:
            await robot_service.receive_data(payload)
        except Exception as e:
            logger.error(f"Error updating state: {e}")
    return {"status": "success", "data": payloads}


@router.post("/robot-zone/{group_id}")
async def receive_robot_snapshot(group_id: str, payload: dict | list[dict]):
    reports = payload if isinstance(payload, list) else [payload]
    valid_reports = [
        report for report in reports
        if isinstance(report.get("deviceCode"), str) and report["deviceCode"].strip()
    ]
    # Tạm tắt update_snapshot từ push để tránh ghi đè dữ liệu pull
    # if valid_reports or not reports:
    #     robot_service.update_snapshot(group_id, valid_reports)
    get_logger("xt_inzone").info("RCS SNAPSHOT nhận tín hiệu group=%s robots=%s ignored=%s",
                                 group_id, len(valid_reports), len(reports) - len(valid_reports))
    return {"status": "success", "count": len(valid_reports)}
