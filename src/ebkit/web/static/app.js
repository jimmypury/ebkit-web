"use strict";

const $ = selector => document.querySelector(selector);
const element = (tag, className = "", text = "") => {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
};

function icon(name) {
  const namespace = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(namespace, "svg");
  const use = document.createElementNS(namespace, "use");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", `#icon-${name}`);
  svg.append(use);
  return svg;
}

function message(node, text = "") {
  node.hidden = !text;
  node.textContent = text;
}

async function api(path, method = "GET", payload) {
  const headers = method === "GET" ? {} : { "X-Ebkit": "1" };
  if (method !== "GET" && settings) headers["X-Ebkit-Settings"] = settings.revision;
  if (path.endsWith("/retry") && payload?.confirm_remote) headers["X-Ebkit-Confirm-Remote"] = "1";
  if (payload) headers["Content-Type"] = "application/json";
  let response;
  try {
    response = await fetch(`/api/${path}`, {
      method, headers, body: JSON.stringify(payload), cache: "no-store", mode: "same-origin",
      redirect: "error", signal: AbortSignal.timeout(path.startsWith("test/") ? 165000 : 30000),
    });
  } catch {
    throw new Error("无法连接服务或请求超时，请稍后重试。");
  }
  const result = await response.json().catch(() => null);
  if (!response.ok || !result) throw new Error(result?.detail || `服务返回异常（HTTP ${response.status}）`);
  return result;
}

// Model secrets are write-only. Rebuild each form from the public settings on open.
const settingsDialog = $("#settings");
const settingsError = $("#settings-error");
const drop = $("#drop");
const roles = {
  vision: ["识图模型", "发送缺少可用文字的书页图片，每页最多调用一次。长篇扫描书的费用可能较高。测试使用合成图片。"],
  decision: ["决策模型", "发送候选标题和页码，筛选章节并确定层级。每本书最多调用一次。测试使用示例标题。"],
};
const layoutModels = { "pp-doclayout-v3": "PP-DocLayoutV3", "doclayout-yolo": "DocLayout-YOLO" };
const layoutName = engine => engine === "rules" ? "本地规则" : layoutModels[engine] || engine;
const layoutSelect = $("#layout-engine");
const ocrSelect = $("#ocr-engine"), testOcr = $("#test-ocr"), ocrResult = $("#ocr-result");
const ocrNames = { rapidocr: "RapidOCR", hybrid: "智能混合 OCR", "deepseek-ocr-2": "DeepSeek-OCR 2", "glm-ocr": "GLM-OCR", remote: "远程多模态 LLM" };
const ocrName = id => ocrNames[id] || id;
const legacyNote = "当前服务仅支持原有识图设置。请重启 ebkit Web 并刷新页面，以选择 OCR 引擎。";
let probeVersion = 0;
let settings;

function showMode(data) {
  settings = data;
  message($("#layout-mode"), data.layout?.active ? `版面 · ${layoutName(data.layout.active)}` : "");
  const mode = $("#mode");
  const external = data.vision.enabled || data.decision.enabled;
  const engine = data.ocr?.engines.find(item => item.id === data.ocr.engine);
  const missing = !data.vision.enabled && !(data.ocr ? engine?.available : data.local_ocr);
  const recognition = data.ocr ? ocrName(data.ocr.engine)
    : data.vision.enabled ? "识图模型" : missing ? "本地 OCR 不可用" : "本地 OCR";
  mode.className = missing ? "warn" : "ready";
  mode.textContent = recognition + (data.decision.enabled ? " + 决策模型" : "");
  const notes = [];
  if (!data.ocr) notes.push(legacyNote);
  if (missing) notes.push(data.ocr ? `${recognition} 暂不可用，请在模型设置中检查安装状态或切换引擎。`
    : "未检测到本地中英文 OCR，请在转换扫描件前配置识图模型。");
  if (external) {
    const content = [data.vision.enabled && "书页图片", data.decision.enabled && "候选标题与页码"];
    const model = data.vision.enabled && data.ocr ? `（OCR 使用 ${data.vision.model}）` : "";
    notes.push(`远程模型将接收${content.filter(Boolean).join("、")}${model}，可能产生费用。`);
  }
  message($("#model-notice"), notes.join(""));
  drop.disabled = false;
  selection.paint();
}

