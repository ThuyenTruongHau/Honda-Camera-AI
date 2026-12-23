# ai_service — Đọc camera và xuất kết quả detect

Catalog camera/ROI nằm trong SQLite trên Master. AI chỉ nhận cấu hình và quyền qua HTTP. Xem [cách import, sửa RTSP và quản lý nhóm](../camera_cluster/README.md).

## Cách ly nhóm khi đọc RTSP

Nâng cấp Master và cả 4 AI trong cùng đợt bảo trì vì schema heartbeat đã thay đổi. Mỗi máy AI cần ít nhất một process capture cho mỗi nhóm có camera trong catalog. Danh sách `capture_groups` bao gồm cả nhóm đang tắt, nên bật/tắt không đổi phân vùng process. Theo mặc định `NUM_PROCESS=4` và hai nhóm sẽ được chia 2/2. Có thể đặt `CAPTURE_GROUP_PROCESSES={"HaNam":2,"MSWE":2}` trong `.env` để chỉ định số tiến trình. Tên nhóm phải khớp toàn bộ và tổng phải bằng NUM_PROCESS.

Mỗi tiến trình có hàng đợi lệnh và sự kiện riêng. Watchdog chỉ khởi động lại tiến trình bị lỗi. Detector và GPU vẫn dùng chung. Heartbeat gửi `captures` gồm camera_id, assignment_epoch, tình trạng kết nối, nhận diện, lỗi và các phiên đang dừng. Khi đã đóng RTSP và gửi xong HTTP, phiên biến mất khỏi danh sách. Việc xác nhận này không rút ngắn lease. Body của /ai-data được giữ nguyên.

Chạy trên từng máy AI Windows/NVIDIA. Không cần cài camera_cluster hoặc logic_service trên máy AI. Mỗi máy một WORKER_ID/instance duy nhất; kết nối coordinator không dùng token.

## Hai kết nối tách biệt

| Cấu hình | Đích | Dữ liệu |
|---|---|---|
| CLUSTER_URL | camera_cluster trên master, ví dụ http://192.168.1.10:8002 | Register/heartbeat, nhận cấu hình và quyền camera |
| AI_DATA_URL | logic_service trên master, ví dụ http://192.168.1.10:8001/ai-data | POST map điểm label/group_id theo format nghiệp vụ cũ |

Không gửi /ai-data tới camera_cluster. Service này không có endpoint nhận hoặc chuyển detect. Nếu AI_DATA_URL rỗng thì chỉ chạy control/capture/inference, chưa gửi dữ liệu HTTP. MASTER_URL cũ là alias dự phòng của CLUSTER_URL, cần đổi .env khi di chuyển controller.

## Hoạt động

1. Giữ khóa worker cục bộ, bắt đầu không có camera, tạo process capture/detector.
2. Register và heartbeat khoảng 3 giây/lần tới coordinator. AI báo ready và claim camera_id/epoch còn quyền; nhận assignment RTSP/ROI và lease.
3. Reconcile mở camera mới, cập nhật deadline hoặc dừng camera bị bỏ/đổi epoch. Quyền cục bộ dùng monotonic và biên dừng sớm 1 giây.
4. Camera đọc RTSP trực tiếp; frame resize 640×480. Capture chia vào NUM_PROCESS theo số camera, mỗi camera một thread; một detector quản lý các model đang cần và chạy batch riêng cho từng model.
5. Detector tạo hang/trong cho điểm xác định được, bỏ ROI không chắc chắn và 10001546; chỉ giữ dữ liệu mới nhất.
6. Report khoảng 1 giây/lần dùng HTTP client dữ liệu riêng, gửi map điểm thẳng logic_service. Lỗi nhận dữ liệu không khiến AI tự đăng ký lại coordinator.

```json
{
  "10001244": {"label": "hang", "group_id": "AF"},
  "10000772": {"label": "trong", "group_id": "AF"}
}
```

Body tới logic không có _cluster, config_version, schema_version, frame_observed_at, inferred_at, point_ids hoặc trường thời gian thay thế. build_payload() vẫn biểu diễn dữ liệu nội bộ với worker/camera/epoch; build_logic_payload() bỏ _cluster cho bộ nhận cũ. Quyền worker/camera/epoch được trao đổi trên control API của coordinator.

