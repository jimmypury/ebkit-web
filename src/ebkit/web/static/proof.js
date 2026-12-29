"use strict";

const $ = selector => document.querySelector(selector);
const desk = $("#desk"), list = $("#blocks"), paper = $("#paper"), scan = $("#scan");
const viewport = $("#viewport"), regions = $("#regions"), selection = $("#selection");
const base = `/api/jobs/${encodeURIComponent(decodeURIComponent(location.pathname.split("/")[2]))}/proof`;
const kinds = { paragraph: "正文", heading: "标题", caption: "图注", code: "代码", list: "列表",
  footnote: "脚注", quote: "引文", figure: "插图", table: "表格", formula: "公式" };
const isImage = block => ["figure", "table", "formula"].includes(block.kind);
const hasTable = block => block.kind === "table" && block.rows?.length;
const clamp = (value, min, max) => Math.min(max, Math.max(min, value));
const number = i => String(i + 1).padStart(2, "0");
const label = (i, b) => `${number(i)} ${kinds[b.kind]}`;
const tone = b => b.excluded ? "omit-color" : isImage(b) ? "figure-color" : b.kind === "heading" ? "heading-color" : "body-color";
let book, draft, baseline, current = 0, busy = false, conflict = false, zoom = 1;
let drawing = false, drag, typing, retryAction, exporting = false, exportResult;
const undoStack = [], bindings = new Map();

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

async function api(path = "", method = "GET", data) {
  let response;
  try {
    response = await fetch(base + path, { method, mode: "same-origin", redirect: "error", cache: "no-store",
      headers: data ? { "X-Ebkit": "1", "Content-Type": "application/json" } : {},
      signal: AbortSignal.timeout(60000), body: JSON.stringify(data) });
  } catch { throw new Error("连接服务失败或请求超时，请稍后重试。"); }
  const result = await response.json().catch(() => null);
  // Exporting another revision can temporarily occupy the worker without invalidating the draft.
  if (response.status === 409 && !(path === "/export" && result?.detail?.includes("仍在导出"))) conflict = true;
  if (!response.ok || !result) throw new Error(result?.detail || `服务异常（HTTP ${response.status}）`);
  return result;
}

function showError(message = "", retry) {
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
  const disabled = busy || !draft;
  desk.inert = disabled;
  $("#prev").disabled = disabled || conflict || draft.page <= 1;
  $("#next").disabled = disabled || conflict || draft.page >= book.total;
  $("#page").disabled = disabled || conflict;
  $("#next-pending").disabled = true;
  for (const id of ["metadata", "reviewed", "export"]) $("#" + id).disabled = disabled;
  $("#save").disabled = disabled || conflict || !changed;
  $("#reset").disabled = conflict;
  $("#undo").disabled = !undoStack.length;
  $("#state").classList.toggle("dirty", changed || conflict);
  $("#state").textContent = conflict ? "版本冲突" : busy ? "处理中…" : !draft ? "未载入" :
    changed ? "有未保存的修改" : `已保存 · 版本 ${book.revision}`;
  if (!draft) return;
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
}

function install(meta, page) {
  book = meta;
  // Keep binary previews and MathML out of snapshots, undo history and PUT requests.
  for (const block of page.blocks) {
    for (const item of [block, ...(block.inline_formulas || [])]) {
      if (!item.formula) continue;
      const { latex, mode, score, status, reason } = item.formula;
      item.formula = { latex, mode, score, status, reason };
    }
  }
  draft = { page: page.page, blocks: page.blocks, reviewed: !!page.reviewed,
    title: meta.title, author: meta.author, toc: structuredClone(meta.toc) };
  baseline = JSON.stringify(draft);
  undoStack.length = 0;
  typing = null;
  $("#page").value = page.page;
  $("#page").max = book.total;
  $("#total").textContent = `/ ${book.total}`;
  render();
}

