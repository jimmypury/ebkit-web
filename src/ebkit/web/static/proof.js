"use strict";

const $ = selector => document.querySelector(selector);
const desk = $("#desk"), list = $("#blocks"), paper = $("#paper"), scan = $("#scan");
const viewport = $("#viewport"), regions = $("#regions"), selection = $("#selection");
const ident = decodeURIComponent(location.pathname.split("/")[2]);
const base = `/api/jobs/${encodeURIComponent(ident)}/proof`;
const autosaveKey = "ebkit.proof.autosave.v1";
const kinds = { paragraph: "正文", heading: "标题", caption: "图注", code: "代码", list: "列表",
  footnote: "脚注", quote: "引文", figure: "插图", table: "表格", formula: "公式" };
const isImage = block => ["figure", "table", "formula"].includes(block.kind);
const hasTable = block => block.kind === "table" && block.rows?.length;
const clamp = (value, min, max) => Math.min(max, Math.max(min, value));
const number = i => String(i + 1).padStart(2, "0");
const marginNames = { header: "页眉", footer: "页脚", page_number: "页码" };
function marginRole(b) {
  const role = b.margin?.role || b.source;
  return Object.hasOwn(marginNames, role) ? role : null;
}
const label = (i, b) => `${number(i)} ${marginNames[marginRole(b)] || kinds[b.kind]}`;
const tone = b => b.excluded ? "omit-color" : isImage(b) ? "figure-color" : b.kind === "heading" ? "heading-color" : "body-color";
let book, draft, baseline, current = 0, busy = false, conflict = false, zoom = 1;
// Page evidence stays outside editable snapshots, autosave and browser backups.
let pageLines = [];
let drawing = false, drag, typing, retryAction, exporting = false, exportResult;
let autosavePrefs = { enabled: true, delay: 5 }, autosaveTimer = null, autosavePromise = null;
let autosaving = false, autosaveFailure = null, autosaveErrorShown = false, composing = false;
let pendingTimer = null, qualityOpened = false, lastChanged = false;
let backupReceipt = null;
try {
  const saved = JSON.parse(localStorage.getItem(autosaveKey));
  if (typeof saved?.enabled === "boolean" && Number.isInteger(saved.delay) && saved.delay >= 1 && saved.delay <= 60) {
    autosavePrefs = { enabled: saved.enabled, delay: saved.delay };
  }
} catch { /* Restricted storage only affects persistence. */ }
const undoStack = [], redoStack = [], bindings = new Map();
const boxForm = $("#box-form"), boxFields = [...boxForm.querySelectorAll("input")];
const boxNotes = new WeakMap();
const recognition = new Map();
const lookupBlock = id => draft?.blocks.find(b => b.id === id);
const autoOcr = createRegionOcr({
  lookup: lookupBlock, notify: recognitionState, accept: acceptRecognition,
  api: (action, body, signal) => action === "settings" ? api("/api/settings", "GET", undefined, signal) :
    api(`/pages/${draft.page}/${action}`, "POST", body, signal)
});
const newId = () => crypto.randomUUID?.() || Array.from(crypto.getRandomValues(new Uint8Array(16)),
  byte => byte.toString(16).padStart(2, "0")).join("");
const backups = proofBackups.open(ident, newId());

function el(tag, className = "", text = "") {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
}

function button(text, action, icon) {
  const node = el("button", "btn");
  node.type = "button";
  if (icon) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg"), use = document.createElementNS(ns, "use");
    use.setAttribute("href", `#${icon}`);
    svg.setAttribute("class", "icon");
    svg.setAttribute("aria-hidden", "true");
    svg.append(use);
    node.append(svg);
    node.classList.add("plain", "square", `move-${icon}`);
    if (icon === "trash") node.classList.add("remove");
    node.title = text;
    node.setAttribute("aria-label", text);
  } else node.textContent = text;
  node.addEventListener("click", action);
  return node;
}

function select(name, options, value) {
  const node = el("select");
  node.setAttribute("aria-label", name);
  for (const [key, text] of Object.entries(options)) node.add(new Option(text, key));
  node.value = value;
  return node;
}
const levels = { 1: "1 级", 2: "2 级", 3: "3 级", 4: "4 级", 5: "5 级", 6: "6 级" };

function check(text, value, change) {
  const node = el("label", "check"), input = el("input");
  input.type = "checkbox";
  input.checked = !!value;
  input.onchange = () => change(input.checked);
  node.append(input, text);
  return node;
}

function ask(title, reason, accept, discard = false) {
  const modal = $("#confirm");
  $("#question").textContent = title;
  $("#reason").textContent = reason;
  $("#accept").textContent = accept;
  $("#discard").hidden = !discard;
  modal.returnValue = "cancel";
  modal.showModal();
  return new Promise(resolve => modal.addEventListener("close", () => resolve(modal.returnValue), { once: true }));
}

async function api(path = "", method = "GET", data, cancelSignal, timeout) {
  let response;
  const settings = path === "/api/settings";
  const extracting = path.endsWith("/extract");
  try {
    const limit = AbortSignal.timeout(timeout || (extracting ? 165000 : 60000));
    const signal = cancelSignal && AbortSignal.any ? AbortSignal.any([limit, cancelSignal]) : limit;
    response = await fetch(settings ? path : base + path, { method, mode: "same-origin", redirect: "error", cache: "no-store",
      headers: data ? { "X-Ebkit": "1", "Content-Type": "application/json" } : {},
      signal, body: JSON.stringify(data) });
  } catch { throw new Error("连接服务失败或请求超时，请稍后重试。"); }
  const result = await response.json().catch(() => null);
  // Extraction checks the OCR settings revision, independently of the edited book.
  if (response.status === 409 && extracting && data?.mode === "ocr") {
    throw new Error("模型设置已变更。请重新读取 OCR 设置，确认引擎后再试。当前修改已保留。", { cause: "settings" });
  }
  // Exporting another revision can temporarily occupy the worker without invalidating the draft.
  if (response.status === 409 && !cancelSignal && !settings && !extracting && !(path === "/export" && result?.detail?.includes("仍在导出"))) conflict = true;
  if (!response.ok || !result) throw new Error(result?.detail || `服务异常（HTTP ${response.status}）`);
  return result;
}

function showError(message = "", retry) {
  backupReceipt = null;
  if (conflict) {
    message = `${message} 版本冲突，已停止写入。请先复制需要保留的修改，再重新载入。`;
    retry = () => location.reload();
  }
  $("#error").hidden = !message;
  $("#error span").textContent = message;
  $("#retry").textContent = conflict ? "重新载入" : retry ? "重试" : "关闭";
  retryAction = retry;
}
$("#retry").onclick = () => retryAction ? retryAction() : showError();

const dirty = () => !!draft && JSON.stringify(draft) !== baseline;
function update() {
  const changed = dirty();
  if (backupReceipt && backupReceipt.snapshot !== JSON.stringify(draft)) {
    // A successful backup of the failed request says nothing about later edits.
    backupReceipt.node.remove();
    backupReceipt = null;
  }
  const disabled = busy || !draft;
  desk.inert = disabled;
  $("#prev").disabled = disabled || conflict || draft.page <= 1;
  $("#next").disabled = disabled || conflict || draft.page >= book.total;
  $("#page").disabled = disabled || conflict;
  $("#next-pending").disabled = true;
  for (const id of ["metadata", "reviewed", "export"]) $("#" + id).disabled = disabled;
  for (const id of ["history-open", "quality-open", "batch-open", "line-review-open", "preprocess-open"]) {
    $("#" + id).disabled = disabled || conflict;
  }
  $("#save").disabled = disabled || conflict || !changed;
  $("#reset").disabled = conflict;
  $("#undo").disabled = $("#undo-box").disabled = !undoStack.length;
  $("#redo").disabled = !redoStack.length;
  $("#state").classList.toggle("dirty", changed || conflict);
  $("#state").textContent = conflict ? "版本冲突" : busy && !$("#skip-ocr").hidden ? "正在等待识别…" : busy ? "处理中…" : !draft ? "未载入" :
    changed ? (autosaving ? "正在自动保存…" : "有未保存的修改") :
    `已保存 · 版本 ${book.revision}`;
  if (!draft) { lastChanged = false; return; }
  if (!changed && lastChanged && !autosaving) clearPending();
  if (!changed) $("#backup-warning").hidden = true;
  $("#notice-action").disabled = changed || busy || conflict || autosaving;
  lastChanged = changed;
  $("#reviewed").checked = draft.reviewed;
  const name = draft.title || book.name;
  $("#title").textContent = $("#title").title = name;
  document.title = `${name} · 第 ${draft.page} 页校订 · ebkit`;
  const reviewed = new Set(book.reviewed_pages);
  if (draft.reviewed) reviewed.add(draft.page);
  else reviewed.delete(draft.page);
  $("#summary").textContent = `已校订 ${reviewed.size} / ${book.total} 页`;
  let pending = draft.page;
  if (reviewed.size + Number(!draft.reviewed) < book.total) {
    do { pending = pending % book.total + 1; } while (reviewed.has(pending));
  }
  const mathPages = (book.formula_review || []).filter(n => !reviewed.has(n) && n !== draft.page);
  const nextMath = mathPages.find(n => n > draft.page) || mathPages[0];
  if (nextMath) pending = nextMath;
  const jump = $("#next-pending");
  jump.firstChild.textContent = nextMath ? "下一公式待校页" : "下一待校页";
  jump.title = pending === draft.page ? "其余书页均已校订" : `跳至待校订的第 ${pending} 页`;
  jump.disabled = disabled || conflict || pending === draft.page;
  jump.onclick = () => navigate(pending);
  scheduleAutosave();
  queuePending();
}

