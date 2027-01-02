"use strict";

// Recognition evidence is immutable. Only proofTools.edit changes the page draft.
(() => {
  const tools = window.proofTools;
  const scan = document.querySelector("#scan");
  const dialog = document.createElement("dialog");
  dialog.id = "line-review-dialog";
  dialog.setAttribute("aria-labelledby", "lr-title");
  dialog.innerHTML = `
    <div class="dialog-head bar">
      <h2 id="lr-title">逐行校验 <span id="lr-page" class="hint"></span></h2>
      <button class="btn plain square" id="lr-close" aria-label="关闭逐行校验" autofocus>
        <svg class="icon" aria-hidden="true"><use href="#close"/></svg>
      </button>
    </div>
    <div class="dialog-content">
      <div class="bar lr-filters">
        <div class="tools" role="group" aria-label="筛选识别行">
          <button class="btn plain" data-view="issues">疑点 <span></span></button>
          <button class="btn plain" data-view="all">全部 <span></span></button>
          <button class="btn plain" data-view="pending" title="尚未复核的疑点行">待处理 <span></span></button>
        </div>
        <label class="tools" title="仅调整本页显示的低分行和字符，不改变识别结果">低分阈值
          <input id="lr-threshold" type="number" min="0" max="100" step="1" value="80" inputmode="numeric" required>%
        </label>
      </div>
      <p id="lr-empty" role="status"></p>
      <div id="lr-detail" hidden>
        <div class="lr-nav">
          <button class="btn" id="lr-prev" title="上一项（←）" aria-keyshortcuts="ArrowLeft">上一项</button>
          <select id="lr-line" aria-label="跳转到识别行"></select>
          <button class="btn" id="lr-next" title="下一项（→）" aria-keyshortcuts="ArrowRight">下一项</button>
        </div>
        <div class="bar lr-info">
          <p id="lr-summary" role="status"></p>
          <div class="tools zoom">
            <button class="btn plain square" id="lr-minus" aria-label="缩小裁片"><svg class="icon" aria-hidden="true"><use href="#minus"/></svg></button>
            <button class="btn plain" id="lr-fit" title="适应宽度">100%</button>
            <button class="btn plain square" id="lr-plus" aria-label="放大裁片"><svg class="icon" aria-hidden="true"><use href="#plus"/></svg></button>
          </div>
        </div>
        <div id="lr-preview" tabindex="0" role="region" aria-label="原图裁片，可滚动查看">
          <canvas id="lr-canvas" role="img"></canvas><span id="lr-image-state" class="hint"></span>
        </div>
        <div class="lr-sample">
          <div class="bar"><strong>原始识别</strong><span id="lr-source" class="hint"></span></div>
          <p id="lr-original" aria-label="原始识别文字，按上下键逐字查看分数"></p>
          <p class="hint" id="lr-score" role="status"></p>
        </div>
        <div id="lr-comparison" class="lr-sample">
          <div class="bar"><strong>候选文字</strong><span id="lr-engine" class="hint"></span></div>
          <p id="lr-candidate"></p>
        </div>
        <div class="bar lr-edit-head">
          <label for="lr-input" id="lr-label">校订文字</label>
          <button class="btn plain" id="lr-locate">定位到正文</button>
        </div>
        <textarea id="lr-input" rows="2" spellcheck="false" aria-describedby="lr-help"></textarea>
        <p id="lr-help" class="hint"></p>
      </div>
    </div>
    <div class="dialog-foot">
      <p id="lr-error" role="alert"></p>
      <p id="lr-message" role="status" class="hint"></p>
      <div class="tools" id="lr-actions">
        <button class="btn plain" id="lr-clear" title="仅撤销复核标记，正文可在校订页撤销">撤销复核</button>
        <button class="btn" id="lr-ignore">忽略</button>
        <button class="btn" id="lr-confirm">确认无误</button>
        <button class="btn" id="lr-adopt">采用候选</button>
        <button class="btn primary" id="lr-apply" title="应用修改 (Ctrl / ⌘ + Enter)" aria-keyshortcuts="Control+Enter Meta+Enter">应用改字</button>
      </div>
    </div>`;
  document.body.append(dialog);
  const $ = id => dialog.querySelector(`#lr-${id}`);
  const input = $("input"), canvas = $("canvas"), preview = $("preview");
  const filters = dialog.querySelectorAll("[data-view]");
  const flagNames = {
    low_confidence: "行分偏低", low_character: "低分字符", suspicious: "疑似乱码",
    digit_conflict: "数字或符号不一致", unit_conflict: "单位不一致", high_confidence_diff: "高分行有分歧",
    unscored_diff: "无评分行有分歧",
    suspicious_candidate: "候选存疑", unmatched: "未匹配候选", auto_corrected: "已自动校正",
    weak_detection: "疑似漏行"
  };
  const statuses = {confirmed: "已确认", corrected: "已修正", ignored: "已忽略"};
  const hasScore = n => Number.isFinite(n) && n >= 0 && n <= 1;
  const percent = n => hasScore(n) ? `${Math.round(n * 1000) / 10}%` : "未提供分数";
  const marked = text => /⟦(?:公式|上标|下标)/.test(text);
  const textKinds = new Set(["paragraph", "heading", "caption", "list", "footnote", "quote", "code"]);
  const validBox = b => Array.isArray(b) && b.length === 4 && b.every(Number.isFinite) && b[2] > b[0] && b[3] > b[1];
  let snapshot, rows, current, target, activeChar;
  let view = "issues", threshold = .8, zoom = 1;
  const edited = new Map();

  function isLow(ch) {
    return ch.text.trim() && hasScore(ch.confidence) && ch.confidence < threshold;
  }

  function flagsFor(line) {
    const flags = new Set(line.flags);
    if (hasScore(line.confidence)) {
      if (line.confidence < threshold) flags.add("low_confidence");
      else flags.delete("low_confidence");
    }
    if (line.characters?.length) {
      if (line.characters.some(isLow)) flags.add("low_character");
      else flags.delete("low_character");
    }
    return [...flags];
  }

  // A box can help locate a paragraph, but can never authorize its replacement.
  function findTarget(line, blocks) {
    const owner = blocks.find(b => b.id === line.block_id);
    const plain = blocks.filter(b => !b.excluded && textKinds.has(b.kind));
    const matches = plain.filter(b => line.text.trim() && b.text.includes(line.text));
    const block = matches[0];
    const locate = owner || block || plain.find(b => b.box[3] >= line.box?.[1]) || plain.at(-1);
    const locked = reason => ({locate, reason});
    if (line.flags?.includes("weak_detection")) {
      if (!validBox(line.box)) return locked("缺少原行位置，请到正文手动补行。");
      if (matches.length || plain.some(b => b.box.every((v, i) => Math.abs(v - line.box[i]) < .01))) {
        return locked("正文已有相同文字或相同选区，请核对后再手动补行。");
      }
      return {locate, insert: true};
    }
    if (owner?.excluded || (owner && !textKinds.has(owner.kind))) return locked("原区域已排除或不是普通文字块。");
    if (!block || (line.block_id && owner !== block && matches.length === 1)) return locked("原行与当前段落不匹配，请到正文手动核对。");
    if (matches.length > 1 || block.text.indexOf(line.text) !== block.text.lastIndexOf(line.text)) {
      return locked("正文中有多处相同文字，请到正文手动核对。");
    }
    const trusted = edited.get(block.id);
    if (block.text_edited && !(trusted?.text === block.text && trusted.remaining.has(line.id))) {
      return locked("该段已有手工校文，请到正文继续编辑。");
    }
    if (block.inline_formulas?.length || marked(block.text)) return locked("该段含行内标记，请到正文手动核对。");
    return {locate, block};
  }

  // After one correction the block is marked as hand-edited. Only untouched,
  // disjoint lines in this exact draft may still be reviewed in place.
  function trackEdit(block, text, line) {
    const start = block.text.indexOf(line.text);
    const previous = block.text_edited ? edited.get(block.id).remaining : null;
    const remaining = new Set();
    for (const other of snapshot.lines) {
      if (previous && !previous.has(other.id)) continue;
      const at = block.text.indexOf(other.text);
      if (at < 0 || at !== block.text.lastIndexOf(other.text)) continue;
      if (at + other.text.length <= start || at >= start + line.text.length) remaining.add(other.id);
    }
    edited.set(block.id, {text, remaining});
  }

  // Character indices are Unicode code points, as in the stored recognition data.
  // Bound the LCS table for malformed, paragraph-sized OCR lines.
  function differences(a, b) {
    const left = new Set(a.keys()), right = new Set(b.keys());
    if (a.length * b.length > 500000) {
      let start = 0, i = a.length - 1, j = b.length - 1;
      while (start <= Math.min(i, j) && a[start] === b[start]) {
        left.delete(start); right.delete(start++);
      }
      while (i >= start && j >= start && a[i] === b[j]) { left.delete(i--); right.delete(j--); }
      return [left, right];
    }
    const lengths = Array.from({length: a.length + 1}, () => new Uint16Array(b.length + 1));
    for (let i = a.length - 1; i >= 0; i--) {
      for (let j = b.length - 1; j >= 0; j--) {
        lengths[i][j] = a[i] === b[j] ? 1 + lengths[i + 1][j + 1] : Math.max(lengths[i + 1][j], lengths[i][j + 1]);
      }
    }
    let i = 0, j = 0;
    while (i < a.length && j < b.length) {
      if (a[i] === b[j]) { left.delete(i++); right.delete(j++); }
      else if (lengths[i + 1][j] >= lengths[i][j + 1]) i++;
      else j++;
    }
    return [left, right];
  }

  function selectChar(ch) {
    activeChar = ch;
    for (const button of $("original").querySelectorAll("button")) {
      const selected = Number(button.dataset.index) === ch.index;
      button.setAttribute("aria-pressed", String(selected));
      button.tabIndex = selected ? 0 : -1;
    }
    $("score").textContent = `第 ${ch.index + 1} 字「${ch.text}」 · ${percent(ch.confidence)} · ` +
      (validBox(ch.box) ? "估算位置" : "无字符位置");
    draw();
  }

  function compare(line) {
    const original = [...(line.original_text ?? line.text)], candidate = [...(line.candidate || "")];
    const [removed, added] = candidate.length ? differences(original, candidate) : [new Set(), new Set()];
    const chars = new Map((line.characters || []).map(ch => [ch.index, ch]));
    const source = line.flags?.includes("auto_corrected") ? "rapidocr" : line.engine;
    $("source").textContent = `${source || "未知来源"} · ${percent(line.confidence)}`;
    $("engine").textContent = line.candidate_engine || "";
    $("comparison").hidden = !candidate.length;
    $("original").replaceChildren();
    $("candidate").replaceChildren();
    activeChar = null;
    original.forEach((text, i) => {
      const ch = chars.get(i);
      const node = document.createElement(ch ? "button" : "span");
      node.textContent = text;
      if (removed.has(i)) node.classList.add("lr-diff");
      if (ch) {
        node.dataset.index = i;
        node.title = `第 ${i + 1} 字「${text}」 · ${percent(ch.confidence)}${isLow(ch) ? " · 低分" : ""}`;
        node.setAttribute("aria-label", node.title);
        node.setAttribute("aria-pressed", "false");
        node.classList.toggle("lr-low", !!isLow(ch));
        node.tabIndex = $("original").querySelector("button") ? -1 : 0;
        node.onclick = () => { if (activeChar !== ch) selectChar(ch); };
        node.onfocus = () => selectChar(ch);
      }
      $("original").append(node);
    });
    candidate.forEach((text, i) => {
      const node = document.createElement(added.has(i) ? "mark" : "span");
      node.textContent = text;
      $("candidate").append(node);
    });
    const low = line.characters?.find(isLow);
    if (low) selectChar(low);
    else {
      $("score").textContent = chars.size ? "点字查看分数" : "";
      draw();
    }
  }

  function draw() {
    if (!dialog.open || !current) return;
    const {line} = current;
    const missing = !validBox(line.box) ? "缺少原行位置" : !scan.complete ? "正在载入原页…" :
      !scan.naturalWidth ? "原页加载失败，仍可校订文字。请关闭后重新载入原页。" : "";
    $("image-state").textContent = missing;
    canvas.hidden = !!missing;
    $("fit").textContent = `${zoom * 100}%`;
    $("minus").disabled = zoom <= 1 || !!missing;
    $("plus").disabled = zoom >= 4 || !!missing;
    if (missing) return;
    const sx = scan.naturalWidth / 1000, sy = scan.naturalHeight / 1000;
    const [x, y, r, b] = line.box;
    const pad = Math.max(3, (b - y) * sy * .28);
    const ox = Math.max(0, x * sx - pad), oy = Math.max(0, y * sy - pad);
    canvas.width = Math.ceil(Math.min(scan.naturalWidth, r * sx + pad) - ox);
    canvas.height = Math.ceil(Math.min(scan.naturalHeight, b * sy + pad) - oy);
    canvas.style.width = `${Math.min(preview.clientWidth, canvas.width * 2) * zoom}px`;
    canvas.setAttribute("aria-label", `第 ${current.number} 行原图裁片`);
    const ctx = canvas.getContext("2d");
    ctx.drawImage(scan, -ox, -oy);
    let center = 0;
    for (const ch of line.characters || []) {
      if ((!isLow(ch) && ch !== activeChar) || !validBox(ch.box)) continue;
      const [a, t, c, d] = ch.box;
      ctx.strokeStyle = ch === activeChar ? "#116951" : "#b25217";
      ctx.lineWidth = Math.max(1, canvas.width / canvas.clientWidth * 2);
      ctx.setLineDash(ch === activeChar ? [] : [4, 3]);
      ctx.strokeRect(a * sx - ox, t * sy - oy, (c - a) * sx, (d - t) * sy);
      if (ch === activeChar) center = ((a + c) / 2 * sx - ox) / canvas.width;
    }
    preview.scrollLeft = center * canvas.clientWidth - preview.clientWidth / 2;
    preview.scrollTop = (preview.scrollHeight - preview.clientHeight) / 2;
  }

  const changed = () => current && input.value !== current.line.text;
  const discard = () => !changed() || window.confirm("本行改字尚未应用。放弃改字并继续？");

  function actions() {
    const {line, status} = current;
    const dirty = changed();
    $("clear").hidden = !status;
    $("confirm").hidden = !!target.insert || status === "confirmed" || status === "corrected";
    $("confirm").textContent = target.reason ? "确认已核对" : "确认无误";
    $("ignore").hidden = status === "ignored" || status === "corrected";
    const revert = line.flags?.includes("auto_corrected") && line.original_text && line.original_text !== line.text;
    $("adopt").hidden = !!target.reason || (!revert && (!line.candidate || line.candidate === line.text));
    $("adopt").textContent = revert ? "恢复基础识别" : "采用候选";
    $("apply").hidden = !!target.reason || (!target.insert && !dirty);
    $("apply").textContent = target.insert ? "补入正文" : "应用改字";
    $("apply").disabled = !input.value.trim();
    for (const id of ["clear", "confirm", "ignore", "adopt"]) $(id).disabled = !!dirty;
    $("confirm").classList.toggle("primary", !dirty && !target.insert);
  }

  function show(row) {
    current = row;
    $("message").textContent = $("error").textContent = "";
    $("detail").hidden = $("actions").hidden = !row;
    $("empty").hidden = !!row;
    if (!row) {
      $("empty").textContent = !snapshot.lines.length ? "本页没有逐行记录，可重新转换或按框取字。" :
        view === "pending" ? "本页没有待处理的疑点。" : "当前阈值下没有疑点。";
      return;
    }
    const {line, number, flags, status} = row;
    const index = rows.indexOf(row);
    $("line").value = line.id;
    $("prev").disabled = index === 0;
    $("next").disabled = index === rows.length - 1;
    $("summary").textContent = [`第 ${number} 行`, statuses[status] || "未复核", ...flags.map(f => flagNames[f] || f)].join(" · ");
    target = findTarget(line, snapshot.blocks);
    $("locate").textContent = target.locate ? "定位到正文" : "返回正文";
    $("label").textContent = target.reason ? "识别记录（只读）" : target.insert ? "待补入文字" : "校订文字";
    $("help").textContent = status === "corrected" && target.reason ? "最新校文请查看正文。" :
      target.reason || (target.insert ? "补入前请确认正文确有漏行。" : "");
    input.readOnly = !!target.reason;
    input.value = line.text;
    actions();
    compare(line);
    dialog.querySelector(".dialog-content").scrollTop = 0;
  }

  function filter(lineId, fallback = 0) {
    const all = snapshot.lines.map((line, i) => ({line, number: i + 1, flags: flagsFor(line), status: snapshot.line_reviews?.[line.id]}));
    const issues = all.filter(row => row.flags.length);
    const groups = {all, issues, pending: issues.filter(row => !row.status)};
    rows = groups[view];
    for (const btn of filters) {
      btn.setAttribute("aria-pressed", String(btn.dataset.view === view));
      btn.querySelector("span").textContent = groups[btn.dataset.view].length;
    }
    $("line").replaceChildren(...rows.map(({line, number, status}, i) => new Option(
      `${i + 1} / ${rows.length}　行 ${number} · ${statuses[status] || "未复核"}　${line.text.slice(0, 48)}`, line.id)));
    show(rows.find(row => row.line.id === lineId) || rows[Math.min(fallback, rows.length - 1)]);
  }

  function apply(status, replacement) {
    const {line, number} = current;
    try {
      const edit = {page: snapshot.page, lineId: line.id, status};
      const latest = tools.snapshot();
      if (latest?.page !== snapshot.page || latest.line_reviews?.[line.id] !== current.status) {
        throw new Error("复核记录已变化，请重新打开校验器核对。");
      }
      const fresh = findTarget(line, latest.blocks);
      if (fresh.reason !== target.reason || fresh.block?.id !== target.block?.id ||
          fresh.locate?.id !== target.locate?.id || fresh.locate?.text !== target.locate?.text) {
        throw new Error("正文已变化，请重新打开校验器核对。");
      }
      if (replacement !== undefined) {
        if (target.reason || !replacement.trim() || marked(replacement)) throw new Error("请填写有效文字，不可添加行内标记。");
        if (target.insert) edit.insertText = replacement;
        else {
          const {block} = target;
          const text = block.text.replace(line.text, () => replacement);
          Object.assign(edit, {blockId: block.id, expected: block, patch: {text, text_edited: true}});
        }
      }
      tools.edit(edit);
      if (edit.patch) trackEdit(edit.expected, edit.patch.text, line);
      snapshot = tools.snapshot();
      filter(line.id, rows.indexOf(current));
      $("message").textContent = `第 ${number} 行${statuses[status] || "已撤销复核"}`;
      if (!dialog.contains(document.activeElement) || document.activeElement.hidden) $(current ? "line" : "close").focus();
    } catch (error) {
      $("error").textContent = error.message;
    }
  }

  function open(lineId) {
    if (dialog.open && !discard()) return;
    const previousPage = snapshot?.page;
    snapshot = tools.snapshot();
    if (!snapshot) return;
    if (snapshot.page !== previousPage) edited.clear();
    snapshot.lines ??= [];
    const requested = snapshot.lines.find(row => row.id === lineId);
    view = requested && !flagsFor(requested).length ? "all" : "issues";
    $("page").textContent = `第 ${snapshot.page} 页`;
    $("threshold").value = Math.round(threshold * 100);
    dialog.querySelector(".lr-filters").hidden = !snapshot.lines.length;
    if (!dialog.open) dialog.showModal();
    zoom = 1;
    filter(lineId);
    if (lineId && !requested) $("error").textContent = "本页没有对应的识别行，请核对页码。";
  }

  for (const btn of filters) btn.onclick = () => {
    if (view === btn.dataset.view || !discard()) return;
    view = btn.dataset.view;
    filter(current?.line.id);
  };
  $("threshold").onchange = event => {
    const field = event.target;
    if (!field.checkValidity() || !discard()) { field.value = Math.round(threshold * 100); return; }
    threshold = field.valueAsNumber / 100;
    filter(current?.line.id);
  };
  $("line").onchange = event => {
    if (discard()) show(rows[event.target.selectedIndex]);
    else event.target.value = current.line.id;
  };
  function step(direction) {
    const next = rows[rows.indexOf(current) + direction];
    if (!next || !discard()) return;
    show(next);
    if (!dialog.contains(document.activeElement)) $(direction > 0 ? "prev" : "next").focus();
  }
  $("prev").onclick = () => step(-1);
  $("next").onclick = () => step(1);
  $("minus").onclick = () => { zoom -= .5; draw(); };
  $("plus").onclick = () => { zoom += .5; draw(); };
  $("fit").onclick = () => { zoom = 1; draw(); };
  scan.addEventListener("load", draw);
  scan.addEventListener("error", draw);
  window.addEventListener("resize", draw);
  input.oninput = () => { $("error").textContent = ""; actions(); };
  $("confirm").onclick = () => apply("confirmed");
  $("ignore").onclick = () => apply("ignored");
  $("clear").onclick = () => apply(null);
  $("apply").onclick = () => apply("corrected", input.value);
  $("adopt").onclick = () => {
    const line = current.line;
    apply("corrected", line.flags?.includes("auto_corrected") ? line.original_text : line.candidate);
  };
  $("locate").onclick = () => {
    if (!discard()) return;
    dialog.close();
    tools.go(snapshot.page, target.locate?.id);
  };
  $("close").onclick = () => { if (discard()) dialog.close(); };
  dialog.oncancel = event => { if (!discard()) event.preventDefault(); };
  dialog.onkeydown = event => {
    if (event.isComposing || event.defaultPrevented || !current) return;
    if (event.target === $("threshold") && event.key === "Enter") {
      if (event.target.reportValidity()) event.target.blur();
      return;
    }
    if (event.target === input && (event.ctrlKey || event.metaKey) && event.key === "Enter") {
      event.preventDefault();
      if (!$("apply").hidden && !event.repeat) $("apply").click();
      return;
    }
    if (event.target.matches("input, textarea, select") || event.target === preview || event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
    if (event.target.closest("#lr-original") && ["ArrowUp", "ArrowDown"].includes(event.key)) {
      event.preventDefault();
      const chars = [...$("original").querySelectorAll("button")];
      chars[chars.indexOf(event.target) + (event.key === "ArrowUp" ? -1 : 1)]?.focus();
      return;
    }
    if (["ArrowLeft", "ArrowRight"].includes(event.key)) {
      event.preventDefault();
      step(event.key === "ArrowLeft" ? -1 : 1);
    }
  };
  window.ebkitLineReview = {open};
  document.querySelector("#line-review-open").addEventListener("click", () => open());
})();
