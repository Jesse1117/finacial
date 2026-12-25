const state = { maxHoldingDays: "", products: [], page: 1, pageSize: 50, pageCount: 1, total: 0 };
const $ = (id) => document.getElementById(id);
const mobileLayout = $("mobile-layout");
const mobileViewport = window.matchMedia(mobileLayout.media);
const mobilePreviewButton = $("mobile-preview");
let mobilePreviewRequested = false;
let syncTimer = null;
let syncWasRunning = false;
let monitorTimer = null;
let productSearchTimer;
let productRequest;
const seenMonitorAlerts = new Set();
const monitorAlertQueue = [];
let activeMonitorAlert = null;
let detailRequest;
let detailMonitorProduct;

function updateMobilePreview() {
  const active = mobilePreviewRequested && !mobileViewport.matches;
  document.documentElement.classList.toggle("mobile-preview", active);
  mobileLayout.media = active ? "all" : mobileViewport.media;
  mobilePreviewButton.setAttribute("aria-pressed", String(active));
  mobilePreviewButton.textContent = active ? "返回电脑版" : "移动端预览";
}

function formatPercent(value) {
  return value == null ? "-" : `${(value * 100).toFixed(2)}%`;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (char) => ({"&":"&amp;","<":"&lt;",">":"&gt;","'":"&#39;",'"':"&quot;"}[char]));
}

function freshnessLabel(item) {
  if (item.freshness === "fresh") return "已更新";
  if (item.freshness === "stale") return `可能滞后 ${item.freshnessDays} 天`;
  if (item.freshness === "outdated") return `更新较慢 ${item.freshnessDays} 天`;
  return "日期未知";
}

function renderSummary(items) {
  $("total-count").textContent = state.total || items.length;
  const dates = items.map((item) => item.latestNavDate).filter(Boolean).sort();
  $("latest-date").textContent = dates.at(-1) || "-";
  const returns = items.map((item) => item.annualized30d).filter((value) => value != null).sort((a, b) => a - b);
  const middle = returns.length ? returns[Math.floor(returns.length / 2)] : null;
  $("median-return").textContent = formatPercent(middle);
  $("stale-count").textContent = items.filter((item) => item.freshness !== "fresh").length;
}

function renderRows(items) {
  $("result-count").textContent = `${state.total || items.length} 个产品`;
  $("empty").hidden = items.length > 0;
  $("product-rows").innerHTML = items.map((item) => `
    <tr>
      <td><div class="product-name">${escapeHtml(item.name)}</div><div class="product-code">${escapeHtml(item.productCode)}</div></td>
      <td>${escapeHtml(item.issuer)}<div class="subtle">${escapeHtml(item.bank)}</div></td>
      <td><span class="risk-pill">${escapeHtml(item.riskLevel)}</span><span class="subtle">${escapeHtml(item.holdingDays)}天</span></td>
      <td><strong>${item.latestNav?.toFixed(4) ?? "-"}</strong></td>
      <td><span class="return">${formatPercent(item.annualized7d)}</span></td>
      <td><span class="return">${formatPercent(item.annualized30d)}</span></td>
      <td><span>${escapeHtml(item.latestNavDate || "-")}</span><span class="freshness ${escapeHtml(item.freshness)}">${escapeHtml(freshnessLabel(item))}</span></td>
      <td><button class="details-button" data-id="${escapeHtml(item.id)}">查看详情</button></td>
    </tr>`).join("");

  const today = new Intl.DateTimeFormat("sv-SE", {timeZone: "Asia/Shanghai"}).format(new Date());
  $("mobile-product-rows").innerHTML = items.map((item) => {
    const inception = item.inceptionDate;
    const age = /^\d{4}-\d{2}-\d{2}$/.test(inception) ? (Date.parse(today) - Date.parse(inception)) / 86400000 : NaN;
    return `<tr data-id="${escapeHtml(item.id)}">
      <th scope="row"><button type="button" class="mobile-product-name" aria-haspopup="dialog">${escapeHtml(item.name)}</button><span class="product-code">${escapeHtml(item.productCode)}</span></th>
      <td class="mobile-return ${item.annualized7d < 0 ? "negative" : ""}">${formatPercent(item.annualized7d)}</td>
      <td>—</td>
      <td>${escapeHtml(item.latestNavDate || "—")}</td>
      <td>—</td>
      <td class="mobile-return ${item.annualized30d < 0 ? "negative" : ""}">${formatPercent(item.annualized30d)}</td>
      <td>${age >= 0 ? `${age} 天` : "—"}</td>
      <td>${escapeHtml(item.issuer || "—")}</td>
      <td>${item.holdingDays == null ? "—" : `${escapeHtml(item.holdingDays)} 天`}</td>
    </tr>`;
  }).join("");
}

