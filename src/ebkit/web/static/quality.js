"use strict";

// 全书质量检查面板。独立作用域：只通过 window.proofTools 调用校订器，
// 不读写 proof.js 的内部变量，也不改动 proof.html 里的其它元素。
(() => {
  const $ = selector => document.querySelector(selector);
  const base = `/api/jobs/${encodeURIComponent(decodeURIComponent(location.pathname.split("/")[2]))}/proof`;
  const tools = () => window.proofTools || null;
  const listSize = 100;
  const state = {
    report: null,
    selectedId: null,
    opening: false,
    locating: false,
    loading: false,
    error: null,
    token: 0,
  };
  let dialog, dom = {};
  const lineStatusLabels = {
    pending: "待复核",
    confirmed: "已确认",
    corrected: "已修正",
    ignored: "已忽略",
  };
  const lineStatuses = new Set(Object.keys(lineStatusLabels));

  function lineReviewStatus(item) {
    if (!item?.line_id) return null;
    return lineStatuses.has(item.review_status) ? item.review_status : "pending";
  }

  function isHandled(item, reviewed) {
    if (item.line_id) return lineReviewStatus(item) !== "pending";
    return reviewed.has(item.page);
  }

  const el = (tag, className = "", text = "") => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  };

  function buildPanel() {
    dialog = document.createElement("dialog");
    dialog.id = "quality-dialog";
    dialog.className = "quality-dialog";
    dialog.setAttribute("aria-labelledby", "quality-title");
    dialog.innerHTML = `
      <div class="quality-head">
        <div class="quality-heading">
          <h2 id="quality-title">全书质量检查</h2>
          <span id="quality-meta" class="quality-meta"></span>
        </div>
        <button type="button" class="btn plain square quality-close" id="quality-close" aria-label="关闭质量检查" title="关闭质量检查">×</button>
      </div>
      <div id="quality-summary" class="quality-stats" role="status" aria-live="polite">
        <span class="quality-stat"><strong id="quality-stat-pages">—</strong> 页</span>
        <span class="quality-stat danger"><strong id="quality-stat-anomaly">—</strong> 页有异常</span>
        <span class="quality-stat"><strong id="quality-stat-reviewed">—</strong> 页已核对<span id="quality-stat-reviewed-note" class="quality-sub"></span></span>
        <span class="quality-stat good"><strong id="quality-stat-clean">—</strong> 页未发现异常<span id="quality-stat-clean-note" class="quality-sub"></span></span>
      </div>
      <div id="quality-notices" class="quality-notices" hidden></div>
      <div class="quality-filters" role="group" aria-label="质量异常筛选">
        <label class="quality-field"><span>类型</span><select id="quality-category" aria-label="按异常类型筛选"></select></label>
        <label class="quality-field"><span>风险</span><select id="quality-risk" aria-label="按风险等级筛选">
          <option value="">全部风险</option>
          <option value="high">高风险</option>
          <option value="medium">中风险</option>
          <option value="low">低风险</option>
        </select></label>
        <label class="check quality-only-unreviewed"><input type="checkbox" id="quality-unreviewed">只看未核对</label>
        <button type="button" class="btn plain quality-clear" id="quality-clear">重置筛选</button>
        <span id="quality-count" class="quality-count" role="status" aria-live="polite"></span>
        <select id="quality-window" aria-label="跳转到问题范围" hidden></select>
      </div>
      <div class="quality-body">
        <ul id="quality-list" class="quality-list" aria-label="质量异常列表"></ul>
        <div id="quality-empty" class="quality-empty" hidden></div>
      </div>
      <div class="quality-foot">
        <div class="tools quality-nav">
          <button type="button" class="btn" id="quality-prev">上一项</button>
          <button type="button" class="btn" id="quality-next">下一项</button>
          <button type="button" class="btn primary" id="quality-locate">定位到该区域</button>
        </div>
        <div class="tools quality-links">
          <button type="button" class="btn plain" id="quality-refresh">重新检查</button>
          <a class="btn" id="quality-download-json" href="#" aria-label="下载 JSON 格式质量报告">下载 JSON 报告</a>
          <a class="btn" id="quality-download-md" href="#" aria-label="下载文字格式质量报告">下载文字报告</a>
        </div>
        <p id="quality-announce" class="visually-hidden" role="status" aria-live="polite"></p>
      </div>`;
    document.body.append(dialog);
    dom = {
      meta: $("#quality-meta"),
      pages: $("#quality-stat-pages"),
      anomaly: $("#quality-stat-anomaly"),
      reviewed: $("#quality-stat-reviewed"),
      reviewedNote: $("#quality-stat-reviewed-note"),
      clean: $("#quality-stat-clean"),
      cleanNote: $("#quality-stat-clean-note"),
      notices: $("#quality-notices"),
      category: $("#quality-category"),
      risk: $("#quality-risk"),
      unreviewed: $("#quality-unreviewed"),
      clear: $("#quality-clear"),
      count: $("#quality-count"),
      window: $("#quality-window"),
      list: $("#quality-list"),
      empty: $("#quality-empty"),
      prev: $("#quality-prev"),
      next: $("#quality-next"),
      locate: $("#quality-locate"),
      refresh: $("#quality-refresh"),
      downloadJson: $("#quality-download-json"),
      downloadMd: $("#quality-download-md"),
      close: $("#quality-close"),
      announce: $("#quality-announce"),
    };

    dom.close.addEventListener("click", () => closePanel());
    dom.category.addEventListener("change", () => renderList({ reset: true }));
    dom.risk.addEventListener("change", () => renderList({ reset: true }));
    dom.unreviewed.addEventListener("change", () => renderList({ reset: true }));
    dom.window.onchange = () => {
      state.selectedId = filteredItems()[Number(dom.window.value)]?.id;
      renderList({ focus: true });
    };
    dom.clear.addEventListener("click", () => {
      dom.category.value = "";
      dom.risk.value = "";
      dom.unreviewed.checked = false;
      renderList({ reset: true });
      dom.category.focus();
    });
    dom.prev.addEventListener("click", () => stepItem(-1));
    dom.next.addEventListener("click", () => stepItem(1));
    dom.locate.addEventListener("click", () => locateSelected());
    dom.refresh.addEventListener("click", () => loadReport({ focusOnReady: true }));
    for (const link of [dom.downloadJson, dom.downloadMd]) {
      link.addEventListener("click", event => {
        if (!state.report) { event.preventDefault(); return; }
        // 下载的是当前校订版本的报告；若校订器刚保存新版本，提示先重新检查。
        const current = tools()?.info?.();
        if (current && state.report && current.revision !== state.report.revision) {
          event.preventDefault();
          showNoticeLine("校订版本已变化，请先点击“重新检查”再下载报告。", true);
        }
      });
    }
    dom.list.addEventListener("click", event => {
      const jump = event.target.closest(".quality-jump");
      if (jump) { locate(jump.dataset.id); return; }
      const item = event.target.closest(".quality-item");
      if (item) selectItem(item.dataset.id, { announce: true });
    });
    dom.list.addEventListener("keydown", event => {
      const item = event.target.closest(".quality-item");
      if (!item || event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return;
      const items = filteredItems();
      const index = items.findIndex(row => row.id === item.dataset.id);
      let target = -1;
      if (event.key === "ArrowDown") target = Math.min(items.length - 1, index + 1);
      else if (event.key === "ArrowUp") target = Math.max(0, index - 1);
      else if (event.key === "Home") target = 0;
      else if (event.key === "End") target = items.length - 1;
      if (target < 0 || target === index) return;
      event.preventDefault();
      selectItem(items[target].id, { focus: true, announce: true });
      dom.list.querySelector('[aria-current="true"]')?.closest('.quality-row')?.scrollIntoView({block: 'nearest'});
    });
    dialog.addEventListener("close", () => {
      setUrlQuality(false);
      state.token++;
      state.loading = false;
      state.error = null;
      dom.refresh.disabled = false;
    });
  }

  function setUrlQuality(open) {
    const url = new URL(location.href);
    if (open) url.searchParams.set("quality", "1");
    else url.searchParams.delete("quality");
    const query = url.searchParams.toString();
    history.replaceState(history.state, "", `${url.pathname}${query ? `?${query}` : ""}${url.hash}`);
  }

  function closePanel() {
    // close 事件是异步派发的；先同步清理地址栏，避免定位或关闭后短暂保留 quality=1。
    setUrlQuality(false);
    if (dialog.open) dialog.close();
  }

  function reviewedSet() {
    return new Set((state.report?.reviewed_pages || []).filter(Number.isInteger));
  }

  function filteredItems() {
    const report = state.report;
    if (!report) return [];
    const category = dom.category.value;
    const risk = dom.risk.value;
    const onlyUnreviewed = dom.unreviewed.checked;
    const reviewed = reviewedSet();
    return report.items.filter(item =>
      (!category || item.category === category) &&
      (!risk || item.severity === risk) &&
      (!onlyUnreviewed || !isHandled(item, reviewed)));
  }

  function selectedItem(items = filteredItems()) {
    return items.find(item => item.id === state.selectedId) || null;
  }

  function blockLabel(item) {
    return item?.block_index != null ? `第 ${item.block_index} 块` : (item?.block_id ? "对应块" : "");
  }

  function lineLabel(item) {
    if (!item?.line_id) return "";
    const low = item.evidence?.low_character_count;
    return `第 ${item.line_index || item.line_id} 行` + (low ? ` · ${low} 个低分字符` : "");
  }

  function setDownloads(report) {
    const ready = Boolean(report);
    for (const [node, format] of [[dom.downloadJson, "json"], [dom.downloadMd, "md"]]) {
      node.href = ready ? `${base}/quality/report?format=${format}` : "#";
      if (ready) node.removeAttribute("aria-disabled");
      else node.setAttribute("aria-disabled", "true");
      node.tabIndex = ready ? 0 : -1;
    }
  }

  function rebuildCategories(report) {
    const previous = dom.category.value;
    const options = [];
    if (!report) {
      options.push(new Option("全部类型", ""));
    } else {
      options.push(new Option(`全部类型（${report.summary.items}）`, ""));
      for (const category of report.categories || []) {
        if (category.items > 0) options.push(new Option(`${category.label}（${category.items}）`, category.key));
      }
    }
    dom.category.replaceChildren(...options);
    dom.category.value = options.some(option => option.value === previous) ? previous : "";
  }

  function updateStats(report) {
    const summary = report.summary;
    dom.meta.textContent = `校订版本 v${report.revision} · 共 ${report.total_pages} 页`;
    dom.pages.textContent = String(report.total_pages);
    dom.anomaly.textContent = String(summary.anomaly_pages);
    dom.reviewed.textContent = String(summary.reviewed_pages);
    dom.reviewedNote.textContent = summary.reviewed_anomaly_pages > 0
      ? `（其中 ${summary.reviewed_anomaly_pages} 页仍有异常记录）` : "";
    dom.clean.textContent = String(summary.clean_pages);
    const flagged = new Set(report.items.map(item => item.page));
    const unknownClean = (report.unknown_pages || []).filter(page => !flagged.has(page)).length;
    const notes = [];
    if (summary.clean_pages > 0) notes.push(`已核对 ${summary.clean_reviewed_pages} 页、未核对 ${summary.clean_unreviewed_pages} 页`);
    if (unknownClean > 0) notes.push(`${unknownClean} 页仅完成报告检查`);
    dom.cleanNote.textContent = notes.length ? `（${notes.join("；")}）` : "";
    dom.cleanNote.title = notes.join("；");
  }

  function noticeGroup(title, messages) {
    const box = el("section", "quality-notice-group");
    box.append(el("strong", "", title));
    const list = el("ul");
    for (const message of messages) list.append(el("li", "", message));
    box.append(list);
    return box;
  }

  function renderNotices(report) {
    const nodes = [];
    if (report?.unknowns?.length) {
      const messages = report.unknowns.map(item => {
        let text = item.message || "";
        const pages = Array.isArray(item.pages) ? item.pages : [];
        if (pages.length) {
          const shown = pages.slice(0, 12).join("、") + (pages.length > 12 ? " 等" : "");
          text += `（页码：${shown}）`;
        }
        return text;
      });
      nodes.push(noticeGroup("旧任务或缺失数据（未检查项）", messages));
    }
    if (report?.notices?.length) {
      nodes.push(noticeGroup("全书提示", report.notices));
    }
    if (state.error) nodes.push(noticeGroup("无法读取质量报告", [state.error, "可点击下方“重新检查”重试。"]));
    dom.notices.replaceChildren(...nodes);
    dom.notices.hidden = nodes.length === 0;
    dom.notices.classList.toggle("quality-error", Boolean(state.error));
  }

  function showNoticeLine(message, error = false) {
    const group = noticeGroup(error ? "提示" : "全书提示", [message]);
    group.classList.toggle("quality-inline-error", error);
    dom.notices.append(group);
    dom.notices.hidden = false;
  }

  function renderRow(item, reviewed) {
    const row = el("li", "quality-row");
    row.dataset.id = item.id;
    row.dataset.page = String(item.page);
    if (item.block_id) row.dataset.blockId = item.block_id;
    if (item.line_id) {
      row.dataset.lineId = item.line_id;
      row.dataset.reviewStatus = lineReviewStatus(item);
    }
    const main = el("button", "quality-item");
    main.type = "button";
    main.dataset.id = item.id;
    main.setAttribute("aria-current", item.id === state.selectedId ? "true" : "false");
    const label = blockLabel(item);
    const line = lineLabel(item);
    const where = [`第 ${item.page} 页`, label, line].filter(Boolean).join("，");
    const lineStatus = item.line_id ? `，复核状态：${lineStatusLabels[lineReviewStatus(item)]}` : "";
    main.setAttribute("aria-label",
      `${where}，${item.severity_label}，${item.category_label}：${item.title}。${item.reason}${lineStatus}`);
    const meta = el("span", "quality-item-meta");
    meta.append(
      el("span", `quality-sev quality-sev-${item.severity}`, item.severity_label || item.severity),
      el("span", "quality-cat", item.category_label || item.category),
      el("span", "quality-page", `第 ${item.page} 页`),
    );
    if (item.line_id) {
      const status = lineReviewStatus(item);
      meta.append(el("span", `quality-tag quality-line-tag quality-line-${status}`,
        `识别行：${lineStatusLabels[status]}`));
    } else if (reviewed.has(item.page)) {
      meta.append(el("span", "quality-tag", "已核对"));
    }
    const body = el("span", "quality-item-body");
    body.append(el("strong", "quality-title", item.title || "异常"), el("span", "quality-reason", item.reason || ""));
    if (label || line) body.append(el("span", "quality-block", [label, line].filter(Boolean).join(" · ")));
    main.append(meta, body);
    const jump = el("button", "btn quality-jump", "定位");
    jump.type = "button";
    jump.dataset.id = item.id;
    jump.setAttribute("aria-label", `定位到${where}：${item.title || "异常"}`);
    row.append(main, jump);
    return row;
  }

  function updateNav(items = filteredItems()) {
    const busy = state.loading || state.locating;
    const index = items.findIndex(item => item.id === state.selectedId);
    const selected = index >= 0 ? items[index] : null;
    dom.prev.disabled = busy || index <= 0;
    dom.next.disabled = busy || index < 0 || index >= items.length - 1;
    dom.locate.disabled = busy || !selected;
    dom.refresh.disabled = busy;
    const where = selected
      ? [`第 ${selected.page} 页`, blockLabel(selected), lineLabel(selected)].filter(Boolean).join("，")
      : "";
    dom.locate.setAttribute("aria-label", selected
      ? `定位到${where}` : "定位到所选异常");
  }

  function announceSelected() {
    const items = filteredItems();
    const index = items.findIndex(item => item.id === state.selectedId);
    if (index < 0) { dom.announce.textContent = "当前没有可定位的异常项。"; return; }
    const item = items[index];
    const lineNote = item.line_id ? `，识别行${lineStatusLabels[lineReviewStatus(item)]}` : "";
    dom.announce.textContent = `已选择第 ${index + 1} 项，共 ${items.length} 项：第 ${item.page} 页，${item.category_label}，${item.title}${lineNote}。`;
  }

  function selectItem(id, { focus = false, announce = true } = {}) {
    const items = filteredItems();
    const item = items.find(entry => entry.id === id);
    if (!item) return;
    const changed = state.selectedId !== id;
    state.selectedId = id;
    if (!dom.list.querySelector(`.quality-row[data-id="${CSS.escape(id)}"]`)) {
      renderList({ focus });
      if (announce) announceSelected();
      return;
    }
    for (const row of dom.list.children) {
      const button = row.querySelector(".quality-item");
      const current = row.dataset.id === id;
      button?.setAttribute("aria-current", current ? "true" : "false");
      if (current && focus) button?.focus({ preventScroll: true });
    }
    updateNav(items);
    if ((changed || focus) && announce) announceSelected();
  }

  function stepItem(delta) {
    if (state.loading || state.locating) return;
    const items = filteredItems();
    if (!items.length) return;
    const index = items.findIndex(item => item.id === state.selectedId);
    const target = index < 0 ? (delta > 0 ? 0 : items.length - 1) : Math.min(items.length - 1, Math.max(0, index + delta));
    if (target === index && index >= 0) return;
    const id = items[target].id;
    selectItem(id, { focus: true, announce: true });
    const row = dom.list.querySelector(`.quality-row[data-id="${CSS.escape(id)}"]`);
    row?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }

  function renderList({ reset = false, focus = false } = {}) {
    const report = state.report;
    if (!report) return;
    const items = filteredItems();
    if (reset || !items.some(item => item.id === state.selectedId)) {
      state.selectedId = items[0]?.id || null;
    }
    const reviewed = reviewedSet();
    const offset = Math.max(0, Math.floor(items.findIndex(row => row.id === state.selectedId) / listSize)) * listSize;
    dom.window.hidden = items.length <= listSize;
    dom.window.replaceChildren();
    if (!dom.window.hidden) {
      for (let i = 0; i < items.length; i += listSize) {
        dom.window.add(new Option(`第 ${i + 1}–${Math.min(i + listSize, items.length)} 项`, i));
      }
      dom.window.value = String(offset);
    }
    dom.list.replaceChildren(...items.slice(offset, offset + listSize).map(item => renderRow(item, reviewed)));
    dom.list.scrollTop = 0;
    const total = report.summary.items;
    if (!items.length) {
      dom.empty.hidden = false;
      dom.empty.textContent = total === 0
        ? "全书未发现异常项。"
        : "当前筛选条件下没有异常项。";
    } else {
      dom.empty.hidden = true;
      dom.empty.textContent = "";
    }
    const shownPages = new Set(items.map(item => item.page)).size;
    dom.count.textContent = total === 0
      ? "全书未发现异常项"
      : items.length === total
        ? `共 ${total} 项，涉及 ${shownPages} 页`
        : `显示 ${items.length} / ${total} 项，涉及 ${shownPages} 页`;
    updateNav(items);
    if (focus) {
      const selected = selectedItem(items);
      const row = selected ? dom.list.querySelector(`.quality-row[data-id="${CSS.escape(selected.id)}"]`) : null;
      if (row) {
        row.querySelector(".quality-item")?.focus({ preventScroll: true });
        selectItem(selected.id, { announce: true });
      } else {
        dom.close.focus({ preventScroll: true });
      }
    }
  }

  function renderAll({ focusOnReady = false } = {}) {
    const report = state.report;
    if (!report) return;
    state.loading = false;
    state.error = null;
    updateStats(report);
    rebuildCategories(report);
    renderNotices(report);
    setDownloads(report);
    for (const node of [dom.category, dom.risk, dom.unreviewed, dom.clear]) node.disabled = report.summary.items === 0;
    dom.category.disabled = report.summary.items === 0;
    dom.refresh.disabled = false;
    renderList({ focus: focusOnReady });
  }

  function renderLoading() {
    state.loading = true;
    state.error = null;
    state.report = null;
    state.selectedId = null;
    dom.window.hidden = true;
    dom.meta.textContent = "正在汇总全书…";
    for (const node of [dom.pages, dom.anomaly, dom.reviewed, dom.clean]) node.textContent = "—";
    dom.reviewedNote.textContent = "";
    dom.cleanNote.textContent = "";
    dom.notices.hidden = true;
    dom.notices.replaceChildren();
    dom.list.replaceChildren();
    dom.empty.hidden = true;
    dom.empty.textContent = "";
    dom.count.textContent = "正在检查全书，请稍候…";
    dom.category.replaceChildren(new Option("全部类型", ""));
    dom.category.disabled = true;
    dom.risk.disabled = true;
    dom.unreviewed.disabled = true;
    dom.clear.disabled = true;
    dom.prev.disabled = dom.next.disabled = dom.locate.disabled = dom.refresh.disabled = true;
    setDownloads(null);
  }

  function renderError() {
    state.loading = false;
    state.report = null;
    state.selectedId = null;
    dom.window.hidden = true;
    dom.meta.textContent = "无法读取质量报告";
    for (const node of [dom.pages, dom.anomaly, dom.reviewed, dom.clean]) node.textContent = "—";
    dom.reviewedNote.textContent = "";
    dom.cleanNote.textContent = "";
    dom.list.replaceChildren();
    dom.empty.hidden = true;
    dom.empty.textContent = "";
    dom.count.textContent = "读取失败";
    rebuildCategories(null);
    dom.category.disabled = true;
    dom.risk.disabled = true;
    dom.unreviewed.disabled = true;
    dom.clear.disabled = true;
    dom.prev.disabled = dom.next.disabled = dom.locate.disabled = true;
    dom.refresh.disabled = false;
    setDownloads(null);
    renderNotices(null);
  }

  async function loadReport({ focusOnReady = false } = {}) {
    const api = tools();
    if (!api?.api) return;
    const token = ++state.token;
    state.loading = true;
    state.error = null;
    dom.refresh.disabled = true;
    dom.count.textContent = "正在重新检查全书…";
    updateNav();
    try {
      let data = await api.api("/quality", "GET", undefined, undefined, 300000);
      if (token !== state.token) return;
      const normalize = value => {
        if (!value || typeof value !== "object" || !Array.isArray(value.items) || !value.summary) {
          throw new Error("质量报告格式异常，请重新检查。");
        }
        return value;
      };
      data = normalize(data);
      // 拉取期间草稿可能被保存或恢复：最多重取一次，保证报告与当前版本一致。
      const current = api.info?.();
      if (current && data.revision !== current.revision) {
        const again = normalize(await api.api("/quality", "GET", undefined, undefined, 300000));
        if (token !== state.token) return;
        data = again;
        if (current.revision !== data.revision) {
          const latest = api.info?.();
          if (latest && latest.revision !== data.revision) data = normalize(await api.api("/quality", "GET", undefined, undefined, 300000));
        }
        if (token !== state.token) return;
      }
      state.report = data;
      state.loading = false;
      state.error = null;
      if (!dialog.open) return;  // 用户在请求期间关闭了面板
      renderAll({ focusOnReady });
    } catch (error) {
      if (token !== state.token) return;
      state.loading = false;
      state.error = error?.message || "无法读取质量报告，请稍后重试。";
      if (dialog.open) renderError();
      else tools()?.error?.(state.error);
    }
  }

  async function openPanel() {
    if (state.opening || dialog.open) return;
    const api = tools();
    if (!api?.prepare || !api?.api) {
      (api?.error || console.error)("校订工具尚未就绪，请刷新页面后重试。");
      return;
    }
    state.opening = true;
    try {
      const ok = await api.prepare();
      if (!ok) return;
      renderLoading();
      if (!dialog.open) dialog.showModal();
      setUrlQuality(true);
      await loadReport({ focusOnReady: true });
    } catch (error) {
      if (dialog.open) {
        state.error = error?.message || "质量检查加载失败。";
        renderError();
      } else {
        api.error?.(error?.message || "质量检查加载失败。");
      }
    } finally {
      state.opening = false;
    }
  }

  async function locate(id) {
    const item = state.report?.items.find(entry => entry.id === id);
    const api = tools();
    if (!item || !api?.go || state.locating || state.loading) return;
    state.locating = true;
    updateNav();
    try {
      const ok = await api.prepare();
      if (!ok) return;
      closePanel();
      await api.go(item.page, item.block_id || undefined);
      if (item.line_id && api.page?.() === item.page) {
        window.ebkitLineReview?.open(item.line_id);
      }
    } catch (error) {
      api.error?.(error?.message || "定位失败，请重试。");
    } finally {
      state.locating = false;
      updateNav();
    }
  }

  function locateSelected() {
    if (state.selectedId) locate(state.selectedId);
  }

  window.addEventListener("proof:changed", event => {
    if (!dialog.open || state.locating) return;
    const revision = event?.detail?.revision ?? tools()?.info?.()?.revision;
    if (state.report && revision === state.report.revision) return;
    if (state.loading) return;  // 进行中的请求会在返回后核对版本并重取
    loadReport({ focusOnReady: document.activeElement === document.body || document.activeElement === dom.close });
  });

  function init() {
    buildPanel();
    const button = $("#quality-open");
    if (button) {
      button.addEventListener("click", event => {
        event.preventDefault();
        openPanel();
      });
    }
  }

  init();
})();
