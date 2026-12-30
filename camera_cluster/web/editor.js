"use strict";
const $ = id => document.getElementById(id);
const canvas = $("frame"), ctx = canvas.getContext("2d");
const fields = ["name", "x1", "y1", "x2", "y2"];
const api = "/api/roi/cameras";
const draftApi = "/api/roi/drafts";
const metadata = ["camera_id", "camera_name", "group_id", "inference_group_id", "config_version", "enabled"];
let drafts = [], revision, catalogCount, previewKey = "", generatedId = "";
let cameras = [], maxRois, current, picture, request, polling;
let regions = [], selected = 0, historyStack = [], mode = "", drag, saving = false;
const copy = rows => rows.map(r => ({...r}));
const label = cam => cam.camera_name || cam.camera_id;
const endpoint = () => api + "/" + encodeURIComponent(current.camera_id);
const streamUrl = () => $("camera_path").value.trim();
const fieldValue = id => id === "enabled" ? $(id).checked :
  id === "config_version" ? $(id).valueAsNumber : $(id).value.trim();
const dirty = () => current && (JSON.stringify(regions) !== JSON.stringify(current.roi) ||
  (current.draft && (!!streamUrl() || metadata.some(id => fieldValue(id) !== current[id]))));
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
  $("apply").textContent = "Áp dụng (" + drafts.length + ")";
  batchControls();
  $("total").textContent = cameras.length;
  $("summary").textContent = cameras.length + " camera  ·  " + cameras.reduce((n, c) => n + c.roi.length, 0) + " ROI";
  const nav = $("cameras"), query = $("search").value.toLowerCase().trim();
  const groups = new Map();
  const pending = Symbol();
  for (const cam of [...drafts, ...cameras]) {
    const group = cam.draft ? pending : String(cam.group_id);
    if (![label(cam), cam.camera_id, cam.group_id, cam.address].join(" ").toLowerCase().includes(query)) continue;
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group).push(cam);
  }
  nav.replaceChildren();
  for (const [group, cams] of groups) {
    const heading = document.createElement("h3");
    heading.textContent = group === pending ? "Chờ áp dụng (" + drafts.length + ")" : group;
    heading.classList.toggle("pending", group === pending);
    nav.append(heading);
    for (const cam of cams) {
      const btn = document.createElement("button");
      btn.innerHTML = '<svg aria-hidden="true"><use href="#cam"/></svg><span></span><small></small>';
      btn.querySelector("span").textContent = label(cam);
      btn.querySelector("small").textContent = cam.group_disabled ? "Tắt nhóm" : cam.roi.length + " ROI";
      btn.classList.toggle("active", cam === current);
      btn.classList.toggle("pending", !!cam.draft);
      btn.title = cam.camera_id;
      btn.onclick = () => selectCamera(cam);
      nav.append(btn);
    }
  }
  if (!groups.size) nav.textContent = "Không có camera phù hợp.";
}
async function refresh() {
  if (!current || $("editorPanel").hidden) return;
  if (current.draft && !streamUrl() && !current.camera_id) {
    $("placeholder").textContent = "Nhập đường dẫn RTSP để lấy ảnh.";
    return;
  }
  request?.abort();
  const controller = request = new AbortController();
  $("refresh").disabled = $("preview").disabled = true;
  $("placeholder").hidden = !!picture;
  $("placeholder").textContent = "Đang lấy ảnh từ camera…";
  $("hint").textContent = "Đang lấy ảnh mới…";
  try {
    const res = current.draft ?
      await draftRequest("/preview", {original_id: current.camera_id, camera_path: streamUrl()}, "POST", controller.signal) :
      await fetchData(endpoint() + "/snapshot", {signal: controller.signal});
    const next = await createImageBitmap(await res.blob());
    if (request !== controller) { next.close(); return; }
    picture?.close();
    picture = next;
    previewKey = res.headers.get("X-Preview-Key") || "";
    $("placeholder").hidden = true;
    paint();
    controls();
  } catch (err) {
    if (request !== controller) return;
    $("placeholder").textContent = err.message;
    $("hint").textContent = picture ? "Không lấy được ảnh mới. Vẫn hiển thị ảnh trước." : "Kiểm tra kết nối và bấm Lấy ảnh mới.";
  } finally {
    if (request === controller) {
      request = null;
      $("refresh").disabled = $("preview").disabled = saving;
    }
  }
}
function reset() {
  regions = copy(current.roi);
  historyStack = [];
  mode = "";
  selected = 0;
  drag = null;
  render();
}
function selectCamera(cam) {
  if (saving || current === cam || (dirty() && !confirm("Bỏ thay đổi chưa lưu và chuyển camera?"))) return;
  openCamera(cam);
}
function openCamera(cam) {
  clearTimeout(polling);
  current = cam;
  clearPicture();
  showForm(cam);
  message(cam?.draft ? "Chưa áp dụng vào cấu hình chính." : cam ? "Đang kiểm tra máy AI…" : "");
  $("title").textContent = cam ? label(cam) || "Camera mới" : "Chọn camera";
  $("group").textContent = cam?.group_id || "";
  if (!cam) {
    regions = [];
    mode = "";
    drag = null;
    historyStack = [];
    render();
    listCameras();
    $("placeholder").textContent = "Chọn Thêm camera để bắt đầu.";
    return;
  }
  reset();
  listCameras();
  if (cam.group_disabled) $("placeholder").textContent = "Nhóm camera đang tắt.";
  else if (cam.camera_id) refresh();
  else if (!saving) $("camera_path").focus();
  if (!cam.draft) checkStatus(cam);
}
function validation() {
  const sources = current?.draft ? [...cameras, ...drafts] : cameras;
  const points = new Set(sources.filter(c => c !== current).flatMap(c => c.roi.map(r => normalize(r.name))));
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
  const error = validation(), changed = dirty();
  batchControls();
  $("refresh").disabled = $("preview").disabled = saving || !!request || !current;
  $("saveDraft").disabled = $("nextDraft").disabled = saving || !!mode || !changed || !!error ||
    !regions.length || (!!streamUrl() && !previewKey);
  $("error").textContent = error || (regions.some(r => normalize(r.name) === "10001546")
    ? "Máy AI bỏ qua mã điểm đặc biệt 10001546." : "");
  $("save").disabled = saving || !!mode || !changed || !!error;
  $("undo").disabled = saving || !historyStack.length;
  $("reset").disabled = saving || !changed;
  $("details").disabled = saving || !!mode || !regions.length;
  $("remove").disabled = regions.length <= 1;
  $("redraw").disabled = !picture;
  $("add").disabled = saving || !picture || !!mode || regions.length >= maxRois;
  $("cancelDraw").hidden = !mode;
  $("hint").textContent = !picture ? "Lấy ảnh từ camera trước khi vẽ." :
    mode ? "Kéo từ góc này đến góc đối diện để vẽ ROI." :
    !regions.length ? "Chọn Thêm ROI rồi kéo một khung trên ảnh." :
    "Kéo khung để di chuyển, kéo góc để đổi kích thước.";
  canvas.style.cursor = mode ? "crosshair" : "default";
  if (saving) message("Đang lưu cấu hình…", "saving");
  else if (changed && $("status").className !== "error") message("Có thay đổi chưa lưu", "dirty");
  else if ($("status").className === "dirty") message("Chưa có thay đổi");
}
function syncFields() {
  for (const key of fields) $(key).value = regions[selected]?.[key] ?? "";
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
  if (!r || !valid(r)) return;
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
  if (!regions.length) return {index: -1};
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
  if (confirm("Hủy các thay đổi chưa lưu?")) openCamera(current);
};
window.onkeydown = e => {
  if ($("editorPanel").hidden) return;
  if (e.key === "Escape" && (drag || mode)) draw("");
};
window.onbeforeunload = e => {
  if (dirty()) { e.preventDefault(); e.returnValue = ""; }
};