function renderPagination() {
  const pagination = $("pagination");
  const pageCount = state.pageCount;
  pagination.hidden = pageCount <= 1;
  $("prev-page").disabled = state.page <= 1;
  $("next-page").disabled = state.page >= pageCount;
  const start = Math.max(1, Math.min(state.page - 2, pageCount - 4));
  const end = Math.min(pageCount, start + 4);
  $("page-numbers").innerHTML = Array.from({length: end - start + 1}, (_, index) => {
    const page = start + index;
    return `<button class="page-number${page === state.page ? " active" : ""}" data-page="${page}">${page}</button>`;
  }).join("");
  $("page-summary").textContent = `第 ${state.page} / ${pageCount} 页`;
  document.querySelectorAll(".page-number").forEach((button) => button.addEventListener("click", () => {
    loadProducts({page: Number(button.dataset.page), reason: "page"});
  }));
}

function showProductSearchPending(reason, page) {
  const loadingPage = reason === "page";
  const loadingText = loadingPage
    ? `正在加载第 ${page} 页…`
    : reason === "filter"
      ? "正在筛选…"
      : reason === "reset"
        ? "正在恢复全部产品…"
        : "正在加载产品…";
  $("result-count").textContent = loadingText;
  $("table-wrap").setAttribute("aria-busy", "true");
  $("empty").hidden = true;
  if (loadingPage) $("page-summary").textContent = `正在加载第 ${page} 页…`;
  else $("pagination").hidden = true;
}

async function loadProducts({page = state.page, reason = "load"} = {}) {
  clearTimeout(productSearchTimer);
  productRequest?.abort();
  const request = new AbortController();
  productRequest = request;
  showProductSearchPending(reason, page);

  const params = new URLSearchParams();
  const keyword = $("keyword").value.trim();
  const issuer = $("issuer").value;
  const risk = $("risk").value;
  if (keyword) params.set("keyword", keyword);
  if (issuer) params.set("issuer", issuer);
  if (risk) params.set("risk", risk);
  if (state.maxHoldingDays) params.set("maxHoldingDays", state.maxHoldingDays);
  params.set("sort", $("sort").value);
  params.set("page", page);
  params.set("pageSize", state.pageSize);
  try {
    const response = await fetch(`/api/products?${params}`, {signal: request.signal});
    if (request.signal.aborted) return;
    if (response.status === 401) { window.location.replace("/login.html"); return; }
    if (!response.ok) throw new Error("product search failed");
    const payload = await response.json();
    if (request.signal.aborted) return;
    state.products = payload.items;
    state.total = payload.total;
    state.page = payload.page;
    state.pageCount = payload.pageCount;
    renderSummary(payload.items);
    renderRows(payload.items);
    renderPagination();
    if (reason === "page" && (mobileViewport.matches || mobilePreviewRequested)) {
      document.querySelector(".results-head").scrollIntoView({block: "start"});
    }
    $("as-of").textContent = `页面更新 ${new Date(payload.asOf).toLocaleTimeString("zh-CN", {hour:"2-digit", minute:"2-digit"})}`;
  } catch (_) {
    if (!request.signal.aborted) {
      if (reason === "page") {
        renderPagination();
        $("result-count").textContent = `第 ${page} 页加载失败，请重试`;
      } else {
        $("result-count").textContent = reason === "filter" ? "筛选失败，请点击刷新重试" : "加载失败，请点击刷新重试";
      }
    }
  } finally {
    if (!request.signal.aborted) $("table-wrap").setAttribute("aria-busy", "false");
  }
}

