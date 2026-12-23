# camera_cluster — Quản lý và phân chia camera

Service độc lập chạy trên máy master, mặc định port 8002. Chỉ quản lý danh sách camera, đăng ký AI, heartbeat, quyền xử lý, thu hồi và cân lại camera. Không nạp model AI, không nhận/chuyển /ai-data, không có POS hoặc lệnh robot. Chưa triển khai HA.

## Kiến trúc đã chốt

```mermaid
flowchart LR
    CAM["Camera RTSP"] --> AI["Bốn máy AI<br/>ai_service: đọc camera + detect"]
    subgraph MASTER["Máy master"]
        CC["camera_cluster :8002<br/>Quản lý, chia camera"]
        CFG["SQLite · runtime/camera_cluster.db"] --> CC
        LS["logic_service :8001<br/>Nhận điểm, xử lý nghiệp vụ, robot"]
    end
    AI <-->|"Đăng ký / heartbeat / assignment"| CC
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

Quyền nằm trong RAM. Catalog, trạng thái nhóm và lịch sử chỉnh sửa nằm trong SQLite. Sự kiện cấp quyền nằm trong bộ nhớ đệm có giới hạn. File runtime/cluster_boot.json chỉ giữ generation để không tái sử dụng khoảng epoch sau restart, không lưu detect/task. Giữ file này qua nâng cấp.

## Luồng phân chia

1. Đọc SQLite, bật mọi nhóm khi khởi động coordinator và đợi một lease trước khi giao camera. Camera có cờ riêng `enabled=false` vẫn tắt.
2. AI register bằng worker_id; đăng ký lại thu hồi quyền cũ của worker, giữ hạn lease cũ.
3. AI heartbeat khoảng 3 giây/lần, báo ready và các cặp camera_id/epoch đang giữ quyền. Chỉ gia hạn claim đúng chủ/epoch và còn lease; `ready` chỉ dùng chẩn đoán inference, không ảnh hưởng gia hạn hoặc quyền nhận camera.
4. Sau khi heartbeat ổn định 10 giây (`online_since`), AI đủ điều kiện nhận camera. Mỗi tick cấp camera đủ điều kiện cho máy ít camera nhất. Chỉ cân lại khi có worker mới hoặc quay lại. Lỗi detector, timeout inference hoặc thay đổi batch không làm worker mất tư cách nhận camera khi heartbeat vẫn đến.
5. Khi AI chết, camera hết lease (mặc định 15 giây) được chia cho các máy còn đủ điều kiện.
6. Khi AI trở lại, thu hồi một số camera dư trên các chủ khác, chờ hết hạn quyền cũ rồi cấp epoch mới cho máy còn thiếu. Thu hồi tối đa 10 camera dư mỗi tick.

Trong lúc các worker còn heartbeat và số camera không đổi, chuyển trạng thái `ready` không gây cân lại. AI phục hồi detector/capture tại chỗ và tiếp tục claim quyền. Mất kết nối coordinator vẫn phải dừng theo lease; không dùng ping ICMP để xác định service còn sống. Cần cập nhật cả `camera_cluster` và `ai_service` để có đầy đủ hành vi phục hồi này. Nếu runtime inference hỏng kéo dài nhưng worker vẫn heartbeat, camera tiếp tục ở worker đó và thiếu kết quả mới.

Bật hoặc tắt nhóm giữ nguyên owner và epoch của camera ngoài nhóm khi các máy AI vẫn ổn định. Ví dụ khi tắt MSWE, HaNam giữ nguyên 73 camera dù tải giữa các AI có thể chênh lệch.

## Nhóm camera và model

Catalog dạng mảng/schema 1 vẫn hoạt động với model mặc định của AI. Để dùng nhiều model, chuyển `config/cameras.json` sang `schema_version: 2`, thêm `inference_groups` là bảng nhóm → `{ "model_id": "..." }`, và thêm `inference_group_id` cho từng camera. Xem [cấu hình mẫu](config/cameras.multi-model.example.json). Không khai báo `model_id` trực tiếp trên camera; coordinator suy ra từ nhóm để tránh lệch cấu hình.

Tối đa 5 model khác nhau; nhiều nhóm có thể dùng cùng model. `group_id` nghiệp vụ không thay đổi. Assignment mang `inference_group_id` và `model_id`, vẫn quản lý quyền theo đúng bốn trường. Cluster chia đều tổng số camera, không tính tải model và không dùng trạng thái nạp model để chuyển camera. Khi chuyển máy, nhóm/model/ROI giữ nguyên.

Mọi máy AI cần file cấu hình model và weights cho các model của hệ thống. Model chỉ nạp khi có camera được giao, giải phóng sau khoảng chờ khi không còn camera dùng. Xem [cấu hình phía AI](../ai_service/README.md#nhiều-model-cho-các-nhóm-camera). Config nhóm/model được nạp khi khởi động; cập nhật trong đợt restart có kiểm soát, bảo toàn generation, không chỉnh nóng hoặc chạy hai coordinator cùng lúc.

## Chuyển từ JSON sang SQLite

Cập nhật đồng bộ một Master và tất cả các AI trong đợt bảo trì. Dừng phiên bản cũ, giữ nguyên `runtime/cluster_boot.json`, file cấu hình và bản mã nguồn cũ. Không mở đồng thời hai coordinator. Đường dẫn các lệnh bên dưới tính từ thư mục `camera_cluster`. Dùng Python trong venv đã cài requirements.

- `CLUSTER_CAMERA_CONFIG_PATH` chọn nguồn import. Với cấu hình nhiều model ở đây, đặt `config/cameras.multi-model.example.json` nếu đúng catalog cần dùng.
- `CLUSTER_DATABASE_PATH` mặc định là `runtime/camera_cluster.db`. Dùng ổ cục bộ có quyền ghi, gồm cả file WAL/SHM. SQLite có sẵn trong Python.
- Trên Master chưa có DB, chạy lần lượt các lệnh sau. Chọn **một** nguồn cấu hình đã kiểm tra. Với dữ liệu hiện tại cần đối chiếu 73 HaNam và 38 MSWE, tổng 270 ROI.

```powershell
python catalog_cli.py check
python catalog_cli.py import
```

Import kiểm tra dữ liệu, ghi transaction và đối chiếu kết quả đọc lại. Lệnh từ chối ghi đè DB. Khi đã có DB, bỏ qua import. Sửa JSON sau đó không thay đổi cấu hình đang chạy. Để thay toàn bộ catalog, tạo DB mới bằng `python catalog_cli.py --db runtime/new.db import config/new.json`, đổi đường dẫn DB trong đợt bảo trì và bảo toàn generation.

### Giao diện trên Master

**Mỗi lần khởi động lại camera_cluster đều tự bật toàn bộ nhóm.** Khởi động lại riêng AI không thay đổi trạng thái nhóm. Chỉ mở cổng trong LAN tin cậy. Mọi máy truy cập được cổng đều có thể chỉnh cấu hình, không có đăng nhập. Dùng cổng 4445 theo START_MASTER.bat hoặc cổng được đặt khi chạy uvicorn.

- `/groups` hiển thị trạng thái theo heartbeat sau mỗi 3 giây, xác nhận trước khi đổi trạng thái. Tắt nhóm sẽ thu hồi quyền ngay tại Master. AI ngừng gửi khi nhận phân công mới hoặc hết quyền nếu mất liên lạc. Một request đã phát có thể vẫn đến logic_service. Giao diện theo dõi các phiên còn đang đóng hoặc đang gửi HTTP. Thiếu xác nhận sau hạn lease được đánh dấu cần kiểm tra. Khi bật lại vẫn phải chờ hết lease cũ (tối đa gần 60 giây theo .env hiện tại) rồi chờ có hình.
- `/roi` cho phép sửa tọa độ 640×480, mã điểm và URL RTSP. Không gửi URL cũ về trình duyệt. Nhập URL mới đầy đủ nếu cần thay đổi, để trống nếu giữ nguyên. Chỉ camera chỉnh sửa được mở lại với epoch mới. URL được kiểm tra cú pháp khi lưu, kết nối thật được kiểm tra khi mở camera. Nhóm tắt vẫn sửa được nhưng không mở luồng để lấy ảnh.
- Mã điểm phải duy nhất sau khi bỏ tiền tố start_ hoặc end_. AI bỏ qua 10001546. Sửa mã trong ROI không cập nhật map nghiệp vụ.
- DB lỗi khi đang chạy sẽ không dừng heartbeat. Kiểm tra quyền ghi và dung lượng ổ đĩa nếu lệnh chỉnh sửa trả 503. Khởi động thiếu DB sẽ dừng với lỗi thay vì tạo catalog rỗng.

### Sao lưu, phục hồi và quay lại bản cũ

Chỉ sao lưu thủ công bằng nút **Sao lưu SQLite** hoặc CLI. File nằm trong `backups` cạnh DB, chứa thông tin kết nối camera. Bảo vệ DB, JSON và bản sao lưu, không đưa lên Git hoặc thư mục web. Tên file ví dụ cần thay bằng tên thực.

```powershell
python catalog_cli.py backup
python catalog_cli.py export runtime/export.json
python catalog_cli.py --db runtime/restored.db restore runtime/backups/camera-example.db
```

Khi phục hồi, dừng coordinator trước khi chuyển `CLUSTER_DATABASE_PATH` sang DB vừa kiểm tra. Backup SQLite giữ lịch sử, export JSON chỉ giữ catalog và cờ riêng từng camera. Để quay lại phiên bản cũ, dừng các service camera, xuất catalog mới nhất, trỏ cấu hình JSON tới file đó, khôi phục đồng bộ mã nguồn Master và các AI, giữ nguyên generation mới nhất. Kiểm tra trạng thái khu trước khi chạy lại.

### Kiểm thử

Tại thư mục service, chạy `python -m unittest discover -s tests` để kiểm tra cả SQLite, sửa ROI/RTSP và 100 chu kỳ bật tắt theo nhóm. Các bài này dùng DB tạm và worker giả. Sau khi triển khai thử, đối chiếu owner, epoch, FPS, CPU, GPU, RAM, thời gian gián đoạn và lỗi RTSP trong 24 giờ. Thử mất một AI rồi cho máy trở lại khi một nhóm tắt.

## API

| API | Vai trò |
|---|---|
| POST /cluster/register | Đăng ký/reset worker |
| POST /cluster/heartbeat | Báo readiness/claim quyền, nhận assignment và gia hạn |
| GET /cluster/state | Xem bốn trường quyền và worker |
| GET /health | Health của controller |
| GET /groups | Trang quản lý nhóm và sao lưu |
| GET /cluster/groups hoặc /cluster/groups/{id} | Trạng thái, version, số camera và thời gian chờ lease |
| PUT /cluster/groups/{id} | Gửi `{"enabled":false,"expected_version":1}`. Dùng phiên bản mới nhất. 202 khi đang áp dụng, 409 khi xung đột |
| GET /cluster/config/history | Lịch sử thay đổi, mặc định 50 bản ghi |
| POST /cluster/config/backup | Tạo file backup trên Master, trả tên file |
| GET /roi | Trang chỉnh ROI và RTSP |
| GET /api/roi/cameras | Camera đang bật, ROI và mã phiên bản nội dung `revision` |
| GET /api/roi/cameras/{id}/snapshot | Ảnh JPEG 640×480 |
| PUT /api/roi/cameras/{id} | Gửi `revision` và ít nhất một trong `roi`, `rtsp`, trả 409 khi xung đột |
| GET /api/roi/cameras/{id}/status | Trả `revision` và trạng thái `unassigned`, `waiting` `confirmed` hoặc `disabled` |

Control API không yêu cầu token hoặc header `Authorization`. `/ai-data`, `/task-status`, `/request-ai` không tồn tại trên service này. Mỗi WORKER_ID duy nhất toàn hệ thống, một instance/worker. Worker mới đăng ký trực tiếp bằng WORKER_ID, không cần khai báo danh sách token trên coordinator.

## Chạy trên master

```powershell
Set-Location D:/Honda-Camera-AI/camera_cluster
python -m venv .venv
./.venv/Scripts/python.exe -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
# Import catalog đúng một lần trước khi chạy như hướng dẫn ở trên.
./.venv/Scripts/python.exe -m uvicorn main:app --host 0.0.0.0 --port 8002 --workers 1
```

Chỉ copy khi các file cấu hình chưa có, không ghi đè bản vận hành. Đối chiếu camera/ROI thực. Không --reload hoặc chạy nhiều instance. Service không cần GPU hoặc DB server riêng.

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
