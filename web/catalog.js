"use strict";

const body = document.querySelector("#builds");
const template = document.querySelector("#build-row");
const search = document.querySelector("#search");
const empty = document.querySelector("#empty");
const connection = document.querySelector("#connection");
const records = new Map();
const dateFormat = new Intl.DateTimeFormat("zh-CN", {year: "numeric", month: "2-digit", day: "2-digit"});
const timeFormat = new Intl.DateTimeFormat("zh-CN", {hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
const states = {
  queued: ["等待下载", "wait"], hashing: ["获取服务端版本", "busy"], preparing: ["准备缓存", "busy"],
  downloading: ["正在下载", "busy"], restoring: ["恢复本地缓存", "busy"], verifying: ["正在校验", "busy"],
  publishing: ["正在发布", "busy"], failed: ["下载失败", "bad"],
  ready: ["下载成功", "good"], archived: ["下载成功", "good"],
};
let lastSnapshot = null;
let timer;
let fetching = false;

function bytes(value) {
  if (value == null) return "—";
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  let index = 0;
  while (value >= 1000 && index < units.length - 1) {
    value /= 1000;
    index++;
  }
  return Number(value.toFixed(2)) + " " + units[index];
}

function duration(seconds, estimate = false) {
  if (seconds == null) return "未记录";
  if (seconds === 0 && estimate) return "0 秒";
  if (seconds < 1) return "不足 1 秒";
  const whole = estimate ? Math.ceil(seconds) : Math.round(seconds);
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor(whole % 3600 / 60);
  const parts = [];
  if (hours) parts.push(hours + " 小时");
  if (minutes) parts.push(minutes + " 分");
  parts.push(whole % 60 + " 秒");
  return parts.join(" ");
}

function paintTiming({row, data}, now, online) {
  const speed = row.querySelector(".speed");
  const detail = row.querySelector(".detail");
  const average = data.download_seconds > 0 && data.status !== "downloading";
  row.querySelector(".speed-kind").hidden = !average;
  let message = "";
  speed.textContent = average ? bytes(data.received_bytes / data.download_seconds) + "/s" : "—";

  if (data.status === "downloading") {
    const fresh = online && (data.sampled_at == null || now - data.sampled_at < 4);
    const rate = fresh ? data.speed_bytes_per_second : null;
    if (rate != null) speed.textContent = bytes(rate) + "/s";
    else if (fresh) speed.textContent = "测速中";
    if (!fresh) message = "等待最新进度";
    else if (data.size_bytes == null) message = "剩余时间未知（总大小未知）";
    else if (rate > 0) {
      const remaining = Math.max(0, data.size_bytes - data.received_bytes);
      message = "预计剩余 " + duration(remaining / rate, true);
    } else message = "剩余时间待估算";
  } else if (data.status === "failed" && data.retry_at) {
    const delay = data.retry_at - now;
    message = delay > 0 ? duration(delay, true) + " 后重试" : "等待自动重试";
  } else if (states[data.status][1] === "good" || average) {
    message = "下载用时 " + duration(data.download_seconds);
    if (data.status === "archived") message += " · 已归档";
  }
  detail.textContent = message;
  detail.hidden = !message;
}

function paintRow({row, data}, previous) {
  if (!previous || previous.filename !== data.filename) {
    const name = row.querySelector(".filename");
    name.firstElementChild.textContent = data.filename?.slice(0, 32) || "等待获取 EXE 哈希";
    name.lastElementChild.textContent = data.filename?.slice(32) || "";
  }
  row.querySelector(".build-id").textContent = data.build_id;
  row.querySelector(".received").textContent = bytes(data.received_bytes);
  row.querySelector(".size").textContent = data.size_bytes == null ? "未知" : bytes(data.size_bytes);
  const time = row.querySelector("time");
  const timestamp = data.downloaded_at ?? data.started_at;
  const date = timestamp == null ? null : new Date(timestamp * 1000);
  if (date) time.dateTime = date.toISOString();
  else time.removeAttribute("datetime");
  time.title = date ? (data.downloaded_at == null ? "下载开始" : "下载完成") : "";
  time.querySelector(".day").textContent = date ? dateFormat.format(date).replaceAll("/", "-") : "—";
  time.querySelector(".clock").textContent = date ? timeFormat.format(date) : "";

  const [label, tone] = states[data.status];
  const meter = row.querySelector(".meter");
  meter.dataset.tone = tone;
  meter.querySelector(".state").textContent = data.status === "failed" && data.downloaded_at != null ? "发布失败" : label;
  const progress = meter.querySelector("progress");
  let percent = null;
  if (tone === "good") percent = 100;
  else if (data.size_bytes > 0) percent = Math.min(100, Math.floor(100 * data.received_bytes / data.size_bytes));
  if (percent == null && tone === "busy") progress.removeAttribute("value");
  else progress.value = percent || 0;
  meter.querySelector(".amount").textContent = percent == null ? "" : percent + "%";
}

function filter() {
  const query = search.value.trim().toLowerCase();
  let visible = 0;
  for (const {row, data} of records.values()) {
    row.hidden = !data.build_id.includes(query) && !(data.filename || "").includes(query);
    if (!row.hidden) visible++;
  }
  empty.hidden = visible > 0;
  if (records.size) empty.textContent = "没有匹配的版本号或哈希值。";
  else if (lastSnapshot !== null) empty.textContent = "尚无缓存记录，正在等待首个构建。";
}

function applyCatalog(builds, now) {
  const ids = new Set(builds.map(build => build.build_id));
  for (const [id, record] of records) {
    if (!ids.has(id)) {
      record.row.remove();
      records.delete(id);
    }
  }
  builds.forEach((data, index) => {
    let record = records.get(data.build_id);
    if (!record) {
      record = {row: template.content.firstElementChild.cloneNode(true)};
      records.set(data.build_id, record);
    }
    const previous = record.data;
    record.data = data;
    if (body.children[index] !== record.row) body.insertBefore(record.row, body.children[index] || null);
    paintRow(record, previous);
    paintTiming(record, now, true);
  });
  document.querySelector("#latest").textContent = builds[0]?.build_id || "—";
  document.querySelector("#completed").textContent = builds.filter(build => build.downloaded_at != null || states[build.status][1] === "good").length;
  const count = document.querySelector("#count");
  count.textContent = builds.length;
  count.hidden = false;
  filter();
}

function tick(now, online) {
  for (const record of records.values()) {
    if (record.data.status === "downloading" || record.data.status === "failed") paintTiming(record, now, online);
  }
}

async function refresh() {
  if (fetching) return;
  fetching = true;
  clearTimeout(timer);
  const start = performance.now();
  const controller = new AbortController();
  const deadline = setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch("catalog.json", {cache: "no-store", signal: controller.signal});
    if (!response.ok) throw new Error("目录暂时不可用");
    const snapshot = await response.text();
    const now = (Date.parse(response.headers.get("Date")) || Date.now()) / 1000;
    if (snapshot !== lastSnapshot) {
      const {builds} = JSON.parse(snapshot);
      if (!Array.isArray(builds) || !builds.every(build =>
        typeof build.build_id === "string" && /^[0-9]{1,20}$/.test(build.build_id) && Object.hasOwn(states, build.status) &&
        (build.filename === null || /^[0-9a-f]{64}\.zip$/.test(build.filename)) &&
        (build.status !== "ready" || build.filename))) throw new Error("目录格式无效");
      lastSnapshot = snapshot;
      applyCatalog(builds, now);
    } else tick(now, true);
    if (connection.dataset.state !== "online") {
      connection.textContent = "目录已连接";
      connection.dataset.state = "online";
    }
  } catch {
    tick(Date.now() / 1000, false);
    connection.textContent = "目录连接中断，正在重试";
    connection.dataset.state = "offline";
    if (lastSnapshot === null) empty.textContent = "暂时无法读取缓存目录，稍后将自动重试。";
  } finally {
    clearTimeout(deadline);
    fetching = false;
    timer = setTimeout(refresh, Math.max(0, 1000 - (performance.now() - start)));
  }
}

search.addEventListener("input", filter);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
window.addEventListener("online", refresh);
refresh();
