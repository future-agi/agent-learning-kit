/* Template layout editor module: side-panel color & font, CSS color-name probe search, 28-swatch palette, em-thousandths spacing, floating toolbar. */
(function (root) {
  "use strict";

  function getWidgets() {
    if (root.DesignWorldWidgets) return root.DesignWorldWidgets;
    if (typeof require === "function") return require("../widgets.js");
    return null;
  }

  const CANVA_PALETTE = [
    "#000000", "#545454", "#737373", "#a6a6a6", "#bfbfbf", "#d9d9d9", "#ffffff",
    "#ff3131", "#ff5757", "#ff66c4", "#e2a9f1", "#cb6ce6", "#8c52ff", "#5e17eb",
    "#0097b2", "#0cc0df", "#5ce1e6", "#38b6ff", "#5170ff", "#004aad", "#1800ad",
    "#00bf63", "#7ed957", "#c1ff72", "#ffde59", "#ffbd59", "#ff914d", "#ff5c00",
  ];

  const CSS_NAME_FALLBACK = {
    black: "#000000",
    white: "#ffffff",
    red: "#ff0000",
    green: "#008000",
    blue: "#0000ff",
    yellow: "#ffff00",
    cyan: "#00ffff",
    magenta: "#ff00ff",
    orange: "#ffa500",
    purple: "#800080",
    pink: "#ffc0cb",
    teal: "#008080",
    navy: "#000080",
    coral: "#ff7f50",
    gold: "#ffd700",
    indigo: "#4b0082",
    crimson: "#dc143c",
    rebeccapurple: "#663399",
    gray: "#808080",
    grey: "#808080",
  };

  const recentFonts = [];

  /** Resolve "#00c4cc", "00c4cc", "#0cc", or a CSS color name ("blue") via a probe span. */
  function parseColor(text) {
    const W = getWidgets();
    const t = String(text || "").trim();
    if (!t) return null;
    const hex = t.replace(/^#?/, "#");
    if (/^#[0-9a-f]{6}$/i.test(hex)) return hex.toLowerCase();
    if (/^#[0-9a-f]{3}$/i.test(hex)) {
      return ("#" + hex[1] + hex[1] + hex[2] + hex[2] + hex[3] + hex[3]).toLowerCase();
    }
    if (!/^[a-z ]+$/i.test(t)) return null;
    const compact = t.replace(/\s+/g, "").toLowerCase();
    if (typeof document !== "undefined" && document.body && typeof getComputedStyle === "function") {
      const probe = document.createElement("span");
      probe.style.color = "rgb(1, 2, 3)";
      probe.style.color = compact;
      if (probe.style.color === "rgb(1, 2, 3)") return null;
      document.body.appendChild(probe);
      const computed = getComputedStyle(probe).color;
      document.body.removeChild(probe);
      const m = /rgba?\((\d+),\s*(\d+),\s*(\d+)/.exec(computed);
      return m ? W.rgbToHex(Number(m[1]), Number(m[2]), Number(m[3])) : null;
    }
    return CSS_NAME_FALLBACK[compact] || null;
  }

  function pxToThousandthsEm(px, fontSize) {
    const fs = Math.max(1, Number(fontSize) || 16);
    return Math.round(((Number(px) || 0) / fs) * 1000);
  }

  function thousandthsEmToPx(milliEm, fontSize) {
    const fs = Math.max(1, Number(fontSize) || 16);
    return ((Number(milliEm) || 0) / 1000) * fs;
  }

  function swatchBtn(c, onPick, on) {
    const W = getWidgets();
    return W.h("button", {
      class: "cv-swatch" + (on ? " on" : ""),
      type: "button",
      title: c.toUpperCase(),
      "aria-label": "Colour " + c,
      style: { background: c },
      dataset: { color: c },
      onclick: function () { onPick(c); },
    });
  }

  function solidPicker(anchor, initial, onPick) {
    const W = getWidgets();
    const initHsv = W.rgbToHsv.apply(null, W.hexToRgb(initial || "#000000"));
    let hue = initHsv[0];
    let sat = initHsv[1];
    let val = initHsv[2];

    function current() {
      const rgb = W.hsvToRgb(hue, sat, val);
      return W.rgbToHex(rgb[0], rgb[1], rgb[2]);
    }

    const svKnob = W.h("div", { class: "cp-sv-knob" });
    const sv = W.h("div", { class: "cp-sv cvp-sv" }, svKnob);
    const hueKnob = W.h("div", { class: "cp-hue-knob" });
    const hueBar = W.h("div", { class: "cp-hue cvp-hue" }, hueKnob);
    const dot = W.h("span", { class: "cvp-dot" });
    const hexInp = W.h("input", { class: "cp-hex num-input cvp-hex", spellcheck: "false", "aria-label": "Hex colour" });

    function paint() {
      sv.style.background =
        "linear-gradient(to top, #000000, transparent), linear-gradient(to right, #ffffff, hsl(" +
        String(Math.round(hue)) +
        ", 100%, 50%))";
      svKnob.style.left = String(sat * 100) + "%";
      svKnob.style.top = String((1 - val) * 100) + "%";
      hueKnob.style.left = String((hue / 360) * 100) + "%";
      dot.style.background = current();
      if (document.activeElement !== hexInp) hexInp.value = current();
    }

    function wireDrag(el, fn) {
      el.addEventListener("mousedown", function (ev) {
        function at(e2) {
          const r = el.getBoundingClientRect();
          fn(W.clamp((e2.clientX - r.left) / r.width, 0, 1), W.clamp((e2.clientY - r.top) / r.height, 0, 1));
          paint();
        }
        at(ev);
        function move(e2) { at(e2); }
        function up() {
          window.removeEventListener("mousemove", move);
          window.removeEventListener("mouseup", up);
          onPick(current());
        }
        window.addEventListener("mousemove", move);
        window.addEventListener("mouseup", up);
      });
    }
    wireDrag(sv, function (x, y) { sat = x; val = 1 - y; });
    wireDrag(hueBar, function (x) { hue = x * 359.9; });

    hexInp.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape") ev.stopPropagation();
      if (ev.key === "Enter") {
        const parsed = parseColor(hexInp.value);
        if (parsed) {
          const hsv = W.rgbToHsv.apply(null, W.hexToRgb(parsed));
          hue = hsv[0];
          sat = hsv[1];
          val = hsv[2];
          paint();
          onPick(parsed);
        }
        hexInp.select();
      }
    });

    paint();
    W.popover(
      anchor,
      W.h(
        "div",
        { class: "cvp" },
        W.h("div", { class: "cvp-tabs" }, W.h("span", { class: "cvp-tab on" }, "Solid color")),
        sv,
        hueBar,
        W.h("div", { class: "cvp-row" }, W.h("div", { class: "cvp-hexbox" }, dot, hexInp))
      ),
      { cls: "cv-solid-pop" }
    );
    hexInp.focus();
    hexInp.select();
  }

  /** Side-panel colour picker with search ("blue" or "#00c4cc"), rainbow "+", document colours, and 28-swatch palette. */
  function colorPanel(app, opts) {
    const W = getWidgets();
    const o = opts || {};
    const search = W.h("input", {
      class: "cv-colsearch",
      placeholder: "Try \"blue\" or \"#00c4cc\"",
      spellcheck: "false",
      "aria-label": "Search colours",
    });
    const body = W.h("div", { class: "cv-colors" });

    function pick(c) {
      if (typeof o.set === "function") o.set(c);
      paint();
    }

    function paint() {
      const cur = String((o.get && o.get()) || "").toLowerCase();
      body.textContent = "";
      const addBtn = W.h(
        "button",
        {
          class: "cv-swatch cv-addcolor",
          type: "button",
          title: "Add a new color",
          "aria-label": "Add a new color",
          onclick: function (ev) {
            ev.stopPropagation();
            solidPicker(addBtn, cur || "#000000", pick);
          },
        },
        "+"
      );

      const rawDocs = typeof o.docColors === "function" ? o.docColors() : [];
      const docs = [];
      for (let i = 0; i < rawDocs.length; i += 1) {
        const low = String(rawDocs[i] || "").toLowerCase();
        if (low && low !== cur && docs.indexOf(low) < 0) docs.push(low);
      }

      body.appendChild(W.h("div", { class: "cv-colhead" }, typeof o.kind === "function" ? o.kind() : o.kind || "Colors"));
      const curRow = W.h("div", { class: "cv-swatches" }, addBtn);
      if (cur) curRow.appendChild(swatchBtn(cur, pick, true));
      body.appendChild(curRow);

      if (docs.length) {
        body.appendChild(W.h("div", { class: "cv-colsub" }, "Colors in this design"));
        body.appendChild(W.h("div", { class: "cv-swatches" }, docs.map(function (c) { return swatchBtn(c, pick, false); })));
      }

      body.appendChild(W.h("div", { class: "cv-colhead" }, "Default solid colors"));
      body.appendChild(
        W.h(
          "div",
          { class: "cv-swatches cv-palette" },
          CANVA_PALETTE.map(function (c) { return swatchBtn(c, pick, c === cur); })
        )
      );
    }

    search.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape") ev.stopPropagation();
      if (ev.key === "Enter") {
        const c = parseColor(search.value);
        search.classList.toggle("bad", !c);
        if (c) pick(c);
      }
    });

    const el = W.h("div", { class: "cv-colorpanel" }, W.h("div", { class: "cv-searchbox" }, search), body);
    paint();
    return { el: el, refresh: paint };
  }

  /** Side-panel font list: search, Document fonts, Recently used, All fonts. */
  function fontPanel(app, opts) {
    const W = getWidgets();
    const o = opts || {};
    const search = W.h("input", {
      class: "font-search cv-fontsearch",
      placeholder: "Search fonts",
      spellcheck: "false",
      "aria-label": "Search fonts",
    });
    const list = W.h("div", { class: "font-list cv-fontlist", role: "listbox" });

    function row(fam, cur) {
      return W.h(
        "button",
        {
          class: "font-row " + (fam === cur ? "on" : ""),
          type: "button",
          role: "option",
          dataset: { family: fam },
          onclick: function () {
            if (typeof o.set === "function") o.set(fam);
            const idx = recentFonts.indexOf(fam);
            if (idx >= 0) recentFonts.splice(idx, 1);
            recentFonts.unshift(fam);
            recentFonts.length = Math.min(recentFonts.length, 5);
            paint();
          },
        },
        W.h("span", { class: "cv-fontname", style: { fontFamily: fam } }, fam),
        W.h("span", { class: "cv-fontcheck" }, fam === cur ? "✓" : "")
      );
    }

    function paint() {
      const families = W.getFontFamiliesSync();
      const cur = (o.get && o.get()) || "";
      const q = search.value.trim().toLowerCase();
      list.textContent = "";
      if (q) {
        const hits = families.filter(function (f) { return f.toLowerCase().indexOf(q) >= 0; });
        for (let i = 0; i < hits.length; i += 1) list.appendChild(row(hits[i], cur));
        if (!hits.length) list.appendChild(W.h("div", { class: "cv-fontempty" }, "No matching fonts"));
        return;
      }
      const docs = [];
      const rawDocs = typeof o.docFonts === "function" ? o.docFonts() : [];
      for (let i = 0; i < rawDocs.length; i += 1) {
        if (rawDocs[i] && docs.indexOf(rawDocs[i]) < 0) docs.push(rawDocs[i]);
      }
      if (docs.length) {
        list.appendChild(W.h("div", { class: "font-group cv-fontgroup" }, "Document fonts"));
        for (let i = 0; i < docs.length; i += 1) list.appendChild(row(docs[i], cur));
      }
      const rec = recentFonts.filter(function (f) { return docs.indexOf(f) < 0; });
      if (rec.length) {
        list.appendChild(W.h("div", { class: "font-group cv-fontgroup" }, "Recently used"));
        for (let i = 0; i < rec.length; i += 1) list.appendChild(row(rec[i], cur));
      }
      list.appendChild(W.h("div", { class: "font-group cv-fontgroup" }, "All fonts"));
      for (let i = 0; i < families.length; i += 1) list.appendChild(row(families[i], cur));
    }

    search.addEventListener("input", paint);
    search.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape") ev.stopPropagation();
      if (ev.key === "Enter") {
        const first = list.querySelector(".font-row");
        if (first) first.click();
      }
    });

    const el = W.h("div", { class: "font-pop cv-fontpanel" }, W.h("div", { class: "cv-searchbox" }, search), list);
    paint();
    return { el: el, refresh: paint };
  }

  /** Spacing popover: letter spacing in thousandths of an em (-200..800) and line spacing (0.5..2.5). */
  function spacingPopover(anchor, m) {
    const W = getWidgets();
    let letterPx = m.common("letter_spacing", ["text"]) || 0;
    const fontSize = function () { return m.common("font_size", ["text"]) || 16; };

    function pair(label, name, cfg) {
      const range = W.h("input", {
        type: "range",
        class: "dw-range cv-range",
        min: String(cfg.min),
        max: String(cfg.max),
        step: String(cfg.step),
        "aria-label": label,
      });
      const field = W.numberField({
        label: "",
        title: label,
        name: name,
        digits: cfg.digits,
        min: cfg.min,
        max: cfg.max,
        get: cfg.get,
        set: function (v) { cfg.set(v); sync(); },
      });
      function sync() {
        const v = cfg.get();
        range.value = String(v !== undefined && v !== null ? v : cfg.min);
        field.set();
      }
      range.addEventListener("input", function () { field.input.value = W.fmt(Number(range.value), cfg.digits); });
      range.addEventListener("change", function () { cfg.set(Number(range.value)); sync(); });
      sync();
      return W.h(
        "div",
        { class: "cv-spacing-item" },
        W.h("div", { class: "cv-spacing-label" }, label),
        W.h("div", { class: "cv-spacing-row" }, range, field)
      );
    }

    const ls = pair("Letter spacing (1/1000 em)", "letter_spacing", {
      min: -200,
      max: 800,
      step: 1,
      digits: 0,
      get: function () { return pxToThousandthsEm(letterPx, fontSize()); },
      set: function (v) { letterPx = thousandthsEmToPx(v, fontSize()); },
    });
    const lh = pair("Line spacing", "line_height", {
      min: 0.5,
      max: 2.5,
      step: 0.05,
      digits: 2,
      get: function () { return m.common("line_height", ["text"]) || 1.2; },
      set: function (v) { m.set({ line_height: v }, ["text"]); },
    });

    return W.popover(anchor, W.h("div", { class: "cv-pop-body cv-spacing" }, ls, lh), { cls: "cv-spacing-pop" });
  }

  /** Floating context toolbar attached above selected elements on the canvas. */
  function floatingContextBar(app) {
    const W = getWidgets();
    return W.h(
      "div",
      { class: "cv-floatbar", role: "toolbar", "aria-label": "Selection quick actions" },
      W.iconButton("Dup", "Duplicate", function () { app.commands.duplicate.run(); }),
      W.iconButton("↑", "Bring forward", function () { app.commands.bringForward.run(); }),
      W.iconButton("↓", "Send backward", function () { app.commands.sendBackward.run(); }),
      W.iconButton("↻", "Rotate 90°", function () { app.commands.rotateCw.run(); }),
      W.iconButton("Del", "Delete", function () { app.commands.deleteSelection.run(); })
    );
  }

  const exported = {
    CANVA_PALETTE: CANVA_PALETTE,
    parseColor: parseColor,
    pxToThousandthsEm: pxToThousandthsEm,
    thousandthsEmToPx: thousandthsEmToPx,
    colorPanel: colorPanel,
    fontPanel: fontPanel,
    spacingPopover: spacingPopover,
    floatingContextBar: floatingContextBar,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  } else {
    root.DesignWorldCanva = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
