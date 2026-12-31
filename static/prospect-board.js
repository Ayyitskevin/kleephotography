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
    } else if (target.id === "prospect-board-log") {
      clearMovingState();
      openLog();
    } else if (target.id === "prospect-board") {
      clearMovingState();
      closeLog();
      var alertHost = document.getElementById("prospect-board-alert");
      if (alertHost) alertHost.innerHTML = "";
      /* After an outerHTML swap, htmx 1.9 passes the detached old element as detail.target;
         always re-query the live #prospect-board in the document before focusing. */
      var liveBoard = document.getElementById("prospect-board");
      if (liveBoard) {
        var statusEl = liveBoard.querySelector("[data-swap-focus]");
        if (statusEl && statusEl.focus) {
          /* Keep Kevin's place in a long column; the toast carries the message there. */
          statusEl.focus({ preventScroll: true });
          if (window.miseToast) window.miseToast(statusEl.textContent.trim(), "ok");
        } else if (liveBoard.focus) {
          liveBoard.focus({ preventScroll: false });
        }
      }
    }
  });

  /* The log form arrives as an open <dialog>. Reopen it as a modal so it keeps the
     page behind it in place, traps focus and closes on Escape. */
  function openLog() {
    var dialog = document.querySelector("[data-pb-log]");
    if (!dialog || !dialog.showModal) return;
    dialog.removeAttribute("open");
    dialog.showModal();
    var form = dialog.querySelector("form");
    if (form) syncNextStep(form, false);
    var focus = dialog.querySelector("[data-pb-log-error]") || dialog.querySelector("[data-pb-log-focus]");
    if (focus) focus.focus();
  }

  function closeLog() {
    var host = document.getElementById("prospect-board-log");
    if (!host) return;
    var dialog = host.querySelector("[data-pb-log]");
    if (dialog && dialog.close) dialog.close();
    host.innerHTML = "";
  }

  /* The next-step boxes belong to "Done, set the next one" when a step is pending.
     Off otherwise, so nothing typed there can be mistaken for saved. */
  function syncNextStep(form, chosen) {
    var picked = form.querySelector("[name=task_choice]:checked");
    var single = form.querySelector("[name=task_choice][type=hidden]");
    var due = form.querySelector("[data-pb-log-due]");
    if (!due) return;
    var on = !!single || (!!picked && picked.value === "done_next");
    form.querySelectorAll("[data-pb-log-next] input, [data-pb-log-next] select").forEach(function (field) {
      field.disabled = !on;
    });
    if (!on) due.value = "";
    else if (chosen && !due.value) due.value = due.getAttribute("data-pb-log-due");
  }

  document.addEventListener("change", function (ev) {
    var field = ev.target;
    if (!field || !field.matches) return;
    if (field.matches("[data-pb-log] [name=task_choice]")) {
      syncNextStep(field.form, true);
    } else if (field.matches("[data-pb-log-happened]")) {
      /* "They said no" closes the prospect, so a next step would be refused. */
      var option = field.options[field.selectedIndex];
      if (!option || !option.closest("[data-pb-log-no]")) return;
      var done = field.form.querySelector("[name=task_choice][value=done]");
      var next = field.form.querySelector("[name=task_choice][value=done_next]");
      if (next && next.checked && done) done.checked = true;
      var due = field.form.querySelector("[data-pb-log-due]");
      if (due) due.value = "";
      syncNextStep(field.form, false);
    }
  });

  var filters = document.querySelector("[data-pb-filters]");
  if (filters && window.matchMedia && window.matchMedia("(max-width: 650px)").matches &&
      !filters.hasAttribute("data-active")) {
    filters.removeAttribute("open");
  }
  openLog();

  document.addEventListener("htmx:responseError", function () { clearMovingState(); });
  document.addEventListener("htmx:sendError", function () { clearMovingState(); });

  document.addEventListener("click", function (ev) {
    var cancel = ev.target && ev.target.closest ? ev.target.closest("[data-pb-log-cancel]") : null;
    if (cancel) {
      ev.preventDefault();
      closeLog();
      return;
    }
    var dismiss = ev.target && ev.target.closest ? ev.target.closest("[data-pb-alert-dismiss]") : null;
    if (!dismiss) return;
    var host = document.getElementById("prospect-board-alert");
    if (host) host.innerHTML = "";
  });
})();
