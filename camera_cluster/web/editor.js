"use strict";
const $ = id => document.getElementById(id);
const canvas = $("frame"), ctx = canvas.getContext("2d");
const fields = ["name", "x1", "y1", "x2", "y2"];
const api = "/api/roi/cameras";
let cameras = [], maxRois, current, picture, request, polling;
let regions = [], selected = 0, historyStack = [], mode = "", drag, saving = false;
const copy = rows => rows.map(r => ({...r}));
const label = cam => cam.camera_name || cam.camera_id;
const endpoint = () => api + "/" + encodeURIComponent(current.camera_id);
const roiDirty = () => current && JSON.stringify(regions) !== JSON.stringify(current.roi);
const dirty = () => roiDirty() || !!$("rtsp").value;
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));

async function fetchData(url, options = {}) {
  const response = await fetch(url, {cache: "no-store", ...options});
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(typeof data.detail === "string" ? data.detail : "Yêu cầu thất bại. Kiểm tra lại thông tin ROI.");
  }
  return response;
}
function message(text, style = "") {
  $("status").textContent = text;
  $("status").className = style;
}
function listCameras() {
  $("total").textContent = cameras.length;
  $("summary").textContent = cameras.length + " camera  ·  " + cameras.reduce((n, c) => n + c.roi.length, 0) + " ROI";
  const nav = $("cameras"), query = $("search").value.toLowerCase().trim();
  const groups = new Map();
  for (const cam of cameras) {
    const group = String(cam.group_id);
    if (![label(cam), cam.camera_id, group].join(" ").toLowerCase().includes(query)) continue;
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group).push(cam);
  }
  nav.replaceChildren();
  for (const [group, cams] of groups) {
    const heading = document.createElement("h3");
    heading.textContent = group + (cams[0].enabled ? "" : " · Đã tắt");
    nav.append(heading);
    for (const cam of cams) {
      const btn = document.createElement("button");
      btn.innerHTML = '<svg aria-hidden="true"><use href="#cam"/></svg><span></span><small></small>';
      btn.querySelector("span").textContent = label(cam);
      btn.querySelector("small").textContent = cam.roi.length + " ROI";
      btn.classList.toggle("active", cam === current);
      btn.title = cam.camera_id;
      btn.onclick = () => selectCamera(cam);
      nav.append(btn);
    }
  }
  if (!groups.size) nav.textContent = "Không có camera phù hợp.";
}
async function refresh() {
  request?.abort();
  if (!current.enabled) {
    request = null;
    $("refresh").disabled = true;
    $("placeholder").hidden = false;
    $("placeholder").textContent = "Nhóm đang tắt. Có thể chỉnh tọa độ và RTSP.";
    return;
  }
  const controller = request = new AbortController();
  $("refresh").disabled = true;
  $("placeholder").hidden = !!picture;
  $("placeholder").textContent = "Đang lấy ảnh từ camera…";
  $("hint").textContent = "Đang lấy ảnh mới…";
  try {
    const res = await fetchData(endpoint() + "/snapshot", {signal: controller.signal});
    const next = await createImageBitmap(await res.blob());
    if (request !== controller) { next.close(); return; }
    picture?.close();
    picture = next;
    $("placeholder").hidden = true;
    paint();
    controls();
  } catch (err) {
    if (request !== controller) return;
    $("placeholder").textContent = err.message;
    $("hint").textContent = picture ? "Không lấy được ảnh mới. Vẫn hiển thị ảnh trước." : "Kiểm tra kết nối và bấm Lấy ảnh mới.";
  } finally {
    if (request === controller) $("refresh").disabled = false;
  }
}
function reset() {
  $("rtsp").value = "";
  $("address").textContent = current.rtsp_display || "Chưa có URL RTSP hợp lệ";
  regions = copy(current.roi);
  historyStack = [];
  mode = "";
  selected = 0;
  drag = null;
  render();
}
function selectCamera(cam) {
  if (saving || current === cam || (dirty() && !confirm("Bỏ thay đổi chưa lưu và chuyển camera?"))) return;
  clearTimeout(polling);
  current = cam;
  message("Đang kiểm tra máy AI…");
  $("title").textContent = label(cam);
  $("group").textContent = cam.group_id;
  picture?.close();
  picture = null;
  reset();
  listCameras();
  refresh();
  checkStatus(cam);
}
function validation() {
  if ($("rtsp").value && !/^rtsps?:\/\/\S+$/i.test($("rtsp").value)) return "URL RTSP chưa hợp lệ.";
  if (!roiDirty()) return "";
  const points = new Set(cameras.filter(c => c !== current).flatMap(c => c.roi.map(r => normalize(r.name))));
  for (const [index, r] of regions.entries()) {
    const prefix = "ROI " + (index + 1) + " · ";
    if (!/^(start_|end_)?[0-9]+$/.test(r.name)) return prefix + "Nhập mã điểm dạng số.";
    const id = normalize(r.name);
    if (points.has(id)) return prefix + "Mã điểm " + id + " đã được sử dụng.";
    points.add(id);
    if (!fields.slice(1).every(k => Number.isInteger(r[k])) || !valid(r))
      return prefix + "Kiểm tra tọa độ hai góc trong ảnh 640 × 480.";
  }
  return "";
}
function normalize(name) { return name.replace(/^(start_|end_)/, ""); }
function valid(r) { return r.x1 >= 0 && r.x1 < r.x2 && r.x2 <= 640 && r.y1 >= 0 && r.y1 < r.y2 && r.y2 <= 480; }
function controls() {
  $("rtsp").disabled = saving || !current;
  const error = validation(), changed = dirty();
  $("error").textContent = error || (regions.some(r => normalize(r.name) === "10001546")
    ? "Máy AI bỏ qua mã điểm đặc biệt 10001546." : "");
  $("save").disabled = saving || !!mode || !changed || !!error;
  $("undo").disabled = saving || !historyStack.length;
  $("reset").disabled = saving || !changed;
  $("details").disabled = saving || !!mode;
  $("remove").disabled = regions.length <= 1;
  $("redraw").disabled = !picture;
  $("add").disabled = saving || !picture || !!mode || regions.length >= maxRois;
  $("cancelDraw").hidden = !mode;
  $("hint").textContent = mode ? "Kéo từ góc này đến góc đối diện để vẽ ROI." :
    "Kéo khung để di chuyển, kéo góc để đổi kích thước.";
  canvas.style.cursor = mode ? "crosshair" : "default";
  if (saving) message("Đang lưu cấu hình…");
  else if (changed && $("status").className !== "error") message("Có thay đổi chưa lưu", "dirty");
  else if ($("status").className === "dirty") message("Chưa có thay đổi");
}
function syncFields() {
  for (const key of fields) $(key).value = regions[selected][key] ?? "";
}
function render(keepInput = false) {
  $("count").textContent = regions.length;
  $("regions").replaceChildren(...regions.map((r, index) => {
    const btn = document.createElement("button"), text = document.createElement("span");
    btn.classList.toggle("active", index === selected);
    btn.disabled = saving;
    text.textContent = r.name || "Chưa nhập mã";
    btn.append(text);
    if (valid(r)) {
      const size = document.createElement("small");
      size.textContent = (r.x2 - r.x1) + " × " + (r.y2 - r.y1);
      btn.append(size);
    }
    btn.onclick = () => { selected = index; mode = ""; render(); };
    return btn;
  }));
  if (!keepInput) syncFields();
  controls();
  paint();
}
function remember() {
  if ($("status").className === "error") message("");
  historyStack.push({regions: copy(regions), selected});
  if (historyStack.length > 80) historyStack.shift();
}
function paint() {
  ctx.clearRect(0, 0, 640, 480);
  if (!picture) return;
  ctx.drawImage(picture, 0, 0, 640, 480);
  regions.forEach((r, i) => { if (i !== selected) box(r, false); });
  if (!drag || mode === "add") box(regions[selected], !mode);
  if (drag) box(drag.preview, true);
}
function box(r, active) {
  if (!valid(r)) return;
  const color = active ? "#ffb02e" : "#29f1c7";
  const w = r.x2 - r.x1, h = r.y2 - r.y1;
  ctx.fillStyle = color + "25";
  ctx.fillRect(r.x1, r.y1, w, h);
  ctx.strokeStyle = "#10203399";
  ctx.lineWidth = 4;
  ctx.strokeRect(r.x1, r.y1, w, h);
  ctx.strokeStyle = color;
  ctx.lineWidth = 2;
  ctx.strokeRect(r.x1, r.y1, w, h);
  ctx.font = "bold 13px Arial";
  const name = r.name || "ROI mới", width = Math.min(180, Math.ceil(ctx.measureText(name).width) + 14);
  const x = Math.min(r.x1, 640 - width), y = r.y1 >= 23 ? r.y1 - 22 : r.y1 + 3;
  ctx.fillStyle = color;
  ctx.fillRect(x, y, width, 20);
  ctx.fillStyle = "#102033";
  ctx.fillText(name, x + 7, y + 15, width - 14);
  if (active) for (const [cx, cy] of corners(r)) {
    ctx.fillStyle = "#182838";
    ctx.fillRect(cx - 5, cy - 5, 10, 10);
    ctx.fillStyle = color;
    ctx.fillRect(cx - 4, cy - 4, 8, 8);
  }
}

