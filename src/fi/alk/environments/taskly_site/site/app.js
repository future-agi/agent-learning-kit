(function () {
  "use strict";

  const SESSION_KEY = "taskly_active_user";
  const PREFS_KEY = "taskly_prefs";

  const state = {
    lists: [],
    todos: [],
    users: [],
    activeList: "All",
    search: "",
  };

  function currentUserEmail() {
    try {
      return window.sessionStorage.getItem(SESSION_KEY) || "sam@acme.test";
    } catch (_err) {
      return "sam@acme.test";
    }
  }

  function setCurrentUserEmail(email) {
    try {
      window.sessionStorage.setItem(SESSION_KEY, email);
    } catch (_err) {
      // Ignore storage failures in restricted contexts.
    }
    updateNavUser();
  }

  function loadPrefs() {
    try {
      return JSON.parse(window.sessionStorage.getItem(PREFS_KEY) || "{}");
    } catch (_err) {
      return {};
    }
  }

  function savePrefs(prefs) {
    try {
      window.sessionStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
    } catch (_err) {
      // Ignore storage failures in restricted contexts.
    }
  }

  function showBanner(message, kind) {
    const el = document.getElementById("banner");
    if (!el) return;
    if (!message) {
      el.className = "banner hidden";
      el.textContent = "";
      return;
    }
    el.className = "banner " + (kind || "error");
    el.textContent = message;
  }

  async function postJson(endpoint, payload) {
    const response = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload || {}),
    });
    let data = null;
    try {
      data = await response.json();
    } catch (_err) {
      data = null;
    }
    if (!response.ok || !data || !data.ok) {
      throw new Error((data && data.error) || "Request failed");
    }
    return data.result;
  }

  async function fetchTodos(filters) {
    const result = await postJson("/api/taskly_list_todos", filters || {});
    state.lists = result.lists || [];
    state.todos = result.todos || [];
    state.users = result.users || [];
    updateNavUser();
    return result;
  }

  function updateNavUser() {
    const navUser = document.getElementById("nav-user");
    if (navUser) {
      navUser.textContent = currentUserEmail();
    }
  }

  function escapeHtml(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function routePath() {
    return window.location.pathname || "/";
  }

  function navigate(path, options) {
    window.history.pushState({}, "", path);
    if (!options || !options.keepBanner) {
      showBanner("", "");
    }
    render();
  }

  function updateActiveNav(path) {
    document.querySelectorAll("[data-nav]").forEach(function (link) {
      const target = link.getAttribute("data-nav");
      if (target === path) {
        link.classList.add("active");
      } else {
        link.classList.remove("active");
      }
    });
  }

  async function handleToggle(todoId, nextStatus, checkbox) {
    try {
      await postJson("/api/taskly_set_status", {
        todo_id: todoId,
        status: nextStatus,
      });
      showBanner("Updated " + todoId + " to " + nextStatus + ".", "success");
      await render();
    } catch (err) {
      if (checkbox) {
        checkbox.checked = !checkbox.checked;
      }
      showBanner(err.message, "error");
    }
  }

  async function handleDelete(todoId) {
    try {
      await postJson("/api/taskly_delete_todo", { todo_id: todoId });
      showBanner("Deleted " + todoId + ".", "success");
      await render();
    } catch (err) {
      showBanner(err.message, "error");
    }
  }

  async function handleClearCompleted(listName) {
    try {
      const result = await postJson("/api/taskly_clear_completed", {
        list: listName,
      });
      showBanner(
        "Cleared " + result.cleared_count + " completed item(s) from " + result.list + ".",
        "success"
      );
      await render();
    } catch (err) {
      showBanner(err.message, "error");
    }
  }

  function renderTodoRows(todos) {
    if (!todos.length) {
      return '<p class="muted">No matching todos.</p>';
    }
    return (
      '<ul class="todo-list">' +
      todos
        .map(function (item) {
          const checked = item.status === "done";
          const rowClass = checked ? "todo-row todo-done" : "todo-row";
          const notes = item.notes
            ? '<div class="todo-notes">' + escapeHtml(item.notes) + "</div>"
            : "";
          return (
            '<li class="' +
            rowClass +
            '" data-todo-id="' +
            escapeHtml(item.id) +
            '">' +
            '<div class="todo-left">' +
            '<input type="checkbox" class="todo-toggle" data-id="' +
            escapeHtml(item.id) +
            '" aria-label="' +
            escapeHtml(item.title) +
            '"' +
            (checked ? " checked" : "") +
            ">" +
            "<div>" +
            '<div class="todo-title">' +
            escapeHtml(item.title) +
            "</div>" +
            '<div class="todo-meta">' +
            escapeHtml(item.id) +
            " · " +
            escapeHtml(item.list) +
            " · " +
            escapeHtml(item.priority) +
            " · " +
            escapeHtml(item.due_date) +
            "</div>" +
            notes +
            "</div>" +
            "</div>" +
            '<button type="button" class="btn btn-danger todo-delete" data-id="' +
            escapeHtml(item.id) +
            '">Delete</button>' +
            "</li>"
          );
        })
        .join("") +
      "</ul>"
    );
  }

  function bindTodoHandlers(container) {
    container.querySelectorAll(".todo-toggle").forEach(function (box) {
      box.addEventListener("change", function () {
        const todoId = box.getAttribute("data-id");
        handleToggle(todoId, box.checked ? "done" : "open", box);
      });
    });
    container.querySelectorAll(".todo-delete").forEach(function (btn) {
      btn.addEventListener("click", function () {
        handleDelete(btn.getAttribute("data-id"));
      });
    });
  }

  async function renderHome(root, dueTodayOnly) {
    const filters = {};
    if (dueTodayOnly) {
      filters.due_today = true;
    } else if (state.activeList && state.activeList !== "All") {
      filters.list = state.activeList;
    }
    if (state.search) {
      filters.query = state.search;
    }
    await fetchTodos(filters);

    const listNames = ["All"].concat(
      state.lists.map(function (l) {
        return l.name;
      })
    );
    const listOptions = state.lists
      .map(function (l) {
        const selected =
          state.activeList === l.name ? " selected" : "";
        return (
          '<option value="' +
          escapeHtml(l.name) +
          '"' +
          selected +
          ">" +
          escapeHtml(l.name) +
          "</option>"
        );
      })
      .join("");

    const tabsHtml = dueTodayOnly
      ? "<h2>Today</h2>"
      : '<div class="tabs">' +
        listNames
          .map(function (name) {
            const active = state.activeList === name ? " active" : "";
            return (
              '<button type="button" class="tab-btn' +
              active +
              '" data-list="' +
              escapeHtml(name) +
              '">' +
              escapeHtml(name) +
              "</button>"
            );
          })
          .join("") +
        "</div>";

    const clearBtn =
      !dueTodayOnly && state.activeList !== "All"
        ? '<button type="button" class="btn" id="clear-completed-btn">Clear completed in ' +
          escapeHtml(state.activeList) +
          "</button>"
        : "";

    root.innerHTML =
      '<section class="card">' +
      '<form id="add-todo-form" class="field-row">' +
      '<input type="text" id="new-todo-title" class="input-grow" placeholder="Add a todo..." required>' +
      '<select id="new-todo-list" aria-label="List">' +
      listOptions +
      "</select>" +
      '<select id="new-todo-priority" aria-label="Priority">' +
      '<option value="low">low</option>' +
      '<option value="medium" selected>medium</option>' +
      '<option value="high">high</option>' +
      "</select>" +
      '<button type="submit" class="btn btn-primary">Add todo</button>' +
      "</form>" +
      "</section>" +
      '<section class="card">' +
      '<div class="toolbar">' +
      tabsHtml +
      '<div class="field-row field-row-compact">' +
      '<input type="search" id="search-input" placeholder="Filter todos..." value="' +
      escapeHtml(state.search) +
      '">' +
      clearBtn +
      "</div>" +
      "</div>" +
      renderTodoRows(state.todos) +
      "</section>";

    const form = document.getElementById("add-todo-form");
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      const title = document.getElementById("new-todo-title").value.trim();
      const list = document.getElementById("new-todo-list").value;
      const priority = document.getElementById("new-todo-priority").value;
      try {
        const res = await postJson("/api/taskly_add_todo", {
          title: title,
          list: list,
          priority: priority,
          due_date: dueTodayOnly ? "today" : "upcoming",
        });
        showBanner("Added " + res.todo.id + ": " + res.todo.title, "success");
        await render();
      } catch (err) {
        showBanner(err.message, "error");
      }
    });

    root.querySelectorAll("[data-list]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        state.activeList = btn.getAttribute("data-list");
        render();
      });
    });

    const searchInput = document.getElementById("search-input");
    searchInput.addEventListener("change", function () {
      state.search = searchInput.value.trim();
      render();
    });

    const clearEl = document.getElementById("clear-completed-btn");
    if (clearEl) {
      clearEl.addEventListener("click", function () {
        handleClearCompleted(state.activeList);
      });
    }

    bindTodoHandlers(root);
  }

  async function renderLists(root) {
    await fetchTodos({});
    const counts = {};
    state.todos.forEach(function (item) {
      if (!counts[item.list]) counts[item.list] = { open: 0, done: 0 };
      counts[item.list][item.status === "done" ? "done" : "open"] += 1;
    });
    root.innerHTML =
      '<section class="card">' +
      '<div class="toolbar"><h2>Lists</h2>' +
      '<a href="/lists/new" data-nav="/lists/new" class="btn btn-primary btn-link">Create list</a>' +
      "</div>" +
      '<div class="list-grid">' +
      state.lists
        .map(function (lst) {
          const c = counts[lst.name] || { open: 0, done: 0 };
          return (
            '<div class="list-tile">' +
            "<h3>" +
            escapeHtml(lst.name) +
            "</h3>" +
            '<p class="muted">' +
            c.open +
            " open · " +
            c.done +
            " done</p>" +
            '<button type="button" class="btn open-list-btn" data-open-list="' +
            escapeHtml(lst.name) +
            '">Open list</button>' +
            "</div>"
          );
        })
        .join("") +
      "</div>" +
      "</section>";

    root.querySelectorAll(".open-list-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        state.activeList = btn.getAttribute("data-open-list");
        navigate("/");
      });
    });
  }

  async function renderNewList(root) {
    await fetchTodos({});
    root.innerHTML =
      '<section class="card">' +
      "<h2>Create a new list</h2>" +
      '<form id="new-list-form" class="field-row">' +
      '<input type="text" id="list-name-input" class="input-flex" placeholder="List name (e.g. Travel)" required>' +
      '<input type="text" id="list-color-input" value="#4f46e5" aria-label="Color">' +
      '<button type="submit" class="btn btn-primary">Create list</button>' +
      "</form>" +
      "</section>";

    document
      .getElementById("new-list-form")
      .addEventListener("submit", async function (event) {
        event.preventDefault();
        const name = document.getElementById("list-name-input").value.trim();
        const color = document.getElementById("list-color-input").value.trim();
        try {
          const res = await postJson("/api/taskly_create_list", {
            name: name,
            color: color || "#4f46e5",
          });
          state.activeList = res.list.name;
          showBanner("Created list " + res.list.name + ".", "success");
          navigate("/", { keepBanner: true });
        } catch (err) {
          showBanner(err.message, "error");
        }
      });
  }

  async function renderSettings(root) {
    await fetchTodos({});
    const prefs = loadPrefs();
    root.innerHTML =
      '<section class="card">' +
      "<h2>Settings</h2>" +
      '<p class="muted">Signed in as <strong>' +
      escapeHtml(currentUserEmail()) +
      "</strong> (browser session only).</p>" +
      '<form id="settings-form" class="field-row">' +
      '<label><input type="checkbox" id="pref-compact"' +
      (prefs.compact ? " checked" : "") +
      "> Compact view</label>" +
      '<button type="submit" class="btn btn-primary">Save preferences</button>' +
      "</form>" +
      "</section>";

    document
      .getElementById("settings-form")
      .addEventListener("submit", function (event) {
        event.preventDefault();
        savePrefs({ compact: document.getElementById("pref-compact").checked });
        showBanner("Preferences saved in this browser session.", "success");
      });
  }

  async function renderLogin(root) {
    await fetchTodos({});
    const active = currentUserEmail();
    root.innerHTML =
      '<section class="card">' +
      "<h2>Switch account</h2>" +
      '<p class="muted">Choose an active Taskly account for this browser session.</p>' +
      '<form id="login-form" class="field-row">' +
      '<select id="login-user-select" aria-label="Account">' +
      state.users
        .map(function (user) {
          const selected = user.email === active ? " selected" : "";
          return (
            '<option value="' +
            escapeHtml(user.email) +
            '"' +
            selected +
            ">" +
            escapeHtml(user.display_name + " (" + user.email + ")") +
            "</option>"
          );
        })
        .join("") +
      "</select>" +
      '<button type="submit" class="btn btn-primary">Sign in</button>' +
      "</form>" +
      "</section>";

    document
      .getElementById("login-form")
      .addEventListener("submit", function (event) {
        event.preventDefault();
        const email = document.getElementById("login-user-select").value;
        setCurrentUserEmail(email);
        showBanner("Signed in as " + email + ".", "success");
        navigate("/", { keepBanner: true });
      });
  }

  async function render() {
    const path = routePath();
    updateActiveNav(path);
    const root = document.getElementById("app");
    try {
      if (path === "/today") {
        await renderHome(root, true);
      } else if (path === "/lists") {
        await renderLists(root);
      } else if (path === "/lists/new") {
        await renderNewList(root);
      } else if (path === "/settings") {
        await renderSettings(root);
      } else if (path === "/login") {
        await renderLogin(root);
      } else {
        await renderHome(root, false);
      }
    } catch (err) {
      showBanner(err.message, "error");
    }
  }

  document.addEventListener("click", function (event) {
    const link = event.target.closest("[data-nav]");
    if (!link) return;
    event.preventDefault();
    navigate(link.getAttribute("data-nav"));
  });

  window.addEventListener("popstate", function () {
    render();
  });

  render();
})();
