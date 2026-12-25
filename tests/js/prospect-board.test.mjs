import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";

const script = fs.readFileSync(new URL("../../static/prospect-board.js", import.meta.url), "utf8");

class ClassList {
  constructor(initial = []) { this.set = new Set(initial); }
  add(c) { this.set.add(c); }
  remove(c) { this.set.delete(c); }
  contains(c) { return this.set.has(c); }
}

class El {
  constructor(tag, attrs = {}, classes = []) {
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.id = attrs.id || "";
    this.classList = new ClassList(classes);
    this.dataset = {};
    for (const [k, v] of Object.entries(attrs)) {
      if (k.startsWith("data-")) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        this.dataset[camel] = v;
      }
    }
    this.parentNode = null;
    this.children = [];
    this.innerHTML = "";
    this.textContent = "";
    this.focused = false;
  }
  append(child) { child.parentNode = this; this.children.push(child); return child; }
  hasAttribute(name) { return Object.hasOwn(this.attrs, name); }
  getAttribute(name) { return this.hasAttribute(name) ? this.attrs[name] : null; }
  focus() { this.focused = true; }
  contains(node) {
    for (let n = node; n; n = n.parentNode) if (n === this) return true;
    return false;
  }
  _matchesSingle(sel) {
    const s = sel.trim();
    if (s === "[data-prospect-board]") return this.hasAttribute("data-prospect-board");
    if (s === "[data-pb-card]") return this.hasAttribute("data-pb-card");
    if (s === "[data-goto-ignore]") return this.hasAttribute("data-goto-ignore");
    if (s === "[data-pb-alert]") return this.hasAttribute("data-pb-alert");
    if (s === "[data-pb-alert-dismiss]") return this.hasAttribute("data-pb-alert-dismiss");
    if (["[data-pb-log]", "[data-pb-log-focus]", "[data-pb-log-error]", "[data-pb-log-cancel]"].includes(s)) {
      return this.hasAttribute(s.slice(1, -1));
    }
    if (s === "[data-swap-focus]") return this.hasAttribute("data-swap-focus");
    if (s === ".pb-col") return this.classList.contains("pb-col");
    if (s === ".pb-col-body[data-lane]") return this.classList.contains("pb-col-body") && this.hasAttribute("data-lane");
    return false;
  }
  matches(selector) {
    const parts = selector.trim().split(/\s+/);
    if (parts.length === 1) return this._matchesSingle(parts[0]);
    if (!this._matchesSingle(parts[parts.length - 1])) return false;
    let cur = this.parentNode;
    for (let i = parts.length - 2; i >= 0; i--) {
      while (cur && !cur._matchesSingle(parts[i])) cur = cur.parentNode;
      if (!cur) return false;
      cur = cur.parentNode;
    }
    return true;
  }
  closest(selector) {
    for (let node = this; node; node = node.parentNode) {
      if (node.matches && node.matches(selector)) return node;
    }
    return null;
  }
  querySelector(sel) {
    for (const ch of this.children) {
      if (ch._matchesSingle(sel) || (sel === "p" && ch.tagName === "P")) return ch;
      const found = ch.querySelector(sel);
      if (found) return found;
    }
    return null;
  }
}