async function checkStatus(cam, saved = false, attempt = 0) {
  clearTimeout(polling);
  if ($("editorPanel").hidden) return;
  const revision = cam.revision;
  try {
    const data = await (await fetchData(endpoint() + "/status")).json();
    if (cam !== current || revision !== cam.revision || saving || dirty()) return;
    if (data.revision !== revision) {
      message("ROI đã được chỉnh ở nơi khác. Hãy tải lại trang.", "error");
      return;
    }
    const prefix = saved ? "Đã lưu ROI. " : "";
    if (cam.group_disabled !== (data.status === "disabled")) {
      cam.group_disabled = data.status === "disabled";
      listCameras();
    }
    if (data.status === "confirmed") {
      message(prefix + "Máy AI đã xác nhận phiên camera.", "ok");
      return;
    }
    message(prefix + (data.status === "disabled" ? "Nhóm đang tắt. Camera sẽ chờ bật nhóm." :
      data.status === "queued" ? "Đang chờ đến đợt kích hoạt." :
      data.status === "unassigned" ? "Đang chờ phân công máy AI." : "Đang chờ máy AI xác nhận phiên mới…"));
  } catch {
    if (cam !== current || revision !== cam.revision || saving || dirty()) return;
    message((saved ? "Đã lưu ROI. " : "") + "Chưa kiểm tra được trạng thái AI.", "error");
  }
  polling = setTimeout(() => checkStatus(cam, saved, attempt + 1), attempt < 10 ? 2000 : 10000);
}
$("save").onclick = async () => {
  saving = true;
  clearTimeout(polling);
  render();
  try {
    const res = await fetchData(endpoint(), {
      method: "PUT", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({revision: current.revision, roi: regions})
    });
    const data = await res.json();
    current.roi = copy(regions);
    current.revision = data.revision;
    historyStack = [];
    listCameras();
    message("Đã lưu ROI. Đang kiểm tra máy AI…");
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
    try {
      loadDrafts(await (await fetchData(draftApi)).json());
    } catch (err) {
      notice("Không tải được bản nháp. " + err.message, true);
    }
    openCamera(cameras[0] || drafts[0]);
  } catch (err) { $("placeholder").textContent = err.message; }
}