function loadImage() {
  paper.hidden = true;
  $("#image-state").hidden = false;
  $("#image-state span").textContent = "正在载入原页…";
  $("#reload-image").hidden = true;
  $("#draw").disabled = true;
  scan.alt = `第 ${draft.page} 页原图`;
  scan.src = `${base}/pages/${draft.page}/image`;
}
scan.onload = () => {
  paper.hidden = false;
  $("#image-state").hidden = true;
  $("#draw").disabled = false;
  fit();
};
scan.onerror = () => {
  $("#image-state span").textContent = "原页图像加载失败，仍可校订文字。";
  $("#reload-image").hidden = false;
};
$("#reload-image").onclick = loadImage;

async function load(page) {
  if (busy) return;
  busy = true;
  update();
  showError();
  $("#loading").hidden = false;
  for (const item of document.querySelectorAll("#loading span")) item.hidden = false;
  $("#loading strong").textContent = `正在读取第 ${page} 页…`;
  try {
    const meta = book || await api();
    page = clamp(page, 1, meta.total);
    const content = await api(`/pages/${page}`);
    if (meta.revision !== content.revision) {
      conflict = true;
      throw new Error("书页与书目信息版本不一致。");
    }
    current = 0;
    zoom = 1;
    setDrawing(false);
    install(meta, content);
    list.scrollTop = 0;
    loadImage();
    $("#loading").hidden = true;
    history.replaceState(null, "", `${location.pathname}?page=${page}`);
  } catch (error) {
    $("#loading").hidden = !!draft;
    for (const item of document.querySelectorAll("#loading span")) item.hidden = true;
    $("#loading strong").textContent = "书页加载失败";
    showError(error.message, () => navigate(page));
  } finally {
    busy = false;
    update();
  }
}