async function loadSettings() {
  $("#open-settings").disabled = true;
  drop.disabled = true;
  try {
    showMode(await api("settings"));
  } catch (error) {
    $("#mode").className = "warn";
    $("#mode").textContent = "设置读取失败";
    message($("#model-notice"), `${error.message} 点击“模型设置”重新读取，确认发送范围后即可上传。`);
  } finally {
    $("#open-settings").disabled = false;
  }
}

function renderLayout(layout) {
  $("#layout").hidden = !layout;
  if (!layout) return;
  const models = Object.keys(layoutModels);
  const installed = models.filter(id => layout.installed.includes(id));
  const automatic = layout.engine === "auto" ? layout.active : installed[0] || "rules";
  layoutSelect.replaceChildren(new Option(`自动（${layoutName(automatic)}）`, "auto"));
  for (const id of models) {
    const available = installed.includes(id);
    const option = new Option(layoutName(id) + (available ? "" : "（未安装）"), id);
    option.disabled = !available;
    layoutSelect.add(option);
  }
  layoutSelect.add(new Option(layoutName("rules"), "rules"));
  layoutSelect.value = layout.engine;
  message($("#layout-installed"), installed.length ? "" : "尚未安装版面模型，安装后刷新页面。");
  $("#layout-install").hidden = installed.length > 0;
}
layoutSelect.addEventListener("change", () => message(settingsError));

function updateSave() {
  $("#save").disabled = testOcr.hasAttribute("aria-busy") || Boolean($("#models fieldset:disabled"));
}

function resetProbe(changed = false) {
  // Invalidate a pending test even when the user switches away and back to the same engine.
  probeVersion++;
  const pending = testOcr.hasAttribute("aria-busy");
  testOcr.removeAttribute("aria-busy");
  testOcr.disabled = ocrSelect.selectedOptions[0]?.disabled || !ocrSelect.value;
  ocrResult.className = "test-result";
  ocrResult.textContent = pending && changed ? "设置已修改，将忽略上次测试结果。可重新测试当前引擎。" : "";
  message(settingsError);
  updateSave();
}

function selectOcr() {
  const id = ocrSelect.value, remote = id === "remote";
  const unavailable = !id || ocrSelect.selectedOptions[0].disabled;
  $("#fallback-option").hidden = id === "rapidocr";
  $("#resident-option").hidden = remote || id === "rapidocr" || !Object.hasOwn(settings.ocr, "resident");
  message($("#resident-hint"), settings.ocr.server_available ? "" :
    "缺少 llama-server，将逐页加载。运行 ebkit-ocr runtime 可更新。");
  $("#ocr-remote").hidden = !remote;
  $("#vision").disabled = !remote;
  $("#ocr-info").classList.toggle("caution", remote || unavailable);
  $("#ocr-info").textContent = remote ? "需支持图片输入和行坐标 JSON 的 OpenAI Chat 接口。会发送待识别书页，转换和测试可能收费。"
    : unavailable ? "引擎不可用，请安装或切换引擎。"
    : id === "rapidocr" ? "本机识别，适合中英文扫描页。"
    : id === "hybrid" ? "RapidOCR 初识，低分或异常文字由本机专用模型复核。"
    : "本机转录较慢，未匹配的行保留 RapidOCR 结果。";
  resetProbe(true);
}

