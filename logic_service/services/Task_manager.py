from shared.logger import get_logger
import asyncio
from typing import Dict, Any
import asyncio
import contextlib
from datetime import datetime
from services.POS_manager import pos_manager

logger = get_logger("logic_service")

class TaskService:
    def __init__(self) -> None:
        self.tracking_task = {}
        self.xt_robot_orders = {}
        self._log_spam = {}
        self._reverse_index = {}

    async def track_for_task(self, order_id, data):
        self.tracking_task[order_id] = data
    
    async def unlock_task(self, payload):
        task_data = {
            "order_id": payload.get("orderId"),
            "device_code": payload.get("deviceCode"),
            "model_process_code": payload.get("modelProcessCode"),
            "device_num": payload.get("deviceNum"),
            "qr_code": payload.get("qrCode"),
            "shelf_number": payload.get("shelfNumber"),
            "status": payload.get("status"),
            "updated_at": datetime.now().isoformat(),
        }

        order_id = task_data["order_id"]

        if order_id in self.tracking_task:
            first_str = order_id[0]
            tracked = self.tracking_task[order_id]
            group = tracked.get("position_group")

            if task_data["status"] in (21, 3) and first_str == "4":
                await pos_manager.un_block_point(tracked["position"], group)
                self.tracking_task.pop(order_id, None)

            # Đơn Single chuyển 2 điểm của Hà Nam (prefix S-): Mở khóa cùng lúc cả 2 điểm khi xong (3) hoặc hủy (4, 5)
            if task_data["status"] in (3, 7, 8) and first_str == "S":
                self.tracking_task.pop(order_id, None)
                positions = tracked.get("position")
                if positions:
                    await pos_manager.un_block_point(positions, group)

            # X-: Lệnh XT thường lấy xe trống.
            if first_str == "X":
                moving_with_load = (
                    str(payload.get("subTaskSeq")) == "2"
                    and str(payload.get("subTaskStatus")) == "2"
                )
                if moving_with_load or task_data["status"] in (3, 7, 8):
                    positions = self.tracking_task.pop(order_id).get("position")
                    if positions:
                        logger.info(f"[X-] Đơn {order_id} mở khóa nguồn sau 30s: {positions}")
                        await asyncio.sleep(30)
                        await pos_manager.un_block_point(positions, group)
                        get_logger("xt_inzone").info("XT UNLOCK order=%s status=%s group=%s source=%s",
                                                     order_id, task_data["status"], group, positions)

            # Z-: Mở ô nguồn như X-, giữ AMR đến khi lệnh kết thúc.
            if first_str == "Z":
                moving_with_load = (
                    str(payload.get("subTaskSeq")) == "2"
                    and str(payload.get("subTaskStatus")) == "2"
                )
                terminal = task_data["status"] in (3, 7, 8)
                if not moving_with_load and not terminal:
                    return

                source = tracked.pop("position", None)
                xt_logger = get_logger("xt_inzone")
                if terminal:
                    device_code = tracked["device_code"]
                    if self.xt_robot_orders.get(device_code) == order_id:
                        self.xt_robot_orders.pop(device_code)
                        xt_logger.info("XT RELEASE_AMR order=%s amr=%s", order_id, device_code)
                    self.tracking_task.pop(order_id, None)

                if source:
                    xt_logger.info("XT UNLOCK_SCHEDULED order=%s source=%s delay_seconds=30", order_id, source)
                    await asyncio.sleep(30)
                    await pos_manager.un_block_point(source, group)
                    xt_logger.info("XT UNLOCK order=%s status=%s group=%s source=%s",
                                   order_id, task_data["status"], group, source)

            # O-: Lệnh cấp phụ tùng từ một nguồn đến một đích được chọn trong nhiều đích.
            if first_str == "O":
                moving_with_load = (
                    str(payload.get("subTaskSeq")) == "2"
                    and str(payload.get("subTaskStatus")) == "2"
                )
                terminal = task_data["status"] in (3, 7, 8)
                if not terminal and not moving_with_load:
                    return

                positions = tracked["position"]
                if terminal:
                    self.tracking_task.pop(order_id, None)
                else:
                    # O- đang chạy: nhận diện đích bằng mã điểm, giữ đích đến cuối.
                    target = tracked["target_point"]
                    tracked["position"] = [target]
                    positions = [point for point in positions if point != target]

                if positions:
                    logger.info(f"[O-] Đơn {order_id} mở khóa điểm sau 30s: {positions}")
                    await asyncio.sleep(30)
                    await pos_manager.un_block_point(positions, group)

            if task_data["status"] in (23, 3) and first_str == "2":
                await pos_manager.un_block_point(tracked["position"], group)
                self.tracking_task.pop(order_id, None)

            if task_data["status"] in (20, 3) and first_str == "3":
                await pos_manager.clear_monitor({**tracked, "order_id": order_id})


task_service = TaskService()