captured_at chỉ dùng nội bộ để chọn/bỏ frame cũ và đối chiếu phản hồi; không gửi qua HTTP. Gửi nhãn không đổi khi có quan sát mới; không xử lý lại tất cả frame tồn đọng. Logic nhận điểm như trước, không kiểm tra epoch/lease của request đó; AI tự giới hạn nguồn gửi theo authority.

## Khi AI chết hoặc quay lại

Coordinator dùng heartbeat để xác định máy còn liên lạc, không dùng `ready` của inference để chia lại camera. Khi mất heartbeat và lease cũ hết, camera được cấp cho máy còn lại với epoch tăng. AI quay lại register từ danh sách rỗng, không tự nhận lại camera cũ. Sau khi heartbeat ổn định đủ recovery delay, coordinator cân lại: xóa owner camera dư, chờ lease cũ hết và cấp cho máy thiếu. AI cũ dừng theo response hoặc deadline.

Detector lỗi, inference quá timeout hoặc đổi batch không làm thu hồi camera. Watchdog restart detector tại máy, giữ RTSP và assignment. Capture process/thread lỗi được mở lại tại máy với cùng epoch nếu còn lease. Một RTSP riêng lỗi được retry tại chỗ. `ready=false` và `/health` HTTP 503 vẫn phản ánh lỗi runtime, nhưng không yêu cầu cluster chuyển camera. Nếu inference hỏng kéo dài mà heartbeat vẫn đến, camera vẫn ở máy đó và không có kết quả detect mới.

Heartbeat và gửi `/ai-data` dùng client riêng; gửi kết quả không giữ khóa control, nên HTTP dữ liệu chậm không chặn heartbeat. Khi mất kết nối coordinator và hết deadline cục bộ, AI vẫn dừng capture/inference/gửi kết quả để tránh trùng quyền.

300 camera: 75/75/75/75 → 100/100/100 → 75/75/75/75. Với 74 camera mẫu: 19/19/18/18 → 25/25/24 → 19/19/18/18.

## Cấu hình mẫu

```dotenv
CLUSTER_URL=http://192.168.1.10:8002
AI_DATA_URL=http://192.168.1.10:8001/ai-data
WORKER_ID=AI-01
APP_DEBUG=false
WEIGHT_PATH=weights/ModelHN_170926.engine
```

Đổi WORKER_ID cho từng máy. Các mặc định khác: TARGET_FPS=5, NUM_PROCESS=4, inference batch tối đa 4, report interval=1 giây, HTTP timeout=2 giây, max frame age cục bộ=3 giây. Service chỉ chạy luồng coordinator, không còn tùy chọn CLUSTER_ENABLED hay nhánh MongoDB.

Từ ai_service chạy `python -m uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1`. Không --reload và không tạo hai instance cùng worker ID. Khóa cục bộ chỉ bảo vệ cùng đường dẫn bản cài, không phát hiện trùng ID trên máy khác.

Xem [coordinator và triển khai](../camera_cluster/README.md), [contract](../docs/contract-ai-to-logic.md) và [cài offline](../docs/ai-service-offline-deployment.md).

## Nhiều model cho các nhóm camera

Hỗ trợ tối đa 5 model, mỗi model có một class `{0: "hang"}` hoặc `{0: "shelf"}`. `group_id` tiếp tục là nhóm nghiệp vụ gửi logic_service; `inference_group_id` là nhóm chọn model trên coordinator. Một nhóm gán cố định một model, nhiều nhóm có thể dùng cùng `model_id` và dùng chung một model đã nạp trong process detector.

Trên mỗi máy AI, chuẩn bị `config/models.json` theo [models.example.json](config/models.example.json). Cùng một `model_id` phải chỉ đúng bộ weights đã thống nhất trên mọi máy. File mẫu có hai model; không tự suy đoán class hoặc độ phù hợp của engine HNAE trước khi chạy thử. Đường dẫn weights tương đối tính từ `ai_service`.

```dotenv
MODELS_CONFIG_PATH=config/models.json
CLUSTER_INFERENCE_BATCH_SIZE=4
MODEL_IDLE_UNLOAD_SECONDS=60
MODEL_RETRY_SECONDS=10
CAMERA_SUMMARY_INTERVAL=60
```

Mỗi model có `weight_path` và tùy chọn `batch_size` trong JSON. Nếu bỏ `batch_size`, dùng `CLUSTER_INFERENCE_BATCH_SIZE`. Engine phải hỗ trợ kích thước input và các batch thực tế từ 1 đến giới hạn đã cấu hình; service không chờ batch đầy và không tự đổi model khi lỗi.

