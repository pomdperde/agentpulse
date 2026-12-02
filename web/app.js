const $ = (sel) => document.querySelector(sel);

const logEl = $("#log");
const runBtn = $("#run-btn");
const resultPanel = $("#result-panel");
const reportFrame = $("#report-frame");
const openReport = $("#open-report");

const qaLog = $("#qa-log");
const qaForm = $("#qa-form");
const qaInput = $("#qa-input");
const qaSubmit = $("#qa-submit");
const qaMode = $("#qa-mode");

let stream = null;
let currentRunId = null;
let reportObjectUrl = null;

// 进行中任务记忆：刷新页面后自动重连该任务的进度（sessionStorage 按标签页隔离）
const RUN_STORAGE_KEY = "agentpulse.currentRun";
function rememberRun(runId) {
  try { sessionStorage.setItem(RUN_STORAGE_KEY, runId); } catch {}
}
function forgetRun() {
  try { sessionStorage.removeItem(RUN_STORAGE_KEY); } catch {}
}

async function restoreRun() {
  let runId = null;
  try { runId = sessionStorage.getItem(RUN_STORAGE_KEY); } catch {}
  if (!runId) return;
  try {
    const res = await apiFetch(`/api/runs/${runId}`);
    if (!res.ok) { forgetRun(); return; }
    const data = await res.json();
    // 仅恢复仍在执行的任务；已结束的直接清掉，避免每次刷新回放旧日志
    if (data.status !== "running" && data.status !== "queued") { forgetRun(); return; }
    runBtn.disabled = true;
    resetAgents();
    resultPanel.classList.add("hidden");
    reportFrame.src = "about:blank";
    qaLog.textContent = "";
    qaMode.textContent = "基于本次检索的论文、精读结论与主题归纳作答";
    logEl.textContent = "";
    appendLog(`已恢复进行中的任务：${data.topic || runId}，继续接收进度…`);
    connectEvents(runId);
  } catch (err) {
    appendLog(`恢复进行中任务失败：${err.message}`, "warn");
  }
}

// ---------- 鉴权 ----------
const TOKEN_KEY = "agentpulse_token";
const USER_KEY = "agentpulse_user";
function getToken() { return localStorage.getItem(TOKEN_KEY) || ""; }
function setToken(t) { localStorage.setItem(TOKEN_KEY, t); }
function clearAuth() { localStorage.removeItem(TOKEN_KEY); localStorage.removeItem(USER_KEY); }
function getCurrentUser() {
  try { return JSON.parse(localStorage.getItem(USER_KEY) || "null"); } catch { return null; }
}
function setCurrentUser(u) { localStorage.setItem(USER_KEY, JSON.stringify(u)); }
function isAdmin() { return getCurrentUser()?.role === "admin"; }

// ---------- 会话空闲超时：长时间无操作自动退出登录 ----------
const IDLE_LIMIT_MINUTES = 30;
const IDLE_LIMIT_MS = IDLE_LIMIT_MINUTES * 60 * 1000;
let idleTimer = null;
let idleWatching = false;
let lastActivityAt = 0;

function armIdleTimer() {
  if (!getToken()) return;
  clearTimeout(idleTimer);
  idleTimer = setTimeout(handleIdleTimeout, IDLE_LIMIT_MS);
}

function handleIdleTimeout() {
  idleTimer = null;
  if (!getToken()) return;
  forgetRun();
  clearAuth();
  showLogin();
  const msg = $("#login-msg");
  if (msg) {
    msg.textContent = `已超过 ${IDLE_LIMIT_MINUTES} 分钟未操作，已自动退出登录`;
    msg.className = "warn";
  }
}

function onUserActivity() {
  const now = Date.now();
  // 节流：鼠标移动等高频事件每秒最多重置一次计时器
  if (now - lastActivityAt < 1000) return;
  lastActivityAt = now;
  armIdleTimer();
}