function renderOcr(ocr) {
  $("#ocr").hidden = !ocr;
  $("#local-mode").hidden = $("#legacy-notice").hidden = !!ocr;
  if (!ocr) {
    $("#local-mode").textContent = legacyNote + (settings.local_ocr ? "未启用远程识图时，默认使用本地中英文 OCR。"
      : "本地中英文 OCR 不可用。转换扫描件前，请先启用识图模型。");
    return;
  }
  const status = $("#ocr-engines");
  status.replaceChildren();
  ocrSelect.replaceChildren();
  const local = ocr.engines.filter(item => item.id !== "remote");
  for (const item of local) {
    const option = new Option(item.name + (item.available ? "" : "（不可用）"), item.id);
    option.disabled = !item.available;
    ocrSelect.add(option);
    const row = element("div", "engine-status");
    row.append(element("strong", "", item.name), element("span", item.available ? "status" : "status failed", item.available ? "可用" : "不可用"));
    if (item.detail) row.append(element("p", "model-info", item.detail));
    if (!item.available && item.install) row.append(element("code", "", item.install));
    status.append(row);
  }
  if (local.some(item => !item.available)) {
    status.append(element("p", "model-info", "请在运行 ebkit 的主机上安装，完成后刷新页面。"));
  }
  ocrSelect.add(new Option(ocrName("remote"), "remote"));
  ocrSelect.value = ocr.engine;
  $("#ocr-install").open = !!ocrSelect.selectedOptions[0]?.disabled;
  $("#ocr-fallback").checked = ocr.fallback;
  $("#ocr-resident").checked = !!ocr.resident;
  $("#ocr-remote").replaceChildren(renderModel("vision"));
  selectOcr();
}
ocrSelect.addEventListener("change", selectOcr);
$("#ocr-remote").addEventListener("input", () => resetProbe(true));
testOcr.addEventListener("click", async () => {
  const engine = ocrSelect.value, body = { engine };
  if (engine === "remote") {
    if (!$("#vision").elements.api_url.reportValidity()) return;
    body.vision = modelPayload("vision");
  }
  const version = ++probeVersion;
  testOcr.disabled = true;
  testOcr.setAttribute("aria-busy", "true");
  updateSave();
  ocrResult.className = "test-result";
  ocrResult.textContent = `正在用 ${ocrName(engine)} 识别合成图片…`;
  let outcome;
  try {
    outcome = await api("test/ocr", "POST", body);
  } catch (error) {
    outcome = { ok: false, message: error.message };
  }
  if (version !== probeVersion) return;
  resetProbe();
  ocrResult.className = `test-result ${outcome.ok ? "success" : "error"}`;
  ocrResult.textContent = `${ocrName(engine)} 测试${outcome.ok ? "成功" : "失败"}。${outcome.message}`;
});

function modelPayload(role) {
  const fields = document.getElementById(role).elements;
  const vision = role === "vision" && settings.ocr;
  if (vision && ocrSelect.value !== "remote") {
    const { api_url, model } = settings.vision;
    return { enabled: false, api_url, model };
  }
  const config = {
    enabled: vision ? true : fields.enabled.checked,
    api_url: fields.api_url.value.trim(),
    model: fields.model.value.trim(),
  };
  if (fields.clear_key.checked) config.clear_key = true;
  else if (fields.api_key.value.trim()) config.api_key = fields.api_key.value.trim();
  return config;
}

function renderModel(role) {
  const group = $("#model-fields").content.firstElementChild.cloneNode(true);
  const [name, description] = roles[role];
  const saved = settings[role];
  const fields = group.elements;
  const test = group.querySelector(".test");
  const result = group.querySelector(".test-result");
  group.id = role;
  group.setAttribute("aria-label", name);
  group.querySelector("h3").textContent = name;
  group.querySelector(".model-info").textContent = description;
  fields.enabled.checked = saved.enabled;
  fields.api_url.value = saved.api_url;
  fields.model.value = saved.model;
  group.querySelector(".clear").hidden = !saved.key_set;
  function updateKeyHint() {
    fields.api_key.disabled = fields.clear_key.checked;
    if (fields.clear_key.checked) fields.api_key.value = "";
    const changed = fields.api_url.value.trim() !== saved.api_url;
    fields.api_key.placeholder = !saved.key_set ? "输入密钥" : fields.clear_key.checked ? "保存后清除"
      : changed ? "地址已修改，请重新填写密钥" : "已保存，留空保留";
  }
  updateKeyHint();
  group.addEventListener("input", () => {
    result.textContent = "";
    message(settingsError);
    updateKeyHint();
  });
  if (role === "vision" && settings.ocr) {
    group.setAttribute("aria-label", "远程视觉模型");
    group.querySelector(".bar").remove();
    group.querySelector(".model-info").remove();
    test.remove();
    result.remove();
    return group;
  }
  if (role === "decision" && settings.ocr) group.querySelector(".model-info").textContent =
    "启用后发送候选标题和页码到远程服务生成目录。测试使用示例标题，调用可能收费。";
  test.addEventListener("click", async () => {
    if (!fields.api_url.reportValidity()) return;
    const config = modelPayload(role);
    group.disabled = true;
    $("#save").disabled = true;
    test.textContent = "正在测试…";
    result.textContent = "";
    try {
      const outcome = await api(`test/${role}`, "POST", config);
      result.className = `test-result ${outcome.ok ? "success" : "error"}`;
      result.textContent = outcome.message;
    } catch (error) {
      result.className = "test-result error";
      result.textContent = error.message;
    } finally {
      group.disabled = false;
      test.textContent = "测试连接";
      if (group.isConnected) updateSave();
    }
  });
  return group;
}

