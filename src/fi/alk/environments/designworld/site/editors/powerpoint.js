/* Deck layout editor module: colour gallery (theme tints/shades, Standard, Recent, More Colors), font/size comboboxes, Font & Paragraph dialogs, right-hand Format pane, header command search. */
(function (root) {
  "use strict";

  function getWidgets() {
    if (root.DesignWorldWidgets) return root.DesignWorldWidgets;
    if (typeof require === "function") return require("../widgets.js");
    return null;
  }

  const THEME_COLORS = [
    ["#ffffff", "White, Background 1"],
    ["#000000", "Black, Text 1"],
    ["#e8e8e8", "Light Gray, Background 2"],
    ["#0e2841", "Dark Blue, Text 2"],
    ["#156082", "Dark Teal, Accent 1"],
    ["#e97132", "Orange, Accent 2"],
    ["#196b24", "Green, Accent 3"],
    ["#0f9ed5", "Blue, Accent 4"],
    ["#a02b93", "Purple, Accent 5"],
    ["#4ea72e", "Green, Accent 6"],
  ];

  const STANDARD_COLORS = [
    ["#c00000", "Dark Red"],
    ["#ff0000", "Red"],
    ["#ffc000", "Orange"],
    ["#ffff00", "Yellow"],
    ["#92d050", "Light Green"],
    ["#00b050", "Green"],
    ["#00b0f0", "Light Blue"],
    ["#0070c0", "Blue"],
    ["#002060", "Dark Blue"],
    ["#7030a0", "Purple"],
  ];

  const SIZES = [8, 9, 10, 11, 12, 14, 16, 18, 20, 24, 28, 32, 36, 40, 44, 48, 54, 60, 72, 80, 96];
  const recentColors = [];
  const recentFonts = [];

  /** Generate 5 tint/shade variants for a theme colour based on its lightness. */
  function themeVariants(hex) {
    const W = getWidgets();
    const rgb = W.hexToRgb(hex);
    const hsl = W.rgbToHsl(rgb[0], rgb[1], rgb[2]);
    const hh = hsl[0];
    const s = hsl[1];
    const l = hsl[2];

    function lighter(p) {
      const c = W.hslToRgb(hh, s, l + (1 - l) * p);
      return [W.rgbToHex(c[0], c[1], c[2]), "Lighter " + String(Math.round(p * 100)) + "%"];
    }
    function darker(p) {
      const c = W.hslToRgb(hh, s, l * (1 - p));
      return [W.rgbToHex(c[0], c[1], c[2]), "Darker " + String(Math.round(p * 100)) + "%"];
    }

    if (l >= 0.999) return [0.05, 0.15, 0.25, 0.35, 0.5].map(darker);
    if (l <= 0.001) return [0.5, 0.35, 0.25, 0.15, 0.05].map(lighter);
    if (l > 0.8) return [0.1, 0.25, 0.5, 0.75, 0.9].map(darker);
    if (l < 0.2) return [0.9, 0.75, 0.5, 0.25, 0.1].map(lighter);
    return [lighter(0.8), lighter(0.6), lighter(0.4), darker(0.25), darker(0.5)];
  }

  function moreColors(initial, onOK) {
    const W = getWidgets();
    const init = String(initial || "#000000").slice(0, 7);
    const initHsv = W.rgbToHsv.apply(null, W.hexToRgb(init));
    let hue = initHsv[0];
    let sat = initHsv[1];
    let val = initHsv[2];

    function current() {
      const rgb = W.hsvToRgb(hue, sat, val);
      return W.rgbToHex(rgb[0], rgb[1], rgb[2]);
    }

    const svKnob = W.h("div", { class: "cp-sv-knob" });
    const sv = W.h("div", { class: "cp-sv ppc-sv" }, svKnob);
    const hueKnob = W.h("div", { class: "cp-hue-knob" });
    const hueBar = W.h("div", { class: "cp-hue ppc-hue" }, hueKnob);
    const hexInp = W.h("input", { class: "cp-hex num-input ppc-hex", spellcheck: "false", "aria-label": "Hex" });
    const rgbInps = ["Red", "Green", "Blue"].map(function (name) {
      return W.h("input", { class: "num-input ppc-rgb", "aria-label": name });
    });
    const nowEl = W.h("div", { class: "ppc-new" });
    const wasEl = W.h("div", { class: "ppc-cur", style: { background: init } });

    function paint(skip) {
      sv.style.background =
        "linear-gradient(to top, #000000, transparent), linear-gradient(to right, #ffffff, hsl(" +
        String(Math.round(hue)) +
        ", 100%, 50%))";
      svKnob.style.left = String(sat * 100) + "%";
      svKnob.style.top = String((1 - val) * 100) + "%";
      hueKnob.style.left = String((hue / 360) * 100) + "%";
      const c = current();
      nowEl.style.background = c;
      if (skip !== hexInp && document.activeElement !== hexInp) hexInp.value = c.slice(1).toUpperCase();
      const rgb = W.hexToRgb(c);
      for (let i = 0; i < 3; i += 1) {
        if (skip !== rgbInps[i] && document.activeElement !== rgbInps[i]) rgbInps[i].value = String(rgb[i]);
      }
    }

    let dlg = null;
    function commitOk() {
      if (dlg) dlg.close();
      const c = current();
      if (recentColors.indexOf(c) < 0) recentColors.unshift(c);
      recentColors.length = Math.min(recentColors.length, 10);
      if (typeof onOK === "function") onOK(c);
    }

    hexInp.addEventListener("input", function () {
      let t = hexInp.value.trim().replace(/^#/, "");
      if (/^[0-9a-f]{3}$/i.test(t)) t = t[0] + t[0] + t[1] + t[1] + t[2] + t[2];
      if (/^[0-9a-f]{6}$/i.test(t)) {
        const hsv = W.rgbToHsv.apply(null, W.hexToRgb("#" + t));
        hue = hsv[0];
        sat = hsv[1];
        val = hsv[2];
        paint(hexInp);
      }
    });

    for (let i = 0; i < rgbInps.length; i += 1) {
      (function (inp) {
        inp.addEventListener("input", function () {
          const vals = rgbInps.map(function (x) { return W.clamp(parseInt(x.value, 10) || 0, 0, 255); });
          const hsv = W.rgbToHsv(vals[0], vals[1], vals[2]);
          hue = hsv[0];
          sat = hsv[1];
          val = hsv[2];
          paint(inp);
        });
      })(rgbInps[i]);
    }

    const body = W.h(
      "div",
      { class: "ppc-dialog" },
      W.h(
        "div",
        { class: "ppc-main" },
        sv,
        W.h(
          "div",
          { class: "ppc-side" },
          W.h("label", { class: "ppc-f" }, W.h("span", {}, "Hex"), hexInp),
          rgbInps.map(function (inp, i) {
            return W.h("label", { class: "ppc-f" }, W.h("span", {}, ["Red", "Green", "Blue"][i]), inp);
          }),
          W.h("div", { class: "ppc-cmp" }, W.h("div", { class: "ppc-cap" }, "New"), nowEl, wasEl, W.h("div", { class: "ppc-cap" }, "Current"))
        )
      ),
      hueBar
    );
    paint(null);
    dlg = W.modal("Colors", body, {
      cls: "pp-dialog pp-colors",
      actions: [
        { label: "OK", primary: true, run: function () { commitOk(); return true; } },
        { label: "Cancel" },
      ],
    });
    return dlg;
  }

  /** Colour gallery: Theme Colors + 5 tint/shade rows, Standard Colors, Recent Colors, More Colors... */
  function colorGallery(anchor, opts) {
    const W = getWidgets();
    const o = opts || {};
    const cur = String((o.get && o.get()) || "").toLowerCase();

    function pick(c) {
      W.closePopover();
      if (c && recentColors.indexOf(c) < 0) {
        recentColors.unshift(c);
        recentColors.length = Math.min(recentColors.length, 10);
      }
      if (typeof o.set === "function") o.set(c);
    }

    function sw(c, name) {
      const low = c.toLowerCase();
      return W.h("button", {
        class: "ppc-sw" + (low === cur ? " on" : ""),
        type: "button",
        title: name,
        "aria-label": name,
        dataset: { color: low },
        style: { background: low },
        onclick: function () { pick(low); },
      });
    }

    const themeRow = W.h("div", { class: "ppc-grid ppc-theme" }, THEME_COLORS.map(function (p) { return sw(p[0], p[1]); }));
    const tintsGrid = W.h("div", { class: "ppc-grid ppc-tints" });
    for (let row = 0; row < 5; row += 1) {
      for (let col = 0; col < THEME_COLORS.length; col += 1) {
        const pair = THEME_COLORS[col];
        const variant = themeVariants(pair[0])[row];
        tintsGrid.appendChild(sw(variant[0], pair[1] + ", " + variant[1]));
      }
    }

    const stdRow = W.h("div", { class: "ppc-grid" }, STANDARD_COLORS.map(function (p) { return sw(p[0], p[1]); }));
    const recentRow = recentColors.length
      ? W.h("div", { class: "ppc-grid" }, recentColors.map(function (c) { return sw(c, c.toUpperCase()); }))
      : null;

    const moreBtn = W.h(
      "button",
      {
        class: "ppc-item pp-morecolors",
        type: "button",
        onclick: function () {
          W.closePopover();
          moreColors(cur || "#000000", function (c) {
            if (typeof o.set === "function") o.set(c);
          });
        },
      },
      "More Colors..."
    );

    const body = W.h(
      "div",
      { class: "ppc-menu" },
      o.automatic
        ? W.h("button", { class: "ppc-item ppc-auto", type: "button", onclick: function () { pick("#000000"); } }, o.automatic)
        : null,
      W.h("div", { class: "ppc-head" }, "Theme Colors"),
      themeRow,
      tintsGrid,
      W.h("div", { class: "ppc-head" }, "Standard Colors"),
      stdRow,
      recentRow ? W.h("div", { class: "ppc-head" }, "Recent Colors") : null,
      recentRow,
      W.h("div", { class: "ppc-sep" }),
      moreBtn
    );
    return W.popover(anchor, body, { cls: "pp-pop" });
  }

  /** Editable Font combobox: type a font name or pick from dropdown. */
  function fontCombo(opts) {
    const W = getWidgets();
    const o = opts || {};
    const input = W.h("input", {
      class: "pp-fontinput font-search",
      spellcheck: "false",
      autocomplete: "off",
      "aria-label": "Font",
    });
    const caret = W.h("button", { class: "pp-combo-caret", type: "button", "aria-label": "Font list" }, "▾");
    const el = W.h("div", { class: "font-btn pp-font pp-combo", role: "combobox" }, input, caret);
    let list = null;

    function choose(fam) {
      const idx = recentFonts.indexOf(fam);
      if (idx >= 0) recentFonts.splice(idx, 1);
      recentFonts.unshift(fam);
      recentFonts.length = Math.min(recentFonts.length, 6);
      W.closePopover();
      input.value = fam;
      if (typeof o.set === "function") o.set(fam);
    }

    function openList(filter) {
      const families = W.getFontFamiliesSync();
      const q = filter ? input.value.trim().toLowerCase() : "";
      list = W.h("div", { class: "font-list pp-fontlist", role: "listbox" });
      const hits = families.filter(function (f) { return !q || f.toLowerCase().indexOf(q) >= 0; });
      if (!q && recentFonts.length) {
        list.appendChild(W.h("div", { class: "font-group" }, "Recently Used Fonts"));
        for (let i = 0; i < recentFonts.length; i += 1) {
          const rf = recentFonts[i];
          list.appendChild(
            W.h(
              "button",
              { class: "font-row pp-fontrow", type: "button", role: "option", dataset: { family: rf }, onclick: function () { choose(rf); } },
              rf
            )
          );
        }
      }
      list.appendChild(W.h("div", { class: "font-group" }, "All Fonts"));
      for (let i = 0; i < hits.length; i += 1) {
        const fam = hits[i];
        list.appendChild(
          W.h(
            "button",
            {
              class: "font-row pp-fontrow" + (fam === (o.get && o.get()) ? " on" : ""),
              type: "button",
              role: "option",
              dataset: { family: fam },
              style: { fontFamily: fam },
              onclick: function () { choose(fam); },
            },
            fam
          )
        );
      }
      W.popover(el, W.h("div", { class: "font-pop" }, list), { cls: "pop-font pp-pop" });
    }

    input.addEventListener("focus", function () { input.select(); openList(false); });
    input.addEventListener("input", function () { openList(true); });
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") { input.value = (o.get && o.get()) || ""; W.closePopover(); input.blur(); return; }
      ev.stopPropagation();
      if (ev.key === "Enter") {
        ev.preventDefault();
        const families = W.getFontFamiliesSync();
        const q = input.value.trim().toLowerCase();
        const exact = families.find(function (f) { return f.toLowerCase() === q; });
        const first = families.find(function (f) { return f.toLowerCase().indexOf(q) >= 0; });
        if (exact || first) choose(exact || first);
      }
    });
    caret.addEventListener("click", function () { openList(false); });
    el.set = function () {
      const val = o.get && o.get();
      if (document.activeElement !== input) input.value = val || "";
      const off = val === undefined;
      input.disabled = off;
      caret.disabled = off;
    };
    return el;
  }

  /** Editable Font Size combobox with grow / shrink steppers. */
  function sizeCombo(opts) {
    const W = getWidgets();
    const o = opts || {};
    const f = W.numberField({ label: "", title: "Font size", digits: 0, min: 6, max: 500, cls: "pp-size", get: o.get, set: o.set });
    const caret = W.h("button", { class: "pp-combo-caret", type: "button", "aria-label": "Font size list" }, "▾");
    caret.addEventListener("click", function () {
      const cur = o.get && o.get();
      W.menu(
        caret,
        SIZES.map(function (v) {
          return { label: String(v), checked: v === cur, run: function () { if (typeof o.set === "function") o.set(v); } };
        }),
        { cls: "pp-sizes" }
      );
    });
    f.appendChild(caret);
    const baseSet = f.set;
    f.set = function () {
      baseSet();
      const off = (o.get && o.get()) === undefined;
      f.input.disabled = off;
      caret.disabled = off;
    };
    function step(dir) {
      const v = o.get && o.get();
      if (v === undefined) return;
      if (dir > 0) {
        const next = SIZES.find(function (s) { return s > v + 1e-6; });
        o.set(next !== undefined ? next : Math.round(v + 8));
      } else {
        const rev = SIZES.slice().reverse();
        const prev = rev.find(function (s) { return s < v - 1e-6; });
        o.set(prev !== undefined ? prev : Math.max(6, v - 2));
      }
    }
    return { field: f, grow: function () { step(1); }, shrink: function () { step(-1); } };
  }

  /** Font dialog with Font and Character Spacing tabs. */
  function fontDialog(app, m) {
    const W = getWidgets();
    const st = {
      font_family: m.common("font_family", ["text"]) || "Inter",
      font_size: m.common("font_size", ["text"]) || 32,
      color: m.common("color", ["text"]) || "#0f172a",
      letter_spacing: m.common("letter_spacing", ["text"]) || 0,
    };
    let activeTab = "font";
    const tabsBar = W.h("div", { class: "pp-dlgtabs" });
    const host = W.h("div", { class: "pp-dlgpage" });

    const fBox = fontCombo({ get: function () { return st.font_family; }, set: function (f) { st.font_family = f; } });
    fBox.set();
    const sBox = W.numberField({ label: "Size", min: 6, max: 500, get: function () { return st.font_size; }, set: function (v) { st.font_size = v; } });
    sBox.set();
    const cBtn = W.h("button", { class: "pp-colorbtn", type: "button" }, "Font Color ▾");
    cBtn.addEventListener("click", function () {
      colorGallery(cBtn, { get: function () { return st.color; }, set: function (c) { st.color = c || "#000000"; } });
    });
    const lsBox = W.numberField({ label: "Character spacing (px)", min: -50, max: 200, get: function () { return st.letter_spacing; }, set: function (v) { st.letter_spacing = v; } });
    lsBox.set();

    const pages = {
      font: W.h("div", { class: "pp-fd-font" }, W.h("div", { class: "pp-dlgrow" }, W.h("span", {}, "Font:"), fBox), W.h("div", { class: "pp-dlgrow" }, sBox, cBtn)),
      spacing: W.h("div", { class: "pp-fd-spacing" }, lsBox),
    };

    function show(id) {
      activeTab = id;
      tabsBar.textContent = "";
      [
        ["font", "Font"],
        ["spacing", "Character Spacing"],
      ].forEach(function (pair) {
        tabsBar.appendChild(
          W.h(
            "button",
            {
              class: "pp-dlgtab" + (activeTab === pair[0] ? " on" : ""),
              type: "button",
              onclick: function () { show(pair[0]); },
            },
            pair[1]
          )
        );
      });
      host.textContent = "";
      host.appendChild(pages[activeTab]);
    }
    show("font");

    return W.modal("Font", W.h("div", { class: "pp-dlgbody" }, tabsBar, host), {
      cls: "pp-dialog pp-fontdlg",
      actions: [
        {
          label: "OK",
          primary: true,
          run: function () {
            m.set({ font_family: st.font_family, font_size: st.font_size, color: st.color }, ["text"]);
          },
        },
        { label: "Cancel" },
      ],
    });
  }

  /** Paragraph dialog: Alignment and Line Spacing (Single / 1.5 lines / Double / Multiple At). */
  function paragraphDialog(app, m) {
    const W = getWidgets();
    let lh = m.common("line_height", ["text"]) || 1.2;
    let align = m.common("align", ["text"]) || "left";
    const atField = W.numberField({ label: "At", digits: 2, min: 0.5, max: 5, get: function () { return lh; }, set: function (v) { lh = v; } });
    atField.set();
    const alignSeg = W.segmented([["left", "Left", "Left"], ["center", "Centered", "Centered"], ["right", "Right", "Right"]], function () { return align; }, function (v) { align = v; });
    alignSeg.set();
    const body = W.h(
      "div",
      { class: "pp-dlgbody" },
      W.h("div", { class: "pp-dlgsec" }, "General"),
      W.h("div", { class: "pp-dlgrow" }, W.h("span", {}, "Alignment:"), alignSeg),
      W.h("div", { class: "pp-dlgsec" }, "Spacing"),
      W.h("div", { class: "pp-dlgrow" }, W.h("span", {}, "Line Spacing:"), atField)
    );
    return W.modal("Paragraph", body, {
      cls: "pp-dialog pp-paragraph",
      actions: [
        { label: "OK", primary: true, run: function () { m.set({ line_height: lh }, ["text"]); } },
        { label: "Cancel" },
      ],
    });
  }

  /** Right-hand Format pane: Shape Options / Text Options -> Fill & Line, Size & Properties, Picture, Format Background. */
  function formatPane(app, m) {
    const W = getWidgets();
    const rootEl = W.h("div", { class: "panel-body inspector pp-format" });
    const state = {
      top: "shape",
      sub: "size",
      open: { fill: true, size: true, position: true, textfill: true, picture: true, bg: true },
    };
    let lockAspect = false;

    function sec(id, title, rows) {
      const head = W.h(
        "button",
        {
          class: "pp-fsec-head",
          type: "button",
          "aria-expanded": String(Boolean(state.open[id])),
          onclick: function () { state.open[id] = !state.open[id]; paint(); },
        },
        (state.open[id] ? "▾ " : "▸ ") + title
      );
      return W.h(
        "section",
        { class: "pp-fsec" + (state.open[id] ? " open" : ""), dataset: { sec: id } },
        head,
        state.open[id] ? W.h("div", { class: "pp-fsec-body" }, rows) : null
      );
    }

    function colorRow(label, get, set) {
      const swatch = W.h("span", { class: "pp-colorbar", style: { background: get() || "transparent" } });
      const btn = W.h(
        "button",
        {
          class: "pp-colorbtn",
          type: "button",
          "aria-label": label,
          onclick: function () { colorGallery(btn, { get: get, set: set }); },
        },
        swatch,
        " ▾"
      );
      return W.h("div", { class: "pp-frow" }, W.h("span", { class: "pp-flabel" }, label), btn);
    }

    function transparencyRow() {
      const tr = W.slider({
        label: "Transparency",
        unit: "%",
        min: 0,
        max: 100,
        get: function () {
          const v = m.common("opacity");
          return v === undefined ? undefined : Math.round((1 - v) * 100);
        },
        set: function (v) { m.set({ opacity: 1 - v / 100 }); },
      });
      tr.set();
      return tr;
    }

    function subTabs(defs) {
      return W.h(
        "div",
        { class: "pp-ftabs" },
        defs.map(function (d) {
          return W.h(
            "button",
            {
              class: "pp-ftab" + (state.sub === d[0] ? " on" : ""),
              type: "button",
              dataset: { sub: d[0] },
              onclick: function () { state.sub = d[0]; paint(); },
            },
            d[1]
          );
        })
      );
    }

    function sizeSections(el) {
      const wField = W.numberField({
        label: "Width",
        unit: "px",
        min: 1,
        get: function () { return m.common("width"); },
        set: function (v) {
          if (lockAspect && el.kind !== "text") {
            m.set({ width: v, height: Math.max(1, Math.round(v * (el.height / Math.max(1, el.width)))) });
          } else {
            m.set({ width: v });
          }
        },
      });
      const hField = W.numberField({
        label: "Height",
        unit: "px",
        min: 1,
        get: function () { return m.common("height"); },
        set: function (v) {
          if (lockAspect && el.kind !== "text") {
            m.set({ height: v, width: Math.max(1, Math.round(v * (el.width / Math.max(1, el.height)))) });
          } else {
            m.set({ height: v });
          }
        },
      });
      const rField = W.numberField({
        label: "Rotation",
        unit: "°",
        min: -3600,
        max: 3600,
        get: function () { return m.common("angle"); },
        set: function (v) { m.set({ angle: v }); },
      });
      const xField = W.numberField({
        label: "Horizontal",
        unit: "px",
        get: function () { return m.common("x"); },
        set: function (v) { m.set({ x: v }); },
      });
      const yField = W.numberField({
        label: "Vertical",
        unit: "px",
        get: function () { return m.common("y"); },
        set: function (v) { m.set({ y: v }); },
      });
      wField.set();
      hField.set();
      rField.set();
      xField.set();
      yField.set();

      const lockBox = W.h(
        "label",
        { class: "pp-check" },
        W.h("input", {
          type: "checkbox",
          checked: lockAspect,
          onchange: function (ev) { lockAspect = ev.target.checked; },
        }),
        "Lock aspect ratio"
      );

      return [
        sec("size", "Size", [wField, hField, rField, lockBox]),
        sec("position", "Position", [xField, yField]),
      ];
    }

    function paint() {
      rootEl.textContent = "";
      const els = m.els();
      if (!els.length) {
        rootEl.appendChild(W.h("div", { class: "pp-pane-title" }, "Format Background"));
        rootEl.appendChild(
          sec("bg", "Fill", [
            colorRow(
              "Color",
              function () { return app.store.getState().document.background; },
              function (c) { app.store.dispatch({ op: "set_background", background: c || "#ffffff" }); }
            ),
            W.h(
              "button",
              { class: "mini-btn pp-reset", type: "button", onclick: function () { app.commands.resetBackground.run(); } },
              "Reset Background"
            ),
          ])
        );
        return;
      }

      const el = els[0];
      const paneTitle = el.kind === "image" ? "Format Picture" : "Format Shape";
      rootEl.appendChild(W.h("div", { class: "pp-pane-title" }, paneTitle));

      if (el.kind === "text") {
        rootEl.appendChild(
          W.h(
            "div",
            { class: "pp-ftop" },
            [
              ["shape", "Shape Options"],
              ["text", "Text Options"],
            ].map(function (pair) {
              return W.h(
                "button",
                {
                  class: "pp-ftop-tab" + (state.top === pair[0] ? " on" : ""),
                  type: "button",
                  dataset: { top: pair[0] },
                  onclick: function () { state.top = pair[0]; paint(); },
                },
                pair[1]
              );
            })
          )
        );
        if (state.top === "text") {
          const textInput = W.h("input", {
            class: "num-input pp-text-edit",
            value: el.text || "",
            "aria-label": "Text content",
            onchange: function (ev) { m.set({ text: ev.target.value }, ["text"]); },
          });
          rootEl.appendChild(
            sec("textfill", "Text Fill", [
              W.h("div", { class: "pp-frow" }, W.h("span", { class: "pp-flabel" }, "Text"), textInput),
              colorRow("Color", function () { return m.common("color", ["text"]); }, function (c) { m.set({ color: c || "#000000" }, ["text"]); }),
              transparencyRow(),
            ])
          );
          return;
        }
        rootEl.appendChild(subTabs([["size", "Size & Properties"]]));
        const sections = sizeSections(el);
        for (let i = 0; i < sections.length; i += 1) rootEl.appendChild(sections[i]);
        return;
      }

      const tabs = [];
      if (el.kind === "shape") tabs.push(["fill", "Fill & Line"]);
      tabs.push(["size", "Size & Properties"]);
      if (el.kind === "image") tabs.push(["picture", "Picture"]);
      if (!tabs.some(function (t) { return t[0] === state.sub; })) state.sub = tabs[0][0];
      rootEl.appendChild(subTabs(tabs));

      if (state.sub === "fill") {
        rootEl.appendChild(
          sec("fill", "Fill & Line", [
            colorRow("Fill Color", function () { return m.common("fill", ["shape"]); }, function (c) { m.set({ fill: c || "#4472c4" }, ["shape"]); }),
            transparencyRow(),
          ])
        );
      } else if (state.sub === "picture") {
        rootEl.appendChild(sec("picture", "Picture Transparency", [transparencyRow()]));
      } else {
        const sections = sizeSections(el);
        for (let i = 0; i < sections.length; i += 1) rootEl.appendChild(sections[i]);
      }
    }

    paint();
    return {
      el: rootEl,
      refresh: function () {
        if (!rootEl.contains(document.activeElement)) paint();
      },
    };
  }

  /** Header command search box: find commands by name and execute first match on Enter. */
  function commandSearch(app, getCommands) {
    const W = getWidgets();
    const input = W.h("input", {
      class: "pp-search",
      placeholder: "Search commands",
      spellcheck: "false",
      "aria-label": "Search commands",
    });
    const box = W.h("label", { class: "pp-searchbox" }, input);

    function matches() {
      const q = input.value.trim().toLowerCase();
      if (!q) return [];
      const list = typeof getCommands === "function" ? getCommands() : [];
      return list
        .filter(function (c) {
          return c.label.toLowerCase().indexOf(q) >= 0 && (!c.enabled || c.enabled());
        })
        .slice(0, 8);
    }

    input.addEventListener("input", function () {
      const found = matches();
      if (!found.length) { W.closePopover(); return; }
      W.menu(
        box,
        [{ header: "Actions" }].concat(
          found.map(function (c) {
            return {
              label: c.label,
              run: function () { input.value = ""; c.run(); },
            };
          })
        ),
        { cls: "pp-search-pop" }
      );
      input.focus();
    });

    input.addEventListener("keydown", function (ev) {
      ev.stopPropagation();
      if (ev.key === "Enter") {
        const first = matches()[0];
        W.closePopover();
        input.value = "";
        input.blur();
        if (first) first.run();
      } else if (ev.key === "Escape") {
        W.closePopover();
        input.value = "";
        input.blur();
      }
    });

    return box;
  }

  const exported = {
    THEME_COLORS: THEME_COLORS,
    STANDARD_COLORS: STANDARD_COLORS,
    themeVariants: themeVariants,
    moreColors: moreColors,
    colorGallery: colorGallery,
    fontCombo: fontCombo,
    sizeCombo: sizeCombo,
    fontDialog: fontDialog,
    paragraphDialog: paragraphDialog,
    formatPane: formatPane,
    commandSearch: commandSearch,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  } else {
    root.DesignWorldPowerPoint = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
