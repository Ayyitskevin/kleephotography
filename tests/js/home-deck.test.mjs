import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";

const behaviors = fs.readFileSync(new URL("../../static/behaviors.js", import.meta.url), "utf8");

class Classes {
  constructor(initial = []) {
    this.values = new Set(initial);
  }
  contains(name) {
    return this.values.has(name);
  }
  add(name) {
    this.values.add(name);
  }
  remove(name) {
    this.values.delete(name);
  }
  toggle(name, force) {
    if (force === undefined) {
      if (this.values.has(name)) this.values.delete(name);
      else this.values.add(name);
      return this.values.has(name);
    }
    if (force) this.values.add(name);
    else this.values.delete(name);
    return !!force;
  }
}

class Node {
  constructor(tag, { classes = [], attrs = {} } = {}) {
    this.tag = tag;
    this.classList = new Classes(classes);
    this.attrs = { ...attrs };
    this.children = [];
    this.parentNode = null;
    this.listeners = new Map();
    this.style = { transform: "" };
    this.textContent = "";
    this.hidden = false;
  }
  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  hasAttribute(name) {
    return Object.hasOwn(this.attrs, name);
  }
  getAttribute(name) {
    return this.hasAttribute(name) ? this.attrs[name] : null;
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  emit(type, ev) {
    for (const fn of this.listeners.get(type) || []) fn(ev);
  }
  matches(sel) {
    if (sel === ".sr-deckcard.is-current") {
      return this.classList.contains("sr-deckcard") && this.classList.contains("is-current");
    }
    if (sel === "form.sr-deckcard-snooze") {
      return this.tag === "form" && this.classList.contains("sr-deckcard-snooze");
    }
    return false;
  }
  closest(sel) {
    for (let n = this; n; n = n.parentNode) {
      if (n.matches(sel)) return n;
    }
    return null;
  }
  querySelector(sel) {
    for (const child of this.children) {
      if (child.matches(sel)) return child;
      const hit = child.querySelector(sel);
      if (hit) return hit;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    for (const child of this.children) {
      if (sel === ".sr-deckcard" && child.classList.contains("sr-deckcard")) out.push(child);
      out.push(...child.querySelectorAll(sel));
    }
    return out;
  }
}

function buildDeck(cardSpecs) {
  const body = new Node("body", { classes: ["sr-admin"] });
  const deck = new Node("div", { attrs: { "data-deck-swipe": "" } });
  const nav = new Node("div", { attrs: { "data-deck-nav": "" } });
  const prev = new Node("button", { attrs: { "data-deck-prev": "" } });
  const count = new Node("span", { attrs: { "data-deck-count": "" } });
  const next = new Node("button", { attrs: { "data-deck-next": "" } });
  const hint = new Node("p", { attrs: { "data-deck-hint": "" } });
  const submitted = [];

  const cards = cardSpecs.map((spec) => {
    const attrs = { "data-deck-lane": spec.lane };
    if (spec.readonly) attrs["data-deck-readonly"] = "";
    const card = new Node("div", { classes: ["sr-deckcard"], attrs });
    if (spec.snooze) {
      const form = new Node("form", { classes: ["sr-deckcard-snooze"] });
      form.requestSubmit = () => submitted.push(spec.id);
      form.submit = () => submitted.push(spec.id);
      card.appendChild(form);
    }
    deck.appendChild(card);
    return card;
  });

  const byAttr = {
    "[data-deck-swipe]": deck,
    "[data-deck-nav]": nav,
    "[data-deck-hint]": hint,
    "[data-deck-count]": count,
    "[data-deck-prev]": prev,
    "[data-deck-next]": next,
  };
  const timers = [];
  const document = {
    body,
    listeners: new Map(),
    addEventListener: Node.prototype.addEventListener,
    querySelector: (sel) => byAttr[sel] || null,
    querySelectorAll: () => [],
    getElementById: () => null,
  };
  const window = {
    document,
    listeners: new Map(),
    addEventListener: Node.prototype.addEventListener,
    matchMedia: () => ({ matches: true, addEventListener() {} }),
    setTimeout: (fn) => {
      timers.push(fn);
      return timers.length;
    },
    clearTimeout: () => {},
  };
  window.window = window;

  vm.createContext(window);
  vm.runInContext(behaviors, window, { filename: "static/behaviors.js" });

  const swipe = (card, dx) => {
    const start = { identifier: 1, clientX: 200, clientY: 100 };
    const end = { identifier: 1, clientX: 200 + dx, clientY: 102 };
    deck.emit("touchstart", { touches: [start], target: card });
    deck.emit("touchmove", { touches: [end], target: card });
    deck.emit("touchend", { changedTouches: [end], target: card });
    while (timers.length) timers.shift()();
  };

  return { cards, hint, count, prev, next, submitted, swipe };
}

test("prospect cards never label swipe as done or snooze and never submit on swipe", () => {
  const { cards, hint, count, next, submitted, swipe } = buildDeck([
    { id: "inv-1", lane: "money", snooze: true, readonly: false },
    { id: "pros-1", lane: "prospect", snooze: false, readonly: true },
    { id: "pros-2", lane: "prospect", snooze: true, readonly: true },
  ]);

  // First card is an invoice nudge with a snooze form.
  assert.equal(count.textContent, "1 of 3");
  assert.match(hint.textContent, /done/i);
  assert.match(hint.textContent, /snooze/i);

  // Stepping to the prospect card switches the hint away from done/snooze.
  next.emit("click", {});
  assert.equal(count.textContent, "2 of 3");
  assert.doesNotMatch(hint.textContent, /done/i);
  assert.doesNotMatch(hint.textContent, /snooze/i);
  assert.match(hint.textContent, /Review/);

  // Swiping left advances to the next card without submitting anything.
  swipe(cards[1], -120);
  assert.equal(submitted.length, 0);
  assert.equal(count.textContent, "3 of 3");

  // Even if a snooze form were present inside a readonly card, swipe never submits it.
  swipe(cards[2], 120);
  assert.equal(submitted.length, 0);
  assert.equal(count.textContent, "2 of 3");
});

test("invoice card swipe still submits its snooze form", () => {
  const { cards, submitted, swipe } = buildDeck([
    { id: "inv-1", lane: "money", snooze: true, readonly: false },
  ]);
  swipe(cards[0], -120);
  assert.deepEqual(submitted, ["inv-1"]);
});