function notifyChanged() {
  if (book && draft) {
    window.dispatchEvent(new CustomEvent("proof:changed", { detail: { revision: book.revision, page: draft.page } }));
  }
}
function saveAutosavePrefs() {
  try { localStorage.setItem(autosaveKey, JSON.stringify(autosavePrefs)); } catch { /* session only */ }
}
function canAutosave() {
  if (!autosavePrefs.enabled || !draft || !book || busy || conflict || autosaving || exporting) return false;
  if (composing || drag || drawing || !boxForm.hidden) return false;
  if (autoOcr.size || document.querySelector("dialog[open]")) return false;
  if (!dirty()) return false;
  if (autosaveFailure !== null && autosaveFailure === JSON.stringify(draft)) return false;
  return true;
}
function scheduleAutosave() {
  clearTimeout(autosaveTimer);
  autosaveTimer = null;
  if (!canAutosave()) return;
  autosaveTimer = setTimeout(() => { autosaveTimer = null; autosaveNow(); }, autosavePrefs.delay * 1000);
}
function pauseAutosave(message) {
  autosaveFailure = JSON.stringify(draft);
  autosaveErrorShown = true;
  writePending();
  showError(message);
  update();
}
function autosaveNow() {
  clearTimeout(autosaveTimer);
  autosaveTimer = null;
  if (!canAutosave()) return;
  // Keep focus and selection: only pull live textarea values into the draft, never blur or re-render.
  for (const [input, target] of bindings) writeText(input, target);
  const empty = draft.blocks.findIndex(b => !isImage(b) && !b.excluded && !b.text.trim());
  if (empty !== -1) return pauseAutosave(`第 ${empty + 1} 块文字为空，请填写内容、排除或删除该块。`);
  if (formulas(draft) !== formulas(JSON.parse(baseline))) {
    return pauseAutosave("行内公式占位符被改动，请撤销或补回原来的 ⟦公式…⟧ 标记后再保存。");
  }
  if (draft.blocks.some(b => isImage(b) && formulaTokens(b.text).length)) {
    return pauseAutosave("请把行内公式标记放回文字段落，图表说明无法保留行内公式。");
  }
  const snapshot = JSON.stringify(draft);
  if (snapshot === baseline) { update(); return; }
  const body = JSON.parse(snapshot);
  const hadError = autosaveErrorShown;
  writePending();
  autosaving = true;
  autosaveFailure = null;
  autosaveErrorShown = false;
  update();
  autosavePromise = (async () => {
    try {
      const result = await api("", "PUT", {
        revision: book.revision, page: body.page, blocks: body.blocks, reviewed: body.reviewed,
        line_reviews: body.line_reviews,
        title: body.title, author: body.author, toc: body.toc, reason: "自动保存"
      });
      book = result;
      baseline = snapshot;
      if (JSON.stringify(draft) === snapshot) clearPending(); else writePending();
      if (hadError && !conflict) showError();
      notifyChanged();
    } catch (error) {
      autosaveFailure = snapshot;
      autosaveErrorShown = true;
      if (!dirty()) clearPending();
      saveFailure("自动保存", error, () => { autosaveFailure = null; autosaveErrorShown = false; autosaveNow(); });
    } finally {
      autosaving = false;
      autosavePromise = null;
      update();
    }
  })();
  return autosavePromise;
}
function backupWarning(text) {
  $("#backup-warning span").textContent = text;
  $("#backup-warning").hidden = !text;
}
function writePending() {
  clearTimeout(pendingTimer);
  if (!draft || !book || !dirty()) return false;
  const ok = backups.write(book.revision, draft, baseline);
  backupWarning(ok ? "" : "本地备份失败。最新修改仅在当前页面，请保存或下载草稿后再关闭。");
  return ok;
}
function saveFailure(operation, error, retry) {
  showError(`${operation}失败：${error.message}`, retry);
  if (!dirty()) return;
  const node = document.createTextNode(writePending() ? " 本次修改已备份到此浏览器。" : " 本地备份失败，请勿刷新或关闭。");
  $("#error span").append(node);
  backupReceipt = {node, snapshot: JSON.stringify(draft)};
}
function clearPending() {
  clearTimeout(pendingTimer);
  if (draft) backups.clear(draft.page);
  backupWarning("");
}
function queuePending() {
  if (!draft || !book) return;
  clearTimeout(pendingTimer);
  if (!dirty()) return;
  pendingTimer = setTimeout(writePending, 300);
}
function downloadBackup(data) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
  link.download = `校订草稿-第${data.page}页-v${data.revision}.json`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 60000);
}
$("#backup-download").onclick = () => downloadBackup({ revision: book.revision, page: draft.page, draft });
const copies = $("#notice-copies");
let pendingCopies = [];
function hideNotice() {
  $("#notice").hidden = true;
  pendingCopies = [];
  copies.replaceChildren();
}
function describePending() {
  const entry = pendingCopies[copies.selectedIndex];
  if (!entry) return hideNotice();
  const saved = entry.saved;
  const other = draft.page !== saved.page;
  const canLoad = !other && proofBackups.recover(saved, book.revision, JSON.parse(baseline));
  const action = $("#notice-action");
  action.hidden = !other && !canLoad;
  action.textContent = other ? `前往第 ${saved.page} 页` : "载入本地修改";
  action.disabled = dirty() || busy || conflict || autosaving;
  const reason = !other && !canLoad ? "，与当前版本冲突，请先查看副本" : "";
  $("#notice span").textContent = `第 ${saved.page} 页有未同步修改（基于版本 ${saved.revision}）${reason}。`;
  $("#notice").hidden = false;
}
copies.onchange = describePending;
function checkPending() {
  if (!draft || !book) return;
  hideNotice();
  try {
    const current = JSON.parse(baseline);
    pendingCopies = backups.list(draft.page).filter(({saved}) => {
      if (saved.page < 1 || saved.page > book.total) return false;
      const recovered = proofBackups.recover(saved, book.revision, current);
      return !recovered || JSON.stringify(recovered) !== baseline;
    });
  } catch { return; }
  copies.replaceChildren(...pendingCopies.map(({saved}, i) => {
    const when = saved.savedAt ? new Date(saved.savedAt).toLocaleString() : `版本 ${saved.revision}`;
    return new Option(`${i + 1} · 第 ${saved.page} 页 · ${when}`, i);
  }));
  copies.hidden = pendingCopies.length < 2;
  describePending();
}
$("#notice-view").onclick = () => {
  const entry = pendingCopies[copies.selectedIndex];
  if (!entry) return;
  const {saved} = entry;
  $("#backup-title").textContent = `本地副本 · 第 ${saved.page} 页 · 版本 ${saved.revision}`;
  $("#backup-text").value = saved.draft.blocks.flatMap(b => [b.text, b.formula?.latex,
    ...(b.rows || []).map(row => row.map(cell => cell.text).join("\t"))]).filter(Boolean).join("\n\n");
  $("#backup-export").onclick = () => downloadBackup(saved);
  $("#backup-dialog").showModal();
};
$("#notice-dismiss").onclick = async () => {
  const entry = pendingCopies[copies.selectedIndex];
  if (!entry || await ask("丢弃此副本？", `将删除此浏览器中第 ${entry.saved.page} 页的这份本地副本。`, "丢弃") !== "yes") return;
  try {
    if (!backups.remove(entry)) showError("副本已变化，未删除。请重新核对。");
    checkPending();
  } catch { showError("浏览器无法删除本地副本。"); }
};
$("#notice-action").onclick = () => {
  const entry = pendingCopies[copies.selectedIndex];
  if (!entry || dirty() || busy || conflict || autosaving) return;
  const {saved} = entry;
  if (saved.page !== draft.page) return navigate(saved.page);
  try {
    if (!backups.unchanged(entry)) return checkPending();
  } catch { return showError("无法读取本地副本，请先查看或下载。"); }
  const next = proofBackups.recover(saved, book.revision, draft);
  if (!next) return checkPending();
  checkpoint();
  backups.claim(entry);
  draft = {...next, line_reviews: next.line_reviews || {}};
  current = clamp(current, 0, Math.max(0, draft.blocks.length - 1));
  hideNotice();
  render();
  writePending();
};

function install(meta, page, preserveFeedback = false) {
  autoOcr.clear();
  if (!preserveFeedback) recognition.clear();
  book = meta;
  // Keep binary previews and MathML out of snapshots, undo history and PUT requests.
  for (const block of page.blocks) {
    for (const item of [block, ...(block.inline_formulas || [])]) {
      if (!item.formula) continue;
      const { latex, mode, score, status, reason } = item.formula;
      item.formula = { latex, mode, score, status, reason };
    }
  }
  if (page.lines) pageLines = page.lines;
  draft = { page: page.page, blocks: page.blocks, reviewed: !!page.reviewed,
    line_reviews: page.line_reviews || {},
    title: meta.title, author: meta.author, toc: structuredClone(meta.toc) };
  baseline = JSON.stringify(draft);
  // Same-page manual saves keep the local undo/redo branches, like autosave.
  // Page loads, resets and history restores start a fresh editing branch.
  if (!preserveFeedback) {
    undoStack.length = 0;
    redoStack.length = 0;
    lastChanged = false;
  }
  typing = null;
  $("#page").value = page.page;
  $("#page").max = book.total;
  $("#total").textContent = `/ ${book.total}`;
  render();
  notifyChanged();
}

function loadImage() {
  paper.hidden = true;
  $("#image-state").hidden = false;
  $("#image-state span").textContent = "正在载入原页…";
  $("#reload-image").hidden = true;
  boxTools();
  scan.alt = `第 ${draft.page} 页原图`;
  scan.src = `${base}/pages/${draft.page}/image`;
}
scan.onload = () => {
  paper.hidden = false;
  $("#image-state").hidden = true;
  fit();
  boxTools();
};
scan.onerror = () => {
  $("#image-state span").textContent = "原页图像加载失败，仍可校订文字。";
  $("#reload-image").hidden = false;
};
$("#reload-image").onclick = loadImage;

function pageUrl(page) {
  const params = new URLSearchParams(location.search);
  params.set("page", page);
  return `${location.pathname}?${params}`;
}

async function load(page, freshMeta = null) {
  if (busy) return false;
  autoOcr.clear();
  busy = true;
  update();
  showError();
  $("#loading").hidden = false;
  for (const item of document.querySelectorAll("#loading span")) item.hidden = false;
  $("#loading strong").textContent = `正在读取第 ${page} 页…`;
  try {
    const meta = freshMeta || book || await api();
    page = clamp(page, 1, meta.total);
    const content = await api(`/pages/${page}`);
    if (meta.revision !== content.revision) {
      conflict = true;
      throw new Error("书页与书目信息版本不一致。");
    }
    current = Math.max(0, content.blocks.findIndex(b => !b.excluded || !marginRole(b)));
    zoom = 1;
    setDrawing(false);
    install(meta, content);
    list.scrollTop = 0;
    loadImage();
    $("#loading").hidden = true;
    history.replaceState(history.state, "", pageUrl(page));
    checkPending();
    return true;
  } catch (error) {
    $("#loading").hidden = !!draft;
    for (const item of document.querySelectorAll("#loading span")) item.hidden = true;
    $("#loading strong").textContent = "书页加载失败";
    showError(error.message, () => navigate(page));
    return false;
  } finally {
    busy = false;
    update();
  }
}

async function navigate(page) {
  if (busy || conflict || $("#confirm").open) return;
  if (autosaving) await autosavePromise?.catch(() => {});
  if (busy || conflict || $("#confirm").open) return;
  if (draft) {
    $("#page").value = draft.page;
    if (page === draft.page) return;
    if (!boxForm.hidden) {
      if (!precisionValue()) { boxFields[0].focus(); return; }
      finishPrecision(true);
    }
    commit();
    if (dirty()) {
      clearTimeout(autosaveTimer); autosaveTimer = null;
      const answer = await ask("保存修改后换页？", "未保存的书页、书目和目录修改会在换页时丢失。", "保存并换页", true);
      if (answer !== "discard" && (answer !== "yes" || !await save())) { scheduleAutosave(); return; }
      if (answer === "discard") { clearPending(); autosaveFailure = null; }
    }
  }
  await load(page);
}
$("#prev").onclick = () => navigate(draft.page - 1);
$("#next").onclick = () => navigate(draft.page + 1);
$("#pager").onsubmit = event => { event.preventDefault(); navigate($("#page").valueAsNumber); };
$("#page").onchange = event => {
  if (event.target.checkValidity()) navigate(event.target.valueAsNumber);
  else event.target.reportValidity();
};
$("#page").onfocus = event => event.target.select();

