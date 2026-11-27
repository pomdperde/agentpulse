// 运维面板（仅管理员可见）：系统资源 + 任务流量 + 集群 Pod + 告警事件
// 依赖 app.js 暴露的全局：$ / apiFetch

let opsTimer = null;
let opsPrev = null;
const OPS_REFRESH_MS = 30000;

function openOps() {
  opsPrev = {
    app: $("#app").classList.contains("hidden"),
    log: document.querySelector(".log-panel")?.classList.contains("hidden"),
    result: $("#result-panel")?.classList.contains("hidden"),
  };
  $("#app").classList.add("hidden");
  document.querySelector(".log-panel")?.classList.add("hidden");
  $("#result-panel")?.classList.add("hidden");
  $("#ops-panel").classList.remove("hidden");
  $("#ops-status").textContent = "加载中…";
  refreshOps();
  if (!opsTimer) opsTimer = setInterval(refreshOps, OPS_REFRESH_MS);
}

function closeOps() {
  if (opsTimer) { clearInterval(opsTimer); opsTimer = null; }
  $("#ops-panel").classList.add("hidden");
  if (opsPrev) {
    $("#app").classList.toggle("hidden", opsPrev.app);
    document.querySelector(".log-panel")?.classList.toggle("hidden", opsPrev.log);
    $("#result-panel")?.classList.toggle("hidden", opsPrev.result);
    opsPrev = null;
  }
}

async function refreshOps() {
  try {
    const names = "cpu_percent,mem_percent,disk_percent,net_recv_mbps,net_sent_mbps";
    const [ov, pod, series, durations] = await Promise.all([
      apiFetch("/api/ops/overview").then((r) => r.json()),
      apiFetch("/api/ops/pod").then((r) => r.json()),
      apiFetch(`/api/ops/system-series?hours=24&names=${names}`).then((r) => r.json()),
      apiFetch("/api/ops/task-durations?hours=168&limit=10").then((r) => r.json()),
    ]);
    renderOpsOverview(ov, groupSeries(series.series || []));
    renderOpsPod(pod);
    renderOpsLatency(durations);
    renderOpsSlow(durations.slow || []);
    $("#ops-status").textContent = `最后刷新 ${new Date(ov.ts || Date.now()).toLocaleString("zh-CN", { hour12: false })}`;
  } catch (e) {
    $("#ops-status").textContent = "加载失败：" + e.message;
  }
}

function groupSeries(series) {
  const g = {};
  for (const s of series) {
    (g[s.name] ||= []).push(s.value);
  }
  return g;
}

function pctClass(v) {
  if (v == null) return "";
  return v >= 90 ? "crit" : v >= 80 ? "warn" : "";
}

function sparkline(values, w = 150, h = 40) {
  if (!values || values.length < 2) return `<span class="ops-spark-empty">暂无数据</span>`;
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const step = w / (values.length - 1);
  const pts = values
    .map((v, i) => `${(i * step).toFixed(1)},${(h - ((v - min) / span) * h).toFixed(1)}`)
    .join(" ");
  return `<svg class="ops-spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none"><polyline points="${pts}" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>`;
}

function renderOpsOverview(ov, grouped) {
  const v = (ov.system && ov.system.values) || {};
  const cpu = v.cpu_percent, mem = v.mem_percent, disk = v.disk_percent;
  const memUsed = v.mem_used_mb, memTotal = v.mem_total_mb;
  const diskUsed = v.disk_used_gb, diskTotal = v.disk_total_gb;
  const recv = v.net_recv_mbps, sent = v.net_sent_mbps;
  const today = (ov.traffic && ov.traffic.today) || {};
  const week = (ov.traffic && ov.traffic.last_7d) || {};
  const active = ov.active_runs || 0;

  const cards = [
    card("CPU", `${cpu ?? "—"}%`, pctClass(cpu), sparkline(grouped.cpu_percent)),
    card("内存", `${mem ?? "—"}%`, pctClass(mem),
      `<span class="ops-sub">${memUsed ?? "—"} / ${memTotal ?? "—"} MB</span>${sparkline(grouped.mem_percent)}`),
    card("磁盘", `${disk ?? "—"}%`, pctClass(disk),
      `<span class="ops-sub">${diskUsed ?? "—"} / ${diskTotal ?? "—"} GB</span>${sparkline(grouped.disk_percent)}`),
    card("网络", `${recv ?? "—"} ↓ / ${sent ?? "—"} ↑ Mbps`, "",
      `${sparkline(grouped.net_recv_mbps)}<span class="ops-sub">接收 / 发送</span>`),
    card("活跃任务", `${active}`, "", `<span class="ops-sub">队列 + 运行中</span>`),
    card("今日任务", `${today.total || 0}`, "",
      `<span class="ops-sub">成功 ${today.success || 0} · 失败 ${today.failed || 0} · 均耗 ${today.avg_duration_s || 0}s</span>`),
    card("近 7 天", `${week.total || 0}`, "",
      `<span class="ops-sub">成功 ${week.success || 0} · 失败 ${week.failed || 0} · 均耗 ${week.avg_duration_s || 0}s</span>`),
    card("未恢复告警", `${(ov.alerts && ov.alerts.open && ov.alerts.open.length) || 0}`,
      (ov.alerts && ov.alerts.open && ov.alerts.open.length) ? "warn" : "",
      `<span class="ops-sub">面板内记录，恢复后自动消除</span>`),
  ];
  $("#ops-sys-cards").innerHTML = `<div class="ops-card-grid">${cards.join("")}</div>`;

  renderOpsTraffic(ov.traffic || {});
  renderOpsDaily((ov.traffic && ov.traffic.daily) || []);
  renderOpsAlerts((ov.alerts && ov.alerts.recent) || []);
}

