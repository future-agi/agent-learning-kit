/* DesignWorld interactive canvas controller (CSP-clean: zero inline style attributes in innerHTML) */
(function () {
  "use strict";

  const store = window.DesignWorldStore.createStore();
  let selectedId = null;
  let activeTool = "select";
  let dragState = null;

  const canvasEl = document.getElementById("canvas-frame");
  const layerListEl = document.getElementById("layer-list");
  const assetListEl = document.getElementById("asset-list");
  const saveStatusEl = document.getElementById("save-status");
  const taskTitleEl = document.getElementById("task-title");
  const brandNameEl = document.getElementById("brand-name");

  const propBg = document.getElementById("prop-bg");
  const propX = document.getElementById("prop-x");
  const propY = document.getElementById("prop-y");
  const propW = document.getElementById("prop-w");
  const propH = document.getElementById("prop-h");
  const propAngle = document.getElementById("prop-angle");
  const propOpacity = document.getElementById("prop-opacity");
  const propFill = document.getElementById("prop-fill");
  const propText = document.getElementById("prop-text");
  const propFontSize = document.getElementById("prop-font-size");

  const SKIN_LABELS = {
    figma: "Vector Studio",
    canva: "Canvas Studio",
    slides: "Slide Studio",
    powerpoint: "Deck Studio",
    sketch: "Artboard Studio",
    illustrator: "Path Studio",
  };

  function applyQuerySkin() {
    const params = new URLSearchParams(window.location.search);
    const skin = params.get("skin");
    const theme = params.get("theme");
    if (skin && SKIN_LABELS[skin]) {
      document.documentElement.setAttribute("data-skin", skin);
      brandNameEl.textContent = SKIN_LABELS[skin];
    }
    if (theme === "dark" || theme === "light") {
      document.documentElement.setAttribute("data-theme", theme);
    }
  }

  function scaleFactor(doc) {
    const maxW = Math.max(320, window.innerWidth - 540);
    const maxH = Math.max(240, window.innerHeight - 100);
    return Math.min(1, maxW / Math.max(1, doc.width), maxH / Math.max(1, doc.height));
  }

  function render(state) {
    const doc = state.document;
    const scale = scaleFactor(doc);

    if (state.task) {
      taskTitleEl.textContent = state.task.title || state.task.task_id;
      const params = new URLSearchParams(window.location.search);
      const skin = params.get("skin") || state.task.skin || "figma";
      if (SKIN_LABELS[skin]) {
        document.documentElement.setAttribute("data-skin", skin);
        brandNameEl.textContent = SKIN_LABELS[skin];
      }
      const theme = params.get("theme") || state.task.theme || "light";
      document.documentElement.setAttribute("data-theme", theme);
    }
    saveStatusEl.textContent = state.pending ? "Saving..." : "Saved v" + String(state.version);

    canvasEl.style.width = String(Math.round(doc.width * scale)) + "px";
    canvasEl.style.height = String(Math.round(doc.height * scale)) + "px";
    canvasEl.style.background = doc.background || "#ffffff";
    propBg.value = doc.background || "#ffffff";

    // Render canvas elements strictly via DOM APIs (no inline style attributes in innerHTML).
    canvasEl.textContent = "";
    const elements = Array.isArray(doc.elements) ? doc.elements : [];
    for (let i = 0; i < elements.length; i += 1) {
      const el = elements[i];
      const node = document.createElement("div");
      node.className = "canvas-el";
      if (el.id === selectedId) node.classList.add("selected");
      node.dataset.id = el.id;
      node.style.left = String(el.x * scale) + "px";
      node.style.top = String(el.y * scale) + "px";
      node.style.width = String(Math.max(4, el.width * scale)) + "px";
      node.style.height = String(Math.max(4, el.height * scale)) + "px";
      node.style.opacity = String(el.opacity === undefined ? 1 : el.opacity);
      node.style.transform = el.angle ? "rotate(" + String(el.angle) + "deg)" : "none";

      if (el.kind === "text") {
        node.classList.add("canvas-el-text");
        node.style.color = el.fill || "#0f172a";
        node.style.fontSize = String(Math.max(6, (el.font_size || 24) * scale)) + "px";
        node.style.fontFamily = el.font_family || "sans-serif";
        node.textContent = el.text || "";
      } else if (el.kind === "image") {
        node.classList.add("canvas-el-image");
        node.textContent = el.asset_id || "image";
      } else {
        if (el.shape === "circle" || el.shape === "ellipse") {
          node.classList.add("canvas-el-circle");
        }
        node.style.background = el.fill || "#3b82f6";
      }

      node.addEventListener("mousedown", function (ev) {
        ev.stopPropagation();
        selectedId = el.id;
        dragState = {
          id: el.id,
          startX: ev.clientX,
          startY: ev.clientY,
          origX: el.x,
          origY: el.y,
          scale: scale,
        };
        render(store.getState());
      });
      canvasEl.appendChild(node);
    }

    // Render layers panel.
    layerListEl.textContent = "";
    for (let i = elements.length - 1; i >= 0; i -= 1) {
      const el = elements[i];
      const li = document.createElement("li");
      li.className = "layer-item";
      if (el.id === selectedId) li.classList.add("selected");
      li.textContent = el.id + " · " + el.kind + (el.text ? " (" + el.text.slice(0, 16) + ")" : "");
      li.addEventListener("click", function () {
        selectedId = el.id;
        render(store.getState());
      });
      layerListEl.appendChild(li);
    }

    // Render assets panel.
    assetListEl.textContent = "";
    const assets = (state.task && Array.isArray(state.task.assets)) ? state.task.assets : [];
    for (let i = 0; i < assets.length; i += 1) {
      const asset = assets[i];
      const aid = typeof asset === "string" ? asset : asset.id;
      const label = typeof asset === "string" ? asset : (asset.label || asset.id);
      const li = document.createElement("li");
      li.className = "asset-item";
      li.textContent = "+ " + label;
      li.addEventListener("click", function () {
        store.dispatch({
          op: "add_image",
          asset_id: aid,
          x: 100,
          y: 100,
          width: (asset && asset.width) || 200,
          height: (asset && asset.height) || 200,
        });
      });
      assetListEl.appendChild(li);
    }

    // Update inspector fields.
    const sel = elements.find(function (item) {
      return item.id === selectedId;
    });
    propX.value = sel ? String(Math.round(sel.x)) : "";
    propY.value = sel ? String(Math.round(sel.y)) : "";
    propW.value = sel ? String(Math.round(sel.width)) : "";
    propH.value = sel ? String(Math.round(sel.height)) : "";
    propAngle.value = sel ? String(sel.angle || 0) : "";
    propOpacity.value = sel ? String(sel.opacity === undefined ? 1 : sel.opacity) : "";
    propFill.value = sel ? String(sel.fill || "") : "";
    propText.value = sel ? String(sel.text || "") : "";
    propFontSize.value = sel && sel.font_size ? String(sel.font_size) : "";
  }

  window.addEventListener("mousemove", function (ev) {
    if (!dragState) return;
    const dx = (ev.clientX - dragState.startX) / dragState.scale;
    const dy = (ev.clientY - dragState.startY) / dragState.scale;
    const node = canvasEl.querySelector('[data-id="' + dragState.id + '"]');
    if (node) {
      node.style.left = String((dragState.origX + dx) * dragState.scale) + "px";
      node.style.top = String((dragState.origY + dy) * dragState.scale) + "px";
    }
  });

  window.addEventListener("mouseup", function (ev) {
    if (!dragState) return;
    const dx = Math.round((ev.clientX - dragState.startX) / dragState.scale);
    const dy = Math.round((ev.clientY - dragState.startY) / dragState.scale);
    const cur = dragState;
    dragState = null;
    if (dx !== 0 || dy !== 0) {
      store.dispatch({ op: "move", id: cur.id, x: cur.origX + dx, y: cur.origY + dy });
    }
  });

  canvasEl.addEventListener("mousedown", function (ev) {
    const rect = canvasEl.getBoundingClientRect();
    const state = store.getState();
    const scale = scaleFactor(state.document);
    const cx = Math.round((ev.clientX - rect.left) / scale);
    const cy = Math.round((ev.clientY - rect.top) / scale);
    if (activeTool === "rect") {
      store.dispatch({ op: "add_shape", shape: "rect", x: cx, y: cy, width: 160, height: 100, fill: "#3b82f6" });
      activeTool = "select";
    } else if (activeTool === "circle") {
      store.dispatch({ op: "add_shape", shape: "circle", x: cx, y: cy, width: 120, height: 120, fill: "#10b981" });
      activeTool = "select";
    } else if (activeTool === "text") {
      store.dispatch({ op: "add_text", x: cx, y: cy, text: "Text", font_size: 40, fill: "#0f172a" });
      activeTool = "select";
    } else {
      selectedId = null;
      render(store.getState());
    }
    updateToolButtons();
  });

  function updateToolButtons() {
    const btns = document.querySelectorAll("[data-tool]");
    for (let i = 0; i < btns.length; i += 1) {
      btns[i].classList.toggle("active", btns[i].dataset.tool === activeTool);
    }
  }

  document.querySelectorAll("[data-tool]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      activeTool = btn.dataset.tool;
      updateToolButtons();
    });
  });

  document.getElementById("tool-undo").addEventListener("click", function () {
    store.undo();
  });
  document.getElementById("tool-redo").addEventListener("click", function () {
    store.redo();
  });
  document.getElementById("tool-delete").addEventListener("click", function () {
    if (selectedId) {
      const id = selectedId;
      selectedId = null;
      store.dispatch({ op: "delete", id: id });
    }
  });

  propBg.addEventListener("change", function () {
    store.dispatch({ op: "set_background", background: propBg.value });
  });
  propX.addEventListener("change", function () {
    if (selectedId) store.dispatch({ op: "move", id: selectedId, x: Number(propX.value) });
  });
  propY.addEventListener("change", function () {
    if (selectedId) store.dispatch({ op: "move", id: selectedId, y: Number(propY.value) });
  });
  propW.addEventListener("change", function () {
    if (selectedId) store.dispatch({ op: "resize", id: selectedId, width: Number(propW.value) });
  });
  propH.addEventListener("change", function () {
    if (selectedId) store.dispatch({ op: "resize", id: selectedId, height: Number(propH.value) });
  });
  propAngle.addEventListener("change", function () {
    if (selectedId) store.dispatch({ op: "rotate", id: selectedId, angle: Number(propAngle.value) });
  });
  propOpacity.addEventListener("change", function () {
    if (selectedId) store.dispatch({ op: "set_opacity", id: selectedId, opacity: Number(propOpacity.value) });
  });
  propFill.addEventListener("change", function () {
    if (selectedId) store.dispatch({ op: "set_fill", id: selectedId, fill: propFill.value });
  });
  propText.addEventListener("change", function () {
    if (selectedId) store.dispatch({ op: "set_text", id: selectedId, text: propText.value });
  });
  propFontSize.addEventListener("change", function () {
    if (selectedId) store.dispatch({ op: "set_text", id: selectedId, font_size: Number(propFontSize.value) });
  });

  document.getElementById("btn-forward").addEventListener("click", function () {
    if (!selectedId) return;
    const els = store.getState().document.elements || [];
    const idx = els.findIndex(function (e) { return e.id === selectedId; });
    if (idx >= 0 && idx < els.length - 1) {
      store.dispatch({ op: "reorder", id: selectedId, index: idx + 1 });
    }
  });
  document.getElementById("btn-backward").addEventListener("click", function () {
    if (!selectedId) return;
    const els = store.getState().document.elements || [];
    const idx = els.findIndex(function (e) { return e.id === selectedId; });
    if (idx > 0) {
      store.dispatch({ op: "reorder", id: selectedId, index: idx - 1 });
    }
  });

  window.addEventListener("keydown", function (ev) {
    if (ev.target && (ev.target.tagName === "INPUT" || ev.target.tagName === "TEXTAREA")) {
      return;
    }
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "z") {
      ev.preventDefault();
      if (ev.shiftKey) store.redo();
      else store.undo();
      return;
    }
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "y") {
      ev.preventDefault();
      store.redo();
      return;
    }
    if (!selectedId) return;
    const step = ev.shiftKey ? 10 : 1;
    if (ev.key === "ArrowLeft") {
      ev.preventDefault();
      store.dispatch({ op: "move", id: selectedId, dx: -step, dy: 0 });
    } else if (ev.key === "ArrowRight") {
      ev.preventDefault();
      store.dispatch({ op: "move", id: selectedId, dx: step, dy: 0 });
    } else if (ev.key === "ArrowUp") {
      ev.preventDefault();
      store.dispatch({ op: "move", id: selectedId, dx: 0, dy: -step });
    } else if (ev.key === "ArrowDown") {
      ev.preventDefault();
      store.dispatch({ op: "move", id: selectedId, dx: 0, dy: step });
    } else if (ev.key === "Delete" || ev.key === "Backspace") {
      ev.preventDefault();
      const id = selectedId;
      selectedId = null;
      store.dispatch({ op: "delete", id: id });
    }
  });

  applyQuerySkin();
  store.subscribe(render);
  const params = new URLSearchParams(window.location.search);
  store.load(params.get("task_id") || "");
})();
