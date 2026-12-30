"use strict";

// This editor works on the converted PDF. Its history is independent of proof edits.
(() => {
  const api = window.proofTools;
  const open = document.querySelector("#preprocess-open");
  const defaults = {
    crop: [0, 0, 1000, 1000], rotate: 0, angle: 0, dewarp: 0,
    deskew: false, auto_crop: false, denoise: false, background: false, sharpen: false,
    grayscale: false, binarize: false, invert: false, brightness: 0, contrast: 100,
    split: "none", split_at: 500, edge: 2400,
  };
  const presets = {
    plain: {},
    scan: {deskew: true, auto_crop: true, denoise: true, sharpen: true},
    book: {deskew: true, background: true, grayscale: true, contrast: 115},
    text: {deskew: true, denoise: true, binarize: true},
  };
  const icon = id => `<svg class="icon" aria-hidden="true"><use href="#${id}"/></svg>`;
  const check = (key, label) => `<label class="check"><input type="checkbox" data-option="${key}">${label}</label>`;
  function slider(key, label, min, max, step = 1) {
    const bounds = `min="${min}" max="${max}" step="${step}"`;
    return `<div class="pp-slider">
      <label for="pp-${key}">${label}</label>
      <input type="range" id="pp-${key}" data-option="${key}" ${bounds}>
      <input type="number" aria-label="${label}数值" data-number="${key}" ${bounds} required>
    </div>`;
  }

  const dialog = document.createElement("dialog");
  dialog.id = "preprocess-dialog";
  dialog.setAttribute("aria-labelledby", "pp-title");
  dialog.innerHTML = `
    <div class="bar dialog-head">
      <h2 id="pp-title">图像预处理 <span class="status" id="pp-page"></span></h2>
      <div class="tools" id="pp-history">
        <button class="btn plain" id="pp-undo" title="撤销 (Ctrl / ⌘ + Z)" aria-label="撤销">${icon("undo-icon")}<span>撤销</span></button>
        <button class="btn plain" id="pp-redo" title="重做 (Ctrl / ⌘ + Shift + Z)" aria-label="重做">${icon("redo-icon")}<span>重做</span></button>
        <button class="btn plain" id="pp-reset" title="重置全部图像设置" aria-label="重置">${icon("reset-icon")}<span>重置</span></button>
        <button class="btn plain square" id="pp-close" aria-label="关闭图像预处理" autofocus>${icon("close")}</button>
      </div>
    </div>
    <div class="pp-body">
      <section class="pp-work" aria-label="当前页预览">
        <div class="bar pp-bar">
          <div class="tools pp-group" role="group" aria-label="查看图像">
            <button class="btn plain" data-view="source">原图</button>
            <button class="btn plain" data-view="both">对比</button>
            <button class="btn plain" data-view="result">效果</button>
          </div>
          <div class="tools zoom">
            <button class="btn plain square" id="pp-out" aria-label="缩小预览">${icon("minus")}</button>
            <button class="btn plain" id="pp-fit" title="恢复整页显示">100%</button>
            <button class="btn plain square" id="pp-in" aria-label="放大预览">${icon("plus")}</button>
          </div>
        </div>
        <div id="pp-stage">
          <div class="pp-pane" id="pp-before">
            <div class="pp-caption">原图 <span id="pp-geometry"></span></div>
            <div class="pp-viewport" tabindex="0" aria-label="原图与裁剪范围">
              <div id="pp-paper" hidden>
                <canvas id="pp-scan" role="img" aria-label="当前页原图"></canvas>
                <svg viewBox="0 0 1000 1000" preserveAspectRatio="none" aria-hidden="true">
                  <path id="pp-mask" fill-rule="evenodd"/>
                  <polygon id="pp-outline" vector-effect="non-scaling-stroke"/>
                </svg>
                ${["左上", "右上", "右下", "左下"].map((corner, i) =>
                  `<button class="pp-handle" data-point="${i}" data-corner="${corner}" aria-describedby="pp-help"></button>`).join("")}
              </div>
              <div class="placeholder" id="pp-image-state"><span>正在载入原图…</span><button class="btn" id="pp-reload" hidden>重新载入</button></div>
            </div>
          </div>
          <div class="pp-pane" id="pp-after">
            <div class="pp-caption">处理后 <span id="pp-size"></span></div>
            <div class="pp-viewport" tabindex="0" aria-label="处理后预览">
              <div id="pp-images"></div>
              <div class="placeholder" id="pp-wait"><span class="spinner"></span><span>正在生成预览…</span></div>
            </div>
          </div>
        </div>
        <div class="bar pp-feedback">
          <div role="status" id="pp-status"></div>
          <button class="btn" id="pp-preview">更新预览</button>
        </div>
      </section>
      <section class="pp-settings" aria-label="图像设置">
        <div class="pp-section">
          <label class="bar">快速预设<select id="pp-preset" title="替换自动校正和画质设置，保留手动几何调整与输出设置">
            <option value="" disabled>自定义</option><option value="plain">原始画质</option><option value="scan">常规扫描</option>
            <option value="book">旧书去底色</option><option value="text">黑白文字</option>
          </select></label>
        </div>
        <div class="pp-section">
          <div class="bar"><h3>裁剪与校正</h3><button class="btn plain" id="pp-clear">恢复整页</button></div>
          <div class="tools pp-group" role="group" aria-label="原图选区方式">
            <button class="btn plain" id="pp-crop">矩形裁剪</button>
            <button class="btn plain" id="pp-perspective">四角透视</button>
          </div>
          <p id="pp-help" class="visually-hidden">拖动原图四角，方向键微调。</p>
          <label class="bar">顺时针旋转<select data-option="rotate">
            <option value="0">0°</option><option value="90">90°</option>
            <option value="180">180°</option><option value="270">270°</option>
          </select></label>
          ${slider("angle", "微调 (°)", -15, 15, 0.1)}
          ${slider("dewarp", "曲面拉直", -100, 100)}
          <p class="hint">下垂用正值，上拱用负值。</p>
          <div class="pp-checks">${check("deskew", "自动纠偏")}${check("auto_crop", "自动裁边")}</div>
        </div>
        <div class="pp-section">
          <h3>画质增强</h3>
          <div class="pp-checks">
            ${check("denoise", "降噪")}${check("background", "去书脊与透印")}
            ${check("sharpen", "锐化")}${check("grayscale", "灰度")}
            ${check("binarize", "自适应二值化")}${check("invert", "反色")}
          </div>
          ${slider("brightness", "亮度", -100, 100)}
          ${slider("contrast", "对比度 (%)", 50, 200)}
        </div>
        <div class="pp-section">
          <h3>拆页与输出</h3>
          <label class="bar">跨页拆分<select data-option="split">
            <option value="none">不拆分</option><option value="ltr">先左后右</option><option value="rtl">先右后左</option>
          </select></label>
          <div id="pp-split" hidden>
            ${slider("split_at", "分割线 (‰)", 100, 900)}
            <p class="hint">从左侧起算，500 居中。</p>
          </div>
          ${slider("edge", "长边 (px)", 1200, 4000)}
        </div>
      </section>
    </div>
    <div class="dialog-foot">
      <p id="pp-error" role="alert" hidden></p>
      <div id="pp-submit">
        <div class="tools pp-target">
          <label for="pp-scope">应用范围</label>
          <select id="pp-scope">
            <option value="current">当前页</option><option value="odd">奇数页</option>
            <option value="even">偶数页</option><option value="all">全部页</option>
            <option value="range">指定页码</option>
          </select>
          <input id="pp-pages" type="text" aria-label="指定页码" placeholder="如 2,5-9" maxlength="16000" autocomplete="off" hidden>
        </div>
        <p id="pp-warning">选中页转为图片并在本机重识别。新任务不继承校订稿及选中页的链接、注释。</p>
        <button class="btn primary" id="pp-apply" aria-describedby="pp-warning">新建识别任务</button>
      </div>
      <div id="pp-success" class="bar" hidden><strong role="status"></strong><a class="btn primary" href="/">去工作台</a></div>
    </div>`;
  document.body.append(dialog);
  const $ = selector => dialog.querySelector(selector);
  const all = selector => dialog.querySelectorAll(selector);
  const paper = $("#pp-paper"), canvas = $("#pp-scan"), images = $("#pp-images");
  const scan = document.querySelector("#scan");
  const scope = $("#pp-scope"), pages = $("#pp-pages"), apply = $("#pp-apply");
  const undo = [], redo = [];
  let page, total, revision, options, zoom, drag, timer, pending, running, saving = false;
  const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

  function points({crop: [x, y, r, b], perspective}) {
    return perspective || [[x, y], [r, y], [r, b], [x, b]];
  }
  function outline(selection = options) {
    const corners = points(selection);
    $("#pp-mask").setAttribute("d", `M0 0H1000V1000H0Z M${corners.join(" L")}Z`);
    $("#pp-outline").setAttribute("points", corners.join(" "));
    all(".pp-handle").forEach((button, i) => {
      const [x, y] = corners[i];
      button.style.left = `${x / 10}%`;
      button.style.top = `${y / 10}%`;
      button.title = `${button.dataset.corner}角 · ${x}, ${y} / 1000`;
      button.setAttribute("aria-label", button.title);
    });
    $("#pp-geometry").textContent = selection.perspective ? "四角透视" :
      `保留 ${(corners[2][0] - corners[0][0]) / 10}% × ${(corners[2][1] - corners[0][1]) / 10}%`;
  }

  // Fit each sheet at the same zoom factor. A split preview follows output page order.
  function fit() {
    for (const sheet of [paper, images]) {
      const viewport = sheet.parentElement;
      const scans = sheet === paper ? [scan] : [...images.children];
      if (!viewport.clientWidth || !scans.length || scans.some(img => !img.naturalWidth)) continue;
      const ratios = scans.map(img => img.naturalWidth / img.naturalHeight);
      const gap = (scans.length - 1) * 8;
      const height = Math.max(1, Math.min((viewport.clientWidth - 40 - gap) /
        ratios.reduce((sum, ratio) => sum + ratio), viewport.clientHeight - 40)) * zoom;
      scans.forEach((img, i) => {
        const surface = img === scan ? canvas : img;
        surface.style.height = `${height}px`;
        surface.style.width = `${height * ratios[i]}px`;
      });
    }
  }
  const observer = new ResizeObserver(fit);
  all(".pp-viewport").forEach(viewport => observer.observe(viewport));
  function setZoom(value) {
    zoom = clamp(value, 1, 5);
    $("#pp-fit").textContent = `${zoom * 100}%`;
    $("#pp-out").disabled = zoom === 1;
    $("#pp-in").disabled = zoom === 5;
    fit();
  }
  $("#pp-out").onclick = () => setZoom(zoom - .5);
  $("#pp-in").onclick = () => setZoom(zoom + .5);
  $("#pp-fit").onclick = () => setZoom(1);
  function view(mode) {
    $("#pp-before").hidden = mode === "result";
    $("#pp-after").hidden = mode === "source";
    all("[data-view]").forEach(button => button.setAttribute("aria-pressed", button.dataset.view === mode));
    fit();
  }
  all("[data-view]").forEach(button => button.onclick = () => view(button.dataset.view));
  // Reuse the proof desk's decoded page instead of requesting a second PDF render.
  function loadImage() {
    if (!dialog.open) return;
    paper.hidden = !scan.complete || !scan.naturalWidth;
    $("#pp-image-state").hidden = !paper.hidden;
    $("#pp-reload").hidden = !scan.complete;
    $("#pp-image-state span").textContent = scan.complete ? "原图载入失败" : "正在载入原图…";
    if (paper.hidden) return;
    canvas.width = scan.naturalWidth;
    canvas.height = scan.naturalHeight;
    canvas.getContext("2d").drawImage(scan, 0, 0);
    fit();
  }
  scan.addEventListener("load", loadImage);
  scan.addEventListener("error", loadImage);
  $("#pp-reload").onclick = () => {
    document.querySelector("#reload-image").click();
    loadImage();
  };

  function error(message = "") {
    $("#pp-error").textContent = message;
    $("#pp-error").hidden = !message;
  }
  function schedule(delay = 350) {
    clearTimeout(timer);
    pending = null;
    apply.disabled = true;
    $("#pp-preview").disabled = false;
    $("#pp-wait").hidden = false;
    $("#pp-wait span:last-child").textContent = "正在生成预览…";
    $("#pp-wait .spinner").hidden = false;
    $("#pp-size").textContent = "";
    $("#pp-status").textContent = `正在生成第 ${page} 页预览…`;
    images.hidden = true;
    timer = setTimeout(preview, delay);
  }
  async function preview() {
    const controller = new AbortController();
    pending = controller;
    $("#pp-preview").disabled = true;
    try {
      // A disconnected HTTP client doesn't stop the PDF worker. Queue only the latest edit.
      if (running) await running.catch(() => {});
      if (pending !== controller) return;
      running = api.api(`/pages/${page}/preprocess`, "POST", {options}, controller.signal);
      const result = await running;
      if (pending !== controller) return;
      if (!result.images?.length) throw new Error("没有收到预览图。");
      const scans = result.images.map((url, index) => {
        const img = new Image();
        img.alt = `处理结果 ${index + 1}`;
        img.src = url;
        return img;
      });
      await Promise.all(scans.map(img => img.decode().catch(() => { throw new Error("预览图无法显示。"); })));
      if (pending !== controller) return;
      images.replaceChildren(...scans);
      images.hidden = false;
      $("#pp-wait").hidden = true;
      const sequence = options.split === "none" ? "" : options.split === "rtl" ? "先右后左 · 首张 " : "先左后右 · 首张 ";
      $("#pp-size").textContent = `${sequence}${result.width} × ${result.height} px`;
      $("#pp-status").textContent = [`第 ${page} 页预览已更新`, ...result.notes].join(" · ");
      apply.disabled = false;
      fit();
    } catch (err) {
      if (pending !== controller) return;
      $("#pp-wait .spinner").hidden = true;
      $("#pp-wait span:last-child").textContent = "预览失败";
      $("#pp-status").textContent = "请调整设置或重试。";
      error(err.message);
    } finally {
      if (pending === controller) {
        pending = null;
        running = null;
        $("#pp-preview").disabled = false;
      }
    }
  }
  $("#pp-preview").onclick = () => {
    if ($("#pp-after").hidden) view("result");
    error();
    schedule(0);
  };

  function sync() {
    all("[data-option]").forEach(input => {
      const value = options[input.dataset.option];
      if (input.type === "checkbox") input.checked = value;
      else input.value = value;
    });
    all("[data-number]").forEach(input => input.value = options[input.dataset.number]);
    $("#pp-preset").value = Object.keys(presets).find(name =>
      qualityKeys.every(key => options[key] === (presets[name][key] ?? defaults[key]))) || "";
    $("#pp-crop").setAttribute("aria-pressed", !options.perspective);
    $("#pp-perspective").setAttribute("aria-pressed", !!options.perspective);
    $("#pp-clear").disabled = same(points(options), points(defaults));
    $("#pp-split").hidden = options.split === "none";
    $("#pp-undo").disabled = !undo.length;
    $("#pp-redo").disabled = !redo.length;
    $("#pp-reset").disabled = same(options, defaults);
    outline();
    error();
  }
  function change(next) {
    if (same(next, options)) return;
    undo.push(options);
    if (undo.length > 100) undo.shift();
    redo.length = 0;
    options = next;
    sync();
    schedule();
  }
  function restore(from, to) {
    if (!from.length || drag || saving || !$("#pp-success").hidden) return;
    const focused = document.activeElement;
    to.push(options);
    options = from.pop();
    sync();
    // A disabled history button loses focus and would send the next shortcut to the page.
    if (focused.disabled && focused.closest("#pp-history")) {
      $(from === undo ? "#pp-redo" : "#pp-undo").focus({preventScroll: true});
    }
    schedule();
  }
  $("#pp-undo").onclick = () => restore(undo, redo);
  $("#pp-redo").onclick = () => restore(redo, undo);
  $("#pp-reset").onclick = () => change(defaults);
  const qualityKeys = [...all("[type=checkbox]")].map(input => input.dataset.option).concat("brightness", "contrast");
  $("#pp-preset").onchange = event => {
    const next = {...options};
    for (const key of qualityKeys) next[key] = defaults[key];
    change(Object.assign(next, presets[event.target.value]));
  };
  all("[data-option]").forEach(input => {
    const key = input.dataset.option;
    if (input.type === "range") input.oninput = () => {
      $(`[data-number="${key}"]`).value = input.value;
    };
    input.onchange = () => {
      const value = input.type === "checkbox" ? input.checked : key === "split" ? input.value : Number(input.value);
      change({...options, [key]: value});
    };
  });
  all("[data-number]").forEach(input => {
    input.onkeydown = event => { if (event.key === "Enter") input.blur(); };
    input.onchange = () => {
      const key = input.dataset.number;
      if (!input.validity.valid) {
        input.value = options[key];
        error(`请输入 ${input.min} 到 ${input.max} 之间的数值，步长为 ${input.step}。`);
        return;
      }
      change({...options, [key]: input.valueAsNumber});
    };
  });

  function selection(perspective, corners) {
    if ($("#pp-before").hidden) view("source");
    const next = {...options, crop: defaults.crop};
    if (perspective) next.perspective = corners;
    else {
      delete next.perspective;
      const xs = corners.map(p => p[0]), ys = corners.map(p => p[1]);
      next.crop = [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
    }
    change(next);
  }
  $("#pp-crop").onclick = () => selection(false, points(options));
  $("#pp-perspective").onclick = () => selection(true, points(options));
  $("#pp-clear").onclick = () => selection(!!options.perspective, points(defaults));

  function moveCorner(base, index, dx, dy) {
    const corners = points(base);
    const [x, y] = corners[index];
    if (base.perspective) {
      const next = [...corners];
      next[index] = [clamp(x + dx, 0, 1000), clamp(y + dy, 0, 1000)];
      // Preserve clockwise winding. An inverted or crossed quadrilateral cannot be rectified.
      for (let i = 0; i < 4; i++) {
        const [ax, ay] = next[i], [bx, by] = next[(i + 1) % 4], [cx, cy] = next[(i + 2) % 4];
        if (Math.hypot(bx - ax, by - ay) < 20 || (bx - ax) * (cy - by) <= (by - ay) * (cx - bx)) return drag?.next || base;
      }
      return {...base, perspective: next};
    }
    const [l, t, r, b] = base.crop;
    const left = index === 0 || index === 3, top = index < 2;
    return {...base, crop: [left ? clamp(x + dx, 0, r - 10) : l, top ? clamp(y + dy, 0, b - 10) : t,
      left ? r : clamp(x + dx, l + 10, 1000), top ? b : clamp(y + dy, t + 10, 1000)]};
  }
  paper.onpointerdown = event => {
    if (drag || event.button || !event.target.matches(".pp-handle")) return;
    drag = {next: options, index: Number(event.target.dataset.point), x: event.clientX, y: event.clientY,
      rect: paper.getBoundingClientRect(), id: event.pointerId};
    event.target.setPointerCapture(event.pointerId);
  };
  paper.onpointermove = event => {
    if (event.pointerId !== drag?.id) return;
    drag.next = moveCorner(options, drag.index, Math.round((event.clientX - drag.x) * 1000 / drag.rect.width),
      Math.round((event.clientY - drag.y) * 1000 / drag.rect.height));
    outline(drag.next);
  };
  function endDrag(cancel) {
    const next = drag.next;
    drag = null;
    if (cancel) outline();
    else change(next);
  }
  paper.onpointerup = event => { if (event.pointerId === drag?.id) endDrag(false); };
  paper.onlostpointercapture = paper.onpointercancel = event => { if (event.pointerId === drag?.id) endDrag(true); };
  dialog.onkeydown = event => {
    if (event.isComposing || saving) return;
    if (drag && event.key === "Escape") { event.preventDefault(); endDrag(true); return; }
    if (drag || event.target.matches("input[type=text], input[type=number]")) return;
    const key = event.key.toLowerCase();
    if ((event.ctrlKey || event.metaKey) && ["z", "y"].includes(key)) {
      event.preventDefault();
      if (key === "y" || event.shiftKey) restore(redo, undo);
      else restore(undo, redo);
    }
    if (!event.target.matches(".pp-handle") || !event.key.startsWith("Arrow")) return;
    event.preventDefault();
    const step = event.shiftKey ? 10 : 1;
    change(moveCorner(options, Number(event.target.dataset.point),
      key === "arrowleft" ? -step : key === "arrowright" ? step : 0,
      key === "arrowup" ? -step : key === "arrowdown" ? step : 0));
  };

  scope.onchange = () => {
    pages.hidden = scope.value !== "range";
    if (!pages.hidden) pages.focus();
    error();
  };
  apply.onclick = async () => {
    if (saving || drag || apply.disabled) return;
    const range = pages.value.trim().replaceAll("，", ",").replaceAll("–", "-").replace(/\s*([,-])\s*/g, "$1");
    if (scope.value === "range" && !range.split(",").every(part => {
      if (!/^\d{1,4}(-\d{1,4})?$/.test(part)) return false;
      const [first, last = first] = part.split("-").map(Number);
      return first >= 1 && first <= last && last <= total;
    })) {
      error(`请输入 1 到 ${total} 之间的页码或页码段，用逗号分隔。`);
      pages.focus();
      return;
    }
    error();
    saving = true;
    $(".pp-body").inert = $("#pp-history").inert = $("#pp-submit").inert = true;
    apply.textContent = "正在创建…";
    try {
      const result = await api.api("/preprocess", "POST", {page, revision, options,
        scope: scope.value, pages: scope.value === "range" ? range : String(page)});
      $("#pp-submit").hidden = true;
      $("#pp-success").hidden = false;
      $("#pp-success strong").textContent = `已新建「${result.name || result.id}」`;
      $("#pp-success a").focus();
    } catch (err) {
      error(err.message);
    } finally {
      saving = false;
      $(".pp-body").inert = !$("#pp-success").hidden;
      $("#pp-history").inert = $("#pp-submit").inert = false;
      apply.textContent = "新建识别任务";
      if (!$("#pp-success").hidden) $("#pp-history").querySelectorAll("button:not(#pp-close)").forEach(b => b.disabled = true);
      else apply.focus();
    }
  };
  $("#pp-close").onclick = () => dialog.close();
  dialog.oncancel = event => { if (saving) event.preventDefault(); };
  dialog.onclose = () => {
    if (dialog.open) return;
    clearTimeout(timer);
    pending?.abort();
    pending = running = null;
    images.replaceChildren();
    canvas.width = canvas.height = 0;
    drag = null;
  };
  open.onclick = async () => {
    if (!await api.prepare()) return;
    page = api.page();
    ({total, revision} = api.info());
    drag = null;
    $("#pp-page").textContent = `${page} / ${total}`;
    scope.value = "current";
    scope.querySelector("[value=even]").disabled = total < 2;
    pages.value = "";
    pages.hidden = $("#pp-success").hidden = true;
    $("#pp-submit").hidden = $(".pp-body").inert = false;
    options = defaults;
    undo.length = redo.length = 0;
    sync();
    setZoom(1);
    view(matchMedia("(max-width: 820px)").matches ? "source" : "both");
    dialog.showModal();
    loadImage();
    $(".pp-settings").scrollTop = 0;
    schedule(0);
  };
})();
