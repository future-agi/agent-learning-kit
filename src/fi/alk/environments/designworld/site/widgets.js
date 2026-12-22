/* DesignWorld shared UI widgets, color math, popovers, modals, and OFL font catalog loader. */
(function (root) {
  "use strict";

  const OFL_FONT_FAMILIES = [
    "Inter",
    "Source Serif 4",
    "JetBrains Mono",
    "Noto Sans",
  ];

  let cachedFonts = null;
  let activePopover = null;
  let activePopoverCleanup = null;

  function clamp(v, lo, hi) {
    return Math.min(hi, Math.max(lo, v));
  }

  function fmt(v, digits) {
    const d = typeof digits === "number" ? digits : 1;
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return "";
    const n = Number(v);
    if (d <= 0) return String(Math.round(n));
    return String(Number(n.toFixed(d)));
  }

  function hexToRgb(hex) {
    let s = String(hex || "#000000").trim().replace(/^#/, "");
    if (/^[0-9a-f]{3}$/i.test(s)) {
      s = s[0] + s[0] + s[1] + s[1] + s[2] + s[2];
    }
    if (!/^[0-9a-f]{6}([0-9a-f]{2})?$/i.test(s)) {
      return [0, 0, 0];
    }
    return [
      parseInt(s.slice(0, 2), 16),
      parseInt(s.slice(2, 4), 16),
      parseInt(s.slice(4, 6), 16),
    ];
  }

  function rgbToHex(r, g, b) {
    const hex2 = function (n) {
      const c = Math.round(clamp(Number(n) || 0, 0, 255));
      return (c < 16 ? "0" : "") + c.toString(16);
    };
    return "#" + hex2(r) + hex2(g) + hex2(b);
  }

  function rgbToHsv(r, g, b) {
    const rn = clamp(r, 0, 255) / 255;
    const gn = clamp(g, 0, 255) / 255;
    const bn = clamp(b, 0, 255) / 255;
    const max = Math.max(rn, gn, bn);
    const min = Math.min(rn, gn, bn);
    const d = max - min;
    let h = 0;
    if (d > 0) {
      if (max === rn) h = ((gn - bn) / d + (gn < bn ? 6 : 0)) * 60;
      else if (max === gn) h = ((bn - rn) / d + 2) * 60;
      else h = ((rn - gn) / d + 4) * 60;
    }
    const s = max === 0 ? 0 : d / max;
    return [h % 360, s, max];
  }

  function hsvToRgb(h, s, v) {
    const hn = ((h % 360) + 360) % 360;
    const sn = clamp(s, 0, 1);
    const vn = clamp(v, 0, 1);
    const c = vn * sn;
    const x = c * (1 - Math.abs(((hn / 60) % 2) - 1));
    const m = vn - c;
    let rgb;
    if (hn < 60) rgb = [c, x, 0];
    else if (hn < 120) rgb = [x, c, 0];
    else if (hn < 180) rgb = [0, c, x];
    else if (hn < 240) rgb = [0, x, c];
    else if (hn < 300) rgb = [x, 0, c];
    else rgb = [c, 0, x];
    return [
      Math.round((rgb[0] + m) * 255),
      Math.round((rgb[1] + m) * 255),
      Math.round((rgb[2] + m) * 255),
    ];
  }

  function rgbToHsl(r, g, b) {
    const rn = clamp(r, 0, 255) / 255;
    const gn = clamp(g, 0, 255) / 255;
    const bn = clamp(b, 0, 255) / 255;
    const max = Math.max(rn, gn, bn);
    const min = Math.min(rn, gn, bn);
    const l = (max + min) / 2;
    const d = max - min;
    const s = d === 0 ? 0 : d / (1 - Math.abs(2 * l - 1));
    const hsv = rgbToHsv(r, g, b);
    return [hsv[0], s, l];
  }

  function hslToRgb(h, s, l) {
    const hn = ((h % 360) + 360) % 360;
    const sn = clamp(s, 0, 1);
    const ln = clamp(l, 0, 1);
    const c = (1 - Math.abs(2 * ln - 1)) * sn;
    const x = c * (1 - Math.abs(((hn / 60) % 2) - 1));
    const m = ln - c / 2;
    let rgb;
    if (hn < 60) rgb = [c, x, 0];
    else if (hn < 120) rgb = [x, c, 0];
    else if (hn < 180) rgb = [0, c, x];
    else if (hn < 240) rgb = [0, x, c];
    else if (hn < 300) rgb = [x, 0, c];
    else rgb = [c, 0, x];
    return [
      Math.round((rgb[0] + m) * 255),
      Math.round((rgb[1] + m) * 255),
      Math.round((rgb[2] + m) * 255),
    ];
  }

  function h(tag, attrs) {
    const node = document.createElement(tag);
    if (attrs && typeof attrs === "object") {
      const keys = Object.keys(attrs);
      for (let i = 0; i < keys.length; i += 1) {
        const k = keys[i];
        const v = attrs[k];
        if (v === undefined || v === null || v === false) continue;
        if (k === "class") {
          node.className = String(v);
        } else if (k === "style" && typeof v === "object") {
          const skeys = Object.keys(v);
          for (let j = 0; j < skeys.length; j += 1) {
            node.style[skeys[j]] = v[skeys[j]];
          }
        } else if (k === "dataset" && typeof v === "object") {
          const dkeys = Object.keys(v);
          for (let j = 0; j < dkeys.length; j += 1) {
            if (v[dkeys[j]] !== undefined && v[dkeys[j]] !== null) {
              node.dataset[dkeys[j]] = String(v[dkeys[j]]);
            }
          }
        } else if (k.indexOf("on") === 0 && typeof v === "function") {
          node.addEventListener(k.slice(2).toLowerCase(), v);
        } else if (k === "checked" || k === "disabled" || k === "hidden" || k === "value") {
          node[k] = v;
        } else {
          node.setAttribute(k, v === true ? "" : String(v));
        }
      }
    }
    for (let i = 2; i < arguments.length; i += 1) {
      const child = arguments[i];
      if (child === null || child === undefined || child === false) continue;
      if (Array.isArray(child)) {
        for (let j = 0; j < child.length; j += 1) {
          const item = child[j];
          if (item === null || item === undefined || item === false) continue;
          node.appendChild(
            typeof item === "string" || typeof item === "number"
              ? document.createTextNode(String(item))
              : item
          );
        }
      } else {
        node.appendChild(
          typeof child === "string" || typeof child === "number"
            ? document.createTextNode(String(child))
            : child
        );
      }
    }
    return node;
  }

  function closePopover() {
    if (activePopoverCleanup) {
      activePopoverCleanup();
      activePopoverCleanup = null;
    }
    if (activePopover && activePopover.parentNode) {
      activePopover.parentNode.removeChild(activePopover);
    }
    activePopover = null;
  }

  function popoverOpen() {
    return Boolean(activePopover && activePopover.isConnected);
  }

  function popover(anchor, content, opts) {
    closePopover();
    const o = opts || {};
    const pop = h("div", { class: "dw-popover " + (o.cls || ""), role: "dialog" }, content);
    document.body.appendChild(pop);

    if (anchor && typeof anchor.getBoundingClientRect === "function") {
      const aRect = anchor.getBoundingClientRect();
      const pRect = pop.getBoundingClientRect();
      let left = aRect.left;
      let top = aRect.bottom + 6;
      if (o.beside) {
        const host = document.querySelector(o.beside);
        const hRect = host ? host.getBoundingClientRect() : aRect;
        left = Math.max(8, hRect.left - pRect.width - 10);
        top = clamp(aRect.top, 8, Math.max(8, window.innerHeight - pRect.height - 8));
      } else {
        if (o.align === "end") {
          left = aRect.right - pRect.width;
        }
        if (left + pRect.width > window.innerWidth - 8) {
          left = Math.max(8, window.innerWidth - pRect.width - 8);
        }
        if (top + pRect.height > window.innerHeight - 8) {
          top = Math.max(8, aRect.top - pRect.height - 6);
        }
      }
      pop.style.left = String(Math.round(Math.max(8, left))) + "px";
      pop.style.top = String(Math.round(Math.max(8, top))) + "px";
    }

    const onDown = function (ev) {
      if (pop.contains(ev.target)) return;
      if (anchor && anchor.contains && anchor.contains(ev.target)) return;
      closePopover();
    };
    const onKey = function (ev) {
      if (ev.key === "Escape") closePopover();
    };
    setTimeout(function () {
      document.addEventListener("mousedown", onDown, true);
      document.addEventListener("keydown", onKey, true);
    }, 0);
    activePopover = pop;
    activePopoverCleanup = function () {
      document.removeEventListener("mousedown", onDown, true);
      document.removeEventListener("keydown", onKey, true);
    };
    return pop;
  }

  function floatPanel(title, body, opts) {
    const o = opts || {};
    const closeBtn = h(
      "button",
      { class: "float-close", type: "button", "aria-label": "Close", onclick: closePopover },
      "×"
    );
    const head = h(
      "div",
      { class: "float-head" },
      h("span", { class: "float-title" }, title || ""),
      closeBtn
    );
    return h("div", { class: "float-panel " + (o.cls || "") }, head, body);
  }

  function modal(title, body, opts) {
    const o = opts || {};
    const back = h("div", { class: "dw-modal-back", role: "presentation" });
    const actions = Array.isArray(o.actions) ? o.actions : [{ label: "Close" }];
    let closed = false;
    function close() {
      if (closed) return;
      closed = true;
      if (back.parentNode) back.parentNode.removeChild(back);
      if (typeof o.onClose === "function") o.onClose();
    }
    const foot = h(
      "div",
      { class: "dw-modal-foot" },
      actions.map(function (act) {
        return h(
          "button",
          {
            class: "btn " + (act.primary ? "btn-primary" : ""),
            type: "button",
            onclick: function () {
              const keep = typeof act.run === "function" ? act.run() : false;
              if (keep !== true) close();
            },
          },
          act.label
        );
      })
    );
    const closeX = h(
      "button",
      { class: "dw-modal-x", type: "button", "aria-label": "Close", onclick: close },
      "×"
    );
    const dlg = h(
      "div",
      { class: "dw-modal " + (o.cls || ""), role: "dialog", "aria-label": title },
      h("div", { class: "dw-modal-head" }, h("span", { class: "dw-modal-title" }, title), closeX),
      h("div", { class: "dw-modal-body" }, body),
      foot
    );
    back.appendChild(dlg);
    back.addEventListener("mousedown", function (ev) {
      if (ev.target === back) close();
    });
    document.body.appendChild(back);
    return { el: dlg, back: back, close: close };
  }

  function menu(anchor, items, opts) {
    const o = opts || {};
    const wrap = h("div", { class: "dw-menu " + (o.cls || ""), role: "menu" });
    for (let i = 0; i < items.length; i += 1) {
      const item = items[i];
      if (!item) continue;
      if (item === "-") {
        wrap.appendChild(h("div", { class: "menu-sep" }));
      } else if (item.header) {
        wrap.appendChild(h("div", { class: "menu-header" }, item.header));
      } else {
        const label = item.cmd ? item.cmd.label : item.label;
        const disabled = item.cmd && item.cmd.enabled ? !item.cmd.enabled() : Boolean(item.disabled);
        const btn = h(
          "button",
          {
            class: "menu-item " + (item.on ? "on" : ""),
            type: "button",
            role: "menuitem",
            disabled: disabled,
            onclick: function () {
              closePopover();
              if (item.cmd && typeof item.cmd.run === "function") item.cmd.run();
              else if (typeof item.run === "function") item.run();
            },
          },
          h("span", { class: "mi-check" }, item.checked || item.icon === "check" ? "✓" : ""),
          h("span", { class: "mi-label" }, label || ""),
          item.shortcut ? h("span", { class: "mi-kbd" }, item.shortcut) : null
        );
        wrap.appendChild(btn);
      }
    }
    return popover(anchor, wrap, { cls: "pop-menu " + (o.cls || ""), align: o.align });
  }

  function numberField(opts) {
    const o = opts || {};
    const input = h("input", {
      class: "num-input",
      type: "text",
      spellcheck: "false",
      "aria-label": o.title || o.label || o.name || "Number",
      dataset: o.name ? { field: o.name } : undefined,
    });
    const wrap = h(
      "label",
      { class: "num-field " + (o.cls || ""), title: o.title || o.label || "" },
      o.label ? h("span", { class: "num-label" }, o.label) : null,
      input,
      o.unit ? h("span", { class: "num-unit" }, o.unit) : null
    );
    const digits = typeof o.digits === "number" ? o.digits : 1;
    function commit() {
      const raw = input.value.trim();
      const parsed = typeof o.parse === "function" ? o.parse(raw) : parseFloat(raw);
      if (!Number.isFinite(parsed)) {
        wrap.set();
        return;
      }
      const lo = typeof o.min === "number" ? o.min : -1e6;
      const hi = typeof o.max === "number" ? o.max : 1e6;
      const clamped = clamp(parsed, lo, hi);
      if (typeof o.set === "function") o.set(clamped);
    }
    input.addEventListener("change", commit);
    input.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape") ev.stopPropagation();
      if (ev.key === "Enter") {
        ev.preventDefault();
        commit();
        input.blur();
      } else if (ev.key === "Escape") {
        wrap.set();
        input.blur();
      }
    });
    wrap.input = input;
    wrap.set = function () {
      if (document.activeElement === input) return;
      const v = typeof o.get === "function" ? o.get() : undefined;
      if (v === undefined || v === null) {
        input.value = "";
        input.disabled = v === undefined;
      } else {
        input.disabled = false;
        input.value = typeof o.format === "function" ? o.format(v) : fmt(v, digits);
      }
    };
    return wrap;
  }

  function slider(opts) {
    const o = opts || {};
    const range = h("input", {
      type: "range",
      class: "dw-range",
      min: String(o.min !== undefined ? o.min : 0),
      max: String(o.max !== undefined ? o.max : 100),
      step: String(o.step !== undefined ? o.step : 1),
      "aria-label": o.label || o.name || "Slider",
    });
    const out = h("span", { class: "dw-range-val" }, "");
    const wrap = h(
      "label",
      { class: "dw-slider " + (o.cls || "") },
      o.label ? h("span", { class: "dw-slider-label" }, o.label) : null,
      range,
      out
    );
    range.addEventListener("input", function () {
      out.textContent = range.value + (o.unit || "");
    });
    range.addEventListener("change", function () {
      if (typeof o.set === "function") o.set(Number(range.value));
    });
    wrap.set = function () {
      const v = typeof o.get === "function" ? o.get() : 0;
      if (v === undefined || v === null) {
        range.disabled = true;
        out.textContent = "";
      } else {
        range.disabled = false;
        range.value = String(Math.round(v));
        out.textContent = String(Math.round(v)) + (o.unit || "");
      }
    };
    return wrap;
  }

  function segmented(options, get, set) {
    const wrap = h("div", { class: "segmented", role: "group" });
    const btns = options.map(function (opt) {
      const b = h(
        "button",
        {
          class: "seg-btn",
          type: "button",
          title: opt[2] || opt[1],
          "aria-label": opt[2] || opt[1],
          dataset: { value: opt[0] },
          onclick: function () {
            set(opt[0]);
            wrap.set();
          },
        },
        opt[1]
      );
      wrap.appendChild(b);
      return b;
    });
    wrap.set = function () {
      const cur = get();
      for (let i = 0; i < btns.length; i += 1) {
        btns[i].classList.toggle("on", btns[i].dataset.value === cur);
      }
    };
    return wrap;
  }

  function iconButton(symbol, title, onclick, opts) {
    const o = opts || {};
    return h(
      "button",
      {
        class: "icon-btn " + (o.cls || ""),
        type: "button",
        title: title,
        "aria-label": title,
        onclick: onclick,
      },
      symbol
    );
  }

  function toast(message) {
    if (typeof document === "undefined" || !document.body) return;
    const node = h("div", { class: "dw-toast", role: "status" }, String(message || ""));
    document.body.appendChild(node);
    setTimeout(function () {
      if (node.parentNode) node.parentNode.removeChild(node);
    }, 2200);
  }

  async function loadFontCatalog() {
    if (cachedFonts) return cachedFonts;
    const fallback = OFL_FONT_FAMILIES.map(function (fam) {
      return {
        family: fam,
        license: "OFL-1.1",
        styles: ["regular", "italic", "bold", "bolditalic"],
      };
    });
    if (typeof fetch !== "function") {
      cachedFonts = fallback;
      return cachedFonts;
    }
    try {
      const res = await fetch("/fonts.json");
      if (res && res.ok) {
        const data = await res.json();
        if (data && Array.isArray(data.families) && data.families.length) {
          cachedFonts = data.families;
          return cachedFonts;
        }
      }
    } catch (_err) {
      // Offline fallback uses the same 4 OFL-1.1 font families.
    }
    cachedFonts = fallback;
    return cachedFonts;
  }

  function getFontFamiliesSync() {
    if (cachedFonts && cachedFonts.length) {
      return cachedFonts.map(function (f) {
        return f.family;
      });
    }
    return OFL_FONT_FAMILIES.slice();
  }

  const exported = {
    OFL_FONT_FAMILIES: OFL_FONT_FAMILIES,
    clamp: clamp,
    fmt: fmt,
    hexToRgb: hexToRgb,
    rgbToHex: rgbToHex,
    rgbToHsv: rgbToHsv,
    hsvToRgb: hsvToRgb,
    rgbToHsl: rgbToHsl,
    hslToRgb: hslToRgb,
    h: h,
    popover: popover,
    closePopover: closePopover,
    popoverOpen: popoverOpen,
    floatPanel: floatPanel,
    modal: modal,
    menu: menu,
    numberField: numberField,
    slider: slider,
    segmented: segmented,
    iconButton: iconButton,
    toast: toast,
    loadFontCatalog: loadFontCatalog,
    getFontFamiliesSync: getFontFamiliesSync,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  } else {
    root.DesignWorldWidgets = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
