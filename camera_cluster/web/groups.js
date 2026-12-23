"use strict";
const $ = id => document.getElementById(id);
const states = {
  RUNNING:"Đang chạy", DISABLED:"Đã tắt", DEGRADED:"Cần kiểm tra", OFFLINE:"Mất kết nối",
  ENABLING:"Đang bật", DISABLING:"Đang dừng"
};
const actions = {enable:"Bật nhóm", disable:"Tắt nhóm", boot_enable:"Tự bật khi khởi động",
  import:"Nhập cấu hình", roi:"Sửa ROI", rtsp:"Đổi RTSP", roi_rtsp:"Sửa ROI và RTSP"};
const cards = new Map();
let updating = false, busy = false, stale = true;

async function api(path, options = {}) {
  const res = await fetch("/cluster/" + path, {cache:"no-store", ...options});
  const data = await res.json();
  if (!res.ok) throw Error(data.detail || "Không thể thực hiện yêu cầu.");
  return data;
}
function notice(text, error = false) {
  $("notice").textContent = text;
  $("notice").hidden = false;
  $("notice").style.color = error ? "var(--red)" : "var(--teal)";
}
function lockButtons() {
  $("backup").disabled = busy || stale;
  cards.forEach(card => card.querySelector("button").disabled = busy || stale);
}
function render(g) {
  const id = g.group_id;
  let card = cards.get(id);
  if (!card) {
    card = $("card").content.firstElementChild.cloneNode(true);
    cards.set(id, card);
    $("cards").append(card);
  }
  card.querySelector("h2").textContent = id;
  card.querySelector(".stats").textContent = g.camera_count + " camera · " + g.roi_count + " ROI";
  const badge = card.querySelector(".badge");
  badge.textContent = states[g.status];
  badge.className = "badge " + g.status;
  card.querySelectorAll("strong").forEach((node,i) => {
    node.textContent = [g.assigned,g.connected,g.detecting][i] + "/" + g.camera_count;
  });
  const details = [];
  if (g.pending_stop) details.push(g.pending_stop + " phiên chưa xác nhận dừng");
  if (g.enabled && g.waiting_lease) details.push(g.waiting_lease + " camera chờ hết lease · " + Math.ceil(g.lease_remaining) + " giây");
  if (g.failed) details.push(g.failed + " camera cần kiểm tra");
  if (g.status === "OFFLINE") details.push("Chưa có máy AI online");
  if (g.status === "DISABLED") details.push("Đã ngừng cấp quyền nhận diện");
  if (g.status === "RUNNING") details.push("Đã nhận kết quả từ tất cả camera");
  if (!details.length) details.push("Đang chờ máy AI nhận hình");
  card.querySelector(".progress").textContent = details.join(" · ");
  card.querySelector("a").href = "/roi?group=" + encodeURIComponent(id);
  const button = card.querySelector("button");
  button.className = g.enabled ? "off" : "on";
  button.textContent = g.enabled ? "Tắt khu vực" : "Bật khu vực";
  button.onclick = () => confirmSwitch(g);
}
async function update() {
  if (updating) return;
  updating = true;
  try {
    const data = await api("groups");
    if (busy) return;
    const sum = field => data.groups.reduce((n,g) => n + field(g), 0);
    $("total").textContent = sum(g => g.camera_count);
    $("detecting").textContent = sum(g => g.detecting);
    $("disabled").textContent = sum(g => g.enabled ? 0 : g.camera_count - g.pending_stop);
    $("workers").textContent = data.workers_online + "/" + data.workers_registered;
    $("database").textContent = data.database_ok ? "SQLite" : "Lỗi SQLite";
    $("database").className = data.database_ok ? "" : "error";
    $("updated").textContent = "Cập nhật " + new Date().toLocaleTimeString("vi-VN");
    $("error").hidden = true;
    stale = false;
    for (const [id, node] of cards) {
      if (!data.groups.some(g => g.group_id === id)) { node.remove(); cards.delete(id); }
    }
    data.groups.forEach(render);
  } catch {
    stale = true;
    $("error").textContent = "Mất kết nối với Cluster. Số liệu hiển thị có thể đã cũ.";
    $("error").hidden = false;
  } finally { updating = false; lockButtons(); }
}
async function historyList() {
  try {
    const data = await api("config/history");
    $("history").replaceChildren();
    for (const item of data) {
      const row = $("history").insertRow();
      for (const value of [new Date(item.at*1000).toLocaleString("vi-VN"), actions[item.action] || item.action,
                            item.target, item.version]) row.insertCell().textContent = value;
    }
  } catch { notice("Chưa đọc được lịch sử SQLite.", true); }
}
function confirmSwitch(g) {
  const verb = g.enabled ? "Tắt" : "Bật";
  $("question").textContent = verb + " nhóm " + g.group_id + "?";
  $("description").textContent = g.camera_count + " camera " + (g.enabled
    ? "sẽ dừng đọc RTSP và nhận diện. Các yêu cầu đã gửi vẫn có thể được xử lý."
    : "sẽ được phân công khi lease cũ hết hạn.");
  $("accept").textContent = verb + " nhóm";
  $("accept").className = g.enabled ? "off" : "on";
  const dialog = $("confirm");
  dialog.returnValue = "";
  dialog.onclose = async () => {
    if (dialog.returnValue !== "ok" || busy || stale) return;
    busy = true;
    lockButtons();
    try {
      const result = await api("groups/" + encodeURIComponent(g.group_id), {
        method:"PUT", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({enabled:!g.enabled, expected_version:g.version})
      });
      render(result);
      notice("Đã nhận yêu cầu " + verb.toLowerCase() + " nhóm " + g.group_id + ".");
      await historyList();
    } catch (e) { notice(e.message, true); }
    finally { busy = false; await update(); lockButtons(); }
  };
  dialog.showModal();
}
$("backup").onclick = async () => {
  busy = true;
  lockButtons();
  try {
    const result = await api("config/backup", {method:"POST"});
    notice("Đã sao lưu trên Master trong thư mục backups · " + result.filename);
  } catch (e) { notice(e.message, true); }
  finally { busy = false; lockButtons(); }
};
$("reload").onclick = historyList;
lockButtons();
update();
historyList();
setInterval(() => { if (!busy) update(); }, 3000);
