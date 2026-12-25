/* DesignWorld six layout builders and exact upstream behaviour-flag table (neutral UI naming). */
(function (root) {
  "use strict";

  function getWidgets() {
    if (root.DesignWorldWidgets) return root.DesignWorldWidgets;
    if (typeof require === "function") return require("./widgets.js");
    return null;
  }

  function getPanels() {
    if (root.DesignWorldPanels) return root.DesignWorldPanels;
    if (typeof require === "function") return require("./panels.js");
    return null;
  }

  const SKIN_LABELS = {
    figma: "Studio layout",
    canva: "Template layout",
    photoshop: "Pixel layout",
    powerpoint: "Deck layout",
    slides: "Web deck layout",
    inkscape: "Vector layout",
  };

  function makeToolButtons(app) {
    const W = getWidgets();
    const tools = [
      ["select", "Select"],
      ["rect", "Rectangle"],
      ["circle", "Circle"],
      ["text", "Text"],
    ];
    return tools.map(function (pair) {
      return W.h(
        "button",
        {
          id: "tool-" + pair[0],
          type: "button",
          class: "tool-btn" + (app.activeTool === pair[0] ? " active" : ""),
          dataset: { tool: pair[0] },
          onclick: function () { app.setTool(pair[0]); },
        },
        pair[1]
      );
    });
  }

  function makeActionButtons(app) {
    const W = getWidgets();
    return [
      W.h("button", { id: "tool-undo", type: "button", class: "tool-btn", onclick: function () { app.commands.undo.run(); } }, "Undo"),
      W.h("button", { id: "tool-redo", type: "button", class: "tool-btn", onclick: function () { app.commands.redo.run(); } }, "Redo"),
      W.h("button", { id: "tool-delete", type: "button", class: "tool-btn", onclick: function () { app.commands.deleteSelection.run(); } }, "Delete"),
    ];
  }

  function makeHeader(app, extraCenter, extraRight) {
    const W = getWidgets();
    const brandName = W.h("span", { id: "brand-name", class: "brand-name" }, SKIN_LABELS[app.skin.name] || "Studio layout");
    const taskTitle = W.h("span", { id: "task-title", class: "task-title" }, "Untitled Design");
    const saveStatus = W.h("span", { id: "save-status", class: "save-status" }, "Saved");
    const el = W.h(
      "header",
      { class: "topbar", role: "banner" },
      W.h("div", { class: "brand-group" }, brandName, taskTitle),
      extraCenter || W.h("div", { class: "tool-strip", role: "toolbar", "aria-label": "Editor tools" }, makeToolButtons(app), makeActionButtons(app)),
      W.h("div", { class: "status-group" }, extraRight || null, saveStatus)
    );
    return { el: el, brandName: brandName, taskTitle: taskTitle, saveStatus: saveStatus };
  }

  /* 1. Studio layout (figma): floating color/font panels left of inspector, Frame 1 label, alwaysShowSize. */
  function buildFigma(app, rootEl) {
    const W = getWidgets();
    const P = getPanels();
    const F = root.DesignWorldFigma;
    const m = P.selectionModel(app);
    const header = makeHeader(app);
    const assets = P.assetsPanel(app);
    const layers = P.layersPanel(app, { frame: "Frame 1" });
    const stageHost = W.h("main", { class: "stage-viewport", "aria-label": "Design Canvas" });

    const bgBtn = W.h("button", { class: "mini-btn fg-color-chip", type: "button", "aria-label": "Canvas background" }, "Page Fill");
    bgBtn.addEventListener("click", function () {
      F.openColorPanel(
        bgBtn,
        function () { return app.store.getState().document.background; },
        function (c) { app.store.dispatch({ op: "set_background", background: c }); },
        m.docColors()
      );
    });

    const fillBtn = W.h("button", { class: "mini-btn fg-color-chip", type: "button", "aria-label": "Selection fill" }, "Fill Colour");
    fillBtn.addEventListener("click", function () {
      if (!m.els().length) return;
      F.openColorPanel(
        fillBtn,
        function () { return m.common("fill") || "#d9d9d9"; },
        function (c) { m.set({ fill: c }); },
        m.docColors()
      );
    });

    const xF = W.numberField({ label: "X", get: function () { return m.common("x"); }, set: function (v) { m.set({ x: v }); } });
    const yF = W.numberField({ label: "Y", get: function () { return m.common("y"); }, set: function (v) { m.set({ y: v }); } });
    const wF = W.numberField({ label: "W", min: 1, get: function () { return m.common("width"); }, set: function (v) { m.set({ width: v }); } });
    const hF = W.numberField({ label: "H", min: 1, get: function () { return m.common("height"); }, set: function (v) { m.set({ height: v }); } });
    const aF = W.numberField({ label: "Angle", unit: "°", get: function () { return m.common("angle"); }, set: function (v) { m.set({ angle: v }); } });
    const oF = W.numberField({
      label: "Opacity",
      unit: "%",
      min: 0,
      max: 100,
      get: function () {
        const v = m.common("opacity");
        return v === undefined ? undefined : Math.round(v * 100);
      },
      set: function (v) { m.set({ opacity: v / 100 }); },
    });
    const typo = F.typography(app, m);

    const rightPanel = W.h(
      "aside",
      { class: "right-panel fg-right", "aria-label": "Design Inspector" },
      W.h("section", { class: "panel-section" }, W.h("h2", { class: "panel-heading" }, "Page"), bgBtn),
      W.h(
        "section",
        { class: "panel-section" },
        W.h("h2", { class: "panel-heading" }, "Layout"),
        W.h("div", { class: "insp-grid" }, xF, yF, wF, hF, aF, oF)
      ),
      W.h("section", { class: "panel-section" }, W.h("h2", { class: "panel-heading" }, "Fill"), fillBtn),
      W.h("section", { class: "panel-section" }, W.h("h2", { class: "panel-heading" }, "Typography"), typo.el)
    );

    const leftPanel = W.h("aside", { class: "left-panel fg-left", "aria-label": "Layers and Assets" }, layers.el, assets.el);
    rootEl.appendChild(header.el);
    rootEl.appendChild(W.h("div", { class: "workspace" }, leftPanel, stageHost, rightPanel));

    return {
      stageHost: stageHost,
      header: header,
      refresh: function () {
        layers.refresh();
        assets.refresh();
        xF.set();
        yF.set();
        wF.set();
        hF.set();
        aF.set();
        oF.set();
        typo.refresh();
      },
    };
  }

  /* 2. Template layout (canva): side-panel color & font, 28-swatch palette, em-thousandths spacing, rotate handle, floating toolbar. */
  function buildCanva(app, rootEl) {
    const W = getWidgets();
    const P = getPanels();
    const CV = root.DesignWorldCanva;
    const m = P.selectionModel(app);

    let activeSide = "elements";
    const spacingBtn = W.h("button", { class: "tool-btn", type: "button" }, "Spacing");
    spacingBtn.addEventListener("click", function () { CV.spacingPopover(spacingBtn, m); });

    const colorTabBtn = W.h("button", { class: "tool-btn", type: "button", onclick: function () { showSide("color"); } }, "Colour");
    const fontTabBtn = W.h("button", { class: "tool-btn", type: "button", onclick: function () { showSide("font"); } }, "Font");
    const topStrip = W.h(
      "div",
      { class: "tool-strip", role: "toolbar" },
      makeToolButtons(app),
      colorTabBtn,
      fontTabBtn,
      spacingBtn,
      makeActionButtons(app)
    );
    const header = makeHeader(app, topStrip);

    const colorSide = CV.colorPanel(app, {
      kind: function () {
        const els = m.els();
        return els.length && els[0].kind === "text" ? "Text colors" : "Colors";
      },
      get: function () {
        return m.els().length ? m.common("fill") : app.store.getState().document.background;
      },
      set: function (c) {
        if (m.els().length) m.set({ fill: c });
        else app.store.dispatch({ op: "set_background", background: c });
      },
      docColors: m.docColors,
    });

    const fontSide = CV.fontPanel(app, {
      get: function () { return m.common("font_family", ["text"]); },
      set: function (f) { m.set({ font_family: f }, ["text"]); },
      docFonts: m.docFonts,
    });

    const shapesSide = P.shapesPanel(app);
    const assetsSide = P.assetsPanel(app, { title: "Uploads" });
    const layersSide = P.layersPanel(app);
    const sideHost = W.h("div", { class: "cv-side-host" });
    const rail = W.h(
      "nav",
      { class: "cv-rail", "aria-label": "Side tools" },
      [
        ["elements", "Elements"],
        ["uploads", "Uploads"],
        ["color", "Colours"],
        ["font", "Fonts"],
        ["layers", "Layers"],
      ].map(function (pair) {
        return W.h(
          "button",
          {
            class: "cv-rail-btn",
            type: "button",
            dataset: { rail: pair[0] },
            onclick: function () { showSide(pair[0]); },
          },
          pair[1]
        );
      })
    );

    const panelsMap = {
      elements: shapesSide,
      uploads: assetsSide,
      color: colorSide,
      font: fontSide,
      layers: layersSide,
    };

    function showSide(id) {
      activeSide = id;
      sideHost.textContent = "";
      if (panelsMap[id]) {
        sideHost.appendChild(panelsMap[id].el);
        panelsMap[id].refresh();
      }
      const btns = rail.querySelectorAll(".cv-rail-btn");
      for (let i = 0; i < btns.length; i += 1) {
        btns[i].classList.toggle("active", btns[i].dataset.rail === id);
      }
    }

    const leftPanel = W.h("aside", { class: "left-panel cv-left" }, rail, sideHost);
    const stageHost = W.h("main", { class: "stage-viewport", "aria-label": "Design Canvas" });
    rootEl.appendChild(header.el);
    rootEl.appendChild(W.h("div", { class: "workspace" }, leftPanel, stageHost));
    showSide("color");

    return {
      stageHost: stageHost,
      header: header,
      refresh: function () {
        if (panelsMap[activeSide]) panelsMap[activeSide].refresh();
      },
    };
  }

  /* 3. Pixel layout (photoshop): single modal Color Picker (CIE Lab + CMYK), foreground/background swatches, dark default. */
  function buildPhotoshop(app, rootEl) {
    const W = getWidgets();
    const P = getPanels();
    const PS = root.DesignWorldPhotoshop;
    const m = P.selectionModel(app);

    const header = makeHeader(app);
    const swatches = PS.swatchesPanel(app, m);
    const layers = P.layersPanel(app);
    const assets = P.assetsPanel(app);

    const fgChip = W.h("button", { class: "ps-fg-chip", type: "button", title: "Set Foreground Color", "aria-label": "Foreground color" }, "Color Picker");
    fgChip.addEventListener("click", function () {
      PS.openColorDialog(fgChip, {
        title: "Color Picker",
        get: function () {
          return m.els().length ? m.common("fill") || "#5b8def" : app.store.getState().document.background;
        },
        set: function (c) {
          if (m.els().length) m.set({ fill: c });
          else app.store.dispatch({ op: "set_background", background: c });
        },
        addSwatch: swatches.addSwatch,
      });
    });

    const toolbox = W.h("aside", { class: "ps-toolbox", "aria-label": "Pixel toolbox" }, makeToolButtons(app), fgChip);
    const stageHost = W.h("main", { class: "stage-viewport", "aria-label": "Design Canvas" });

    const xF = W.numberField({ label: "X", get: function () { return m.common("x"); }, set: function (v) { m.set({ x: v }); } });
    const yF = W.numberField({ label: "Y", get: function () { return m.common("y"); }, set: function (v) { m.set({ y: v }); } });
    const wF = W.numberField({ label: "W", min: 1, get: function () { return m.common("width"); }, set: function (v) { m.set({ width: v }); } });
    const hF = W.numberField({ label: "H", min: 1, get: function () { return m.common("height"); }, set: function (v) { m.set({ height: v }); } });

    const rightPanel = W.h(
      "aside",
      { class: "right-panel ps-right", "aria-label": "Properties and Layers" },
      swatches.el,
      W.h("section", { class: "panel-section" }, W.h("h2", { class: "panel-heading" }, "Properties"), W.h("div", { class: "insp-grid" }, xF, yF, wF, hF)),
      layers.el,
      assets.el
    );

    rootEl.appendChild(header.el);
    rootEl.appendChild(W.h("div", { class: "workspace" }, toolbox, stageHost, rightPanel));

    return {
      stageHost: stageHost,
      header: header,
      refresh: function () {
        layers.refresh();
        assets.refresh();
        swatches.refresh();
        xF.set();
        yF.set();
        wF.set();
        hF.set();
        const curColor = m.els().length ? m.common("fill") || "#5b8def" : app.store.getState().document.background;
        fgChip.style.borderLeftColor = curColor;
      },
    };
  }

  /* 4. Deck layout (powerpoint): colour gallery, font/size comboboxes, Font & Paragraph dialogs, Format pane, command search. */
  function buildPowerpoint(app, rootEl) {
    const W = getWidgets();
    const P = getPanels();
    const PP = root.DesignWorldPowerPoint;
    const m = P.selectionModel(app);

    const searchBox = PP.commandSearch(app, function () {
      return root.DesignWorldCommands.listCommands(app.commands);
    });
    const header = makeHeader(app, searchBox);

    const fCombo = PP.fontCombo({
      get: function () { return m.common("font_family", ["text"]); },
      set: function (f) { m.set({ font_family: f }, ["text"]); },
    });
    const sCombo = PP.sizeCombo({
      get: function () { return m.common("font_size", ["text"]); },
      set: function (v) { m.set({ font_size: v }, ["text"]); },
    });
    const fillGalleryBtn = W.h("button", { class: "tool-btn", type: "button" }, "Shape Fill ▾");
    fillGalleryBtn.addEventListener("click", function () {
      PP.colorGallery(fillGalleryBtn, {
        automatic: "Automatic",
        get: function () { return m.common("fill") || "#4472c4"; },
        set: function (c) { m.set({ fill: c || "#4472c4" }); },
      });
    });

    const ribbon = W.h(
      "div",
      { class: "pp-ribbon", role: "toolbar", "aria-label": "Deck ribbon" },
      makeToolButtons(app),
      fCombo,
      sCombo.field,
      W.h("button", { class: "mini-btn", type: "button", onclick: function () { sCombo.grow(); } }, "A↑"),
      W.h("button", { class: "mini-btn", type: "button", onclick: function () { sCombo.shrink(); } }, "A↓"),
      fillGalleryBtn,
      W.h("button", { class: "mini-btn", type: "button", onclick: function () { PP.fontDialog(app, m); } }, "Font…"),
      W.h("button", { class: "mini-btn", type: "button", onclick: function () { PP.paragraphDialog(app, m); } }, "Paragraph…"),
      makeActionButtons(app)
    );

    const layers = P.layersPanel(app, { title: "Slide Objects" });
    const assets = P.assetsPanel(app);
    const fmtPane = PP.formatPane(app, m);
    const leftPanel = W.h("aside", { class: "left-panel pp-left" }, layers.el, assets.el);
    const stageHost = W.h("main", { class: "stage-viewport", "aria-label": "Design Canvas" });
    const rightPanel = W.h("aside", { class: "right-panel pp-right" }, fmtPane.el);

    rootEl.appendChild(header.el);
    rootEl.appendChild(ribbon);
    rootEl.appendChild(W.h("div", { class: "workspace" }, leftPanel, stageHost, rightPanel));

    return {
      stageHost: stageHost,
      header: header,
      refresh: function () {
        layers.refresh();
        assets.refresh();
        fCombo.set();
        sCombo.field.set();
        fmtPane.refresh();
      },
    };
  }

  /* 5. Web deck layout (slides): menu-bar driven, theme+CUSTOM color card, Fonts dialog, collapsible Format options, menu search. */
  function buildSlides(app, rootEl) {
    const W = getWidgets();
    const P = getPanels();
    const SL = root.DesignWorldSlides;
    const m = P.selectionModel(app);

    const mBar = SL.menuBar(app);
    const mSearch = SL.menuSearch(app, function () {
      return root.DesignWorldCommands.listCommands(app.commands);
    });
    const header = makeHeader(app, mBar, mSearch);

    const colorBtn = W.h("button", { class: "tool-btn", type: "button" }, "Fill Color ▾");
    colorBtn.addEventListener("click", function () {
      SL.colorMenu(colorBtn, {
        get: function () { return m.common("fill") || "#9aa0a6"; },
        set: function (c) { m.set({ fill: c }); },
      });
    });

    const fontBtn = W.h("button", { class: "tool-btn", type: "button" }, "Font ▾");
    fontBtn.addEventListener("click", function () {
      SL.fontMenu(fontBtn, {
        get: function () { return m.common("font_family", ["text"]); },
        set: function (f) { m.set({ font_family: f }, ["text"]); },
      });
    });

    const bgBtn = W.h("button", { class: "tool-btn", type: "button", onclick: function () { SL.backgroundDialog(app); } }, "Background");
    const toolbar = W.h(
      "div",
      { class: "sl-toolbar", role: "toolbar", "aria-label": "Web deck toolbar" },
      makeToolButtons(app),
      fontBtn,
      colorBtn,
      bgBtn,
      makeActionButtons(app)
    );

    const layers = P.layersPanel(app, { title: "Elements" });
    const assets = P.assetsPanel(app);
    const fmtOpts = SL.formatOptions(app, m);
    const leftPanel = W.h("aside", { class: "left-panel sl-left" }, layers.el, assets.el);
    const stageHost = W.h("main", { class: "stage-viewport", "aria-label": "Design Canvas" });
    const rightPanel = W.h("aside", { class: "right-panel sl-right" }, fmtOpts.el);

    rootEl.appendChild(header.el);
    rootEl.appendChild(toolbar);
    rootEl.appendChild(W.h("div", { class: "workspace" }, leftPanel, stageHost, rightPanel));

    return {
      stageHost: stageHost,
      header: header,
      refresh: function () {
        layers.refresh();
        assets.refresh();
        fmtOpts.refresh();
      },
    };
  }

  /* 6. Vector layout (inkscape): docked closable tabs, apply-on-button dialogs, RGB/HSL/HSV/CMYK + RGBA, spin buttons, GPL palette bar. */
  function buildInkscape(app, rootEl) {
    const W = getWidgets();
    const P = getPanels();
    const IK = root.DesignWorldInkscape;
    const m = P.selectionModel(app);

    const layers = P.layersPanel(app, { title: "Layers and Objects" });
    const assets = P.assetsPanel(app);
    const fillPanel = IK.fillAndStroke(app, m);
    const textPanel = IK.textAndFont(app, m);
    const transformPanel = IK.transformDialog(app, m);
    const docPropsPanel = IK.documentProperties(app);
    const exportPanel = IK.exportDialog(app);

    const docked = IK.dock({
      fill: { title: "Fill and Stroke", panel: fillPanel },
      text: { title: "Text and Font", panel: textPanel },
      transform: { title: "Transform", panel: transformPanel },
      layers: { title: "Layers", panel: layers },
      docprops: { title: "Document Properties", panel: docPropsPanel },
      export: { title: "Export", panel: exportPanel },
    });
    docked.show("layers");
    docked.show("fill");

    const dialogBar = W.h(
      "div",
      { class: "tool-strip ik-dlgbar", role: "toolbar" },
      makeToolButtons(app),
      W.h("button", { class: "mini-btn", type: "button", onclick: function () { docked.show("fill"); } }, "Fill & Stroke"),
      W.h("button", { class: "mini-btn", type: "button", onclick: function () { docked.show("text"); } }, "Text & Font"),
      W.h("button", { class: "mini-btn", type: "button", onclick: function () { docked.show("transform"); } }, "Transform"),
      W.h("button", { class: "mini-btn", type: "button", onclick: function () { docked.show("docprops"); } }, "Doc Props"),
      W.h("button", { class: "mini-btn", type: "button", onclick: function () { docked.show("export"); } }, "Export"),
      makeActionButtons(app)
    );
    const header = makeHeader(app, dialogBar);

    const palette = IK.paletteBar({
      onPick: function (color) {
        if (m.els().length) m.set({ fill: color });
        else app.store.dispatch({ op: "set_background", background: color });
      },
    });

    const leftPanel = W.h("aside", { class: "left-panel ik-left" }, assets.el);
    const stageHost = W.h("main", { class: "stage-viewport", "aria-label": "Design Canvas" });

    rootEl.appendChild(header.el);
    rootEl.appendChild(W.h("div", { class: "workspace ik-workspace" }, leftPanel, stageHost, docked.el));
    rootEl.appendChild(palette);

    return {
      stageHost: stageHost,
      header: header,
      dock: docked,
      refresh: function () {
        assets.refresh();
        docked.refresh();
      },
    };
  }

  /* Exact upstream behaviour-flag table matching skins.js:1340-1347. */
  const SKINS = {
    figma: {
      name: "figma",
      label: SKIN_LABELS.figma,
      build: buildFigma,
      frameLabel: "Frame 1",
      fitPadding: 56,
      rotateHandle: false,
      alwaysShowSize: true,
      floatingToolbar: false,
      fill: "#d9d9d9",
    },
    canva: {
      name: "canva",
      label: SKIN_LABELS.canva,
      build: buildCanva,
      frameLabel: "",
      fitPadding: 48,
      rotateHandle: true,
      alwaysShowSize: false,
      floatingToolbar: true,
      fill: "#c1c1c1",
    },
    photoshop: {
      name: "photoshop",
      label: SKIN_LABELS.photoshop,
      build: buildPhotoshop,
      frameLabel: "",
      fitPadding: 36,
      rotateHandle: false,
      alwaysShowSize: false,
      floatingToolbar: false,
      fill: "#5b8def",
    },
    slides: {
      name: "slides",
      label: SKIN_LABELS.slides,
      build: buildSlides,
      frameLabel: "",
      fitPadding: 32,
      rotateHandle: true,
      alwaysShowSize: false,
      floatingToolbar: false,
      fill: "#9aa0a6",
    },
    powerpoint: {
      name: "powerpoint",
      label: SKIN_LABELS.powerpoint,
      build: buildPowerpoint,
      frameLabel: "",
      fitPadding: 32,
      rotateHandle: true,
      alwaysShowSize: false,
      floatingToolbar: false,
      fill: "#4472c4",
    },
    inkscape: {
      name: "inkscape",
      label: SKIN_LABELS.inkscape,
      build: buildInkscape,
      frameLabel: "",
      fitPadding: 40,
      rotateHandle: false,
      alwaysShowSize: false,
      floatingToolbar: false,
      fill: "#c3c3c3",
    },
  };

  const exported = {
    SKIN_LABELS: SKIN_LABELS,
    SKINS: SKINS,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  } else {
    root.DesignWorldSkins = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
