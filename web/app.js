const state = { sort: null, order: "desc", maxHoldingDays: "", page: 1, pageSize: 50, pageCount: 1, total: 0 };
const $ = (id) => document.getElementById(id);
const mobileLayout = $("mobile-layout");
const mobileViewport = window.matchMedia(mobileLayout.media);
const mobilePreviewButton = $("mobile-preview");
const productCodeMenu = $("product-code-menu");
const productTable = $("table-wrap");
const mobileProductIds = new Set();
let productCodeTrigger;
let productCopyTimer;
let mobilePreviewRequested = false;
let mobileProductList = mobileViewport.matches;
let mobileCanLoadMore = false;
let mobileScrollTop = 0;
let monitorTimer = null;
let productSearchTimer;
let productRequest;
const seenMonitorAlerts = new Set();
const monitorAlertQueue = [];
let activeMonitorAlert = null;
let detailRequest;
let detailMonitorProduct;

function updateMobilePreview() {
  closeProductCodeMenu();
  const active = mobilePreviewRequested && !mobileViewport.matches;
  document.documentElement.classList.toggle("mobile-preview", active);
  mobileLayout.media = active ? "all" : mobileViewport.media;
  mobilePreviewButton.setAttribute("aria-pressed", String(active));
  mobilePreviewButton.textContent = active ? "返回电脑版" : "移动端预览";
  const mobile = active || mobileViewport.matches;
  if (mobile !== mobileProductList) {
    mobileProductList = mobile;
    if (state.sort === (mobile ? "issuer" : "bank")) state.sort = mobile ? "bank" : "issuer";
    loadProducts({page: 1});
  }
}

function formatPercent(value, digits = 2) {
  return value == null ? "-" : `${(value * 100).toFixed(digits)}%`;
}

function dailyIncome(item) {
  if ("incomePerTenThousand" in item) return item.incomePerTenThousand;
  // Existing Windows packages still send the available NAV history.
  const previousDay = new Date(`${item.latestNavDate}T00:00:00Z`);
  if (!Number.isFinite(previousDay.getTime()) || !(item.latestNav > 0)) return null;
  previousDay.setUTCDate(previousDay.getUTCDate() - 1);
  const previousDate = previousDay.toISOString().slice(0, 10);
  const previousNav = item.navHistory?.find((nav) => nav.date === previousDate)?.unitNav;
  return previousNav > 0 ? (item.latestNav - previousNav) / previousNav * 10_000 : null;
}

function formatDailyIncome(income, digits = 2) {
  if (!Number.isFinite(income)) return "—";
  if (Math.abs(income) < 0.5 * 10 ** -digits) return (0).toFixed(digits);
  return `${income > 0 ? "+" : ""}${income.toFixed(digits)}`;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (char) => ({"&":"&amp;","<":"&lt;",">":"&gt;","'":"&#39;",'"':"&quot;"}[char]));
}

function wardBadge(item) {
  return item.bocomTags?.includes("沃德优选")
    ? '<span class="ward-badge" role="img" aria-label="沃德优选" title="沃德优选">沃</span>'
    : "";
}

function closeProductCodeMenu(restoreFocus = false) {
  if (!productCodeTrigger) return;
  const trigger = productCodeTrigger;
  productCodeTrigger = null;
  productCodeMenu.hidden = true;
  trigger.setAttribute("aria-expanded", "false");
  if (restoreFocus) trigger.focus({preventScroll: true});
}

function positionProductCodeMenu() {
  const button = productCodeTrigger.getBoundingClientRect();
  const cell = productCodeTrigger.closest("th").getBoundingClientRect();
  const {clientWidth, clientHeight} = document.documentElement;
  const {offsetWidth, offsetHeight} = productCodeMenu;
  const below = button.bottom + 4;
  const top = below + offsetHeight <= clientHeight - 8 ? below : button.top - offsetHeight - 4;
  productCodeMenu.style.left = `${Math.max(8, Math.min(cell.left, clientWidth - offsetWidth - 8))}px`;
  productCodeMenu.style.top = `${Math.max(8, top)}px`;
}

function toggleProductCodeMenu(trigger) {
  if (trigger === productCodeTrigger) {
    closeProductCodeMenu(true);
    return;
  }
  closeProductCodeMenu();
  productCodeTrigger = trigger;
  $("manual-product-code").hidden = true;
  $("product-code-value").value = trigger.closest("th").querySelector(".product-code").textContent;
  trigger.setAttribute("aria-expanded", "true");
  productCodeMenu.hidden = false;
  positionProductCodeMenu();
  $("copy-product-code").focus({preventScroll: true});
}

