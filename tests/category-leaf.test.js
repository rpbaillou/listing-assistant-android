/* apk-v69 node tests for the leaf warning next to the category
 * field (static/app.js). Loads the REAL app.js in a vm with
 * a REAL-browser-faithful DOM, same harness as
 * tests/reanalyze-prompt.test.js.
 * Covers: the warning is hidden with no category and with a leaf
 * category; it shows with the plain Suggest message for a saved
 * parent category (184645); a failed check stays quiet (the
 * pre-publish check is the backstop); a manual edit re-checks; a
 * Suggest pick clears the warning; a slow reply for an old number
 * never overwrites the warning for the current one.
 * Run: node tests/category-leaf.test.js (exit 0 = pass). */
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const APP_JS = path.join(__dirname, "..",
  "app/src/main/python/static/app.js");
const SRC = fs.readFileSync(APP_JS, "utf8");

/* ---- faithful HTMLCollection stand-in (from draft-sections.test.js) ---- */
function makeCollection(backing) {
  const coll = {};
  for (let i = 0; i < 64; i++) {
    Object.defineProperty(coll, String(i), {
      get() { return backing[i]; }, enumerable: true, configurable: true,
    });
  }
  Object.defineProperty(coll, "length", {
    get() { return backing.length; }, enumerable: true, configurable: true,
  });
  coll.item = (i) => backing[i] || null;
  coll.namedItem = () => null;
  return coll;
}

function makeClassList() {
  const set = new Set();
  return {
    add(c) { set.add(c); },
    remove(c) { set.delete(c); },
    toggle(c, force) {
      if (force === undefined) { set.has(c) ? set.delete(c) : set.add(c); }
      else if (force) set.add(c);
      else set.delete(c);
    },
    contains(c) { return set.has(c); },
  };
}

function makeEl(id, tag) {
  const kids = [];
  const listeners = {};
  const attrs = {};
  const el = {
    _kids: kids,
    _listeners: listeners,
    _attrs: attrs,
    _value: "",
    textContent: "",
    checked: false,
    disabled: false,
    style: {},
    dataset: {},
    classList: makeClassList(),
    type: "",
    addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
    removeEventListener() {},
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] === undefined ? null : attrs[k]; },
    appendChild(child) { kids.push(child); child._parent = el; return child; },
    querySelector() { return makeEl("", "div"); },
    querySelectorAll() { return []; },
    getContext() { return null; },
    getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 100 }; },
    scrollIntoView() {},
    setPointerCapture() {},
    releasePointerCapture() {},
    focus() {},
    click() { (listeners.click || []).forEach((f) => f({ preventDefault() {} })); },
  };
  Object.defineProperty(el, "children", {
    get() { return makeCollection(kids); }, enumerable: true, configurable: true,
  });
  Object.defineProperty(el, "value", {
    get() { return el._value; },
    set(v) { el._value = v == null ? "" : String(v); },
    enumerable: true, configurable: true,
  });
  let _html = "";
  Object.defineProperty(el, "innerHTML", {
    get() { return _html; },
    set(v) {
      _html = v; kids.length = 0;
      el.textContent = String(v).replace(/<[^>]*>/g, "");
    },
    enumerable: true, configurable: true,
  });
  return el;
}

class FormDataStub {
  constructor() { this.entries = []; }
  append(k, v, name) { this.entries.push([k, v, name]); }
}

function newContext(source) {
  const registry = {};
  const fetchCalls = [];
  const pending = [];
  const unhandled = [];
  const confirmMessages = [];
  const alerts = [];
  let confirmAnswer = true;
  const onUnhandled = (err) => unhandled.push(err);
  process.on("unhandledRejection", onUnhandled);
  const confirm = (msg) => { confirmMessages.push(msg); return confirmAnswer; };
  const sandbox = {
    document: {
      getElementById(id) {
        if (!registry[id]) registry[id] = makeEl(id, "");
        return registry[id];
      },
      createElement(tag) { return makeEl("", tag); },
      querySelectorAll() { return []; },
      querySelector() { return makeEl("", "div"); },
      addEventListener() {},
      body: makeEl("body", "body"),
    },
    window: {
      addEventListener() {},
      location: { search: "" },
      history: {},
      innerWidth: 400,
      scrollTo() {},
      confirm,
    },
    confirm,
    alert: (msg) => { alerts.push(msg); },
    FormData: FormDataStub,
    fetch: (url, opts = {}) => {
      fetchCalls.push({ url, opts });
      return new Promise((resolve) => { pending.push({ url, opts, resolve }); });
    },
    URLSearchParams,
    console,
    setTimeout,
    clearTimeout,
  };
  sandbox.window.document = sandbox.document;
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox);
  const $ = (id) => sandbox.document.getElementById(id);
  const ctx = (code) => vm.runInContext(code, sandbox);
  const resolveFetch = (urlPart, json, ok = true) => {
    const i = pending.findIndex((p) => String(p.url).includes(urlPart));
    if (i < 0) throw new Error("no pending fetch for " + urlPart +
      " (pending: " + pending.map((p) => p.url).join(", ") + ")");
    const [p] = pending.splice(i, 1);
    p.resolve({ ok, status: ok ? 200 : 500,
      text: async () => JSON.stringify(json === null ? {} : json) });
  };
  // app.js fires GET /api/config on load; drain it.
  const ci = pending.findIndex((p) => String(p.url).includes("/api/config"));
  if (ci >= 0) {
    const [p] = pending.splice(ci, 1);
    p.resolve({ ok: true, status: 200, text: async () => "{}" });
  }
  const tick = () => new Promise((r) => setTimeout(r, 0));
  const flush = async () => { await tick(); await tick(); await tick(); };
  const fire = (el, type, event) =>
    (el._listeners[type] || []).forEach((f) => f(event || {}));
  const setConfirmAnswer = (v) => { confirmAnswer = v; };
  const dispose = () => process.removeListener("unhandledRejection", onUnhandled);
  return { sandbox, $, ctx, resolveFetch, tick, flush, fire,
    fetchCalls, pending, unhandled, confirmMessages, alerts,
    setConfirmAnswer, dispose };
}


