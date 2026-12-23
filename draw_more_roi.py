"""Vẽ thêm hai ROI trên ảnh 640 × 480. Chạy bằng Python có Tkinter."""

import json
import tkinter as tk
from pathlib import Path
from tkinter import ttk


IMAGE = Path(__file__).resolve().parent / "artifacts" / "roi-10001695-10001696.png"
ORIGINAL_ROIS = (
    ((354, 86, 422, 203), "10001695", "#005fa8", "#d5ecff"),
    ((284, 88, 351, 215), "10001696", "#b63c00", "#ffe2d1"),
)
WIDTH, HEIGHT = 640, 480
COLORS = ("#00804a", "#8227bd")


def point(event):
    return max(0, min(WIDTH - 1, event.x)), max(0, min(HEIGHT - 1, event.y))


def rectangle(start, end):
    x, y = start
    u, v = end
    return min(x, u), min(y, v), max(x, u), max(y, v)


class Editor:
    def __init__(self, root, image_path=IMAGE, rois=ORIGINAL_ROIS):
        root.title("Vẽ thêm 2 ROI • 640 × 480")
        root.resizable(False, False)
        self.boxes = []
        self.start = None
        self.canvas = tk.Canvas(root, width=WIDTH, height=HEIGHT, bg="white",
                                highlightthickness=0, borderwidth=0, cursor="crosshair")
        self.canvas.pack()
        if image_path.exists():
            self.image = tk.PhotoImage(file=str(image_path))
            if (self.image.width(), self.image.height()) != (WIDTH, HEIGHT):
                raise ValueError("Ảnh nền phải có kích thước 640 × 480.")
            self.canvas.create_image(0, 0, image=self.image, anchor="nw")
        else:
            for box, name, color, fill in rois:
                self.draw(box, name, color, fill=fill)

        self.rows = []
        for color in COLORS:
            row = tk.Label(root, fg=color, font=("Consolas", 12, "bold"))
            row.pack(pady=2)
            self.rows.append(row)
        self.status = ttk.Label(root)
        self.status.pack(pady=4)
        buttons = ttk.Frame(root)
        buttons.pack(pady=8)
        ttk.Button(buttons, text="Hoàn tác (Ctrl+Z)", command=self.undo).pack(side="left")
        self.copy_button = ttk.Button(buttons, text="Sao chép tọa độ (JSON)", command=self.copy)
        self.copy_button.pack(side="left", padx=8)
        ttk.Button(buttons, text="Đóng", command=root.destroy).pack(side="left")
        self.canvas.bind("<ButtonPress-1>", self.press)
        self.canvas.bind("<B1-Motion>", self.drag)
        self.canvas.bind("<ButtonRelease-1>", self.release)
        root.bind("<Control-z>", self.undo)
        root.bind("<Escape>", self.cancel)
        self.render()

    def draw(self, box, name, color, **options):
        x1, y1, x2, y2 = box
        self.canvas.create_rectangle(x1, y1, x2, y2, outline=color, width=2, **options)
        if "fill" in options and x2 - x1 < 60:
            self.canvas.create_text((x1+x2)/2, (y1+y2)/2, text=name, fill=color,
                                    font=("Arial", -12, "bold"), angle=90)
        elif x2 - x1 >= 44 and y2 - y1 >= 20:
            self.canvas.create_text((x1+x2)/2, (y1+y2)/2, text=name, fill=color,
                                    font=("Arial", 9, "bold"), tags=options.get("tags", ()))

    def render(self, preview=None):
        self.canvas.delete("new")
        visible = self.boxes + ([preview] if preview else [])
        for i, row in enumerate(self.rows):
            name = f"ROI {i+1}"
            coords = ("---",) * 4
            if i < len(visible):
                coords = visible[i]
                self.draw(coords, name, COLORS[i], tags="new")
            row.config(text=name + "    " + "   ".join(
                f"{key}={value:>3}" for key, value in zip(("x1", "y1", "x2", "y2"), coords)))
        done = len(self.boxes) == 2
        self.copy_button.config(state="normal" if done else "disabled")
        self.status.config(text="Đã vẽ đủ 2 ROI mới. Dùng Ctrl+Z để vẽ lại."
                           if done else "Kéo chuột trái để vẽ. Nhấn Esc để hủy nét đang kéo.")

    def press(self, event):
        if len(self.boxes) < 2:
            self.start = point(event)
            self.drag(event)

    def drag(self, event):
        if self.start is not None:
            self.render(rectangle(self.start, point(event)))

    def release(self, event):
        if self.start is None:
            return
        box = rectangle(self.start, point(event))
        if box[0] < box[2] and box[1] < box[3]:
            self.boxes.append(box)
        self.cancel()

    def cancel(self, event=None):
        self.start = None
        self.render()

    def undo(self, event=None):
        if self.start is None and self.boxes:
            self.boxes.pop()
        self.cancel()

    def copy(self):
        data = [dict(zip(("x1", "y1", "x2", "y2"), box)) for box in self.boxes]
        self.canvas.clipboard_clear()
        self.canvas.clipboard_append(json.dumps(data, indent=2))
        self.status.config(text="Đã sao chép tọa độ 2 ROI mới. Nhấn Ctrl+V để dán.")


if __name__ == "__main__":
    window = tk.Tk()
    Editor(window)
    window.mainloop()