// Bind each textarea to its original object, including cells with merged spans.
function checkpoint() {
  undoStack.push({ data: JSON.stringify(draft), index: current });
  if (undoStack.length > 60) undoStack.shift();
  redoStack.length = 0;
  typing = null;
}
function writeText(input, target) {
  if (target.text === input.value) return;
  if (typing !== input) checkpoint();
  typing = input;
  if (target.kind) {
    target.text_edited = true;
    clearRecognition(target);
    boxNotes.delete(target);
    boxTools();
  }
  const tokensChanged = target.kind && formulaTokens(target.text).join("") !== formulaTokens(input.value).join("");
  target.text = input.value;
  if (tokensChanged) {
    alignInlineFormulas();
    draft.blocks.forEach((b, i) => inlineControls(list.children[i], b));
  }
}
function commit() {
  endDrag(true);
  if (!boxForm.hidden) finishPrecision(false);
  if (drawing) setDrawing(false);
  if (document.activeElement instanceof HTMLTextAreaElement) document.activeElement.blur();
  for (const [input, target] of bindings) writeText(input, target);
  typing = null;
}
function change(action, focus = false) {
  commit();
  checkpoint();
  action();
  render();
  reveal(list.children[current]);
  if (focus) list.children[current]?.querySelector("textarea")?.focus({ preventScroll: true });
}
function undo() {
  if (!undoStack.length || busy) return;
  const fromRegion = document.activeElement.closest(".region, .block");
  endDrag(true);
  setDrawing(false);
  if (!conflict && !retryAction) showError();
  const last = undoStack.pop();
  redoStack.push({ data: JSON.stringify(draft), index: current });
  if (redoStack.length > 60) redoStack.shift();
  draft = JSON.parse(last.data);
  for (const id of recognition.keys()) if (!autoOcr.has(id)) recognition.delete(id);
  current = last.index;
  typing = null;
  render();
  reveal(list.children[current]);
  if (fromRegion) (regions.offsetWidth ? regions : list).children[current]?.focus({preventScroll:true});
}
function redo() {
  if (!redoStack.length || busy) return;
  const fromRegion = document.activeElement.closest(".region, .block");
  endDrag(true);
  setDrawing(false);
  if (!conflict && !retryAction) showError();
  const next = redoStack.pop();
  undoStack.push({ data: JSON.stringify(draft), index: current });
  if (undoStack.length > 60) undoStack.shift();
  draft = JSON.parse(next.data);
  for (const id of recognition.keys()) if (!autoOcr.has(id)) recognition.delete(id);
  current = next.index;
  typing = null;
  render();
  reveal(list.children[current]);
  if (fromRegion) (regions.offsetWidth ? regions : list).children[current]?.focus({preventScroll:true});
}
$("#undo").onclick = $("#undo-box").onclick = undo;
$("#redo").onclick = redo;
$("#reviewed").onchange = event => {
  checkpoint();
  draft.reviewed = event.target.checked;
  update();
};

const formulaTokens = text => text.match(/⟦公式\d+⟧/g) || [];
function formulas(data) {
  return data.blocks.flatMap(b => formulaTokens(b.text)).concat(data.removedTokens || []).sort().join("");
}
// Retain detached metadata while a token is being cut and pasted between paragraphs.
function alignInlineFormulas() {
  const items = new Map(draft.blocks.flatMap(b => (b.inline_formulas || []).map(item => [item.token, item])));
  if (!items.size || formulas(draft) !== formulas(JSON.parse(baseline))) return;
  for (const b of draft.blocks) {
    const inline = formulaTokens(b.text).map(token => items.get(token)).filter(Boolean);
    if (inline.length) b.inline_formulas = inline;
    else delete b.inline_formulas;
  }
}
async function save(reset = false) {
  if (busy || conflict || !draft) return false;
  if (autosaving) await autosavePromise?.catch(() => {});
  if (busy || conflict || !draft) return false;
  clearTimeout(autosaveTimer); autosaveTimer = null;
  autosaveFailure = null;
  autosaveErrorShown = false;
  if (!reset && !boxForm.hidden) {
    if (!precisionValue()) { boxFields[0].focus(); return false; }
    finishPrecision(true);
  }
  commit();
  if (reset) autoOcr.clear();
  else if (autoOcr.size) {
    busy = true;
    $("#skip-ocr").hidden = $("#export-skip-ocr").hidden = false;
    if (exportDialog.open) $("#export-message").textContent = `等待 ${autoOcr.size} 个区域识别完成后保存并导出…`;
    update();
    try { await autoOcr.flush(); }
    finally {
      busy = false;
      $("#skip-ocr").hidden = $("#export-skip-ocr").hidden = true;
      update();
    }
  }
  if (!reset && !dirty()) return true;
  const empty = draft.blocks.findIndex(b => !isImage(b) && !b.excluded && !b.text.trim());
  if (!reset && empty !== -1) {
    autosaveFailure = JSON.stringify(draft);
    autosaveErrorShown = true;
    showError(`第 ${empty + 1} 块文字为空，请填写内容、排除或删除该块。`);
    view("editing");
    activate(empty, "editor");
    list.children[empty].querySelector("textarea").focus();
    return false;
  }
  if (!reset && formulas(draft) !== formulas(JSON.parse(baseline))) {
    autosaveFailure = JSON.stringify(draft);
    autosaveErrorShown = true;
    showError("行内公式占位符被改动，请撤销或补回原来的 ⟦公式…⟧ 标记后再保存。");
    update();
    return false;
  }
  if (!reset && draft.blocks.some(b => isImage(b) && formulaTokens(b.text).length)) {
    autosaveFailure = JSON.stringify(draft);
    autosaveErrorShown = true;
    showError("请把行内公式标记放回文字段落，图表说明无法保留行内公式。");
    return false;
  }
  showError();
  writePending();
  busy = true;
  update();
  try {
    const { revision } = book;
    const { title, author, toc, page, blocks, reviewed } = draft;
    const result = reset ? await api("/reset", "POST", { page: draft.page, revision }) :
      await api("", "PUT", { revision, page, blocks, reviewed, line_reviews: draft.line_reviews,
        title, author, toc, reason: "手动保存" });
    for (const [id, state] of recognition) if (state.phase === "done") recognition.delete(id);
    install(result, { page, blocks: result.blocks, line_reviews: result.line_reviews,
      reviewed: result.reviewed_pages.includes(page) }, !reset);
    // Reset only this page. Keep pending book-wide edits in the local draft.
    if (reset) Object.assign(draft, { title, author, toc });
    if (dirty()) writePending(); else clearPending();
    hideNotice();
    return true;
  } catch (error) {
    autosaveFailure = JSON.stringify(draft);
    autosaveErrorShown = true;
    saveFailure("保存", error);
    return false;
  } finally {
    busy = false;
    update();
  }
}
$("#save").onclick = () => save();
$("#skip-ocr").onclick = $("#export-skip-ocr").onclick = () => autoOcr.clear();
$("#reset").onclick = async () => {
  commit();
  const reason = "将立即恢复本页的原始识别结果，清除本页校订。书目和目录修改会保留。";
  if (await ask("恢复本页？", reason, "确认恢复") === "yes") await save(true);
};

function resizeText(input) {
  if (!input.clientWidth) return;
  input.style.height = "auto";
  input.style.height = `${input.scrollHeight + 1}px`;
}
function field(target, name, css = "") {
  const input = el("textarea", css);
  input.rows = 1;
  input.spellcheck = false;
  input.setAttribute("aria-label", name);
  input.value = target.text;
  bindings.set(input, target);
  input.oninput = () => {
    writeText(input, target);
    resizeText(input);
    update();
  };
  input.onblur = () => { typing = null; };
  return input;
}
function createBlock(kind, box) {
  return { id: newId(), kind, text: "", box, level: 1, excluded: false, break_before: true };
}
function insert(block, focus = !isImage(block)) {
  change(() => {
    current = Math.min(current + 1, draft.blocks.length);
    draft.blocks.splice(current, 0, block);
  }, focus);
}
$("#add").onclick = () => {
  const b = draft.blocks[current];
  const y = Math.min(940, b ? b.box[3] + 5 : 100);
  insert(createBlock("paragraph", [80, y, 920, y + 45]));
};
function moveButtons(i, length, move, remove) {
  const up = button("上移", () => move(i - 1), "up"), down = button("下移", () => move(i + 1), "down");
  up.disabled = i === 0;
  down.disabled = i === length - 1;
  return [up, down, button("删除", remove, "trash")];
}
function removeBlock(block, fromKeyboard = false) {
  const i = draft.blocks.indexOf(block);
  if (i < 0 || busy || conflict) return;
  clearRecognition(block);
  change(() => {
    // Removing a complete region is intentional. Edits that break a token inside
    // a retained paragraph must still be rejected when saving.
    const tokens = formulaTokens(block.text);
    if (tokens.length) draft.removedTokens = [...(draft.removedTokens || []), ...tokens];
    draft.blocks.splice(i, 1);
    current = Math.min(i, Math.max(0, draft.blocks.length - 1));
  });
  if (fromKeyboard) {
    const next = regions.offsetWidth ? regions.children[current] : list.children[current];
    next?.focus({preventScroll: true});
    reveal(next);
  }
}

const recognitionKey = b => JSON.stringify([b.kind, b.box, b.text]);
function clearRecognition(block) {
  autoOcr.cancel(block.id);
  if (recognition.has(block.id)) recognitionState(block.id, null);
}
function recognitionState(id, state) {
  const block = lookupBlock(id);
  if (state && block) recognition.set(id, {...state, key: recognitionKey(block)});
  else recognition.delete(id);
  if (!block) return;
  const index = draft.blocks.indexOf(block), card = list.children[index];
  regions.children[index]?.toggleAttribute("data-pending", ["reading", "waiting"].includes(state?.phase));
  if (card) renderRecognition(card, block);
  if (index === current && !drag) boxTools();
}
function renderRecognition(card, block) {
  card.querySelector(".recognition")?.remove();
  const state = recognition.get(block.id);
  if (!state) return;
  const pane = el("div", "recognition"), bar = el("div", "tools");
  const status = el("span", "", state.message);
  status.setAttribute("role", "status");
  pane.dataset.phase = state.phase;
  bar.append(status);
  pane.append(bar);
  const dismiss = () => clearRecognition(block);
  if (state.candidate) {
    const marked = /⟦(?:公式|上标|下标)/.test(block.text);
    const apply = button(marked ? "插入下方" : isImage(block) ? "用作说明" : "采用新文字", () => {
      if (busy || conflict || block.excluded || lookupBlock(block.id) !== block ||
          recognition.get(block.id) !== state || state.key !== recognitionKey(block)) return;
      dismiss();
      current = draft.blocks.indexOf(block);
      if (marked) insert({...createBlock("paragraph", [...block.box]), text: state.candidate, text_edited: true});
      else change(() => { block.text = state.candidate; block.text_edited = true; });
    });
    bar.append(apply);
    pane.append(el("pre", "", state.candidate));
  }
  if (state.phase === "error" && autoOcr.enabled) {
    bar.append(button("重试", () => autoOcr.schedule(block, true)));
  }
  bar.append(button(["waiting", "reading"].includes(state.phase) ? "取消识别" : state.candidate ? "保留原文" : "关闭", dismiss));
  card.append(pane);
}
function acceptRecognition(b, result, engine) {
  const index = draft.blocks.indexOf(b), card = list.children[index];
  if (!card || conflict) return;
  if (b.kind === "formula") {
    if (!result.latex || result.latex.length > 2000 || !["review", "verified"].includes(result.status)) {
      recognitionState(b.id, {phase:"error", message: result.reason || "公式未识别，请调整区域或手工校订。"});
      return;
    }
    const {latex, status, score, reason} = result;
    checkpoint();
    b.formula = {latex, status, score, reason, mode: "auto"};
    card.querySelector(".formula-info")?.replaceWith(formulaControls(b));
    recognitionState(b.id, {phase:"done", message:"已按新选框识别公式，请核对 LaTeX。"});
    update();
    return;
  }
  const text = result.text?.trim();
  if (!text || /⟦(?:公式|上标|下标)/.test(text)) {
    recognitionState(b.id, {phase:"error", message:`${engine} 未返回可用文字，已保留原内容。`});
    return;
  }
  const input = card.querySelector(":scope > textarea");
  const note = result.warning ? ` ${result.warning}` : "";
  if (text === b.text) {
    recognitionState(b.id, {phase:"done", message:`${engine} 已识别，文字未变化。${note}`});
  } else if (b.text || input.value || b.text_edited || isImage(b) || result.needs_review ||
             result.warning || input === document.activeElement) {
    // A crop may use a different engine or contain different lines after a resize.
    // Only an untouched empty text box may be filled without explicit approval.
    recognitionState(b.id, {phase:"review", message:`${engine} 候选，待确认。${note}`, candidate:text});
  } else {
    checkpoint();
    b.text = input.value = text;
    b.text_edited = false;
    resizeText(input);
    const preview = card.querySelector(".margin-preview");
    if (preview) preview.textContent = text;
    recognitionState(b.id, {phase:"done", message:`${engine} 已更新文字，可撤销。${note}`});
    update();
  }
}

