# Vận hành cụm camera

## Phục hồi khi khởi động lại Master

Giữ đúng một Master, bốn WORKER_ID riêng và một đường dẫn cố định cho `CLUSTER_BOOT_STATE_PATH`. Bảo toàn cả tệp đếm phiên và tệp khóa khi đổi thư mục triển khai hoặc khôi phục bản sao lưu. Kiểm tra thư mục thực tế trong hai file BAT trên từng máy. Không chạy đồng thời Master cũ và mới.

Với lease 60 giây, Master mới chờ hết 60 giây trước khi giao camera. Worker nhận HTTP 409 sẽ thu hồi quyền cục bộ, yêu cầu dừng camera, chờ các tiến trình báo dừng rồi đăng ký lại. Chỉ sau đăng ký thành công mới xóa danh sách các phiên đã dừng của lần đăng ký trước. Trong cùng lần đăng ký, Worker vẫn chặn phiên đã dừng. Nếu số phiên trong log giảm, kiểm tra lại đường dẫn và lịch sử khôi phục tệp boot trên Master.

### Kiểm tra sau khi khởi động lại

1. Mở `http://<master>:4445/cluster/state`. Xem `startup_recovery_until`, `epoch_base` và thời điểm heartbeat gần nhất của mỗi Worker. Với 120 camera bật và bốn Worker ổn định, mỗi Worker cần có `assigned_count=30`, `confirmed_count=30`, `missing_claims=[]`. Xác nhận có thể trễ một nhịp heartbeat sau phân bổ.
2. Trên từng máy mở `http://<ai>:4444/diagnostics/cameras`. Đối chiếu `master_assigned`, `missing_assignments`, `stopping`, `expected`, `connected` và `detecting`. Khi nguồn và model hoạt động bình thường, mục tiêu là 30 camera được giao, 30 có ảnh mới và 30 có nhận diện mới. Xác nhận quyền bằng heartbeat chưa chứng minh có ảnh.
3. Nếu thiếu xác nhận, đối chiếu mã camera với log `CLUSTER_REGISTERED`, `CLUSTER_CONTROL_FAILED`, `CAMERA_STOP_REQUESTED`, `CAMERA_ASSIGNED` trên đúng Worker. Nếu đã đủ xác nhận nhưng thiếu ảnh, xem `status`, `last_frame_at`, `attempts`, `CAPTURE_PROCESS_RESTART`. Nếu có ảnh nhưng thiếu nhận diện, xem `model_state` và `detection_age_seconds`.

### Giám sát Worker trên Windows

- Dùng `START_AI.bat` đã cập nhật hoặc chạy `python -u supervisor.py --host 0.0.0.0 --port 4444 --workers 1` trong thư mục `ai_service` bằng đúng môi trường GPU. Chạy trực tiếp Uvicorn sẽ bỏ qua giám sát bên ngoài. Ctrl+C dừng giám sát. Không khởi chạy thêm bản thứ hai cho cùng WORKER_ID.
- Nếu chờ dừng quá `CLUSTER_CAMERA_STOP_TIMEOUT`, Worker thay tiến trình capture liên quan. Khi không có tiến triển trong lúc mở/đọc, ngưỡng mặc định `CLUSTER_CAPTURE_STALL_TIMEOUT=45` giây, có thêm thời gian cho hàng đợi mở tuần tự. Camera đang thử kết nối lại bình thường vẫn được giữ. Các camera khác dùng chung tiến trình capture bị thay cũng sẽ mở lại với quyền còn hiệu lực.
- Bộ giám sát nhận tín hiệu từ vòng watchdog cục bộ mỗi 2 giây khi vòng điều khiển vẫn hoạt động. Mất kết nối Master đơn thuần không làm Worker khởi động lại. Nếu cả tiến trình đứng, sau 45 giây có thể xem stack tại `LOG_DIR/worker_stalls.log`. Khi quá `CLUSTER_SUPERVISOR_TIMEOUT` (mặc định 75 giây từ tín hiệu cuối, 120 giây nếu chưa có tín hiệu đầu), bộ giám sát dừng cây tiến trình AI do nó tạo rồi chạy lại. Thời gian chờ giữa các lần chạy lại tăng từ 3 đến 60 giây. Xem `LOG_DIR/supervisor.log`.
- Cập nhật phần mềm từng Worker một. Chờ số kết nối và nhận diện phục hồi trước khi chuyển sang máy khác. Triển khai Master trong cửa sổ bảo trì. Đo riêng thời gian phân bổ, xác nhận, mở RTSP và có nhận diện sau mỗi lần thử. Khi cần điều tra, lưu log cùng mốc thời gian từ cả bốn máy và trạng thái Master, không chia sẻ URL chứa mật khẩu.

## Các dịch vụ khi chạy bằng file BAT

- Master chạy ở cổng 4445. Xem `/health` và `/cluster/state` trong LAN tin cậy.
- Logic chạy ở cổng 4446. Worker gửi kết quả tới `/ai-data` của dịch vụ này.
- AI chạy ở cổng 4444. Xem `/health` và `/diagnostics/cameras`.
- Xem [hướng dẫn cấu hình](../camera_cluster/README.md) để cập nhật ROI và thêm camera mà không phải khởi động lại Master.

## Bật tắt RTSP theo nhóm

Sau khi cài phiên bản mới, sửa [camera_cluster/config/camera_groups.json](../camera_cluster/config/camera_groups.json) trên Master và lưu tệp. Ví dụ sau tắt nhóm `MSWE` và giữ nhóm `HaNam` hoạt động.

```json
{
  "groups": {
    "HaNam": { "enabled": true },
    "MSWE": { "enabled": false }
  }
}
```