function card(title, value, cls, extra) {
  return `<div class="ops-card ${cls}"><div class="ops-card-title">${title}</div>`
    + `<div class="ops-card-value">${value}</div><div class="ops-card-extra">${extra || ""}</div></div>`;
}

function renderOpsTraffic(traffic) {
  const t = traffic.today || {}, w = traffic.last_7d || {};
  const row = (label, o) => `<div class="ops-kv"><span>${label}</span>`
    + `<b>总 ${o.total || 0}</b><em>成 ${o.success || 0}</em><em class="er">败 ${o.failed || 0}</em>`
    + `<em>运行 ${o.running || 0}</em><em>均耗 ${o.avg_duration_s || 0}s</em></div>`;
  $("#ops-traffic").innerHTML = row("今日", t) + row("近 7 天", w);
}

function renderOpsDaily(daily) {
  const max = Math.max(1, ...daily.map((d) => d.total || 0));
  const bars = daily.map((d) => {
    const h = Math.max(d.total > 0 ? 3 : 0, (d.total / max) * 100);
    const fh = d.total > 0 ? (d.failed / d.total) * h : 0;
    const label = (d.date || "").slice(5); // MM-DD
    return `<div class="ops-bar" title="${d.date}：总 ${d.total}，失败 ${d.failed}">`
      + `<div class="ops-bar-total" style="height:${h}%"><div class="ops-bar-fail" style="height:${fh}%"></div></div>`
      + `<span>${label}</span></div>`;
  }).join("");
  $("#ops-daily").innerHTML = bars;
}

function fmtDuration(seconds) {
  if (seconds == null) return "—";
  if (seconds < 60) return `${seconds}s`;
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  return s ? `${m}m${s}s` : `${m}m`;
}

function renderOpsLatency(data) {
  const p = data.percentiles || {};
  $("#ops-latency-scope").textContent = data.sample_size
    ? `近 7 天 · ${data.sample_size} 个已完成任务`
    : "近 7 天";
  if (!data.sample_size) {
    $("#ops-latency").innerHTML = `<div class="ops-empty">暂无已完成任务，无法计算耗时分布</div>`;
    return;
  }
  const cards = [
    card("P50", fmtDuration(p.p50), "", `<span class="ops-sub">中位耗时</span>`),
    card("P95", fmtDuration(p.p95), p.p95 >= 600 ? "warn" : "", `<span class="ops-sub">95% 任务不超过</span>`),
    card("P99", fmtDuration(p.p99), p.p99 >= 1200 ? "crit" : "", `<span class="ops-sub">99% 任务不超过</span>`),
    card("平均 / 最慢", `${fmtDuration(p.avg)} / ${fmtDuration(p.max)}`, "",
      `<span class="ops-sub">全量均值与最大值</span>`),
  ];
  $("#ops-latency").innerHTML = cards.join("");
}

