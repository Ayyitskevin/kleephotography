/* Delegated drag-and-drop & honest 409 refusal handling for the Outbound Sales Kanban Board.
   Isolated from #studio-board / .studio-row / studio-map.js so project pipeline behavior is untouched.
   Never leaves an optimistic card stranded in a refused column, and never reloads away a refusal message. */
(function () {
  "use strict";

  var dragging = null;

  function clearDropHighlights() {
    document.querySelectorAll(".pb-col.is-drop-over").forEach(function (col) {
      col.classList.remove("is-drop-over");
    });
  }

  function clearMovingState() {
    document.querySelectorAll(".pb-card.is-moving").forEach(function (card) {
      card.classList.remove("is-moving");
    });
  }

  document.addEventListener("dragstart", function (ev) {
    var card = ev.target && ev.target.closest ? ev.target.closest("[data-prospect-board] [data-pb-card]") : null;
    if (!card) return;
    if (ev.target.closest && ev.target.closest("[data-goto-ignore]")) {
      ev.preventDefault();
      return;
    }
    dragging = card;
    window.__stuDragged = true;
    card.classList.add("is-dragging");
    if (ev.dataTransfer) {
      ev.dataTransfer.effectAllowed = "move";
      try { ev.dataTransfer.setData("text/plain", card.dataset.pid || ""); } catch (_) {}
    }
  });

  document.addEventListener("dragend", function () {
    if (dragging) dragging.classList.remove("is-dragging");
    dragging = null;
    clearDropHighlights();
    window.setTimeout(function () { window.__stuDragged = false; }, 0);
  });

  document.addEventListener("dragover", function (ev) {
    if (!dragging) return;
    var body = ev.target && ev.target.closest ? ev.target.closest("[data-prospect-board] .pb-col-body[data-lane]") : null;
    if (!body) return;
    ev.preventDefault();
    if (ev.dataTransfer) ev.dataTransfer.dropEffect = "move";
    clearDropHighlights();
    var col = body.closest(".pb-col");
    if (col) col.classList.add("is-drop-over");
  });

  document.addEventListener("dragleave", function (ev) {
    var body = ev.target && ev.target.closest ? ev.target.closest("[data-prospect-board] .pb-col-body[data-lane]") : null;
    if (!body) return;
    if (!body.contains(ev.relatedTarget)) {
      var col = body.closest(".pb-col");
      if (col) col.classList.remove("is-drop-over");
    }
  });

  document.addEventListener("drop", function (ev) {
    var body = ev.target && ev.target.closest ? ev.target.closest("[data-prospect-board] .pb-col-body[data-lane]") : null;
    if (!body || !dragging) return;
    ev.preventDefault();
    clearDropHighlights();

    var card = dragging;
    dragging = null;
    var board = body.closest("[data-prospect-board]");
    if (!board) return;

    var targetLane = body.getAttribute("data-lane") || "";
    var currentLane = card.getAttribute("data-lane") || "";
    if (!targetLane || targetLane === currentLane) return;

    var pid = card.getAttribute("data-pid") || "";
    var templateUrl = board.getAttribute("data-prospect-board") || "";
    if (!pid || !templateUrl) return;
    var url = templateUrl.replace("{pid}", encodeURIComponent(pid));

    var values = {
      to: targetLane,
      expected: card.getAttribute("data-qualification") || "",
      q: board.getAttribute("data-board-q") || "",
      specialty: board.getAttribute("data-board-specialty") || "",
      show_held: board.getAttribute("data-board-show-held") || ""
    };

    card.classList.add("is-moving");
    if (window.htmx) {
      window.htmx.ajax("POST", url, {
        values: values,
        target: "#prospect-board",
        swap: "outerHTML"
      });
    } else {
      var fd = new FormData();
      Object.keys(values).forEach(function (k) { fd.append(k, values[k]); });
      fetch(url, { method: "POST", body: fd, credentials: "same-origin" })
        .then(function () { window.location.reload(); })
        .catch(function () { clearMovingState(); });
    }
  });

  /* Handle structured 409/400 refusals from /board-move without reloading or losing focus.
     The server sends HX-Retarget: #prospect-board-alert and HX-Reswap: innerHTML so htmx 1.9
     replaces only the inner banner (preserving #prospect-board-alert across repeated refusals). */
  document.addEventListener("htmx:beforeSwap", function (ev) {
    var xhr = ev.detail && ev.detail.xhr;
    if (!xhr) return;
    var isRefusal = xhr.getResponseHeader && xhr.getResponseHeader("X-Prospect-Board-Refusal") === "1";
    if (!isRefusal) return;
    clearMovingState();
    ev.detail.shouldSwap = true;
    ev.detail.isError = false;
  });

  document.addEventListener("htmx:afterSwap", function (ev) {
    var target = ev.detail && ev.detail.target;
    if (!target) return;
    if (target.id === "prospect-board-alert") {
      var alertEl = target.querySelector("[data-pb-alert]");
      if (alertEl) {
        alertEl.focus({ preventScroll: false });
        var textEl = alertEl.querySelector("p");
        if (textEl && window.miseToast) {
          window.miseToast(textEl.textContent.trim(), "warn");
        }
      }
    } else if (target.id === "prospect-board") {
      clearMovingState();
      var alertHost = document.getElementById("prospect-board-alert");
      if (alertHost) alertHost.innerHTML = "";
      /* After an outerHTML swap, htmx 1.9 passes the detached old element as detail.target;
         always re-query the live #prospect-board in the document before focusing. */
      var liveBoard = document.getElementById("prospect-board");
      if (liveBoard) {
        var statusEl = liveBoard.querySelector("[data-swap-focus]");
        if (statusEl && statusEl.focus) {
          statusEl.focus({ preventScroll: false });
        } else if (liveBoard.focus) {
          liveBoard.focus({ preventScroll: false });
        }
      }
    }
  });

  document.addEventListener("htmx:responseError", function () { clearMovingState(); });
  document.addEventListener("htmx:sendError", function () { clearMovingState(); });

  document.addEventListener("click", function (ev) {
    var dismiss = ev.target && ev.target.closest ? ev.target.closest("[data-pb-alert-dismiss]") : null;
    if (!dismiss) return;
    var host = document.getElementById("prospect-board-alert");
    if (host) host.innerHTML = "";
  });
})();