function point(e) {
  const b = canvas.getBoundingClientRect();
  return [clamp(Math.round((e.clientX - b.left) * 640 / b.width), 0, 640),
          clamp(Math.round((e.clientY - b.top) * 480 / b.height), 0, 480)];
}
function corners(r) { return [[r.x1,r.y1],[r.x2,r.y1],[r.x2,r.y2],[r.x1,r.y2]]; }
function hit([x, y]) {
  if (mode) return {index: selected, cursor: "crosshair"};
  const r = regions[selected];
  const i = corners(r).findIndex(([a,b]) => Math.abs(a-x) <= 8 && Math.abs(b-y) <= 8);
  if (valid(r) && i >= 0)
    return {index: selected, anchor: corners(r)[(i+2)%4], cursor: i%2 ? "nesw-resize" : "nwse-resize"};
  const contains = r => valid(r) && x >= r.x1 && x <= r.x2 && y >= r.y1 && y <= r.y2;
  return {index: contains(r) ? selected : regions.findIndex(contains), cursor: "move"};
}
canvas.onpointerdown = e => {
  if (!picture || saving || drag || e.button !== 0) return;
  const start = point(e), target = hit(start);
  if (target.index < 0) return;
  selected = target.index;
  render();
  const original = regions[selected];
  drag = {id: e.pointerId, start, anchor: mode ? start : target.anchor, original,
          preview: mode ? {} : original};
  canvas.setPointerCapture(e.pointerId);
};
canvas.onpointermove = e => {
  if (!picture || saving) return;
  const p = point(e), [x,y] = p;
  $("position").textContent = "X " + x + "   Y " + y;
  if (!drag) {
    const target = hit(p);
    canvas.style.cursor = target.index < 0 ? "default" : target.cursor;
    return;
  }
  if (drag.id !== e.pointerId) return;
  const r = drag.original;
  if (drag.anchor) {
    const [a,b] = drag.anchor;
    drag.preview = {name: mode === "add" ? "" : r.name, x1: Math.min(a,x), y1: Math.min(b,y),
                    x2: Math.max(a,x), y2: Math.max(b,y)};
  } else {
    const dx = clamp(x-drag.start[0], -r.x1, 640-r.x2), dy = clamp(y-drag.start[1], -r.y1, 480-r.y2);
    drag.preview = {name: r.name, x1:r.x1+dx, y1:r.y1+dy, x2:r.x2+dx, y2:r.y2+dy};
  }
  paint();
};
canvas.onpointerup = e => {
  if (!drag || drag.id !== e.pointerId) return;
  canvas.onpointermove(e);
  const {preview, original} = drag;
  drag = null;
  if (!valid(preview) || (!mode && fields.every(k => preview[k] === original[k]))) { paint(); return; }
  remember();
  const adding = mode === "add";
  if (adding) selected = regions.length;
  regions[selected] = preview;
  mode = "";
  render();
  if (adding) {
    $("regions").scrollTop = $("regions").scrollHeight;
    $("name").focus();
  }
};
canvas.onpointercancel = () => { drag = null; paint(); };
function draw(action) {
  mode = action;
  drag = null;
  render();
  if (mode) canvas.scrollIntoView({block: "nearest"});
}
for (const key of fields) {
  const input = $(key);
  let editing = false;
  input.onfocus = () => { editing = false; };
  input.oninput = () => {
    if (!editing) remember();
    editing = true;
    regions[selected][key] = key === "name" ? input.value.trim() : input.valueAsNumber;
    render(true);
  };
}
$("search").oninput = listCameras;
$("refresh").onclick = refresh;
$("add").onclick = () => draw("add");
$("redraw").onclick = () => draw("redraw");
$("cancelDraw").onclick = () => draw("");
$("remove").onclick = () => {
  if (!confirm("Xóa ROI " + regions[selected].name + "?")) return;
  remember();
  regions.splice(selected, 1);
  selected = Math.min(selected, regions.length-1);
  render();
};
$("undo").onclick = () => {
  ({regions, selected} = historyStack.pop());
  draw("");
};
$("reset").onclick = () => {
  if (confirm("Hủy các thay đổi chưa lưu?")) { reset(); checkStatus(current); }
};
window.onkeydown = e => {
  if (e.key === "Escape" && (drag || mode)) draw("");
};
window.onbeforeunload = e => {
  if (dirty()) { e.preventDefault(); e.returnValue = ""; }
};

