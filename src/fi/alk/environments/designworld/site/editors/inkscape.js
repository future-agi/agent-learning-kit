/* Vector layout editor module: docked closable dialog tabs, apply-on-button model (Text and Font, Transform, Export), RGB/HSL/HSV/CMYK sliders + RGBA entry, spin buttons (-/+), GPL palette bar. */
(function (root) {
  "use strict";

  function getWidgets() {
    if (root.DesignWorldWidgets) return root.DesignWorldWidgets;
    if (typeof require === "function") return require("../widgets.js");
    return null;
  }

  const COLOR_MODES = ["RGB", "HSL", "HSV", "CMYK"];
  let activeColorMode = "HSL";

  function rgbToChannels(mode, hex) {
    const W = getWidgets();
    const rgb = W.hexToRgb(hex || "#000000");
    if (mode === "RGB") return [["R", rgb[0], 255], ["G", rgb[1], 255], ["B", rgb[2], 255]];
    if (mode === "HSV") {
      const hsv = W.rgbToHsv(rgb[0], rgb[1], rgb[2]);
      return [["H", hsv[0], 360], ["S", hsv[1] * 100, 100], ["V", hsv[2] * 100, 100]];
    }
    if (mode === "HSL") {
      const hsl = W.rgbToHsl(rgb[0], rgb[1], rgb[2]);
      return [["H", hsl[0], 360], ["S", hsl[1] * 100, 100], ["L", hsl[2] * 100, 100]];
    }
    const k = 1 - Math.max(rgb[0], rgb[1], rgb[2]) / 255;
    if (k >= 1) return [["C", 0, 100], ["M", 0, 100], ["Y", 0, 100], ["K", 100, 100]];
    const c = ((1 - rgb[0] / 255 - k) / (1 - k)) * 100;
    const m = ((1 - rgb[1] / 255 - k) / (1 - k)) * 100;
    const y = ((1 - rgb[2] / 255 - k) / (1 - k)) * 100;
    return [["C", c, 100], ["M", m, 100], ["Y", y, 100], ["K", k * 100, 100]];
  }

  function channelsToHex(mode, vals) {
    const W = getWidgets();
    if (mode === "RGB") return W.rgbToHex(vals[0], vals[1], vals[2]);
    if (mode === "HSV") {
      const rgb = W.hsvToRgb(vals[0] % 360, vals[1] / 100, vals[2] / 100);
      return W.rgbToHex(rgb[0], rgb[1], rgb[2]);
    }
    if (mode === "HSL") {
      const rgb = W.hslToRgb(vals[0] % 360, vals[1] / 100, vals[2] / 100);
      return W.rgbToHex(rgb[0], rgb[1], rgb[2]);
    }
    const c = W.clamp(vals[0], 0, 100) / 100;
    const m = W.clamp(vals[1], 0, 100) / 100;
    const y = W.clamp(vals[2], 0, 100) / 100;
    const k = W.clamp(vals[3], 0, 100) / 100;
    return W.rgbToHex(255 * (1 - c) * (1 - k), 255 * (1 - m) * (1 - k), 255 * (1 - y) * (1 - k));
  }

  /** Spin button: numeric input paired with explicit minus (-) and plus (+) buttons. */
  function spin(opts) {
    const W = getWidgets();
    const o = opts || {};
    const f = W.numberField({ digits: 2, ...o });
    const step = o.step || 1;
    function bump(dir) {
      const v = o.get && o.get();
      if (v === null || v === undefined) return;
      const lo = o.min !== undefined ? o.min : -1e6;
      const hi = o.max !== undefined ? o.max : 1e6;
      if (typeof o.set === "function") o.set(W.clamp(v + dir * step, lo, hi));
    }
    f.classList.add("ik-spin");
    const minus = W.iconButton("−", "Decrease " + (o.title || o.label || ""), function () { bump(-1); }, { cls: "ik-spin-btn" });
    const plus = W.iconButton("+", "Increase " + (o.title || o.label || ""), function () { bump(1); }, { cls: "ik-spin-btn" });
    f.appendChild(minus);
    f.appendChild(plus);
    const baseSet = f.set;
    f.set = function () {
      baseSet();
      const off = (o.get && o.get()) === undefined;
      minus.disabled = off;
      plus.disabled = off;
    };
    return f;
  }

  /** Flat color editor with RGB / HSL / HSV / CMYK channel sliders + spin controls + 8-digit RGBA entry. */
  function flatColor(opts) {
    const W = getWidgets();
    const o = opts || {};
    const rootEl = W.h("div", { class: "ik-flat" });
    const modeBtn = W.h("button", { class: "ik-mode-dd mini-btn", type: "button", "aria-label": "Color mode" }, activeColorMode + " ▾");
    const rowsEl = W.h("div", { class: "ik-chans" });
    const rgbaInp = W.h("input", {
      class: "num-input ik-rgba",
      spellcheck: "false",
      "aria-label": "RGBA",
      dataset: { field: "rgba" },
    });
    let curHex = (o.get && o.get()) || "#000000";

    function apply(hex) {
      curHex = hex;
      if (typeof o.set === "function") o.set(hex);
      paint();
    }

    function paint() {
      curHex = (o.get && o.get()) || curHex;
      modeBtn.textContent = activeColorMode + " ▾";
      const chans = rgbToChannels(activeColorMode, curHex);
      rowsEl.textContent = "";
      for (let i = 0; i < chans.length; i += 1) {
        (function (ch, idx) {
          const name = ch[0];
          const val = ch[1];
          const max = ch[2];
          const range = W.h("input", {
            type: "range",
            class: "ik-chan-range",
            min: "0",
            max: String(max),
            step: "1",
            value: String(Math.round(val)),
            "aria-label": name,
          });
          const num = W.h("input", {
            class: "num-input ik-chan-num",
            value: String(Math.round(val)),
            "aria-label": name + " value",
            dataset: { chan: name },
          });
          function commit(nextVal) {
            const vals = rgbToChannels(activeColorMode, curHex).map(function (c) { return c[1]; });
            vals[idx] = W.clamp(nextVal, 0, max);
            apply(channelsToHex(activeColorMode, vals));
          }
          range.addEventListener("input", function () { num.value = range.value; });
          range.addEventListener("change", function () { commit(Number(range.value)); });
          num.addEventListener("change", function () { commit(parseFloat(num.value) || 0); });
          rowsEl.appendChild(
            W.h(
              "label",
              { class: "ik-chan" },
              W.h("span", { class: "ik-chan-name" }, name + ":"),
              range,
              num,
              W.iconButton("−", "Decrease " + name, function () { commit(Math.round(val) - 1); }, { cls: "ik-spin-btn" }),
              W.iconButton("+", "Increase " + name, function () { commit(Math.round(val) + 1); }, { cls: "ik-spin-btn" })
            )
          );
        })(chans[i], i);
      }
      if (document.activeElement !== rgbaInp) {
        rgbaInp.value = curHex.slice(1, 7) + "ff";
      }
    }

    modeBtn.addEventListener("click", function () {
      W.menu(
        modeBtn,
        COLOR_MODES.map(function (md) {
          return {
            label: md,
            checked: md === activeColorMode,
            run: function () { activeColorMode = md; paint(); },
          };
        }),
        { cls: "ik-mode-menu" }
      );
    });

    rgbaInp.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") { rgbaInp.blur(); return; }
      ev.stopPropagation();
      if (ev.key === "Enter" || ev.key === "Tab") {
        const t = rgbaInp.value.trim().replace(/^#/, "");
        if (/^[0-9a-f]{6}([0-9a-f]{2})?$/i.test(t)) apply("#" + t.slice(0, 6).toLowerCase());
        else rgbaInp.value = curHex.slice(1, 7) + "ff";
      }
    });

    rootEl.appendChild(W.h("div", { class: "ik-flat-head" }, W.h("span", {}, "Flat color"), modeBtn));
    rootEl.appendChild(rowsEl);
    rootEl.appendChild(W.h("label", { class: "ik-rgbarow" }, W.h("span", {}, "RGBA:"), rgbaInp));
    paint();
    rootEl.refresh = paint;
    return rootEl;
  }

  /** Docked dialogs container with closable tabs. */
  function dock(defs, opts) {
    const W = getWidgets();
    const o = opts || {};
    const open = [];
    let active = null;
    const bar = W.h("div", { class: "ik-docktabs", role: "tablist" });
    const host = W.h("div", { class: "ik-dock-body" });
    const el = W.h("aside", { class: "ik-dock" }, bar, host);

    function paint() {
      bar.textContent = "";
      for (let i = 0; i < open.length; i += 1) {
        (function (id) {
          const d = defs[id];
          const tabEl = W.h(
            "div",
            {
              class: "ik-docktab" + (id === active ? " on" : ""),
              role: "tab",
              dataset: { tab: id },
              onclick: function (ev) {
                if (ev.target && ev.target.classList && ev.target.classList.contains("ik-docktab-x")) return;
                show(id);
              },
            },
            W.h("span", { class: "ik-docktab-label" }, d.title),
            W.iconButton("×", "Close " + d.title, function () { close(id); }, { cls: "ik-docktab-x" })
          );
          bar.appendChild(tabEl);
        })(open[i]);
      }
      el.classList.toggle("empty", !open.length);
    }

    function show(id) {
      if (!defs[id]) return;
      if (open.indexOf(id) < 0) open.push(id);
      active = id;
      host.textContent = "";
      host.appendChild(defs[id].panel.el);
      if (typeof defs[id].panel.refresh === "function") defs[id].panel.refresh();
      paint();
      if (typeof o.onChange === "function") o.onChange();
    }

    function close(id) {
      const idx = open.indexOf(id);
      if (idx < 0) return;
      open.splice(idx, 1);
      if (active === id) {
        active = open[Math.min(idx, open.length - 1)] || null;
        host.textContent = "";
        if (active) {
          host.appendChild(defs[active].panel.el);
          if (typeof defs[active].panel.refresh === "function") defs[active].panel.refresh();
        }
      }
      paint();
      if (typeof o.onChange === "function") o.onChange();
    }

    return {
      el: el,
      show: show,
      close: close,
      current: function () { return active; },
      isOpen: function (id) { return open.indexOf(id) >= 0; },
      openTabs: function () { return open.slice(); },
      refresh: function () {
        if (active && defs[active] && typeof defs[active].panel.refresh === "function") {
          defs[active].panel.refresh();
        }
      },
    };
  }

  /** Fill and Stroke docked dialog: Fill / Stroke paint / Stroke style + Flat color + Opacity spin. */
  function fillAndStroke(app, m) {
    const W = getWidgets();
    let tab = "fill";
    const bar = W.h("div", { class: "ik-subtabs" });
    const body = W.h("div", { class: "ik-fs-body" });
    const opacSpin = spin({
      label: "Opacity (%)",
      title: "Opacity (%)",
      name: "opacity",
      digits: 0,
      min: 0,
      max: 100,
      step: 5,
      get: function () {
        const v = m.common("opacity");
        return v === undefined ? undefined : Math.round(v * 100);
      },
      set: function (v) { m.set({ opacity: v / 100 }); },
    });
    const el = W.h("div", { class: "panel-body ik-fs" }, bar, body, W.h("div", { class: "ik-fs-foot" }, opacSpin));

    function paint() {
      bar.textContent = "";
      [
        ["fill", "Fill"],
        ["stroke", "Stroke paint"],
        ["style", "Stroke style"],
      ].forEach(function (pair) {
        bar.appendChild(
          W.h(
            "button",
            {
              class: "ik-subtab" + (tab === pair[0] ? " on" : ""),
              type: "button",
              onclick: function () { tab = pair[0]; paint(); },
            },
            pair[1]
          )
        );
      });
      body.textContent = "";
      const els = m.els();
      opacSpin.set();
      if (!els.length) {
        body.appendChild(W.h("div", { class: "ik-fs-empty" }, "No objects selected"));
        return;
      }
      if (tab === "fill") {
        body.appendChild(
          flatColor({
            get: function () { return m.common("fill") || "#c3c3c3"; },
            set: function (c) { m.set({ fill: c }); },
          })
        );
      } else {
        body.appendChild(W.h("div", { class: "ik-fs-empty" }, "Solid fill active on selection"));
      }
    }

    paint();
    return { el: el, refresh: paint };
  }

  /** Apply-on-button Text and Font dialog: edits stage in `pending` and commit ONLY when Apply is clicked. */
  function textAndFont(app, m) {
    const W = getWidgets();
    let tab = "font";
    const pending = {};
    const bar = W.h("div", { class: "ik-subtabs" });
    const body = W.h("div", { class: "ik-tf-body" });
    const applyBtn = W.h("button", { class: "btn btn-primary ik-apply", type: "button" }, "Apply");
    const el = W.h("div", { class: "panel-body ik-tf" }, bar, body, W.h("div", { class: "ik-tf-foot" }, applyBtn));

    function isText() {
      const els = m.els();
      return els.length === 1 && els[0].kind === "text";
    }
    function staged(k) {
      return Object.prototype.hasOwnProperty.call(pending, k) ? pending[k] : m.common(k, ["text"]);
    }

    function commitApply() {
      const keys = Object.keys(pending);
      if (!isText() || !keys.length) return false;
      const patch = {};
      for (let i = 0; i < keys.length; i += 1) {
        patch[keys[i]] = pending[keys[i]];
        delete pending[keys[i]];
      }
      m.set(patch, ["text"]);
      paint();
      return true;
    }
    applyBtn.addEventListener("click", commitApply);

    function paint() {
      bar.textContent = "";
      [
        ["font", "Font"],
        ["text", "Text"],
      ].forEach(function (pair) {
        bar.appendChild(
          W.h(
            "button",
            {
              class: "ik-subtab" + (tab === pair[0] ? " on" : ""),
              type: "button",
              onclick: function () { tab = pair[0]; paint(); },
            },
            pair[1]
          )
        );
      });
      body.textContent = "";
      applyBtn.disabled = !isText();
      if (!isText()) {
        body.appendChild(W.h("div", { class: "ik-fs-empty" }, "Select a text object"));
        return;
      }
      if (tab === "font") {
        const families = W.getFontFamiliesSync();
        const curFam = staged("font_family") || "Inter";
        const famList = W.h(
          "div",
          { class: "ik-tf-list", role: "listbox" },
          families.map(function (f) {
            return W.h(
              "button",
              {
                class: "font-row ik-tf-row" + (f === curFam ? " on" : ""),
                type: "button",
                dataset: { family: f },
                onclick: function () { pending.font_family = f; paint(); },
              },
              W.h("span", { style: { fontFamily: f } }, f)
            );
          })
        );
        const szSpin = spin({
          label: "Size",
          min: 6,
          max: 500,
          get: function () { return staged("font_size") || 32; },
          set: function (v) { pending.font_size = v; paint(); },
        });
        szSpin.set();
        body.appendChild(famList);
        body.appendChild(szSpin);
      } else {
        const area = W.h("textarea", {
          class: "ik-tf-text",
          spellcheck: "false",
          "aria-label": "Text",
        });
        area.value = staged("text") || "";
        area.addEventListener("input", function () { pending.text = area.value; });
        body.appendChild(area);
      }
    }

    paint();
    return {
      el: el,
      stage: function (patch) { Object.assign(pending, patch); },
      getPending: function () { return Object.assign({}, pending); },
      apply: commitApply,
      refresh: paint,
    };
  }

  /** Apply-on-button Transform dialog: Move / Scale / Rotate stage values and commit ONLY on Apply. */
  function transformDialog(app, m) {
    const W = getWidgets();
    let tab = "move";
    const state = { dx: 0, dy: 0, relative: true, w: null, h: null, prop: true, angle: 0, dir: "cw" };
    const bar = W.h("div", { class: "ik-subtabs" });
    const body = W.h("div", { class: "ik-tr-body" });
    const clearBtn = W.h("button", { class: "btn ik-clear", type: "button" }, "Clear");
    const applyBtn = W.h("button", { class: "btn btn-primary ik-apply", type: "button" }, "Apply");
    const el = W.h("div", { class: "panel-body ik-tr" }, bar, body, W.h("div", { class: "ik-tf-foot" }, clearBtn, applyBtn));

    function commitApply() {
      const els = m.els();
      if (!els.length) return false;
      const item = els[0];
      if (tab === "move") {
        m.set(state.relative ? { x: item.x + state.dx, y: item.y + state.dy } : { x: state.dx, y: state.dy });
      } else if (tab === "scale") {
        let w = state.w !== null ? state.w : item.width;
        let hVal = state.h !== null ? state.h : item.height;
        if (state.prop && state.w !== null && item.width > 0) {
          hVal = Math.max(1, Math.round(item.height * (w / item.width)));
        }
        m.set({ width: w, height: hVal });
      } else {
        const delta = state.dir === "cw" ? state.angle : -state.angle;
        m.set({ angle: (item.angle || 0) + delta });
      }
      paint();
      return true;
    }

    applyBtn.addEventListener("click", commitApply);
    clearBtn.addEventListener("click", function () {
      state.dx = 0;
      state.dy = 0;
      state.w = null;
      state.h = null;
      state.angle = 0;
      paint();
    });

    function paint() {
      bar.textContent = "";
      [
        ["move", "Move"],
        ["scale", "Scale"],
        ["rotate", "Rotate"],
      ].forEach(function (pair) {
        bar.appendChild(
          W.h(
            "button",
            {
              class: "ik-subtab" + (tab === pair[0] ? " on" : ""),
              type: "button",
              onclick: function () { tab = pair[0]; paint(); },
            },
            pair[1]
          )
        );
      });
      body.textContent = "";
      const els = m.els();
      applyBtn.disabled = !els.length;
      if (!els.length) {
        body.appendChild(W.h("div", { class: "ik-fs-empty" }, "No objects selected"));
        return;
      }
      const item = els[0];
      if (tab === "move") {
        const xSpin = spin({ label: "Horizontal", unit: "px", get: function () { return state.dx; }, set: function (v) { state.dx = v; } });
        const ySpin = spin({ label: "Vertical", unit: "px", get: function () { return state.dy; }, set: function (v) { state.dy = v; } });
        xSpin.set();
        ySpin.set();
        body.appendChild(xSpin);
        body.appendChild(ySpin);
        body.appendChild(
          W.h(
            "label",
            { class: "ik-tr-check" },
            W.h("input", { type: "checkbox", checked: state.relative, onchange: function (ev) { state.relative = ev.target.checked; } }),
            "Relative move"
          )
        );
      } else if (tab === "scale") {
        const wSpin = spin({ label: "Width", unit: "px", min: 1, get: function () { return state.w !== null ? state.w : item.width; }, set: function (v) { state.w = v; } });
        const hSpin = spin({ label: "Height", unit: "px", min: 1, get: function () { return state.h !== null ? state.h : item.height; }, set: function (v) { state.h = v; } });
        wSpin.set();
        hSpin.set();
        body.appendChild(wSpin);
        body.appendChild(hSpin);
      } else {
        const aSpin = spin({ label: "Angle", unit: "°", min: -360, max: 360, get: function () { return state.angle; }, set: function (v) { state.angle = v; } });
        aSpin.set();
        body.appendChild(aSpin);
        body.appendChild(
          W.segmented(
            [["ccw", "CCW", "Counterclockwise"], ["cw", "CW", "Clockwise"]],
            function () { return state.dir; },
            function (v) { state.dir = v; }
          )
        );
      }
    }

    paint();
    return {
      el: el,
      setTab: function (nextTab) { tab = nextTab; paint(); },
      stage: function (patch) { Object.assign(state, patch); },
      getState: function () { return Object.assign({}, state); },
      apply: commitApply,
      refresh: paint,
    };
  }

  function documentProperties(app) {
    const W = getWidgets();
    const sizeLabel = W.h("div", { class: "ik-dp-size" }, "");
    const bgChip = W.h("button", { class: "ik-bgchip mini-btn", type: "button", "aria-label": "Background color" }, "Background");
    bgChip.addEventListener("click", function () {
      const ed = flatColor({
        get: function () { return app.store.getState().document.background; },
        set: function (c) { app.store.dispatch({ op: "set_background", background: c }); },
      });
      W.popover(bgChip, W.h("div", { class: "ik-colorpop" }, W.h("div", { class: "ik-colorpop-title" }, "Background color"), ed), { cls: "ik-pop" });
    });
    const el = W.h("div", { class: "panel-body ik-dp" }, W.h("div", {}, "Page size:"), sizeLabel, bgChip);
    function refresh() {
      const doc = app.store.getState().document;
      sizeLabel.textContent = String(doc.width) + " × " + String(doc.height) + " px";
      bgChip.style.borderLeftColor = doc.background || "#ffffff";
    }
    refresh();
    return { el: el, refresh: refresh };
  }

  /** Apply-on-button Export dialog: commits export only when Export button is clicked. */
  function exportDialog(app) {
    const W = getWidgets();
    const sizeInfo = W.h("div", { class: "ik-ex-size" }, "");
    const btn = W.h(
      "button",
      { class: "btn btn-primary ik-ex-btn", type: "button", onclick: function () { app.commands.exportDesign.run(); } },
      "Export"
    );
    const el = W.h("div", { class: "panel-body ik-exportdlg" }, W.h("div", {}, "Single Image (PNG)"), sizeInfo, btn);
    function refresh() {
      const doc = app.store.getState().document;
      sizeInfo.textContent = String(doc.width) + " × " + String(doc.height) + " px at 96 dpi";
    }
    refresh();
    return { el: el, refresh: refresh };
  }

  /* Built-in GPL-format palette tables: Default / Tango / Gray. */
  function buildDefaultGplPalette() {
    const W = getWidgets();
    const out = [
      ["#000000", "Black"], ["#333333", "80% Gray"], ["#666666", "60% Gray"],
      ["#999999", "40% Gray"], ["#cccccc", "20% Gray"], ["#ffffff", "White"],
      ["#800000", "Maroon"], ["#ff0000", "Red"], ["#808000", "Olive"],
      ["#ffff00", "Yellow"], ["#008000", "Green"], ["#00ff00", "Lime"],
      ["#008080", "Teal"], ["#00ffff", "Aqua"], ["#000080", "Navy"],
      ["#0000ff", "Blue"], ["#800080", "Purple"], ["#ff00ff", "Fuchsia"],
    ];
    for (let hh = 0; hh < 360; hh += 30) {
      for (let k = 1; k <= 5; k += 1) {
        const rgb = W.hslToRgb(hh, 0.85, k / 6);
        out.push([W.rgbToHex(rgb[0], rgb[1], rgb[2]), null]);
      }
    }
    return out;
  }

  const TANGO_PALETTE = [
    ["#fce94f", "Butter 1"], ["#edd400", "Butter 2"], ["#c4a000", "Butter 3"],
    ["#fcaf3e", "Orange 1"], ["#f57900", "Orange 2"], ["#ce5c00", "Orange 3"],
    ["#e9b96e", "Chocolate 1"], ["#c17d11", "Chocolate 2"], ["#8f5902", "Chocolate 3"],
    ["#8ae234", "Chameleon 1"], ["#73d216", "Chameleon 2"], ["#4e9a06", "Chameleon 3"],
    ["#729fcf", "Sky Blue 1"], ["#3465a4", "Sky Blue 2"], ["#204a87", "Sky Blue 3"],
    ["#ad7fa8", "Plum 1"], ["#75507b", "Plum 2"], ["#5c3566", "Plum 3"],
    ["#ef2929", "Scarlet Red 1"], ["#cc0000", "Scarlet Red 2"], ["#a40000", "Scarlet Red 3"],
    ["#eeeeec", "Aluminium 1"], ["#d3d7cf", "Aluminium 2"], ["#babdb6", "Aluminium 3"],
    ["#888a85", "Aluminium 4"], ["#555753", "Aluminium 5"], ["#2e3436", "Aluminium 6"],
  ];

  function buildGrayPalette() {
    const W = getWidgets();
    const out = [];
    for (let i = 0; i <= 20; i += 1) {
      const v = Math.round((255 * i) / 20);
      out.push([W.rgbToHex(v, v, v), String(100 - i * 5) + "% Gray"]);
    }
    return out;
  }

  const PALETTES = {
    "Vector default": buildDefaultGplPalette(),
    Tango: TANGO_PALETTE,
    Gray: buildGrayPalette(),
  };

  /** Built-in GPL palette bar at the bottom of the workspace with switcher menu (Vector default / Tango / Gray). */
  function paletteBar(opts) {
    const W = getWidgets();
    const o = opts || {};
    let currentName = "Vector default";
    const grid = W.h("div", { class: "ik-pal-grid" });
    const moreBtn = W.h("button", { class: "ik-pal-btn", type: "button", "aria-label": "Select palette" }, "☰");

    function paint() {
      grid.textContent = "";
      const entries = PALETTES[currentName] || [];
      for (let i = 0; i < entries.length; i += 1) {
        (function (pair) {
          grid.appendChild(
            W.h("button", {
              class: "ik-swatch",
              type: "button",
              title: pair[1] || pair[0].toUpperCase(),
              style: { background: pair[0] },
              dataset: { color: pair[0] },
              onclick: function (ev) {
                if (typeof o.onPick === "function") o.onPick(pair[0], ev.shiftKey);
              },
            })
          );
        })(entries[i]);
      }
    }

    moreBtn.addEventListener("click", function () {
      W.menu(
        moreBtn,
        Object.keys(PALETTES).map(function (name) {
          return {
            label: name,
            checked: name === currentName,
            run: function () { currentName = name; paint(); },
          };
        }),
        { align: "end", cls: "ik-pal-menu" }
      );
    });

    paint();
    return W.h("div", { class: "ik-palette", "aria-label": "GPL Palette bar" }, grid, moreBtn);
  }

  const exported = {
    COLOR_MODES: COLOR_MODES,
    PALETTES: PALETTES,
    rgbToChannels: rgbToChannels,
    channelsToHex: channelsToHex,
    spin: spin,
    flatColor: flatColor,
    dock: dock,
    fillAndStroke: fillAndStroke,
    textAndFont: textAndFont,
    transformDialog: transformDialog,
    documentProperties: documentProperties,
    exportDialog: exportDialog,
    paletteBar: paletteBar,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  } else {
    root.DesignWorldInkscape = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