- Dùng đúng `group_id`, phân biệt hoa thường. `inference_group_id` chọn model. Nhóm không có trong tệp mặc định bật. Mỗi camera vẫn phải có `enabled=true` trong `cameras.json` mới được giao.
- Master kiểm tra tệp sau mỗi `CLUSTER_GROUP_RELOAD_INTERVAL` giây, mặc định 2. Đường dẫn tùy chỉnh nằm ở `CLUSTER_GROUP_CONFIG_PATH`. Khi tệp bị lỗi trong lúc chạy, Master giữ trạng thái gần nhất và báo lỗi trong trang xem. Nếu khởi động lần đầu với JSON sai và chưa có trạng thái lưu, cần sửa tệp để Master khởi động. Hãy giữ thư mục `runtime/camera_drafts` khi nâng cấp để bảo toàn trạng thái và hàng đợi.
- Tắt nhóm sẽ ngừng cấp quyền, ngắt xem và loại camera của nhóm khỏi hàng đợi. Worker dừng RTSP khi nhận heartbeat tiếp theo, hoặc khi hết quyền nếu mất liên lạc. Trạng thái chờ hết lease biểu thị mốc an toàn để cấp lại. Đây không phải phép đo thời điểm socket đóng. Camera nhóm khác giữ nguyên chủ khi các Worker ổn định.
- Khi bật lại, Master chờ qua hạn quyền cũ của từng camera, sau đó cấp epoch mới theo đợt. Mặc định tối đa 3 camera mỗi 10 giây theo `CLUSTER_CAMERA_ACTIVATION_BATCH` và `CLUSTER_CAMERA_ACTIVATION_INTERVAL`, dùng chung hàng đợi với camera thêm mới. Camera được thêm khi nhóm tắt chỉ vào hàng đợi khi bật nhóm. Với 47 camera, cần 16 đợt, tối thiểu 150 giây từ đợt đầu tới đợt cuối nếu không có camera khác đang chờ.
- Phạm vi công tắc là luồng xử lý AI. Lấy ảnh cấu hình của camera đã lưu bị chặn khi nhóm tắt. Thao tác kiểm tra RTSP thủ công cho bản nháp vẫn có thể mở kết nối riêng. Công tắc không hủy tác vụ robot và không xóa trạng thái điểm cũ trong logic_service. Trước khi dừng nhóm đang phục vụ sản xuất, kiểm tra quy trình xử lý các điểm và tác vụ liên quan.

## Xem nhận diện trên Master

Mở `http://<master>:4445/roi#detect`, chọn camera, hoặc chuyển từ trang cấu hình ROI sang **Xem nhận diện**. Có thể tìm theo tên, ID, nhóm hoặc máy AI. Xem bảng theo nhóm và máy AI để so sánh số camera đã giao, xác nhận, có ảnh và đang nhận diện. Các chỉ số ảnh và nhận diện có độ trễ lấy mẫu và heartbeat. Worker phiên bản cũ chưa gửi các chỉ số này.

- Tab nhận diện dùng kết quả của chính lần suy luận trên ảnh 640 × 480. Khung đỏ biểu thị có hàng, xanh lá là trống, xanh dương là đối tượng. Tùy chọn ROI, khung và độ tin cậy dùng chung cho người cùng xem một camera. **Lưu ảnh** tải JPEG mới nhất hợp lệ của luồng. **Tạm dừng** chỉ ngừng xem trên trình duyệt đó.
- Master gửi yêu cầu qua heartbeat cho Worker giữ đúng camera và epoch. Worker ghi đè khung mới nhất trong vùng nhớ giới hạn. Tiến trình riêng vẽ và nén JPEG, gửi qua cổng Master hiện có. Khi không còn người xem, yêu cầu dừng ở heartbeat tiếp theo hoặc hết hạn. Preview lỗi không yêu cầu khởi động lại detector. Không cần cài thêm thư viện MJPEG.
- Cấu hình mặc định trên Master gồm `CLUSTER_PREVIEW_MAX_CAMERAS=3` camera khác nhau trên toàn Cluster, `CLUSTER_PREVIEW_MAX_FPS=5`, `CLUSTER_PREVIEW_JPEG_QUALITY=75`, `CLUSTER_PREVIEW_TIMEOUT=10` giây và `CLUSTER_PREVIEW_MAX_AGE=3` giây. Đặt thời hạn yêu cầu dài hơn chu kỳ heartbeat. FPS thực phụ thuộc tốc độ nhận diện và mạng. Đặt `CLUSTER_PREVIEW_ENABLED=false` trên Master hoặc từng Worker để vô hiệu hóa xem sau lần khởi động kế tiếp.
- Dùng `GET /api/camera-groups` và `GET /api/preview/{camera_id}/status` để kiểm tra. Luồng `GET /api/preview/{camera_id}/stream` dùng MJPEG, `GET /api/preview/{camera_id}/snapshot` chỉ có ảnh khi đang xem. Chỉ dùng trong LAN được kiểm soát vì các trang quản trị và xem ảnh chưa có đăng nhập.

Khi nâng cấp, giữ bản sao cấu hình và trạng thái boot. Cập nhật Master trong khung bảo trì, sau đó cập nhật từng Worker và xác nhận phục hồi trước khi chuyển sang máy tiếp theo. Không ghi đè tệp công tắc đang dùng bằng tệp mẫu khi triển khai lại. Sau khi cập nhật, việc lưu tệp công tắc và mở trang xem không cần khởi động lại các dịch vụ.

Không có /ai-data hoặc lệnh robot trên coordinator. Các reservation, callback và quyết định nghiệp vụ vẫn thuộc logic_service có sẵn. Xem [contract](contract-ai-to-logic.md) và [nhật ký](logic-service-change-log.md).