Detector khởi động mà chưa nạp weights. Khi nhận assignment, nó đọc model từ quyền camera còn hạn, nạp và chạy thử model đó ngay cả khi RTSP chưa có frame. Frame được gom theo model, ưu tiên camera lâu chưa được xử lý. Nạp model mới có thể làm các model khác chờ tạm thời trong cùng process; heartbeat tiếp tục ở controller riêng.

Không còn camera được giao nào dùng model thì giữ thêm `MODEL_IDLE_UNLOAD_SECONDS`, sau đó bỏ model và giải phóng bộ nhớ không còn dùng. Một model load/predict lỗi được đánh dấu failed, thử lại sau `MODEL_RETRY_SECONDS`; model khác tiếp tục khi backend vẫn hoạt động. Thiếu `model_id` hoặc file weights báo lỗi rõ ràng, không fallback. Camera của model lỗi không phát sinh nhãn `trong` giả và không bị chuyển máy chỉ vì lỗi model. Process treo/chết vẫn được watchdog restart tại máy, giữ assignment còn hạn.

Trong `/diagnostics/cameras`, `models` hiển thị `inactive/loading/ready/failed/unloaded`, số camera và giới hạn batch; mỗi camera có `inference_group_id`, `model_id`, `model_state` nếu detector đã cập nhật trạng thái. `runtime_ready` chỉ true khi các model đang cần đều sẵn sàng; trạng thái này không quyết định chia lại camera.

Để chuyển đổi: cập nhật cả hai service, chuẩn bị model catalog và weights trên mọi máy, rồi chuyển catalog master sang schema 2 theo [mẫu nhiều model](../camera_cluster/config/cameras.multi-model.example.json). Giữ RTSP/ROI thực, chỉ bổ sung nhóm; không ghi đè config vận hành bằng mẫu. Dừng/cập nhật/khởi động đồng bộ và bảo toàn boot generation. Catalog chỉ nạp lúc khởi động; đổi nhóm/model cần đợt restart có kiểm soát để cấp epoch mới.

Catalog camera dạng mảng hoặc schema 1 vẫn dùng `model_id=default`. Để `MODELS_CONFIG_PATH` rỗng thì `default` lấy `WEIGHT_PATH` như trước. Nếu bật model catalog trong khi còn camera cũ, phải khai báo thêm ID `default` trong catalog (vẫn tối đa 5 ID). Model mới không có trong catalog cục bộ sẽ hiện failed thay vì chạy nhầm weights.

## Cách chạy model AI

Tiến trình detector dùng các tham số inference sau:

```python
model = YOLO(weight_path, task="detect")
results = model.predict(
    frames, device=0, conf=0.4, iou=0.45,
    imgsz=[480, 640], classes=[0], verbose=False,
)
```

Đường dẫn model lấy từ model catalog hoặc `WEIGHT_PATH` cho cấu hình một model cũ; các tham số predict dùng chung tại `core/inference_config.py`. Frame đầu vào hiện được resize về **640×480**. `iou=0.45` là ngưỡng NMS của model, độc lập với ngưỡng giao nhau giữa box và ROI khi chuyển kết quả thành `hang`/`trong`.

Loader chỉ chấp nhận model có duy nhất class `{0: "hang"}` hoặc `{0: "shelf"}`. Khi box `hang` hoặc `shelf` đạt ngưỡng confidence và độ phủ ROI, AI gửi nhãn `hang` cho `logic_service`. Đường dẫn weights tương đối được tính từ thư mục `ai_service`.

Model TensorRT `.engine` cần PyTorch bản CUDA, GPU NVIDIA và TensorRT tương thích trong **cùng môi trường Python**. Service chọn GPU `0`, truyền device vào `predict()` và không gọi `model.to()` với engine. Thiếu CUDA/TensorRT sẽ báo `ModelRuntimeUnavailable`, không chuyển sang model khác. `.pt` đúng class vẫn có thể chạy CPU khi người vận hành chủ động cấu hình `WEIGHT_PATH`.