function sortHistory(history) {
  return [...(history || [])].sort((a, b) => String(a.date || "").localeCompare(String(b.date || "")));
}

function makeChart(history) {
  if (!history.length) return "<p class='subtle'>暂无历史净值</p>";
  const values = history.map((item) => item.unitNav);
  const min = Math.min(...values), max = Math.max(...values), span = max - min || 1;
  const points = values.map((value, index) => `${(index / Math.max(values.length - 1, 1)) * 100},${168 - ((value - min) / span) * 146}`).join(" ");
  return `<div class="chart"><svg viewBox="0 0 100 180" preserveAspectRatio="none" aria-label="单位净值历史曲线"><line class="grid" x1="0" y1="25" x2="100" y2="25"/><line class="grid" x1="0" y1="95" x2="100" y2="95"/><line class="grid" x1="0" y1="168" x2="100" y2="168"/><polyline points="${points}" vector-effect="non-scaling-stroke"/><path class="chart-hit-area" d="M ${points.replaceAll(" ", " L ")}"/></svg><div class="chart-tooltip" hidden></div></div>`;
}

function setupChartTooltip(history) {
  const chart = document.querySelector(".chart");
  const tooltip = chart?.querySelector(".chart-tooltip");
  const hitArea = chart?.querySelector(".chart-hit-area");
  if (!chart || !tooltip || !hitArea || !history.length) return;
  const show = (event) => {
      const bounds = chart.getBoundingClientRect();
      const ratio = Math.min(Math.max((event.clientX - bounds.left) / bounds.width, 0), 1);
      const index = Math.round(ratio * (history.length - 1));
      const item = history[index];
      tooltip.textContent = `${item.date} · 净值 ${item.unitNav.toFixed(4)}`;
      const x = Math.min(Math.max(event.clientX - bounds.left + 10, 8), bounds.width - tooltip.offsetWidth - 8);
      const y = Math.max(event.clientY - bounds.top - tooltip.offsetHeight - 10, 8);
      tooltip.style.left = `${x}px`;
      tooltip.style.top = `${y}px`;
      tooltip.hidden = false;
  };
  hitArea.addEventListener("mouseenter", show);
  hitArea.addEventListener("mousemove", show);
  hitArea.addEventListener("mouseleave", () => { tooltip.hidden = true; });
}

function filterHistoryByRange(history, range) {
  if (range === "all" || history.length < 2) return history;
  const latest = new Date(`${history.at(-1).date}T00:00:00`);
  const cutoff = new Date(latest);
  cutoff.setDate(cutoff.getDate() - Number(range) + 1);
  return history.filter((item) => new Date(`${item.date}T00:00:00`) >= cutoff);
}

function setupChartRanges(history) {
  const chartHost = $("detail-chart");
  const tabs = document.querySelectorAll(".chart-range-tab");
  const render = (range) => {
    const filtered = filterHistoryByRange(history, range);
    chartHost.innerHTML = makeChart(filtered);
    setupChartTooltip(filtered);
    tabs.forEach((tab) => tab.setAttribute("aria-selected", String(tab.dataset.range === range)));
  };
  tabs.forEach((tab) => tab.addEventListener("click", () => render(tab.dataset.range)));
  render("all");
}

function setupDetailMonitor(item) {
  const form = $("monitor-form");
  form.reset();
  $("monitor-submit").disabled = false;
  $("monitor-submit").textContent = "添加监测";
  $("detail-monitor-status").hidden = true;
  $("detail-monitor-status").textContent = "";
  const supported = item?.issuer === "宁波银行" && Boolean(item.productCode);
  detailMonitorProduct = supported ? item : null;
  $("detail-monitor").hidden = !item;
  form.hidden = !supported;
  const unsupported = $("detail-monitor-unsupported");
  unsupported.hidden = supported || !item;
  if (item && !supported) {
    unsupported.textContent = item.issuer === "宁波银行"
      ? "本产品缺少销售代码，无法添加额度监测。"
      : (item.issuer || "该机构") + "暂未接入可售额度监测。";
  }
}