function startIdleWatch() {
  armIdleTimer();
  if (idleWatching) return;
  idleWatching = true;
  ["mousedown", "keydown", "scroll", "touchstart", "mousemove"].forEach((evt) =>
    window.addEventListener(evt, onUserActivity, { passive: true })
  );
}

function apiHeaders(extra = {}) {
  const h = { ...extra };
  const t = getToken();
  if (t) h["Authorization"] = `Bearer ${t}`;
  return h;
}

async function apiFetch(url, options = {}) {
  const res = await fetch(url, {
    ...options,
    headers: apiHeaders(options.headers || {}),
  });
  if (res.status === 401) {
    clearAuth();
    showLogin();
    throw new Error("登录已过期，请重新登录");
  }
  return res;
}

function showLogin() {
  $("#app").classList.add("hidden");
  $("#login-overlay").classList.remove("hidden");
}
function hideLogin() {
  $("#login-overlay").classList.add("hidden");
  $("#app").classList.remove("hidden");
}

async function doLogin(username, password) {
  const res = await fetch("/api/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  setToken(data.token);
  setCurrentUser(data.user);
  return data.user;
}

function doLogout() {
  clearTimeout(idleTimer);
  idleTimer = null;
  lastActivityAt = 0;
  forgetRun();
  clearAuth();
  showLogin();
}

async function bootstrapAuth() {
  const token = getToken();
  if (!token) { showLogin(); return; }
  try {
    const res = await apiFetch("/api/auth/me");
    if (!res.ok) throw new Error("invalid");
    const user = await res.json();
    setCurrentUser(user);
    enterApp();
  } catch {
    clearAuth();
    showLogin();
  }
}

function renderUserBar() {
  const u = getCurrentUser();
  const bar = $("#user-bar");
  if (!u || !bar) return;
  bar.innerHTML = `<span class="user-name">${u.username}</span><span class="user-role ${u.role}">${u.role === "admin" ? "管理员" : "用户"}</span><button id="account-btn" class="link-btn">修改密码</button><button id="logout-btn" class="link-btn">退出</button>`;
  $("#logout-btn").addEventListener("click", doLogout);
  $("#account-btn").addEventListener("click", openAccount);
  const adminOnly = u.role === "admin";
  $("#user-mgmt-btn")?.classList.toggle("hidden", !adminOnly);
  $("#ops-btn")?.classList.toggle("hidden", !adminOnly);
  $("#settings-btn")?.classList.toggle("hidden", !adminOnly);
  $("#cleanup-btn")?.classList.toggle("hidden", !adminOnly);
  $("#logout-top-btn")?.classList.remove("hidden");
}

function now() {
  return new Date().toLocaleTimeString("zh-CN", { hour12: false });
}

function appendLog(text, kind = "") {
  const line = document.createElement("span");
  line.className = kind;
  line.textContent = `[${now()}] ${text}\n`;
  logEl.appendChild(line);
  logEl.scrollTop = logEl.scrollHeight;
}

function resetAgents() {
  document.querySelectorAll(".agent").forEach((card) => {
    card.removeAttribute("data-status");
    card.querySelector("em").textContent = "待命";
  });
}

function setAgent(agent, status, message) {
  const card = document.querySelector(`.agent[data-agent="${agent}"]`);
  if (!card) return;
  card.dataset.status = status;
  if (message) card.querySelector("em").textContent = message;
}

async function checkHealth() {
  const el = $("#health");
  try {
    const res = await fetch("/api/health");
    const data = await res.json();
    el.textContent = data.llm ? "服务正常 · 已接入模型" : "服务正常 · 规则模式";
    el.className = "health ok";
  } catch {
    el.textContent = "服务不可用";
    el.className = "health bad";
  }
}

function topicInputs() {
  return [1, 2, 3, 4, 5].map((index) => $(`#topic${index}`)).filter(Boolean);
}

function parseTopics() {
  const brief = $("#brief") ? $("#brief").value.trim() : "";
  if (brief) return [brief];
  return [...new Set(
    topicInputs().map((input) => input.value.trim()).filter(Boolean)
  )];
}

function markActiveChip() {
  const current = $("#topic1").value.trim();
  document.querySelectorAll("#field-topics button").forEach((btn) => {
    btn.classList.toggle("active", btn.textContent === current);
  });
}

async function loadFieldTopics(autoSwitch) {
  const box = $("#field-topics");
  const field = $("#field").value;
  const subfield = $("#subfield").value;
  const subfield3 = $("#subfield3").value;
  box.innerHTML = "";
  const scope = [field || "全部门类", subfield, subfield3].filter(Boolean).join(" · ");
  $("#topic-scope").textContent = scope;
  try {
    const params = new URLSearchParams({ field });
    if (subfield) params.set("subfield", subfield);
    if (subfield3) params.set("subfield3", subfield3);
    const resp = await apiFetch(`/api/topics?${params.toString()}`);
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    const topics = data.topics || [];
    topics.forEach((topic) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = topic;
      btn.addEventListener("click", () => {
        $("#topic1").value = topic;
        if ($("#brief")) $("#brief").value = "";
        markActiveChip();
      });
      box.appendChild(btn);
    });
    if (autoSwitch && topics.length) {
      $("#topic1").value = topics[0];
      if ($("#brief")) $("#brief").value = "";
      appendLog(`范围切换为「${scope}」，主题自动切换为「${topics[0]}」`);
    }
    markActiveChip();
  } catch (err) {
    appendLog(`学科主题加载失败：${err.message}`, "warn");
  }
}

