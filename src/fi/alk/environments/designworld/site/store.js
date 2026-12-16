/* DesignWorld local state store: 12-operation reducer + undo/redo + serialized POST /api/design_save */
(function (root) {
  "use strict";

  const SCHEMA_VERSION = "alk.design-document.v1";
  const DEFAULT_LINE_HEIGHT = 1.2;

  function cloneDoc(doc) {
    return JSON.parse(JSON.stringify(doc));
  }

  function toFiniteNumber(val, fallback, fieldName) {
    if (val === undefined || val === null) {
      return fallback;
    }
    if (typeof val === "boolean" || (typeof val === "string" && val.trim() === "")) {
      throw new Error("Invalid non-finite number for " + String(fieldName || "field"));
    }
    const num = Number(val);
    if (!Number.isFinite(num)) {
      throw new Error("Invalid non-finite number for " + String(fieldName || "field"));
    }
    return num;
  }

  function measureTextBox(text, fontSize, fontFamily, lineHeight) {
    const lhVal = toFiniteNumber(lineHeight, DEFAULT_LINE_HEIGHT, "line_height");
    const lh = lhVal > 0 ? lhVal : DEFAULT_LINE_HEIGHT;
    const size = Math.max(6, toFiniteNumber(fontSize, 24, "font_size"));
    const lines = String(text || "").split("\n");
    let maxWidth = 0;
    let ctx = null;
    if (typeof document !== "undefined" && typeof document.createElement === "function") {
      try {
        const c = document.createElement("canvas");
        ctx = c.getContext ? c.getContext("2d") : null;
      } catch (_err) {
        ctx = null;
      }
    }
    if (ctx) {
      ctx.font = size + "px " + (fontFamily || "sans-serif");
      for (let i = 0; i < lines.length; i += 1) {
        const m = ctx.measureText(lines[i]);
        if (m && typeof m.width === "number" && m.width > maxWidth) {
          maxWidth = m.width;
        }
      }
    } else {
      for (let i = 0; i < lines.length; i += 1) {
        const est = lines[i].length * size * 0.6;
        if (est > maxWidth) {
          maxWidth = est;
        }
      }
    }
    return {
      width: Math.max(1, Math.round(maxWidth * 100) / 100),
      height: Math.max(1, Math.round(lines.length * size * lh * 100) / 100),
    };
  }

  function nextId(elements, explicitId) {
    if (explicitId && typeof explicitId === "string") {
      return explicitId;
    }
    let maxNum = 0;
    for (let i = 0; i < elements.length; i += 1) {
      const m = /^e(\d+)$/.exec(String(elements[i].id || ""));
      if (m) {
        const n = parseInt(m[1], 10);
        if (n > maxNum) maxNum = n;
      }
    }
    return "e" + String(maxNum + 1);
  }

  function findIndexById(elements, id) {
    for (let i = 0; i < elements.length; i += 1) {
      if (elements[i].id === id) return i;
    }
    return -1;
  }

  /**
   * Pure 12-operation reducer matching pack.py's apply_op:
   * 1. add_shape
   * 2. add_text
   * 3. add_image
   * 4. move
   * 5. resize
   * 6. rotate
   * 7. set_opacity
   * 8. set_fill
   * 9. set_text
   * 10. reorder
   * 11. delete
   * 12. set_background
   */
  function applyOp(doc, op) {
    const next = cloneDoc(doc);
    if (!Array.isArray(next.elements)) {
      next.elements = [];
    }
    const kind = String((op && op.op) || "");

    if (kind === "add_shape") {
      const id = nextId(next.elements, op.id);
      next.elements.push({
        id: id,
        kind: "shape",
        shape: String(op.shape || "rect"),
        x: toFiniteNumber(op.x, 0, "x"),
        y: toFiniteNumber(op.y, 0, "y"),
        width: Math.max(1, toFiniteNumber(op.width, 120, "width")),
        height: Math.max(1, toFiniteNumber(op.height, 80, "height")),
        angle: toFiniteNumber(op.angle, 0, "angle"),
        opacity: Math.max(0, Math.min(1, toFiniteNumber(op.opacity, 1, "opacity"))),
        fill: String(op.fill || "#3b82f6"),
        asset_id: "",
        text: "",
        font_family: "",
        font_size: 0,
      });
      return next;
    }

    if (kind === "add_text") {
      const id = nextId(next.elements, op.id);
      const textVal = String(op.text || "");
      const fontSize = Math.max(6, toFiniteNumber(op.font_size, 32, "font_size"));
      const fontFamily = String(op.font_family || "sans-serif");
      const box = measureTextBox(textVal, fontSize, fontFamily, op.line_height);
      next.elements.push({
        id: id,
        kind: "text",
        x: toFiniteNumber(op.x, 0, "x"),
        y: toFiniteNumber(op.y, 0, "y"),
        width:
          op.width !== undefined && op.width !== null
            ? Math.max(1, toFiniteNumber(op.width, box.width, "width"))
            : box.width,
        height:
          op.height !== undefined && op.height !== null
            ? Math.max(1, toFiniteNumber(op.height, box.height, "height"))
            : box.height,
        angle: toFiniteNumber(op.angle, 0, "angle"),
        opacity: Math.max(0, Math.min(1, toFiniteNumber(op.opacity, 1, "opacity"))),
        fill: String(op.fill || "#0f172a"),
        asset_id: "",
        text: textVal,
        font_family: fontFamily,
        font_size: fontSize,
      });
      return next;
    }

    if (kind === "add_image") {
      const id = nextId(next.elements, op.id);
      next.elements.push({
        id: id,
        kind: "image",
        x: toFiniteNumber(op.x, 0, "x"),
        y: toFiniteNumber(op.y, 0, "y"),
        width: Math.max(1, toFiniteNumber(op.width, 200, "width")),
        height: Math.max(1, toFiniteNumber(op.height, 200, "height")),
        angle: toFiniteNumber(op.angle, 0, "angle"),
        opacity: Math.max(0, Math.min(1, toFiniteNumber(op.opacity, 1, "opacity"))),
        fill: "",
        asset_id: String(op.asset_id || ""),
        text: "",
        font_family: "",
        font_size: 0,
      });
      return next;
    }

    if (kind === "move") {
      const idx = findIndexById(next.elements, op.id);
      if (idx >= 0) {
        const hasDx = op.dx !== undefined && op.dx !== null;
        const hasDy = op.dy !== undefined && op.dy !== null;
        if (hasDx || hasDy) {
          next.elements[idx].x =
            toFiniteNumber(next.elements[idx].x, 0, "x") + toFiniteNumber(op.dx, 0, "dx");
          next.elements[idx].y =
            toFiniteNumber(next.elements[idx].y, 0, "y") + toFiniteNumber(op.dy, 0, "dy");
        } else {
          if (op.x !== undefined && op.x !== null) {
            next.elements[idx].x = toFiniteNumber(op.x, 0, "x");
          }
          if (op.y !== undefined && op.y !== null) {
            next.elements[idx].y = toFiniteNumber(op.y, 0, "y");
          }
        }
      }
      return next;
    }

    if (kind === "resize") {
      const idx = findIndexById(next.elements, op.id);
      if (idx >= 0) {
        if (op.width !== undefined && op.width !== null) {
          next.elements[idx].width = Math.max(1, toFiniteNumber(op.width, 1, "width"));
        }
        if (op.height !== undefined && op.height !== null) {
          next.elements[idx].height = Math.max(1, toFiniteNumber(op.height, 1, "height"));
        }
      }
      return next;
    }

    if (kind === "rotate") {
      const idx = findIndexById(next.elements, op.id);
      if (idx >= 0) {
        next.elements[idx].angle = toFiniteNumber(op.angle, 0, "angle");
      }
      return next;
    }

    if (kind === "set_opacity") {
      const idx = findIndexById(next.elements, op.id);
      if (idx >= 0) {
        next.elements[idx].opacity = Math.max(
          0,
          Math.min(1, toFiniteNumber(op.opacity, 1, "opacity"))
        );
      }
      return next;
    }

    if (kind === "set_fill") {
      const idx = findIndexById(next.elements, op.id);
      if (idx >= 0) {
        next.elements[idx].fill = String(op.fill || "");
      }
      return next;
    }

    if (kind === "set_text") {
      const idx = findIndexById(next.elements, op.id);
      if (idx >= 0) {
        const el = next.elements[idx];
        if (op.text !== undefined && op.text !== null) el.text = String(op.text);
        if (op.font_size !== undefined && op.font_size !== null) {
          el.font_size = Math.max(6, toFiniteNumber(op.font_size, 24, "font_size"));
        }
        if (op.font_family !== undefined && op.font_family !== null) {
          el.font_family = String(op.font_family);
        }
        if (op.auto_box !== false && el.kind === "text") {
          const box = measureTextBox(el.text, el.font_size, el.font_family, op.line_height);
          el.width = box.width;
          el.height = box.height;
        }
      }
      return next;
    }

    if (kind === "reorder") {
      const idx = findIndexById(next.elements, op.id);
      if (idx >= 0) {
        const rawIdx = Math.trunc(toFiniteNumber(op.index, idx, "index"));
        const target = Math.max(0, Math.min(next.elements.length - 1, rawIdx));
        const item = next.elements.splice(idx, 1)[0];
        next.elements.splice(target, 0, item);
      }
      return next;
    }

    if (kind === "delete") {
      const idx = findIndexById(next.elements, op.id);
      if (idx >= 0) {
        next.elements.splice(idx, 1);
      }
      return next;
    }

    if (kind === "set_background") {
      next.background = String(op.background || "#ffffff");
      return next;
    }

    return next;
  }

  function createStore(options) {
    const fetchFn = (options && options.fetch) || (typeof fetch === "function" ? fetch.bind(root) : null);
    let task = null;
    let version = 0;
    let doc = {
      schema_version: SCHEMA_VERSION,
      source: { kind: "world_table", app: "figma", version: "1.0" },
      width: 1080,
      height: 1080,
      background: "#ffffff",
      elements: [],
      skipped: [],
    };
    let undoStack = [];
    let redoStack = [];
    let inFlight = false;
    let dirty = false;
    let listeners = [];

    function setPendingAttr(isPending) {
      if (typeof document !== "undefined" && document.documentElement) {
        document.documentElement.setAttribute("data-pending", isPending ? "1" : "0");
      }
    }

    function notify() {
      const state = {
        task: task,
        version: version,
        document: doc,
        pending: inFlight || dirty,
        canUndo: undoStack.length > 0,
        canRedo: redoStack.length > 0,
      };
      for (let i = 0; i < listeners.length; i += 1) {
        listeners[i](state);
      }
    }

    async function flushSave() {
      if (!fetchFn || !task || inFlight || !dirty) {
        setPendingAttr(inFlight || dirty);
        return;
      }
      inFlight = true;
      dirty = false;
      setPendingAttr(true);
      notify();
      const snapshot = cloneDoc(doc);
      try {
        const res = await fetchFn("/api/design_save", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            task_id: task.task_id,
            expected_version: version,
            document: snapshot,
          }),
        });
        if (res && res.ok) {
          const data = await res.json();
          if (data && typeof data.version === "number") {
            version = data.version;
          }
        }
      } catch (_err) {
        // Leave pending cleared after attempt; next edit retries.
      } finally {
        inFlight = false;
        if (dirty) {
          flushSave();
        } else {
          setPendingAttr(false);
          notify();
        }
      }
    }

    function commitDoc(nextDoc) {
      undoStack.push(cloneDoc(doc));
      if (undoStack.length > 100) undoStack.shift();
      redoStack = [];
      doc = nextDoc;
      dirty = true;
      setPendingAttr(true);
      notify();
      flushSave();
    }

    return {
      subscribe: function (fn) {
        listeners.push(fn);
        return function () {
          listeners = listeners.filter(function (f) {
            return f !== fn;
          });
        };
      },
      getState: function () {
        return {
          task: task,
          version: version,
          document: doc,
          pending: inFlight || dirty,
          canUndo: undoStack.length > 0,
          canRedo: redoStack.length > 0,
        };
      },
      load: async function (taskId) {
        if (!fetchFn) return null;
        setPendingAttr(true);
        try {
          const body = taskId ? { task_id: taskId } : {};
          const res = await fetchFn("/api/design_load", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          });
          if (!res || !res.ok) return null;
          const data = await res.json();
          task = data.task || null;
          version = typeof data.version === "number" ? data.version : 0;
          if (data.document) doc = data.document;
          undoStack = [];
          redoStack = [];
          dirty = false;
          return data;
        } finally {
          setPendingAttr(false);
          notify();
        }
      },
      dispatch: function (op) {
        commitDoc(applyOp(doc, op));
      },
      undo: function () {
        if (!undoStack.length) return;
        redoStack.push(cloneDoc(doc));
        doc = undoStack.pop();
        dirty = true;
        setPendingAttr(true);
        notify();
        flushSave();
      },
      redo: function () {
        if (!redoStack.length) return;
        undoStack.push(cloneDoc(doc));
        doc = redoStack.pop();
        dirty = true;
        setPendingAttr(true);
        notify();
        flushSave();
      },
    };
  }

  const exported = {
    SCHEMA_VERSION: SCHEMA_VERSION,
    applyOp: applyOp,
    measureTextBox: measureTextBox,
    createStore: createStore,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  } else {
    root.DesignWorldStore = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
