/* DesignWorld clean bootstrap entry point: mounts active skin, stage, commands, randomisation, and store sync. */
(function (root) {
  "use strict";

  const LAYOUT_MODES = ["default", "swap"];
  const OS_MODES = ["mac", "windows", "linux"];
  const THEMES = ["light", "dark"];

  function pickOrDefault(val, allowed, fallback) {
    if (val === "random") {
      return allowed[Math.floor(Math.random() * allowed.length)];
    }
    if (val && allowed.indexOf(val) >= 0) return val;
    return fallback;
  }

  function bootstrap() {
    const StoreMod = root.DesignWorldStore;
    const Widgets = root.DesignWorldWidgets;
    const Commands = root.DesignWorldCommands;
    const Stage = root.DesignWorldStage;
    const SkinsMod = root.DesignWorldSkins;

    if (!StoreMod || !Widgets || !Commands || !Stage || !SkinsMod) return null;

    const skinNames = Object.keys(SkinsMod.SKINS);
    const params = new URLSearchParams(window.location.search);
    const chosenSkin = pickOrDefault(params.get("skin"), skinNames, "figma");
    const defaultTheme = chosenSkin === "photoshop" ? "dark" : "light";
    const chosenTheme = pickOrDefault(params.get("theme"), THEMES, defaultTheme);
    const chosenLayout = pickOrDefault(params.get("layout"), LAYOUT_MODES, "default");
    const chosenOs = pickOrDefault(params.get("os"), OS_MODES, "mac");

    const listeners = {};
    const app = {
      params: {
        skin: chosenSkin,
        theme: chosenTheme,
        layout: chosenLayout,
        os: chosenOs,
        task_id: params.get("task_id") || "",
      },
      skin: SkinsMod.SKINS[chosenSkin],
      store: StoreMod.createStore(),
      selectedId: null,
      activeTool: "select",
      commands: null,
      stage: null,
      skinApi: null,
      on: function (eventName, fn) {
        if (!listeners[eventName]) listeners[eventName] = [];
        listeners[eventName].push(fn);
      },
      emit: function (eventName, payload) {
        const list = listeners[eventName] || [];
        for (let i = 0; i < list.length; i += 1) list[i](payload);
      },
      setSelected: function (id) {
        app.selectedId = id;
        refreshAll(app.store.getState());
      },
      setTool: function (tool) {
        app.activeTool = tool;
        const btns = document.querySelectorAll("[data-tool]");
        for (let i = 0; i < btns.length; i += 1) {
          btns[i].classList.toggle("active", btns[i].dataset.tool === tool);
        }
      },
    };

    function applyDocumentAttrs(skinName, themeName, layoutName, osName) {
      document.documentElement.setAttribute("data-skin", skinName);
      document.documentElement.setAttribute("data-theme", themeName);
      document.documentElement.setAttribute("data-layout", layoutName);
      document.documentElement.setAttribute("data-os", osName);
    }

    function mountSkin(skinName) {
      const target = SkinsMod.SKINS[skinName] || SkinsMod.SKINS.figma;
      app.skin = target;
      const shell = document.getElementById("editor-shell");
      if (!shell) return;
      shell.textContent = "";
      shell.className = "editor-shell skin-" + target.name;
      app.skinApi = target.build(app, shell);
      app.stage = Stage.createStage(app, app.skinApi.stageHost);
    }

    function refreshAll(state) {
      if (!state) return;
      if (state.task) {
        const taskSkin = params.get("skin") || state.task.skin || app.skin.name;
        if (SkinsMod.SKINS[taskSkin] && taskSkin !== app.skin.name) {
          applyDocumentAttrs(taskSkin, params.get("theme") || state.task.theme || app.params.theme, app.params.layout, app.params.os);
          mountSkin(taskSkin);
        }
        if (app.skinApi && app.skinApi.header) {
          app.skinApi.header.taskTitle.textContent = state.task.title || state.task.task_id;
          app.skinApi.header.brandName.textContent = SkinsMod.SKIN_LABELS[app.skin.name] || "Studio layout";
        }
      }
      if (app.skinApi && app.skinApi.header) {
        app.skinApi.header.saveStatus.textContent = state.pending ? "Saving..." : "Saved v" + String(state.version);
      }
      if (app.stage) app.stage.render(state);
      if (app.skinApi && typeof app.skinApi.refresh === "function") app.skinApi.refresh();
    }

    app.commands = Commands.createCommands(app);
    applyDocumentAttrs(chosenSkin, chosenTheme, chosenLayout, chosenOs);
    mountSkin(chosenSkin);

    window.addEventListener("keydown", function (ev) {
      if (ev.target && (ev.target.tagName === "INPUT" || ev.target.tagName === "TEXTAREA")) {
        return;
      }
      const chord = Commands.eventChord(ev);
      if (chord === "Mod+Z") {
        ev.preventDefault();
        app.commands.undo.run();
        return;
      }
      if (chord === "Mod+Shift+Z" || chord === "Mod+Y") {
        ev.preventDefault();
        app.commands.redo.run();
        return;
      }
      if (chord === "Mod+D") {
        ev.preventDefault();
        app.commands.duplicate.run();
        return;
      }
      if (chord === "Escape") {
        if (Widgets.popoverOpen()) {
          Widgets.closePopover();
          return;
        }
        if (app.activeTool !== "select") app.setTool("select");
        else app.setSelected(null);
        return;
      }
      if (!app.selectedId) return;
      const step = ev.shiftKey ? 10 : 1;
      if (ev.key === "ArrowLeft") {
        ev.preventDefault();
        app.store.dispatch({ op: "move", id: app.selectedId, dx: -step, dy: 0 });
      } else if (ev.key === "ArrowRight") {
        ev.preventDefault();
        app.store.dispatch({ op: "move", id: app.selectedId, dx: step, dy: 0 });
      } else if (ev.key === "ArrowUp") {
        ev.preventDefault();
        app.store.dispatch({ op: "move", id: app.selectedId, dx: 0, dy: -step });
      } else if (ev.key === "ArrowDown") {
        ev.preventDefault();
        app.store.dispatch({ op: "move", id: app.selectedId, dx: 0, dy: step });
      } else if (ev.key === "Delete" || ev.key === "Backspace") {
        ev.preventDefault();
        app.commands.deleteSelection.run();
      }
    });

    app.store.subscribe(refreshAll);
    Widgets.loadFontCatalog().finally(function () {
      app.store.load(app.params.task_id);
    });

    root.DesignWorldApp = app;
    return app;
  }

  if (typeof document !== "undefined") {
    bootstrap();
  }
})(typeof window !== "undefined" ? window : globalThis);