async function loadSources(field) {
  if (!field) return;
  try {
    const resp = await apiFetch(`/api/sources?field=${encodeURIComponent(field)}`);
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    const recommended = data.sources || [];
    document.querySelectorAll(".checks input").forEach((box) => {
      box.checked = recommended.includes(box.value);
    });
    appendLog(`已按「${field}」切换推荐数据源：${recommended.join("、")}`);
  } catch (err) {
    appendLog(`数据源推荐加载失败：${err.message}`, "warn");
  }
}

async function loadSubfields(autoLoadTopics) {
  const field = $("#field").value;
  const sel = $("#subfield");
  const sel3 = $("#subfield3");
  sel.innerHTML = '<option value="">全部二级学科</option>';
  sel3.innerHTML = '<option value="">全部三级学科</option>';
  sel3.disabled = true;
  sel.disabled = !field;
  if (!field) {
    await loadFieldTopics(autoLoadTopics);
    return;
  }
  await loadSources(field);
  try {
    const resp = await apiFetch(`/api/subfields?field=${encodeURIComponent(field)}`);
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    (data.subfields || []).forEach((node) => {
      const opt = document.createElement("option");
      opt.value = node.name;
      opt.textContent = node.name;
      sel.appendChild(opt);
    });
  } catch (err) {
    appendLog(`二级学科加载失败：${err.message}`, "warn");
  }
  await loadFieldTopics(autoLoadTopics);
}

async function loadChildren(autoLoadTopics) {
  const field = $("#field").value;
  const parent = $("#subfield").value;
  const sel3 = $("#subfield3");
  sel3.innerHTML = '<option value="">全部三级学科</option>';
  sel3.disabled = !parent;
  if (field && parent) {
    try {
      const params = new URLSearchParams({ field, parent });
      const resp = await apiFetch(`/api/subfields?${params.toString()}`);
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const data = await resp.json();
      (data.subfields || []).forEach((node) => {
        const opt = document.createElement("option");
        opt.value = node.name;
        opt.textContent = node.name;
        sel3.appendChild(opt);
      });
    } catch (err) {
      appendLog(`三级学科加载失败：${err.message}`, "warn");
    }
  }
  await loadFieldTopics(autoLoadTopics);
}

$("#field").addEventListener("change", () => loadSubfields(true));
$("#subfield").addEventListener("change", () => loadChildren(true));
$("#subfield3").addEventListener("change", () => loadFieldTopics(true));
$("#topic1").addEventListener("input", markActiveChip);