function harness({ narrow = false, active = false } = {}) {
  const listeners = new Map();
  const htmxCalls = [];
  const toasts = [];
  let reloaded = false;

  const board = new El("div", {
    id: "prospect-board",
    "data-prospect-board": "/admin/studio/prospects/{pid}/board-move",
    "data-board-q": "bistro",
    "data-board-specialty": "fb",
    "data-board-show-held": "1",
  });
  const statusBanner = board.append(new El("p", { "data-swap-focus": "" }));
  const colResearch = board.append(new El("section", { "data-lane": "research" }, ["pb-col"]));
  const bodyResearch = colResearch.append(new El("div", { "data-lane": "research" }, ["pb-col-body"]));
  const card = bodyResearch.append(
    new El("article", { "data-pb-card": "", "data-pid": "17", "data-lane": "research", "data-qualification": "unreviewed" }, ["pb-card"]),
  );
  const colReady = board.append(new El("section", { "data-lane": "ready" }, ["pb-col"]));
  const bodyReady = colReady.append(new El("div", { "data-lane": "ready" }, ["pb-col-body"]));

  const alertHost = new El("div", { id: "prospect-board-alert" });
  const alertBox = alertHost.append(new El("div", { "data-pb-alert": "" }));
  const alertP = alertBox.append(new El("p"));
  alertP.textContent = "Handed off requires the reviewed opportunity handoff form.";
  const dismissBtn = alertBox.append(new El("button", { "data-pb-alert-dismiss": "" }));

  const logHost = new El("div", { id: "prospect-board-log" });
  const filters = new El("details", { open: "", "data-pb-filters": "", ...(active ? { "data-active": "" } : {}) });
  filters.removeAttribute = (name) => { delete filters.attrs[name]; };

  const document = {
    querySelector(sel) {
      if (sel === "[data-pb-filters]") return filters;
      if (sel === "[data-pb-log]") return logHost.querySelector(sel);
      return null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    querySelectorAll(sel) {
      if (sel === ".pb-col.is-drop-over") return [colResearch, colReady].filter((c) => c.classList.contains("is-drop-over"));
      if (sel === ".pb-card.is-moving") return card.classList.contains("is-moving") ? [card] : [];
      return [];
    },
    getElementById(id) {
      if (id === "prospect-board-alert") return alertHost;
      if (id === "prospect-board") return board;
      if (id === "prospect-board-log") return logHost;
      return null;
    },
  };
  const window = {
    document,
    htmx: { ajax(method, url, opts) { htmxCalls.push({ method, url, opts }); } },
    miseToast(msg, kind) { toasts.push({ msg, kind }); },
    matchMedia: () => ({ matches: narrow }),
    location: { reload() { reloaded = true; } },
    setTimeout(fn) { fn(); return 0; },
  };
  window.window = window;
  vm.createContext(window);
  vm.runInContext(script, window, { filename: "static/prospect-board.js" });

  const emit = (type, ev) => {
    for (const fn of listeners.get(type) || []) fn(ev);
    return ev;
  };
  return {
    window,
    board,
    statusBanner,
    card,
    bodyResearch,
    bodyReady,
    alertHost,
    alertBox,
    dismissBtn,
    logHost,
    filters,
    htmxCalls,
    toasts,
    get reloaded() { return reloaded; },
    emit,
  };
}

test("dragging to a different lane posts board-move via htmx without moving DOM prematurely", () => {
  const h = harness();
  h.emit("dragstart", { target: h.card, dataTransfer: { setData() {} }, preventDefault() {} });
  h.emit("drop", { target: h.bodyReady, preventDefault() {} });

  assert.equal(h.htmxCalls.length, 1);
  assert.equal(h.htmxCalls[0].method, "POST");
  assert.equal(h.htmxCalls[0].url, "/admin/studio/prospects/17/board-move");
  assert.deepEqual({ ...h.htmxCalls[0].opts.values }, {
    to: "ready",
    expected: "unreviewed",
    q: "bistro",
    specialty: "fb",
    show_held: "1",
  });
  assert.equal(h.card.parentNode, h.bodyResearch);
  assert.equal(h.card.classList.contains("is-moving"), true);
});

test("dropping on the same lane is a no-op", () => {
  const h = harness();
  h.emit("dragstart", { target: h.card, dataTransfer: { setData() {} }, preventDefault() {} });
  h.emit("drop", { target: h.bodyResearch, preventDefault() {} });
  assert.equal(h.htmxCalls.length, 0);
});

test("409 refusal enables swap without reload and focuses alert with warn toast", () => {
  const h = harness();
  h.card.classList.add("is-moving");
  const beforeEv = {
    detail: {
      xhr: { status: 409, getResponseHeader: (k) => (k === "X-Prospect-Board-Refusal" ? "1" : null) },
      shouldSwap: false,
      isError: true,
      target: h.alertHost,
    },
  };
  h.emit("htmx:beforeSwap", beforeEv);
  assert.equal(beforeEv.detail.shouldSwap, true);
  assert.equal(beforeEv.detail.isError, false);
  assert.equal(h.card.classList.contains("is-moving"), false);
  assert.equal(h.reloaded, false);

  h.emit("htmx:afterSwap", { detail: { target: h.alertHost } });
  assert.equal(h.alertBox.focused, true);
  assert.equal(h.toasts.length, 1);
  assert.equal(h.toasts[0].kind, "warn");
  assert.match(h.toasts[0].msg, /reviewed opportunity handoff/);

  h.emit("click", { target: h.dismissBtn });
  assert.equal(h.alertHost.innerHTML, "");
});

test("successful board swap clears prior refusal banner and focuses the LIVE board after outerHTML swap", () => {
  const h = harness();
  const detachedOldBoard = new El("div", { id: "prospect-board" });
  const detachedStatus = detachedOldBoard.append(new El("p", { "data-swap-focus": "" }));
  h.alertHost.innerHTML = "<div role='alert'>old</div>";
  h.emit("htmx:afterSwap", { detail: { target: detachedOldBoard } });
  assert.equal(h.alertHost.innerHTML, "");
  assert.equal(detachedStatus.focused, false);
  assert.equal(h.statusBanner.focused, true);
});

function openLog(h, { error = false } = {}) {
  const dialog = h.logHost.append(new El("dialog", { "data-pb-log": "", open: "" }));
  dialog.removeAttribute = (name) => { delete dialog.attrs[name]; };
  dialog.showModal = () => { dialog.modal = true; };
  dialog.close = () => { dialog.closed = true; };
  dialog.heading = dialog.append(new El("h2", { "data-pb-log-focus": "" }));
  if (error) dialog.error = dialog.append(new El("p", { "data-pb-log-error": "" }));
  h.emit("htmx:afterSwap", { detail: { target: h.logHost } });
  return dialog;
}

test("the log form opens as a modal and focuses its error when a save was refused", () => {
  const fresh = harness();
  fresh.card.classList.add("is-moving");
  const dialog = openLog(fresh);
  assert.equal(dialog.modal, true);
  assert.equal(dialog.heading.focused, true);
  assert.equal(fresh.card.classList.contains("is-moving"), false);

  const refused = openLog(harness(), { error: true });
  assert.equal(refused.error.focused, true);
  assert.equal(refused.heading.focused, false);
});

test("a saved log closes the form, and Cancel closes it without leaving the page", () => {
  const h = harness();
  const dialog = openLog(h);
  h.emit("htmx:afterSwap", { detail: { target: new El("div", { id: "prospect-board" }) } });
  assert.equal(dialog.closed, true);
  assert.equal(h.toasts.at(-1).kind, "ok");

  const other = harness();
  const open = openLog(other);
  const cancel = open.append(new El("a", { "data-pb-log-cancel": "" }));
  let prevented = false;
  other.emit("click", { target: cancel, preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(open.closed, true);
});

test("filters fold on a phone unless one is in use", () => {
  assert.equal(harness().filters.hasAttribute("open"), true);
  assert.equal(harness({ narrow: true }).filters.hasAttribute("open"), false);
  assert.equal(harness({ narrow: true, active: true }).filters.hasAttribute("open"), true);
});