async function showDetail(id) {
  const request = {};
  detailRequest = request;
  setupDetailMonitor(null);
  $("detail-name").textContent = "正在读取本地净值...";
  $("detail-content").innerHTML = "<div class='detail-body'><p class='subtle'>详情优先读取本地数据库；只有没有历史记录的产品才会访问官网。</p></div>";
  $("detail-dialog").showModal();
  try {
    const response = await fetch(`/api/products/${id}`);
    if (response.status === 401) { window.location.replace("/login.html"); return; }
    if (detailRequest !== request || !$("detail-dialog").open) return;
    if (!response.ok) throw new Error("detail request failed");
    const item = await response.json();
    if (detailRequest !== request || !$("detail-dialog").open) return;
    const statusNote = item.historyStatus === "unavailable"
      ? `<p class="dialog-warning">${item.historyMessage}</p>`
      : `<p class="dialog-source">${item.historyMessage || "已读取净值数据"}</p>`;
  $("detail-name").textContent = item.name;
  const history = sortHistory(item.navHistory);
    const recent = history.slice(-5);
    $("detail-content").innerHTML = `<div class="detail-body"><div class="detail-meta"><div><span>登记编码</span><strong>${item.productCode}</strong></div><div><span>风险等级</span><strong>${item.riskLevel}</strong></div><div><span>最短持有期</span><strong>${item.holdingDays} 天</strong></div><div><span>单位净值</span><strong>${item.latestNav?.toFixed(4) ?? "-"}</strong></div></div><div class="chart-range-tabs" role="tablist" aria-label="净值曲线时间范围"><button class="chart-range-tab" type="button" role="tab" data-range="7" aria-selected="false">最近7天</button><button class="chart-range-tab" type="button" role="tab" data-range="30" aria-selected="false">最近30天</button><button class="chart-range-tab" type="button" role="tab" data-range="all" aria-selected="false">成立以来</button></div><div id="detail-chart">${makeChart(history)}</div><div class="history-list">${recent.map((nav) => `<div><span>${nav.date}</span><strong>${nav.unitNav.toFixed(4)}</strong></div>`).join("")}</div>${statusNote}<p class="dialog-source">来源：${item.source} · 净值日期：${item.latestNavDate} · 采集时间：${item.latestCollectedAt}</p></div>`;
    setupChartRanges(history);
    setupDetailMonitor(item);
  } catch (error) {
    if (detailRequest !== request || !$("detail-dialog").open) return;
    $("detail-name").textContent = "读取失败";
    $("detail-content").innerHTML = "<div class='detail-body'><p class='dialog-warning'>官网暂时无法响应，请稍后重试。列表中的最新净值不受影响。</p></div>";
  }
}

async function loadSources() {
  const response = await fetch("/api/sources");
  if (response.status === 401) { window.location.replace("/login.html"); return; }
  const payload = await response.json();
  const latestRun = payload.runs?.at(-1);
  $("source-list").innerHTML = payload.items.map((source) => `<div class="source-item"><span class="source-status">${source.status === "ready" ? "可同步" : source.status}</span><h3>${source.issuer}</h3><p>${source.mode} · ${source.message}</p></div>`).join("");
  $("foot-source").textContent = latestRun ? `${payload.items.length} 个采集器已配置 · 最近导入 ${latestRun.imported_count} 个产品` : `${payload.items.length} 个采集器已配置`;
}

function monitorTime(value) {
  return value ? new Date(value).toLocaleString("zh-CN", {month:"numeric", day:"numeric", hour:"2-digit", minute:"2-digit"}) : "-";
}