$("#clear-log").addEventListener("click", () => {
  logEl.textContent = "";
});

$("#close-report").addEventListener("click", () => {
  resultPanel.classList.add("hidden");
});

async function loadReport(runId) {
  // 报告接口需要 Bearer 令牌，iframe / a 标签无法携带，先用 fetch 取回再交给浏览器渲染
  const res = await apiFetch(`/api/runs/${runId}/report`);
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    throw new Error(data.detail || "HTTP " + res.status);
  }
  const html = await res.text();
  if (reportObjectUrl) URL.revokeObjectURL(reportObjectUrl);
  reportObjectUrl = URL.createObjectURL(new Blob([html], { type: "text/html" }));
  reportFrame.src = reportObjectUrl;
  openReport.href = reportObjectUrl;
}

async function finishRun(runId) {
  try {
    const res = await apiFetch(`/api/runs/${runId}`);
    const data = await res.json();
    if (data.status !== "done" || !data.report_url) return;
    await loadReport(runId);
    resultPanel.classList.remove("hidden");
    appendLog("报告已生成，可在下方查看。", "ok");
  } catch (err) {
    appendLog(`读取结果失败：${err}`, "er");
  }
}

async function connectEvents(runId) {
  if (stream) stream.abort();
  currentRunId = runId;
  let ended = false;
  const ctrl = new AbortController();
  stream = ctrl;
  try {
    const res = await apiFetch(`/api/runs/${runId}/events`, { signal: ctrl.signal });
    if (!res.ok || !res.body) throw new Error("HTTP " + res.status);
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop();
      for (const part of parts) {
        const line = part.trim();
        if (!line.startsWith("data:")) continue;
        let data;
        try { data = JSON.parse(line.slice(5).trim()); } catch { continue; }
        const name = data.event || "";
        if (name === "stage") {
          const st = data.status === "running" ? "running" : data.status === "done" ? "done" : "failed";
          setAgent(data.agent, st, data.message || "");
          appendLog(`${data.agent} · ${data.message || data.status}`);
        } else if (name === "run.start") {
          appendLog(`任务开始：${data.topic}（窗口 ${data.days} 天）`);
        } else if (name === "run.done") {
          appendLog(`流水线完成：精选 ${data.kept} 篇，模型调用 ${data.llm_calls} 次`, "ok");
        } else if (name === "run.error" || name === "run.failed") {
          appendLog(`运行失败：${data.error}`, "er");
          document.querySelectorAll('.agent[data-status="running"]').forEach((card) => { card.dataset.status = "failed"; });
          ended = true;
          forgetRun();
          runBtn.disabled = false;
        } else if (name === "run.complete") {
          ended = true;
          forgetRun();
          finishRun(runId);
          runBtn.disabled = false;
        } else if (name === "stream.end") {
          ended = true;
          forgetRun();
          runBtn.disabled = false;
        }
      }
    }
  } catch (err) {
    if (err.name === "AbortError") return;
    if (!ended) appendLog(`事件流中断：${err.message}`, "er");
  } finally {
    // 兜底：事件流意外结束（未收到 run.complete / run.failed / stream.end）时也恢复按钮，
    // 避免第一次没结果时按钮卡死、必须刷新页面。仅在当前流未被新任务替换时生效。
    if (stream === ctrl && !ended) runBtn.disabled = false;
  }
}

