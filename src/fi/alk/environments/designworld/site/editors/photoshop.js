/* Pixel layout editor module: single modal Color Picker with 2-D field, vertical hue strip, live CIE Lab (D65) & CMYK round-tripping, Enter = OK. */
(function (root) {
  "use strict";

  function getWidgets() {
    if (root.DesignWorldWidgets) return root.DesignWorldWidgets;
    if (typeof require === "function") return require("../widgets.js");
    return null;
  }

  function srgbToLinear(c) {
    const n = c / 255;
    return n <= 0.04045 ? n / 12.92 : Math.pow((n + 0.055) / 1.055, 2.4);
  }

  function linearToSrgb(c) {
    return 255 * (c <= 0.0031308 ? 12.92 * c : 1.055 * Math.pow(Math.max(0, c), 1 / 2.4) - 0.055);
  }

  /** Convert sRGB (0..255) to CIE Lab (D65). */
  function rgbToLab(r, g, b) {
    const R = srgbToLinear(r);
    const G = srgbToLinear(g);
    const B = srgbToLinear(b);
    const f = function (t) {
      return t > 216 / 24389 ? Math.cbrt(t) : ((24389 / 27) * t + 16) / 116;
    };
    const x = f((0.4124 * R + 0.3576 * G + 0.1805 * B) / 0.95047);
    const y = f(0.2126 * R + 0.7152 * G + 0.0722 * B);
    const z = f((0.0193 * R + 0.1192 * G + 0.9505 * B) / 1.08883);
    return [116 * y - 16, 500 * (x - y), 200 * (y - z)];
  }

  /** Convert CIE Lab (D65) to sRGB (0..255). */
  function labToRgb(L, a, b) {
    const W = getWidgets();
    const fy = (L + 16) / 116;
    const fx = fy + a / 500;
    const fz = fy - b / 200;
    const inv = function (t) {
      return t * t * t > 216 / 24389 ? t * t * t : (116 * t - 16) / (24389 / 27);
    };
    const X = inv(fx) * 0.95047;
    const Y = inv(fy);
    const Z = inv(fz) * 1.08883;
    const r = 3.2406 * X - 1.5372 * Y - 0.4986 * Z;
    const g = -0.9689 * X + 1.8758 * Y + 0.0415 * Z;
    const bl = 0.0557 * X - 0.2040 * Y + 1.0570 * Z;
    return [
      Math.round(W.clamp(linearToSrgb(r), 0, 255)),
      Math.round(W.clamp(linearToSrgb(g), 0, 255)),
      Math.round(W.clamp(linearToSrgb(bl), 0, 255)),
    ];
  }

  /** Convert sRGB (0..255) to CMYK (0..100). */
  function rgbToCmyk(r, g, b) {
    const k = 1 - Math.max(r, g, b) / 255;
    if (k >= 1) return [0, 0, 0, 100];
    return [
      ((1 - r / 255 - k) / (1 - k)) * 100,
      ((1 - g / 255 - k) / (1 - k)) * 100,
      ((1 - b / 255 - k) / (1 - k)) * 100,
      k * 100,
    ];
  }

  /** Convert CMYK (0..100) to sRGB (0..255). */
  function cmykToRgb(c, m, y, k) {
    const W = getWidgets();
    const cn = W.clamp(c, 0, 100) / 100;
    const mn = W.clamp(m, 0, 100) / 100;
    const yn = W.clamp(y, 0, 100) / 100;
    const kn = W.clamp(k, 0, 100) / 100;
    return [
      Math.round(255 * (1 - cn) * (1 - kn)),
      Math.round(255 * (1 - mn) * (1 - kn)),
      Math.round(255 * (1 - yn) * (1 - kn)),
    ];
  }

  /** Single modal Color Picker: 2-D field + vertical hue strip, new/current, OK/Cancel/Add to Swatches, HSB/RGB/Lab/CMYK/#, Enter = OK. */
  function openColorDialog(anchor, opts) {
    const W = getWidgets();
    const o = opts || {};
    const initial = String((o.get && o.get()) || "#000000").slice(0, 7);
    const initHsv = W.rgbToHsv.apply(null, W.hexToRgb(initial));
    let hue = initHsv[0];
    let sat = initHsv[1];
    let val = initHsv[2];

    function current() {
      const rgb = W.hsvToRgb(hue, sat, val);
      return W.rgbToHex(rgb[0], rgb[1], rgb[2]);
    }

    const fieldKnob = W.h("div", { class: "pcp-knob" });
    const field = W.h("div", { class: "pcp-field" }, fieldKnob);
    const stripArrow = W.h("div", { class: "pcp-arrow" });
    const strip = W.h("div", { class: "pcp-strip" }, stripArrow);
    const nowSw = W.h("div", { class: "pcp-new", title: "new" });
    const wasSw = W.h("div", { class: "pcp-cur", title: "current", style: { background: initial } });
    const inputs = {};

    function numField(key, label, unit) {
      const inp = W.h("input", {
        class: "num-input pcp-in",
        spellcheck: "false",
        "aria-label": label,
        dataset: { key: key },
      });
      inputs[key] = inp;
      return W.h(
        "label",
        { class: "pcp-f" },
        W.h("span", { class: "pcp-l" }, label + ":"),
        inp,
        W.h("span", { class: "pcp-u" }, unit || "")
      );
    }

    const hexInp = W.h("input", {
      class: "cp-hex num-input pcp-hex",
      spellcheck: "false",
      "aria-label": "Hex colour",
    });

    function paint(skip) {
      const c = current();
      const rgb = W.hexToRgb(c);
      field.style.background =
        "linear-gradient(to top, #000000, transparent), linear-gradient(to right, #ffffff, hsl(" +
        String(Math.round(hue)) +
        ", 100%, 50%))";
      fieldKnob.style.left = String(sat * 100) + "%";
      fieldKnob.style.top = String((1 - val) * 100) + "%";
      stripArrow.style.top = String((1 - hue / 360) * 100) + "%";
      nowSw.style.background = c;

      const lab = rgbToLab(rgb[0], rgb[1], rgb[2]);
      const cmyk = rgbToCmyk(rgb[0], rgb[1], rgb[2]);
      const vals = {
        H: hue,
        S: sat * 100,
        Bv: val * 100,
        R: rgb[0],
        G: rgb[1],
        Bb: rgb[2],
        L: lab[0],
        a: lab[1],
        bb: lab[2],
        C: cmyk[0],
        M: cmyk[1],
        Y: cmyk[2],
        K: cmyk[3],
      };
      const keys = Object.keys(inputs);
      for (let i = 0; i < keys.length; i += 1) {
        const k = keys[i];
        if (k !== skip && document.activeElement !== inputs[k]) {
          inputs[k].value = String(Math.round(vals[k]));
        }
      }
      if (skip !== "hex" && document.activeElement !== hexInp) {
        hexInp.value = c.slice(1);
      }
    }

    function setFromRgb(r, g, b) {
      const hsv = W.rgbToHsv(W.clamp(r, 0, 255), W.clamp(g, 0, 255), W.clamp(b, 0, 255));
      hue = hsv[0];
      sat = hsv[1];
      val = hsv[2];
    }

    function readField(key) {
      const v = function (k) { return parseFloat(inputs[k].value) || 0; };
      if (key === "H" || key === "S" || key === "Bv") {
        hue = W.clamp(v("H"), 0, 360) % 360;
        sat = W.clamp(v("S"), 0, 100) / 100;
        val = W.clamp(v("Bv"), 0, 100) / 100;
      } else if (key === "R" || key === "G" || key === "Bb") {
        setFromRgb(v("R"), v("G"), v("Bb"));
      } else if (key === "L" || key === "a" || key === "bb") {
        const rgb = labToRgb(W.clamp(v("L"), 0, 100), W.clamp(v("a"), -128, 127), W.clamp(v("bb"), -128, 127));
        setFromRgb(rgb[0], rgb[1], rgb[2]);
      } else {
        const rgb = cmykToRgb(v("C"), v("M"), v("Y"), v("K"));
        setFromRgb(rgb[0], rgb[1], rgb[2]);
      }
      paint(key);
    }

    function readHex() {
      let t = hexInp.value.trim().replace(/^#/, "");
      if (/^[0-9a-f]{3}$/i.test(t)) t = t[0] + t[0] + t[1] + t[1] + t[2] + t[2];
      if (/^[0-9a-f]{6}$/i.test(t)) {
        const rgb = W.hexToRgb("#" + t);
        setFromRgb(rgb[0], rgb[1], rgb[2]);
        paint("hex");
        return true;
      }
      return false;
    }

    let dlg = null;
    function done(apply) {
      if (dlg) dlg.close();
      if (apply && typeof o.set === "function") o.set(current());
    }

    function onKey(reader) {
      return function (ev) {
        if (ev.key !== "Escape") ev.stopPropagation();
        if (ev.key === "Enter") {
          ev.preventDefault();
          reader();
          done(true);
        } else if (ev.key === "Tab") {
          reader();
        }
      };
    }

    const okBtn = W.h("button", { class: "btn btn-primary pcp-ok", type: "button", onclick: function () { done(true); } }, "OK");
    const cancelBtn = W.h("button", { class: "btn pcp-cancel", type: "button", onclick: function () { done(false); } }, "Cancel");
    const addBtn =
      typeof o.addSwatch === "function"
        ? W.h("button", { class: "btn pcp-add", type: "button", onclick: function () { o.addSwatch(current()); } }, "Add to Swatches")
        : null;

    const body = W.h(
      "div",
      { class: "pcp" },
      W.h(
        "div",
        { class: "pcp-main" },
        field,
        strip,
        W.h(
          "div",
          { class: "pcp-side" },
          W.h(
            "div",
            { class: "pcp-top" },
            W.h(
              "div",
              { class: "pcp-swatch" },
              W.h("div", { class: "pcp-cap" }, "new"),
              nowSw,
              wasSw,
              W.h("div", { class: "pcp-cap" }, "current")
            ),
            W.h("div", { class: "pcp-btns" }, okBtn, cancelBtn, addBtn)
          ),
          W.h(
            "div",
            { class: "pcp-grid" },
            W.h(
              "div",
              { class: "pcp-col" },
              numField("H", "H", "°"),
              numField("S", "S", "%"),
              numField("Bv", "B", "%"),
              W.h("div", { class: "pcp-gap" }),
              numField("R", "R", ""),
              numField("G", "G", ""),
              numField("Bb", "B", "")
            ),
            W.h(
              "div",
              { class: "pcp-col" },
              numField("L", "L", ""),
              numField("a", "a", ""),
              numField("bb", "b", ""),
              W.h("div", { class: "pcp-gap" }),
              numField("C", "C", "%"),
              numField("M", "M", "%"),
              numField("Y", "Y", "%"),
              numField("K", "K", "%")
            )
          ),
          W.h("label", { class: "pcp-f pcp-hexrow" }, W.h("span", { class: "pcp-l" }, "#"), hexInp)
        )
      )
    );

    const inputKeys = Object.keys(inputs);
    for (let i = 0; i < inputKeys.length; i += 1) {
      const k = inputKeys[i];
      inputs[k].addEventListener("keydown", onKey(function () { readField(k); }));
      inputs[k].addEventListener("change", function () { readField(k); });
    }
    hexInp.addEventListener("keydown", onKey(readHex));
    hexInp.addEventListener("change", readHex);
    wasSw.addEventListener("click", function () {
      const rgb = W.hexToRgb(initial);
      setFromRgb(rgb[0], rgb[1], rgb[2]);
      paint();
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
        }
        window.addEventListener("mousemove", move);
        window.addEventListener("mouseup", up);
      });
    }
    wireDrag(field, function (x, y) { sat = x; val = 1 - y; });
    wireDrag(strip, function (_x, y) { hue = (1 - y) * 359.9; });

    paint();
    dlg = W.modal(o.title || "Color Picker", body, { cls: "ps-colordialog", actions: [] });
    hexInp.focus();
    hexInp.select();
    return dlg;
  }

  function swatchesPanel(app, m) {
    const W = getWidgets();
    const swatches = [
      "#000000", "#ffffff", "#5b8def", "#ef4444", "#f59e0b", "#10b981", "#6366f1", "#ec4899",
    ];
    const grid = W.h("div", { class: "ps-swatches-grid" });

    function paint() {
      grid.textContent = "";
      for (let i = 0; i < swatches.length; i += 1) {
        const c = swatches[i];
        grid.appendChild(
          W.h("button", {
            class: "ps-swatch",
            type: "button",
            title: c.toUpperCase(),
            style: { background: c },
            onclick: function () {
              if (m.els().length) m.set({ fill: c });
              else app.store.dispatch({ op: "set_background", background: c });
            },
          })
        );
      }
    }

    function addSwatch(c) {
      const low = String(c || "").toLowerCase();
      if (low && swatches.indexOf(low) < 0) {
        swatches.push(low);
        paint();
      }
    }

    paint();
    const el = W.h("section", { class: "panel-section ps-swatches" }, W.h("h2", { class: "panel-heading" }, "Swatches"), grid);
    return { el: el, addSwatch: addSwatch, refresh: paint };
  }

  const exported = {
    rgbToLab: rgbToLab,
    labToRgb: labToRgb,
    rgbToCmyk: rgbToCmyk,
    cmykToRgb: cmykToRgb,
    openColorDialog: openColorDialog,
    swatchesPanel: swatchesPanel,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  } else {
    root.DesignWorldPhotoshop = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
