"""Vẽ thêm 2 ROI trên nền có sẵn 10000762, 10000763 và 10000764."""

import tkinter as tk
from pathlib import Path

from draw_more_roi import Editor


IMAGE = Path(__file__).resolve().parent / "artifacts" / "roi-10000762-10000763-10000764.png"
ROIS = (
    ((198, 213, 243, 295), "10000762", "#005fa8", "#d5ecff"),
    ((257, 214, 299, 295), "10000763", "#b63c00", "#ffe2d1"),
    ((313, 210, 360, 287), "10000764", "#9e205d", "#ffdeed"),
)


if __name__ == "__main__":
    window = tk.Tk()
    Editor(window, IMAGE, ROIS)
    window.mainloop()