function locateMargin(i) {
  $("#boxes").checked = true;
  setDrawing(false);
  activate(i, "editor");
  reveal(list.children[i]);
}
function marginTools() {
  const items = draft.blocks.filter(marginRole);
  $("#margin-tools").hidden = !items.length;
  if (!items.length) return;
  const excluded = items.filter(b => b.excluded).length;
  const names = [...new Set(items.map(b => marginNames[marginRole(b)]))].join("、");
  $("#margin-count").textContent = `${names} · 已排除 ${excluded}/${items.length}`;
  const next = $("#margin-next"), keep = $("#margin-keep"), omit = $("#margin-exclude");
  next.title = `依次定位本页的${names}`;
  next.setAttribute("aria-label", next.title);
  next.onclick = () => {
    const index = items.indexOf(draft.blocks[current]);
    locateMargin(draft.blocks.indexOf(items[(index + 1) % items.length]));
  };
  keep.disabled = !excluded;
  omit.disabled = excluded === items.length;
  function setExcluded(value) {
    change(() => { for (const b of items) b.excluded = value; });
    (value ? keep : omit).focus({ preventScroll: true });
  }
  keep.onclick = () => setExcluded(false);
  omit.onclick = () => setExcluded(true);
}
function marginInfo(b, i) {
  const info = el("div", "tools margin-info"), meta = b.margin;
  const details = [];
  if (meta?.side) details.push(meta.side === "top" ? "页顶" : "页底");
  if (Number.isFinite(meta?.printed)) details.push(`印刷页码 ${meta.printed}`);
  if (meta?.reason) details.push(meta.reason);
  if (meta?.hits > 0) details.push(`出现于 ${meta.hits} 页`);
  const reason = el("p", "margin-reason", details.join(" · "));
  reason.hidden = !details.length;
  const locate = button("", () => locateMargin(i));
  locate.classList.add("plain", "margin-locate");
  locate.title = `定位${label(i, b)}${details.length ? " · " + reason.textContent : ""}`;
  locate.setAttribute("aria-label", `定位${label(i, b)}`);
  if (details.length) {
    reason.id = `margin-reason-${i}`;
    locate.setAttribute("aria-describedby", reason.id);
  }
  locate.append(el("strong", "", label(i, b)), el("span", "margin-preview", b.text || kinds[b.kind]));
  const action = b.excluded ? "保留" : "排除";
  const toggle = button(action, () => {
    change(() => { b.excluded = !b.excluded; });
    list.children[i].querySelector(".margin-toggle").focus({ preventScroll: true });
  });
  toggle.classList.add("margin-toggle");
  toggle.setAttribute("aria-label", `${action}${label(i, b)}`);
  toggle.title = b.excluded ? "在 EPUB 中保留此项" : "仅从 EPUB 排除，PDF 保留原页";
  info.append(locate, el("span", "margin-state", b.excluded ? "已排除" : "已保留"), toggle);
  return [info, reason];
}
function makeBlock(b, i) {
  const card = el("article", `block ${tone(b)}`);
  card.setAttribute("aria-label", label(i, b));
  card.tabIndex = -1;
  card.setAttribute("aria-keyshortcuts", "Delete");
  const role = marginRole(b);
  if (role) {
    card.dataset.margin = role;
    card.append(...marginInfo(b, i));
  }
  const top = el("div", "tools");
  const kind = select(`第 ${i + 1} 块类型`, kinds, b.kind);
  kind.className = "kind";
  kind.onchange = () => {
    if (kind.value === b.kind) return;
    change(() => {
      current = i;
      boxNotes.delete(b);
      b.kind = kind.value;
      if (b.kind !== "formula") delete b.formula;
      if (b.kind === "heading") b.level ||= 1;
    });
    autoOcr.schedule(b);
    list.children[i].focus({preventScroll: true});
  };
  if (!role) top.append(el("span", "index", number(i)));
  top.append(kind);
  if (b.kind === "heading") {
    const level = select("标题级别", levels, b.level);
    level.onchange = () => change(() => { b.level = Number(level.value); });
    top.append(level);
  }
  if (!role) {
    const exclude = check("排除", b.excluded, value => change(() => { b.excluded = value; }));
    exclude.classList.add("exclude");
    top.append(exclude);
  }
  top.append(...moveButtons(i, draft.blocks.length, dest => change(() => {
    draft.blocks.splice(i, 1);
    draft.blocks.splice(dest, 0, b);
    current = dest;
  }), () => removeBlock(b)));
  top.querySelector(".remove").title = "删除选区 (Delete)";
  card.append(top);
  if (b.kind === "table") {
    const info = el("div", "tools table-info");
    const openTable = button("编辑表格", () => window.ebkitTableEditor.open(b.id));
    openTable.classList.add("table-open");
    openTable.setAttribute("aria-haspopup", "dialog");
    info.append(openTable);
    card.append(info);
  }
  if (hasTable(b)) {
    const info = card.querySelector(".table-info");
    info.append(button("改用区域图", () => change(() => {
      b.rows = [];
      delete b.grid;
      delete b.continue_table;
    })));
    if (draft.page > 1 && (b.continue_table || !draft.blocks.slice(0, i).some(x => !x.excluded))) {
      const join = check("EPUB 接续上页表格", b.continue_table, value => change(() => {
        if (value) b.continue_table = true;
        else delete b.continue_table;
      }));
      join.title = "上页末项须为列数相同的结构表格。保留全部行与原页定位，未能拼接时见导出报告。";
      info.append(join);
    }
    const scroll = el("div", "table-scroll"), table = el("table");
    b.rows.forEach((row, r) => {
      const tr = table.insertRow();
      row.forEach((cell, c) => {
        const td = document.createElement(r < (b.grid?.header_rows || 0) ? "th" : "td");
        tr.append(td);
        td.rowSpan = cell.rowspan;
        td.colSpan = cell.colspan;
        td.append(field(cell, `表格第 ${r + 1} 行第 ${c + 1} 格`));
      });
    });
    scroll.append(table);
    card.append(scroll);
  }
  if (b.kind === "formula") card.append(formulaControls(b));
  if (isImage(b)) card.append(el("p", "hint", "替代文本"));
  const input = field(b, `${label(i, b)}${isImage(b) ? "替代文本" : "内容"}`, isImage(b) ? "image-text" : b.kind);
  input.placeholder = isImage(b) ? "选填" : "输入文字…";
  if (/⟦(?:[上下]标|公式)/.test(b.text)) input.title = "请保留完整的公式和上下标标记";
  card.append(input);
  inlineControls(card, b);
  renderRecognition(card, b);
  // A move or delete can replace the card before its button click bubbles up.
  const highlight = () => { if (card.isConnected) activate(i, "editor"); };
  card.addEventListener("focusin", highlight);
  card.addEventListener("click", highlight);
  return card;
}

function split(b) {
  const input = list.children[current].querySelector("textarea");
  const pos = input.selectionStart;
  if (!pos || pos === b.text.length || /⟦[^⟧]*$/.test(b.text.slice(0, pos))) {
    showError("请在段落中间放置光标，避开公式标记，再点击拆分。");
    input.focus();
    return;
  }
  change(() => {
    const second = { ...b, id: newId(), text: b.text.slice(pos), break_before: true, text_edited: true };
    if (marginRole(b)) {
      delete second.margin;
      second.source = "manual";
    }
    const [x, y, right, bottom] = b.box;
    if (bottom - y > 1) {
      const mid = clamp(Math.round(y + (bottom - y) * pos / b.text.length), y + 1, bottom - 1);
      second.box = [x, mid, right, bottom];
      b.box = [x, y, right, mid];
    }
    b.text = b.text.slice(0, pos);
    b.text_edited = true;
    delete second.inline_formulas;
    draft.blocks.splice(++current, 0, second);
    alignInlineFormulas();
  }, true);
}
function merge(b, next) {
  change(() => {
    const space = /[a-z\d]$/i.test(b.text) && /^[a-z\d]/i.test(next.text) ? " " : "";
    b.text += space + next.text;
    b.text_edited = true;
    b.box = b.box.map((v, i) => (i < 2 ? Math.min : Math.max)(v, next.box[i]));
    if (next.inline_formulas?.length) b.inline_formulas = [...(b.inline_formulas || []), ...next.inline_formulas];
    draft.blocks.splice(current + 1, 1);
    alignInlineFormulas();
  }, true);
}
const formulaDialog = $("#formula-dialog"), latexInput = $("#formula-latex");
const similarity = score => Number.isFinite(score) ? `${Math.round(score * 1000) / 10}%` : "—";
const formulaChanged = () => formulaDialog.open && latexInput.value !== formulaDialog.dataset.initial;

function formulaControls(target, inline = false) {
  const info = el("div", "bar formula-info"), f = target.formula;
  const edit = button(inline ? `校订 ${target.token}` : "公式识别与校订", () => editFormula(target, inline, edit));
  edit.classList.add(inline ? "inline-formula-edit" : "formula-edit");
  edit.setAttribute("aria-haspopup", "dialog");
  const state = f?.mode === "image" ? "只保留原图" : f?.mode === "mathml" ? "已确认数学公式" :
    f?.status === "verified" ? "已通过视觉回验" : f?.status === "unavailable" ? "识别不可用 · 保留原图" :
    f?.status === "failed" ? "回验失败 · 保留原图" : f?.latex ? "待核对 · 自动回退原图" : "未识别 · 保留原图";
  info.append(edit, el("span", f?.status === "review" ? "caution" : "",
    state + (Number.isFinite(f?.score) ? ` · 相似度 ${similarity(f.score)}` : "")));
  return info;
}
function inlineControls(card, b) {
  card.querySelector(".inline-formulas")?.remove();
  if (!formulaTokens(b.text).length) return;
  const group = el("div", "inline-formulas");
  for (const item of b.inline_formulas || []) {
    if (b.text.includes(item.token)) group.append(formulaControls(item, true));
  }
  card.append(group);
}

