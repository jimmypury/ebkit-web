(() => {
  "use strict";

  const sequence = (n, fn) => Array.from({length: n}, (_, i) => fn(i));
  const clamp = (n, min, max) => Math.max(min, Math.min(max, n));
  const blank = () => ({text: ""});
  const column = i => (i < 26 ? "" : column(Math.floor(i / 26) - 1)) + String.fromCharCode(65 + i % 26);
  const address = (r, c) => column(c) + (r + 1);
  const limits = "表格最多 200 行、60 列，共 5000 个格位。";
  const validSize = (h, w) => Number.isInteger(h) && Number.isInteger(w) && h > 0 && w > 0 && h <= 200 && w <= 60 && h * w <= 5000;
  const textLimit = "每格最多 5000 字，不能包含无效控制字符。";
  const validText = text => typeof text === "string" && Array.from(text).length <= 5000 &&
    !/[^\t\n\r\u0020-\uD7FF\uE000-\uFFFD\u{10000}-\u{10FFFF}]/u.test(text);
  const even = n => sequence(n + 1, i => +(1000 * i / n).toFixed(4));
  const checkAxis = (axis, n) => Array.isArray(axis) && axis.length === n + 1 && axis[0] === 0 && axis[n] === 1000 &&
    axis.every((v, i) => Number.isFinite(v) && (!i || v > axis[i - 1]));

  // All positions within one merged cell share the same object. structuredClone preserves that identity.
  function unpack({rows, grid}) {
    if (!rows?.length) return {slots: [], grid: null};
    const height = rows.length, width = rows[0].reduce((n, cell) => n + (cell.colspan ?? 1), 0);
    if (!validSize(height, width)) throw new Error(limits);
    const slots = sequence(height, () => Array(width).fill(null));
    const invalid = new Error("单元格有重叠、缺失或跨度错误，请核对表格结构。");
    rows.forEach((row, r) => {
      let c = 0;
      for (const {text = "", rowspan = 1, colspan = 1} of row) {
        while (slots[r][c]) c++;
        if (!validSize(rowspan, colspan) || r + rowspan > height || c + colspan > width) throw invalid;
        if (!validText(text)) throw new Error(textLimit);
        const cell = {text};
        for (let i = r; i < r + rowspan; i++) {
          if (slots[i].slice(c, c + colspan).some(Boolean)) throw invalid;
          slots[i].fill(cell, c, c + colspan);
        }
      }
      if (slots[r].includes(null)) throw invalid;
    });
    grid ??= {x: even(width), y: even(height), header_rows: 0};
    if (!checkAxis(grid.x, width) || !checkAxis(grid.y, height) || !Number.isInteger(grid.header_rows) ||
        grid.header_rows < 0 || grid.header_rows > height) throw new Error("分隔线与表格行列不匹配。");
    return {slots, grid: structuredClone(grid)};
  }

  function bounds(slots) {
    const spans = new Map();
    slots.forEach((row, r) => row.forEach((cell, c) => {
      if (!spans.has(cell)) spans.set(cell, {top: r, left: c});
      Object.assign(spans.get(cell), {bottom: r, right: c});
    }));
    return spans;
  }

  // A header boundary cannot cut through any vertical span, including in other columns.
  function cutsCell(slots, at) {
    return at > 0 && at < slots.length && slots[at].some((cell, c) => cell === slots[at - 1][c]);
  }

  function pack({slots, grid}) {
    const rows = slots.map(() => []);
    for (const [{text}, {top, bottom, left, right}] of bounds(slots)) {
      rows[top].push({text, rowspan: bottom - top + 1, colspan: right - left + 1});
    }
    return {rows, grid};
  }

  // Expand until the rectangle contains every intersected merged cell in full.
  function selection(slots, spans, [r, c], [y, x]) {
    let top = Math.min(r, y), bottom = Math.max(r, y), left = Math.min(c, x), right = Math.max(c, x);
    const cells = new Set();
    let changed;
    do {
      changed = false;
      for (let i = top; i <= bottom; i++) {
        for (let j = left; j <= right; j++) {
          const cell = slots[i][j];
          if (cells.has(cell)) continue;
          cells.add(cell);
          const rect = spans.get(cell);
          if (rect.top < top || rect.left < left || rect.bottom > bottom || rect.right > right) {
            top = Math.min(top, rect.top); left = Math.min(left, rect.left);
            bottom = Math.max(bottom, rect.bottom); right = Math.max(right, rect.right);
            changed = true;
          }
        }
      }
    } while (changed);
    return {top, bottom, left, right, cells};
  }

  function resize(state, axis, at, insert) {
    const {slots, grid} = state;
    const lines = grid[axis];
    if (insert) {
      // Split the reference interval, keeping distant scan coordinates intact.
      const i = clamp(at, 1, lines.length - 1);
      const middle = +((lines[i - 1] + lines[i]) / 2).toFixed(4);
      if (middle <= lines[i - 1] || middle >= lines[i]) throw new Error("分隔线太近，请先拉开间距。");
      lines.splice(i, 0, middle);
    } else lines.splice(Math.max(1, at), 1);
    const between = (a, b) => a && a === b ? a : blank();
    if (axis === "y") {
      if (insert) slots.splice(at, 0, sequence(slots[0].length, j => between(slots[at - 1]?.[j], slots[at]?.[j])));
      else slots.splice(at, 1);
      if (at < grid.header_rows) grid.header_rows += insert ? 1 : -1;
    } else {
      for (const row of slots) {
        if (insert) row.splice(at, 0, between(row[at - 1], row[at]));
        else row.splice(at, 1);
      }
    }
  }

  const icon = id => `<svg class="icon" aria-hidden="true"><use href="#${id}"/></svg>`;
  const markup = `
    <div class="bar dialog-head">
      <h2 id="te-title">表格编辑<span id="te-size"></span></h2>
      <div class="tools">
        <button class="btn plain" id="te-undo" aria-label="撤销" title="撤销（Ctrl / ⌘ + Z）">${icon("undo-icon")}<span>撤销</span></button>
        <button class="btn plain" id="te-redo" aria-label="重做" title="重做（Ctrl / ⌘ + Shift + Z）">${icon("redo-icon")}<span>重做</span></button>
        <button class="btn square plain" id="te-close" aria-label="关闭表格编辑" autofocus>${icon("close")}</button>
      </div>
    </div>
    <div class="te-body">
      <section class="panel" aria-labelledby="te-source-title">
        <div class="bar te-bar">
          <h3 id="te-source-title">原图与分隔线</h3>
          <div class="tools zoom">
            <button id="te-out" class="btn square plain" aria-label="缩小表格原图">${icon("minus")}</button>
            <button id="te-fit" class="btn plain" title="适应窗口">100%</button>
            <button id="te-in" class="btn square plain" aria-label="放大表格原图">${icon("plus")}</button>
          </div>
        </div>
        <div id="te-view" tabindex="0" aria-label="表格原图，拖动分隔线或用方向键微调">
          <div id="te-paper" hidden>
            <canvas aria-label="原页选框内的表格"></canvas>
            <div id="te-mark"></div><div id="te-lines"></div>
          </div>
          <span class="hint" id="te-loading" role="status">正在载入原图…</span>
        </div>
        <div class="te-actions">
          <div class="tools">
            <button class="btn" id="te-detect">自动识别表格</button>
            <button class="btn" id="te-recognize" title="根据当前分隔线和合并范围重新识别全表文字">按网格填字</button>
            <button class="btn" id="te-cell-ocr" title="使用本机 RapidOCR 识别选中单元格">识别单元格</button>
          </div>
        </div>
      </section>
      <section class="panel" aria-labelledby="te-content-title">
        <div class="bar te-bar">
          <h3 id="te-content-title">表格内容</h3>
          <div class="tools" id="te-settings">
            <label>表头行数<select id="te-header"></select></label>
            <button class="btn" id="te-range" aria-pressed="false" title="选中起点，开启多选后点按终点">多选</button>
          </div>
        </div>
        <div id="te-empty">
          <strong>手动建表</strong>
          <form>
            <label>行<input id="te-rows" type="number" min="1" max="200" value="4" required inputmode="numeric"></label>
            <label>列<input id="te-cols" type="number" min="1" max="60" value="3" required inputmode="numeric"></label>
            <button class="btn" type="submit">创建表格</button>
          </form>
        </div>
        <div id="te-editor">
          <div class="te-toolbar" role="group" aria-label="编辑行列与单元格">
            <div class="tools">
              <button class="btn" data-line="y" data-op="before">上插行</button>
              <button class="btn" data-line="y" data-op="after">下插行</button>
              <button class="btn" data-line="y" data-op="remove" title="删除所选区域的首行">删行</button>
            </div>
            <div class="tools">
              <button class="btn" data-line="x" data-op="before">左插列</button>
              <button class="btn" data-line="x" data-op="after">右插列</button>
              <button class="btn" data-line="x" data-op="remove" title="删除所选区域的首列">删列</button>
            </div>
            <div class="tools">
              <button class="btn" id="te-merge" title="合并选中单元格并保留文字">合并</button>
              <button class="btn" id="te-split" title="拆分单元格，文字保留在左上角">拆分</button>
            </div>
          </div>
          <div id="te-sheet"><table role="grid" aria-label="编辑表格" aria-multiselectable="true" title="双击或按 Enter 编辑，拖选或按住 Shift 多选"></table></div>
          <div id="te-field">
            <label for="te-text" id="te-address"></label>
            <textarea id="te-text" rows="2" aria-label="单元格文字" placeholder="输入单元格文字" spellcheck="false"></textarea>
          </div>
        </div>
      </section>
    </div>
    <div id="te-status" role="status" hidden></div>
    <div class="bar dialog-foot">
      <div class="tools">
        <select id="te-format" aria-label="表格下载格式"><option value="xlsx">XLSX</option><option value="csv">CSV</option><option value="html">HTML</option></select>
        <button class="btn" id="te-download">${icon("out")}下载表格</button>
      </div>
      <div class="tools"><button class="btn" id="te-cancel">取消</button><button class="btn primary" id="te-apply">应用修改</button></div>
    </div>`;

  function open(blockId) {
    const api = window.proofTools;
    const snapshot = api.snapshot();
    const expected = snapshot?.blocks.find(b => b.id === blockId && b.kind === "table");
    if (!expected || document.querySelector("#table-editor[open]")) return;
    const {page} = snapshot, {box} = expected;
    let state;
    try { state = unpack(expected); }
    catch (error) { api.error(error.message); return; }
    const dialog = document.createElement("dialog");
    dialog.id = "table-editor";
    dialog.setAttribute("aria-labelledby", "te-title");
    dialog.innerHTML = markup;
    document.body.append(dialog);
    const $ = selector => dialog.querySelector(selector);
    const sheet = $("table"), text = $("#te-text"), header = $("#te-header"), status = $("#te-status");
    const view = $("#te-view"), paper = $("#te-paper"), lines = $("#te-lines"), mark = $("#te-mark");
    const scan = document.querySelector("#scan"), canvas = $("canvas");
    const history = [], future = [], nodes = new Map();
    let spans, range, pending, editing = false, multi = false, zoom = 1;
    let anchor = [0, 0], end = anchor;

    function message(value = "", error = false) {
      status.textContent = value;
      status.hidden = !value;
      status.classList.toggle("te-error", error);
    }
    function historyButtons() {
      $("#te-undo").disabled = !!pending || !history.length;
      $("#te-redo").disabled = !!pending || !future.length;
    }
    function snapshotEdit() { return structuredClone({state, anchor, end}); }
    function remember(previous = snapshotEdit()) {
      history.push(previous);
      if (history.length > 40) history.shift();
      future.length = 0;
      historyButtons();
      message();
    }
    function restore(from, to) {
      if (pending || !from.length) return;
      const active = document.activeElement, inSheet = sheet.contains(active);
      to.push(snapshotEdit());
      ({state, anchor, end} = from.pop());
      message();
      render();
      if (inSheet && state.grid) nodes.get(state.slots[end[0]][end[1]]).focus();
      if (active.dataset.axis) {
        lines.querySelector(`[data-axis="${active.dataset.axis}"][data-index="${active.dataset.index}"]`)?.focus();
      }
    }
    $("#te-undo").onclick = () => restore(history, future);
    $("#te-redo").onclick = () => restore(future, history);
    dialog.onkeydown = event => {
      if (event.isComposing || !(event.ctrlKey || event.metaKey)) return;
      const key = event.key.toLowerCase();
      if (key === "z" || key === "y") {
        event.preventDefault();
        if (event.shiftKey || key === "y") restore(future, history);
        else restore(history, future);
      }
    };

    function updateZoom(value) {
      if (paper.hidden) return;
      zoom = clamp(value, 0.5, 8);
      const ratio = Math.min((view.clientWidth - 40) / canvas.width, (view.clientHeight - 40) / canvas.height);
      paper.style.setProperty("--te-width", `${canvas.width * ratio * zoom}px`);
      paper.style.setProperty("--te-height", `${canvas.height * ratio * zoom}px`);
      $("#te-fit").textContent = `${Math.round(zoom * 100)}%`;
      $("#te-out").disabled = zoom <= 0.5;
      $("#te-in").disabled = zoom >= 8;
    }
    $("#te-in").onclick = () => updateZoom(zoom * 1.5);
    $("#te-out").onclick = () => updateZoom(zoom / 1.5);
    $("#te-fit").onclick = () => updateZoom(1);
    const observer = new ResizeObserver(() => updateZoom(zoom));
    observer.observe(view);
    function drawScan() {
      if (!scan.naturalWidth) {
        $("#te-loading").textContent = "原图载入失败，可继续编辑表格。";
        return;
      }
      const [x, y, right, bottom] = box.map((v, i) => v * (i % 2 ? scan.naturalHeight : scan.naturalWidth) / 1000);
      canvas.width = Math.max(1, Math.round(right - x));
      canvas.height = Math.max(1, Math.round(bottom - y));
      canvas.getContext("2d").drawImage(scan, x, y, right - x, bottom - y, 0, 0, canvas.width, canvas.height);
      $("#te-loading").hidden = true;
      paper.hidden = false;
      updateZoom(1);
    }
    function highlight() {
      if (!range) return;
      const {x, y} = state.grid, {top, bottom, left, right} = range;
      mark.style.inset = `${y[top] / 10}% ${100 - x[right + 1] / 10}% ${100 - y[bottom + 1] / 10}% ${x[left] / 10}%`;
    }
    function separator(axis, index) {
      const values = state.grid[axis], vertical = axis === "x";
      const line = document.createElement("div");
      line.dataset.axis = axis;
      line.dataset.index = index;
      line.tabIndex = index === 1 ? 0 : -1;
      line.setAttribute("role", "slider");
      line.setAttribute("aria-label", `第 ${index} ${vertical ? "列右侧" : "行下方"}分隔线`);
      line.setAttribute("aria-orientation", vertical ? "horizontal" : "vertical");
      line.title = vertical ? "左右微调，上下切换列分隔线" : "上下微调，左右切换行分隔线";
      line.onfocus = () => {
        lines.querySelector(`[data-axis="${axis}"][tabindex="0"]`).tabIndex = -1;
        line.tabIndex = 0;
      };
      function paint() {
        const v = values[index];
        line.style[vertical ? "left" : "top"] = `${v / 10}%`;
        line.setAttribute("aria-valuemin", values[index - 1]);
        line.setAttribute("aria-valuemax", values[index + 1]);
        line.setAttribute("aria-valuenow", v);
        line.setAttribute("aria-valuetext", `${+(v / 10).toFixed(3)}%`);
        highlight();
      }
      function move(v) {
        const lower = values[index - 1], upper = values[index + 1];
        const gap = Math.min(1, (upper - lower) / 3);
        const next = +clamp(v, lower + gap, upper - gap).toFixed(4);
        if (next > lower && next < upper) values[index] = next;
        paint();
        const prev = line.previousElementSibling, following = line.nextElementSibling;
        if (prev?.dataset.axis === axis) prev.setAttribute("aria-valuemax", values[index]);
        if (following?.dataset.axis === axis) following.setAttribute("aria-valuemin", values[index]);
      }
      line.onkeydown = event => {
        const keys = vertical ? ["ArrowLeft", "ArrowRight"] : ["ArrowUp", "ArrowDown"];
        if (!event.key.startsWith("Arrow")) return;
        event.preventDefault();
        if (!keys.includes(event.key)) {
          const next = ["ArrowLeft", "ArrowUp"].includes(event.key) ? line.previousElementSibling : line.nextElementSibling;
          if (next?.dataset.axis === axis) next.focus();
          return;
        }
        const previous = snapshotEdit(), before = values[index];
        move(before + (event.key === keys[0] ? -1 : 1) * (event.shiftKey ? 10 : 1));
        if (before !== values[index]) remember(previous);
      };
      line.onpointerdown = event => {
        if (event.button !== 0 || !event.isPrimary) return;
        event.preventDefault();
        line.focus({preventScroll: true});
        const previous = snapshotEdit(), before = values[index];
        const start = vertical ? event.clientX : event.clientY;
        const rect = paper.getBoundingClientRect();
        line.setPointerCapture(event.pointerId);
        line.onpointermove = e => {
          if (e.pointerId === event.pointerId) move(before + 1000 * ((vertical ? e.clientX : e.clientY) - start) / (vertical ? rect.width : rect.height));
        };
        line.onlostpointercapture = () => {
          line.onpointermove = null;
          if (before !== values[index] && values === state.grid?.[axis]) remember(previous);
        };
      };
      paint();
      return line;
    }
    paper.onclick = event => {
      if (event.target !== canvas || !state.grid) return;
      const rect = paper.getBoundingClientRect();
      const locate = (array, proportion) => array.findIndex(v => v > 1000 * proportion) - 1;
      const r = locate(state.grid.y, (event.clientY - rect.top) / rect.height);
      const c = locate(state.grid.x, (event.clientX - rect.left) / rect.width);
      if (r >= 0 && c >= 0) select(r, c, multi || event.shiftKey, true);
    };

    function setMulti(value) {
      multi = value;
      $("#te-range").setAttribute("aria-pressed", String(value));
    }
    $("#te-range").onclick = () => setMulti(!multi);
    function select(r, c, extend, focus) {
      if (!extend) anchor = [r, c];
      end = [r, c];
      const {slots} = state;
      if (range) for (const cell of range.cells) {
        nodes.get(cell).setAttribute("aria-selected", "false");
        nodes.get(cell).tabIndex = -1;
      }
      range = selection(slots, spans, anchor, end);
      const {top, left, bottom, right, cells} = range;
      for (const cell of cells) nodes.get(cell).setAttribute("aria-selected", "true");
      const node = nodes.get(slots[r][c]);
      node.tabIndex = 0;
      if (focus) node.focus({preventScroll: true});
      node.scrollIntoView({block: "nearest", inline: "nearest"});
      const many = cells.size > 1, merged = top !== bottom || left !== right;
      $("#te-address").textContent = address(top, left) + (merged ? `:${address(bottom, right)}` : "");
      text.disabled = many;
      text.placeholder = many ? `已选中 ${cells.size} 个单元格` : "输入单元格文字";
      text.value = many ? "" : slots[r][c].text;
      $("#te-merge").disabled = !many;
      $("#te-split").disabled = many || !merged;
      $("#te-cell-ocr").disabled = many;
      highlight();
    }
    function drawSheet() {
      const {slots, grid} = state;
      const width = slots[0].length;
      spans = bounds(slots);
      nodes.clear();
      sheet.replaceChildren();
      const row = sheet.createTHead().insertRow();
      for (let i = -1; i < width; i++) {
        const th = document.createElement("th");
        th.textContent = i < 0 ? "" : column(i);
        row.append(th);
      }
      const tbody = sheet.createTBody();
      slots.forEach((cells, r) => {
        const tr = tbody.insertRow(), th = document.createElement("th");
        th.scope = "row";
        th.textContent = r + 1;
        tr.append(th);
        if (r < grid.header_rows) tr.className = "te-heading";
        cells.forEach((cell, c) => {
          const {top, left, bottom, right} = spans.get(cell);
          if (r !== top || c !== left) return;
          const td = tr.insertCell();
          td.dataset.r = r; td.dataset.c = c;
          td.rowSpan = bottom - top + 1;
          td.colSpan = right - left + 1;
          td.textContent = cell.text;
          td.tabIndex = -1;
          td.setAttribute("aria-label", address(r, c) + " " + cell.text);
          nodes.set(cell, td);
        });
      });
      sheet.style.minWidth = `${width * 90 + 36}px`;
      select(...end, true, false);
    }
    function render() {
      const {slots, grid} = state, height = slots.length, width = slots[0]?.length;
      const focused = document.activeElement;
      range = null;
      editing = false;
      setMulti(false);
      historyButtons();
      $("#te-size").textContent = height ? `${height} 行 × ${width} 列` : `第 ${page} 页`;
      $("#te-empty").hidden = !!height;
      $("#te-settings").hidden = $("#te-editor").hidden = mark.hidden = !height;
      for (const id of ["apply", "format", "download", "recognize", "cell-ocr"]) $("#te-" + id).disabled = !height;
      lines.replaceChildren();
      if (!height) return;
      header.replaceChildren(...sequence(height + 1, i => {
        const option = new Option(i, i);
        option.disabled = cutsCell(slots, i);
        return option;
      }));
      header.value = grid.header_rows;
      for (const button of dialog.querySelectorAll("[data-line]")) {
        const row = button.dataset.line === "y";
        button.disabled = button.dataset.op === "remove" ? (row ? height : width) <= 1 :
          !validSize(height + Number(row), width + Number(!row));
      }
      for (const axis of ["x", "y"]) {
        for (let i = 1; i < grid[axis].length - 1; i++) lines.append(separator(axis, i));
      }
      drawSheet();
      if (focused.disabled && dialog.contains(focused)) {
        nodes.get(slots[end[0]][end[1]]).focus({preventScroll: true});
      }
    }
    function replace(next) {
      remember();
      state = next;
      anchor = end = [0, 0];
      render();
    }
    $("#te-empty form").onsubmit = event => {
      event.preventDefault();
      const h = $("#te-rows").valueAsNumber, w = $("#te-cols").valueAsNumber;
      if (!validSize(h, w)) return message(limits, true);
      replace({slots: sequence(h, () => sequence(w, blank)), grid: {x: even(w), y: even(h), header_rows: 1}});
    };
    header.onchange = () => {
      remember();
      state.grid.header_rows = Number(header.value);
      render();
    };
    for (const button of dialog.querySelectorAll("[data-line]")) {
      button.onclick = () => {
        const {line, op} = button.dataset, row = line === "y";
        const at = op === "after" ? (row ? range.bottom : range.right) + 1 : row ? range.top : range.left;
        const previous = snapshotEdit();
        try { resize(state, line, at, op !== "remove"); }
        catch (error) { return message(error.message, true); }
        remember(previous);
        anchor = end = [Math.min(row ? at : range.top, state.slots.length - 1), Math.min(row ? range.left : at, state.slots[0].length - 1)];
        render();
      };
    }
    $("#te-merge").onclick = () => {
      const {top, bottom, left, right, cells} = range;
      const value = [...spans.keys()].filter(cell => cells.has(cell)).map(cell => cell.text).filter(Boolean).join("\n");
      if (!validText(value)) return message("合并后的文字超过 5000 字，请先精简。", true);
      remember();
      const merged = {text: value};
      for (let r = top; r <= bottom; r++) state.slots[r].fill(merged, left, right + 1);
      const originalHeader = state.grid.header_rows;
      while (cutsCell(state.slots, state.grid.header_rows)) state.grid.header_rows++;
      anchor = end = [top, left];
      render();
      if (originalHeader !== state.grid.header_rows) message(`为完整保留合并单元格，表头已扩展至 ${state.grid.header_rows} 行。`);
    };
    $("#te-split").onclick = () => {
      const {top, bottom, left, right} = range;
      remember();
      for (let r = top; r <= bottom; r++) {
        for (let c = left; c <= right; c++) if (r !== top || c !== left) state.slots[r][c] = blank();
      }
      anchor = end = [top, left];
      render();
    };

    function pick(td, extend) { select(+td.dataset.r, +td.dataset.c, extend, true); }
    sheet.onpointerdown = event => {
      const td = event.target.closest("td");
      if (!td || event.button !== 0 || !event.isPrimary || event.pointerType === "touch") return;
      pick(td, multi || event.shiftKey);
      sheet.setPointerCapture(event.pointerId);
      sheet.onpointermove = e => {
        const next = document.elementFromPoint(e.clientX, e.clientY)?.closest("td");
        if (next && sheet.contains(next) && next !== nodes.get(state.slots[end[0]][end[1]])) pick(next, true);
      };
      sheet.onlostpointercapture = () => { sheet.onpointermove = null; };
    };
    sheet.onclick = event => {
      const td = event.target.closest("td");
      if (td && (event.pointerType === "touch" || event.detail === 0)) pick(td, multi || event.shiftKey);
    };
    sheet.ondblclick = () => { if (!text.disabled) text.select(); };
    function navigate(key, extend) {
      const [r, c] = end, {top, bottom, left, right} = spans.get(state.slots[r][c]);
      const [y, x] = {ArrowLeft: [r, left - 1], ArrowRight: [r, right + 1], ArrowUp: [top - 1, c], ArrowDown: [bottom + 1, c]}[key];
      if (state.slots[y]?.[x]) select(y, x, extend, true);
    }
    sheet.onkeydown = event => {
      if (event.isComposing || event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.key.startsWith("Arrow")) {
        event.preventDefault();
        navigate(event.key, event.shiftKey);
      } else if (!text.disabled && ["Enter", "F2"].includes(event.key)) {
        event.preventDefault();
        text.select();
      } else if (!text.disabled && event.key.length === 1) {
        text.select();
      }
    };
    text.onkeydown = event => {
      if (event.isComposing || event.key !== "Enter" || event.shiftKey) return;
      event.preventDefault();
      nodes.get(state.slots[end[0]][end[1]]).focus();
      navigate("ArrowDown", false);
    };
    text.onblur = () => { editing = false; };
    text.oninput = () => {
      const cell = state.slots[end[0]][end[1]], node = nodes.get(cell);
      if (!validText(text.value)) {
        text.value = cell.text;
        return message(textLimit + "已保留上次输入。", true);
      }
      if (!editing) remember();
      editing = true;
      message();
      cell.text = text.value;
      node.textContent = cell.text;
      node.setAttribute("aria-label", address(range.top, range.left) + " " + cell.text);
    };

    async function run(label, task) {
      if (pending) return;
      pending = new AbortController();
      $(".te-body").inert = true;
      $("#te-cancel").textContent = "停止等待";
      $("#te-apply").disabled = $("#te-download").disabled = true;
      historyButtons();
      message(label);
      status.classList.add("te-busy");
      try { await task(pending.signal); }
      catch (error) { message(error.message || "请求失败，请重试。", true); }
      finally {
        if (pending.signal.aborted) message("已停止等待，保留当前编辑内容。");
        pending = null;
        status.classList.remove("te-busy");
        $(".te-body").inert = false;
        $("#te-cancel").textContent = "取消";
        $("#te-apply").disabled = $("#te-download").disabled = !state.grid;
        historyButtons();
      }
    }
    function analyze(action) {
      const detect = action === "detect";
      if (state.grid && !confirm(detect ? "自动识别将替换现有网格和文字，是否继续？" : "将按当前网格重新识别并替换表格文字，是否继续？")) return;
      run(detect ? "正在分析表格结构与文字…" : "正在按网格识别文字…", async signal => {
        const body = {action, box, ...(detect ? {} : pack(state))};
        const result = await api.api(`/pages/${page}/table`, "POST", body, signal, 165000);
        if (signal.aborted) return;
        const next = unpack(result);
        if (!next.grid) throw new Error(result.notes?.join(" ") || "未找到表格，请手动创建网格。");
        replace(next);
        message(result.notes?.join(" ") || "识别完成，请对照原图核对文字与分隔线。");
      });
    }
    $("#te-detect").onclick = () => analyze("detect");
    $("#te-recognize").onclick = () => analyze("recognize");
    $("#te-cell-ocr").onclick = () => {
      const {top, bottom, left, right} = range, {x, y} = state.grid, cell = state.slots[top][left];
      const region = [x[left], y[top], x[right + 1], y[bottom + 1]].map((v, i) => {
        const k = i % 2;
        return +(box[k] + v / 1000 * (box[k + 2] - box[k])).toFixed(4);
      });
      if (cell.text && !confirm(`识别结果将替换 ${address(top, left)} 的文字，是否继续？`)) return;
      run("正在本机识别单元格…", async signal => {
        const result = await api.api(`/pages/${page}/extract`, "POST", {mode: "ocr", engine: "rapidocr", box: region}, signal, 165000);
        if (signal.aborted) return;
        if (!result.text?.trim()) throw new Error("未识别到文字，原内容已保留。");
        if (!validText(result.text)) throw new Error(textLimit + "原内容已保留。");
        remember();
        cell.text = result.text;
        render();
        message("单元格识别完成，请核对文字。");
      });
    };
    $("#te-download").onclick = () => run("正在生成表格文件…", async signal => {
      const ident = location.pathname.split("/")[2], format = $("#te-format").value;
      const response = await fetch(`/api/jobs/${ident}/proof/table/export`, {
        method: "POST", headers: {"X-Ebkit": "1", "Content-Type": "application/json"}, signal,
        body: JSON.stringify({...pack(state), format})
      });
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        throw new Error(data?.detail || `下载失败（HTTP ${response.status}）`);
      }
      const blob = await response.blob();
      if (signal.aborted) return;
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = `第${page}页-表格.${format}`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 60000);
        message("已下载表格，尚未写入书页。");
    });
    function beforeUnload(event) {
      if (!history.length) return;
      event.preventDefault();
      event.returnValue = true;
    }
    function close() {
      pending?.abort();
      observer.disconnect();
      window.removeEventListener("beforeunload", beforeUnload);
      scan.removeEventListener("load", drawScan);
      scan.removeEventListener("error", drawScan);
      dialog.close();
      dialog.remove();
    }
    $("#te-apply").onclick = () => {
      try { api.edit({page, blockId, expected, patch: pack(state)}); }
      catch (error) { return message(error.message, true); }
      close();
      document.querySelector("#blocks .block.active .table-open")?.focus({preventScroll: true});
    };
    function cancel() {
      if (!history.length || confirm("放弃尚未应用的表格修改？")) close();
    }
    $("#te-close").onclick = cancel;
    $("#te-cancel").onclick = () => pending ? pending.abort() : cancel();
    dialog.oncancel = event => { event.preventDefault(); $("#te-cancel").click(); };
    window.addEventListener("beforeunload", beforeUnload);
    dialog.showModal();
    render();
    if (scan.complete) drawScan();
    else {
      scan.addEventListener("load", drawScan);
      scan.addEventListener("error", drawScan);
    }
  }
  window.ebkitTableEditor = {open};
})();
