"use strict";

// 全书批量校订面板：只通过 window.proofTools 与校订器交互，不读写 proof.js 内部状态。
(() => {
  const KINDS = { paragraph: "正文", heading: "标题", caption: "图注", code: "代码", list: "列表",
    footnote: "脚注", quote: "引文", figure: "插图", table: "表格", formula: "公式" };
  const SKIP_NAMES = { excluded: "已排除块", edited: "人工校订块", visual: "图表/表格/公式块",
    margin: "页眉页脚/页码块" };
  const MARGIN_ROLES = [["header", "页眉"], ["footer", "页脚"], ["page_number", "页码"]];
  const STALE = /校订稿已更新|重新生成预览|预览已过期/;
  const CONFLICT = /校订稿已更新/;

  let dialog, els, preview = null, selected = new Set(), busy = false;
  const tools = () => window.proofTools;

  function node(tag, className = "", text = "") {
    const item = document.createElement(tag);
    item.className = className;
    item.textContent = text;
    return item;
  }

  function clamp(value, min, max) {
    return Math.min(max, Math.max(min, value));
  }

  const markup = `
    <div class="bar dialog-head batch-head">
      <h2 id="batch-title">全书批量校订</h2>
      <button class="btn square plain" type="button" id="batch-close" aria-label="关闭批量校订"><svg class="icon" aria-hidden="true"><use href="#close"/></svg></button>
    </div>
    <div class="dialog-content batch-content">
      <p class="hint" id="batch-scope"></p>
      <div class="batch-range" role="group" aria-label="页码范围">
        <span>页码范围</span>
        <input id="batch-from" type="number" inputmode="numeric" min="1" step="1" required aria-label="起始页码">
        <span>至</span>
        <input id="batch-to" type="number" inputmode="numeric" min="1" step="1" required aria-label="结束页码">
        <button class="btn plain" type="button" id="batch-current">当前页</button>
        <button class="btn plain" type="button" id="batch-all">全书</button>
      </div>
      <label class="batch-field"><span>操作</span>
        <select id="batch-type">
          <option value="replace">查找替换</option>
          <option value="cjk_spaces">中文空格整理</option>
          <option value="heading_level">标题层级</option>
          <option value="margin">页眉、页脚与页码</option>
        </select>
      </label>
      <div class="batch-group" data-batch-group="replace">
        <label class="batch-field"><span>查找</span><input id="batch-find" type="text" maxlength="500" autocomplete="off" spellcheck="false" placeholder="要查找的文字或正则表达式"></label>
        <label class="batch-field"><span>替换为</span><input id="batch-replace" type="text" maxlength="1000" autocomplete="off" spellcheck="false" placeholder="留空表示删除"></label>
        <div class="tools batch-checks">
          <label class="check"><input type="checkbox" id="batch-regex">使用正则表达式</label>
          <label class="check"><input type="checkbox" id="batch-ignore-case">忽略大小写</label>
        </div>
        <p class="hint" id="batch-regex-hint" hidden>最多 200 个字符，独立进程运行并限时 10 秒；支持普通分组、命名分组与 \\1 引用；行内标记不参与匹配。</p>
      </div>
      <div class="batch-group" data-batch-group="cjk_spaces" hidden>
        <p class="hint">删除汉字与中文标点之间的多余空格（如“中 文”改为“中文”），保留数字、英文两侧空格与行内标记。</p>
      </div>
      <div class="batch-group" data-batch-group="heading_level" hidden>
        <div class="tools batch-inline">
          <label>调整方式 <select id="batch-heading-action">
            <option value="up">提升一级</option>
            <option value="down">降低一级</option>
            <option value="set">设为指定级别</option>
          </select></label>
          <label id="batch-level-field" hidden>目标级别 <select id="batch-heading-level"></select></label>
        </div>
        <p class="hint">只调整标题块层级（1–6 级），不修改文字；已达边界或目标相同的标题会跳过。</p>
      </div>
      <div class="batch-group" data-batch-group="margin" hidden>
        <div class="tools batch-inline">
          <label>处理方式 <select id="batch-margin-action">
            <option value="keep">保留</option>
            <option value="exclude">排除</option>
          </select></label>
          <fieldset class="batch-roles"><legend>类型</legend>
            <label class="check"><input type="checkbox" id="batch-role-header" checked>页眉</label>
            <label class="check"><input type="checkbox" id="batch-role-footer" checked>页脚</label>
            <label class="check"><input type="checkbox" id="batch-role-page_number" checked>页码</label>
          </fieldset>
        </div>
        <p class="hint">只改变是否进入 EPUB；PDF 原页不变，已排除的正文不受影响。</p>
      </div>
      <div class="batch-group" id="batch-protect" data-batch-group="text">
        <div class="tools batch-checks">
          <label class="check"><input type="checkbox" id="batch-include-excluded">同时处理已排除的块（默认跳过）</label>
          <label class="check" id="batch-edited-option"><input type="checkbox" id="batch-include-edited">同时处理已人工校订的块（默认跳过）</label>
        </div>
        <p class="hint">始终保护公式、表格结构、行内公式与上下标标记。</p>
      </div>
      <details class="batch-details">
        <summary>使用说明与限制</summary>
        <ul>
          <li>单次预览最多 500 项；超过时请缩小页码范围分段处理。</li>
          <li>应用前会重新核对草稿版本、范围与所选项目，过期预览不会写入；校验失败时整批不生效。</li>
          <li>修改页会重新进入待校状态；可在“历史”中一次撤回整批，原书与此前导出保留。</li>
          <li>需要按页重新识别？请返回任务页使用“增量转换”选择页码；此面板不调用 OCR 或远程模型。</li>
        </ul>
      </details>
      <section id="batch-result" aria-live="polite" hidden>
        <div class="batch-summary">
          <strong id="batch-summary"></strong>
          <span id="batch-skipped" class="hint"></span>
        </div>
        <p class="hint" id="batch-unavailable" hidden></p>
        <div class="tools batch-select">
          <button class="btn plain" type="button" id="batch-select-all">全选</button>
          <button class="btn plain" type="button" id="batch-select-none">全不选</button>
          <span class="hint" id="batch-selected-count"></span>
        </div>
        <div id="batch-items" class="batch-items" aria-label="逐项差异预览" tabindex="-1"></div>
        <p class="hint" id="batch-empty" hidden></p>
      </section>
    </div>
    <div class="dialog-foot batch-foot">
      <p id="batch-error" class="error" role="alert" hidden></p>
      <div class="batch-foot-row">
        <span class="hint batch-status" id="batch-progress" role="status"></span>
        <div class="tools batch-foot-actions">
          <button class="btn plain" type="button" id="batch-cancel">关闭</button>
          <button class="btn" type="button" id="batch-preview">生成预览</button>
          <button class="btn primary" type="button" id="batch-apply" disabled>应用所选</button>
        </div>
      </div>
    </div>`;

  function formControls() {
    return [...dialog.querySelectorAll(".batch-content input, .batch-content select")];
  }

  function showError(message = "") {
    els.error.hidden = !message;
    els.error.textContent = message;
  }

  function setStatus(message = "", tone = "") {
    els.progress.textContent = message;
    els.progress.className = `hint batch-status${tone ? ` ${tone}` : ""}`;
  }

  function syncVisibility() {
    const type = els.type.value;
    for (const group of dialog.querySelectorAll("[data-batch-group]")) {
      const key = group.dataset.batchGroup;
      if (key === "text") group.hidden = type === "margin";
      else group.hidden = key !== type;
    }
    els.editedOption.hidden = type === "heading_level";
    els.regexHint.hidden = !(type === "replace" && els.regex.checked);
    els.levelField.hidden = !(type === "heading_level" && els.headingAction.value === "set");
  }

  function updateSelection() {
    if (!preview) {
      els.selectedCount.textContent = "";
    } else {
      els.selectedCount.textContent = `已选 ${selected.size} / ${preview.items.length} 项`;
    }
    syncControls();
  }

  function syncControls() {
    for (const control of formControls()) control.disabled = busy || control.hidden;
    els.preview.disabled = busy;
    els.close.disabled = els.cancel.disabled = busy;
    els.apply.disabled = busy || !preview || selected.size === 0;
    els.apply.textContent = preview ? `应用所选（${selected.size} 项）` : "应用所选";
    for (const box of els.items.querySelectorAll("input[type=checkbox]")) box.disabled = busy;
    for (const locate of els.items.querySelectorAll(".batch-locate")) locate.disabled = busy;
    const empty = !preview || preview.items.length === 0;
    els.selectAll.disabled = els.selectNone.disabled = busy || empty;
  }

  function setBusy(value, message) {
    busy = value;
    if (message !== undefined) setStatus(message);
    syncControls();
  }

  function clearPreview() {
    preview = null;
    selected = new Set();
    els.result.hidden = true;
    els.items.replaceChildren();
    els.summary.textContent = "";
    els.skipped.textContent = "";
    els.unavailable.hidden = true;
    els.empty.hidden = true;
    els.error.hidden = true;
    els.error.textContent = "";
    updateSelection();
  }

  function invalidate(message = "设置已更改，请重新生成预览。") {
    if (!preview) return;
    clearPreview();
    setStatus(message);
  }

  function updateScope() {
    const api = tools();
    const info = api?.info?.();
    if (!info) {
      els.scope.textContent = "尚未载入校订稿。";
      return;
    }
    els.from.max = els.to.max = info.total;
    const page = api.page?.() || 1;
    els.scope.textContent = `当前第 ${page} 页 / 共 ${info.total} 页 · 草稿版本 ${info.revision}` +
      ` · 已校订 ${(info.reviewed_pages || []).length} 页`;
  }

  function buildSpec() {
    const api = tools();
    const info = api?.info?.();
    const from = els.from.valueAsNumber, to = els.to.valueAsNumber;
    const fail = (message, focus) => { showError(message); focus?.focus(); return null; };
    if (!Number.isInteger(from) || !Number.isInteger(to) || from < 1 || to < 1) {
      return fail("请填写有效的起止页码（从 1 开始）。", els.from);
    }
    if (from > to) return fail("起始页码不能大于结束页码。", els.from);
    if (info && (from > info.total || to > info.total)) {
      return fail(`页码范围不能超过总页数 ${info.total}。`, els.to);
    }
    const type = els.type.value;
    const body = { type, from, to };
    if (type === "replace") {
      const find = els.find.value;
      if (!find) return fail("请输入要查找的内容。", els.find);
      if (els.replace.value.length > 1000) return fail("替换内容最多 1000 个字符。", els.replace);
      if (els.regex.checked && find.length > 200) {
        return fail("正则表达式最多 200 个字符。", els.find);
      }
      Object.assign(body, { find, replace: els.replace.value, regex: els.regex.checked,
        ignore_case: els.ignoreCase.checked, include_excluded: els.includeExcluded.checked,
        include_edited: els.includeEdited.checked });
    } else if (type === "cjk_spaces") {
      Object.assign(body, { include_excluded: els.includeExcluded.checked,
        include_edited: els.includeEdited.checked });
    } else if (type === "heading_level") {
      body.action = els.headingAction.value;
      if (body.action === "set") body.level = Number(els.headingLevel.value);
      body.include_excluded = els.includeExcluded.checked;
    } else {
      const roles = MARGIN_ROLES.filter(([role]) => els.roles[role].checked).map(([role]) => role);
      if (!roles.length) return fail("请至少选择一种页眉、页脚或页码类型。", els.roles.header);
      body.action = els.marginAction.value;
      body.roles = roles;
    }
    return body;
  }

  function itemNode(item, index) {
    const row = node("div", "batch-item");
    const label = node("label", "batch-item-check");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = selected.has(item.key);
    box.dataset.key = item.key;
    box.disabled = busy;
    box.setAttribute("aria-label", `选择第 ${item.page} 页第 ${index + 1} 项修改`);
    label.append(box);
    const body = node("div", "batch-item-body");
    const head = node("div", "batch-item-head");
    head.append(node("strong", "", `第 ${item.page} 页`),
      node("span", "batch-kind", KINDS[item.block_kind] || "内容"),
      node("span", "batch-count", `命中 ${item.count || 1} 处`));
    const locate = node("button", "btn plain batch-locate", "定位");
    locate.type = "button";
    locate.title = `定位到第 ${item.page} 页的该块`;
    locate.addEventListener("click", () => locateItem(item));
    head.append(locate);
    const diff = node("div", "batch-diff");
    const before = node("div", "batch-line batch-before");
    before.append(node("span", "batch-tag", "原"), node("span", "batch-text", item.before));
    const after = node("div", "batch-line batch-after");
    after.append(node("span", "batch-tag", "新"), node("span", "batch-text", item.after));
    diff.append(before, after);
    body.append(head, diff);
    row.append(label, body);
    return row;
  }

  function renderPreview(data) {
    selected = new Set(data.items.map(item => item.key));
    showError();
    const pageMap = new Map((data.pages || []).map(entry => [entry.page, entry.hits]));
    els.items.replaceChildren();
    let currentPage = null;
    data.items.forEach((item, index) => {
      if (item.page !== currentPage) {
        currentPage = item.page;
        const hits = pageMap.get(item.page) || data.items.filter(entry => entry.page === item.page).length;
        els.items.append(node("div", "batch-page-head", `第 ${item.page} 页 · ${hits} 项`));
      }
      els.items.append(itemNode(item, index));
    });
    els.result.hidden = false;
    const range = data.from === data.to ? `第 ${data.from} 页` : `第 ${data.from}–${data.to} 页`;
    els.summary.textContent = data.total_hits
      ? `${range} · 命中 ${data.total_hits} 项，涉及 ${(data.pages || []).length} 页`
      : `${range} · 未找到可修改的命中项`;
    const skipped = Object.entries(data.skipped || {})
      .filter(([, count]) => count > 0)
      .map(([key, count]) => `${SKIP_NAMES[key] || key} ${count} 个`);
    els.skipped.textContent = skipped.length ? `已跳过：${skipped.join("、")}` : "";
    const unavailable = data.unavailable || [];
    els.unavailable.hidden = !unavailable.length;
    els.unavailable.textContent = unavailable.length
      ? `第 ${unavailable.join("、")} 页尚未载入原始结果，已跳过；请先在任务页打开这些页面。`
      : "";
    els.empty.hidden = data.total_hits > 0;
    els.empty.textContent = data.total_hits ? "" :
      "没有找到可修改的命中项。请调整操作、查找内容或页码范围；若目标块已人工校订或被排除，可勾选对应的处理选项。";
    updateSelection();
    els.result.scrollIntoView({ block: "start" });
  }

  async function locateItem(item) {
    if (busy) return;
    const api = tools();
    if (!api) return;
    dialog.close();
    await api.go(item.page, item.block_id);
  }

  async function recoverConflict(message) {
    const api = tools();
    clearPreview();
    showError(message);
    let reloaded = false;
    try { reloaded = await api.refresh(); } catch { reloaded = false; }
    updateScope();
    if (reloaded) {
      showError(`校订稿已更新，本次批量未写入；已重新载入最新稿（版本 ${api.info()?.revision ?? "?"}），请核对后重新生成预览。`);
    } else {
      showError(`${message} 自动重新载入失败，请关闭面板后重新载入页面。`);
      api.error(message);
    }
  }

  async function runPreview() {
    if (busy || !dialog.open) return;
    const api = tools();
    if (!api) return;
    const body = buildSpec();
    if (!body) return;
    showError();
    setBusy(true, "正在保存并计算预览…");
    try {
      if (!await api.prepare()) return;
      const info = api.info();
      if (!info) throw new Error("校订稿尚未载入。");
      if (body.from > info.total || body.to > info.total) {
        throw new Error(`页码范围不能超过总页数 ${info.total}。`);
      }
      const revision = info.revision;
      const request = { ...body, revision };
      setStatus("正在计算预览…");
      const data = await api.api("/batch/preview", "POST", request, undefined, 180000);
      preview = { ...data, body: request };
      renderPreview(data);
      setStatus(data.total_hits ? `预览已生成 · 版本 ${data.revision}` : "");
      updateScope();
    } catch (error) {
      const message = error?.message || "生成预览失败，请重试。";
      if (CONFLICT.test(message) || STALE.test(message)) {
        await recoverConflict(message);
      } else {
        showError(message);
        setStatus("");
      }
    } finally {
      busy = false;
      syncControls();
    }
  }

  async function runApply() {
    if (busy || !dialog.open || !preview) return;
    const api = tools();
    if (!api) return;
    const active = preview;
    const keys = active.items.filter(item => selected.has(item.key)).map(item => item.key);
    if (!keys.length) {
      showError("请至少勾选一项要应用的修改。");
      return;
    }
    showError();
    setBusy(true, "正在保存当前修改并应用…");
    try {
      if (!await api.prepare()) return;
      const info = api.info();
      if (!info) throw new Error("校订稿尚未载入。");
      if (info.revision !== active.revision) {
        clearPreview();
        setStatus("");
        showError("校订稿已更新，预览已过期；请重新生成预览后再应用。");
        return;
      }
      setStatus(`正在应用所选 ${keys.length} 项修改…`);
      const payload = { ...active.body, revision: active.revision, token: active.token,
        selected: keys };
      const result = await api.api("/batch/apply", "POST", payload, undefined, 300000);
      const batch = result.batch || {};
      const count = batch.items ?? keys.length;
      const pages = batch.pages || [];
      clearPreview();
      showError();
      setStatus(`已应用 ${count} 项修改，版本 ${result.revision}。` +
        (pages.length ? `第 ${pages.join("、")} 页已重新进入待校状态。` : "") +
        "可在“历史”中一次撤回本次批量修改。", "success");
      const refreshed = await api.refresh();
      updateScope();
      if (!refreshed) {
        setStatus(`已应用 ${count} 项修改，版本 ${result.revision}，但页面重新载入失败；请关闭面板后重新载入。`, "error");
      }
    } catch (error) {
      const message = error?.message || "应用批量修改失败，请重试。";
      if (CONFLICT.test(message)) {
        await recoverConflict(message);
      } else if (STALE.test(message)) {
        clearPreview();
        setStatus("");
        showError(message);
      } else {
        showError(message);
        setStatus("");
      }
    } finally {
      busy = false;
      syncControls();
    }
  }

  function selectAll(value) {
    if (!preview || busy) return;
    selected = new Set(value ? preview.items.map(item => item.key) : []);
    for (const box of els.items.querySelectorAll("input[type=checkbox]")) box.checked = value;
    updateSelection();
  }

  async function openDialog() {
    const api = tools();
    if (busy) return;
    if (!api) {
      window.proofTools?.error?.("校订器尚未就绪，请稍后重试。");
      return;
    }
    const info = api.info();
    if (!info) {
      api.error("校订稿尚未载入，请稍后重试。");
      return;
    }
    if (dialog.open) return;
    els.from.max = els.to.max = info.total;
    const from = els.from.value === "" ? 1 : Number(els.from.value);
    const to = els.to.value === "" ? info.total : Number(els.to.value);
    els.from.value = clamp(Number.isFinite(from) ? Math.trunc(from) : 1, 1, info.total);
    els.to.value = clamp(Number.isFinite(to) ? Math.trunc(to) : info.total,
      Number(els.from.value), info.total);
    clearPreview();
    showError();
    setStatus("");
    updateScope();
    syncVisibility();
    syncControls();
    dialog.showModal();
  }

  function init() {
    const opener = document.getElementById("batch-open");
    if (!opener || opener.dataset.batchReady || dialog) return;
    opener.dataset.batchReady = "1";
    dialog = document.createElement("dialog");
    dialog.id = "batch-dialog";
    dialog.setAttribute("aria-labelledby", "batch-title");
    dialog.innerHTML = markup;
    document.body.append(dialog);
    els = {
      dialog, scope: dialog.querySelector("#batch-scope"), from: dialog.querySelector("#batch-from"),
      to: dialog.querySelector("#batch-to"), type: dialog.querySelector("#batch-type"),
      find: dialog.querySelector("#batch-find"), replace: dialog.querySelector("#batch-replace"),
      regex: dialog.querySelector("#batch-regex"), ignoreCase: dialog.querySelector("#batch-ignore-case"),
      regexHint: dialog.querySelector("#batch-regex-hint"),
      headingAction: dialog.querySelector("#batch-heading-action"),
      headingLevel: dialog.querySelector("#batch-heading-level"),
      levelField: dialog.querySelector("#batch-level-field"),
      marginAction: dialog.querySelector("#batch-margin-action"),
      roles: { header: dialog.querySelector("#batch-role-header"),
        footer: dialog.querySelector("#batch-role-footer"),
        page_number: dialog.querySelector("#batch-role-page_number") },
      includeExcluded: dialog.querySelector("#batch-include-excluded"),
      includeEdited: dialog.querySelector("#batch-include-edited"),
      editedOption: dialog.querySelector("#batch-edited-option"),
      progress: dialog.querySelector("#batch-progress"), error: dialog.querySelector("#batch-error"),
      result: dialog.querySelector("#batch-result"), summary: dialog.querySelector("#batch-summary"),
      skipped: dialog.querySelector("#batch-skipped"),
      unavailable: dialog.querySelector("#batch-unavailable"),
      items: dialog.querySelector("#batch-items"), empty: dialog.querySelector("#batch-empty"),
      selectedCount: dialog.querySelector("#batch-selected-count"),
      selectAll: dialog.querySelector("#batch-select-all"),
      selectNone: dialog.querySelector("#batch-select-none"),
      preview: dialog.querySelector("#batch-preview"), apply: dialog.querySelector("#batch-apply"),
      close: dialog.querySelector("#batch-close"), cancel: dialog.querySelector("#batch-cancel"),
      current: dialog.querySelector("#batch-current"), all: dialog.querySelector("#batch-all"),
    };
    for (let level = 1; level <= 6; level += 1) {
      els.headingLevel.add(new Option(`${level} 级`, String(level)));
    }
    els.headingLevel.value = "1";
    opener.addEventListener("click", openDialog);
    els.close.addEventListener("click", () => dialog.close());
    els.cancel.addEventListener("click", () => dialog.close());
    dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
    dialog.addEventListener("close", () => {
      if (busy) return;
      clearPreview();
      showError();
      setStatus("");
    });
    dialog.addEventListener("input", onFormChange);
    dialog.addEventListener("change", onFormChange);
    els.items.addEventListener("change", event => {
      const box = event.target.closest("input[data-key]");
      if (!box || busy) return;
      if (box.checked) selected.add(box.dataset.key);
      else selected.delete(box.dataset.key);
      updateSelection();
    });
    els.selectAll.addEventListener("click", () => selectAll(true));
    els.selectNone.addEventListener("click", () => selectAll(false));
    els.preview.addEventListener("click", () => { runPreview(); });
    els.apply.addEventListener("click", () => { runApply(); });
    els.current.addEventListener("click", () => {
      const page = tools()?.page?.() || 1;
      els.from.value = els.to.value = page;
      invalidate();
    });
    els.all.addEventListener("click", () => {
      const total = tools()?.info?.()?.total || 1;
      els.from.value = 1;
      els.to.value = total;
      invalidate();
    });
    window.addEventListener("proof:changed", () => {
      updateScope();
      if (!dialog.open || busy || !preview) return;
      if (tools()?.info?.()?.revision !== preview.revision) {
        clearPreview();
        setStatus("校订稿已更新，请重新生成预览。");
      }
    });
  }

  function onFormChange(event) {
    if (event.target.closest("#batch-result")) return;
    syncVisibility();
    showError();
    if (preview) {
      clearPreview();
      setStatus("设置已更改，请重新生成预览。");
    }
    syncControls();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init, { once: true });
  else init();
})();