async function copyProductCode() {
  const trigger = productCodeTrigger;
  const input = $("product-code-value");
  let copied = false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(input.value);
      copied = true;
    }
  } catch (_) {
    // Try selection-based copying when clipboard access is denied.
  }
  if (trigger !== productCodeTrigger) return;
  if (!copied) {
    $("manual-product-code").hidden = false;
    positionProductCodeMenu();
    input.focus({preventScroll: true});
    input.select();
    try { copied = document.execCommand("copy"); } catch (_) { /* The selected code can be copied manually. */ }
  }
  if (!copied) return;
  closeProductCodeMenu(true);
  const status = $("product-copy-status");
  status.textContent = "已复制产品代码";
  clearTimeout(productCopyTimer);
  productCopyTimer = setTimeout(() => { status.textContent = ""; }, 2500);
}

function freshnessLabel(item) {
  if (item.freshness === "fresh") return "已更新";
  if (item.freshness === "stale") return `可能滞后 ${item.freshnessDays} 天`;
  if (item.freshness === "outdated") return `更新较慢 ${item.freshnessDays} 天`;
  return "日期未知";
}

function renderSummary(items) {
  $("total-count").textContent = state.total || items.length;
  const dates = items.map((item) => item.latestDataDate || item.latestNavDate).filter(Boolean).sort();
  $("latest-date").textContent = dates.at(-1) || "-";
  const returns = items.map((item) => item.annualized30d).filter((value) => value != null).sort((a, b) => a - b);
  const middle = returns.length ? returns[Math.floor(returns.length / 2)] : null;
  $("median-return").textContent = formatPercent(middle);
  $("stale-count").textContent = items.filter((item) => item.freshness !== "fresh").length;
}

function renderRows(items) {
  closeProductCodeMenu();
  $("result-count").textContent = `${state.total || items.length} 个产品`;
  $("empty").hidden = items.length > 0;
  $("product-rows").innerHTML = items.map((item) => `
    <tr>
      <td><div class="product-name-row"><div class="product-name">${escapeHtml(item.name)}</div>${wardBadge(item)}</div><div class="product-code">${escapeHtml(item.productCode)}</div></td>
      <td>${escapeHtml(item.issuer)}<div class="subtle">${escapeHtml(item.bank)}</div></td>
      <td><span class="risk-pill">${escapeHtml(item.riskLevel)}</span></td>
      <td>${item.holdingDays == null ? "—" : `${escapeHtml(item.holdingDays)} 天`}</td>
      <td><strong>${item.latestNav?.toFixed(4) ?? "—"}</strong></td>
      <td>${formatPercent(item.dailyReturn, 4)}</td>
      <td><span class="return">${formatPercent(item.annualized7d)}</span></td>
      <td>${formatDailyIncome(dailyIncome(item), item.shareMetrics ? 4 : 2)}</td>
      <td><span class="return">${formatPercent(item.annualized30d)}</span></td>
      <td><span class="return">${item.annualizedSinceInception == null ? "—" : formatPercent(item.annualizedSinceInception)}</span></td>
      <td><span>${escapeHtml(item.latestDataDate || item.latestNavDate || "-")}</span><span class="freshness ${escapeHtml(item.freshness)}">${escapeHtml(freshnessLabel(item))}</span></td>
      <td><button class="details-button" data-id="${escapeHtml(item.id)}">查看详情</button></td>
    </tr>`).join("");

  mobileProductIds.clear();
  $("mobile-product-rows").replaceChildren();
  appendMobileRows(items);
}