function renderMonitors(items) {
  const list = $("monitor-list");
  if (!items.length) {
    list.innerHTML = "<p class='subtle monitor-empty'>还没有监测项</p>";
    return;
  }
  list.innerHTML = items.map((item) => {
    const quota = item.last_quota == null ? "-" : `${Number(item.last_quota).toFixed(4)} 万元`;
    const status = !item.enabled
      ? "已暂停"
      : item.last_error
        ? `<span class='monitor-error'>查询失败：${escapeHtml(item.last_error)}</span>`
        : item.last_quota != null && Number(item.last_quota) > Number(item.threshold)
          ? "已达到提醒条件"
          : item.last_quota == null ? "等待首次查询" : "监测中";
    const statusClass = item.last_error ? "monitor-warning" : item.enabled ? "monitor-ok" : "subtle";
    return `<div class='monitor-row'>
      <div class='monitor-product'><strong>${escapeHtml(item.product_name || "未命名产品")}</strong><span>${escapeHtml(item.product_code)} · ${escapeHtml(item.issuer)}</span></div>
      <div><span class='monitor-meta'>提醒金额</span><strong>${Number(item.threshold).toFixed(4)} 万元</strong></div>
      <div class='monitor-value'><span class='monitor-meta'>当前可售</span><strong>${quota}</strong></div>
      <div><span class='monitor-meta'>状态</span><strong class='${statusClass}'>${status}</strong></div>
      <div class='monitor-meta'>每 ${item.interval_seconds} 秒查询<br>最近：${monitorTime(item.last_checked_at)}</div>
      <div class='monitor-actions'><button class='monitor-action' data-action='check' data-id='${item.id}'>立即查询</button><button class='monitor-action' data-action='toggle' data-id='${item.id}'>${item.enabled ? "暂停" : "启用"}</button><button class='monitor-action' data-action='delete' data-id='${item.id}'>删除</button></div>
    </div>`;
  }).join("");
  list.querySelectorAll("[data-action='check']").forEach((button) => button.addEventListener("click", () => checkMonitor(button)));
  list.querySelectorAll("[data-action='toggle']").forEach((button) => button.addEventListener("click", () => toggleMonitor(button)));
  list.querySelectorAll("[data-action='delete']").forEach((button) => button.addEventListener("click", () => deleteMonitor(button)));
}

async function loadMonitors() {
  const response = await fetch("/api/monitors");
  if (response.status === 401) { window.location.replace("/login.html"); return; }
  const payload = await response.json();
  renderMonitors(payload.items || []);
}

async function addMonitor(event) {
  event.preventDefault();
  const product = detailMonitorProduct;
  const request = detailRequest;
  const button = $("monitor-submit");
  const status = $("detail-monitor-status");
  if (!product || button.disabled || !$("detail-dialog").open) return;
  button.disabled = true;
  status.hidden = false;
  status.textContent = "正在添加监测…";
  const isCurrentDetail = () => detailRequest === request && $("detail-dialog").open;
  try {
    const response = await fetch("/api/monitors", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        productCode: product.productCode,
        productName: product.name,
        threshold: $("monitor-threshold").value,
        intervalSeconds: $("monitor-interval").value,
      }),
    });
    if (response.status === 401) { window.location.replace("/login.html"); return; }
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "添加监测失败");
    if (isCurrentDetail()) {
      button.textContent = "保存监测设置";
      status.textContent = "监测已保存，可在页面底部的监测列表管理。";
    }
    loadMonitors().catch(() => {});
  } catch (error) {
    if (isCurrentDetail()) status.textContent = error instanceof TypeError ? "无法连接服务，请重试。" : error.message;
  } finally {
    if (isCurrentDetail()) button.disabled = false;
  }
}

async function checkMonitor(button) {
  button.disabled = true;
  try {
    const response = await fetch(`/api/monitors/${button.dataset.id}/check`, {method:"POST"});
    const payload = await response.json();
    if (!response.ok) window.alert(payload.error || "查询失败");
    await loadMonitors();
    await pollMonitorAlerts();
  } finally { button.disabled = false; }
}

