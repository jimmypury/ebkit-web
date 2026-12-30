"use strict";

// Selection is scoped to the visible task list. Polling can replace task objects
// and reorder rows, so neither a DOM index nor a filename is a stable identity.
function createJobSelection({list, filter, pending, labels, active, element, api, settings,
                             runJob, refresh, renderJobs, remotePolicy, validPages}) {
  const $ = id => document.getElementById(id);
  const all = $("select-all"), bar = $("bulk-bar"), count = $("selected-count");
  const dialog = $("bulk-dialog"), format = $("bulk-format"), pages = $("bulk-pages");
  const buttons = [...bar.querySelectorAll("[data-bulk]")];
  const selected = new Set();
  const key = job => `${job.local ? "file" : "job"}-${job.id}`;
  const actions = {
    download: {label: "打包下载", accepts: job => job.status === "done"},
    retry: {label: "继续转换", accepts: job => job.local ? job.status === "failed" && job.file :
      !job.damaged && ["failed", "cancelled"].includes(job.status)},
    cancel: {label: "取消任务", accepts: job => active(job) && job.stage !== "正在取消"},
    reflow: {label: "本地重排", accepts: job => job.status === "done"},
    incremental: {label: "增量转换", accepts: job => job.status === "done"},
    delete: {label: "删除", accepts: job => !active(job)},
  };
  let visible = [], anchor = null, busy = false;
  const eligible = job => !pending.has(job.id) && job.stage !== "正在取消" &&
    !(job.status === "uploading" && job.progress === 100);
  const chosen = () => visible.filter(job => selected.has(key(job)) && eligible(job));

  function paint() {
    const available = visible.filter(eligible), picked = chosen();
    all.disabled = busy || !available.length;
    all.checked = !!picked.length && picked.length === available.length;
    all.indeterminate = !!picked.length && !all.checked;
    for (const row of list.children) {
      const box = row.querySelector(".job-check");
      box.checked = selected.has(row.dataset.key);
      box.disabled = busy || box.dataset.locked === "true";
      row.classList.toggle("selected", box.checked);
    }
    bar.hidden = !busy && !picked.length;
    $("clear-selection").disabled = busy;
    if (busy) return;
    count.textContent = `已选 ${picked.length} 项`;
    for (const button of buttons) {
      const action = actions[button.dataset.bulk];
      const size = picked.filter(action.accepts).length;
      button.hidden = !size;
      button.disabled = ["retry", "incremental"].includes(button.dataset.bulk) && !settings();
      button.querySelector("span").textContent = action.label + (size < picked.length ? ` (${size})` : "");
    }
  }

  function checkbox(job) {
    const label = element("label", "job-pick"), box = element("input", "job-check");
    box.type = "checkbox";
    box.dataset.locked = String(!eligible(job));
    box.setAttribute("aria-label", `选择 ${job.name}`);
    label.title = "选择任务，按住 Shift 连选";
    label.append(box);
    box.onclick = event => {
      const id = key(job);
      const start = visible.findIndex(item => key(item) === anchor);
      const end = visible.findIndex(item => key(item) === id);
      if (busy || end < 0) return;
      const targets = event.shiftKey && start >= 0 ?
        visible.slice(Math.min(start, end), Math.max(start, end) + 1) : [job];
      for (const item of targets) {
        if (!eligible(item)) continue;
        if (box.checked) selected.add(key(item)); else selected.delete(key(item));
      }
      anchor = id;
      paint();
    };
    return label;
  }

  function update(items) {
    visible = items;
    const available = new Set(items.filter(eligible).map(key));
    for (const id of selected) if (!available.has(id)) selected.delete(id);
    if (!available.has(anchor)) anchor = null;
    paint();
  }
  function selectAll(checked) {
    anchor = null;
    selected.clear();
    if (checked) for (const job of visible.filter(eligible)) selected.add(key(job));
    paint();
  }
  all.onchange = () => selectAll(all.checked);
  $("clear-selection").onclick = () => { selectAll(false); all.focus({preventScroll: true}); };
  $("dismiss-bulk").onclick = () => { $("bulk-feedback").hidden = true; };
  $("bulk-close").onclick = $("bulk-back").onclick = () => dialog.close();
  pages.oninput = () => pages.setCustomValidity("");

  function feedback(text, issues) {
    $("bulk-status").textContent = text;
    $("bulk-issues").replaceChildren(...issues.map(issue => element("li", "", issue)));
    $("bulk-feedback").hidden = false;
  }

  async function execute(action, targets, options) {
    if (busy) return;
    busy = true;
    filter.disabled = true;
    $("bulk-feedback").hidden = true;
    for (const button of buttons) button.disabled = true;
    const issues = [];
    let succeeded = 0;
    count.textContent = `处理中 0 / ${targets.length}`;
    renderJobs();
    try {
      if (action === "download") {
        const result = await api("archives", "POST", {ids: targets.map(job => job.id), kind: options.kind});
        const link = element("a");
        link.href = result.url;
        link.download = "";
        link.click();
        feedback(`已请求下载 ${targets.length} 项`, []);
        return;
      }
      // Recheck the confirmed identities, even if a refresh completed during the dialog.
      for (const [index, original] of targets.entries()) {
        const job = visible.find(item => key(item) === key(original));
        try {
          if (!job || !eligible(job) || !actions[action].accepts(job) ||
              job.created_at !== original.created_at || job.local_reflow !== original.local_reflow ||
              (action === "delete" && job.status !== original.status)) {
            throw new Error("任务状态已变化，请刷新后重试。");
          }
          if (["retry", "incremental"].includes(action) && settings()?.revision !== options.revision) {
            throw new Error("模型设置已变化，请重新确认。");
          }
          const payload = {pages: options.pages, confirm_remote: options.remote && !job.local_reflow};
          await runJob(job, action, action === "retry" || action === "incremental" ? payload : undefined);
          selected.delete(key(job));
          succeeded++;
        } catch (error) {
          issues.push(`${original.name} · ${error.message}`);
        }
        count.textContent = `处理中 ${index + 1} / ${targets.length}`;
      }
      const result = action === "delete" ? "已删除" : action === "cancel" ? "已请求取消" : "已提交";
      feedback(`${result} ${succeeded} 项` + (issues.length ? `，${issues.length} 项未完成` : ""), issues);
    } catch (error) {
      feedback("批量操作失败", [error.message]);
    } finally {
      busy = false;
      filter.disabled = false;
      renderJobs();
      refresh();
    }
  }

  function confirm(action) {
    if (busy || dialog.open) return;
    const picked = chosen();
    const candidates = picked.filter(actions[action].accepts);
    // Aborting an in-flight XHR may immediately start the next queued file.
    if (action === "cancel") candidates.sort((a, b) => Number(b.status === "waiting") - Number(a.status === "waiting"));
    if (!candidates.length) return;
    const config = settings();
    const remote = ["retry", "incremental"].includes(action) && candidates.some(job => !job.local_reflow)
      && (config.vision.enabled || config.decision.enabled);
    const notes = {
      download: "将转换成品打包为 ZIP，不含校订稿。",
      retry: "重试上传或从已有检查点继续转换。",
      cancel: "停止选中的上传和转换，已发出的模型请求仍可能计费。",
      reflow: "每本书新建一个本地重排任务，保留原任务。",
      incremental: "为每本书新建任务，校订和历史保留在原任务中。",
      delete: "永久删除所选任务的上传副本、成品、校订稿、历史及导出，无法撤销。",
    };
    const submit = $("bulk-confirm");
    $("bulk-format-field").hidden = action !== "download";
    format.value = "all";
    format.querySelector('[value="formulas"]').disabled = !candidates.some(job => job.report?.formula_summary?.total);
    $("bulk-pages-field").hidden = action !== "incremental";
    pages.value = "";
    pages.setCustomValidity("");
    $("bulk-policy").hidden = !remote;
    $("bulk-policy").textContent = remote ? remotePolicy(config) : "";
    submit.className = action === "delete" ? "btn danger" : "btn primary";
    submit.textContent = remote ? "确认使用远程服务" : action === "download" ? "下载 ZIP" : `确认${actions[action].label}`;
    let targets;
    function preview() {
      const included = action === "download" && format.value === "formulas" ?
        candidates.filter(job => job.report?.formula_summary?.total) : candidates;
      targets = included.map(job => ({...job}));
      const skipped = picked.length - targets.length;
      $("bulk-title").textContent = `${actions[action].label} · ${targets.length} 项`;
      const excessive = action === "download" && targets.length > 200;
      $("bulk-description").textContent = excessive ? "一次最多打包 200 项，请减少选择。" :
        notes[action] + (skipped ? ` 另有 ${skipped} 项不适用，已跳过。` : "");
      $("bulk-names").replaceChildren(...targets.map(job => {
        const row = element("li");
        row.append(element("span", "", job.name), element("span", `status ${job.status}`, labels[job.status]));
        return row;
      }));
      submit.disabled = excessive || !targets.length;
    }
    format.onchange = preview;
    preview();
    $("bulk-form").onsubmit = event => {
      event.preventDefault();
      if (busy || !dialog.open || submit.disabled) return;
      const value = pages.value.trim();
      if (action === "incremental" && !validPages(pages, value, Math.min(...targets.map(job => job.report.pages)))) return;
      dialog.close();
      execute(action, targets, {pages: value, kind: format.value, remote, revision: config?.revision});
    };
    dialog.showModal();
  }
  for (const button of buttons) button.onclick = () => confirm(button.dataset.bulk);
  return {key, update, checkbox, paint, get busy() { return busy; }};
}
