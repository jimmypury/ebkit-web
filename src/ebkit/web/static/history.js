"use strict";

// Version history panel. It owns only its own dialog and reads/writes through
// window.proofTools and the history API; proof.js keeps the editor state.
(() => {
  const tools = () => window.proofTools;
  const fieldNames = {
    text: "文字", kind: "类型", box: "选框", level: "级别", excluded: "排除",
    break_before: "分段", rows: "表格", formula: "公式", inline_formulas: "行内公式",
    text_edited: "手动校文", margin: "页眉页脚", source: "来源", confidence: "置信度",
  };
  const state = { current: null, versions: [], selected: null, diff: null, diffError: null, busy: false };
  let dialog, currentLabel, listBox, diffBox, confirmBox, statusBox;
  let confirmAction = null, reloadSeq = 0, diffSeq = 0, changeTimer = null;

  function el(tag, className = "", text = "") {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
  }
  function button(text, action, className = "btn") {
    const node = el("button", className, text);
    node.type = "button";
    node.addEventListener("click", action);
    return node;
  }
  function formatTime(value) {
    if (typeof value !== "string" || !value) return "";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString(undefined, {
      month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
    });
  }
  function setStatus(message = "", error = false) {
    if (!statusBox) return;
    statusBox.hidden = !message;
    statusBox.textContent = message;
    statusBox.classList.toggle("error", error);
  }
  function closeConfirm() {
    confirmAction = null;
    if (confirmBox) confirmBox.hidden = true;
  }
  function askConfirm(message, label, action) {
    confirmAction = action;
    confirmBox.hidden = false;
    confirmBox.querySelector("span").textContent = message;
    const yes = confirmBox.querySelector(".history-confirm-yes");
    yes.textContent = label;
    yes.focus();
  }

  function buildDialog() {
    dialog = el("dialog", "history-dialog");
    dialog.id = "history-dialog";
    dialog.setAttribute("aria-labelledby", "history-title");
    const head = el("div", "bar dialog-head");
    const title = el("h2", "", "版本历史");
    title.id = "history-title";
    head.append(title, button("关闭", () => dialog.close(), "btn square plain"));
    head.lastChild.setAttribute("aria-label", "关闭版本历史");
    const content = el("div", "dialog-content history-content");
    const top = el("div", "bar history-top");
    currentLabel = el("span", "history-current", "正在读取历史…");
    currentLabel.id = "history-current";
    currentLabel.setAttribute("role", "status");
    top.append(currentLabel, button("刷新", () => reload(), "btn plain"));
    const hint = el("p", "hint", "自动保存与手动保存都会生成版本。恢复操作会生成更高的新版本，旧版本和历史导出继续保留。未同步的本地修改只保存在此浏览器，用于意外退出后提示恢复。");
    const layout = el("div", "history-layout");
    listBox = el("div", "history-list");
    listBox.id = "history-list";
    listBox.setAttribute("role", "listbox");
    listBox.setAttribute("aria-label", "历史版本");
    diffBox = el("div", "history-diff");
    diffBox.id = "history-diff";
    diffBox.setAttribute("aria-live", "polite");
    layout.append(listBox, diffBox);
    confirmBox = el("div", "bar history-confirm");
    confirmBox.hidden = true;
    const question = el("span");
    const cancel = button("取消", closeConfirm, "btn plain");
    const yes = button("确认恢复", () => {
      const action = confirmAction;
      closeConfirm();
      action?.();
    }, "btn primary history-confirm-yes");
    confirmBox.append(question, cancel, yes);
    statusBox = el("p", "hint history-status");
    statusBox.id = "history-status";
    statusBox.setAttribute("role", "status");
    statusBox.hidden = true;
    content.append(top, hint, layout, confirmBox, statusBox);
    dialog.append(head, content);
    dialog.addEventListener("close", () => {
      closeConfirm();
      setStatus();
      clearTimeout(changeTimer);
    });
    dialog.addEventListener("cancel", () => closeConfirm());
    document.body.append(dialog);
  }

  function versionItem(version) {
    const item = el("div", "history-item");
    item.setAttribute("role", "option");
    item.tabIndex = 0;
    item.dataset.revision = String(version.revision);
    const selected = version.revision === state.selected;
    item.setAttribute("aria-selected", String(selected));
    const head = el("div", "bar history-item-head");
    head.append(el("strong", "", `版本 ${version.revision}`));
    if (version.revision === state.current) head.append(el("span", "history-badge", "当前"));
    item.append(head);
    item.append(el("span", "history-reason", version.reason || "保存校订"));
    item.append(el("span", "history-meta",
      `修改 ${version.edited_pages?.length || 0} 页 · 已校订 ${version.reviewed_pages?.length || 0} 页`));
    const when = formatTime(version.created_at);
    if (when) item.append(el("time", "history-time", when));
    item.addEventListener("click", () => select(version.revision));
    item.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        select(version.revision);
      }
    });
    return item;
  }
  function renderList() {
    currentLabel.textContent = state.current === null ? "尚未保存任何版本" : `当前版本 ${state.current}`;
    const items = state.versions.map(versionItem);
    listBox.replaceChildren(...(items.length ? items : [el("p", "hint history-empty", "暂无历史版本。首次保存后会出现版本记录。")]));
    if (state.selected !== null) {
      const selected = listBox.querySelector(`[data-revision="${state.selected}"]`);
      if (selected) selected.scrollIntoView({ block: "nearest" });
    }
  }
  function select(revision) {
    if (state.busy || state.selected === revision) return;
    closeConfirm();
    state.selected = revision;
    state.diff = null;
    state.diffError = null;
    setStatus();
    renderList();
    loadDiff(revision);
  }
  function blockText(text) {
    const value = text || "（空）";
    return value.length > 240 ? `${value.slice(0, 240)}…` : value;
  }
  function blockRow(block) {
    const labels = { added: "恢复后新增", removed: "恢复后移除", modified: "内容不同" };
    const row = el("div", `history-block ${block.status}`);
    row.append(el("span", "history-block-tag", labels[block.status] || block.status));
    const texts = el("div", "history-block-texts");
    if (block.status === "modified") {
      const fields = (block.fields || []).map(name => fieldNames[name] || name).join("、");
      if (fields) texts.append(el("span", "history-fields", `不同字段：${fields}`));
      if (block.current?.text !== block.target?.text ||
          block.current?.kind !== block.target?.kind) {
        texts.append(el("p", "history-from", `当前：${blockText(block.current?.text)}`));
        texts.append(el("p", "history-to", `恢复后：${blockText(block.target?.text)}`));
      }
    } else if (block.status === "added") {
      texts.append(el("p", "history-to", `恢复后新增：${blockText(block.target?.text)}`));
    } else {
      texts.append(el("p", "history-from", `当前：${blockText(block.current?.text)}`));
    }
    row.append(texts);
    return row;
  }
  function renderDiff() {
    closeConfirm();
    if (state.selected === null) {
      diffBox.replaceChildren(el("p", "hint history-empty", "选择左侧的历史版本查看差异。"));
      return;
    }
    if (state.diffError) {
      diffBox.replaceChildren(el("p", "error", state.diffError));
      return;
    }
    const diff = state.diff;
    if (!diff) {
      diffBox.replaceChildren(el("p", "hint", "正在比较版本差异…"));
      return;
    }
    const target = diff.target;
    const head = el("div", "bar history-diff-head");
    head.id = "history-diff-head";
    head.append(el("strong", "", `版本 ${target} 与当前版本 ${diff.revision}`));
    const whole = button("恢复整稿", () => askConfirm(
      `恢复整稿至版本 ${target}？当前未保存的修改会先保存；恢复会生成新的版本，旧版本与导出继续保留。`,
      "确认恢复整稿", () => performRestore(target)), "btn");
    whole.disabled = diff.identical || state.busy;
    whole.title = diff.identical ? "该版本与当前稿相同" : "把整本书的正文、书目、目录和校订标记恢复到此版本";
    head.append(whole);
    diffBox.replaceChildren(head);
    if (diff.identical) {
      diffBox.append(el("p", "hint history-identical", "此版本与当前稿完全相同，无需恢复。"));
      return;
    }
    const summary = el("div", "history-summary");
    if (diff.title.changed) {
      summary.append(el("p", "", `书名不同：当前「${diff.title.current}」，该版本「${diff.title.target}」`));
    }
    if (diff.author.changed) {
      summary.append(el("p", "", `作者不同：当前「${diff.author.current || "未填写"}」，该版本「${diff.author.target || "未填写"}」`));
    }
    if (diff.toc.changed) {
      summary.append(el("p", "", `目录不同：当前 ${diff.toc.current_count} 条，该版本 ${diff.toc.target_count} 条`));
    }
    const addedReviewed = diff.reviewed?.added || [];
    const removedReviewed = diff.reviewed?.removed || [];
    if (addedReviewed.length || removedReviewed.length) {
      const parts = [];
      if (addedReviewed.length) parts.push(`恢复后多标记已校订：第 ${addedReviewed.join("、")} 页`);
      if (removedReviewed.length) parts.push(`恢复后少标记已校订：第 ${removedReviewed.join("、")} 页`);
      summary.append(el("p", "", `已校订标记不同：${parts.join("；")}`));
    }
    if (summary.childElementCount) diffBox.append(summary);
    if (!diff.pages.length) {
      if (!summary.childElementCount) diffBox.append(el("p", "hint", "仅书目或目录不同。"));
      return;
    }
    const list = el("div", "history-pages");
    for (const page of diff.pages) {
      const section = el("section", "history-page");
      const bar = el("div", "bar history-page-head");
      bar.append(el("strong", "", `第 ${page.page} 页`));
      const counts = [];
      if (page.added?.length) counts.push(`新增 ${page.added.length} 块`);
      if (page.removed?.length) counts.push(`移除 ${page.removed.length} 块`);
      if (page.modified?.length) counts.push(`修改 ${page.modified.length} 块`);
      if (page.order_changed) counts.push("阅读顺序不同");
      if (!counts.length) counts.push(page.content_changed ? "内容不同" : "仅校订标记不同");
      bar.append(el("span", "history-counts", counts.join(" · ")));
      if (page.reviewed && page.reviewed.current !== page.reviewed.target) {
        bar.append(el("span", "history-reviewed-note",
          `恢复后${page.reviewed.target ? "标记为已校订" : "取消已校订"}`));
      }
      const restore = button("恢复本页", () => askConfirm(
        `恢复第 ${page.page} 页至版本 ${target}？仅恢复本页内容与“已校订”标记，不影响其他页和目录；会生成新的版本。`,
        "确认恢复本页", () => performRestore(target, page.page)), "btn plain");
      restore.disabled = state.busy;
      bar.append(restore);
      section.append(bar);
      if (page.unknown) {
        section.append(el("p", "hint caution", "无法读取该页原始内容进行逐块比较；仍可恢复本页。"));
      } else if (page.blocks?.length) {
        const blocks = el("div", "history-blocks");
        blocks.append(...page.blocks.map(blockRow));
        section.append(blocks);
      }
      list.append(section);
    }
    diffBox.append(list);
  }
  async function loadDiff(revision) {
    const token = ++diffSeq;
    try {
      const diff = await tools().api(`/history/${encodeURIComponent(revision)}/diff`);
      if (token !== diffSeq || state.selected !== revision || !dialog.open) return;
      state.diff = diff;
      state.diffError = null;
    } catch (error) {
      if (token !== diffSeq || state.selected !== revision || !dialog.open) return;
      state.diff = null;
      state.diffError = error.message;
    }
    renderDiff();
  }
  async function reload(preferred = null) {
    const seq = ++reloadSeq;
    setStatus();
    try {
      const data = await tools().api("/history");
      if (seq !== reloadSeq || !dialog.open) return;
      state.current = data.current;
      state.versions = data.versions || [];
      let selected = preferred ?? state.selected;
      if (!state.versions.some(version => version.revision === selected)) {
        selected = state.versions.find(version => version.revision < state.current)?.revision
          ?? state.versions[0]?.revision ?? null;
      }
      state.selected = selected;
      state.diff = null;
      state.diffError = null;
      renderList();
      if (selected === null) {
        renderDiff();
        return;
      }
      await loadDiff(selected);
    } catch (error) {
      if (seq === reloadSeq) setStatus(error.message, true);
    }
  }
  async function performRestore(target, page = null) {
    if (state.busy) return;
    state.busy = true;
    closeConfirm();
    renderDiff();
    setStatus(page ? `正在恢复第 ${page} 页至版本 ${target}…` : `正在恢复整稿至版本 ${target}…`);
    try {
      const ok = await tools().prepare();
      if (!ok) {
        setStatus("已取消恢复：当前修改尚未保存。", true);
        return;
      }
      const info = tools().info();
      if (!info || !Number.isInteger(info.revision)) {
        setStatus("无法读取当前版本号，请刷新后重试。", true);
        return;
      }
      const body = { revision: info.revision, target };
      if (page !== null) body.page = page;
      const result = await tools().api("/history/restore", "POST", body);
      await tools().refresh();
      state.busy = false;
      await reload(target);
      setStatus(page ? `已恢复第 ${page} 页至版本 ${target}，新版本为 ${result.revision}。`
        : `已恢复整稿至版本 ${target}，新版本为 ${result.revision}。`);
    } catch (error) {
      setStatus(`恢复失败：${error.message}`, true);
      tools().error(error.message);
    } finally {
      state.busy = false;
      if (dialog.open) renderDiff();
    }
  }

  function init() {
    buildDialog();
    const openButton = document.getElementById("history-open");
    openButton?.addEventListener("click", async () => {
      if (dialog.open) return;
      const ok = await tools().prepare();
      if (!ok || dialog.open) return;
      state.selected = null;
      state.diff = null;
      state.diffError = null;
      listBox.replaceChildren(el("p", "hint", "正在读取历史版本…"));
      diffBox.replaceChildren();
      currentLabel.textContent = "正在读取历史…";
      setStatus();
      dialog.showModal();
      await reload();
    });
    window.addEventListener("proof:changed", () => {
      if (!dialog.open || state.busy) return;
      clearTimeout(changeTimer);
      changeTimer = setTimeout(() => { if (dialog.open && !state.busy) reload(); }, 150);
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init, { once: true });
  else init();
})();