function appendMobileRows(items) {
  const rows = [];
  for (const item of items) {
    if (mobileProductIds.has(item.id)) continue;
    mobileProductIds.add(item.id);
    const income = dailyIncome(item);
    const incomeDigits = item.shareMetrics ? 4 : 2;
    const productCode = escapeHtml(item.productCode);
    const codeMenuButton = productCode ? `<button type="button" class="product-code-toggle" aria-label="产品代码操作" aria-controls="product-code-menu" aria-expanded="false">⋯</button>` : "";
    rows.push(`<tr data-id="${escapeHtml(item.id)}">
      <th scope="row">
        <div class="product-name-row">
          <button type="button" class="mobile-product-name" aria-haspopup="dialog">${escapeHtml(item.name)}</button>
          ${wardBadge(item)}
        </div>
        <div class="mobile-product-actions"><span class="product-code">${productCode}</span>${codeMenuButton}</div>
      </th>
      <td class="mobile-return ${item.annualized7d < 0 ? "negative" : ""}">${formatPercent(item.annualized7d)}</td>
      <td class="${Number.isFinite(income) && Math.abs(income) >= 0.5 * 10 ** -incomeDigits ? `mobile-return${income < 0 ? " negative" : ""}` : ""}">${formatDailyIncome(income, incomeDigits)}</td>
      <td>${escapeHtml(item.latestDataDate || item.latestNavDate || "—")}</td>
      <td class="mobile-return ${item.annualized30d < 0 ? "negative" : ""}">${formatPercent(item.annualized30d)}</td>
      <td class="mobile-return ${item.annualizedSinceInception < 0 ? "negative" : ""}">${item.annualizedSinceInception == null ? "—" : formatPercent(item.annualizedSinceInception)}</td>
      <td>${item.ageDays == null ? "—" : `${item.ageDays} 天`}</td>
      <td>${escapeHtml(item.bank || "—")}</td>
      <td>${item.holdingDays == null ? "—" : `${escapeHtml(item.holdingDays)} 天`}</td>
      <td>${item.latestNav?.toFixed(4) ?? "—"}</td>
      <td class="mobile-return${item.dailyReturn < 0 ? " negative" : ""}">${formatPercent(item.dailyReturn, 4)}</td>
    </tr>`);
  }
  $("mobile-product-rows").insertAdjacentHTML("beforeend", rows.join(""));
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
  mobileCanLoadMore = false;
  setMobileLoadStatus("");
  const loadingPage = reason === "page";
  const loadingText = loadingPage
    ? `正在加载第 ${page} 页…`
    : reason === "filter"
      ? "正在筛选…"
      : reason === "reset"
        ? "正在恢复全部产品…"
        : "正在加载产品…";
  $("result-count").textContent = loadingText;
  $("empty").hidden = true;
  if (loadingPage) $("page-summary").textContent = `正在加载第 ${page} 页…`;
  else $("pagination").hidden = true;
}

function setMobileLoadStatus(message, retry = false) {
  $("mobile-load-footer").hidden = !message;
  $("mobile-load-status").textContent = message;
  $("mobile-load-retry").hidden = !retry;
}

function loadNextMobilePage(retry = false) {
  if (!mobileCanLoadMore || productRequest || !productTable.clientHeight) return;
  if (!retry && (!$("mobile-load-retry").hidden || productTable.scrollHeight - productTable.clientHeight - productTable.scrollTop > 8)) return;
  loadProducts({page: state.page + 1, reason: "append"});
}

function setProductLoading(loading) {
  productTable.setAttribute("aria-busy", String(loading));
  for (const button of sortButtons) button.disabled = loading;
}