$("#open-settings").addEventListener("click", async () => {
  if (!settings) await loadSettings();
  if (!settings) return;
  renderLayout(settings.layout);
  renderOcr(settings.ocr);
  $("#models").replaceChildren(...(settings.ocr ? ["decision"] : Object.keys(roles)).map(renderModel));
  message(settingsError);
  $("#save").disabled = false;
  settingsDialog.showModal();
  $(".dialog-content").scrollTop = 0;
});
settingsDialog.querySelectorAll("[data-close]").forEach(button => {
  button.addEventListener("click", () => settingsDialog.close());
});
function clearModels() {
  $("#models").replaceChildren();
  $("#ocr-remote").replaceChildren();
  resetProbe();
}
settingsDialog.addEventListener("close", clearModels);
window.addEventListener("pagehide", () => {
  if (settingsDialog.open) settingsDialog.close();
  clearModels();
});
settingsDialog.addEventListener("cancel", event => {
  if ($("#save").getAttribute("aria-busy") === "true") event.preventDefault();
});
$("#settings-form").addEventListener("submit", async event => {
  event.preventDefault();
  const save = $("#save");
  if (save.disabled) return;
  const body = { vision: modelPayload("vision"), decision: modelPayload("decision") };
  if (settings.ocr) body.ocr = { engine: ocrSelect.value, fallback: $("#ocr-fallback").checked };
  if (body.ocr && !$("#resident-option").hidden) body.ocr.resident = $("#ocr-resident").checked;
  // A previously selected model may have been removed since the last save.
  if (settings.layout && layoutSelect.selectedOptions[0]?.disabled === false) {
    body.layout = { engine: layoutSelect.value };
  }
  const controls = settingsDialog.querySelectorAll("button:enabled, fieldset:enabled");
  controls.forEach(control => { control.disabled = true; });
  save.setAttribute("aria-busy", "true");
  save.textContent = "正在保存…";
  message(settingsError);
  try {
    showMode(await api("settings", "PUT", body));
    settingsDialog.close();
    $("#updates").textContent = "模型设置已保存";
  } catch (error) {
    message(settingsError, error.message);
  } finally {
    controls.forEach(control => { control.disabled = false; });
    save.removeAttribute("aria-busy");
    save.textContent = "保存设置";
  }
});

// Browser-side uploads and server-side conversion jobs share one task list.
const labels = {
  waiting: "等待上传", uploading: "正在上传", queued: "排队中", running: "转换中",
  done: "已完成", failed: "失败", cancelled: "已取消",
};
const active = job => ["waiting", "uploading", "queued", "running"].includes(job.status);
const pathFor = job => `jobs/${encodeURIComponent(job.id)}`;
const uploads = [];
const pending = new Set();
const filter = $("#filter");
const list = $("#jobs");
const jobsError = $("#jobs-error");
const dateFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" });
let jobs = [];
let loaded = false;
let version = 0;
let timer;
let polling = false;
const selection = createJobSelection({list, filter, pending, labels, active, element, api,
  settings: () => settings, runJob, refresh, renderJobs, remotePolicy, validPages});

function describe(job) {
  const parts = [];
  if (job.created_at && Number.isFinite(Date.parse(job.created_at))) parts.push(dateFormat.format(new Date(job.created_at)));
  if (job.incremental) parts.push("增量转换");
  if (active(job)) {
    if (job.stage) parts.push(job.stage);
    if (job.progress != null) parts.push(`${job.progress}%`);
  }
  const report = job.report;
  if (report) {
    parts.push(`${report.pages} 页`);
    if (report.text_pages > 0 && report.text_pages < report.pages) parts.push(`${report.pages - report.text_pages} 页无文字`);
    if (report.bookmarks) parts.push(`${report.bookmarks} 个书签`);
    const fallback = report.ocr_summary?.fallback_pages?.length;
    if (fallback) parts.push(`OCR 回退 ${fallback} 页`);
    const review = report.formula_summary?.review_pages?.length;
    if (review) parts.push(`公式待核对 ${review} 页`);
  }
  return parts.join(" · ");
}