async function checkStatus(cam, saved = false, attempt = 0) {
  clearTimeout(polling);
  const revision = cam.revision;
  try {
    const data = await (await fetchData(endpoint() + "/status")).json();
    if (cam !== current || revision !== cam.revision || saving) return;
    if (dirty()) {
      polling = setTimeout(() => checkStatus(cam), 3000);
      return;
    }
    if (data.revision !== revision) {
      message("Cấu hình đã được chỉnh ở nơi khác. Hãy tải lại trang.", "error");
      return;
    }
    const prefix = saved ? "Đã lưu. " : "";
    const enabled = data.status !== "disabled";
    if (cam.enabled !== enabled) {
      cameras.filter(c => String(c.group_id) === String(cam.group_id)).forEach(c => c.enabled = enabled);
      listCameras();
      picture?.close();
      picture = null;
      render();
      refresh();
    }
    if (!enabled) message(prefix + "Nhóm đang tắt. Cấu hình áp dụng khi bật lại.");
    else if (data.failed) message(prefix + "Máy AI không đọc được hình. Kiểm tra URL RTSP.", "error");
    else if (data.connected) message(prefix + "Máy AI đang nhận hình.", "ok");
    else message(prefix + (data.status === "unassigned" ? "Đang chờ phân công máy AI." : "Đang chờ máy AI nhận hình…"));
  } catch {
    if (cam !== current || revision !== cam.revision || saving || dirty()) return;
    message((saved ? "Đã lưu. " : "") + "Chưa kiểm tra được trạng thái AI.", "error");
  }
  polling = setTimeout(() => checkStatus(cam, saved, attempt + 1), attempt < 10 ? 2000 : 10000);
}
$("rtsp").oninput = controls;
$("save").onclick = async () => {
  const edit = {revision: current.revision};
  if (roiDirty()) edit.roi = regions;
  if ($("rtsp").value) edit.rtsp = $("rtsp").value;
  saving = true;
  clearTimeout(polling);
  render();
  try {
    const res = await fetchData(endpoint(), {
      method: "PUT", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(edit)
    });
    const data = await res.json();
    current.roi = copy(regions);
    current.revision = data.revision;
    const enabled = data.status !== "disabled";
    const switched = enabled !== current.enabled;
    cameras.filter(c => String(c.group_id) === String(current.group_id)).forEach(c => c.enabled = enabled);
    if (edit.rtsp || switched) {
      $("rtsp").value = "";
      $("address").textContent = current.rtsp_display = data.rtsp_display;
      picture?.close();
      picture = null;
      refresh();
    }
    historyStack = [];
    listCameras();
    message("Đã lưu. Đang kiểm tra máy AI…");
    checkStatus(current, true);
  } catch (err) {
    message(err.message, "error");
  } finally {
    saving = false;
    render();
  }
};
async function init() {
  try {
    ({cameras, max_rois: maxRois} = await (await fetchData(api)).json());
    const group = new URLSearchParams(location.search).get("group");
    if (cameras.length) selectCamera(cameras.find(c => String(c.group_id) === group) || cameras[0]);
    else $("placeholder").textContent = "Không có camera đang bật.";
  } catch (err) { $("placeholder").textContent = err.message; }
}
init();