async function navigate(page) {
  if (busy || conflict || $("#confirm").open) return;
  if (draft) {
    $("#page").value = draft.page;
    if (page === draft.page) return;
    commit();
    if (dirty()) {
      const answer = await ask("保存修改后换页？", "未保存的书页、书目和目录修改会在换页时丢失。", "保存并换页", true);
      if (answer !== "discard" && (answer !== "yes" || !await save())) return;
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
  typing = null;
}
function writeText(input, target) {
  if (target.text === input.value) return;
  if (typing !== input) checkpoint();
  typing = input;
  const tokensChanged = target.kind && formulaTokens(target.text).join("") !== formulaTokens(input.value).join("");
  target.text = input.value;
  if (tokensChanged) {
    alignInlineFormulas();
    draft.blocks.forEach((b, i) => inlineControls(list.children[i], b));
  }
}
function commit() {
  endDrag();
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
  if (!conflict && !retryAction) showError();
  const last = undoStack.pop();
  draft = JSON.parse(last.data);
  current = last.index;
  typing = null;
  render();
  reveal(list.children[current]);
}
$("#undo").onclick = undo;
$("#reviewed").onchange = event => {
  checkpoint();
  draft.reviewed = event.target.checked;
  update();
};

const formulaTokens = text => text.match(/⟦公式\d+⟧/g) || [];
function formulas(data) {
  return data.blocks.flatMap(b => formulaTokens(b.text)).sort().join("");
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
  commit();
  if (!reset && !dirty()) return true;
  const empty = draft.blocks.findIndex(b => !isImage(b) && !b.excluded && !b.text.trim());
  if (!reset && empty !== -1) {
    showError(`第 ${empty + 1} 块文字为空，请填写内容、排除或删除该块。`);
    view("editing");
    activate(empty, "editor");
    list.children[empty].querySelector("textarea").focus();
    return false;
  }
  if (!reset && formulas(draft) !== formulas(JSON.parse(baseline))) {
    showError("行内公式占位符被改动，请撤销或补回原来的 ⟦公式…⟧ 标记后再保存。");
    update();
    return false;
  }
  if (!reset && draft.blocks.some(b => isImage(b) && formulaTokens(b.text).length)) {
    showError("请把行内公式标记放回文字段落，图表说明无法保留行内公式。");
    return false;
  }
  showError();
  busy = true;
  update();
  try {
    const { revision } = book;
    const { title, author, toc } = draft;
    const result = reset ? await api("/reset", "POST", { page: draft.page, revision }) :
      await api("", "PUT", { revision, ...draft });
    install(result, { page: draft.page, blocks: result.blocks, reviewed: result.reviewed_pages.includes(draft.page) });
    // Reset only this page. Keep pending book-wide edits in the local draft.
    if (reset) Object.assign(draft, { title, author, toc });
    return true;
  } catch (error) {
    showError(error.message);
    return false;
  } finally {
    busy = false;
    update();
  }
}
$("#save").onclick = () => save();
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
  return { id: crypto.randomUUID(), kind, text: "", box, level: 1, excluded: false, break_before: true };
}
function insert(block) {
  change(() => {
    current = Math.min(current + 1, draft.blocks.length);
    draft.blocks.splice(current, 0, block);
  }, !isImage(block));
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
function makeBlock(b, i) {
  const card = el("article", `block ${tone(b)}`);
  card.setAttribute("aria-label", label(i, b));
  const top = el("div", "tools");
  const kind = select(`第 ${i + 1} 块类型`, kinds, b.kind);
  kind.className = "kind";
  kind.onchange = () => change(() => {
    b.kind = kind.value;
    if (b.kind !== "formula") delete b.formula;
    if (b.kind === "heading") b.level ||= 1;
  });
  top.append(el("span", "index", number(i)), kind);
  if (b.kind === "heading") {
    const level = select("标题级别", levels, b.level);
    level.onchange = () => change(() => { b.level = Number(level.value); });
    top.append(level);
  }
  const exclude = check("排除", b.excluded, value => change(() => { b.excluded = value; }));
  exclude.classList.add("exclude");
  top.append(exclude, ...moveButtons(i, draft.blocks.length, dest => change(() => {
    draft.blocks.splice(i, 1);
    draft.blocks.splice(dest, 0, b);
    current = dest;
  }), () => change(() => { draft.blocks.splice(i, 1); })));
  card.append(top);
  if (hasTable(b)) {
    const info = el("div", "bar table-info");
    info.append(el("span", "hint", "结构表格 · 可直接编辑单元格"), button("改用区域图", () => change(() => {
      b.rows = [];
    })));
    const scroll = el("div", "table-scroll"), table = el("table");
    b.rows.forEach((row, r) => {
      const tr = table.insertRow();
      row.forEach((cell, c) => {
        const td = tr.insertCell();
        td.rowSpan = cell.rowspan;
        td.colSpan = cell.colspan;
        td.append(field(cell, `表格第 ${r + 1} 行第 ${c + 1} 格`));
      });
    });
    scroll.append(table);
    card.append(info, scroll);
  } else if (b.kind === "table") {
    card.append(el("p", "hint", "区域图 · EPUB 将使用原页选框内的表格图像。"));
  }
  if (b.kind === "formula") card.append(formulaControls(b));
  if (isImage(b)) card.append(el("p", "hint", "说明 / 替代文本"));
  if (/⟦[上下]标\d+·/.test(b.text)) card.append(el("p", "hint", "要保留上下标格式，请完整保留 ⟦上标N·内容⟧ 或 ⟦下标N·内容⟧ 标记。"));
  const input = field(b, `${label(i, b)}${isImage(b) ? "替代文本" : "内容"}`, isImage(b) ? "image-text" : b.kind);
  input.placeholder = isImage(b) ? "简述图表或公式的内容…" : "输入文字…";
  card.append(input);
  inlineControls(card, b);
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
    const second = { ...b, id: crypto.randomUUID(), text: b.text.slice(pos), break_before: true };
    const [x, y, right, bottom] = b.box;
    if (bottom - y > 1) {
      const mid = clamp(Math.round(y + (bottom - y) * pos / b.text.length), y + 1, bottom - 1);
      second.box = [x, mid, right, bottom];
      b.box = [x, y, right, mid];
    }
    b.text = b.text.slice(0, pos);
    delete second.inline_formulas;
    draft.blocks.splice(++current, 0, second);
    alignInlineFormulas();
  }, true);
}
function merge(b, next) {
  change(() => {
    const space = /[a-z\d]$/i.test(b.text) && /^[a-z\d]/i.test(next.text) ? " " : "";
    b.text += space + next.text;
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
  group.append(el("p", "hint", "请保留行内公式标记，勿拆开或删除。"));
  for (const item of b.inline_formulas || []) {
    if (b.text.includes(item.token)) group.append(formulaControls(item, true));
  }
  card.append(group);
}

// Only the explicit choice below enters the draft. Keep previews and MathML local to this dialog.
function editFormula(target, inline, trigger) {
  commit();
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
function extractText(b) {
  commit();
  const input = $("#extracted"), msg = $("#extract-message"), apply = $("#apply-text");
  const buttons = [$("#read-layer"), $("#read-ocr")];
  const guarded = /⟦公式\d+⟧/.test(b.text) || hasTable(b) || !!b.formula;
  input.value = "";
  apply.disabled = true;
  apply.textContent = guarded ? "在下方插入正文" : isImage(b) ? "替换为正文" : "替换本块文字";
  msg.textContent = "请选择提取方式。确认前不会改变原内容。";
  input.disabled = false;
  input.oninput = () => { apply.disabled = !input.value.trim(); };
  buttons.forEach((btn, i) => {
    btn.disabled = false;
    btn.onclick = async () => {
      const token = crypto.randomUUID();
      extractDialog.dataset.request = token;
      buttons.forEach(x => { x.disabled = true; });
      apply.disabled = input.disabled = true;
      msg.textContent = "正在本机提取…";
      try {
        const res = await api(`/pages/${draft.page}/extract`, "POST", {box: b.box, mode: i ? "ocr" : "pdf"});
        if (extractDialog.dataset.request !== token) return;
        input.value = res.text;
        msg.textContent = res.text ? "请核对识别结果，可修改后再应用。" : "没有提取到文字，请换一种方式或调整选框。";
      } catch (error) {
        if (extractDialog.dataset.request === token) msg.textContent = error.message;
      } finally {
        if (extractDialog.dataset.request === token) {
          buttons.forEach(x => { x.disabled = false; });
          input.disabled = false;
          input.oninput();
        }
      }
    };
  });
  apply.onclick = () => {
    const text = input.value.trim();
    if (!text) return;
    extractDialog.close();
    if (guarded) insert({...createBlock("paragraph", [...b.box]), text});
    else change(() => {
      if (isImage(b)) { b.kind = "paragraph"; delete b.rows; }
      b.text = text;
      b.excluded = false;
    }, true);
    view("editing");
  };
  extractDialog.onclose = () => { delete extractDialog.dataset.request; };
  extractDialog.showModal();
}
function tools() {
  const b = draft.blocks[current], next = draft.blocks[current + 1];
  selection.replaceChildren();
  if (!b) { selection.textContent = "可添加段落，或在原页上画框。"; return; }
  selection.append(el("strong", "", label(current, b)));
  selection.append(button("提取文字", () => extractText(b)));
  if (isImage(b)) {
    selection.append(el("span", "hint", hasTable(b) ? "结构表格按单元格文字导出" : "在原页拖动图框或四角调整区域"));
    return;
  }
  if (b.kind === "heading") selection.append(button("添加书签", () => openBook(b)));
  else {
    const join = button("合并下段", () => merge(b, next));
    join.disabled = !next || isImage(next) || next.kind === "heading" || next.excluded !== b.excluded;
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
  if (index !== current || !from) {
    for (const group of [list, regions]) {
      group.children[current]?.classList.remove("active");
      group.children[index]?.classList.add("active");
    }
    current = index;
    tools();
  }
  if (from === "editor") reveal(regions.children[index]);
  if (from === "image") reveal(list.children[index]);
}
function render() {
  bindings.clear();
  current = clamp(current, 0, Math.max(0, draft.blocks.length - 1));
  list.replaceChildren(...draft.blocks.map(makeBlock));
  if (!draft.blocks.length) list.append(el("div", "placeholder", "本页暂无内容。添加段落，或在原页画框添加图表。"));
  $("#block-count").textContent = draft.blocks.length;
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
}
function zoomTo(value) {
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
  if (id === "editing") setDrawing(false);
  requestAnimationFrame(() => reveal((id === "original" ? regions : list).children[current]));
}
$("#original").onclick = () => view("original");
$("#editing").onclick = () => view("editing");
function position(node, [x, y, right, bottom]) {
  node.style.left = `${x / 10}%`;
  node.style.top = `${y / 10}%`;
  node.style.width = `${(right - x) / 10}%`;
  node.style.height = `${(bottom - y) / 10}%`;
}
function moveBox([x, y, r, b], dx, dy, handle) {
  if (!handle) {
    dx = clamp(dx, -x, 1000 - r);
    dy = clamp(dy, -y, 1000 - b);
    return [x + dx, y + dy, r + dx, b + dy];
  }
  if (handle.includes("w")) x = clamp(x + dx, 0, r - 1);
  if (handle.includes("e")) r = clamp(r + dx, x + 1, 1000);
  if (handle.includes("n")) y = clamp(y + dy, 0, b - 1);
  if (handle.includes("s")) b = clamp(b + dy, y + 1, 1000);
  return [x, y, r, b];
}
const formulaBoxWarning = "公式选框已改变，旧识别结果已清除。请重新识别，或撤销选框修改。";
function applyBox(b, box) {
  if (!box.some((v, i) => v !== b.box[i])) return;
  checkpoint();
  b.box = box;
  if (b.kind === "formula" && b.formula) {
    delete b.formula;
    list.children[draft.blocks.indexOf(b)].querySelector(".formula-info").replaceWith(formulaControls(b));
    showError(formulaBoxWarning);
  }
  update();
}
function renderBoxes() {
  regions.replaceChildren(...draft.blocks.map((b, i) => {
    const node = el("button", `region ${tone(b)}`);
    position(node, b.box);
    node.append(el("span", "", i + 1));
    node.title = label(i, b) + (isImage(b) ? " · 方向键移动，Shift + 方向键调整大小" : "");
    node.setAttribute("aria-label", node.title);
    node.dataset.index = i;
    if (isImage(b)) {
      node.classList.add("movable");
      for (const corner of ["nw", "ne", "sw", "se"]) {
        const handle = el("i");
        handle.dataset.handle = corner;
        node.append(handle);
      }
      node.onkeydown = event => {
        const delta = { ArrowUp: [0, -2], ArrowDown: [0, 2], ArrowLeft: [-2, 0], ArrowRight: [2, 0] }[event.key];
        if (!delta) return;
        event.preventDefault();
        applyBox(b, moveBox(b.box, ...delta, event.shiftKey ? "se" : ""));
        position(node, b.box);
      };
    }
    node.onfocus = () => activate(i, "image");
    node.onclick = () => { if (!drawing) activate(i, "image"); };
    return node;
  }));
}
function setDrawing(active) {
  drawing = active;
  if (active) $("#boxes").checked = true;
  regions.hidden = !$("#boxes").checked;
  regions.classList.toggle("drawing", active);
  $("#draw").setAttribute("aria-pressed", active);
  $("#draw-help").hidden = !active;
  $("#legend").hidden = active;
}
$("#boxes").onchange = () => setDrawing(false);
$("#draw").onclick = () => setDrawing(!drawing);
$("#cancel-draw").onclick = () => setDrawing(false);
function point(event) {
  const rect = paper.getBoundingClientRect();
  return [clamp(Math.round((event.clientX - rect.left) * 1000 / rect.width), 0, 1000),
    clamp(Math.round((event.clientY - rect.top) * 1000 / rect.height), 0, 1000)];
}
regions.onpointerdown = event => {
  if (event.button !== 0 || !event.isPrimary || drag) return;
  let node = event.target.closest(".region");
  if (drawing) {
    node = el("div", "region figure-color preview");
    regions.append(node);
  } else {
    if (!node) return;
    activate(Number(node.dataset.index), "image");
    if (!node.classList.contains("movable")) return;
  }
  event.preventDefault();
  const [x, y] = point(event);
  drag = { id: event.pointerId, node, x, y, drawing, handle: event.target.dataset.handle, block: draft.blocks[current] };
  regions.setPointerCapture(event.pointerId);
};
regions.onpointermove = event => {
  if (drag?.id !== event.pointerId) return;
  const [x, y] = point(event), { x: x0, y: y0 } = drag;
  drag.box = drag.drawing ? [Math.min(x, x0), Math.min(y, y0), Math.max(x, x0), Math.max(y, y0)] :
    moveBox(drag.block.box, x - x0, y - y0, drag.handle);
  position(drag.node, drag.box);
};
function endDrag(cancel = false) {
  if (!drag) return;
  const { node, block, box, drawing: creating, id } = drag;
  drag = null;
  if (regions.hasPointerCapture(id)) regions.releasePointerCapture(id);
  if (creating) {
    node.remove();
    if (cancel || !box || box[2] - box[0] < 4 || box[3] - box[1] < 4) return;
    setDrawing(false);
    insert(createBlock($("#draw-kind").value, box));
  } else if (!cancel && box) {
    applyBox(block, box);
  } else position(node, block.box);
}
regions.onpointerup = event => { if (drag?.id === event.pointerId) endDrag(); };
regions.onlostpointercapture = event => { if (drag?.id === event.pointerId) endDrag(true); };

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

function downloads() {
  const revisions = new Set(book.exports.map(entry => entry.revision));
  if (exportResult?.status === "done") revisions.add(exportResult.revision);
  $("#downloads").replaceChildren(...[...revisions].sort((a, b) => b - a).map(rev => {
    const row = el("div", "download");
    row.append(el("strong", "", `版本 ${rev}${rev === book.revision && !dirty() ? " · 当前" : ""}`));
    const choices = [["epub", "EPUB"], ["pdf", "PDF"], ["report", "报告"]];
    if (book.formula_exports?.includes(rev) || (exportResult?.revision === rev && exportResult.has_formulas)) {
      choices.push(["formulas", "公式包"]);
    }
    for (const [key, text] of choices) {
      const link = el("a", "", text);
      link.href = `${base}/exports/${encodeURIComponent(rev)}/${key}`;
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
$("#export").onclick = () => {
  commit();
  if (!exporting) exportState(conflict ? "版本冲突，请重新载入。" : dirty() ? "将先保存当前修改，再导出全书。" : `可导出全书 · 版本 ${book.revision}`);
  else downloads();
  exportDialog.showModal();
};
$("#start-export").onclick = async () => {
  if (exporting || conflict || busy) return;
  $("#start-export").disabled = true;
  if (dirty() && !await save()) { exportDialog.close(); return; }
  exporting = true;
  $("#progress").value = 0;
  exportState("正在提交导出任务…");
  try {
    let result = await api("/export", "POST", { revision: book.revision });
    while (["queued", "running"].includes(result.status)) {
      $("#progress").value = result.progress || 0;
      exportState(`版本 ${result.revision} · ${result.stage || "正在导出"} ${Math.round(result.progress || 0)}%`);
      await new Promise(resolve => setTimeout(resolve, 1200));
      result = await api("/export");
    }
    if (result.status !== "done") throw new Error(result.error || "导出失败，请重试。");
    exportResult = result;
    exporting = false;
    exportState(`已完成 · 版本 ${result.revision}，请选择下载格式。`);
  } catch (error) {
    exporting = false;
    exportState(error.message, true);
    if (conflict) { showError(error.message); update(); }
  }
};

window.addEventListener("beforeunload", event => {
  if (!dirty() && !bookDialog.open && !formulaChanged()) return;
  event.preventDefault();
  event.returnValue = "";
});
document.addEventListener("keydown", event => {
  if (event.isComposing) return;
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
});
const initial = Number(new URLSearchParams(location.search).get("page"));
load(Number.isInteger(initial) && initial > 0 ? initial : 1);