async function startRun(event) {
  event.preventDefault();
  const topics = parseTopics();
  if (topics.length === 0) {
    appendLog("请填写检索需求或第 1 个研究主题。", "er");
    return;
  }
  const topic = topics.join(" / ");
  const sources = [...document.querySelectorAll(".checks input:checked")].map((i) => i.value);
  if (sources.length === 0) {
    appendLog("至少选择一个数据源。", "er");
    return;
  }

  runBtn.disabled = true;
  resetAgents();
  resultPanel.classList.add("hidden");
  reportFrame.src = "about:blank";
  qaLog.textContent = "";
  qaMode.textContent = "基于本次检索的论文、精读结论与主题归纳作答";
  logEl.textContent = "";
  appendLog(`提交任务：${topic}`);

  try {
    const res = await apiFetch("/api/runs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        topics,
        days: Number($("#days").value),
        max_papers: Number($("#max-papers").value),
        sources,
        field: $("#field").value || null,
        subfield: $("#subfield").value || null,
        subfield3: $("#subfield3").value || null,
        venue: $("#venue").value.trim() || null,
        ieee_only: $("#ieee").checked,
        no_llm: $("#no-llm").checked,
      }),
    });
    if (!res.ok) {
      const detail = await res.text();
      throw new Error(`HTTP ${res.status} ${detail}`);
    }
    const data = await res.json();
    rememberRun(data.id);
    appendLog(`任务已创建：${data.id}`);
    connectEvents(data.id);
  } catch (err) {
    appendLog(`提交失败：${err.message}`, "er");
    runBtn.disabled = false;
  }
}

$("#run-btn").addEventListener("click", startRun);
topicInputs().forEach((input) => {
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") startRun(e);
  });
});

function qaMessage(kind, text) {
  const item = document.createElement("div");
  item.className = `qa-item ${kind}`;
  item.textContent = text;
  qaLog.appendChild(item);
  qaLog.scrollTop = qaLog.scrollHeight;
  return item;
}

function qaCitations(items) {
  const box = document.createElement("div");
  box.className = "qa-cites";
  items.forEach((paper, index) => {
    const link = document.createElement("a");
    link.href = paper.url || "#";
    link.target = "_blank";
    link.rel = "noopener";
    link.textContent = `[${index + 1}] ${paper.title}${paper.venue ? ` · ${paper.venue}` : ""}`;
    box.appendChild(link);
  });
  return box;
}