async function loadProducts({page = mobileProductList ? 1 : state.page, reason = "load"} = {}) {
  clearTimeout(productSearchTimer);
  productRequest?.abort();
  const request = new AbortController();
  productRequest = request;
  const append = reason === "append";
  setProductLoading(true);
  if (append) setMobileLoadStatus("正在加载...");
  else showProductSearchPending(reason, page);

  const params = new URLSearchParams();
  const keyword = $("keyword").value.trim();
  const issuer = $("issuer").value;
  const risk = $("risk").value;
  if (keyword) params.set("keyword", keyword);
  if (issuer) params.set("issuer", issuer);
  if (risk) params.set("risk", risk);
  if (state.maxHoldingDays) params.set("maxHoldingDays", state.maxHoldingDays);
  if (state.sort) {
    params.set("sort", state.sort);
    params.set("order", state.order);
  }
  params.set("page", page);
  params.set("pageSize", state.pageSize);
  try {
    const response = await fetch(`/api/products?${params}`, {signal: request.signal});
    if (request.signal.aborted) return;
    if (response.status === 401) { window.location.replace("/login.html"); return; }
    if (!response.ok) throw new Error("product search failed");
    const payload = await response.json();
    if (request.signal.aborted) return;
    state.total = payload.total;
    state.page = payload.page;
    state.pageCount = payload.pageCount;
    if (append) {
      const scrollTop = productTable.scrollTop;
      if (payload.page === page) appendMobileRows(payload.items);
      $("result-count").textContent = `${state.total} 个产品`;
      setMobileLoadStatus("");
      productTable.scrollTop = scrollTop;
      mobileScrollTop = productTable.scrollTop;
    } else {
      renderSortHeaders(params.get("sort"), params.get("order"));
      renderSummary(payload.items);
      renderRows(payload.items);
      if (mobileProductList) {
        productTable.scrollTop = 0;
        mobileScrollTop = 0;
      } else {
        renderPagination();
      }
    }
    mobileCanLoadMore = mobileProductList && state.page < state.pageCount;
    $("as-of").textContent = `页面更新 ${new Date(payload.asOf).toLocaleTimeString("zh-CN", {hour:"2-digit", minute:"2-digit"})}`;
  } catch (_) {
    if (!request.signal.aborted) {
      if (append) {
        setMobileLoadStatus("加载失败，请重试", true);
      } else if (reason === "page") {
        renderPagination();
        $("result-count").textContent = `第 ${page} 页加载失败，请重试`;
      } else {
        $("result-count").textContent = reason === "filter" ? "筛选失败，请点击刷新重试" : "加载失败，请点击刷新重试";
      }
    }
  } finally {
    if (productRequest === request && !request.signal.aborted) {
      productRequest = null;
      setProductLoading(false);
    }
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
  $("detail-content").innerHTML = "<div class='detail-body'><p class='subtle'>正在读取产品详情…</p></div>";
  $("detail-dialog").showModal();
  try {
    const response = await fetch(`/api/products/${id}`);
    if (response.status === 401) { window.location.replace("/login.html"); return; }
    if (detailRequest !== request || !$("detail-dialog").open) return;
    if (!response.ok) throw new Error("detail request failed");
    const item = await response.json();
    if (detailRequest !== request || !$("detail-dialog").open) return;
    $("detail-name").textContent = item.name;
    const history = sortHistory(item.navHistory);
    const recent = history.slice(-5);
    const metrics = item.shareMetrics;
    const latestMetrics = metrics ? `
      <div><span>业绩日期</span><strong>${escapeHtml(metrics.date)}</strong></div>
      <div><span>万收</span><strong>${formatDailyIncome(metrics.incomePerTenThousand, 4)}</strong></div>
      <div><span>7日年化</span><strong>${formatPercent(metrics.annualized7d)}</strong></div>` :
      `<div><span>单位净值</span><strong>${item.latestNav?.toFixed(4) ?? "—"}</strong></div>
       ${item.latestCumulativeNav == null ? "" : `<div><span>累计净值</span><strong>${item.latestCumulativeNav.toFixed(4)}</strong></div>`}
       <div><span>日涨跌幅</span><strong>${formatPercent(item.dailyReturn, 4)}</strong></div>
       <div><span>成立以来年化</span><strong>${formatPercent(item.annualizedSinceInception)}</strong></div>`;
    const chart = metrics ? "" : `
      <div class="chart-range-tabs" role="tablist" aria-label="净值曲线时间范围">
        <button class="chart-range-tab" type="button" role="tab" data-range="7" aria-selected="false">最近7天</button>
        <button class="chart-range-tab" type="button" role="tab" data-range="30" aria-selected="false">最近30天</button>
        <button class="chart-range-tab" type="button" role="tab" data-range="all" aria-selected="false">成立以来</button>
      </div>
      <div id="detail-chart"></div>
      <div class="history-list">${recent.map((nav) => `<div><span>${nav.date}</span><strong>${nav.unitNav.toFixed(4)}</strong></div>`).join("")}</div>`;
    $("detail-content").innerHTML = `<div class="detail-body"><div class="detail-meta">
      <div><span>登记编码</span><strong>${escapeHtml(item.productCode)}</strong></div>
      <div><span>风险等级</span><strong>${escapeHtml(item.riskLevel)}</strong></div>
      <div><span>最短持有期</span><strong>${escapeHtml(item.holdingDays)} 天</strong></div>
      ${latestMetrics}
      ${item.bocomTags?.includes("沃德优选") ? "<div><span>交通银行标签</span><strong>沃德优选</strong></div>" : ""}
      </div>${chart}</div>`;
    if (!metrics) setupChartRanges(history);
    setupDetailMonitor(item);
  } catch (error) {
    if (detailRequest !== request || !$("detail-dialog").open) return;
    $("detail-name").textContent = "读取失败";
    $("detail-content").innerHTML = "<div class='detail-body'><p class='dialog-warning'>产品详情暂时无法读取，请稍后重试。</p></div>";
  }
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

const sortButtons = document.querySelectorAll(".sort-button");

function renderSortHeaders(sort, order) {
  for (const button of sortButtons) {
    const header = button.closest("th");
    if (button.dataset.sort === sort) {
      header.setAttribute("aria-sort", order === "asc" ? "ascending" : "descending");
    } else {
      header.removeAttribute("aria-sort");
    }
  }
}

for (const button of sortButtons) {
  button.addEventListener("click", () => {
    if (button.disabled) return;
    const field = button.dataset.sort;
    if (state.sort === field) {
      state.order = state.order === "asc" ? "desc" : "asc";
    } else {
      state.sort = field;
      state.order = ["name", "issuer", "bank", "riskLevel", "holdingDays"].includes(field) ? "asc" : "desc";
    }
    loadProducts({page: 1, reason: "sort"});
  });
}

function resetPageAndLoad(reason = "filter") {
  state.sort = null;
  loadProducts({page: 1, reason});
}

mobilePreviewButton.addEventListener("click", () => {
  mobilePreviewRequested = !mobilePreviewRequested;
  updateMobilePreview();
});
mobileViewport.addEventListener("change", updateMobilePreview);
productTable.addEventListener("scroll", () => {
  const scrollTop = productTable.scrollTop;
  const movedDown = scrollTop > mobileScrollTop;
  mobileScrollTop = scrollTop;
  if (movedDown) loadNextMobilePage();
}, {passive: true});
$("mobile-load-retry").addEventListener("click", () => loadNextMobilePage(true));

$("product-rows").addEventListener("click", (event) => {
  const button = event.target.closest(".details-button");
  if (button) showDetail(button.dataset.id);
});
$("mobile-product-rows").addEventListener("click", (event) => {
  const trigger = event.target.closest(".product-code-toggle");
  if (trigger) {
    toggleProductCodeMenu(trigger);
    return;
  }
  const row = event.target.closest("tr[data-id]");
  if (row) showDetail(row.dataset.id);
});

$("copy-product-code").addEventListener("click", copyProductCode);
document.addEventListener("click", (event) => {
  if (productCodeTrigger && !productCodeMenu.contains(event.target) && !productCodeTrigger.contains(event.target)) {
    closeProductCodeMenu();
  }
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && productCodeTrigger) closeProductCodeMenu(true);
});
window.addEventListener("scroll", () => closeProductCodeMenu(), true);
window.addEventListener("resize", () => closeProductCodeMenu());

$("keyword").addEventListener("input", () => {
  clearTimeout(productSearchTimer);
  productRequest?.abort();
  setProductLoading(true);
  showProductSearchPending("filter", 1);
  productSearchTimer = setTimeout(resetPageAndLoad, 180);
});
$("issuer").addEventListener("change", () => resetPageAndLoad());
$("risk").addEventListener("change", () => resetPageAndLoad());
$("refresh").addEventListener("click", () => loadProducts());
$("filter-toggle").addEventListener("click", (event) => {
  const button = event.currentTarget;
  const expanded = button.getAttribute("aria-expanded") === "false";
  button.setAttribute("aria-expanded", String(expanded));
  button.textContent = expanded ? "收起" : "筛选";
});
$("reset").addEventListener("click", () => {
  $("keyword").value = "";
  $("issuer").value = "";
  $("risk").value = "";
  state.maxHoldingDays = "";
  document.querySelectorAll(".choice").forEach((button) => button.classList.toggle("selected", button.dataset.days === ""));
  resetPageAndLoad("reset");
});
document.querySelectorAll(".choice").forEach((button) => button.addEventListener("click", () => { state.maxHoldingDays = button.dataset.days; document.querySelectorAll(".choice").forEach((candidate) => candidate.classList.toggle("selected", candidate === button)); resetPageAndLoad(); }));
$("prev-page").addEventListener("click", () => { if (state.page > 1) loadProducts({page: state.page - 1, reason: "page"}); });
$("next-page").addEventListener("click", () => { if (state.page < state.pageCount) loadProducts({page: state.page + 1, reason: "page"}); });
$("close-dialog").addEventListener("click", () => $("detail-dialog").close());
$("detail-dialog").addEventListener("click", (event) => { if (event.target === $("detail-dialog")) $("detail-dialog").close(); });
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
loadMonitors();
pollMonitorAlerts();
monitorTimer = setInterval(() => { loadMonitors().catch(() => {}); pollMonitorAlerts(); }, 5000);
