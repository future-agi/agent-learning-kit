/* DesignWorld shared selection model, layers panel, assets panel, and OS-aware file chooser. */
(function (root) {
  "use strict";

  function selectionModel(app) {
    function els() {
      const list = (app.store.getState().document.elements) || [];
      const found = list.find(function (e) {
        return e.id === app.selectedId;
      });
      return found ? [found] : [];
    }

    function common(prop, kinds) {
      const items = els();
      if (!items.length) return undefined;
      if (kinds && kinds.indexOf(items[0].kind) < 0) return undefined;
      const el = items[0];
      if (prop === "color") return el.fill || "#0f172a";
      if (prop === "line_height") return el.line_height !== undefined ? el.line_height : 1.2;
      if (prop === "letter_spacing") return el.letter_spacing !== undefined ? el.letter_spacing : 0;
      if (prop === "align") return el.align || "left";
      return el[prop];
    }

    function set(patchOrFn, kinds) {
      const items = els();
      if (!items.length) return;
      const el = items[0];
      if (kinds && kinds.indexOf(el.kind) < 0) return;
      const patch = typeof patchOrFn === "function" ? patchOrFn(el) : patchOrFn;
      if (!patch || typeof patch !== "object") return;

      if (patch.x !== undefined || patch.y !== undefined) {
        app.store.dispatch({
          op: "move",
          id: el.id,
          x: patch.x !== undefined ? patch.x : el.x,
          y: patch.y !== undefined ? patch.y : el.y,
        });
      }
      if (patch.width !== undefined || patch.height !== undefined) {
        app.store.dispatch({
          op: "resize",
          id: el.id,
          width: patch.width !== undefined ? patch.width : el.width,
          height: patch.height !== undefined ? patch.height : el.height,
        });
      }
      if (patch.angle !== undefined) {
        app.store.dispatch({ op: "rotate", id: el.id, angle: patch.angle });
      }
      if (patch.opacity !== undefined) {
        app.store.dispatch({ op: "set_opacity", id: el.id, opacity: patch.opacity });
      }
      if (patch.fill !== undefined || patch.color !== undefined) {
        const nextFill = patch.color !== undefined ? patch.color : patch.fill;
        app.store.dispatch({ op: "set_fill", id: el.id, fill: nextFill || "" });
      }
      if (
        patch.text !== undefined ||
        patch.font_size !== undefined ||
        patch.font_family !== undefined ||
        patch.line_height !== undefined
      ) {
        const op = { op: "set_text", id: el.id };
        if (patch.text !== undefined) op.text = patch.text;
        if (patch.font_size !== undefined) op.font_size = patch.font_size;
        if (patch.font_family !== undefined) op.font_family = patch.font_family;
        if (patch.line_height !== undefined) op.line_height = patch.line_height;
        app.store.dispatch(op);
      }
    }

    function docColors() {
      const doc = app.store.getState().document;
      const out = [];
      if (doc.background) out.push(doc.background);
      const list = doc.elements || [];
      for (let i = 0; i < list.length; i += 1) {
        if (list[i].fill) out.push(list[i].fill);
      }
      return out;
    }

    function docFonts() {
      const list = (app.store.getState().document.elements) || [];
      const out = [];
      for (let i = 0; i < list.length; i += 1) {
        if (list[i].kind === "text" && list[i].font_family) {
          out.push(list[i].font_family);
        }
      }
      return out;
    }

    return {
      els: els,
      common: common,
      set: set,
      docColors: docColors,
      docFonts: docFonts,
    };
  }

  function layersPanel(app, opts) {
    const W = root.DesignWorldWidgets;
    const o = opts || {};
    const list = W.h("ul", { id: "layer-list", class: "layer-list" });
    const frameNode = o.frame ? W.h("div", { class: "layer-frame-node" }, o.frame) : null;
    const orderRow = W.h(
      "div",
      { class: "order-buttons" },
      W.h(
        "button",
        {
          id: "btn-forward",
          type: "button",
          class: "mini-btn",
          onclick: function () {
            app.commands.bringForward.run();
          },
        },
        "Bring Forward"
      ),
      W.h(
        "button",
        {
          id: "btn-backward",
          type: "button",
          class: "mini-btn",
          onclick: function () {
            app.commands.sendBackward.run();
          },
        },
        "Send Backward"
      )
    );
    const el = W.h(
      "section",
      { class: "panel-section layers-section" },
      W.h("h2", { class: "panel-heading" }, o.title || "Layers"),
      frameNode,
      list,
      orderRow
    );

    function refresh() {
      list.textContent = "";
      const elements = (app.store.getState().document.elements) || [];
      for (let i = elements.length - 1; i >= 0; i -= 1) {
        const item = elements[i];
        const li = W.h(
          "li",
          {
            class: "layer-item" + (item.id === app.selectedId ? " selected" : ""),
            dataset: { id: item.id },
            onclick: function () {
              app.setSelected(item.id);
            },
          },
          item.id + " · " + item.kind + (item.text ? " (" + item.text.slice(0, 16) + ")" : "")
        );
        list.appendChild(li);
      }
    }

    return { el: el, refresh: refresh };
  }

  function openFileDialog(app, opts) {
    const W = root.DesignWorldWidgets;
    const o = opts || {};
    const osKind = (app.params && app.params.os) || "mac";
    const assets = (app.store.getState().task && app.store.getState().task.assets) || [];
    let chosen = assets.length ? assets[0] : null;
    const listEl = W.h("div", { class: "file-dialog-list" });
    function paint() {
      listEl.textContent = "";
      if (!assets.length) {
        listEl.appendChild(W.h("div", { class: "file-dialog-empty" }, "No assets attached to this task."));
        return;
      }
      for (let i = 0; i < assets.length; i += 1) {
        const asset = assets[i];
        const aid = typeof asset === "string" ? asset : asset.id;
        const label = typeof asset === "string" ? asset : asset.label || asset.id;
        const active = chosen === asset;
        listEl.appendChild(
          W.h(
            "button",
            {
              class: "file-dialog-row" + (active ? " on" : ""),
              type: "button",
              onclick: function () {
                chosen = asset;
                paint();
              },
            },
            W.h("span", { class: "fd-name" }, label),
            W.h("span", { class: "fd-id" }, aid)
          )
        );
      }
    }
    paint();
    const osBanner =
      osKind === "windows"
        ? "Assets — File Explorer"
        : osKind === "linux"
          ? "Assets — Select File"
          : "Assets — Finder";
    W.modal(
      o.title || osBanner,
      W.h("div", { class: "file-dialog os-" + osKind, dataset: { os: osKind } }, listEl),
      {
        cls: "file-chooser-modal os-" + osKind,
        actions: [
          { label: "Cancel" },
          {
            label: "Place",
            primary: true,
            run: function () {
              if (!chosen) return;
              const aid = typeof chosen === "string" ? chosen : chosen.id;
              app.store.dispatch({
                op: "add_image",
                asset_id: aid,
                x: 100,
                y: 100,
                width: (chosen && chosen.width) || 200,
                height: (chosen && chosen.height) || 200,
              });
            },
          },
        ],
      }
    );
  }

  function assetsPanel(app, opts) {
    const W = root.DesignWorldWidgets;
    const o = opts || {};
    const list = W.h("ul", { id: "asset-list", class: "asset-list" });
    const browseBtn = W.h(
      "button",
      {
        class: "mini-btn",
        type: "button",
        onclick: function () {
          openFileDialog(app, { title: o.dialogTitle });
        },
      },
      "Browse Files…"
    );
    const el = W.h(
      "section",
      { class: "panel-section assets-section" },
      W.h("div", { class: "panel-head-row" }, W.h("h2", { class: "panel-heading" }, o.title || "Assets"), browseBtn),
      list
    );

    function refresh() {
      list.textContent = "";
      const task = app.store.getState().task;
      const assets = task && Array.isArray(task.assets) ? task.assets : [];
      for (let i = 0; i < assets.length; i += 1) {
        const asset = assets[i];
        const aid = typeof asset === "string" ? asset : asset.id;
        const label = typeof asset === "string" ? asset : asset.label || asset.id;
        const li = W.h(
          "li",
          {
            class: "asset-item",
            onclick: function () {
              app.store.dispatch({
                op: "add_image",
                asset_id: aid,
                x: 100,
                y: 100,
                width: (asset && asset.width) || 200,
                height: (asset && asset.height) || 200,
              });
            },
          },
          "+ " + label
        );
        list.appendChild(li);
      }
    }

    return { el: el, refresh: refresh };
  }

  function shapesPanel(app) {
    const W = root.DesignWorldWidgets;
    const el = W.h(
      "section",
      { class: "panel-section shapes-section" },
      W.h("h2", { class: "panel-heading" }, "Elements"),
      W.h(
        "div",
        { class: "shapes-grid" },
        W.h("button", { class: "mini-btn", type: "button", onclick: function () { app.commands.addRect.run(); } }, "Rectangle"),
        W.h("button", { class: "mini-btn", type: "button", onclick: function () { app.commands.addCircle.run(); } }, "Circle"),
        W.h("button", { class: "mini-btn", type: "button", onclick: function () { app.commands.addText.run(); } }, "Text")
      )
    );
    return { el: el, refresh: function () {} };
  }

  const exported = {
    selectionModel: selectionModel,
    layersPanel: layersPanel,
    assetsPanel: assetsPanel,
    shapesPanel: shapesPanel,
    openFileDialog: openFileDialog,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  } else {
    root.DesignWorldPanels = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