async function toggleMonitor(button) {
  const response = await fetch(`/api/monitors/${button.dataset.id}`, {method:"PATCH", headers:{"Content-Type":"application/json"}, body:JSON.stringify({enabled: button.textContent === "启用"})});
  if (response.ok) await loadMonitors();
}

async function deleteMonitor(button) {
  if (!window.confirm("确定删除这个额度监测项吗？")) return;
  const response = await fetch(`/api/monitors/${button.dataset.id}`, {method:"DELETE"});
  if (response.ok) await loadMonitors();
}

function showNextMonitorAlert() {
  if (activeMonitorAlert || !monitorAlertQueue.length) return;
  activeMonitorAlert = monitorAlertQueue.shift();
  $("monitor-alert-message").textContent = activeMonitorAlert.message;
  $("monitor-alert-dialog").showModal();
}

async function pollMonitorAlerts() {
  try {
    const response = await fetch("/api/monitor-alerts");
    if (response.status === 401) { window.location.replace("/login.html"); return; }
    const payload = await response.json();
    for (const alert of payload.items || []) {
      if (!seenMonitorAlerts.has(alert.id)) { seenMonitorAlerts.add(alert.id); monitorAlertQueue.push(alert); }
    }
    showNextMonitorAlert();
  } catch (_) { /* 服务暂时不可用时保留下一轮轮询 */ }
}

function renderSyncStatus(status) {
  const panel = $("sync-status");
  const running = Boolean(status?.running);
  panel.hidden = false;
  if (running) syncWasRunning = true;
  if (!running && syncWasRunning) {
    syncWasRunning = false;
    Promise.all([loadProducts(), loadSources()]).catch(() => {});
  }
  $("sync-latest").disabled = running;
  $("sync-now").disabled = running;
  $("sync-latest").textContent = running && status?.mode === "latest" ? "当前净值更新中" : "只更新当前净值";
  $("sync-now").textContent = running && status?.mode === "full" ? "全量更新中" : "全量更新";
  $("sync-message").textContent = status?.message || "等待更新";
  $("sync-percent").textContent = `${Math.round(status?.percent || 0)}%`;
  $("sync-progress").style.width = `${Math.max(0, Math.min(100, status?.percent || 0))}%`;
  $("sync-detail").textContent = running
    ? status.phase === "history"
      ? `${status.issuer || ""} · 历史补拉 ${status.historyDone || 0} / ${status.historyTargets || 0} 个产品${status.historyPending ? ` · 待处理 ${status.historyPending} 个` : ""} · 已写入 ${status.written || 0} 条`
      : `${status.issuer || ""} · 第 ${status.page || 0} / ${status.pageCount || 0} 页 · 已读取 ${status.productCount || 0} 个产品 · ${status.written ? `已写入 ${status.written} 条` : "分页读取完成后统一写入"}`
    : status?.lastFinishedAt ? `最近完成时间：${status.lastFinishedAt}` : "尚未开始更新";
  if (running && !syncTimer) syncTimer = setInterval(loadSyncStatus, 1500);
  if (!running && syncTimer) { clearInterval(syncTimer); syncTimer = null; }
}

async function loadSyncStatus() {
  try {
    const response = await fetch("/api/sync-status");
    if (response.status === 401) { window.location.replace("/login.html"); return; }
    renderSyncStatus(await response.json());
  } catch (_) { /* 服务重启时忽略一次轮询失败 */ }
}

async function startSync() {
  try {
    const response = await fetch("/api/sync", {method: "POST"});
    if (response.status === 401) { window.location.replace("/login.html"); return; }
    if (!response.ok && response.status !== 409) throw new Error("sync start failed");
    renderSyncStatus({running: true, mode: "full", phase: "latest", message: "正在启动全量更新", percent: 0, page: 0, pageCount: 0, productCount: 0, written: 0, historyDone: 0, historyTargets: 0});
    await loadSyncStatus();
  } catch (_) {
    renderSyncStatus({running: false, lastFinishedAt: new Date().toISOString(), message: "无法启动全量更新，请确认服务和登录状态", percent: 0});
  }
}