function jobDetails(job) {
  const report = job.report;
  if (!report) return null;
  const warnings = report.warnings || [];
  const parts = [];
  if (job.refresh_pages?.length) parts.push(`指定 OCR ${job.refresh_pages.length} 页`);
  if (report.outline_source) parts.push(`书签来源 ${report.outline_source}`);
  if (report.ocr_pages) parts.push(`OCR ${report.ocr_pages} 页`);
  const reused = report.checkpoints?.reused;
  if (reused?.native) parts.push(`复用页面分析 ${reused.native} 页`);
  if (reused?.ocr) parts.push(`复用 OCR ${reused.ocr} 页`);
  if (reused?.layout) parts.push(`复用版面 ${reused.layout} 页`);
  if (reused?.formula) parts.push(`复用公式 ${reused.formula} 项`);
  const ocr = report.ocr_summary;
  if (ocr && (ocr.attempted || reused?.ocr)) {
    const used = Object.entries(ocr.used || {}).map(([id, count]) => `${ocrName(id)} ${count} 页`);
    if (ocr.attempted) parts.push(`${ocrName(ocr.engine)} 尝试 ${ocr.attempted} 页`);
    if (used.length) parts.push(`实际使用 ${used.join("、")}`);
    if (ocr.alignment?.anchor_lines) {
      const a = ocr.alignment;
      parts.push(`专用模型匹配 ${a.matched_lines}/${a.anchor_lines} 行，自动改字 ${a.auto_corrected_lines} 行`);
    }
    if (ocr.uncertain_pages?.length) parts.push(`识别分歧 ${ocr.uncertain_pages.length} 页，请查看质量检查`);
    const fallback = ocr.fallback_pages || [];
    if (fallback.length && fallback.length <= 5) parts.push(`回退页码 ${fallback.join("、")}`);
  }
  if (report.layout_engine) {
    const count = report.layout_engine !== "rules" && report.layout_model_pages != null
      ? ` ${report.layout_model_pages} 页` : "";
    parts.push(`版面 ${layoutName(report.layout_engine)}${count}`);
  }
  const layout = report.epub_layout;
  if (layout) {
    const describeCounts = entries => entries.filter(([, n]) => n).map(([label, n]) => `${label} ${n}`).join("、");
    const contents = describeCounts([["插图", layout.figure], ["表格", layout.table],
      ["公式", (layout.formula || 0) + (layout.inline_math || 0)]]);
    const margins = describeCounts([["页眉", layout.headers], ["页脚", layout.footers], ["页码", layout.page_numbers]]);
    if (contents) parts.push(`EPUB ${contents}`);
    if (layout.margins) parts.push(`EPUB 已排除 ${margins || `${layout.margins} 项页边内容`}`);
  }
  if (report.formula_summary?.total) parts.push(`MathML ${report.formula_summary.mathml}/${report.formula_summary.total}`);
  if (report.vision_calls) parts.push(`识图 ${report.vision_calls} 次`);
  if (report.decision_calls) parts.push(`决策 ${report.decision_calls} 次`);
  if (!parts.length && !warnings.length) return null;
  const details = element("details", "job-details");
  const summary = element("summary", "", "转换详情");
  if (warnings.length) {
    const badge = element("span", "job-warning", `${warnings.length} 条警告`);
    badge.prepend(icon("warning"));
    summary.append(badge);
  }
  details.append(summary, ...warnings.map(text => element("p", "job-warning", text)));
  if (parts.length) details.append(element("p", "meta", parts.join(" · ")));
  return details;
}

