/* Studio layout editor module: floating color & font panels left of inspector, Hex/RGB/HSL/HSB, upward-flipping dropdowns. */
(function (root) {
  "use strict";

  function getWidgets() {
    if (root.DesignWorldWidgets) return root.DesignWorldWidgets;
    if (typeof require === "function") return require("../widgets.js");
    return null;
  }

  const SIDE = ".fg-right";
  const MODELS = ["Hex", "RGB", "HSL", "HSB"];
  const STYLES = [
    ["regular", "Regular", false, false],
    ["italic", "Italic", false, true],
    ["bold", "Bold", true, false],
    ["bolditalic", "Bold Italic", true, true],
  ];
  const SIZES = [10, 12, 14, 16, 20, 24, 32, 36, 40, 48, 64, 96, 128];

  let activeModel = "Hex";
  let fontFilter = "all";

  function rgbToHsl(r, g, b) {
    const W = getWidgets();
    return W.rgbToHsl(r, g, b);
  }

  function hslToRgb(h, s, l) {
    const W = getWidgets();
    return W.hslToRgb(h, s, l);
  }

  function convertModelToHex(model, parts) {
    const W = getWidgets();
    if (model === "Hex") {
      let s = String(parts || "").trim().replace(/^#?/, "#");
      if (/^#[0-9a-f]{3}$/i.test(s)) {
        s = "#" + s[1] + s[1] + s[2] + s[2] + s[3] + s[3];
      }
      return /^#[0-9a-f]{6}$/i.test(s) ? s.toLowerCase() : null;
    }
    if (!Array.isArray(parts) || parts.length < 3) return null;
    const nums = parts.map(Number);
    if (!nums.every(Number.isFinite)) return null;
    if (model === "RGB") {
      return W.rgbToHex(nums[0], nums[1], nums[2]);
    }
    if (model === "HSL") {
      const rgb = hslToRgb(W.clamp(nums[0], 0, 360) % 360, W.clamp(nums[1], 0, 100) / 100, W.clamp(nums[2], 0, 100) / 100);
      return W.rgbToHex(rgb[0], rgb[1], rgb[2]);
    }
    if (model === "HSB") {
      const rgb = W.hsvToRgb(W.clamp(nums[0], 0, 360) % 360, W.clamp(nums[1], 0, 100) / 100, W.clamp(nums[2], 0, 100) / 100);
      return W.rgbToHex(rgb[0], rgb[1], rgb[2]);
    }
    return null;
  }

  function hexToModelValues(model, hex) {
    const W = getWidgets();
    const rgb = W.hexToRgb(hex || "#000000");
    if (model === "RGB") return rgb.map(Math.round);
    if (model === "HSL") {
      const hsl = rgbToHsl(rgb[0], rgb[1], rgb[2]);
      return [Math.round(hsl[0]), Math.round(hsl[1] * 100), Math.round(hsl[2] * 100)];
    }
    if (model === "HSB") {
      const hsv = W.rgbToHsv(rgb[0], rgb[1], rgb[2]);
      return [Math.round(hsv[0]), Math.round(hsv[1] * 100), Math.round(hsv[2] * 100)];
    }
    return [W.rgbToHex(rgb[0], rgb[1], rgb[2]).slice(1).toUpperCase()];
  }

  /** Dropdown list inside a floating panel that flips upward when near viewport bottom edge. */
  function dropList(host, list) {
    host.appendChild(list);
    if (typeof list.getBoundingClientRect === "function" && typeof window !== "undefined") {
      const r = list.getBoundingClientRect();
      if (r.bottom > window.innerHeight - 8) {
        list.classList.add("flip-up");
        list.style.top = String(-r.height - 4 + 28) + "px";
      }
      if (r.bottom > window.innerHeight - 8 && list.getBoundingClientRect().top < 8) {
        list.style.top = String(8 - host.getBoundingClientRect().top) + "px";
      }
    }
    return list;
  }

  /** Floating colour panel opened to the left of the right inspector (.fg-right). */
  function openColorPanel(anchor, get, set, docColors) {
    const W = getWidgets();
    const initial = (get && get()) || "#000000";
    const initHsv = W.rgbToHsv.apply(null, W.hexToRgb(initial));
    let hue = initHsv[0];
    let sat = initHsv[1];
    let val = initHsv[2];

    function current() {
      const rgb = W.hsvToRgb(hue, sat, val);
      return W.rgbToHex(rgb[0], rgb[1], rgb[2]);
    }

    const svKnob = W.h("div", { class: "cp-sv-knob" });
    const sv = W.h("div", { class: "cp-sv fgc-sv" }, svKnob);
    const hueKnob = W.h("div", { class: "cp-hue-knob" });
    const hueBar = W.h("div", { class: "cp-hue fgc-hue" }, hueKnob);
    const modelBtn = W.h("button", { class: "fgc-model", type: "button", "aria-label": "Colour model" }, activeModel + " ▾");
    const fields = W.h("div", { class: "fgc-fields" });

    function pick(hex) {
      const hsv = W.rgbToHsv.apply(null, W.hexToRgb(hex));
      hue = hsv[0];
      sat = hsv[1];
      val = hsv[2];
      paint();
      if (typeof set === "function") set(hex.toLowerCase());
    }

    function paint() {
      sv.style.background =
        "linear-gradient(to top, #000000, transparent), linear-gradient(to right, #ffffff, hsl(" +
        String(Math.round(hue)) +
        ", 100%, 50%))";
      svKnob.style.left = String(sat * 100) + "%";
      svKnob.style.top = String((1 - val) * 100) + "%";
      hueKnob.style.left = String((hue / 360) * 100) + "%";
      const vals = hexToModelValues(activeModel, current());
      const inputs = fields.querySelectorAll("input");
      for (let i = 0; i < inputs.length; i += 1) {
        if (document.activeElement === inputs[i]) continue;
        inputs[i].value = String(vals[i] !== undefined ? vals[i] : "");
      }
    }

    function buildFields() {
      fields.textContent = "";
      modelBtn.textContent = activeModel + " ▾";
      if (activeModel === "Hex") {
        const hexInp = W.h("input", {
          class: "cp-hex num-input",
          spellcheck: "false",
          "aria-label": "Hex colour",
        });
        hexInp.addEventListener("keydown", function (ev) {
          if (ev.key !== "Escape") ev.stopPropagation();
          if (ev.key === "Enter") {
            const parsed = convertModelToHex("Hex", hexInp.value);
            if (parsed) pick(parsed);
            hexInp.select();
          }
        });
        hexInp.addEventListener("change", function () {
          const parsed = convertModelToHex("Hex", hexInp.value);
          if (parsed) pick(parsed);
        });
        fields.appendChild(hexInp);
      } else {
        const names = { RGB: ["R", "G", "B"], HSL: ["H", "S", "L"], HSB: ["H", "S", "B"] }[activeModel];
        for (let i = 0; i < names.length; i += 1) {
          const inp = W.h("input", {
            class: "num-input fgc-part",
            spellcheck: "false",
            "aria-label": activeModel + " " + names[i],
            dataset: { part: String(i) },
          });
          const commitParts = function () {
            const all = Array.prototype.slice.call(fields.querySelectorAll(".fgc-part")).map(function (x) {
              return parseFloat(x.value);
            });
            const hex = convertModelToHex(activeModel, all);
            if (hex) pick(hex);
          };
          inp.addEventListener("keydown", function (ev) {
            if (ev.key !== "Escape") ev.stopPropagation();
            if (ev.key === "Enter") {
              commitParts();
              inp.select();
            }
          });
          inp.addEventListener("change", commitParts);
          fields.appendChild(inp);
        }
      }
      paint();
    }

    const seenColors = [];
    const rawColors = Array.isArray(docColors) ? docColors : [];
    for (let i = 0; i < rawColors.length; i += 1) {
      const low = String(rawColors[i] || "").toLowerCase();
      if (low && seenColors.indexOf(low) < 0 && seenColors.length < 16) seenColors.push(low);
    }

    const valuesRow = W.h("div", { class: "fgc-values" }, modelBtn, fields);
    const pageSwatches = seenColors.length
      ? W.h(
          "div",
          { class: "fgc-page" },
          W.h("div", { class: "fgc-page-title" }, "On this page"),
          W.h(
            "div",
            { class: "fgc-swatches" },
            seenColors.map(function (c) {
              return W.h("button", {
                class: "cp-swatch fgc-swatch",
                type: "button",
                title: c.toUpperCase(),
                style: { background: c },
                onclick: function () {
                  pick(c);
                },
              });
            })
          )
        )
      : null;

    const body = W.h("div", { class: "fgc-body" }, sv, W.h("div", { class: "fgc-sliders" }, hueBar), valuesRow, pageSwatches);
    const panel = W.floatPanel("Custom", body, { cls: "fg-color-panel" });

    modelBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      const prev = panel.querySelector(".fgc-models");
      if (prev) prev.parentNode.removeChild(prev);
      const list = W.h(
        "div",
        { class: "fgc-models" },
        MODELS.map(function (mName) {
          return W.h(
            "button",
            {
              class: "menu-item " + (mName === activeModel ? "on" : ""),
              type: "button",
              dataset: { model: mName },
              onclick: function (e2) {
                e2.stopPropagation();
                activeModel = mName;
                if (list.parentNode) list.parentNode.removeChild(list);
                buildFields();
              },
            },
            W.h("span", { class: "mi-check" }, mName === activeModel ? "✓" : ""),
            W.h("span", { class: "mi-label" }, mName)
          );
        })
      );
      dropList(valuesRow, list);
    });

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
          if (typeof set === "function") set(current());
        }
        window.addEventListener("mousemove", move);
        window.addEventListener("mouseup", up);
      });
    }
    wireDrag(sv, function (x, y) { sat = x; val = 1 - y; });
    wireDrag(hueBar, function (x) { hue = x * 359.9; });

    buildFields();
    return W.popover(anchor, panel, { cls: "pop-color fg-float", beside: SIDE });
  }

  /** Floating font panel opened left of the right inspector (.fg-right) with search + filter dropdown. */
  function openFontPanel(anchor, get, set, docFonts) {
    const W = getWidgets();
    const families = W.getFontFamiliesSync();
    const cur = (get && get()) || "";
    const inFile = [];
    const rawFonts = Array.isArray(docFonts) ? docFonts : [];
    for (let i = 0; i < rawFonts.length; i += 1) {
      if (rawFonts[i] && inFile.indexOf(rawFonts[i]) < 0) inFile.push(rawFonts[i]);
    }

    const search = W.h("input", {
      class: "font-search fgf-search",
      placeholder: "Search fonts",
      spellcheck: "false",
      "aria-label": "Search fonts",
      value: cur,
    });
    const filterBtn = W.h("button", { class: "fgf-filter", type: "button", "aria-label": "Font filter" }, "");
    const filterRow = W.h("div", { class: "fgf-filterrow" }, filterBtn);
    const list = W.h("div", { class: "font-list fgf-list", role: "listbox" });

    function paint(initial) {
      const q = initial ? "" : search.value.trim().toLowerCase();
      filterBtn.hidden = Boolean(q);
      filterBtn.textContent = (fontFilter === "all" ? "All fonts" : "In this file") + " ▾";
      list.textContent = "";
      const pool = fontFilter === "file" ? inFile : families;
      const hits = pool.filter(function (f) {
        return f.toLowerCase().indexOf(q) >= 0;
      });
      for (let i = 0; i < hits.length; i += 1) {
        const fam = hits[i];
        const on = fam === cur;
        list.appendChild(
          W.h(
            "button",
            {
              class: "font-row " + (on ? "on" : ""),
              type: "button",
              role: "option",
              dataset: { family: fam },
              onclick: function () {
                if (typeof set === "function") set(fam);
                W.closePopover();
              },
            },
            W.h("span", { class: "fgf-check" }, on ? "✓" : ""),
            W.h("span", { class: "fgf-name", style: { fontFamily: fam } }, fam)
          )
        );
      }
      if (!hits.length) list.appendChild(W.h("div", { class: "fgf-empty" }, "No fonts found"));
    }

    const body = W.h(
      "div",
      { class: "font-pop fgf-body" },
      W.h("div", { class: "fgf-searchrow" }, search),
      filterRow,
      list
    );
    const panel = W.floatPanel("Fonts", body, { cls: "fg-font-panel" });

    filterBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      const prev = panel.querySelector(".fgf-filters");
      if (prev) prev.parentNode.removeChild(prev);
      const opts = W.h(
        "div",
        { class: "fgc-models fgf-filters" },
        [
          ["all", "All fonts"],
          ["file", "In this file"],
        ].map(function (pair) {
          return W.h(
            "button",
            {
              class: "menu-item " + (pair[0] === fontFilter ? "on" : ""),
              type: "button",
              dataset: { filter: pair[0] },
              onclick: function (e2) {
                e2.stopPropagation();
                fontFilter = pair[0];
                if (opts.parentNode) opts.parentNode.removeChild(opts);
                paint(true);
              },
            },
            W.h("span", { class: "mi-check" }, pair[0] === fontFilter ? "✓" : ""),
            W.h("span", { class: "mi-label" }, pair[1])
          );
        })
      );
      dropList(filterRow, opts);
    });

    search.addEventListener("input", function () { paint(false); });
    search.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape") ev.stopPropagation();
      if (ev.key === "Enter") {
        const first = list.querySelector(".font-row");
        if (first) first.click();
      }
    });
    paint(true);
    const pop = W.popover(anchor, panel, { cls: "pop-font fg-float", beside: SIDE });
    search.focus();
    search.select();
    return pop;
  }

  /** Studio typography section: font picker button, weight dropdown, size, line height %, letter spacing, Type settings. */
  function typography(app, m) {
    const W = getWidgets();
    const isText = function () {
      const els = m.els();
      return els.length === 1 && els[0].kind === "text";
    };

    const fontBtn = W.h(
      "button",
      {
        class: "fg-select fg-font-btn",
        type: "button",
        "aria-label": "Font family",
        onclick: function () {
          if (!isText()) return;
          openFontPanel(
            fontBtn,
            function () { return m.common("font_family", ["text"]); },
            function (f) { m.set({ font_family: f }, ["text"]); },
            m.docFonts()
          );
        },
      },
      "Inter ▾"
    );

    let styleLabel = "Regular";
    const weightBtn = W.h(
      "button",
      {
        class: "fg-select fg-weight",
        type: "button",
        "aria-label": "Font style",
        onclick: function () {
          if (!isText()) return;
          W.menu(
            weightBtn,
            STYLES.map(function (st) {
              return {
                label: st[1],
                checked: styleLabel === st[1],
                run: function () {
                  styleLabel = st[1];
                  weightBtn.textContent = styleLabel + " ▾";
                },
              };
            }),
            { cls: "fg-weights" }
          );
        },
      },
      "Regular ▾"
    );

    const sizeField = W.numberField({
      label: "Size",
      title: "Font size",
      name: "font_size",
      digits: 0,
      min: 6,
      max: 500,
      cls: "fg-size",
      get: function () { return isText() ? m.common("font_size", ["text"]) : undefined; },
      set: function (v) { m.set({ font_size: v }, ["text"]); },
    });

    const sizeCaret = W.iconButton("▾", "Font sizes", function () {
      if (!isText()) return;
      const cur = m.common("font_size", ["text"]);
      W.menu(
        sizeCaret,
        SIZES.map(function (n) {
          return {
            label: String(n),
            checked: n === cur,
            run: function () { m.set({ font_size: n }, ["text"]); },
          };
        }),
        { cls: "fg-sizes" }
      );
    }, { cls: "fg-size-caret" });

    const lineHField = W.numberField({
      label: "Line",
      title: "Line height",
      name: "line_height",
      min: 0.5,
      max: 5,
      cls: "fg-lh",
      get: function () { return isText() ? m.common("line_height", ["text"]) : undefined; },
      set: function (v) { m.set({ line_height: v }, ["text"]); },
      format: function (v) { return String(Math.round(v * 100)) + "%"; },
      parse: function (t) {
        const n = parseFloat(t);
        if (!Number.isFinite(n)) return NaN;
        return /%\s*$/.test(t) ? n / 100 : n;
      },
    });

    let letterPx = 0;
    const spacingField = W.numberField({
      label: "Track",
      title: "Letter spacing",
      name: "letter_spacing",
      min: -50,
      max: 200,
      cls: "fg-ls",
      get: function () { return isText() ? letterPx : undefined; },
      set: function (v) { letterPx = v; },
      format: function (v) { return Math.abs(v) < 1e-9 ? "0%" : W.fmt(v, 1) + "px"; },
      parse: function (t) { return parseFloat(t); },
    });

    let alignVal = "left";
    const alignSeg = W.segmented(
      [
        ["left", "L", "Align left"],
        ["center", "C", "Align center"],
        ["right", "R", "Align right"],
      ],
      function () { return alignVal; },
      function (v) { alignVal = v; }
    );

    const typeSettingsBtn = W.iconButton("⚙", "Type settings", function () {
      let deco = "none";
      let kase = "none";
      const body = W.h(
        "div",
        { class: "fgt-body" },
        W.h(
          "div",
          { class: "fgt-row" },
          W.h("span", {}, "Decoration"),
          W.segmented([["none", "—", "None"], ["underline", "U", "Underline"]], function () { return deco; }, function (v) { deco = v; })
        ),
        W.h(
          "div",
          { class: "fgt-row" },
          W.h("span", {}, "Case"),
          W.segmented([["none", "Aa", "As typed"], ["upper", "AA", "Uppercase"]], function () { return kase; }, function (v) { kase = v; })
        )
      );
      W.popover(typeSettingsBtn, W.floatPanel("Type settings", body, { cls: "fg-type-panel" }), {
        cls: "fg-float fg-typeset",
        beside: SIDE,
      });
    }, { cls: "fg-typeset-btn" });

    const el = W.h(
      "div",
      { class: "fg-typo" },
      fontBtn,
      W.h("div", { class: "insp-row" }, weightBtn, sizeField, sizeCaret),
      W.h("div", { class: "insp-row" }, lineHField, spacingField),
      W.h("div", { class: "insp-row" }, alignSeg, typeSettingsBtn)
    );

    return {
      el: el,
      refresh: function () {
        const ok = isText();
        fontBtn.disabled = !ok;
        weightBtn.disabled = !ok;
        fontBtn.textContent = (ok ? m.common("font_family", ["text"]) || "Inter" : "—") + " ▾";
        sizeField.set();
        lineHField.set();
        spacingField.set();
        alignSeg.set();
      },
    };
  }

  const exported = {
    SIDE: SIDE,
    MODELS: MODELS,
    rgbToHsl: rgbToHsl,
    hslToRgb: hslToRgb,
    convertModelToHex: convertModelToHex,
    hexToModelValues: hexToModelValues,
    dropList: dropList,
    openColorPanel: openColorPanel,
    openFontPanel: openFontPanel,
    typography: typography,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  } else {
    root.DesignWorldFigma = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