function notice(text, error = false) {
  $("notice").hidden = !text;
  $("notice").textContent = text;
  $("notice").className = error ? "error" : "";
}
function draftRequest(path, data, method = "POST", signal) {
  return fetchData(draftApi + path, {
    method, signal, headers: {"Content-Type": "application/json"},
    body: JSON.stringify({revision, ...data})
  });
}
function loadDrafts(data) {
  revision = data.revision;
  catalogCount = data.catalog_count;
  drafts = data.cameras.map(cam => ({...cam, draft: true}));
  const groups = data.inference_groups;
  $("inference_group_id").replaceChildren(...(groups.length ?
    groups.map(g => new Option(g, g)) : [new Option("Mặc định", "")]));
  $("inference_group_id").disabled = !groups.length;
  const ids = new Set([...cameras, ...drafts].map(c => String(c.group_id)));
  $("knownGroups").replaceChildren(...Array.from(ids, id => new Option(id, id)));
}
function batchControls() {
  $("newCamera").disabled = saving || !revision;
  $("apply").disabled = saving || !drafts.length || !!dirty() || !!mode;
  $("apply").title = dirty() ? "Hãy lưu hoặc hủy thay đổi trước khi áp dụng." : "";
  $("draft").disabled = saving;
}
function clearPicture() {
  request?.abort();
  request = null;
  picture?.close();
  picture = null;
  previewKey = "";
  $("placeholder").hidden = false;
  $("placeholder").textContent = "Nhập RTSP và chọn Kiểm tra kết nối để lấy ảnh.";
}
function showForm(cam) {
  $("save").hidden = !!cam?.draft;
  $("draft").hidden = $("saveDraft").hidden = $("nextDraft").hidden = !cam?.draft;
  $("camera_path").value = "";
  $("camera_path").type = "password";
  $("showUrl").textContent = "Hiện";
  if (!cam?.draft) return;
  generatedId = "";
  $("deleteDraft").hidden = !cam.camera_id;
  $("draftTitle").textContent = cam.camera_id ? "Chỉnh sửa bản nháp" : "Camera mới";
  $("camera_path").placeholder = cam.address ? "Giữ RTSP đã lưu · " + cam.address : "rtsp://…";
  for (const id of metadata) {
    if (id === "enabled") $(id).checked = cam[id];
    else $(id).value = cam[id];
  }
}
function blankCamera(previous) {
  return {draft: true, camera_id: "", camera_name: "", roi: [],
    enabled: previous?.enabled ?? true, config_version: previous?.config_version ?? 1,
    inference_group_id: previous?.inference_group_id ?? $("inference_group_id").value,
    group_id: previous?.group_id ?? String(cameras[0]?.group_id ?? "")};
}
$("newCamera").onclick = () => selectCamera(blankCamera(drafts.at(-1)));
$("closeDraft").onclick = () => selectCamera(cameras[0]);
$("preview").onclick = refresh;
$("showUrl").onclick = () => {
  const show = $("camera_path").type === "password";
  $("camera_path").type = show ? "text" : "password";
  $("showUrl").textContent = show ? "Ẩn" : "Hiện";
};
$("camera_path").oninput = () => {
  clearPicture();
  drag = null;
  mode = "";
  if (!fieldValue("camera_id") || fieldValue("camera_id") === generatedId) {
    generatedId = "";
    try {
      const url = new URL(streamUrl());
      const channel = url.pathname.split("/").filter(Boolean).pop()?.replace(/[^a-zA-Z0-9_-]/g, "");
      if (/^rtsps?:$/.test(url.protocol) && /^\d+(\.\d+){3}$/.test(url.hostname)) {
        generatedId = ["CAM", url.hostname.replaceAll(".", "-"), url.port ||
          (url.protocol === "rtsps:" ? "322" : "554"), channel].filter(Boolean).join("-");
      }
    } catch { /* Still typing. */ }
    $("camera_id").value = generatedId;
  }
  render();
};
for (const id of metadata) $(id).oninput = () => {
  $("title").textContent = fieldValue("camera_name") || "Camera mới";
  $("group").textContent = fieldValue("group_id");
  controls();
};