function renderJob(job) {
  const row = element("li");
  const book = element("span", "book");
  book.append(icon("book"));
  const body = element("div");
  const title = element("div", "job-title");
  title.append(element("strong", "", job.name), element("span", `status ${job.status}`, labels[job.status]));
  if (job.report?.text_pages === 0) title.append(element("strong", "caution", "无可复制文字"));
  body.append(title, element("div", "meta", describe(job)));
  const details = jobDetails(job);
  if (details) body.append(details);
  if (job.error) body.append(element("p", "error", job.error));
  if (active(job) && job.progress != null) {
    const progress = element("progress");
    progress.max = 100;
    progress.value = job.progress;
    progress.setAttribute("aria-label", `${job.name} ${labels[job.status]}`);
    body.append(progress);
  }
  const actions = element("div", "actions");
  function action(label, handler, remove = false) {
    const button = element("button", "btn", label);
    button.disabled = selection.busy || pending.has(job.id);
    if (remove) {
      button.classList.add("plain", "square");
      button.title = label;
      button.setAttribute("aria-label", `${label} ${job.name}`);
      button.replaceChildren(icon("trash"));
    }
    button.addEventListener("click", handler);
    actions.append(button);
  }
  if (job.status === "done") {
    const proof = element("a", "btn proof-link", "校订");
    const firstReview = job.report?.formula_summary?.review_pages?.[0];
    proof.href = `/proof/${encodeURIComponent(job.id)}` + (firstReview ? `?page=${firstReview}` : '');
    proof.setAttribute("aria-label", `校订 ${job.name}`);
    actions.append(proof);
    const quality = element("a", "btn", "质量检查");
    quality.href = `/proof/${encodeURIComponent(job.id)}?quality=1`;
    quality.setAttribute("aria-label", `质量检查 ${job.name}`);
    actions.append(quality);
    const choices = [["pdf", "PDF"], ["epub", "EPUB"], ["report", "报告"]];
    if (job.report?.formula_summary?.total) choices.push(["formulas", "公式包"]);
    for (const [type, label] of choices) {
      const link = element("a", "btn", label);
      link.href = `/api/${pathFor(job)}/download/${type}`;
      link.download = "";
      link.setAttribute("aria-label", `下载 ${label} · ${job.name}`);
      link.prepend(icon("download"));
      actions.append(link);
    }
    action("本地重排", () => changeJob(job, "reflow"));
    actions.lastElementChild.title = "按当前版面设置从现有 PDF 生成新任务，保留原结果，不调用远程模型";
    action("增量转换", () => confirmConversion(job, "incremental"));
  }
  if (job.local) {
    if (job.status === "failed" && job.file) action("重试", () => changeJob(job, "retry"));
    if (job.status === "uploading" && job.progress === 100) {
      actions.append(element("span", "meta", "等待服务器确认"));
    } else action(active(job) ? "取消" : "移除", () => changeJob(job, active(job) ? "cancel" : "delete"), !active(job));
  } else if (active(job)) {
    action("取消", () => changeJob(job, "cancel"));
  } else {
    if (job.status !== "done" && !job.damaged) action("继续转换", () => confirmConversion(job, "retry"));
    action("删除", () => confirmDelete(job), true);
  }
  row.append(selection.checkbox(job), book, body, actions);
  return row;
}

function renderJobs() {
  const all = [...uploads, ...jobs];
  message($("#count"), loaded || all.length ? String(all.length) : "");
  const visible = all.filter(job => filter.value === "all" ||
    (filter.value === "active" ? active(job) : job.status === filter.value));
  const empty = $("#empty");
  empty.hidden = visible.length > 0;
  if (!visible.length) {
    $("#empty strong").textContent = !loaded ? (jobsError.hidden ? "正在加载任务…" : "暂时无法读取任务")
      : all.length ? "没有符合条件的任务" : "还没有转换任务";
  }
  // Preserve expanded details, text selection and keyboard focus during polling.
  const rows = new Map(Array.from(list.children, row => [row.dataset.key, row]));
  visible.forEach((job, index) => {
    const key = selection.key(job);
    const old = rows.get(key);
    rows.delete(key);
    const signature = JSON.stringify(job, (key, value) => key === "request" || key === "file" ? undefined : value)
      + pending.has(job.id) + selection.busy;
    let row = old;
    if (!old || signature !== old.signature) {
      row = renderJob(job);
      row.dataset.key = key;
      row.signature = signature;
      const warnings = old?.querySelector("details");
      if (warnings && row.querySelector("details")) row.querySelector("details").open = warnings.open;
      const focused = old?.contains(document.activeElement);
      const checking = focused && document.activeElement.matches(".job-check");
      old?.replaceWith(row);
      if (focused) (row.querySelector(checking ? ".job-check" : "button:not(:disabled), a") || filter).focus({ preventScroll: true });
    }
    if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null);
  });
  rows.forEach(row => row.remove());
  selection.update(visible);
}