let failures = 0;
function check(name, cond, extra) {
  if (!cond) { failures++; console.log("FAIL: " + name + (extra ? " -- " + extra : "")); }
  else { console.log("ok:   " + name); }
}

const WARNING_TEXT = "This is not a final category. Tap Suggest and pick one from the list.";
const PARENT_ID = "184645";
const LEAF_ID = "180985";

function fresh() {
  const c = newContext(SRC);
  c.$("cat-leaf-warning").classList.add("hidden");
  return c;
}

async function main() {
  console.log("== warning state for a category ==");
  {
    const c = fresh();
    c.$("p-category").value = "";
    const p = c.ctx("checkCategoryLeaf()");
    await p;
    check("no category: warning hidden, no check made",
      c.$("cat-leaf-warning").classList.contains("hidden") &&
      !c.fetchCalls.some((f) => String(f.url).includes("category-leaf")));
    check("no unhandled rejection", c.unhandled.length === 0);
    c.dispose();
  }
  {
    const c = fresh();
    c.$("p-category").value = PARENT_ID;
    const p = c.ctx("checkCategoryLeaf()");
    c.resolveFetch("category-leaf", { category_id: PARENT_ID, is_leaf: false });
    await p;
    check("saved parent: warning shows",
      !c.$("cat-leaf-warning").classList.contains("hidden"));
    check("warning names Suggest, plainly",
      c.$("cat-leaf-warning").textContent === WARNING_TEXT);
    check("no unhandled rejection", c.unhandled.length === 0);
    c.dispose();
  }
  {
    const c = fresh();
    c.$("p-category").value = LEAF_ID;
    const p = c.ctx("checkCategoryLeaf()");
    c.resolveFetch("category-leaf", { category_id: LEAF_ID, is_leaf: true });
    await p;
    check("leaf category: warning hidden",
      c.$("cat-leaf-warning").classList.contains("hidden"));
    check("no unhandled rejection", c.unhandled.length === 0);
    c.dispose();
  }
  {
    const c = fresh();
    c.$("p-category").value = PARENT_ID;
    const p = c.ctx("checkCategoryLeaf()");
    c.resolveFetch("category-leaf", null, false);
    await p;
    check("failed check stays quiet (pre-publish check is the backstop)",
      c.$("cat-leaf-warning").classList.contains("hidden"));
    check("no unhandled rejection", c.unhandled.length === 0);
    c.dispose();
  }

  console.log("== manual edit re-checks ==");
  {
    const c = fresh();
    c.$("p-category").value = PARENT_ID;
    c.fire(c.$("p-category"), "change");
    c.resolveFetch("category-leaf", { category_id: PARENT_ID, is_leaf: false });
    await c.flush();
    check("typing a parent number shows the warning",
      !c.$("cat-leaf-warning").classList.contains("hidden"));
    check("no unhandled rejection", c.unhandled.length === 0);
    c.dispose();
  }

  console.log("== Suggest pick clears the warning ==");
  {
    const c = fresh();
    c.$("p-category").value = PARENT_ID;
    const p = c.ctx("checkCategoryLeaf()");
    c.resolveFetch("category-leaf", { category_id: PARENT_ID, is_leaf: false });
    await p;
    check("warning is up before the pick",
      !c.$("cat-leaf-warning").classList.contains("hidden"));
    c.fire(c.$("btn-cat-suggest"), "click");
    c.resolveFetch("category-suggest",
      { suggestions: [{ id: LEAF_ID, name: "Meta Quest 3S" }] });
    await c.flush();
    const box = c.$("cat-suggestions");
    check("one suggestion rendered", box._kids.length === 1);
    box._kids[0].click();
    await c.flush();
    check("pick sets the leaf number",
      c.$("p-category").value === LEAF_ID);
    check("pick clears the warning",
      c.$("cat-leaf-warning").classList.contains("hidden"));
    check("no unhandled rejection", c.unhandled.length === 0);
    c.dispose();
  }

  console.log("== a slow reply for an old number never wins ==");
  {
    const c = fresh();
    c.$("p-category").value = PARENT_ID;
    const p1 = c.ctx("checkCategoryLeaf()");
    c.$("p-category").value = LEAF_ID;
    const p2 = c.ctx("checkCategoryLeaf()");
    // The first pending leaf fetch is the old (parent) one.
    c.resolveFetch("category-leaf", { category_id: PARENT_ID, is_leaf: false });
    await p1;
    check("stale parent reply does not raise the warning",
      c.$("cat-leaf-warning").classList.contains("hidden"));
    c.resolveFetch("category-leaf", { category_id: LEAF_ID, is_leaf: false });
    await p2;
    check("latest reply still lands",
      !c.$("cat-leaf-warning").classList.contains("hidden"));
    check("no unhandled rejection", c.unhandled.length === 0);
    c.dispose();
  }

  console.log(failures === 0 ? "ALL PASS" : failures + " FAILURES");
  process.exitCode = failures === 0 ? 0 : 1;
}

main();