function renderOpsSlow(slow) {
  const el = $("#ops-slow");
  if (!slow.length) {
    el.innerHTML = `<div class="ops-empty">暂无已完成任务</div>`;
    return;
  }
  const statusText = { success: "成功", failed: "失败", done: "完成" };
  const rows = slow.map((t) => {
    const cls = t.status === "failed" ? "critical" : "";
    return `<tr class="${cls}"><td>${fmtDuration(t.duration_s)}</td>`
      + `<td title="${t.topic}">${t.topic}</td>`
      + `<td>${statusText[t.status] || t.status}</td>`
      + `<td>${t.fetched} / ${t.kept}</td><td>${t.created_at || "—"}</td>`
      + `<td><button class="ghost ops-resolve-btn ops-open-report" data-id="${t.id}">查看</button></td></tr>`;
  }).join("");
  el.innerHTML = `<table class="ops-table"><thead><tr>`
    + `<th>耗时</th><th>主题</th><th>状态</th><th>抓取/保留</th><th>创建时间</th><th>报告</th>`
    + `</tr></thead><tbody>${rows}</tbody></table>`;
  el.querySelectorAll(".ops-open-report").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await loadReport(btn.dataset.id);
        $("#ops-panel").classList.add("hidden");
        if (opsTimer) { clearInterval(opsTimer); opsTimer = null; }
        $("#result-panel").classList.remove("hidden");
      } catch (e) {
        $("#ops-status").textContent = "打开报告失败：" + e.message;
      }
    });
  });
}

function renderOpsPod(data) {
  const ns = $("#ops-pod-ns");
  const el = $("#ops-pod");
  if (!data.available) {
    const reasonMap = {
      not_in_cluster: "当前不在 K8s 集群内（本地开发环境），仅展示应用层指标",
      forbidden: "ServiceAccount 无权限读取 Pod 信息，需在命名空间配置只读 RBAC",
    };
    ns.textContent = "";
    el.innerHTML = `<div class="ops-empty">${reasonMap[data.reason] || ("集群信息不可用：" + data.reason)}</div>`;
    return;
  }
  ns.textContent = `· ${data.namespace || ""}`;
  const pods = data.pods || [];
  if (!pods.length) {
    el.innerHTML = `<div class="ops-empty">命名空间内暂无 Pod</div>`;
    return;
  }
  const rows = pods.map((p) => {
    const ready = p.ready ? "就绪" : "未就绪";
    const readyCls = p.ready ? "" : "warn";
    const usage = data.usage_available
      ? `<td>${p.cpu_milli ?? "—"} m</td><td>${p.mem_mib ?? "—"} MiB</td>`
      : `<td colspan="2" class="ops-sub">用量不可用</td>`;
    return `<tr><td>${p.name}</td><td>${p.phase || "—"}</td>`
      + `<td class="${readyCls}">${ready}</td><td>${p.restarts}</td>`
      + usage + `<td>${p.node || "—"}</td></tr>`;
  }).join("");
  const usageHead = data.usage_available
    ? `<th>CPU</th><th>内存</th>` : `<th colspan="2">资源用量</th>`;
  const note = data.usage_available ? ""
    : `<div class="ops-sub">metrics-server 未安装或不可用，Pod 状态仍可查看</div>`;
  el.innerHTML = `${note}<table class="ops-table"><thead><tr>`
    + `<th>Pod</th><th>状态</th><th>就绪</th><th>重启</th>${usageHead}<th>节点</th></tr></thead>`
    + `<tbody>${rows}</tbody></table>`;
}

function renderOpsAlerts(alerts) {
  const el = $("#ops-alerts");
  if (!alerts.length) {
    el.innerHTML = `<div class="ops-empty">暂无告警记录</div>`;
    return;
  }
  const levelText = { critical: "严重", warn: "警告" };
  const rows = alerts.map((a) => {
    const cls = a.resolved ? "ops-resolved" : a.level;
    const action = a.resolved
      ? `<span class="ops-sub">已恢复</span>`
      : `<button class="ghost ops-resolve-btn" data-id="${a.id}">恢复</button>`;
    return `<tr class="${cls}"><td>${a.ts}</td><td>${levelText[a.level] || a.level}</td>`
      + `<td>${a.source}</td><td>${a.name}</td><td>${a.message}</td><td>${action}</td></tr>`;
  }).join("");
  el.innerHTML = `<table class="ops-table"><thead><tr>`
    + `<th>时间</th><th>级别</th><th>来源</th><th>指标</th><th>消息</th><th>操作</th></tr></thead>`
    + `<tbody>${rows}</tbody></table>`;
  el.querySelectorAll(".ops-resolve-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const res = await apiFetch(`/api/ops/alerts/${btn.dataset.id}/resolve`, { method: "POST" });
        if (!res.ok) throw new Error("HTTP " + res.status);
        refreshOps();
      } catch (e) {
        $("#ops-status").textContent = "恢复告警失败：" + e.message;
      }
    });
  });
}