async function askQuestion(event) {
  event.preventDefault();
  const question = qaInput.value.trim();
  if (!question) return;
  if (!currentRunId) {
    appendLog("请先完成一次检索，再就结果提问。", "warn");
    return;
  }

  qaInput.value = "";
  qaMessage("me", question);
  const pending = qaMessage("bot pending", "检索相关片段并组织回答…");
  qaSubmit.disabled = true;

  try {
    const res = await apiFetch(`/api/runs/${currentRunId}/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    pending.remove();
    const node = qaMessage("bot", data.answer || "（空回答）");
    if (data.citations && data.citations.length) node.appendChild(qaCitations(data.citations));
    const retrieval =
      data.retrieval === "hybrid" ? " · 混合检索(BM25+向量)" : " · BM25 检索";
    qaMode.textContent =
      (data.mode === "llm" ? "模型作答 · 引用可点击" : "规则模式 · 摘录原文") + retrieval;
  } catch (err) {
    pending.remove();
    qaMessage("bot", `提问失败：${err.message}`);
  } finally {
    qaSubmit.disabled = false;
    qaInput.focus();
  }
}

qaForm.addEventListener("submit", askQuestion);

const cleanupBtn = $("#cleanup-btn");
cleanupBtn.addEventListener("click", async () => {
  if (!confirm("清理本地查询记录？\n将保留最近 20 轮报告，删除更早的历史报告。")) return;
  const label = cleanupBtn.textContent;
  cleanupBtn.disabled = true;
  cleanupBtn.textContent = "清理中…";
  try {
    const resp = await apiFetch("/api/cleanup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ keep: 20 }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (!data.removed) {
      appendLog(`本地记录已是最近 ${data.kept} 轮，无需清理`, "ok");
    } else {
      appendLog(
        `已清理 ${data.removed} 个历史报告，释放 ${data.freed_mb} MB，保留最近 ${data.kept} 轮`,
        "ok"
      );
    }
  } catch (err) {
    appendLog(`清理失败：${err.message}`, "er");
  } finally {
    cleanupBtn.disabled = false;
    cleanupBtn.textContent = label;
  }
});

// ---------- 用户管理 ----------
const umDrawer = $("#usermgmt-drawer");
const umMask = $("#usermgmt-mask");
let umUsers = [];
function umToast(text, kind) {
  const t = $("#um-toast");
  t.textContent = text || "";
  t.className = "hint" + (kind ? " " + kind : "");
}
function fmtTime(value) {
  return value ? String(value).replace("T", " ").slice(0, 16) : "—";
}
async function putUser(id, payload) {
  const res = await apiFetch(`/api/users/${id}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || "HTTP " + res.status);
  return data;
}
function renderUsers() {
  const list = $("#um-list");
  const me = getCurrentUser();
  const keyword = ($("#um-search").value || "").trim().toLowerCase();
  const items = umUsers.filter((u) => !keyword || u.username.toLowerCase().includes(keyword));
  list.innerHTML = "";
  if (!items.length) {
    list.innerHTML = `<p class="hint">没有匹配的用户</p>`;
    return;
  }
  items.forEach((u) => {
    const row = document.createElement("div");
    row.className = "user-row" + (u.disabled ? " off" : "");
    const isSelf = u.id === me.id;
    row.innerHTML = `
      <div class="user-main">
        <div class="user-info">
          <b>${u.username}</b>
          <span class="user-role ${u.role}">${u.role === "admin" ? "管理员" : "用户"}</span>
          ${isSelf ? "<span class='tag'>当前</span>" : ""}
          ${u.disabled ? "<span class='user-status off'>已停用</span>" : ""}
        </div>
        <div class="user-meta">创建 ${fmtTime(u.created_at)} · 上次登录 ${fmtTime(u.last_login_at)}</div>
      </div>
      <div class="user-actions">
        ${isSelf ? "" : `<select class="um-role-sel" data-id="${u.id}"><option value="user"${u.role === "user" ? " selected" : ""}>用户</option><option value="admin"${u.role === "admin" ? " selected" : ""}>管理员</option></select>
        <button class="ghost um-toggle" data-id="${u.id}" data-disabled="${u.disabled ? 1 : 0}">${u.disabled ? "启用" : "停用"}</button>
        <button class="ghost um-reset" data-id="${u.id}">改密</button>
        <button class="ghost um-del" data-id="${u.id}">删除</button>`}
      </div>`;
    list.appendChild(row);
  });
  list.querySelectorAll(".um-role-sel").forEach((sel) => {
    sel.addEventListener("change", async () => {
      const prev = umUsers.find((u) => u.id === Number(sel.dataset.id));
      try {
        await putUser(sel.dataset.id, { role: sel.value });
        umToast("角色已更新", "ok");
        loadUsers();
      } catch (e) {
        if (prev) sel.value = prev.role;
        umToast(e.message, "er");
      }
    });
  });
  list.querySelectorAll(".um-toggle").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const disable = btn.dataset.disabled !== "1";
      if (disable && !confirm("停用后该用户将立即无法登录，确定停用？")) return;
      try {
        await putUser(btn.dataset.id, { disabled: disable });
        umToast(disable ? "账号已停用" : "账号已启用", "ok");
        loadUsers();
      } catch (e) {
        umToast(e.message, "er");
      }
    });
  });
  list.querySelectorAll(".um-reset").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const np = prompt("输入新密码（至少 6 位）：");
      if (!np) return;
      try {
        await putUser(btn.dataset.id, { password: np });
        umToast("密码已重置", "ok");
      } catch (e) {
        umToast(e.message, "er");
      }
    });
  });
  list.querySelectorAll(".um-del").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!confirm("确定删除该用户？其历史任务仍保留。")) return;
      try {
        const res = await apiFetch(`/api/users/${btn.dataset.id}`, { method: "DELETE" });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "HTTP " + res.status);
        umToast("已删除", "ok");
        loadUsers();
      } catch (e) {
        umToast(e.message, "er");
      }
    });
  });
}
async function loadUsers() {
  try {
    const res = await apiFetch("/api/users");
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || "HTTP " + res.status);
    umUsers = data.items || [];
    renderUsers();
  } catch (e) {
    umToast(e.message, "er");
  }
}
function openUserMgmt() {
  umToast("");
  $("#um-search").value = "";
  umDrawer.classList.remove("hidden");
  umMask.classList.remove("hidden");
  loadUsers();
}
function closeUserMgmt() { umDrawer.classList.add("hidden"); umMask.classList.add("hidden"); }
$("#user-mgmt-btn").addEventListener("click", openUserMgmt);
$("#ops-btn").addEventListener("click", () => openOps());
$("#logout-top-btn")?.addEventListener("click", doLogout);
$("#ops-close").addEventListener("click", () => closeOps());
$("#ops-refresh").addEventListener("click", () => refreshOps());
$("#usermgmt-close").addEventListener("click", closeUserMgmt);
umMask.addEventListener("click", closeUserMgmt);
$("#um-search").addEventListener("input", renderUsers);
$("#um-create").addEventListener("click", async () => {
  const username = $("#um-username").value.trim();
  const password = $("#um-password").value;
  const role = $("#um-role").value;
  if (!username || !password) { umToast("请填写用户名和密码", "er"); return; }
  try {
    const res = await apiFetch("/api/users", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username, password, role }) });
    if (!res.ok) { const d = await res.json().catch(() => ({})); throw new Error(d.detail || "HTTP " + res.status); }
    umToast(`已创建用户 ${username}`, "ok");
    $("#um-username").value = ""; $("#um-password").value = "";
    loadUsers();
  } catch (e) { umToast(e.message, "er"); }
});

