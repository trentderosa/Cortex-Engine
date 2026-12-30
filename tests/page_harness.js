// Runs the script of index.html in Node with a minimal DOM and a real server, so tests can use the page as a person would.
// Usage: node page_harness.js <base url>. Each input line is JavaScript to run in the page; each output line is its JSON result.
const readline = require("node:readline");
const vm = require("node:vm");

const base = process.argv[2];

class Element {
  constructor(tag = "div") {
    Object.assign(this, { tag, children: [], parentNode: null, style: {}, dataset: {}, attributes: {}, listeners: {}, value: "", checked: false, disabled: false });
    this.html = "";
    this.classes = new Set();
    this.classList = {
      add: (...names) => names.forEach((n) => this.classes.add(n)),
      remove: (...names) => names.forEach((n) => this.classes.delete(n)),
      contains: (n) => this.classes.has(n),
      toggle: (n, on = !this.classes.has(n)) => (on ? this.classes.add(n) : this.classes.delete(n), on),
    };
  }
  get className() { return [...this.classes].join(" "); }
  set className(value) { this.classes.clear(); String(value).split(/\s+/).filter(Boolean).forEach((n) => this.classes.add(n)); }
  get innerHTML() { return this.html; }
  set innerHTML(value) { this.children.forEach((c) => (c.parentNode = null)); this.children = []; this.html = String(value); }
  get textContent() { return this.html.replace(/<[^>]*>/g, " ") + this.children.map((c) => c.textContent).join(" "); }
  set textContent(value) { this.innerHTML = ""; this.html = String(value ?? ""); }
  get innerText() { return this.textContent; }
  get parentElement() { return this.parentNode; }
  get firstChild() { return this.children[0] || null; }
  get isConnected() { return true; }
  insertBefore(child, before) {
    child.remove();
    const at = before ? this.children.indexOf(before) : -1;
    this.children.splice(at < 0 ? this.children.length : at, 0, child);
    child.parentNode = this;
    return child;
  }
  appendChild(child) { return this.insertBefore(child, null); }
  replaceChildren(...nodes) { this.innerHTML = ""; this.append(...nodes); }
  append(...nodes) { nodes.forEach((n) => this.appendChild(n)); }
  prepend(child) { this.insertBefore(child, this.children[0]); }
  removeChild(child) { child.remove(); return child; }
  remove() {
    if (this.parentNode) this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
    this.parentNode = null;
  }
  querySelectorAll(selector) {
    const wanted = selector.match(/^\.([\w-]+)$/)?.[1];
    const all = this.children.flatMap((c) => [c, ...c.querySelectorAll("*")]);
    return selector === "*" ? all : all.filter((c) => c.classes.has(wanted));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) { delete this.attributes[name]; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  async fire(type, more = {}) { for (const fn of this.listeners[type] || []) await fn({ target: this, preventDefault() {}, stopPropagation() {}, ...more }); }
  click() { return this.fire("click"); }
  focus() {}
}

class Option extends Element {
  constructor(text, value) { super("option"); this.textContent = text; this.value = value; }
}

const elements = new Map();
const byId = (id) => elements.get(id) || elements.set(id, new Element()).get(id);
const document = new Element("document");
Object.assign(document, {
  getElementById: byId,
  querySelector: (selector) => byId(`selector:${selector}`),
  createElement: (tag) => new Element(tag),
  body: new Element("body"),
  documentElement: new Element("html"),
});

const stored = new Map();
const localStorage = {
  getItem: (key) => stored.get(key) ?? null,
  setItem: (key, value) => stored.set(key, String(value)),
  removeItem: (key) => stored.delete(key),
};

// Like a browser: cookies are kept here and are out of the page's reach.
const cookies = new Map();
const network = { fail: null, delay: null }; // tests set these: (url) => status to answer with, (url, options) => milliseconds
async function pageFetch(url, options = {}) {
  const wait = network.delay?.(url, options);
  const headers = { ...options.headers };
  if (options.credentials === "include" && cookies.size) headers.Cookie = [...cookies].map(([k, v]) => `${k}=${v}`).join("; ");
  const status = network.fail?.(url);
  if (status) return new Response(JSON.stringify({ detail: "broken on purpose" }), { status });
  const response = await fetch(base + url, { ...options, headers });
  for (const line of response.headers.getSetCookie()) {
    const [, name, value] = line.match(/^([^=]+)=("[^"]*"|[^;]*)/);
    if (/max-age=0/i.test(line)) cookies.delete(name);
    else cookies.set(name, value);
  }
  if (wait) await new Promise((resolve) => setTimeout(resolve, wait));
  return response;
}

const quiet = { log() {}, warn() {}, error() {}, info() {} };
const context = vm.createContext({
  document, localStorage, fetch: pageFetch, network, byId, cookies, console: quiet, navigator: {}, confirm: () => true,
  Option, setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {}, requestAnimationFrame: (fn) => setTimeout(fn, 0),
  TextDecoder, TextEncoder, FormData, Blob, File, URL, URLSearchParams, Response, AbortController, NodeFilter: {}, location: { href: base, search: "", reload() {} },
  history: { replaceState() {} }, addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }),
});
context.window = context;

(async () => {
  const html = await (await fetch(base + "/")).text();
  const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
  scripts.forEach((source) => vm.runInContext(source, context, { filename: "index.html" }));
  for await (const line of readline.createInterface({ input: process.stdin })) {
    let reply;
    try {
      reply = { value: (await vm.runInContext(`(async () => (${JSON.parse(line)}))()`, context)) ?? null };
    } catch (error) {
      reply = { error: String(error.stack || error) };
    }
    if (typeof reply.value === "function") reply.value = null; // the result of an assignment
    process.stdout.write(JSON.stringify(reply) + "\n");
  }
  process.exit(0);
})();