// Only the explicit choice below enters the draft. Keep previews and MathML local to this dialog.
function editFormula(target, inline, trigger) {
  commit();
  if (!inline) clearRecognition(target);
  const source = $("#formula-source"), rendered = $("#formula-rendered"), message = $("#formula-message");
  const content = formulaDialog.querySelector(".dialog-content");
  const recognize = $("#formula-recognize"), renderButton = $("#formula-render"), apply = $("#formula-apply");
  const image = $("#formula-image"), copyLatex = $("#formula-copy-latex"), copyMath = $("#formula-copy-mathml");
  const copyMessage = $("#formula-copy-message"), copyText = $("#formula-copy-text");
  let result, pending = false;
  const active = () => formulaDialog.open && formulaDialog.oncancel === cancel;
  const matches = () => result && result.latex === latexInput.value && result.mathml && !rendered.hidden && !source.hidden;
  function controls() {
    const empty = !latexInput.value.trim();
    latexInput.readOnly = pending;
    recognize.disabled = image.disabled = pending;
    renderButton.disabled = pending || empty;
    apply.disabled = copyMath.disabled = pending || !matches();
    copyLatex.disabled = empty;
  }
  function report(text, css = "", score = null) {
    $("#formula-score").textContent = `视觉相似度 ${similarity(score)}`;
    message.textContent = text;
    message.className = css;
  }
  function clearPreview(img, text) {
    img.hidden = true;
    img.removeAttribute("src");
    img.nextElementSibling.hidden = false;
    img.nextElementSibling.textContent = text;
  }
  async function preview(img, png) {
    if (!png) throw new Error("缺少预览图，请重新回验。");
    img.src = `data:image/png;base64,${png}`;
    try { await img.decode(); }
    catch { throw new Error("无法显示公式预览图，请重试。"); }
    if (!active()) return;
    img.hidden = false;
    img.nextElementSibling.hidden = true;
  }
  function resetCopy() {
    copyMessage.textContent = copyText.value = "";
    copyText.hidden = true;
  }
  async function copy(text, name) {
    resetCopy();
    try {
      await navigator.clipboard.writeText(text);
      if (active()) copyMessage.textContent = `已复制 ${name}`;
    } catch {
      if (!active()) return;
      copyMessage.textContent = "请手动复制下方选中的内容。";
      copyText.value = text;
      copyText.hidden = false;
      copyText.focus();
      copyText.select();
    }
  }
  async function request(action) {
    pending = true;
    result = null;
    content.scrollTop = 0;
    controls();
    resetCopy();
    clearPreview(rendered, action === "source" ? "识别或回验后显示" : "正在处理…");
    report({ source: "正在载入原图…", recognize: "正在本机识别…", render: "正在重新渲染并比对…" }[action]);
    const path = `/pages/${draft.page}/formula`, body = { box: target.box, action, inline };
    if (action === "render") body.latex = latexInput.value;
    try {
      const res = await api(path, "POST", body);
      if (!active()) return;
      await preview(source, res.source_png);
      if (!active()) return;
      if (action === "source") {
        report(target.formula?.reason || "尚无候选公式。可在本机识别或手动输入。");
        return;
      }
      if (action === "recognize" && res.latex) latexInput.value = res.latex;
      if (!res.rendered_png || !res.mathml || !res.latex || !["verified", "review", "confirmed"].includes(res.status)) {
        clearPreview(rendered, "暂无渲染图");
        report(`${res.reason || "未能生成数学公式。"} 自动回退原图。`, "error");
        return;
      }
      await preview(rendered, res.rendered_png);
      if (!active()) return;
      result = res;
      if (!matches()) {
        report("返回的 LaTeX 与输入不符，请核对并重新回验。", "error");
        return;
      }
      const verified = res.status === "verified" || res.status === "confirmed";
      const status = verified ? "已通过视觉回验。" : "需人工核对，自动模式将回退原图。";
      report(status + (res.reason || ""), verified ? "ok" : "", res.score);
    } catch (error) {
      if (!active()) return;
      clearPreview(rendered, "暂无渲染图");
      if (source.hidden && action !== "source") {
        try {
          const original = await api(path, "POST", { box: target.box, action: "source", inline });
          if (active()) await preview(source, original.source_png);
        } catch { /* Keep the original validation error visible. */ }
      }
      if (!active()) return;
      if (source.hidden) clearPreview(source, "原图载入失败");
      report(error.message, "error");
      if (conflict) { showError(error.message); update(); }
    } finally {
      if (active()) {
        pending = false;
        controls();
        if (message.offsetHeight > 0) reveal(message);
      }
    }
  }
  async function cancel(event) {
    event.preventDefault();
    if (formulaChanged() && await ask("放弃公式修改？", "尚未应用的 LaTeX 会丢失。", "放弃修改") !== "yes") return;
    formulaDialog.close();
  }
  function choose(mode) {
    if (pending || (mode === "mathml" && !matches())) return;
    const formula = { latex: latexInput.value, mode, score: matches() ? result.score : null,
      status: mode === "mathml" ? "confirmed" : "image", reason: matches() ? result.reason || "" : "" };
    const index = [...list.children[current].querySelectorAll(".formula-edit, .inline-formula-edit")].indexOf(trigger);
    formulaDialog.close();
    if ($("#error span").textContent === formulaBoxWarning) showError();
    change(() => { target.formula = formula; });
    list.children[current].querySelectorAll(".formula-edit, .inline-formula-edit")[index]?.focus();
  }
  $("#formula-title").textContent = inline ? `行内公式校订 · ${target.token}` : `公式识别与校订 · ${number(current)}`;
  latexInput.value = target.formula?.latex || "";
  formulaDialog.dataset.initial = latexInput.value;
  clearPreview(source, "正在载入原图…");
  latexInput.oninput = () => {
    result = null;
    resetCopy();
    clearPreview(rendered, "等待回验");
    report("LaTeX 已修改，请重新回验后再确认。");
    controls();
  };
  copyLatex.onclick = () => copy(latexInput.value, "LaTeX");
  copyMath.onclick = () => { if (matches()) copy(result.mathml, "MathML"); };
  recognize.onclick = async () => {
    if (formulaChanged() && latexInput.value && await ask("重新识别？", "新的识别结果会替换尚未应用的 LaTeX。", "继续识别") !== "yes") return;
    request("recognize");
  };
  renderButton.onclick = () => request("render");
  apply.onclick = () => choose("mathml");
  image.onclick = () => choose("image");
  formulaDialog.oncancel = $("#formula-close").onclick = $("#formula-cancel").onclick = cancel;
  formulaDialog.showModal();
  request(latexInput.value.trim() ? "render" : "source");
}

const extractDialog = $("#extract-dialog");
function extractText(b, readNow = false) {
  commit();
  clearRecognition(b);
  const input = $("#extracted"), msg = $("#extract-message"), apply = $("#apply-text");
  const layer = $("#read-layer"), ocr = $("#read-ocr"), engine = $("#extract-engine");
  const info = $("#extract-info"), reload = $("#reload-ocr");
  const token = newId();
  extractDialog.dataset.request = token;
  const currentDialog = () => extractDialog.open && extractDialog.dataset.request === token;
  let settings, reading = false;
  const guarded = /⟦公式\d+⟧/.test(b.text) || hasTable(b) || !!b.formula;
  input.value = "";
  apply.disabled = true;
  apply.textContent = guarded ? "在下方插入正文" : isImage(b) ? "替换为正文" : "替换本块文字";
  msg.className = "";
  msg.textContent = "";
  const name = id => settings?.ocr?.engines.find(item => item.id === id)?.name || id;
  function controls() {
    layer.disabled = input.disabled = reload.disabled = reading;
    engine.disabled = reading || !settings;
    ocr.disabled = reading || !settings || (settings.ocr && (!engine.value || engine.selectedOptions[0].disabled));
    apply.disabled = reading || !input.value.trim();
  }
  function selectEngine() {
    const remote = engine.value === "remote";
    const hybrid = engine.value === "hybrid";
    const unavailable = !engine.value || engine.selectedOptions[0].disabled;
    ocr.textContent = remote ? "远程 OCR" : hybrid ? "混合识别" : "本地 OCR";
    info.className = remote || unavailable ? "hint caution" : "hint";
    info.textContent = remote ? `确认后仅发送选框内的图像到 ${settings.vision.api_url}，使用 ${settings.vision.model}，可能产生费用。`
      : unavailable ? "该引擎不可用。请在工作台的模型设置中查看安装说明，或改选其他引擎。"
      : hybrid ? "本机混合识别，不上传选区。" : "";
    controls();
  }
  async function loadEngines() {
    const retry = !reload.hidden;
    settings = null;
    reload.hidden = engine.hidden = true;
    engine.replaceChildren();
    ocr.textContent = "本地 OCR";
    info.className = "hint";
    info.textContent = "正在读取 OCR 设置…";
    controls();
    try {
      const data = await api("/api/settings");
      if (!currentDialog()) return;
      settings = data;
      if (retry && !reading) {
        msg.className = "";
        msg.textContent = "已重新读取设置，请确认引擎后再取字。";
      }
      if (!data.ocr) {
        info.className = "hint caution";
        info.textContent = "当前服务仅支持本地 OCR 取字。请重启 ebkit Web 并刷新页面，以选择 OCR 引擎。";
        controls();
        return;
      }
      for (const item of data.ocr.engines) {
        if (item.id === "remote") continue;
        const option = new Option(item.name + (item.available ? "" : "（不可用）"), item.id);
        option.disabled = !item.available;
        engine.add(option);
      }
      if (data.vision.enabled) engine.add(new Option("远程多模态 LLM", "remote"));
      engine.value = data.ocr.engine === "remote" ? "rapidocr" : data.ocr.engine;
      engine.hidden = false;
      selectEngine();
    } catch (error) {
      if (!currentDialog()) return;
      info.className = "hint error";
      info.textContent = `无法读取 OCR 设置。${error.message}仍可读取 PDF 文字层。`;
      reload.hidden = false;
    }
  }
  async function read(mode) {
    const body = { box: b.box, mode };
    if (mode === "ocr" && settings.ocr) {
      const selected = engine.value, remote = selected === "remote";
      if (remote) {
        const { enabled, api_url, model } = settings.vision;
        if (!enabled) return;
        const answer = await ask("发送选区进行远程识别？",
          `本次仅将选框内的图像发送至 ${api_url}，由 ${model} 识别，可能产生费用。`, "确认发送");
        if (answer !== "yes" || !currentDialog()) return;
      }
      Object.assign(body, { engine: selected, revision: settings.revision, confirm_remote: remote });
    }
    reading = true;
    controls();
    msg.className = "";
    msg.textContent = body.confirm_remote ? "正在远程识别选区…" : "正在本机提取…";
    try {
      const res = await api(`/pages/${draft.page}/extract`, "POST", body);
      if (!currentDialog()) return;
      const actual = res.engine ? name(res.engine) : "";
      const found = !!res.text?.trim();
      if (found) input.value = res.text;
      msg.className = res.warning || !found ? "caution" : "";
      const hint = found ? ""
        : `未提取到文字。${input.value ? "已保留原预览。" : "请换一种方式或调整选框。"}`;
      msg.textContent = [actual, res.warning, hint].filter(Boolean).join(" · ");
    } catch (error) {
      if (!currentDialog()) return;
      msg.className = "error";
      msg.textContent = error.message;
      if (error.cause === "settings") {
        settings = null;
        info.textContent = "";
        reload.hidden = false;
      }
    } finally {
      if (currentDialog()) {
        reading = false;
        controls();
      }
    }
  }
  input.oninput = controls;
  engine.onchange = selectEngine;
  reload.onclick = loadEngines;
  layer.onclick = () => read("pdf");
  ocr.onclick = () => read("ocr");
  apply.onclick = () => {
    const text = input.value.trim();
    if (!text) return;
    extractDialog.close();
    if (guarded) insert({...createBlock("paragraph", [...b.box]), text, text_edited:true});
    else change(() => {
      if (isImage(b)) { b.kind = "paragraph"; delete b.rows; delete b.grid; }
      boxNotes.delete(b);
      b.text = text;
      b.text_edited = true;
      b.excluded = false;
    }, true);
    view("editing");
  };
  reload.hidden = true;
  extractDialog.showModal();
  loadEngines();
  if (readNow) layer.click();
}
function tools() {
  const b = draft.blocks[current], next = draft.blocks[current + 1];
  selection.replaceChildren();
  if (!b) { selection.textContent = "可添加段落，或在原页上画框。"; return; }
  selection.append(el("strong", "", label(current, b)));
  const adjust = button("调整选框", () => {
    $("#boxes").checked = true;
    setDrawing(false);
    view("original");
    regions.children[current]?.focus({ preventScroll: true });
  });
  adjust.id = "adjust-box";
  selection.append(adjust);
  selection.append(button("提取文字", () => extractText(b)));
  if (isImage(b)) {
    selection.append(el("span", "hint", hasTable(b) ? "结构表格按单元格文字导出" : "按选框裁切原图"));
    return;
  }
  if (b.kind === "heading") selection.append(button("添加书签", () => openBook(b)));
  else {
    const join = button("合并下段", () => merge(b, next));
    join.disabled = !next || isImage(next) || next.kind === "heading" || next.excluded !== b.excluded;
    if (next && marginRole(b) !== marginRole(next)) {
      join.disabled = true;
      join.title = "页眉、页脚、页码与正文需分开保留或排除";
    }
    selection.append(button("拆分", () => split(b)), join);
  }
  const force = check("强制分段", b.break_before, value => {
    checkpoint();
    b.break_before = value;
    update();
  });
  force.title = "阻止本段与前页末段自动合并";
  selection.append(force);
}
function reveal(node) {
  if (node?.offsetWidth) node.scrollIntoView({ block: "nearest", inline: "nearest" });
}
function activate(index, from) {
  if (index !== current || from === "editor") {
    if (!boxForm.hidden) finishPrecision(false);
    if (drawing === "replace") setDrawing(false);
  }
  if (index !== current || !from) {
    for (const group of [list, regions]) {
      group.children[current]?.classList.remove("active");
      group.children[index]?.classList.add("active");
    }
    current = index;
    tools();
    boxTools();
    const card = list.children[index];
    if (card?.dataset.margin) {
      // Keep a visited card open so clicking the following block doesn't move its controls mid-click.
      card.classList.add("expanded");
      if (from) for (const input of card.querySelectorAll("textarea")) resizeText(input);
    }
  }
  if (from === "editor") reveal(regions.children[index]);
  if (from === "image") reveal(list.children[index]);
}
function render() {
  autoOcr.reconcile();
  for (const [id, state] of recognition) {
    const block = lookupBlock(id);
    if (!block || block.excluded || state.key !== recognitionKey(block)) recognition.delete(id);
  }
  bindings.clear();
  current = clamp(current, 0, Math.max(0, draft.blocks.length - 1));
  list.replaceChildren(...draft.blocks.map(makeBlock));
  if (!draft.blocks.length) list.append(el("div", "placeholder", "本页暂无内容。可在原页新建区域，或直接添加段落。"));
  $("#block-count").textContent = draft.blocks.length;
  marginTools();
  renderBoxes();
  activate(current);
  for (const input of bindings.keys()) resizeText(input);
  update();
}