async function editBatch(action) {
  if (saving) return;
  saving = true;
  clearTimeout(polling);
  notice("");
  render();
  try {
    await action();
  } catch (err) {
    notice(err.message, true);
    message(err.message, "error");
  } finally {
    saving = false;
    render();
    if ($("status").className === "saving") message("");
    if (current?.draft && !current.camera_id) $("camera_path").focus();
  }
}
function saveDraft(another) {
  const camera = Object.fromEntries(metadata.map(id => [id, fieldValue(id)]));
  camera.camera_path = streamUrl();
  camera.roi = copy(regions);
  if (!/^[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}$/.test(camera.camera_id))
    return message("Camera ID chỉ dùng chữ không dấu, số, dấu chấm, gạch ngang và gạch dưới.", "error");
  if (!camera.camera_name || !camera.group_id || !Number.isSafeInteger(camera.config_version) || camera.config_version < 1)
    return message("Nhập tên camera, Group ID và phiên bản nguyên dương.", "error");
  if (!camera.camera_path && !current.camera_id) return message("Hãy nhập RTSP và kiểm tra kết nối.", "error");
  const others = [...cameras, ...drafts].filter(c => c !== current);
  if (others.some(c => c.camera_name === camera.camera_name) &&
      !confirm("Tên camera đã được sử dụng. Vẫn lưu nháp?")) return;
  editBatch(async () => {
    const result = await draftRequest("", {camera, original_id: current.camera_id, preview_key: previewKey}, "PUT");
    loadDrafts(await result.json());
    $("search").value = "";
    if (another) openCamera(blankCamera(camera));
    else {
      current = drafts.find(c => c.camera_id === camera.camera_id);
      showForm(current);
      historyStack = [];
      listCameras();
    }
    $("cameras").scrollTop = 0;
    message("Đã lưu nháp " + camera.camera_name + ". Chưa áp dụng vào cấu hình chính.", "ok");
  });
}
$("saveDraft").onclick = () => saveDraft(false);
$("nextDraft").onclick = () => saveDraft(true);
$("deleteDraft").onclick = () => {
  if (!confirm("Xóa " + label(current) + " khỏi danh sách chờ?")) return;
  editBatch(async () => {
    loadDrafts(await (await draftRequest("/remove", {camera_id: current.camera_id})).json());
    openCamera(drafts[0] || cameras[0]);
    notice("Đã xóa bản nháp.");
  });
};
$("apply").onclick = () => {
  $("reviewSummary").textContent = catalogCount + " camera trong tệp + " + drafts.length +
    " camera mới = " + (catalogCount + drafts.length) + " camera. Bật " +
    drafts.filter(cam => cam.enabled).length + " camera mới.";
  $("reviewRows").replaceChildren(...drafts.map(cam => {
    const row = document.createElement("tr");
    for (const value of [label(cam), cam.address, cam.inference_group_id || "Mặc định",
                         cam.roi.length, cam.enabled ? "Có" : "Không"]) row.insertCell().textContent = value;
    const id = document.createElement("small");
    id.textContent = cam.camera_id;
    row.cells[0].append(id);
    return row;
  }));
  $("review").showModal();
};
$("back").onclick = () => $("review").close();
$("confirmApply").onclick = () => {
  $("review").close();
  editBatch(async () => {
    const first = drafts.find(c => c.enabled)?.camera_id;
    const result = await (await draftRequest("/apply", {})).json();
    const summary = "Đã thêm " + result.added + " camera vào cấu hình. " +
      result.enabled + " camera được đưa vào hàng đợi kích hoạt.";
    drafts = [];
    revision = null;
    $("search").value = "";
    try {
      const [live, pending] = await Promise.all([fetchData(api), fetchData(draftApi)]);
      cameras = (await live.json()).cameras;
      loadDrafts(await pending.json());
      openCamera(cameras.find(cam => cam.camera_id === first) || cameras[0]);
      notice(summary);
    } catch {
      openCamera(null);
      notice(summary + " Tải lại trang để cập nhật danh sách.", true);
    }
  });
};
if (location.hash !== "#detect") init();