async function startLatestSync() {
  try {
    const response = await fetch("/api/sync-latest", {method: "POST"});
    if (response.status === 401) { window.location.replace("/login.html"); return; }
    if (!response.ok && response.status !== 409) throw new Error("latest sync start failed");
    renderSyncStatus({running: true, mode: "latest", phase: "latest", message: "正在启动当前净值更新", percent: 0, page: 0, pageCount: 0, productCount: 0, written: 0});
    await loadSyncStatus();
  } catch (_) {
    renderSyncStatus({running: false, lastFinishedAt: new Date().toISOString(), message: "无法启动当前净值更新，请确认服务和登录状态", percent: 0});
  }
}

function resetPageAndLoad() { loadProducts({page: 1, reason: "filter"}); }

mobilePreviewButton.addEventListener("click", () => {
  mobilePreviewRequested = !mobilePreviewRequested;
  updateMobilePreview();
});
mobileViewport.addEventListener("change", updateMobilePreview);

$("product-rows").addEventListener("click", (event) => {
  const button = event.target.closest(".details-button");
  if (button) showDetail(button.dataset.id);
});
$("mobile-product-rows").addEventListener("click", (event) => {
  const row = event.target.closest("tr[data-id]");
  if (row) showDetail(row.dataset.id);
});

$("keyword").addEventListener("input", () => {
  clearTimeout(productSearchTimer);
  productRequest?.abort();
  showProductSearchPending("filter", 1);
  productSearchTimer = setTimeout(resetPageAndLoad, 180);
});
$("issuer").addEventListener("change", resetPageAndLoad);
$("risk").addEventListener("change", resetPageAndLoad);
$("sort").addEventListener("change", resetPageAndLoad);
$("refresh").addEventListener("click", () => loadProducts());
$("filter-toggle").addEventListener("click", (event) => {
  const button = event.currentTarget;
  const expanded = button.getAttribute("aria-expanded") === "false";
  button.setAttribute("aria-expanded", String(expanded));
  button.textContent = expanded ? "收起筛选" : "更多筛选";
});
$("reset").addEventListener("click", () => {
  $("keyword").value = "";
  $("issuer").value = "";
  $("risk").value = "";
  state.maxHoldingDays = "";
  document.querySelectorAll(".choice").forEach((button) => button.classList.toggle("selected", button.dataset.days === ""));
  loadProducts({page: 1, reason: "reset"});
});
document.querySelectorAll(".choice").forEach((button) => button.addEventListener("click", () => { state.maxHoldingDays = button.dataset.days; document.querySelectorAll(".choice").forEach((candidate) => candidate.classList.toggle("selected", candidate === button)); resetPageAndLoad(); }));
$("prev-page").addEventListener("click", () => { if (state.page > 1) loadProducts({page: state.page - 1, reason: "page"}); });
$("next-page").addEventListener("click", () => { if (state.page < state.pageCount) loadProducts({page: state.page + 1, reason: "page"}); });
$("close-dialog").addEventListener("click", () => $("detail-dialog").close());
$("detail-dialog").addEventListener("click", (event) => { if (event.target === $("detail-dialog")) $("detail-dialog").close(); });
$("sync-now").addEventListener("click", startSync);
$("sync-latest").addEventListener("click", startLatestSync);
$("monitor-form").addEventListener("submit", addMonitor);
$("ack-monitor-alert").addEventListener("click", async () => {
  if (activeMonitorAlert) await fetch(`/api/monitor-alerts/${activeMonitorAlert.id}/ack`, {method:"POST"});
  activeMonitorAlert = null;
  $("monitor-alert-dialog").close();
  showNextMonitorAlert();
});
$("logout").addEventListener("click", async () => {
  await fetch("/api/logout", {method: "POST"});
  window.location.replace("/login.html");
});

loadProducts();
loadSources();
loadSyncStatus();
loadMonitors();
pollMonitorAlerts();
monitorTimer = setInterval(() => { loadMonitors().catch(() => {}); pollMonitorAlerts(); }, 5000);
