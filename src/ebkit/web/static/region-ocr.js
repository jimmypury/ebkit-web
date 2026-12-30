"use strict";

// Keep timers, responses and extracted candidates out of the saved book and undo history.
function createRegionOcr({api, lookup, notify, accept}) {
  const storageKey = "ebkit.proof.local-ocr.v1";
  const local = ["rapidocr", "hybrid", "glm-ocr", "deepseek-ocr-2"];
  const $ = selector => document.querySelector(selector);
  const dialog = $("#auto-ocr-dialog"), button = $("#auto-ocr-settings");
  const enabled = $("#auto-ocr-enabled"), delay = $("#auto-ocr-delay"), engine = $("#auto-ocr-engine");
  const details = $("#auto-ocr-detail");
  let prefs = {enabled: true, delay: 2, engine: "auto"};
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey));
    if (typeof saved?.enabled === "boolean" && Number.isFinite(saved.delay) && saved.delay >= .1 &&
        saved.delay <= 60 && ["auto", ...local].includes(saved.engine)) prefs = saved;
  } catch { /* Restricted storage only affects persistence. */ }

  const jobs = new Map();
  let running = null, finishWait;
  function describe() {
    button.textContent = prefs.enabled ? `自动 OCR · ${prefs.delay} 秒` : "自动 OCR · 关";
    button.classList.toggle("off", !prefs.enabled);
    button.title = "调整区域后的自动识别设置" + (jobs.size ? ` · ${jobs.size} 个待处理` : "");
    if (!jobs.size && finishWait) {
      finishWait();
      finishWait = null;
    }
  }
  function valid(job) {
    const b = lookup(job.id);
    return jobs.get(job.id) === job && b && !b.excluded && b.kind === job.kind &&
      b.text === job.text && b.box.every((value, i) => value === job.box[i]);
  }
  function cancel(id) {
    const job = jobs.get(id);
    if (!job) return;
    jobs.delete(id);
    clearTimeout(job.timer);
    job.controller.abort();
    notify(id, null);
    describe();
  }
  function clear() {
    for (const id of [...jobs.keys()]) cancel(id);
  }
  function reconcile() {
    for (const job of jobs.values()) if (!valid(job)) cancel(job.id);
  }
  function schedule(block, immediate = false) {
    const {id, kind, text} = block;
    cancel(id);
    notify(id, null);
    if (!prefs.enabled || block.excluded) return;
    const job = {id, kind, text, box: [...block.box], controller: new AbortController()};
    jobs.set(id, job);
    notify(id, {phase: "waiting", message: `停止调整 ${prefs.delay} 秒后${kind === "formula" ? "识别公式" : "自动 OCR"}`});
    describe();
    job.timer = setTimeout(() => ready(job), immediate ? 0 : prefs.delay * 1000);
  }
  function ready(job) {
    if (jobs.get(job.id) !== job) return;
    job.ready = true;
    if (running) notify(job.id, {phase: "waiting", message: "正在等待本机识别"});
    pump();
  }
  // Serialize local inference. The two optional GGUF engines share a native runtime lock.
  async function pump() {
    if (running) return;
    reconcile();
    const job = [...jobs.values()].find(item => item.ready);
    if (!job) return;
    running = job;
    const {id, box, controller} = job;
    try {
      notify(id, {phase: "reading", message: "正在本机识别…"});
      let result, name;
      if (job.kind === "formula") {
        result = await api("formula", {box, action: "recognize", inline: false}, controller.signal);
        name = "公式模型";
      } else {
        const settings = await api("settings", null, controller.signal);
        if (!valid(job)) return;
        const configured = settings.ocr?.engine;
        const selected = prefs.engine === "auto" ? (local.includes(configured) ? configured : "rapidocr") : prefs.engine;
        const choices = settings.ocr?.engines || [];
        const entry = choices.find(item => item.id === selected);
        if (!local.includes(selected) || entry?.available === false) throw new Error("本机引擎不可用，请更换自动 OCR 设置。");
        notify(id, {phase: "reading", message: `正在用 ${entry?.name || selected} 识别…`});
        result = await api("extract", {mode: "ocr", box, engine: selected, revision: settings.revision,
          confirm_remote: false}, controller.signal);
        const actual = choices.find(item => item.id === result.engine)?.name || entry?.name || "本机 OCR";
        name = selected === "hybrid" ? `智能混合（${actual}）` : actual;
      }
      if (valid(job)) accept(lookup(id), result, name);
    } catch (error) {
      if (valid(job)) notify(id, {phase: "error", message: `${error.message} 已保留原内容。`});
    } finally {
      if (jobs.get(id) === job) jobs.delete(id);
      running = null;
      describe();
      pump();
    }
  }
  function flush() {
    if (!jobs.size) return Promise.resolve();
    const done = new Promise(resolve => { finishWait = resolve; });
    for (const job of jobs.values()) {
      clearTimeout(job.timer);
      job.ready = true;
    }
    pump();
    return done;
  }

  function showDetails() {
    engine.disabled = delay.disabled = !enabled.checked;
    details.textContent = enabled.checked ? "整书使用远程时，跟随工作台会改用 RapidOCR；智能混合只在本机按置信度升级。不会自动上传选区。" :
      "关闭后仅调整区域，不会重新识别。仍可手动按框取字。";
  }
  button.onclick = async () => {
    enabled.checked = prefs.enabled;
    delay.value = prefs.delay;
    engine.replaceChildren(new Option("跟随工作台", "auto"));
    if (prefs.engine !== "auto") engine.add(new Option(prefs.engine, prefs.engine));
    engine.value = prefs.engine;
    showDetails();
    dialog.showModal();
    try {
      const settings = await api("settings");
      if (!dialog.open) return;
      const selected = engine.value;
      engine.replaceChildren(new Option("跟随工作台", "auto"));
      for (const item of settings.ocr?.engines || []) {
        if (!local.includes(item.id)) continue;
        const option = new Option(item.name + (item.available ? "" : "（未安装）"), item.id);
        option.disabled = !item.available;
        engine.add(option);
      }
      engine.value = selected;
      if (!engine.value || engine.selectedOptions[0].disabled) engine.value = "auto";
    } catch { details.textContent = "未能读取引擎清单，仍可设置延迟或关闭。"; }
  };
  enabled.onchange = showDetails;
  $("#auto-ocr-form").onsubmit = event => {
    event.preventDefault();
    const seconds = delay.valueAsNumber;
    const next = {enabled: enabled.checked, delay: seconds >= .1 && seconds <= 60 ? seconds : prefs.delay,
      engine: engine.value || "auto"};
    const changed = next.engine !== prefs.engine;
    prefs = next;
    try { localStorage.setItem(storageKey, JSON.stringify(prefs)); } catch { /* session only */ }
    dialog.close();
    if (!prefs.enabled) clear();
    else for (const job of [...jobs.values()]) {
      if (valid(job) && (changed || job !== running)) schedule(lookup(job.id));
    }
    describe();
  };
  describe();
  window.addEventListener("pagehide", clear);
  return {schedule, cancel, clear, reconcile, flush, has: id => jobs.has(id),
    get enabled() { return prefs.enabled; }, get size() { return jobs.size; }};
}