Loader chạy thử một frame **640×480** bằng đúng tham số predict, kiểm tra tên class, rồi mới ghi `MODEL_READY` và xử lý frame bằng model đó. Lỗi deserialize engine hoặc sai class khiến model chưa sẵn sàng; `/health` trả 503 khi model đang cần bị lỗi. Cluster vẫn giao/gia hạn camera theo heartbeat. Log `MODEL_LOADING` có đường dẫn tuyệt đối và SHA-256 để đối chiếu model thực tế; `MODEL_REQUIRED` ghi ID model tương ứng.

Kiểm tra model và môi trường mà không mở camera hoặc gửi dữ liệu:

```powershell
# Chạy từ ai_service bằng đúng Python dùng để khởi động service.
python -c "from core.config import Settings; from shared.model_runtime import load_detection_model; load_detection_model(Settings().weight_path)"
```

Kiểm thử bằng backend giả lập: `python -m unittest discover -s tests -p test_model_runtime.py -v` và `python -m unittest discover -s tests -p test_yolo_inference.py -v`. Các test này không chạy engine thật hoặc kết nối camera.

### Môi trường GPU riêng trên máy hiện tại

Máy có hai RTX 3060 và TensorRT 10.15.1.29 trong Python hệ thống. `.venv` hiện dùng PyTorch CPU. Tạo `.venv-gpu` từ gốc repo để giữ môi trường CPU hiện tại; `--system-site-packages` cho phép dùng TensorRT đã cài trong Python hệ thống:

```powershell
python -m venv --system-site-packages .venv-gpu
./.venv-gpu/Scripts/python.exe -m pip install --upgrade pip==25.3
./.venv-gpu/Scripts/python.exe -m pip install --timeout 120 --resume-retries 10 -r ai_service/requirements-gpu.txt
Set-Location ai_service
../.venv-gpu/Scripts/python.exe -c "from core.config import Settings; from shared.model_runtime import load_detection_model; load_detection_model(Settings().weight_path)"
../.venv-gpu/Scripts/python.exe -m uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1
```

