"""Chay: python draw_roi.py. Can opencv-python (ban co giao dien GUI)."""

import json

try:
    import cv2
except ImportError:
    raise SystemExit("Can cai OpenCV: pip install opencv-python")


# Phai khop FRAME_SIZE trong ai_service/core/inference_config.py.
FRAME_SIZE = (640, 480)


def main():
    url = input("Nhap URL RTSP cua camera: ").strip()
    if not url.lower().startswith(("rtsp://", "rtsps://")):
        print("URL phai bat dau bang rtsp:// hoac rtsps://.")
        return 1

    print("Dang lay mot anh tu camera...")
    capture = cv2.VideoCapture()
    try:
        opened = capture.open(url, cv2.CAP_FFMPEG, [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000,
            cv2.CAP_PROP_READ_TIMEOUT_MSEC, 10000,
        ])
        if not opened:
            print("Khong mo duoc camera. Kiem tra URL, tai khoan va ket noi mang.")
            return 1
        ok, frame = capture.read()
        if not ok or frame is None:
            print("Da mo camera nhung khong doc duoc anh.")
            return 1
    finally:
        capture.release()

    # Anh dung yen de ve; toa do tinh tren anh 640x480, khong phai anh goc.
    frame = cv2.resize(frame, FRAME_SIZE)
    print("Anh ve ROI: 640x480. Goc tren trai la (0, 0).")
    print("1. Keo chuot trai de ve mot vung chu nhat.")
    print("2. Nhan ENTER hoac SPACE de xac nhan tung vung, roi ve vung tiep theo.")
    print("3. Nhan ESC khi ve xong; quay lai terminal de nhap ten tung ROI.")
    try:
        rectangles = cv2.selectROIs(
            "Draw ROI - 640x480", frame, showCrosshair=True, fromCenter=False,
        )
    finally:
        cv2.destroyAllWindows()

    if len(rectangles) == 0:
        print("Chua chon ROI nao.")
        return 0

    rois = []
    used_names = set()
    for index, (x, y, width, height) in enumerate(rectangles, start=1):
        x, y, width, height = map(int, (x, y, width, height))
        if width <= 0 or height <= 0:
            continue
        print(f"ROI {index}: x1={x}, y1={y}, x2={x + width}, y2={y + height}")
        while True:
            name = input(f"Ten/ma diem ROI {index} [roi_{index}]: ").strip() or f"roi_{index}"
            if len(name) <= 128 and name not in used_names:
                break
            print("Ten can khac cac ROI da nhap va khong qua 128 ky tu.")
        used_names.add(name)
        rois.append({"name": name, "x1": x, "y1": y,
                     "x2": x + width, "y2": y + height})

    print("\nCopy truong roi sau vao cau hinh camera (toa do tren anh 640x480):")
    print(json.dumps({"roi": rois}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nDa huy.")
        raise SystemExit(130)
    except cv2.error:
        print("Loi OpenCV: kiem tra FFmpeg va ban opencv-python co GUI (khong dung headless).")
        raise SystemExit(1)
