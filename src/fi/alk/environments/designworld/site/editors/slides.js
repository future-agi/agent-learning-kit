/* Web deck layout editor module: menu-bar driven, theme+CUSTOM color card, Fonts dialog (search/Sort/checkboxes/My fonts), collapsible Format options, menu search. */
(function (root) {
  "use strict";

  function getWidgets() {
    if (root.DesignWorldWidgets) return root.DesignWorldWidgets;
    if (typeof require === "function") return require("../widgets.js");
    return null;
  }

  const THEME_COLORS = [
    "#000000", "#ffffff", "#595959", "#eeeeee", "#4285f4",
    "#212121", "#78909c", "#ffab40", "#0097a7", "#eeff41",
  ];

  const PALETTE_COLORS = [
    "#000000", "#434343", "#666666", "#999999", "#b7b7b7", "#cccccc", "#d9d9d9", "#efefef", "#f3f3f3", "#ffffff",
    "#980000", "#ff0000", "#ff9900", "#ffff00", "#00ff00", "#00ffff", "#4a86e8", "#0000ff", "#9900ff", "#ff00ff",
    "#e6b8af", "#f4cccc", "#fce5cd", "#fff2cc", "#d9ead3", "#d0e0e3", "#c9daf8", "#cfe2f3", "#d9d2e9", "#ead1dc",
    "#dd7e6b", "#ea9999", "#f9cb9c", "#ffe599", "#b6d7a8", "#a2c4c9", "#a4c2f4", "#9fc5e8", "#b4a7d6", "#d5a6bd",
    "#cc4125", "#e06666", "#f6b26b", "#ffd966", "#93c47d", "#76a5af", "#6d9eeb", "#6fa8dc", "#8e7cc3", "#c27ba0",
    "#a61c00", "#cc0000", "#e69138", "#f1c232", "#6aa84f", "#45818e", "#3c78d8", "#3d85c6", "#674ea7", "#a64d79",
    "#85200c", "#990000", "#b45f06", "#bf9000", "#38761d", "#134f5c", "#1155cc", "#0b5394", "#351c75", "#741b47",
    "#5b0f00", "#660000", "#783f04", "#7f6000", "#274e13", "#0c343d", "#1c4587", "#073763", "#20124d", "#4c1130",
  ];

  const customColors = [];
  const recentFonts = [];
  const myFonts = ["Inter", "Noto Sans"];

  /** CUSTOM colour card: 2-D square, preview dot + hue strip, Hex / R / G / B, Cancel / OK. */
  function customColorDialog(initial, onOK) {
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
    const sv = W.h("div", { class: "cp-sv slc-sv" }, svKnob);
    const hueKnob = W.h("div", { class: "cp-hue-knob" });
    const hueBar = W.h("div", { class: "cp-hue slc-hue" }, hueKnob);
    const dot = W.h("span", { class: "slc-dot" });
    const hexInp = W.h("input", { class: "cp-hex num-input slc-hex", spellcheck: "false", "aria-label": "Hex" });
    const rgbInps = ["R", "G", "B"].map(function (chan) {
      return W.h("input", { class: "num-input slc-rgb", "aria-label": chan, dataset: { chan: chan } });
    });

    function paint(skip) {
      sv.style.background =
        "linear-gradient(to top, #000000, transparent), linear-gradient(to right, #ffffff, hsl(" +
        String(Math.round(hue)) +
        ", 100%, 50%))";
      svKnob.style.left = String(sat * 100) + "%";
      svKnob.style.top = String((1 - val) * 100) + "%";
      hueKnob.style.left = String((hue / 360) * 100) + "%";
      const c = current();
      dot.style.background = c;
      if (skip !== hexInp && document.activeElement !== hexInp) hexInp.value = c;
      const rgb = W.hexToRgb(c);
      for (let i = 0; i < 3; i += 1) {
        if (skip !== rgbInps[i] && document.activeElement !== rgbInps[i]) rgbInps[i].value = String(rgb[i]);
      }
    }

    function fromHex() {
      let t = hexInp.value.trim().replace(/^#/, "");
      if (/^[0-9a-f]{3}$/i.test(t)) t = t[0] + t[0] + t[1] + t[1] + t[2] + t[2];
      if (/^[0-9a-f]{6}$/i.test(t)) {
        const hsv = W.rgbToHsv.apply(null, W.hexToRgb("#" + t));
        hue = hsv[0];
        sat = hsv[1];
        val = hsv[2];
        paint(hexInp);
        return true;
      }
      return false;
    }

    let dlg = null;
    function commitOk() {
      if (dlg) dlg.close();
      W.closePopover();
      if (typeof onOK === "function") onOK(current());
    }

    hexInp.addEventListener("input", fromHex);
    hexInp.addEventListener("keydown", function (ev) {
      ev.stopPropagation();
      if (ev.key === "Enter") { fromHex(); commitOk(); }
      if (ev.key === "Escape" && dlg) dlg.close();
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
      { class: "slc-card" },
      sv,
      W.h("div", { class: "slc-row" }, dot, hueBar),
      W.h(
        "div",
        { class: "slc-fields" },
        W.h("label", { class: "slc-f slc-f-hex" }, W.h("span", {}, "Hex"), hexInp),
        rgbInps.map(function (inp, i) { return W.h("label", { class: "slc-f" }, W.h("span", {}, ["R", "G", "B"][i]), inp); })
      )
    );
    paint(null);
    dlg = W.modal("Custom color", body, {
      cls: "slc-modal",
      actions: [
        { label: "Cancel" },
        { label: "OK", primary: true, run: function () { commitOk(); return true; } },
      ],
    });
    return dlg;
  }

  /** Colour menu: SIMPLE LIGHT theme colours, CUSTOM (+) row, and 10x8 round swatch palette. */
  function colorMenu(anchor, opts) {
    const W = getWidgets();
    const o = opts || {};
    const cur = String((o.get && o.get()) || "").toLowerCase();

    function pick(c) {
      W.closePopover();
      if (typeof o.set === "function") o.set(c);
    }

    function sw(c) {
      const low = c.toLowerCase();
      return W.h(
        "button",
        {
          class: "slc-sw" + (low === cur ? " on" : ""),
          type: "button",
          title: low,
          "aria-label": low,
          dataset: { color: low },
          style: { background: low },
          onclick: function () { pick(low); },
        },
        low === cur ? "✓" : ""
      );
    }

    const addCustomBtn = W.h(
      "button",
      {
        class: "slc-add",
        type: "button",
        title: "Add a custom color",
        "aria-label": "Add a custom color",
        onclick: function () {
          W.closePopover();
          customColorDialog(cur || "#000000", function (c) {
            if (customColors.indexOf(c) < 0) customColors.push(c);
            if (typeof o.set === "function") o.set(c);
          });
        },
      },
      "+"
    );

    const body = W.h(
      "div",
      { class: "slc-menu" },
      W.h("div", { class: "slc-head" }, "SIMPLE LIGHT"),
      W.h("div", { class: "slc-grid slc-theme" }, THEME_COLORS.map(sw)),
      W.h("div", { class: "slc-sep" }),
      W.h("div", { class: "slc-head" }, "CUSTOM"),
      W.h("div", { class: "slc-grid" }, addCustomBtn, customColors.map(sw)),
      W.h("div", { class: "slc-sep" }),
      W.h("div", { class: "slc-grid slc-palette" }, PALETTE_COLORS.map(sw))
    );
    return W.popover(anchor, body, { cls: "sl-pop" });
  }

  /** Fonts dialog: search, Sort (Popularity / Alphabetical), checkboxes, My fonts sidebar, Cancel / Done. */
  function fontsDialog(opts) {
    const W = getWidgets();
    const o = opts || {};
    const families = W.getFontFamiliesSync();
    let sortMode = "Popularity";
    let lastChosen = null;
    const picked = new Set(myFonts);

    const search = W.h("input", {
      class: "font-search slf-search",
      placeholder: "Search",
      spellcheck: "false",
      "aria-label": "Search fonts",
    });
    const sortBtn = W.h("button", { class: "slf-drop", type: "button", "aria-label": "Sort" }, "");
    const list = W.h("div", { class: "font-list slf-list", role: "listbox" });
    const mine = W.h("div", { class: "slf-mine" });

    function paintMine() {
      mine.textContent = "";
      picked.forEach(function (f) {
        mine.appendChild(
          W.h(
            "div",
            { class: "slf-chip", style: { fontFamily: f } },
            W.h("span", {}, f),
            W.iconButton("×", "Remove " + f, function () {
              picked.delete(f);
              if (lastChosen === f) lastChosen = null;
              paint();
            }, { cls: "slf-x" })
          )
        );
      });
    }

    function paint() {
      const q = search.value.trim().toLowerCase();
      sortBtn.textContent = "Sort: " + sortMode + " ▾";
      const rows = families.filter(function (f) { return f.toLowerCase().indexOf(q) >= 0; });
      if (sortMode === "Alphabetical") rows.sort(function (a, b) { return a.localeCompare(b); });
      list.textContent = "";
      if (!rows.length) list.appendChild(W.h("div", { class: "slf-empty" }, "No results"));
      for (let i = 0; i < rows.length; i += 1) {
        const f = rows[i];
        const on = picked.has(f);
        list.appendChild(
          W.h(
            "button",
            {
              class: "font-row slf-row" + (on ? " on" : ""),
              type: "button",
              role: "option",
              dataset: { family: f },
              onclick: function () {
                if (picked.has(f)) {
                  picked.delete(f);
                  if (lastChosen === f) lastChosen = null;
                } else {
                  picked.add(f);
                  lastChosen = f;
                }
                paint();
              },
            },
            W.h("span", { class: "slf-box" }, on ? "☑" : "☐"),
            W.h("span", { class: "slf-name", style: { fontFamily: f } }, f)
          )
        );
      }
      paintMine();
    }

    sortBtn.addEventListener("click", function () {
      sortMode = sortMode === "Popularity" ? "Alphabetical" : "Popularity";
      paint();
    });
    search.addEventListener("input", paint);

    const body = W.h(
      "div",
      { class: "font-pop slf" },
      W.h("div", { class: "slf-bar" }, search, sortBtn),
      W.h("div", { class: "slf-cols" }, list, W.h("div", { class: "slf-side" }, W.h("div", { class: "slf-mine-title" }, "My fonts"), mine))
    );
    paint();
    return W.modal("Fonts", body, {
      cls: "sl-fonts",
      actions: [
        { label: "Cancel" },
        {
          label: "Done",
          primary: true,
          run: function () {
            myFonts.splice(0, myFonts.length);
            picked.forEach(function (f) { myFonts.push(f); });
            if (lastChosen) {
              if (recentFonts.indexOf(lastChosen) < 0) recentFonts.unshift(lastChosen);
              if (typeof o.set === "function") o.set(lastChosen);
            }
          },
        },
      ],
    });
  }

  function fontMenu(anchor, opts) {
    const W = getWidgets();
    const o = opts || {};
    const cur = (o.get && o.get()) || "";
    const families = W.getFontFamiliesSync();
    const items = [
      { label: "More fonts…", run: function () { fontsDialog({ set: o.set }); } },
      "-",
    ];
    for (let i = 0; i < families.length; i += 1) {
      const f = families[i];
      items.push({
        label: f,
        checked: f === cur,
        run: function () {
          if (recentFonts.indexOf(f) < 0) recentFonts.unshift(f);
          if (typeof o.set === "function") o.set(f);
        },
      });
    }
    return W.menu(anchor, items, { cls: "sl-fontmenu" });
  }

  function backgroundDialog(app) {
    const W = getWidgets();
    const chip = W.h("button", { class: "sl-bgchip", type: "button", "aria-label": "Background color" }, "Color ▾");
    chip.addEventListener("click", function () {
      colorMenu(chip, {
        get: function () { return app.store.getState().document.background; },
        set: function (c) { app.store.dispatch({ op: "set_background", background: c }); },
      });
    });
    return W.modal("Background", W.h("div", { class: "sl-bgdialog" }, W.h("span", {}, "Color"), chip), {
      cls: "sl-bg",
      actions: [
        { label: "Reset to theme", run: function () { app.commands.resetBackground.run(); return true; } },
        { label: "Done", primary: true },
      ],
    });
  }

  /** Collapsible Format options: Size & Rotation, Position (Top left / Center), Adjustments (Transparency). */
  function formatOptions(app, m) {
    const W = getWidgets();
    const open = { size: true, position: true, adjust: false };
    let fromCenter = false;
    const rootEl = W.h("div", { class: "panel-body inspector sl-format" });

    function sec(id, title, rows) {
      const head = W.h(
        "button",
        {
          class: "sl-fo-head",
          type: "button",
          "aria-expanded": String(Boolean(open[id])),
          onclick: function () { open[id] = !open[id]; paint(); },
        },
        (open[id] ? "▾ " : "▸ ") + title
      );
      return W.h(
        "section",
        { class: "sl-fo-sec" + (open[id] ? " open" : ""), dataset: { sec: id } },
        head,
        open[id] ? W.h("div", { class: "sl-fo-body" }, rows) : null
      );
    }

    function paint() {
      rootEl.textContent = "";
      rootEl.appendChild(W.h("div", { class: "sl-fo-title" }, "Format options"));
      const els = m.els();
      if (!els.length) {
        rootEl.appendChild(W.h("div", { class: "sl-fo-empty" }, "Select an object to format it."));
        return;
      }
      const el = els[0];
      const wF = W.numberField({ label: "Width", unit: "px", min: 1, get: function () { return el.width; }, set: function (v) { m.set({ width: v }); } });
      const hF = W.numberField({ label: "Height", unit: "px", min: 1, get: function () { return el.height; }, set: function (v) { m.set({ height: v }); } });
      const aF = W.numberField({ label: "Angle", unit: "°", min: -360, max: 360, get: function () { return el.angle || 0; }, set: function (v) { m.set({ angle: v }); } });
      const xF = W.numberField({
        label: "X",
        unit: "px",
        get: function () { return el.x + (fromCenter ? el.width / 2 : 0); },
        set: function (v) { m.set({ x: fromCenter ? v - el.width / 2 : v }); },
      });
      const yF = W.numberField({
        label: "Y",
        unit: "px",
        get: function () { return el.y + (fromCenter ? el.height / 2 : 0); },
        set: function (v) { m.set({ y: fromCenter ? v - el.height / 2 : v }); },
      });
      wF.set();
      hF.set();
      aF.set();
      xF.set();
      yF.set();

      const fromBtn = W.h(
        "button",
        {
          class: "sl-from mini-btn",
          type: "button",
          onclick: function () {
            W.menu(fromBtn, [
              { label: "Top left", checked: !fromCenter, run: function () { fromCenter = false; paint(); } },
              { label: "Center", checked: fromCenter, run: function () { fromCenter = true; paint(); } },
            ]);
          },
        },
        (fromCenter ? "Center" : "Top left") + " ▾"
      );

      const tr = W.slider({
        label: "Transparency",
        unit: "%",
        min: 0,
        max: 100,
        get: function () { return Math.round((1 - (el.opacity === undefined ? 1 : el.opacity)) * 100); },
        set: function (v) { m.set({ opacity: 1 - v / 100 }); },
      });
      tr.set();

      rootEl.appendChild(
        sec("size", "Size & Rotation", [
          W.h("div", { class: "sl-fo-grid" }, wF, hF),
          W.h("div", { class: "sl-fo-rot" }, aF, W.iconButton("90°↻", "Rotate clockwise 90°", function () { app.commands.rotateCw.run(); })),
        ])
      );
      rootEl.appendChild(
        sec("position", "Position", [
          W.h("div", { class: "sl-fo-row" }, W.h("span", {}, "From"), fromBtn),
          W.h("div", { class: "sl-fo-grid" }, xF, yF),
        ])
      );
      rootEl.appendChild(sec("adjust", "Adjustments", [tr]));
    }

    paint();
    return {
      el: rootEl,
      refresh: function () {
        if (!rootEl.contains(document.activeElement)) paint();
      },
    };
  }

  /** Menu-bar driven top navigation (File / Edit / View / Insert / Format / Slide / Arrange). */
  function menuBar(app) {
    const W = getWidgets();
    const C = app.commands;
    const menus = [
      ["File", [{ cmd: C.exportDesign }]],
      ["Edit", [{ cmd: C.undo }, { cmd: C.redo }, "-", { cmd: C.duplicate }, { cmd: C.deleteSelection }]],
      ["View", [{ cmd: C.zoomIn }, { cmd: C.zoomOut }, { cmd: C.zoom100 }, { cmd: C.zoomFit }]],
      ["Insert", [{ cmd: C.addRect }, { cmd: C.addCircle }, { cmd: C.addText }]],
      ["Format", [{ label: "More fonts…", run: function () { fontsDialog({ set: function (f) { if (app.selectedId) app.store.dispatch({ op: "set_text", id: app.selectedId, font_family: f }); } }); } }]],
      ["Slide", [{ label: "Change background…", run: function () { backgroundDialog(app); } }]],
      ["Arrange", [{ cmd: C.bringFront }, { cmd: C.bringForward }, { cmd: C.sendBackward }, { cmd: C.sendBack }, "-", { cmd: C.rotateCw }, { cmd: C.rotateCcw }]],
    ];
    const bar = W.h("nav", { class: "sl-menubar", role: "menubar", "aria-label": "Editor menu bar" });
    for (let i = 0; i < menus.length; i += 1) {
      (function (entry) {
        const btn = W.h(
          "button",
          {
            class: "sl-menu-trigger",
            type: "button",
            role: "menuitem",
            onclick: function () { W.menu(btn, entry[1], { cls: "sl-topmenu" }); },
          },
          entry[0]
        );
        bar.appendChild(btn);
      })(menus[i]);
    }
    return bar;
  }

  /** "Menus" search box: type part of a menu command name, Enter runs first match. */
  function menuSearch(app, getCommands) {
    const W = getWidgets();
    const input = W.h("input", {
      class: "sl-menusearch",
      placeholder: "Menus",
      spellcheck: "false",
      "aria-label": "Search the menus",
    });
    const box = W.h("label", { class: "sl-menusearchbox" }, input);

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
        found.map(function (c) {
          return { label: c.label, run: function () { input.value = ""; c.run(); } };
        }),
        { cls: "sl-menusearch-pop" }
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
    PALETTE_COLORS: PALETTE_COLORS,
    customColorDialog: customColorDialog,
    colorMenu: colorMenu,
    fontsDialog: fontsDialog,
    fontMenu: fontMenu,
    backgroundDialog: backgroundDialog,
    formatOptions: formatOptions,
    menuBar: menuBar,
    menuSearch: menuSearch,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  } else {
    root.DesignWorldSlides = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
