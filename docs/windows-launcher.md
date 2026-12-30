# Chạy bằng BAT trên Windows

`START_MASTER.bat` dùng đường dẫn tuyệt đối nên có thể đặt ở Desktop.
`START_AI.bat` cũng dùng đường dẫn tuyệt đối. Kiểm tra đường dẫn môi trường và thư mục mã nguồn trên từng máy trước khi chạy.

- Máy Master: nhấp đúp `START_MASTER.bat`, mở hai cửa sổ Logic (4446) và Camera Cluster (4445).
- Trên mỗi máy AI, nhấp đúp `START_AI.bat` để chạy `supervisor.py` và AI ở cổng 4444. Xem [cơ chế tự phục hồi](camera-cluster-operations.md).
- Nhấn Ctrl+C trong từng cửa sổ service để dừng.

Master gọi trực tiếp Python trong venv để chạy uvicorn; AI kích hoạt môi trường trước rồi gọi `uvicorn`. Cả hai không reload.
Logic không truyền tham số `--workers`; Camera Cluster và AI truyền `--workers 1`.
Cần cài thư viện và cấu hình `.env` đúng máy trước. Chạy Master trước, AI sau.

Đường dẫn môi trường đang dùng trong các file BAT:

- Logic và Camera Cluster: dùng chung `D:\hanam\Honda-Camera\Honda\.venv` trên máy Master.
- AI dùng `venv2` trong thư mục `ai_service` được cấu hình ở `START_AI.bat`.

Master gọi `D:\hanam\Honda-Camera\Honda\.venv\Scripts\python.exe`, không cần activate.
Nếu venv Master đổi vị trí, sửa hai đường dẫn `python.exe` trong BAT.
AI vẫn dùng `activate.bat`; sửa đường dẫn đó nếu môi trường AI đổi vị trí.
Thư mục làm việc AI phải chứa `supervisor.py`, `main.py` và `.env` của đúng máy. Sửa dòng `cd /d` nếu chuyển bản cài.
Hai thư mục mã nguồn Master đang được đặt là
`D:\hanam\Honda-Camera\Honda\logic_service` và
`D:\hanam\Honda-Camera\Honda\camera_cluster`; nếu vị trí thực tế khác, sửa hai đường dẫn `cd /d` trong BAT.
Nếu AI dùng `.venv-gpu` ở gốc dự án thì thay bằng
`..\.venv-gpu\Scripts\activate.bat`. Nếu runtime TensorRT cần PATH riêng, thêm
`set "PATH=D:\duong-dan-TensorRT\bin;D:\duong-dan-TensorRT\lib;%PATH%"`
trong `START_AI.bat`, trước dòng chạy `uvicorn`.

Trên các máy AI, địa chỉ kết nối đến Master cần dùng đúng cổng:
`CLUSTER_URL=http://<IP_MASTER>:4445` và
`AI_DATA_URL=http://<IP_MASTER>:4446/ai-data` trong `ai_service/.env`.

## Tắt lưu ảnh snapshot AI

`START_AI.bat` không đặt `APP_DEBUG` hoặc `DEBUG_SAVE_SNAPSHOTS` nữa.
Đặt cấu hình trong `ai_service\.env` rồi restart AI (cluster yêu cầu `APP_DEBUG=false`):

```dotenv
APP_DEBUG=false
DEBUG_SAVE_SNAPSHOTS=false
```

Biến môi trường có ưu tiên cao hơn `.env`; nếu đã đặt các biến này trong cửa sổ CMD,
cần bỏ chúng hoặc mở cửa sổ mới trước khi chạy BAT. Muốn bật lại snapshot, đổi
`DEBUG_SAVE_SNAPSHOTS=true` trong `.env`. Tắt snapshot dừng lưu ảnh mới
và dòng log `SNAPSHOT` tương ứng; log chữ khác vẫn hoạt động, ảnh cũ vẫn còn.