// ---------- 我的账户 ----------
const accountDrawer = $("#account-drawer");
const accountMask = $("#account-mask");
function accountToast(text, kind) {
  const t = $("#account-toast");
  t.textContent = text || "";
  t.className = "hint" + (kind ? " " + kind : "");
}
function openAccount() {
  const u = getCurrentUser();
  $("#account-username").textContent = u
    ? `${u.username} · ${u.role === "admin" ? "管理员" : "普通用户"}`
    : "—";
  $("#account-old").value = "";
  $("#account-new").value = "";
  $("#account-new2").value = "";
  $("#account-pw-hint").textContent = "";
  accountToast("");
  accountDrawer.classList.remove("hidden");
  accountMask.classList.remove("hidden");
}
function closeAccount() {
  accountDrawer.classList.add("hidden");
  accountMask.classList.add("hidden");
}
$("#account-close").addEventListener("click", closeAccount);
accountMask.addEventListener("click", closeAccount);
$("#account-save").addEventListener("click", async () => {
  const oldPw = $("#account-old").value;
  const newPw = $("#account-new").value;
  const newPw2 = $("#account-new2").value;
  if (!oldPw) return accountToast("请输入原密码", "er");
  if (newPw.length < 6) return accountToast("新密码至少 6 位", "er");
  if (newPw !== newPw2) return accountToast("两次输入的新密码不一致", "er");
  const btn = $("#account-save");
  btn.disabled = true;
  try {
    const res = await apiFetch("/api/auth/password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ old_password: oldPw, new_password: newPw }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || "HTTP " + res.status);
    accountToast("密码已更新，请重新登录", "ok");
    // 改密后所有旧会话已失效，退出并回到登录页
    setTimeout(() => {
      closeAccount();
      doLogout();
    }, 1200);
  } catch (e) {
    accountToast(e.message, "er");
  } finally {
    btn.disabled = false;
  }
});

// ---------- 密码强度与一致性即时提示 ----------
function pwStrength(pw) {
  let score = 0;
  if (pw.length >= 8) score++;
  if (pw.length >= 12) score++;
  if (/[a-z]/.test(pw) && /[A-Z]/.test(pw)) score++;
  if (/\d/.test(pw)) score++;
  if (/[^A-Za-z0-9]/.test(pw)) score++;
  const level = score <= 2 ? "弱" : score <= 3 ? "中" : "强";
  return `密码强度：${level}`;
}
function updatePwHint() {
  const pw = $("#account-new").value;
  const pw2 = $("#account-new2").value;
  const parts = [];
  if (pw) parts.push(pwStrength(pw));
  if (pw && pw2) parts.push(pw === pw2 ? "两次输入一致" : "两次输入不一致");
  $("#account-pw-hint").textContent = parts.join(" · ");
}
$("#account-new").addEventListener("input", updatePwHint);
$("#account-new2").addEventListener("input", updatePwHint);

// ---------- 忘记密码 ----------
$("#forgot-pw").addEventListener("click", () => {
  $("#login-msg").textContent =
    "忘记密码请联系管理员在「用户管理」中重置；若管理员也无法登录，可由运维用 scripts/reset-password.py 在服务器上重置。";
});

// ---------- 登录 / 注册表单 ----------
let allowRegistration = false;
function showLoginMode() {
  $("#login-form").classList.remove("hidden");
  $("#register-form").classList.add("hidden");
  $("#to-login").classList.add("hidden");
  $("#to-register").classList.toggle("hidden", !allowRegistration);
}
function showRegisterMode() {
  if (!allowRegistration) return;
  $("#login-form").classList.add("hidden");
  $("#register-form").classList.remove("hidden");
  $("#to-register").classList.add("hidden");
  $("#to-login").classList.remove("hidden");
  $("#register-msg").textContent = "";
}
async function loadAuthConfig() {
  try {
    const res = await fetch("/api/auth/config");
    const data = await res.json();
    allowRegistration = !!data.allow_registration;
  } catch {
    allowRegistration = false;
  }
  showLoginMode();
}
async function doRegister(username, password) {
  const res = await fetch("/api/auth/register", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  setToken(data.token);
  setCurrentUser(data.user);
  return data.user;
}
function enterApp() {
  renderUserBar();
  hideLogin();
  checkHealth();
  loadSubfields(false);
  // 刷新/重新登录后若存在仍在执行的检索任务，自动重连并回放进度
  restoreRun();
  // 启动空闲超时监听：长时间无操作自动退出
  startIdleWatch();
}
$("#to-register").addEventListener("click", showRegisterMode);
$("#to-login").addEventListener("click", showLoginMode);
$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("#login-submit");
  const msg = $("#login-msg");
  btn.disabled = true;
  msg.textContent = "登录中…";
  msg.className = "";
  try {
    await doLogin($("#login-username").value, $("#login-password").value);
    enterApp();
  } catch (err) {
    msg.textContent = err.message;
    msg.className = "err";
  } finally {
    btn.disabled = false;
  }
});
$("#register-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("#register-submit");
  const msg = $("#register-msg");
  const username = $("#register-username").value.trim();
  const password = $("#register-password").value;
  if (!/^[A-Za-z0-9_\-\u4e00-\u9fff]{2,64}$/.test(username)) {
    msg.textContent = "用户名需 2-64 位，仅支持中文、字母、数字、下划线和中划线";
    msg.className = "err";
    return;
  }
  if (password.length < 6) {
    msg.textContent = "密码至少 6 位";
    msg.className = "err";
    return;
  }
  if (password !== $("#register-password2").value) {
    msg.textContent = "两次输入的密码不一致";
    msg.className = "err";
    return;
  }
  btn.disabled = true;
  msg.textContent = "注册中…";
  msg.className = "";
  try {
    await doRegister(username, password);
    $("#register-password").value = "";
    $("#register-password2").value = "";
    enterApp();
  } catch (err) {
    msg.textContent = err.message;
    msg.className = "err";
  } finally {
    btn.disabled = false;
  }
});

// ---------- 启动 ----------
loadAuthConfig();
bootstrapAuth();