async function refresh(manual = false) {
  if (polling) return;
  clearTimeout(timer);
  polling = true;
  const snapshot = version;
  if (manual) $("#refresh").classList.add("busy");
  try {
    const data = await api("jobs");
    if (snapshot === version) {
      const previous = new Map(jobs.map(job => [job.id, job.status]));
      jobs = data.jobs;
      loaded = true;
      if (manual || jobsError.dataset.retry) message(jobsError);
      delete jobsError.dataset.retry;
      const changed = jobs.filter(job => previous.has(job.id) && previous.get(job.id) !== job.status);
      if (changed.length) $("#updates").textContent = changed.map(job => `${job.name} ${labels[job.status]}`).join("，");
    }
  } catch (error) {
    message(jobsError, `任务列表更新失败。${error.message}`);
    jobsError.dataset.retry = "true";
  } finally {
    polling = false;
    $("#refresh").classList.remove("busy");
    renderJobs();
    timer = setTimeout(refresh, jobs.some(active) && !document.hidden ? 1800 : 12000);
  }
}

function acceptJob(job, poll = true) {
  version++;
  jobs = [job, ...jobs.filter(other => other.id !== job.id)];
  $("#updates").textContent = `${job.name} ${labels[job.status]}`;
  if (poll) refresh();
}

// Single and bulk operations share the upload queue, server endpoints, and cleanup.
async function runJob(job, action, payload) {
  if (job.local) {
    const index = uploads.indexOf(job);
    if (index < 0) throw new Error("上传状态已变化");
    if (action === "retry") {
      Object.assign(job, {revision: settings.revision, status: "waiting", error: null, progress: null});
      uploadNext();
    } else {
      uploads.splice(index, 1);
      job.request?.abort();
    }
    return;
  }
  if (action === "delete") {
    await api(pathFor(job), "DELETE");
    proofBackups.removeBook(job.id);
    version++;
    jobs = jobs.filter(other => other.id !== job.id);
    $("#updates").textContent = `已删除 ${job.name}`;
  } else {
    acceptJob(await api(`${pathFor(job)}/${action}`, "POST", payload), !selection.busy);
  }
}

async function changeJob(job, action, payload) {
  if (selection.busy || pending.has(job.id)) return;
  pending.add(job.id);
  message(jobsError);
  renderJobs();
  try {
    await runJob(job, action, payload);
    if (["retry", "reflow", "incremental"].includes(action)) filter.value = "all";
  } catch (error) {
    message(jobsError, `${job.name} 操作失败。${error.message}`);
  } finally {
    pending.delete(job.id);
    renderJobs();
  }
}

const resumeDialog = $("#resume");
$("#resume-cancel").onclick = () => resumeDialog.close();
function remotePolicy(config) {
  const routes = [config.vision.enabled && `书页图片（${config.vision.model}）`,
    config.decision.enabled && `目录候选（${config.decision.model}）`].filter(Boolean);
  return `需要重算时将向远程模型发送${routes.join("、")}。已发出但未保存的请求可能重复计费。`;
}
function validPages(pages, value, total) {
  const invalid = value && value.split(/[,，]/).some(item => {
    const match = item.match(/^\s*([0-9]{1,4})(?:\s*[-–]\s*([0-9]{1,4}))?\s*$/);
    return !match || +match[1] < 1 || +(match[2] || match[1]) > total || (match[2] && +match[1] > +match[2]);
  });
  pages.setCustomValidity(invalid ? `请填写 1 至 ${total} 之间的页码，例如 1, 3-5` : "");
  return pages.reportValidity();
}
function confirmConversion(job, action) {
  if (!settings) return message(jobsError, "请先读取模型设置。");
  const incremental = action === "incremental";
  const external = !job.local_reflow && (settings.vision.enabled || settings.decision.enabled);
  $("#resume-title").textContent = incremental ? "增量转换" : "从检查点继续";
  $("#resume-book").textContent = job.name;
  $("#resume-description").textContent = incremental
    ? "新任务复用已有识别结果，校订和历史保留在原任务中。"
    : "从检查点继续，缺失或设置已变的部分会重算。";
  if (job.refresh_pages?.length) {
    $("#resume-description").textContent += `此前指定的 ${job.refresh_pages.length} 页仍按 OCR 处理，优先复用其有效结果。`;
  }
  $("#resume-range").hidden = !incremental;
  const pages = $("#resume-pages");
  pages.value = "";
  pages.setCustomValidity("");
  pages.oninput = () => pages.setCustomValidity("");
  $("#resume-page-count").textContent = incremental ? `共 ${job.report.pages} 页` : "";
  $("#resume-policy").textContent = external ? remotePolicy(settings) : "仅使用本机模型处理。";
  $("#resume-policy").classList.toggle("remote", external);
  $("#resume-accept").textContent = external ? "确认使用远程服务" : "开始转换";
  $("#resume-form").onsubmit = event => {
    event.preventDefault();
    const value = pages.value.trim();
    if (incremental && !validPages(pages, value, job.report.pages)) return;
    resumeDialog.close();
    changeJob(job, action, { pages: value, confirm_remote: external });
  };
  resumeDialog.showModal();
}

