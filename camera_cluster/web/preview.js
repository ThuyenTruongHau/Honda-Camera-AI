"use strict";
(() => {
  const panel = $("monitor"), image = $("liveImage"), nav = $("liveList");
  const layers = [$("liveRoi"), $("liveBoxes"), $("liveConf")];
  const flags = () => layers.map(input => Number(input.checked)).join("");
  const states = {
    disabled: "Nhóm đang tắt", stopping: "Đã tắt nhóm · Chờ hết lease cũ",
    queued: "Chờ đến đợt kích hoạt", unassigned: "Chờ phân công máy AI",
    waiting: "Chờ AI xác nhận", connecting: "Đang chờ ảnh nhận diện…",
    worker_silent: "Chưa nhận được heartbeat mới từ máy AI",
    idle: "Đang mở luồng…", streaming: "Trực tiếp", paused: "Đã tạm dừng xem",
    rtsp_error: "AI chưa có ảnh RTSP mới", stale: "Ảnh quá hạn · Đang chờ ảnh mới",
    unavailable: "Master đã tắt chế độ xem", unsupported: "Worker chưa hỗ trợ hoặc đã tắt chế độ xem",
    limit: "Đã đủ số camera xem đồng thời", offline: "Mất kết nối Master · Đang thử lại…"
  };
  const active = () => !panel.hidden && !document.hidden;
  const url = () => "/api/preview/" + encodeURIComponent(id);
  let id, data, timer, generation = 0, paused = false, epoch, layerChange = false;
  let editingStarted = location.hash !== "#detect";
  const attr = (element, value) => value ? element.setAttribute("aria-current", "page") : element.removeAttribute("aria-current");
  function closeImage() {
    image.removeAttribute("src");
    image.hidden = true;
    $("liveSave").disabled = true;
  }
  function display(state, rate = "") {
    const live = state === "streaming";
    $("liveMessage").textContent = $("liveState").textContent = states[state] || state;
    $("liveRate").textContent = rate;
    $("liveMessage").hidden = live;
    image.hidden = $("liveSave").disabled = !live;
  }
  function warning(text) {
    $("liveWarning").textContent = text;
    $("liveWarning").hidden = !text;
  }
  function select(cid) {
    id = cid;
    paused = false;
    epoch = undefined;
    $("livePause").textContent = "Tạm dừng";
    $("livePause").disabled = !id;
    $("liveDetails").replaceChildren();
    $("liveId").textContent = cid || "";
    $("liveTitle").textContent = data?.cameras.find(c => c.camera_id === cid)?.camera_name || "Chọn camera";
    $("liveGroup").textContent = "";
    restart();
  }
  function renderList() {
    const scrollTop = nav.scrollTop, scrollLeft = nav.scrollLeft;
    const search = $("liveSearch").value.toLowerCase().trim();
    const groups = new Map();
    for (const cam of data.cameras) {
      if (![cam.camera_name, cam.camera_id, cam.group_id, cam.worker_id].join(" ").toLowerCase().includes(search)) continue;
      if (!groups.has(cam.group_id)) groups.set(cam.group_id, []);
      groups.get(cam.group_id).push(cam);
    }
    const rows = [];
    for (const [group, cams] of groups) {
      const title = document.createElement("h3");
      title.textContent = group + " · " + cams.length;
      rows.push(title);
      for (const cam of cams) {
        const button = document.createElement("button");
        const dot = document.createElement("i"), name = document.createElement("span"), note = document.createElement("small");
        const stopped = ["disabled", "stopping"].includes(cam.status);
        dot.className = cam.detecting ? "ok" : stopped ? "" : "problem";
        name.textContent = cam.camera_name;
        note.textContent = stopped ? "Tắt" : cam.status === "queued" ? "Chờ" : cam.detecting ? "AI" : cam.connected ? "RTSP" : "—";
        button.title = cam.camera_id + " · " + (cam.worker_id || states[cam.status] || "");
        button.classList.toggle("active", cam.camera_id === id);
        button.onclick = () => select(cam.camera_id);
        button.append(dot, name, note);
        rows.push(button);
      }
    }
    nav.replaceChildren(...rows);
    nav.scrollTop = scrollTop;
    nav.scrollLeft = scrollLeft;
    if (!groups.size) nav.textContent = "Không có camera phù hợp.";
  }
  function overview(next) {
    const changed = !data || JSON.stringify(data.cameras) !== JSON.stringify(next.cameras);
    data = next;
    warning(data.config_error ? "Không đọc hoặc áp dụng được camera_groups.json. Master đang giữ trạng thái gần nhất." : "");
    $("liveCount").textContent = data.cameras.length;
    $("liveSlots").textContent = "Đang xem " + data.watching.length + " / " + data.preview_limit + " camera trên Cluster";
    $("liveGroups").replaceChildren(...data.groups.map(group => {
      const row = document.createElement("tr");
      row.classList.toggle("off", !group.enabled);
      const state = group.enabled ? "Bật" : group.stopping ? "Tắt · " + group.stopping + " chờ hết lease" : "Tắt";
      for (const value of [group.group_id, state, group.total, group.individually_disabled, group.queued,
                           group.assigned, group.confirmed, group.connected, group.detecting]) row.insertCell().textContent = value;
      return row;
    }));
    $("liveWorkers").replaceChildren(...data.workers.map(worker => {
      const row = document.createElement("tr");
      for (const value of [worker.worker_id, worker.assigned, worker.confirmed, worker.connected,
                           worker.detecting, worker.heartbeat_age + " s"]) {
        const cell = row.insertCell();
        cell.textContent = value;
        cell.classList.toggle("incomplete", typeof value === "number" && value < worker.assigned);
      }
      return row;
    }));
    if (changed) renderList();
  }
  function showCamera(cam) {
    $("liveTitle").textContent = cam.camera_name;
    $("liveGroup").textContent = cam.group_id;
    const value = flag => flag == null ? "Chưa rõ" : flag ? "Có" : "Chưa";
    const details = [["Máy AI", cam.worker_id || "—"], ["Mô hình", cam.model_id], ["Có ảnh RTSP", value(cam.connected)],
      ["Nhận diện", value(cam.detecting)], ["Người xem", cam.viewers]];
    $("liveDetails").replaceChildren();
    for (const [key, info] of details) {
      const dt = document.createElement("dt"), dd = document.createElement("dd");
      dt.textContent = key;
      dd.textContent = info;
      $("liveDetails").append(dt, dd);
    }
    if (cam.layers && !layerChange) layers.forEach((input, i) => { input.checked = cam.layers[i] === "1"; });
    $("liveConf").disabled = !$("liveBoxes").checked;
    const canWatch = ["idle", "connecting", "streaming", "stale", "rtsp_error"].includes(cam.preview);
    if (!canWatch || epoch !== cam.assignment_epoch || paused || cam.viewers === 0) closeImage();
    epoch = cam.assignment_epoch;
    if (canWatch && !paused && !image.hasAttribute("src")) {
      image.src = url() + "/stream?layers=" + flags() + "&v=" + Date.now();
    }
    const state = paused ? "paused" : cam.preview;
    display(state, state === "streaming" ? cam.fps + " fps · " + cam.age + " s" : "");
  }
  async function poll(token) {
    if (token !== generation || !active()) return;
    try {
      const get = async path => (await fetchData(path, {signal: AbortSignal.timeout(5000)})).json();
      const next = await get("/api/camera-groups");
      if (token !== generation) return;
      overview(next);
      if (id && !next.cameras.some(c => c.camera_id === id)) return select(null);
      if (id) {
        const info = await get(url() + "/status");
        if (token === generation) showCamera(info);
      }
    } catch {
      if (token !== generation) return;
      closeImage();
      display("offline");
      warning(states.offline);
    }
    if (token === generation && active()) timer = setTimeout(() => poll(token), 2000);
  }
  function restart() {
    clearTimeout(timer);
    generation++;
    closeImage();
    if (active()) {
      display(!id ? "Chọn camera để xem nhận diện." : paused ? "paused" : "idle");
      if (data) renderList();
      poll(generation);
    }
  }
  function switchTab() {
    const live = location.hash === "#detect";
    panel.hidden = !live;
    $("editorPanel").hidden = live;
    attr($("editTab"), !live);
    attr($("detectTab"), live);
    document.body.classList.toggle("monitoring", live);
    document.title = live ? "Xem nhận diện · Camera Cluster" : "Cấu hình ROI camera";
    if (live) {
      clearTimeout(polling);
      request?.abort();
      select(current && !current.draft ? current.camera_id : id);
    } else {
      restart();
      if (!editingStarted) {
        editingStarted = true;
        init();
      } else if (current && !current.draft) {
        if (data) {
          const off = new Set(data.groups.filter(g => !g.enabled).map(g => g.group_id));
          for (const cam of cameras) cam.group_disabled = off.has(String(cam.group_id));
          listCameras();
        }
        checkStatus(current);
        if (!picture && !current.group_disabled) refresh();
      }
    }
  }
  $("liveSearch").oninput = () => { if (data) renderList(); };
  $("livePause").onclick = () => {
    paused = !paused;
    $("livePause").textContent = paused ? "Xem tiếp" : "Tạm dừng";
    restart();
  };
  $("liveSave").onclick = async () => {
    const cid = id;
    try {
      const file = await (await fetchData(url() + "/snapshot")).blob();
      const link = document.createElement("a");
      link.href = URL.createObjectURL(file);
      link.download = cid + "-" + Date.now() + ".jpg";
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 10000);
    } catch (error) { warning(error.message); }
  };
  $("liveFull").onclick = () => $("liveStage").requestFullscreen().catch(() => warning("Không thể mở toàn màn hình."));
  $("liveFull").hidden = !document.fullscreenEnabled;
  image.onerror = () => { if (image.hasAttribute("src")) { closeImage(); display("connecting"); } };
  $("liveLayers").onchange = async () => {
    $("liveConf").disabled = !$("liveBoxes").checked;
    if (!id || !image.hasAttribute("src")) return;
    layerChange = $("liveLayers").disabled = true;
    try {
      await fetchData(url() + "/layers?layers=" + flags(), {method:"PUT"});
      display("connecting");
    } catch (error) { warning(error.message); }
    finally { layerChange = $("liveLayers").disabled = false; }
  };
  window.addEventListener("hashchange", switchTab);
  document.addEventListener("visibilitychange", restart);
  window.addEventListener("pagehide", () => { generation++; clearTimeout(timer); closeImage(); });
  window.addEventListener("pageshow", event => { if (event.persisted) restart(); });
  switchTab();
})();