// Keep the image and overlays in the same coordinate space at every zoom.
function fit() {
  if (paper.hidden || !viewport.clientWidth || !scan.naturalWidth) return;
  const scale = Math.min((viewport.clientWidth - 36) / scan.naturalWidth,
    Math.max(100, viewport.clientHeight - 36) / scan.naturalHeight) * zoom;
  paper.style.width = `${scan.naturalWidth * scale}px`;
  paper.style.height = `${scan.naturalHeight * scale}px`;
  $("#fit").textContent = `${Math.round(zoom * 100)}%`;
  $("#smaller").disabled = zoom <= .5;
  $("#larger").disabled = zoom >= 4;
  const size = paper.getBoundingClientRect();
  for (const node of regions.querySelectorAll(".region[data-index]")) {
    sizeHandles(node, draft.blocks[node.dataset.index].box, size);
  }
}
function zoomTo(value) {
  endDrag(true);
  zoom = clamp(value, .5, 4);
  fit();
  reveal(regions.children[current]);
}
$("#fit").onclick = () => zoomTo(1);
$("#smaller").onclick = () => zoomTo(zoom - .25);
$("#larger").onclick = () => zoomTo(zoom + .25);
new ResizeObserver(fit).observe(viewport);
new ResizeObserver(() => {
  for (const input of bindings.keys()) resizeText(input);
}).observe(list);

function view(id) {
  desk.dataset.view = id;
  for (const key of ["original", "editing"]) $("#" + key).setAttribute("aria-pressed", key === id);
  if (id === "editing") { endDrag(true); setDrawing(false); }
  else fit();
  requestAnimationFrame(() => reveal((id === "original" ? regions : list).children[current]));
}
$("#original").onclick = () => view("original");
$("#editing").onclick = () => view("editing");
function sizeHandles(node, [x, y, right, bottom], size) {
  node.classList.toggle("short", (bottom - y) * size.height / 1000 < 36);
  node.classList.toggle("narrow", (right - x) * size.width / 1000 < 36);
  node.classList.toggle("close-left", x * size.width / 1000 < 30);
}
function position(node, [x, y, right, bottom], size = paper.getBoundingClientRect()) {
  node.style.left = `${x / 10}%`;
  node.style.top = `${y / 10}%`;
  node.style.width = `${(right - x) / 10}%`;
  node.style.height = `${(bottom - y) / 10}%`;
  sizeHandles(node, [x, y, right, bottom], size);
}
function moveBox([x, y, r, b], dx, dy, handle) {
  if (!handle) {
    dx = clamp(dx, -x, 1000 - r);
    dy = clamp(dy, -y, 1000 - b);
    return [x + dx, y + dy, r + dx, b + dy];
  }
  const w = Math.min(2, r - x), h = Math.min(2, b - y);
  if (handle.includes("w")) x = clamp(x + dx, 0, r - w);
  if (handle.includes("e")) r = clamp(r + dx, x + w, 1000);
  if (handle.includes("n")) y = clamp(y + dy, 0, b - h);
  if (handle.includes("s")) b = clamp(b + dy, y + h, 1000);
  return [x, y, r, b];
}
const formulaBoxWarning = "公式选框已改变，旧识别结果已清除。请重新识别，或撤销选框修改。";
function applyBox(b, box) {
  box = box.map(v => clamp(Number(v.toFixed(4)), 0, 1000));
  if (!box.some((v, i) => v !== b.box[i])) return false;
  checkpoint();
  b.box = box;
  const i = draft.blocks.indexOf(b);
  position(regions.children[i], box);
  boxNotes.delete(b);
  if (!autoOcr.enabled && !isImage(b)) boxNotes.set(b, "已调整范围，原文字保留。按新框取字后可确认替换。");
  if (b.kind === "formula" && b.formula) {
    delete b.formula;
    list.children[i].querySelector(".formula-info").replaceWith(formulaControls(b));
    if (!autoOcr.enabled || b.excluded) showError(formulaBoxWarning);
  }
  autoOcr.schedule(b);
  boxTools();
  update();
  return true;
}
function renderBoxes() {
  const size = paper.getBoundingClientRect();
  regions.replaceChildren(...draft.blocks.map((b, i) => {
    const node = el("button", `region movable ${tone(b)}`);
    position(node, b.box, size);
    const role = marginRole(b);
    if (role) node.dataset.margin = role;
    node.append(el("span", "", i + 1));
    node.title = label(i, b) + (role ? (b.excluded ? " · 已排除" : " · 已保留") : "") +
      " · Delete 删除。拖动框内移动，拖动边角缩放。方向键移动，Shift 调右下，Alt 调左上";
    node.setAttribute("aria-label", node.title);
    node.setAttribute("aria-keyshortcuts", "Delete");
    node.toggleAttribute("data-pending", autoOcr.has(b.id));
    node.dataset.index = i;
    for (const edge of ["nw", "ne", "sw", "se", "n", "s", "w", "e"]) {
      const handle = el("i");
      handle.dataset.handle = edge;
      node.append(handle);
    }
    node.onkeydown = event => {
      const delta = { ArrowUp: [0, -1], ArrowDown: [0, 1], ArrowLeft: [-1, 0], ArrowRight: [1, 0] }[event.key];
      if (!delta || drawing || drag || !boxForm.hidden) return;
      event.preventDefault();
      applyBox(b, moveBox(b.box, ...delta, event.shiftKey ? "se" : event.altKey ? "nw" : ""));
    };
    node.onfocus = () => activate(i, "image");
    node.onclick = () => { if (!drawing) activate(i, "image"); };
    return node;
  }));
}
const kindChooser = $("#draw-kind");
for (const [key, name] of Object.entries(kinds)) kindChooser.add(new Option(name, key));
function boxTools() {
  const b = draft?.blocks[current], active = Boolean(drawing);
  $("#draw").disabled = paper.hidden;
  $("#redraw").disabled = $("#box-precision").disabled = paper.hidden || !b;
  kindChooser.disabled = drawing === "replace";
  $("#cancel-draw").hidden = !active;
  $("#box-status").classList.toggle("drawing-now", active);
  const badge = $("#box-label"), hint = $("#box-hint");
  badge.className = drawing === "add" ? tone({kind:kindChooser.value}) : b ? tone(b) : "";
  badge.textContent = drawing === "add" ? `新建${kinds[kindChooser.value]}` : b ? label(current, b) : "原页";
  const read = $("#box-extract");
  read.hidden = active || !b || isImage(b) || !boxForm.hidden || regions.hidden;
  read.onclick = () => extractText(b, true);
  if (active) hint.textContent = drawing === "replace" ? "在原页拖出新范围，保留本块内容与顺序。" :
    `在原页拖出矩形${b ? `，插到第 ${current+1} 块后` : ""}。`;
  else if (!boxForm.hidden) hint.textContent = "Enter 应用 · Esc 取消";
  else if (regions.hidden) hint.textContent = "识别框已隐藏";
  else if (!b) hint.textContent = "点击“新建区域”画框";
  else if (recognition.has(b.id)) hint.textContent = recognition.get(b.id).message;
  else hint.textContent = boxNotes.get(b) || "";
}
function setDrawing(mode) {
  endDrag(true);
  if (!boxForm.hidden) finishPrecision(false);
  drawing = mode;
  if (mode) $("#boxes").checked = true;
  regions.hidden = !$("#boxes").checked;
  regions.classList.toggle("drawing", !!mode);
  $("#draw").setAttribute("aria-pressed", mode === "add");
  $("#redraw").setAttribute("aria-pressed", mode === "replace");
  boxTools();
}
kindChooser.onchange = boxTools;
$("#boxes").onchange = () => setDrawing(false);
$("#draw").onclick = () => setDrawing(drawing === "add" ? false : "add");
$("#redraw").onclick = () => setDrawing(drawing === "replace" ? false : "replace");
$("#cancel-draw").onclick = () => setDrawing(false);

