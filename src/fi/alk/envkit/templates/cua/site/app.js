(function () {
  "use strict";

  const state = { cards: [] };

  function escapeHtml(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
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

  function routePath() {
    return window.location.pathname || "/";
  }

  function updateActiveNav(path) {
    document.querySelectorAll("[data-nav]").forEach(function (link) {
      if (link.getAttribute("data-nav") === path) {
        link.classList.add("active");
      } else {
        link.classList.remove("active");
      }
    });
  }

  function navigate(path) {
    window.history.pushState({}, "", path);
    showBanner("", "");
    render();
  }

  function renderCards(cards) {
    if (!cards.length) {
      return '<p class="muted">No cards match this filter.</p>';
    }
    return (
      '<ul class="card-list">' +
      cards
        .map(function (card) {
          const done = card.status === "done";
          const nextStatus = done ? "open" : "done";
          return (
            '<li class="card-row ' +
            (done ? "card-done" : "") +
            '" data-card-id="' +
            escapeHtml(card.id) +
            '">' +
            "<div>" +
            '<div class="card-title">' +
            escapeHtml(card.title) +
            "</div>" +
            '<div class="card-meta">' +
            escapeHtml(card.id) +
            " · " +
            escapeHtml(card.column_name) +
            " · " +
            escapeHtml(card.status) +
            "</div>" +
            (card.note ? '<div class="card-note">' + escapeHtml(card.note) + "</div>" : "") +
            "</div>" +
            '<div class="card-actions">' +
            '<button type="button" data-toggle="' +
            escapeHtml(card.id) +
            '" data-next="' +
            nextStatus +
            '">' +
            (done ? "Reopen" : "Mark done") +
            "</button>" +
            '<button type="button" data-delete="' +
            escapeHtml(card.id) +
            '">Delete</button>' +
            "</div>" +
            "</li>"
          );
        })
        .join("") +
      "</ul>"
    );
  }

  function renderNewForm() {
    return (
      '<h2>New card</h2>' +
      '<form id="new-card-form" class="form-grid">' +
      '<label>Title<input name="title" required></label>' +
      '<label>Column<input name="column" value="Work" required></label>' +
      '<label>Note<textarea name="note" rows="3"></textarea></label>' +
      '<button type="submit">Add card</button>' +
      "</form>"
    );
  }

  async function render() {
    const path = routePath();
    updateActiveNav(path);
    const root = document.getElementById("app");
    if (!root) return;

    if (path === "/new") {
      root.innerHTML = renderNewForm();
      const form = document.getElementById("new-card-form");
      if (form) {
        form.addEventListener("submit", async function (event) {
          event.preventDefault();
          const formData = new FormData(form);
          try {
            const added = await postJson("/api/board_add_card", {
              title: String(formData.get("title") || "").trim(),
              column: String(formData.get("column") || "").trim(),
              note: String(formData.get("note") || "").trim(),
            });
            showBanner("Added card " + added.card.id + ".", "success");
            window.history.pushState({}, "", "/");
            await render();
          } catch (err) {
            showBanner(err.message, "error");
          }
        });
      }
      return;
    }

    const filters = {};
    if (path === "/open") filters.status = "open";
    if (path === "/done") filters.status = "done";

    try {
      const result = await postJson("/api/board_list_cards", filters);
      state.cards = result.cards || [];
      root.innerHTML = renderCards(state.cards);
      root.querySelectorAll("[data-toggle]").forEach(function (button) {
        button.addEventListener("click", async function () {
          try {
            await postJson("/api/board_set_status", {
              card_id: button.getAttribute("data-toggle"),
              status: button.getAttribute("data-next"),
            });
            showBanner("Updated card status.", "success");
            await render();
          } catch (err) {
            showBanner(err.message, "error");
          }
        });
      });
      root.querySelectorAll("[data-delete]").forEach(function (button) {
        button.addEventListener("click", async function () {
          try {
            await postJson("/api/board_delete_card", {
              card_id: button.getAttribute("data-delete"),
            });
            showBanner("Deleted card.", "success");
            await render();
          } catch (err) {
            showBanner(err.message, "error");
          }
        });
      });
    } catch (err) {
      root.innerHTML = '<p class="muted">Failed to load cards.</p>';
      showBanner(err.message, "error");
    }
  }

  document.addEventListener("click", function (event) {
    const link = event.target.closest("[data-nav]");
    if (!link) return;
    event.preventDefault();
    navigate(link.getAttribute("data-nav"));
  });

  window.addEventListener("popstate", render);
  render();
})();
