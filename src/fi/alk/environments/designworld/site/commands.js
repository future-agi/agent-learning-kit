/* DesignWorld unified command registry and keyboard chord helper across all six editors. */
(function (root) {
  "use strict";

  function eventChord(ev) {
    const parts = [];
    if (ev.ctrlKey || ev.metaKey) parts.push("Mod");
    if (ev.shiftKey) parts.push("Shift");
    if (ev.altKey) parts.push("Alt");
    const key = ev.key && ev.key.length === 1 ? ev.key.toUpperCase() : ev.key;
    if (key && key !== "Control" && key !== "Meta" && key !== "Shift" && key !== "Alt") {
      parts.push(key);
    }
    return parts.join("+");
  }

  function createCommands(app) {
    function getSelected() {
      const els = app.store.getState().document.elements || [];
      return (
        els.find(function (e) {
          return e.id === app.selectedId;
        }) || null
      );
    }

    function defaultFill() {
      return (app.skin && app.skin.fill) || "#3b82f6";
    }

    const cmds = {
      undo: {
        id: "undo",
        label: "Undo",
        shortcut: "Ctrl+Z",
        enabled: function () {
          return app.store.getState().canUndo;
        },
        run: function () {
          app.store.undo();
        },
      },
      redo: {
        id: "redo",
        label: "Redo",
        shortcut: "Ctrl+Shift+Z",
        enabled: function () {
          return app.store.getState().canRedo;
        },
        run: function () {
          app.store.redo();
        },
      },
      deleteSelection: {
        id: "deleteSelection",
        label: "Delete selection",
        shortcut: "Del",
        enabled: function () {
          return Boolean(app.selectedId);
        },
        run: function () {
          if (!app.selectedId) return;
          const id = app.selectedId;
          app.setSelected(null);
          app.store.dispatch({ op: "delete", id: id });
        },
      },
      duplicate: {
        id: "duplicate",
        label: "Duplicate",
        shortcut: "Ctrl+D",
        enabled: function () {
          return Boolean(getSelected());
        },
        run: function () {
          const el = getSelected();
          if (!el) return;
          if (el.kind === "text") {
            app.store.dispatch({
              op: "add_text",
              x: el.x + 20,
              y: el.y + 20,
              width: el.width,
              height: el.height,
              angle: el.angle || 0,
              opacity: el.opacity === undefined ? 1 : el.opacity,
              fill: el.fill || "#0f172a",
              text: el.text || "Text",
              font_family: el.font_family || "Inter",
              font_size: el.font_size || 32,
            });
          } else if (el.kind === "image") {
            app.store.dispatch({
              op: "add_image",
              x: el.x + 20,
              y: el.y + 20,
              width: el.width,
              height: el.height,
              angle: el.angle || 0,
              opacity: el.opacity === undefined ? 1 : el.opacity,
              asset_id: el.asset_id,
            });
          } else {
            app.store.dispatch({
              op: "add_shape",
              shape: el.shape || "rect",
              x: el.x + 20,
              y: el.y + 20,
              width: el.width,
              height: el.height,
              angle: el.angle || 0,
              opacity: el.opacity === undefined ? 1 : el.opacity,
              fill: el.fill || defaultFill(),
            });
          }
        },
      },
      addRect: {
        id: "addRect",
        label: "Insert rectangle",
        run: function () {
          app.store.dispatch({
            op: "add_shape",
            shape: "rect",
            x: 120,
            y: 120,
            width: 220,
            height: 140,
            fill: defaultFill(),
          });
        },
      },
      addCircle: {
        id: "addCircle",
        label: "Insert circle",
        run: function () {
          app.store.dispatch({
            op: "add_shape",
            shape: "circle",
            x: 180,
            y: 180,
            width: 160,
            height: 160,
            fill: defaultFill(),
          });
        },
      },
      addText: {
        id: "addText",
        label: "Insert text",
        run: function () {
          app.store.dispatch({
            op: "add_text",
            x: 140,
            y: 140,
            text: "Heading",
            font_family: "Inter",
            font_size: 42,
            fill: "#0f172a",
          });
        },
      },
      bringForward: {
        id: "bringForward",
        label: "Bring forward",
        enabled: function () {
          return Boolean(app.selectedId);
        },
        run: function () {
          const els = app.store.getState().document.elements || [];
          const idx = els.findIndex(function (e) {
            return e.id === app.selectedId;
          });
          if (idx >= 0 && idx < els.length - 1) {
            app.store.dispatch({ op: "reorder", id: app.selectedId, index: idx + 1 });
          }
        },
      },
      sendBackward: {
        id: "sendBackward",
        label: "Send backward",
        enabled: function () {
          return Boolean(app.selectedId);
        },
        run: function () {
          const els = app.store.getState().document.elements || [];
          const idx = els.findIndex(function (e) {
            return e.id === app.selectedId;
          });
          if (idx > 0) {
            app.store.dispatch({ op: "reorder", id: app.selectedId, index: idx - 1 });
          }
        },
      },
      bringFront: {
        id: "bringFront",
        label: "Bring to front",
        enabled: function () {
          return Boolean(app.selectedId);
        },
        run: function () {
          const els = app.store.getState().document.elements || [];
          if (app.selectedId && els.length > 1) {
            app.store.dispatch({ op: "reorder", id: app.selectedId, index: els.length - 1 });
          }
        },
      },
      sendBack: {
        id: "sendBack",
        label: "Send to back",
        enabled: function () {
          return Boolean(app.selectedId);
        },
        run: function () {
          if (app.selectedId) {
            app.store.dispatch({ op: "reorder", id: app.selectedId, index: 0 });
          }
        },
      },
      rotateCw: {
        id: "rotateCw",
        label: "Rotate 90° clockwise",
        enabled: function () {
          return Boolean(getSelected());
        },
        run: function () {
          const el = getSelected();
          if (!el) return;
          app.store.dispatch({ op: "rotate", id: el.id, angle: ((el.angle || 0) + 90) % 360 });
        },
      },
      rotateCcw: {
        id: "rotateCcw",
        label: "Rotate 90° counterclockwise",
        enabled: function () {
          return Boolean(getSelected());
        },
        run: function () {
          const el = getSelected();
          if (!el) return;
          app.store.dispatch({
            op: "rotate",
            id: el.id,
            angle: ((el.angle || 0) - 90 + 360) % 360,
          });
        },
      },
      zoomIn: {
        id: "zoomIn",
        label: "Zoom in",
        run: function () {
          if (app.stage) app.stage.setZoom(app.stage.getZoom() * 1.25);
        },
      },
      zoomOut: {
        id: "zoomOut",
        label: "Zoom out",
        run: function () {
          if (app.stage) app.stage.setZoom(app.stage.getZoom() / 1.25);
        },
      },
      zoom100: {
        id: "zoom100",
        label: "Zoom to 100%",
        run: function () {
          if (app.stage) app.stage.setZoom(1.0);
        },
      },
      zoomFit: {
        id: "zoomFit",
        label: "Zoom to fit",
        run: function () {
          if (app.stage) app.stage.fit();
        },
      },
      resetBackground: {
        id: "resetBackground",
        label: "Reset background to white",
        run: function () {
          app.store.dispatch({ op: "set_background", background: "#ffffff" });
        },
      },
      exportDesign: {
        id: "exportDesign",
        label: "Export design",
        run: function () {
          if (root.DesignWorldWidgets && typeof root.DesignWorldWidgets.toast === "function") {
            const st = app.store.getState();
            root.DesignWorldWidgets.toast("Design saved (v" + String(st.version) + ")");
          }
        },
      },
    };

    return cmds;
  }

  function listCommands(commands) {
    return Object.keys(commands).map(function (k) {
      return commands[k];
    });
  }

  const exported = {
    eventChord: eventChord,
    createCommands: createCommands,
    listCommands: listCommands,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  } else {
    root.DesignWorldCommands = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
