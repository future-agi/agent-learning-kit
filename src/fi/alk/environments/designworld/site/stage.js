/* DesignWorld interactive stage: canvas, handles, rotate handle, size badge, frame label, and floating toolbar. */
(function (root) {
  "use strict";

  const HANDLES = ["nw", "n", "ne", "e", "se", "s", "sw", "w"];

  function createStage(app, hostEl) {
    const W = root.DesignWorldWidgets;
    let zoom = 1.0;
    let autoFit = true;
    let dragState = null;

    const wrap = W.h("div", { class: "stage-wrap" });
    const frameLabelEl = W.h("div", { class: "stage-frame-label", hidden: true }, "");
    const canvasEl = W.h("div", { id: "canvas-frame", class: "canvas-frame", tabindex: "0" });
    const overlayEl = W.h("div", { class: "stage-overlay" });
    const floatingBarEl = W.h("div", { class: "stage-floating-bar", hidden: true });

    const frameOuter = W.h("div", { class: "stage-frame-outer" }, frameLabelEl, canvasEl, overlayEl, floatingBarEl);
    wrap.appendChild(frameOuter);
    hostEl.textContent = "";
    hostEl.appendChild(wrap);

    function computeFitScale(doc) {
      const pad = (app.skin && Number(app.skin.fitPadding)) || 40;
      const rect = hostEl.getBoundingClientRect ? hostEl.getBoundingClientRect() : { width: 800, height: 600 };
      const availW = Math.max(240, (rect.width || 800) - pad * 2);
      const availH = Math.max(200, (rect.height || 600) - pad * 2);
      return Math.min(1, availW / Math.max(1, doc.width || 1080), availH / Math.max(1, doc.height || 1080));
    }

    function currentScale(doc) {
      return autoFit ? computeFitScale(doc) : zoom;
    }

    function setZoom(z) {
      autoFit = false;
      zoom = W.clamp(Number(z) || 1, 0.1, 4.0);
      app.emit("zoom", zoom);
      render(app.store.getState());
    }

    function fit() {
      autoFit = true;
      const sc = computeFitScale(app.store.getState().document);
      zoom = sc;
      app.emit("zoom", zoom);
      render(app.store.getState());
    }

    function toCanvas(clientX, clientY) {
      const rect = canvasEl.getBoundingClientRect();
      const sc = currentScale(app.store.getState().document);
      return [(clientX - rect.left) / sc, (clientY - rect.top) / sc];
    }

    function renderOverlay(sel, scale) {
      overlayEl.textContent = "";
      floatingBarEl.textContent = "";
      floatingBarEl.hidden = true;
      if (!sel) return;

      const box = W.h("div", {
        class: "sel-box",
        style: {
          left: String(sel.x * scale) + "px",
          top: String(sel.y * scale) + "px",
          width: String(Math.max(4, sel.width * scale)) + "px",
          height: String(Math.max(4, sel.height * scale)) + "px",
          transform: sel.angle ? "rotate(" + String(sel.angle) + "deg)" : "none",
        },
      });

      for (let i = 0; i < HANDLES.length; i += 1) {
        const dir = HANDLES[i];
        const handle = W.h("div", {
          class: "sel-handle sel-handle-" + dir,
          dataset: { handle: dir },
          onmousedown: function (ev) {
            ev.stopPropagation();
            dragState = {
              mode: "resize",
              handle: dir,
              id: sel.id,
              startX: ev.clientX,
              startY: ev.clientY,
              origX: sel.x,
              origY: sel.y,
              origW: sel.width,
              origH: sel.height,
              scale: scale,
            };
          },
        });
        box.appendChild(handle);
      }

      if (app.skin && app.skin.rotateHandle) {
        const rotHandle = W.h(
          "button",
          {
            class: "sel-rotate-handle",
            type: "button",
            title: "Rotate selection",
            "aria-label": "Rotate selection",
            onmousedown: function (ev) {
              ev.stopPropagation();
              const rect = box.getBoundingClientRect();
              dragState = {
                mode: "rotate",
                id: sel.id,
                cx: rect.left + rect.width / 2,
                cy: rect.top + rect.height / 2,
                origAngle: sel.angle || 0,
              };
            },
          },
          "↻"
        );
        box.appendChild(rotHandle);
      }

      if (app.skin && app.skin.alwaysShowSize) {
        const badge = W.h(
          "div",
          { class: "sel-size-badge" },
          String(Math.round(sel.width)) + " × " + String(Math.round(sel.height))
        );
        box.appendChild(badge);
      }

      overlayEl.appendChild(box);

      if (app.skin && app.skin.floatingToolbar) {
        floatingBarEl.hidden = false;
        floatingBarEl.style.left = String(Math.max(0, sel.x * scale)) + "px";
        floatingBarEl.style.top = String(Math.max(-38, sel.y * scale - 40)) + "px";
        const barContent =
          root.DesignWorldCanva && typeof root.DesignWorldCanva.floatingContextBar === "function"
            ? root.DesignWorldCanva.floatingContextBar(app, sel)
            : W.h(
                "div",
                { class: "cv-floatbar" },
                W.iconButton("⧉", "Duplicate", function () { app.commands.duplicate.run(); }),
                W.iconButton("↑", "Bring forward", function () { app.commands.bringForward.run(); }),
                W.iconButton("↓", "Send backward", function () { app.commands.sendBackward.run(); }),
                W.iconButton("✕", "Delete", function () { app.commands.deleteSelection.run(); })
              );
        floatingBarEl.appendChild(barContent);
      }
    }

    function render(state) {
      const doc = state.document;
      const scale = currentScale(doc);
      zoom = scale;

      const labelText = (app.skin && app.skin.frameLabel) || "";
      frameLabelEl.hidden = !labelText;
      frameLabelEl.textContent = labelText;

      canvasEl.style.width = String(Math.round((doc.width || 1080) * scale)) + "px";
      canvasEl.style.height = String(Math.round((doc.height || 1080) * scale)) + "px";
      canvasEl.style.background = doc.background || "#ffffff";
      overlayEl.style.width = canvasEl.style.width;
      overlayEl.style.height = canvasEl.style.height;

      canvasEl.textContent = "";
      const elements = Array.isArray(doc.elements) ? doc.elements : [];
      let selectedEl = null;

      for (let i = 0; i < elements.length; i += 1) {
        const el = elements[i];
        const isSel = el.id === app.selectedId;
        if (isSel) selectedEl = el;
        const node = document.createElement("div");
        node.className = "canvas-el" + (isSel ? " selected" : "");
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
          node.style.fontFamily = el.font_family || "Inter";
          node.textContent = el.text || "";
        } else if (el.kind === "image") {
          node.classList.add("canvas-el-image");
          node.textContent = el.asset_id || "image";
        } else {
          if (el.shape === "circle" || el.shape === "ellipse") {
            node.classList.add("canvas-el-circle");
          }
          node.style.background = el.fill || (app.skin && app.skin.fill) || "#3b82f6";
        }

        node.addEventListener("mousedown", function (ev) {
          ev.stopPropagation();
          app.setSelected(el.id);
          dragState = {
            mode: "move",
            id: el.id,
            startX: ev.clientX,
            startY: ev.clientY,
            origX: el.x,
            origY: el.y,
            scale: scale,
          };
        });
        canvasEl.appendChild(node);
      }

      renderOverlay(selectedEl, scale);
    }

    canvasEl.addEventListener("mousedown", function (ev) {
      const coords = toCanvas(ev.clientX, ev.clientY);
      const cx = Math.round(coords[0]);
      const cy = Math.round(coords[1]);
      const fill = (app.skin && app.skin.fill) || "#3b82f6";
      if (app.activeTool === "rect") {
        app.store.dispatch({ op: "add_shape", shape: "rect", x: cx, y: cy, width: 180, height: 110, fill: fill });
        app.setTool("select");
      } else if (app.activeTool === "circle") {
        app.store.dispatch({ op: "add_shape", shape: "circle", x: cx, y: cy, width: 140, height: 140, fill: fill });
        app.setTool("select");
      } else if (app.activeTool === "text") {
        app.store.dispatch({
          op: "add_text",
          x: cx,
          y: cy,
          text: "Text",
          font_family: "Inter",
          font_size: 40,
          fill: "#0f172a",
        });
        app.setTool("select");
      } else {
        app.setSelected(null);
      }
    });

    window.addEventListener("mousemove", function (ev) {
      if (!dragState) return;
      const node = canvasEl.querySelector('[data-id="' + dragState.id + '"]');
      if (!node) return;
      if (dragState.mode === "move") {
        const dx = (ev.clientX - dragState.startX) / dragState.scale;
        const dy = (ev.clientY - dragState.startY) / dragState.scale;
        node.style.left = String((dragState.origX + dx) * dragState.scale) + "px";
        node.style.top = String((dragState.origY + dy) * dragState.scale) + "px";
      } else if (dragState.mode === "resize") {
        const dx = (ev.clientX - dragState.startX) / dragState.scale;
        const dy = (ev.clientY - dragState.startY) / dragState.scale;
        const w = Math.max(10, dragState.origW + (dragState.handle.indexOf("e") >= 0 ? dx : dragState.handle.indexOf("w") >= 0 ? -dx : 0));
        const h = Math.max(10, dragState.origH + (dragState.handle.indexOf("s") >= 0 ? dy : dragState.handle.indexOf("n") >= 0 ? -dy : 0));
        node.style.width = String(w * dragState.scale) + "px";
        node.style.height = String(h * dragState.scale) + "px";
      } else if (dragState.mode === "rotate") {
        const rad = Math.atan2(ev.clientY - dragState.cy, ev.clientX - dragState.cx);
        const deg = Math.round((rad * 180) / Math.PI + 90);
        node.style.transform = "rotate(" + String(deg) + "deg)";
      }
    });

    window.addEventListener("mouseup", function (ev) {
      if (!dragState) return;
      const cur = dragState;
      dragState = null;
      if (cur.mode === "move") {
        const dx = Math.round((ev.clientX - cur.startX) / cur.scale);
        const dy = Math.round((ev.clientY - cur.startY) / cur.scale);
        if (dx !== 0 || dy !== 0) {
          app.store.dispatch({ op: "move", id: cur.id, x: cur.origX + dx, y: cur.origY + dy });
        }
      } else if (cur.mode === "resize") {
        const dx = Math.round((ev.clientX - cur.startX) / cur.scale);
        const dy = Math.round((ev.clientY - cur.startY) / cur.scale);
        const w = Math.max(1, cur.origW + (cur.handle.indexOf("e") >= 0 ? dx : cur.handle.indexOf("w") >= 0 ? -dx : 0));
        const h = Math.max(1, cur.origH + (cur.handle.indexOf("s") >= 0 ? dy : cur.handle.indexOf("n") >= 0 ? -dy : 0));
        app.store.dispatch({ op: "resize", id: cur.id, width: w, height: h });
      } else if (cur.mode === "rotate") {
        const rad = Math.atan2(ev.clientY - cur.cy, ev.clientX - cur.cx);
        const deg = Math.round((rad * 180) / Math.PI + 90);
        app.store.dispatch({ op: "rotate", id: cur.id, angle: deg });
      }
    });

    return {
      el: wrap,
      canvasEl: canvasEl,
      render: render,
      fit: fit,
      setZoom: setZoom,
      getZoom: function () {
        return zoom;
      },
      toCanvas: toCanvas,
    };
  }

  const exported = {
    HANDLES: HANDLES,
    createStage: createStage,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  } else {
    root.DesignWorldStage = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