function precisionValue() {
  const values = boxFields.map(input => input.valueAsNumber);
  const [x, y, r, b] = values;
  return values.every(v => v >= 0 && v <= 1000) && r - x >= 1 && b - y >= 1 ? values : null;
}
function finishPrecision(apply) {
  const block = draft.blocks[current], box = precisionValue();
  if (apply && !box) return;
  boxForm.hidden = true;
  regions.classList.remove("precision");
  $("#box-precision").setAttribute("aria-expanded", false);
  position(regions.children[current], block.box);
  if (apply) applyBox(block, box);
  boxTools();
}
boxForm.oninput = () => {
  const box = precisionValue(), hint = $("#box-validity");
  hint.textContent = box ? "页宽和页高各按 1000 等分，当前位置为预览。" : "范围 0–1000，宽高至少为 1。";
  hint.classList.toggle("invalid", !box);
  $("#box-apply").disabled = !box;
  position(regions.children[current], box || draft.blocks[current].box);
};
boxForm.onsubmit = event => { event.preventDefault(); finishPrecision(true); };
$("#box-discard").onclick = () => finishPrecision(false);
$("#box-precision").onclick = () => {
  if (!boxForm.hidden) return finishPrecision(false);
  $("#boxes").checked = true;
  setDrawing(false);
  boxFields.forEach((input, i) => { input.value = draft.blocks[current].box[i]; });
  boxForm.hidden = false;
  regions.classList.add("precision");
  $("#box-precision").setAttribute("aria-expanded", true);
  boxForm.oninput();
  boxTools();
  boxFields[0].focus();
  boxFields[0].select();
};

// Only populate a pristine, newly drawn text block. Never replace an existing correction.
async function readNewBlock(block) {
  const {box, kind} = block, bookPage = draft.page;
  const wait = "正在读取框内文字…";
  boxNotes.set(block, wait);
  boxTools();
  let text, message;
  try {
    const response = await api(`/pages/${bookPage}/extract`, "POST", {box, mode:"pdf"});
    text = response.text.trim();
    message = text ? "已读取框内文字，请核对。" : "未读取到文字，请按框取字使用本地 OCR，或手动输入。";
  } catch (error) { message = error.message; }
  const index = draft.blocks.indexOf(block);
  if (index < 0 || block.box !== box || block.kind !== kind || boxNotes.get(block) !== wait) return;
  const input = list.children[index].querySelector("textarea");
  if (block.text || input.value || input === document.activeElement || busy || block.excluded) {
    boxNotes.delete(block);
  } else {
    if (text) {
      block.text = input.value = text;
      block.text_edited = false;
      resizeText(input);
    }
    boxNotes.set(block, message);
    if (!text) autoOcr.schedule(block);
  }
  if (index === current) boxTools();
  update();
}
function point(event) {
  const rect = paper.getBoundingClientRect();
  return [(event.clientX - rect.left) * 1000 / rect.width, (event.clientY - rect.top) * 1000 / rect.height];
}
regions.onpointerdown = event => {
  if (event.button !== 0 || !event.isPrimary || drag || !boxForm.hidden) return;
  let node = event.target.closest(".region");
  const [x, y] = point(event), handle = event.target.dataset.handle;
  if (drawing) {
    const target = drawing === "add" ? {kind: kindChooser.value} : draft.blocks[current];
    node = el("div", `region ${tone(target)} preview`);
    position(node, [x, y, x, y]);
    regions.append(node);
  } else {
    if (!node) return;
    activate(Number(node.dataset.index), "image");
    node.focus({preventScroll:true});
  }
  event.preventDefault();
  drag = { id: event.pointerId, node, x, y, startX:event.clientX, startY:event.clientY,
    drawing, handle, block: draft.blocks[current] };
  regions.setPointerCapture(event.pointerId);
};
// A handled touch drag must not start kinetic scrolling or consume the next toolbar tap.
regions.addEventListener("touchstart", event => {
  if (drag && event.cancelable) event.preventDefault();
}, {passive: false});
function previewDrag(event) {
  if (drag?.id !== event.pointerId) return;
  if (!drag.box && Math.hypot(event.clientX - drag.startX, event.clientY - drag.startY) < 3) return;
  if (!drag.box && drag.drawing !== "add" && autoOcr.has(drag.block.id)) {
    drag.resume = true;
    autoOcr.cancel(drag.block.id);
  }
  const [x, y] = point(event), { x: x0, y: y0 } = drag;
  drag.box = (drag.drawing ? [Math.min(x, x0), Math.min(y, y0), Math.max(x, x0), Math.max(y, y0)] :
    moveBox(drag.block.box, x - x0, y - y0, drag.handle)).map(v => clamp(Number(v.toFixed(4)), 0, 1000));
  position(drag.node, drag.box);
  const [l, t, r, b] = drag.box;
  $("#box-hint").textContent = `左 ${Math.round(l)}　上 ${Math.round(t)}　宽 ${Math.round(r-l)}　高 ${Math.round(b-t)}`;
}
regions.onpointermove = previewDrag;
function endDrag(cancel = false) {
  if (!drag) return;
  const { node, block, box, drawing: mode, id, resume } = drag;
  drag = null;
  if (regions.hasPointerCapture(id)) regions.releasePointerCapture(id);
  boxTools();
  if (mode) {
    node.remove();
    if (cancel || !box || box[2] - box[0] < 3 || box[3] - box[1] < 3) {
      if (resume) autoOcr.schedule(block);
      if (!cancel) $("#box-hint").textContent = "请按住并拖出一个更大的矩形。";
      return;
    }
    setDrawing(false);
    if (mode === "replace") {
      if (!applyBox(block, box) && resume) autoOcr.schedule(block);
    } else {
      const added = createBlock(kindChooser.value, box);
      insert(added, false);
      if (!isImage(added)) readNewBlock(added);
      else if (added.kind === "formula") autoOcr.schedule(added);
    }
    regions.children[current]?.focus({preventScroll:true});
  } else if (!cancel && box) {
    if (!applyBox(block, box) && resume) autoOcr.schedule(block);
  } else {
    position(node, block.box);
    if (resume) autoOcr.schedule(block);
  }
}
regions.onpointerup = event => {
  if (drag?.id === event.pointerId) { previewDrag(event); endDrag(); }
};
regions.onpointercancel = event => { if (drag?.id === event.pointerId) endDrag(true); };
regions.onlostpointercapture = event => { if (drag?.id === event.pointerId) endDrag(true); };
window.addEventListener("blur", () => endDrag(true));

const bookDialog = $("#book-dialog"), toc = $("#toc"), exportDialog = $("#export-dialog");
for (const close of document.querySelectorAll("[data-close]")) close.onclick = () => close.closest("dialog").close();
function readEntries() {
  return Array.from(toc.children, row => [Number(row.children[0].value), row.children[1].value, row.children[2].valueAsNumber]);
}
function editEntries(entries, focus = -1) {
  $("#toc-error").hidden = true;
  toc.replaceChildren(...entries.map(([level, title, page], i) => {
    const row = el("div", "entry"), name = el("input"), num = el("input");
    name.value = title;
    name.maxLength = 500;
    name.placeholder = "书签标题";
    name.setAttribute("aria-label", `书签 ${i + 1} 标题`);
    num.type = "number";
    num.min = 1;
    num.max = book.total;
    num.value = Number.isFinite(page) ? page : "";
    num.setAttribute("aria-label", `书签 ${i + 1} 页码`);
    name.required = num.required = true;
    row.append(select(`书签 ${i + 1} 层级`, levels, level), name, num, ...moveButtons(i, entries.length, dest => {
      const data = readEntries();
      data.splice(dest, 0, ...data.splice(i, 1));
      editEntries(data, dest);
    }, () => editEntries(readEntries().filter((_, index) => index !== i))));
    return row;
  }));
  toc.children[focus]?.children[1].focus();
}
function addEntry(heading) {
  const entries = readEntries();
  let pos = entries.findIndex(row => row[2] > draft.page);
  if (pos < 0) pos = entries.length;
  entries.splice(pos, 0, [heading?.level || 1, heading?.text || "", draft.page]);
  editEntries(entries, pos);
}
function openBook(heading) {
  commit();
  $("#book-name").value = draft.title;
  $("#author").value = draft.author;
  editEntries(draft.toc);
  bookDialog.showModal();
  if (heading) addEntry(heading);
}
$("#metadata").onclick = () => openBook();
$("#add-entry").onclick = () => addEntry();
$("#book-form").onsubmit = event => {
  event.preventDefault();
  const entries = readEntries();
  const invalid = entries.findIndex(([level, title], i) => !title.trim() || level > (entries[i - 1]?.[0] || 0) + 1);
  if (!entries.length || invalid >= 0) {
    const message = $("#toc-error");
    message.hidden = false;
    message.textContent = invalid < 0 ? "请至少保留一条书签。" : !entries[invalid][1].trim() ?
      `第 ${invalid + 1} 条书签缺少标题。` : `第 ${invalid + 1} 条书签层级有误，首条须为一级，后续不能跳级。`;
    if (invalid < 0) $("#add-entry").focus();
    else toc.children[invalid].children[entries[invalid][1].trim() ? 0 : 1].focus();
    return;
  }
  checkpoint();
  draft.title = $("#book-name").value;
  draft.author = $("#author").value;
  draft.toc = entries;
  bookDialog.close();
  update();
};

