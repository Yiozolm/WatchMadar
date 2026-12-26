// Loads web/app.js into a sandbox with a minimal stand-in for the page, so its
// functions can be called from Node. Elements only remember what is written to
// them; <select> elements also parse their options, starting with index.html's.
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const WEB = path.resolve(__dirname, "..", "..", "web");

const unescapeHtml = (text) =>
  text.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"').replace(/&#039;/g, "'").replace(/&amp;/g, "&");

function parseOptions(html) {
  return [...html.matchAll(/<option value="([^"]*)"([^>]*)>([^<]*)<\/option>/g)].map((m) => ({
    value: unescapeHtml(m[1]),
    defaultSelected: /\sselected/.test(m[2]),
    limit: /\sdata-limit/.test(m[2]),
    text: unescapeHtml(m[3]),
    disabled: false,
  }));
}

class FakeElement {
  constructor() {
    this.textContent = "";
    this.className = "";
    this.hidden = false;
    this.dataset = {};
    this.style = {};
    this.offsetHeight = 0;
    this.classList = { add() {}, remove() {}, toggle() {}, contains: () => false };
    this.options = [];
    this.listeners = {};
    this._html = "";
    this._value = "";
  }
  get innerHTML() {
    return this._html;
  }
  set innerHTML(html) {
    this._html = html;
    this.options = parseOptions(html);
    if (this.options.length) this._value = (this.options.find((o) => o.defaultSelected) || this.options[0]).value;
  }
  get value() {
    return this._value;
  }
  // Like a real <select>: a value without an option selects nothing.
  set value(value) {
    this._value = !this.options.length || this.options.some((o) => o.value === value) ? String(value) : "";
  }
  insertAdjacentHTML(_position, html) {
    this.options.unshift(...parseOptions(html));
  }
  querySelector(selector) {
    if (selector !== "option[data-limit]") throw new Error(`not supported here: ${selector}`);
    const option = this.options.find((o) => o.limit);
    const remove = () => {
      this.options.splice(this.options.indexOf(option), 1);
      if (this._value === option.value) this._value = this.options[0].value; // the browser selects another one
    };
    return option && { remove };
  }
  addEventListener(type, handler) {
    (this.listeners[type] ||= []).push(handler);
  }
  dispatch(type) {
    (this.listeners[type] || []).forEach((handler) => handler({ target: this }));
  }
  appendChild() {}
  remove() {}
  scrollTo() {}
  focus() {}
  setAttribute() {}
  removeAttribute() {}
}

function loadApp() {
  const elements = new Map();
  const element = (selector) => {
    if (!elements.has(selector)) elements.set(selector, new FakeElement());
    return elements.get(selector);
  };
  const index = fs.readFileSync(path.join(WEB, "index.html"), "utf8");
  for (const [, id, options] of index.matchAll(/<select[^>]*\sid="([^"]+)"[^>]*>([\s\S]*?)<\/select>/g)) {
    element(`#${id}`).innerHTML = options;
  }
  for (const [tag, id] of index.matchAll(/<input[^>]*\sid="([^"]+)"[^>]*>/g)) {
    element(`#${id}`).value = /\svalue="([^"]*)"/.exec(tag)?.[1] || "";
  }

  const context = vm.createContext({
    console,
    document: {
      body: new FakeElement(),
      documentElement: new FakeElement(),
      querySelector: element,
      querySelectorAll: () => [],
      createElement: () => new FakeElement(),
      addEventListener() {},
    },
    window: { innerHeight: 1000, location: { hash: "" }, addEventListener() {} },
    localStorage: { getItem: () => null, setItem() {} },
    history: { replaceState() {}, pushState() {} },
    navigator: {},
    fetch: () => new Promise(() => {}),
    setInterval: () => 0,
    clearInterval() {},
    setTimeout: () => 0,
    clearTimeout() {},
  });
  vm.runInContext(fs.readFileSync(path.join(WEB, "app.js"), "utf8"), context, { filename: "app.js" });
  // "state" is a const in the script and therefore not a property of the context.
  return { app: context, state: vm.runInContext("state", context), element };
}

module.exports = { loadApp };
