import json
import math
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from zipfile import BadZipFile, ZipFile


# Mỗi tên zone chứa một hoặc nhiều hình chữ nhật theo tọa độ topo.
ZONES = {
    "Zone A": [{"x1": 77226, "y1": 174199, "x2": 86473, "y2": 104161}],
}
ZONE_KEYS = ("x1", "y1", "x2", "y2")


def load_map(path):
    if path.suffix.lower() == ".zip":
        with ZipFile(path) as archive:
            names = [
                name for name in archive.namelist()
                if Path(name).name.lower() in ("topo.json", "topology.json")
            ]
            if not names:
                raise ValueError("Không tìm thấy topo.json hoặc topology.json trong ZIP.")
            name = min(names, key=lambda name: name.count("/"))
            topo = json.loads(archive.read(name).decode("utf-8-sig"))
    else:
        topo = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(topo, dict) or not isinstance(topo.get("nodes"), list):
        raise ValueError("Topo phải chứa danh sách nodes.")
    nodes = {}
    for node in topo["nodes"]:
        if not isinstance(node, dict) or node.get("id") is None:
            continue
        coordinate = node.get("coordinate")
        if not isinstance(coordinate, dict):
            continue
        x, y = coordinate.get("x"), coordinate.get("y")
        if all(isinstance(value, (int, float)) and math.isfinite(value) for value in (x, y)):
            nodes[str(node["id"])] = (x, y)
    if not nodes:
        raise ValueError("Topo không có node nào có tọa độ hợp lệ.")
    return nodes


class ZoneEditor:
    def __init__(self, root):
        self.root = root
        self.nodes = {}
        self.zones = []
        self.start = None
        self.preview = None
        self.latest = ""
        root.title("Bản đồ và vùng XT")
        root.geometry("1100x750")

        toolbar = ttk.Frame(root, padding=8)
        toolbar.pack(fill="x")
        for label, action in (
            ("Mở ZIP / JSON topo", self.open_map),
            ("Xem toàn bản đồ", self.fit_map),
            ("Sao chép zone vừa vẽ", self.copy_zone),
        ):
            ttk.Button(toolbar, text=label, command=action).pack(side="left", padx=4)
        ttk.Label(toolbar, text="Kéo trái để vẽ • Kéo phải để di chuyển • Cuộn để zoom").pack(
            side="left", padx=12
        )

        self.status = tk.StringVar(value="Mở file ZIP chứa topo.json để xem bản đồ.")
        ttk.Label(root, textvariable=self.status, padding=(10, 5)).pack(fill="x")
        self.output = tk.Text(root, height=5, state="disabled", wrap="word")
        self.output.pack(side="bottom", fill="x")
        self.canvas = tk.Canvas(root, background="#101925", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self.start_zone)
        self.canvas.bind("<B1-Motion>", self.update_zone)
        self.canvas.bind("<ButtonRelease-1>", self.finish_zone)
        self.canvas.bind("<ButtonPress-3>", self.start_pan)
        self.canvas.bind("<B3-Motion>", self.pan)
        self.canvas.bind("<MouseWheel>", self.zoom)

    def open_map(self):
        filename = filedialog.askopenfilename(filetypes=[("Bản đồ topo", "*.zip *.json")])
        if not filename:
            return
        try:
            nodes = load_map(Path(filename))
            zones = [
                (name, {key: zone[key] for key in ZONE_KEYS}, "#4fd1c5")
                for name, rectangles in ZONES.items()
                for zone in rectangles
            ]
        except (OSError, ValueError, BadZipFile, KeyError, AttributeError, TypeError) as exc:
            messagebox.showerror("Không mở được bản đồ hoặc config", str(exc))
            return
        self.nodes, self.zones = nodes, zones
        self.status.set(f"{Path(filename).name} | {len(nodes)} node | {len(zones)} zone đã cấu hình")
        self.fit_map()

    def to_screen(self, x, y):
        return self.origin_x + x * self.scale, self.origin_y - y * self.scale

    def to_map(self, x, y):
        return round((x - self.origin_x) / self.scale), round((self.origin_y - y) / self.scale)

    def fit_map(self):
        if not self.nodes:
            return
        xs, ys = zip(*self.nodes.values())
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        self.scale = min(
            max(width - 60, 1) / max(max(xs) - min(xs), 1),
            max(height - 60, 1) / max(max(ys) - min(ys), 1),
        )
        self.origin_x = width / 2 - (min(xs) + max(xs)) / 2 * self.scale
        self.origin_y = height / 2 + (min(ys) + max(ys)) / 2 * self.scale
        self.canvas.delete("all")
        for x, y in self.nodes.values():
            sx, sy = self.to_screen(x, y)
            self.canvas.create_oval(sx - 2, sy - 2, sx + 2, sy + 2, fill="#9caec2", outline="")
        for name, zone, color in self.zones:
            self.draw_zone(name, zone, color)

    def draw_zone(self, name, zone, color):
        x1, y1 = self.to_screen(zone["x1"], zone["y1"])
        x2, y2 = self.to_screen(zone["x2"], zone["y2"])
        self.canvas.create_rectangle(x1, y1, x2, y2, outline=color, width=2)
        self.canvas.create_text(min(x1, x2) + 4, min(y1, y2) + 4, text=name, fill=color, anchor="nw")

    def start_zone(self, event):
        if self.nodes:
            self.start = (event.x, event.y)
            self.preview = self.canvas.create_rectangle(*self.start, *self.start, outline="#ffcb6b", dash=(5, 3))

    def update_zone(self, event):
        if self.start is not None:
            self.canvas.coords(self.preview, *self.start, event.x, event.y)

    def finish_zone(self, event):
        if self.start is None:
            return
        x1, y1 = self.to_map(*self.start)
        x2, y2 = self.to_map(event.x, event.y)
        self.canvas.delete(self.preview)
        self.start = None
        if x1 == x2 or y1 == y2:
            return
        zone = dict(x1=min(x1, x2), y1=max(y1, y2), x2=max(x1, x2), y2=min(y1, y2))
        name = f"Zone mới {sum(color == '#ffcb6b' for _, _, color in self.zones) + 1}"
        self.zones.append((name, zone, "#ffcb6b"))
        self.draw_zone(name, zone, "#ffcb6b")
        self.latest = json.dumps(zone)
        print(self.latest, flush=True)
        self.output.configure(state="normal")
        self.output.insert("end", f"{self.latest}\n")
        self.output.see("end")
        self.output.configure(state="disabled")

    def start_pan(self, event):
        self.pan_point = event.x, event.y

    def pan(self, event):
        if not self.nodes or self.start is not None:
            return
        dx, dy = event.x - self.pan_point[0], event.y - self.pan_point[1]
        self.canvas.move("all", dx, dy)
        self.origin_x += dx
        self.origin_y += dy
        self.pan_point = event.x, event.y

    def zoom(self, event):
        if not self.nodes or self.start is not None:
            return
        factor = 1.2 if event.delta > 0 else 1 / 1.2
        self.canvas.scale("all", event.x, event.y, factor, factor)
        self.origin_x = event.x + (self.origin_x - event.x) * factor
        self.origin_y = event.y + (self.origin_y - event.y) * factor
        self.scale *= factor

    def copy_zone(self):
        if self.latest:
            self.root.clipboard_clear()
            self.root.clipboard_append(self.latest)
            self.status.set(f"Đã sao chép {self.latest}")


if __name__ == "__main__":
    root = tk.Tk()
    ZoneEditor(root)
    root.mainloop()
