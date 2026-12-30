# camera_cluster — Quản lý và phân chia camera

Service độc lập chạy trên máy Master, cổng mặc định 8002. Service quản lý danh sách, phân bổ camera và chuyển ảnh nhận diện theo yêu cầu xem trong LAN. Worker AI tiếp tục xử lý model và gửi dữ liệu nghiệp vụ trực tiếp cho logic_service. Chưa triển khai HA.

Xem [hướng dẫn bật/tắt nhóm và xem nhận diện](../docs/camera-cluster-operations.md#bật-tắt-rtsp-theo-nhóm) cho hệ thống dùng cổng 4445.

## Kiến trúc đã chốt

```mermaid
flowchart LR
    CAM["Camera RTSP"] --> AI["Bốn máy AI<br/>ai_service: đọc camera + detect"]
    subgraph MASTER["Máy master"]
        CC["camera_cluster :8002<br/>Quản lý, chia camera"]
        CFG["config/cameras.json"] --> CC
        GROUPS["config/camera_groups.json"] --> CC
        LS["logic_service :8001<br/>Nhận điểm, xử lý nghiệp vụ, robot"]
    end
    AI <-->|"Đăng ký / heartbeat / assignment"| CC
    AI -->|"JPEG theo yêu cầu"| CC
    CC -->|"MJPEG"| VIEW["/roi#detect"]
    AI -->|"POST /ai-data: map điểm label/group_id"| LS
    LS --> R["Robot controller"]
```

camera_cluster và logic_service là hai process, có môi trường/config riêng, có thể đặt trên cùng máy master. Không có luồng dữ liệu detect giữa hai service này. AI kết nối được mọi camera có thể được giao.

## Bốn trường quyền camera

| Trường | Ý nghĩa |
|---|---|
| camera_id | Danh tính camera |
| owner_worker_id | Máy AI giữ quyền; null nếu chưa có chủ |
| assignment_epoch | Lượt cấp quyền, tăng mỗi lần cấp |
| lease_expires_at | Hạn quyền; khi owner=null vẫn giữ hạn cũ để chờ trước khi cấp lại |

Quyền nằm trong RAM. Catalog được nạp khi khởi động và cho phép cập nhật riêng ROI qua trang quản trị. History là ring buffer có giới hạn. File runtime/cluster_boot.json chỉ giữ generation để không tái sử dụng khoảng epoch sau restart, không lưu detect/task. Giữ file này qua nâng cấp.

## Luồng phân chia

1. Nạp JSON khi khởi động; đợi một lease trước khi bắt đầu giao camera.
2. AI register bằng worker_id; đăng ký lại thu hồi quyền cũ của worker, giữ hạn lease cũ.
3. AI heartbeat khoảng 3 giây/lần, báo ready và các cặp camera_id/epoch đang giữ quyền. Chỉ gia hạn claim đúng chủ/epoch và còn lease; `ready` chỉ dùng chẩn đoán inference, không ảnh hưởng gia hạn hoặc quyền nhận camera.
4. Sau khi heartbeat ổn định 10 giây (`online_since`), AI đủ điều kiện nhận camera. Tick mỗi giây tính target theo số camera, không theo phần cứng/zone. Lỗi detector, timeout inference hoặc thay đổi batch không làm worker mất tư cách nhận camera khi heartbeat vẫn đến.
5. Khi AI chết, camera hết lease (mặc định 15 giây) được chia cho các máy còn đủ điều kiện.
6. Khi AI trở lại, thu hồi một số camera dư trên các chủ khác, chờ hết hạn quyền cũ rồi cấp epoch mới cho máy còn thiếu. Thu hồi tối đa 10 camera dư mỗi tick.

Trong lúc các worker còn heartbeat và số camera không đổi, chuyển trạng thái `ready` không gây cân lại. AI phục hồi detector/capture tại chỗ và tiếp tục claim quyền. Mất kết nối coordinator vẫn phải dừng theo lease; không dùng ping ICMP để xác định service còn sống. Cần cập nhật cả `camera_cluster` và `ai_service` để có đầy đủ hành vi phục hồi này. Nếu runtime inference hỏng kéo dài nhưng worker vẫn heartbeat, camera tiếp tục ở worker đó và thiếu kết quả mới.

300 camera: 75/75/75/75 → 100/100/100 → 75/75/75/75. Catalog mẫu hiện có 74 camera/206 ROI: 19/19/18/18 → 25/25/24 → 19/19/18/18. Không bảo đảm camera trở lại đúng máy đã giữ trước khi lỗi.

## Nhóm camera và model

Catalog dạng mảng/schema 1 vẫn hoạt động với model mặc định của AI. Để dùng nhiều model, chuyển `config/cameras.json` sang `schema_version: 2`, thêm `inference_groups` là bảng nhóm → `{ "model_id": "..." }`, và thêm `inference_group_id` cho từng camera. Xem [cấu hình mẫu](config/cameras.multi-model.example.json). Không khai báo `model_id` trực tiếp trên camera; coordinator suy ra từ nhóm để tránh lệch cấu hình.

Tối đa 5 model khác nhau; nhiều nhóm có thể dùng cùng model. `group_id` nghiệp vụ không thay đổi. Assignment mang `inference_group_id` và `model_id`, vẫn quản lý quyền theo đúng bốn trường. Cluster chia đều tổng số camera, không tính tải model và không dùng trạng thái nạp model để chuyển camera. Khi chuyển máy, nhóm/model/ROI giữ nguyên.

Mọi máy AI cần file cấu hình model và weights cho các model của hệ thống. Model chỉ nạp khi có camera được giao, giải phóng sau khoảng chờ khi không còn camera dùng. Xem [cấu hình phía AI](../ai_service/README.md#nhiều-model-cho-các-nhóm-camera). Config nhóm/model được nạp khi khởi động; cập nhật trong đợt restart có kiểm soát, bảo toàn generation, không chỉnh nóng hoặc chạy hai coordinator cùng lúc.

## Chỉnh ROI qua trình duyệt

Trên master, cài các gói trong `requirements.txt` vào môi trường đang chạy coordinator. Đặt `CLUSTER_CAMERA_CONFIG_PATH=config/cameras.multi-model.example.json` trong `.env` để chỉnh đúng catalog nhiều model. Khởi động lại coordinator một lần khi triển khai mã mới. Chỉ chạy một instance. Máy master phải truy cập được RTSP và có quyền ghi vào thư mục cấu hình và `runtime/roi_backups/`.

Mở `http://<IP-MASTER>:4445/roi` nếu chạy theo cổng của `START_MASTER.bat`, hoặc `http://<IP-MASTER>:8002/roi` nếu chạy với cổng mặc định. Trang và API cho phép xem ảnh và sửa cấu hình không cần mật khẩu. Chỉ mở cổng cho mạng LAN tin cậy. Bản sao lưu chứa thông tin kết nối camera và cần được bảo vệ như tệp gốc.

1. Chọn camera đang bật để lấy một ảnh 640×480. **Lấy ảnh mới** giữ lại các thay đổi đang chỉnh.
2. Chọn ROI trong danh sách hoặc trên ảnh. Kéo khung để di chuyển, kéo một góc để đổi kích thước hoặc chọn **Vẽ lại ROI** rồi kéo từ góc này tới góc đối diện. Nhấn Esc để hủy vẽ.
3. Dùng **Thêm ROI** để vẽ thêm và nhập mã điểm. Mỗi camera cần ít nhất một khung. Mã điểm phải khớp cấu hình logic và duy nhất sau khi bỏ tiền tố `start_` hoặc `end_`. AI bỏ qua mã đặc biệt `10001546`. Đổi mã trong trình chỉnh sửa không sửa cấu hình nghiệp vụ.
4. Bấm **Lưu và áp dụng**. Server kiểm tra dữ liệu, sao lưu, thay file rồi cập nhật ROI trong RAM. Nếu người khác vừa lưu cùng camera, tải lại trang và đối chiếu trước khi sửa tiếp. Tránh sửa file thủ công trong lúc vận hành.

Camera đang được giao giữ nguyên máy AI và hạn quyền, nhận `assignment_epoch` mới. AI dừng phiên cũ rồi mở lại riêng camera này, thường mất 1–2 nhịp heartbeat cộng thời gian mở RTSP. Trạng thái xác nhận cho biết máy AI đã gửi heartbeat với phiên mới. Kiểm tra log AI nếu cần xác minh luồng đã đọc được ảnh. Camera chưa có chủ nhận ROI mới khi được giao. Không cần khởi động lại sau mỗi lần lưu.

## Thêm từng camera rồi áp dụng cả danh sách

1. Mở `/roi`, chọn **Thêm camera**, nhập RTSP và bấm **Kiểm tra kết nối**. Master cần lấy được một ảnh trước khi lưu URL mới. ID gợi ý lấy từ IPv4, cổng và phần cuối đường dẫn. Có thể sửa ID bằng chữ không dấu, số, dấu chấm, gạch ngang hoặc gạch dưới.
2. Nhập tên, nhóm inference, Group ID, phiên bản và trạng thái kích hoạt. Chọn **Thêm ROI**, vẽ trên ảnh rồi nhập mã điểm. Kiểm tra mã với cấu hình nghiệp vụ.
3. Chọn **Lưu và thêm tiếp** để nhập camera kế tiếp với cùng thông tin nhóm, phiên bản và trạng thái kích hoạt. Chọn **Lưu nháp** để ở lại camera vừa lưu. Cả hai thao tác chỉ ghi danh sách chờ trên Master. Có thể đóng trang và mở lại sau.
4. Chọn camera trong **Chờ áp dụng** để sửa hoặc xóa nháp. Để trống RTSP khi sửa để giữ URL cũ. Nếu nhập URL mới, hãy kiểm tra lại kết nối. Camera đang chạy vẫn có nút **Lưu và áp dụng** riêng cho ROI.
5. Chọn **Áp dụng (N)**, kiểm tra danh sách dùng chung rồi chọn **Xác nhận áp dụng**. Phải lưu hoặc hủy thay đổi đang nhập trước khi áp dụng. Master kiểm tra lại ID, luồng RTSP, nhóm, giới hạn và mã điểm của cả danh sách. Nếu có lỗi, sửa nháp và thử lại. Nếu người khác vừa thay đổi nháp, tải lại trang để xem phiên bản mới.

Master sao lưu tệp cũ và thay tệp chính một lần cho cả đợt. Camera tắt chỉ có trong JSON. Camera bật vào hàng đợi, sau đó nhận phân bổ qua heartbeat như bình thường. Không cần khởi động lại Master hoặc Worker sau khi áp dụng. Nếu chưa có Worker đủ điều kiện, hàng đợi sẽ chờ. Trạng thái `queued` cho biết camera chưa đến lượt. Máy AI xác nhận phân bổ chưa đảm bảo đọc được luồng RTSP.

Mặc định Master đưa tối đa 3 camera mới vào bộ phân bổ mỗi 10 giây. Điều chỉnh `CLUSTER_CAMERA_ACTIVATION_BATCH` và `CLUSTER_CAMERA_ACTIVATION_INTERVAL` trong `.env` nếu cần. Cơ chế failover và cân bằng tải hiện có vẫn xử lý thay đổi Worker. Hàng đợi không tính vào mục tiêu cân bằng tải trước khi đến lượt.

Danh sách chờ và tiến độ kích hoạt nằm trong `camera_drafts/<mã tệp cấu hình>/` bên cạnh tệp `CLUSTER_BOOT_STATE_PATH` (mặc định dưới `runtime/`). Giữ lại thư mục này khi khởi động lại. Tệp nháp, bản sao lưu và cấu hình chứa thông tin đăng nhập RTSP, cần giới hạn quyền đọc và tránh đưa vào Git. API vẫn dành cho LAN tin cậy. URL nhập mới phải dùng IPv4 thuộc `CLUSTER_RTSP_NETWORKS` và cổng thuộc `CLUSTER_RTSP_PORTS`. Xem `.env.example` để giới hạn theo mạng camera thực tế.

## API

| API | Vai trò |
|---|---|
| POST /cluster/register | Đăng ký/reset worker |
| POST /cluster/heartbeat | Báo readiness/claim quyền, nhận assignment và gia hạn |
| GET /cluster/state | Xem bốn trường quyền và worker |
| GET /health | Health của controller |
| GET /roi | Trang chỉnh ROI |
| GET /api/roi/cameras | Camera đang bật, ROI và mã phiên bản nội dung `revision` |
| GET /api/roi/cameras/{id}/snapshot | Ảnh JPEG 640×480 |
| PUT /api/roi/cameras/{id} | Gửi `revision` và mảng `roi` của camera, trả 409 khi xung đột |
| GET /api/roi/cameras/{id}/status | Trả `revision` và trạng thái `queued`, `unassigned`, `waiting` hoặc `confirmed` |
| GET /api/roi/drafts | Danh sách chờ không có URL, nhóm inference, số camera trong tệp và `revision` |
| POST /api/roi/drafts/preview | Gửi `revision` và `camera_path` hoặc URL rỗng kèm `original_id`. Trả JPEG và `X-Preview-Key` nếu nhập URL mới |
| PUT /api/roi/drafts | Gửi `revision`, `camera` đủ 8 trường, `preview_key` khi nhập URL mới và `original_id` khi sửa |
| POST /api/roi/drafts/remove | Xóa nháp theo `camera_id` và `revision` |
| POST /api/roi/drafts/apply | Áp dụng toàn bộ danh sách theo `revision` |

Control API không yêu cầu token hoặc header `Authorization`. `/ai-data`, `/task-status`, `/request-ai` không tồn tại trên service này. Mỗi WORKER_ID duy nhất toàn hệ thống, một instance/worker. Worker mới đăng ký trực tiếp bằng WORKER_ID, không cần khai báo danh sách token trên coordinator.

## Chạy trên master

```powershell
Set-Location D:/Honda-Camera-AI/camera_cluster
python -m venv .venv
./.venv/Scripts/python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
./.venv/Scripts/python.exe -m uvicorn main:app --host 0.0.0.0 --port 8002 --workers 1
```

Chỉ copy khi các file cấu hình chưa có, không ghi đè bản vận hành. Đối chiếu camera/ROI thực. Không --reload hoặc chạy nhiều instance. Service không cần GPU/MongoDB/SQLite.

Trên từng AI, cấu hình hai đường độc lập:

```dotenv
CLUSTER_URL=http://192.168.1.10:8002
AI_DATA_URL=http://192.168.1.10:8001/ai-data
WORKER_ID=AI-01
```

MASTER_URL cũ còn được đọc làm alias nếu chưa có CLUSTER_URL, nhưng khi chuyển phải đặt CLUSTER_URL rõ ràng. AI_DATA_URL là endpoint đầy đủ của logic_service; không đặt về camera_cluster. Để rỗng AI_DATA_URL chỉ khi thử điều phối/capture/detect mà chưa gửi dữ liệu.

## Di chuyển từ phiên bản điều phối trong logic_service

- Dừng các AI và controller cũ, chờ quyền cũ hết trước khi bật bản mới. Không chạy song song hai controller với hai bộ camera/generation khác nhau.
- Chuyển catalog thật từ logic_service/config/cameras.json sang camera_cluster/config/cameras.json. Trong source hiện chỉ có catalog mẫu được di chuyển; không tự tạo/ghi đè config vận hành.
- Giữ nguyên file generation cũ: chuyển logic_service/runtime/cluster_boot.json sang camera_cluster/runtime/cluster_boot.json trước lần chạy mới. Không reset hoặc tạo generation 1 thay cho bản cũ đã hoạt động. Nếu dùng đường dẫn khác thì cấu hình CLUSTER_BOOT_STATE_PATH trỏ đúng file được bảo toàn.
- Đặt cấu hình điều phối trong camera_cluster/.env. logic_service không giữ catalog/lease hoặc tạo runtime điều phối; nó nhận map điểm như luồng có sẵn.
- Không đổi file logic nghiệp vụ, POS, Task Manager hoặc payload lệnh robot. Các cờ CLUSTER_* cũ không còn dùng để điều khiển nghiệp vụ; cấu hình địa chỉ robot và việc vận hành robot vẫn thuộc logic_service hiện có.

## Ranh giới dữ liệu

AI gửi thẳng tới logic_service body chỉ gồm ID điểm → label/group_id, đúng contract cũ; không gửi _cluster/config_version/schema_version/timestamp/point_ids trong body này. Metadata worker/camera/epoch dùng trên heartbeat và kiểm tra quyền cục bộ AI. Hàm tạo payload có _cluster còn dùng để biểu diễn dữ liệu nội bộ, không phải body HTTP tới logic_service.

Do không xử lý detect ở coordinator và không thêm kiểm tra quyền vào nghiệp vụ, logic_service không đối chiếu owner/epoch/lease của từng request; AI phải tự ngừng gửi khi hết quyền. Không bổ sung chống lệnh robot trùng hoặc bảo đảm thứ tự request tới nghiệp vụ trong đợt tách này.

Xem [phân tích từng hàm](docs/code-walkthrough.md), [contract dữ liệu](../docs/contract-ai-to-logic.md) và [nhật ký thay đổi](../docs/logic-service-change-log.md).