`requirements-gpu.txt` chọn cặp PyTorch 2.10.0 / torchvision 0.25.0 CUDA 13.0 từ [hướng dẫn PyTorch chính thức](https://pytorch.org/get-started/previous-versions/), cùng TensorRT và Ultralytics đã chọn cho máy này. Máy khác cần kiểm tra lại driver và khả năng tải engine. Trong IDE, chọn `.venv-gpu/Scripts/python.exe` khi chạy service.

## Kiểm tra RTSP thật và kết quả detect (cluster)

Trong `.env` của **từng máy AI**, giữ `APP_DEBUG=false`, điền đúng `CLUSTER_URL`, `WORKER_ID` và model đã train. Bật chẩn đoán như sau rồi khởi động lại service:

```dotenv
WEIGHT_PATH=weights/ModelHN_170926.engine
LOG_LEVEL=INFO
LOG_DIR=logs
CAMERA_SUMMARY_INTERVAL=15
DETECTION_LOG_INTERVAL=10
DEBUG_SAVE_SNAPSHOTS=true
DEBUG_SNAPSHOT_INTERVAL=30
DEBUG_SNAPSHOT_DIR=logs/snapshots
```

`DEBUG_SAVE_SNAPSHOTS=false` là mặc định. Khi bật, mỗi camera lưu JPG có số thứ tự trong thư mục theo tên camera sau mỗi 30 giây, ví dụ `logs/snapshots/cam57/cam57_000001.jpg`; đường dẫn được ghi tại dòng `SNAPSHOT`. Ảnh **640×480** giống frame inference; không mở cửa sổ GUI trong chế độ cluster. Tắt lưu ảnh sau khi đối chiếu xong để giảm I/O. Model engine phải chạy GPU; loader sẽ báo lỗi nếu Python đang dùng PyTorch CPU.

Từ thư mục `ai_service`, chạy:

```powershell
python -m uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1
```

Ở cửa sổ PowerShell khác trên cùng máy AI:

```powershell
$diag = Invoke-RestMethod http://127.0.0.1:8000/diagnostics/cameras
$diag | Select-Object worker_id, registered, runtime_ready, expected, connected, detecting, all_connected, all_detecting, control_error, delivery_error
$diag.cameras | Format-Table camera_id, camera_name, status, connected, detecting, frame_age_seconds, detection_age_seconds, roi_count
$diag.cameras | Where-Object { -not $_.connected -or -not $_.detecting } | Format-List
$diag.cameras | Select-Object camera_id, points | ConvertTo-Json -Depth 8
Get-ChildItem logs/ai_*.log | Select-String 'RTSP_|CAMERA_SUMMARY|MODEL_|DETECTION|AI_DATA_|CLUSTER_CONTROL_FAILED'
```

| Trường | Cách đọc |
|---|---|
| `expected` | Số camera hiện được coordinator giao cho **worker này**, gồm camera đang dừng |
| `connected` / `all_connected` | Chỉ tính camera đã đọc được frame, trạng thái STREAMING, frame còn mới và còn quyền xử lý |
| `detecting` / `all_detecting` | Camera có hình mới và đã có kết quả inference từ frame còn mới; không chứng minh nhãn đúng |
| `frame_age_seconds` / `detection_age_seconds` | Tuổi frame nguồn và frame đã detect; quá `CLUSTER_MAX_FRAME_AGE` (mặc định 3 giây) thì không được tính là hoạt động |
| `points` | Nhãn gần nhất theo point ID; chỉ dùng khi `detecting=true`, kết quả cũ có thể còn hiển thị |
| `last_delivered_frame_at` | Timestamp của frame gần nhất đã được logic service xác nhận cho camera này |
| `control_error` / `delivery_error` | Loại lỗi và HTTP status nếu có; lỗi control có thể làm hết lease, lỗi delivery liên quan đường gửi kết quả |

Không có assignment thì `all_connected=false`, `all_detecting=false`. `/health` vẫn kiểm tra runtime; dùng `/diagnostics/cameras` để kiểm tra camera. `runtime_ready=true` và `registered=true` chưa đủ để kết luận đã có hình. Coordinator cấp assignment sau giai đoạn heartbeat ổn định, độc lập với trạng thái nạp model; chưa inference thành công thì chưa có kết quả detect mới.

Log ở `logs/ai_<pid>.log`, có PID/thread để phân biệt controller, capture và detector trên Windows. File xoay mỗi ngày, giữ tối đa 30 bản xoay cho mỗi file process; các file PID từ những lần khởi động cũ vẫn cần dọn theo chính sách vận hành. Log ứng dụng không ghi URL RTSP/token. Các thông báo native từ OpenCV/FFmpeg trên console nằm ngoài bộ lọc logging Python.

| Log | Ý nghĩa / hướng kiểm tra |
|---|---|
| `CAMERA_ASSIGNED` | Coordinator đã giao camera, có epoch và số ROI; chưa chứng minh RTSP kết nối |
| `RTSP_CONNECTING` | Đang thử mở luồng, có số lần thử |
| `RTSP_OPEN_FAILED` | Không mở được: kiểm tra mạng, port, tài khoản và đường dẫn RTSP |
| `RTSP_STREAMING` | Đã đọc được frame đầu tiên của lần kết nối; có kích thước ảnh nguồn |
| `RTSP_READ_FAILED` / `RTSP_ERROR` | Luồng không còn đọc được hoặc có exception; tự retry ở chế độ cluster |
| `CAMERA_SUMMARY` | Tổng số camera có hình/detect mới và danh sách camera có vấn đề, mỗi 15 giây |
| `MODEL_LOADING` / `MODEL_READY` / `MODEL_FAILED` | Đường dẫn và SHA-256 model; chỉ ready sau khi chạy thử và xác nhận class `hang` hoặc `shelf`. Khi lỗi, kiểm tra CUDA/TensorRT và `WEIGHT_PATH` |
| `DETECTION` | Mỗi camera tối đa một dòng/10 giây: box, class, confidence, ROI, nhãn, ROI bị bỏ và ROI không có tâm box |
| `AI_DATA_DELIVERED` / `AI_DATA_DELIVERY_FAILED` / `AI_DATA_REJECTED` | Kết quả gửi sang logic service, HTTP status hoặc camera bị từ chối |
| `CLUSTER_CONTROL_FAILED` / `DETECTOR_RESTART` / `CAPTURE_PROCESS_RESTART` | Lỗi coordinator hoặc process cần phục hồi |

Trong `CAMERA_SUMMARY`, `WAITING_TO_OPEN` nghĩa là camera đang chờ lượt mở RTSP. Mỗi process chỉ cho một lời gọi mở FFmpeg đi vào backend cùng lúc; các camera chờ ở Python kiểm tra STOP và lease mỗi 0,1 giây, nên có thể dừng mà không đợi các camera khác mở xong. Camera đã đi vào lời gọi native vẫn phải chờ lời gọi đó trả về hoặc timeout; watchdog tiếp tục restart process nếu nó thực sự không dừng được.

### Đối chiếu detect với hình thực tế

Mở JPG trong thư mục camera tương ứng dưới `logs/snapshots`. Box AI màu xanh lam nhạt kèm class/confidence; ROI đỏ = `hang`, xanh lá = `trong`. Kiểm tra ROI phủ đúng vị trí trên ảnh **640×480**, tên point/group khớp cấu hình và nhãn khớp vật thể thực trong ảnh. Ảnh đã vẽ box/ROI chỉ dùng để quan sát; khi so sánh inference giữa hai chương trình, dùng cùng frame gốc chưa vẽ.

Quy tắc hiện tại của cluster: box class `hang` hoặc `shelf`, confidence **> 0.4**, phần giao box/ROI chia cho diện tích ROI **> 0.45** thì ROI có nhãn `hang`. Đây là tỉ lệ phủ ROI, không phải IoU NMS. Các ROI còn lại mặc định `trong`; box yếu hoặc class khác không xóa một nhãn `hang` đã xác định. Point `10001546` luôn bị loại; tên `start_123`/`end_123` được chuẩn hóa về `123`. Nhãn `trong` mặc định là quy tắc mapping, không phải bằng chứng chắc chắn vị trí trống.

Muốn kết luận AI đúng cần đối chiếu nhiều ảnh ở cả trạng thái có hàng/trống và điều kiện sáng khác nhau; log chạy được hoặc HTTP 200 chỉ chứng minh luồng xử lý/gửi dữ liệu hoạt động. Dữ liệu chẩn đoán giữ cục bộ; body gửi logic service vẫn theo contract hiện có.

### Kiểm tra toàn bộ catalog từ một máy AI

Lệnh sau thử mở từng camera **enabled** và đọc 3 frame, không cần model, không gửi `/ai-data`. Dùng catalog `camera_cluster/config/cameras.json`. Catalog ở master cần có sẵn trên máy chạy lệnh; `ai_service` không tự đọc được toàn bộ catalog qua heartbeat.

```powershell
python tools/check_cameras.py --catalog ../camera_cluster/config/cameras.json --workers 4 --output logs/camera_probe.json
$probe = Get-Content logs/camera_probe.json -Raw | ConvertFrom-Json
$probe | Select-Object expected, connected, all_connected
$probe.cameras | Where-Object { -not $_.connected } | Format-Table camera_id, camera_name, error_type
```

Probe có timeout mở/đọc mặc định 4 giây và giới hạn cứng 25 giây/camera; chỉnh bằng `--open-timeout-ms`, `--read-timeout-ms`, `--timeout`. Mã thoát: 0 = tất cả đọc được đủ frame; 1 = có camera lỗi; 2 = lỗi catalog. `OpenFailed` chỉ cho biết không mở được, không phân biệt chắc chắn sai mật khẩu với lỗi mạng. `HardTimeout` là process probe bị dừng do quá giới hạn. Kết quả là ảnh chụp trạng thái tại thời điểm probe, không bảo đảm kết nối liên tục. Lệnh tạo thêm phiên RTSP, nên giảm `--workers` nếu camera giới hạn client.

Thêm `--tcp-check` để kiểm tra cổng TCP trước RTSP; nếu TCP lỗi thì báo `TcpConnectFailed`, `tcp_error_type` và mã lỗi hệ điều hành (nếu có). Dùng `--camera-id <camera_id>` để khoanh vùng một camera, có thể lặp tham số này. TCP kết nối được chỉ chứng minh cổng mở, chưa chứng minh tài khoản/đường dẫn RTSP đúng.

Để kết luận toàn hệ thống đã kết nối, so danh sách camera **enabled** trong catalog với hợp các `camera_id` trên `/diagnostics/cameras` của mọi worker, rồi kiểm tra từng camera `connected=true`, `detecting=true`. Chỉ cộng số camera mà không so ID có thể bỏ sót camera hoặc tính trùng. Probe toàn catalog từ một máy xác nhận đường RTSP của máy đó; không thay thế kiểm tra từng worker đang vận hành.

Kiểm thử chức năng chẩn đoán (không cần GPU/model): `python -m unittest discover -s tests -v`. Cần OpenCV, NumPy và các dependency API đã cài. Test dùng frame/video tạo cục bộ và HTTP giả lập, không chứng minh kết nối camera thật hay độ chính xác model.