const modeNames = { preserve: "保留原页文字层", edited: "重建有校订的扫描页", all: "重建全部适合的扫描页" };
const modeShort = { preserve: "保留原页", edited: "重建校订页", all: "重建全部扫描页" };
const modeDetail = {
  preserve: "PDF 仅更新书签和书目信息，正文修改不写入文字层。",
  edited: "仅更新改过文字或选框的扫描页，跳过的页面见报告。",
  all: "跳过原生文字页和不适用的混合页，详情见报告。",
};
const pdfMode = $("#pdf-mode"), pdfModeDetail = $("#pdf-mode-detail");
function modeOrder(mode) { return ["preserve", "edited", "all"].indexOf(mode); }
function exportEntries() {
  const entries = new Map();
  for (const entry of book.exports || []) {
    const mode = entry.pdf_mode || "preserve";
    entries.set(`${entry.revision}:${mode}`, {
      revision: entry.revision, mode,
      has_formulas: mode === "preserve"
        ? (book.formula_exports?.includes(entry.revision) || entry.has_formulas === true)
        : entry.has_formulas === true,
    });
  }
  if (exportResult?.status === "done") {
    const mode = exportResult.pdf_mode || "preserve";
    const key = `${exportResult.revision}:${mode}`;
    const existing = entries.get(key);
    entries.set(key, { revision: exportResult.revision, mode,
      has_formulas: existing?.has_formulas === true || exportResult.has_formulas === true });
  }
  return [...entries.values()].sort((a, b) => b.revision - a.revision || modeOrder(a.mode) - modeOrder(b.mode));
}
function downloads() {
  $("#downloads").replaceChildren(...exportEntries().map(({ revision: rev, mode, has_formulas }) => {
    const row = el("div", "download");
    const name = mode === "preserve" ? `版本 ${rev}` : `版本 ${rev} · ${modeShort[mode] || mode}`;
    row.append(el("strong", "", `${name}${rev === book.revision && !dirty() ? " · 当前稿" : ""}`));
    const choices = [["epub", "EPUB"], ["pdf", "PDF"], ["report", "报告"]];
    if (has_formulas) choices.push(["formulas", "公式包"]);
    for (const [key, text] of choices) {
      const link = el("a", "", text);
      link.href = `${base}/exports/${encodeURIComponent(rev)}/${key}${mode === "preserve" ? "" : `?pdf_mode=${mode}`}`;
      link.download = "";
      row.append(link);
    }
    return row;
  }));
}
function exportState(message, error = false) {
  $("#export-message").textContent = message;
  $("#export-message").classList.toggle("error", error);
  $("#start-export").disabled = exporting || conflict;
  $("#start-export").textContent = exporting ? "导出中…" : dirty() ? "保存并导出" : "开始导出";
  $("#progress").hidden = !exporting;
  downloads();
}
function updateExportMode() {
  pdfModeDetail.textContent = modeDetail[pdfMode.value] || "";
  if (!exporting) exportState(conflict ? "版本冲突，请重新载入。" : dirty() ? "将先保存当前修改。" : `当前版本 ${book.revision}`);
}
$("#export").onclick = () => {
  commit();
  updateExportMode();
  if (exporting) downloads();
  exportDialog.showModal();
};
pdfMode.onchange = updateExportMode;
$("#start-export").onclick = async () => {
  if (exporting || conflict || busy) return;
  $("#start-export").disabled = true;
  if (dirty() && !await save()) { exportDialog.close(); return; }
  const mode = pdfMode.value;
  exporting = true;
  $("#progress").value = 0;
  exportState("正在提交导出任务…");
  try {
    let result = await api("/export", "POST", { revision: book.revision, pdf_mode: mode });
    while (["queued", "running"].includes(result.status)) {
      $("#progress").value = result.progress || 0;
      exportState(`版本 ${result.revision} · ${modeNames[mode] || mode} · ${result.stage || "正在导出"} ${Math.round(result.progress || 0)}%`);
      await new Promise(resolve => setTimeout(resolve, 1200));
      result = await api(`/export?pdf_mode=${encodeURIComponent(mode)}`);
    }
    if (result.status !== "done") throw new Error(result.error || "导出失败，请重试。");
    exportResult = { ...result, pdf_mode: result.pdf_mode || mode };
    try {
      // Only merge the export index. Never take another tab's newer revision or
      // book metadata while this editor still holds its own draft/version pair.
      const latest = await api();
      book = { ...book, exports: latest.exports || [], formula_exports: latest.formula_exports || [] };
    } catch { /* Keep the local export result if refreshing metadata fails. */ }
    exporting = false;
    exportState(`已导出版本 ${result.revision} · ${modeNames[mode] || mode}`);
  } catch (error) {
    exporting = false;
    exportState(error.message, true);
    if (conflict) { showError(error.message); update(); }
  }
};

document.addEventListener("visibilitychange", () => {
  if (document.hidden && dirty()) writePending();
});
window.addEventListener("beforeunload", event => {
  if (!dirty() && !autosaving && !bookDialog.open && !formulaChanged()) return;
  if (dirty()) writePending();
  event.preventDefault();
  event.returnValue = "";
});

// Shared hooks for the quality, batch and history panels. They never read or write
// proof.js internals directly; saving still goes through the same versioned endpoints.
async function prepare() {
  if (autosaving) await autosavePromise?.catch(() => {});
  if (busy || conflict || !draft) return false;
  clearTimeout(autosaveTimer); autosaveTimer = null;
  autosaveFailure = null;
  if (!boxForm.hidden) {
    if (!precisionValue()) { boxFields[0].focus(); return false; }
    finishPrecision(true);
  }
  commit();
  if (!dirty()) return true;
  const answer = await ask("保存修改后继续？", "当前有未保存的修改，需先保存后才能继续。", "保存并继续");
  if (answer !== "yes") { scheduleAutosave(); return false; }
  return await save();
}
async function go(page, blockId) {
  if (!draft || !book || conflict) return;
  page = clamp(Number(page) || draft.page, 1, book.total);
  if (autosaving) await autosavePromise?.catch(() => {});
  if (busy || conflict || !draft) return;
  if (!boxForm.hidden) {
    if (!precisionValue()) return;
    finishPrecision(true);
  }
  commit();
  if (page !== draft.page) {
    if (dirty() && !await prepare()) return;
    if (!await load(page)) return;
  }
  if (!blockId || !draft) return;
  const index = draft.blocks.findIndex(b => b.id === blockId);
  if (index < 0) return;
  view("editing");
  activate(index, "editor");
  const card = list.children[index];
  card?.scrollIntoView({ block: "center", inline: "nearest" });
  card?.focus({ preventScroll: true });
}
async function refresh() {
  if (busy) return false;
  if (autosaving) await autosavePromise?.catch(() => {});
  clearTimeout(autosaveTimer); autosaveTimer = null;
  autosaveFailure = null;
  const target = draft?.page || 1;
  let meta;
  try {
    meta = await api();
  } catch (error) {
    showError(error.message);
    return false;
  }
  conflict = false;
  // load() publishes the fresh metadata only after the page content also loads and
  // matches; a failed page read never pairs an old local draft with a newer revision.
  const ok = await load(target, meta);
  if (!ok) {
    const message = $("#error span").textContent;
    if (message) showError(message, () => refresh());
  }
  return ok;
}
const autosaveBox = $("#autosave"), autosaveDelay = $("#autosave-delay");
function syncAutosaveControls() {
  autosaveBox.checked = autosavePrefs.enabled;
  autosaveDelay.value = autosavePrefs.delay;
  autosaveDelay.disabled = !autosavePrefs.enabled;
}
autosaveBox.onchange = () => {
  autosavePrefs.enabled = autosaveBox.checked;
  autosaveDelay.disabled = !autosavePrefs.enabled;
  saveAutosavePrefs();
  update();
};
autosaveDelay.onchange = () => {
  const seconds = autosaveDelay.valueAsNumber;
  if (Number.isInteger(seconds) && seconds >= 1 && seconds <= 60) {
    autosavePrefs.delay = seconds;
    saveAutosavePrefs();
    update();
  } else autosaveDelay.value = autosavePrefs.delay;
};
syncAutosaveControls();
document.addEventListener("compositionstart", () => {
  composing = true;
  clearTimeout(autosaveTimer);
  autosaveTimer = null;
}, true);
document.addEventListener("compositionend", () => { composing = false; scheduleAutosave(); }, true);
document.addEventListener("close", () => scheduleAutosave(), true);
document.addEventListener("pointerup", () => scheduleAutosave(), true);
document.addEventListener("keyup", () => scheduleAutosave(), true);
setInterval(() => { if (!autosaveTimer && canAutosave()) scheduleAutosave(); }, 1000);
// Editors work on copies. A delayed preview may never replace a newer block.
function pageSnapshot() {
  return draft && structuredClone({page: draft.page, blocks: draft.blocks, lines: pageLines,
    line_reviews: draft.line_reviews, current: draft.blocks[current]?.id});
}
function editPage({page, blockId, expected, patch, lineId, status, insertText}) {
  if (busy || conflict || !draft || draft.page !== page) throw new Error("书页已更新，请重新打开编辑器。");
  commit();
  const block = lookupBlock(blockId);
  if (lineId && !pageLines.some(line => line.id === lineId)) throw new Error("该识别行已失效。");
  if (patch && (!block || !expected || JSON.stringify(block) !== JSON.stringify(expected))) {
    throw new Error("区域内容已变化，请重新核对后应用。");
  }
  const evidence = pageLines.find(line => line.id === lineId);
  if (insertText && !evidence) throw new Error("找不到原始选区。");
  if (block) clearRecognition(block);
  change(() => {
    if (block) current = draft.blocks.indexOf(block);
    if (patch) Object.assign(block, structuredClone(patch));
    if (insertText) {
      const box = [...evidence.box];
      const index = draft.blocks.findIndex(b => b.box[1] > box[1]);
      current = index === -1 ? draft.blocks.length : index;
      draft.blocks.splice(current, 0, {...createBlock("paragraph", box), text: insertText, text_edited: true});
    }
    if (patch || insertText) draft.reviewed = false;
    if (lineId && status) draft.line_reviews[lineId] = status;
    else if (lineId) delete draft.line_reviews[lineId];
  });
}
window.proofTools = { api, prepare, info: () => book, page: () => draft?.page, go, refresh, error: showError,
  snapshot: pageSnapshot, edit: editPage, save: () => save() };

document.addEventListener("keydown", event => {
  if (event.isComposing || event.defaultPrevented) return;
  if (event.key === "Delete" && !event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey) {
    const node = event.target;
    if (!draft || busy || conflict || drag || drawing || !boxForm.hidden || event.repeat ||
        document.querySelector("dialog[open]") || node.isContentEditable ||
        node.closest("textarea, input, select, [role=textbox]")) return;
    if (node !== regions.children[current] && node !== list.children[current]) return;
    const block = draft.blocks[current];
    if (block) { event.preventDefault(); removeBlock(block, true); }
    return;
  }
  if (event.key === "Escape" && !document.querySelector("dialog[open]")) { endDrag(true); setDrawing(false); }
  if (!event.ctrlKey && !event.metaKey) return;
  if (event.key.toLowerCase() === "s") {
    event.preventDefault();
    if (bookDialog.open) $("#book-form").requestSubmit();
    if (!document.querySelector("dialog[open]")) save();
  }
  if (event.key.toLowerCase() === "z" && !event.shiftKey && !event.target.matches("textarea, input") && !document.querySelector("dialog[open]")) {
    event.preventDefault();
    undo();
  }
  if ((event.key.toLowerCase() === "z" && event.shiftKey || event.key.toLowerCase() === "y") &&
      !event.target.matches("textarea, input") && !document.querySelector("dialog[open]")) {
    event.preventDefault();
    redo();
  }
});
const initial = Number(new URLSearchParams(location.search).get("page"));
function openQualityFromUrl() {
  if (qualityOpened || new URLSearchParams(location.search).get("quality") !== "1") return;
  const button = $("#quality-open");
  if (button && !button.disabled) {
    qualityOpened = true;
    button.click();
  }
}
load(Number.isInteger(initial) && initial > 0 ? initial : 1).then(ok => {
  if (!ok) return;
  // Deferred quality.js may still be binding its click handler when a cached page loads.
  if (document.readyState === "complete") openQualityFromUrl();
  else window.addEventListener("load", openQualityFromUrl, { once: true });
});