const deletion = $("#confirm-delete");
$("#keep").addEventListener("click", () => deletion.close());
function confirmDelete(job) {
  $("#delete-message").textContent = `将永久删除「${job.name}」的上传副本、转换结果、校订草稿和所有导出版本。此操作无法撤销。`;
  $("#remove").onclick = () => {
    deletion.close();
    changeJob(job, "delete");
  };
  deletion.showModal();
}

// Keep exactly one multipart request in flight, even if another batch is dropped.
let nextId = 0;
function enqueue(files) {
  if (!files.length || drop.disabled || document.querySelector("dialog[open]")) return;
  let invalid = 0;
  for (const file of files) {
    const error = !/\.(pdf|zip)$/i.test(file.name) ? "仅支持 PDF 或图片 ZIP。"
      : !file.size ? "文件为空，请重新选择。" : file.size > 512 * 1024 * 1024 ? "文件超过 512 MiB，请缩小后重新上传。" : null;
    if (error) invalid++;
    const token = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
    uploads.push({ id: ++nextId, token, revision: settings.revision, local: true, name: file.name, file: error ? null : file,
      status: error ? "failed" : "waiting", error });
  }
  $("#updates").textContent = `已选择 ${files.length} 个文件。` + (invalid ? `${invalid} 个文件无法上传，请查看任务列表。` : "");
  filter.value = "all";
  renderJobs();
  uploadNext();
}

function uploadNext() {
  if (uploads.some(item => item.status === "uploading")) return;
  const job = uploads.find(item => item.status === "waiting");
  if (!job) return;
  job.status = "uploading";
  job.progress = 0;
  renderJobs();
  const data = new FormData();
  data.append("file", job.file);
  const request = new XMLHttpRequest();
  job.request = request;
  request.open("POST", "/api/jobs");
  request.setRequestHeader("X-Ebkit", "1");
  request.setRequestHeader("X-Ebkit-Settings", job.revision);
  request.setRequestHeader("X-Ebkit-Upload", job.token);
  request.responseType = "json";
  request.upload.onprogress = event => {
    if (!event.lengthComputable) return;
    const percent = Math.floor(100 * event.loaded / event.total);
    if (job.progress !== percent) {
      job.progress = percent;
      renderJobs();
    }
  };
  request.onloadend = () => {
    delete job.request;
    if (uploads.includes(job)) {
      if (request.status >= 200 && request.status < 300 && request.response?.id != null) {
        uploads.splice(uploads.indexOf(job), 1);
        acceptJob(request.response);
      } else {
        job.status = "failed";
        job.error = request.response?.detail || "未收到上传确认，请先刷新任务列表，避免重复提交。";
        $("#updates").textContent = `${job.name} ${job.error}`;
      }
    }
    renderJobs();
    uploadNext();
  };
  request.send(data);
}

const files = $("#files");
drop.addEventListener("click", () => files.click());
files.addEventListener("change", () => {
  enqueue(files.files);
  files.value = "";
});
function dragState(inside) {
  drop.classList.toggle("drag", inside);
  $("#drop-title").textContent = inside ? "松开即可上传" : "拖放文件到这里";
}
document.addEventListener("dragover", event => {
  if (!event.dataTransfer.types.includes("Files")) return;
  event.preventDefault();
  const inside = drop.contains(event.target) && !drop.disabled;
  event.dataTransfer.dropEffect = inside ? "copy" : "none";
  dragState(inside);
});
drop.addEventListener("dragleave", () => dragState(false));
document.addEventListener("drop", event => {
  event.preventDefault();
  dragState(false);
  if (drop.contains(event.target)) enqueue(event.dataTransfer.files);
});
filter.addEventListener("change", renderJobs);
$("#refresh").addEventListener("click", () => refresh(true));
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
loadSettings();
refresh();
