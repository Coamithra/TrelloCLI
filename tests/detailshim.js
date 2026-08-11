// DOM shim + collaborator spies for tests/test_detail_drawer.py.
//
// A real .js file for the same reason tests/domshim.js is one: it is big enough
// to want syntax highlighting, and it is loaded off disk rather than embedded in
// a Python string. It is deliberately NOT domshim.js -- see tests/jsrunner.py:
// each shim is the minimum its own slice touches, and these slices need almost
// the opposite of that file's surface (createElement, listeners, an innerHTML
// that records; no selector engine, no virtual clock, no board fixture).
//
// What makes the drawer slices testable at all is that every heavy collaborator
// openDetail reaches for -- inlineEditable, renderMarkdown, the popovers,
// renderDetail* -- is called BY NAME, so a recording spy stands in for it, the
// same trick test_render_state.py plays on api/renderBoard/loadBoard. The three
// branches this file exists for (the two fromUrl silent drops and the stale-seq
// guard) return before any of them run; the spies are what let the POSITIVE
// controls (a click-path error panel, a same-board restore actually opening) be
// real rather than assumed.
//
// Everything here is module scope, so the concatenated slices see it directly.
// Nothing pretends to parse HTML or fire an event: an unsupported call is a
// TypeError, so a slice that outgrows the shim fails loudly instead of quietly
// passing.

// ── elements ───────────────────────────────────────────────────────

class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attrs = {};
    this.listeners = {};
    this._classes = new Set();
    this._text = '';
    this._html = null;   // the last innerHTML string assigned, verbatim
    this.value = '';
    this.placeholder = '';
    this.id = '';
    const self = this;
    this.classList = {
      add(...names) { names.forEach((n) => self._classes.add(n)); },
      remove(...names) { names.forEach((n) => self._classes.delete(n)); },
      contains(name) { return self._classes.has(name); },
      toggle(name, on) { if (on) self._classes.add(name); else self._classes.delete(name); },
    };
  }

  set className(v) { this._classes = new Set(String(v).split(/\s+/).filter(Boolean)); }

  get className() { return [...this._classes].join(' '); }

  set textContent(v) { this._text = String(v); }

  get textContent() { return this._text; }

  // Recorded, never parsed. openDetail writes a loading placeholder and later
  // clears it; a test that wants to know which one happened reads `_html`, and
  // one that wants to know whether an error panel was BUILT looks for a real
  // child element (which only the createElement path produces).
  set innerHTML(v) {
    this._html = String(v);
    this.children.forEach((c) => { c.parentNode = null; });
    this.children = [];
  }

  get innerHTML() { return this._html === null ? '' : this._html; }

  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }

  append(...nodes) { nodes.forEach((n) => this.appendChild(n)); }

  insertBefore(node, ref) {
    const i = ref ? this.children.indexOf(ref) : -1;
    node.parentNode = this;
    if (i < 0) this.children.push(node);
    else this.children.splice(i, 0, node);
    return node;
  }

  get firstChild() { return this.children[0] || null; }

  remove() {
    if (!this.parentNode) return;
    const i = this.parentNode.children.indexOf(this);
    if (i >= 0) this.parentNode.children.splice(i, 1);
    this.parentNode = null;
  }

  setAttribute(name, value) { this.attrs[name] = String(value); }

  getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }

  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
}

// Descendants in document order, for the assertions.
function descendants(root, out = []) {
  root.children.forEach((c) => { out.push(c); descendants(c, out); });
  return out;
}

function hasClass(root, cls) {
  return descendants(root).some((el) => el._classes.has(cls));
}

function textOf(root, cls) {
  const hit = descendants(root).find((el) => el._classes.has(cls));
  return hit ? hit.textContent : null;
}

// ── document / window ──────────────────────────────────────────────

const byId = {};

const document = {
  createElement(tag) { return new El(tag); },
  getElementById(id) { return (byId[id] ||= new El('div')); },
};

// ── location + history (the real setCardInUrl runs against these) ───
//
// `search` is derived from `href` rather than tracked separately: init() reads
// location.search while setCardInUrl writes location.href, and two independent
// fields would let a test pass on a URL the app never produced.

const location = {
  href: 'http://localhost:8787/',
  get search() {
    const i = this.href.indexOf('?');
    return i < 0 ? '' : this.href.slice(i);
  },
};

const history = {
  replaced: [],
  pushed: [],
  replaceState(state, title, url) { this.replaced.push(String(url)); location.href = String(url); },
  pushState(state, title, url) { this.pushed.push(String(url)); location.href = String(url); },
};

function urlParams() {
  const params = {};
  new URL(location.href).searchParams.forEach((v, k) => { params[k] = v; });
  return params;
}

// ── app globals the slices read but don't declare ──────────────────

const boardEl = new El('div');
// The drawer and its overlay ship hidden in index.html; starting them open here
// would make "the drawer stayed shut" true before any code ran.
const detailEl = new El('aside');
detailEl.className = 'detail hidden';
const overlayEl = new El('div');
overlayEl.className = 'overlay hidden';
const picker = new El('select');
const starToggle = new El('button');
const navEl = new El('nav');

let allBoards = [];
let currentBoardId = null;

// ── collaborator spies ─────────────────────────────────────────────
//
// `calls` is the event log the ordering assertions read: every entry is
// [name, ...args], in the order the slices produced them.

const calls = [];
function record(...entry) { calls.push(entry); return entry; }
function callNames() { return calls.map((c) => c[0]); }

// Per-test behaviour for the fetch seam. Assigned by the driver; the default
// refuses rather than inventing a card, so a test that forgets to set it fails
// instead of asserting against a fixture nobody wrote.
let apiHandler = async () => { throw new Error('detailshim: no apiHandler set'); };

async function api(path) {
  record('api', path);
  return apiHandler(path);
}

// Async with a real macrotask hop, so "init awaited it" and "init fired it and
// moved on" are distinguishable in `calls` rather than a microtask coin flip.
async function loadBoard(boardId) {
  record('loadBoard:start', boardId);
  await new Promise((r) => setImmediate(r));
  record('loadBoard:end', boardId);
}

function initLive(boardId) { record('initLive', boardId); }
function toggleStarCurrent() { record('toggleStarCurrent'); }
function renderNav() { record('renderNav'); }
function setBoardInUrl(boardId) {
  record('setBoardInUrl', boardId);
  const url = new URL(location.href);
  url.searchParams.set('board', boardId);
  history.replaceState(null, '', url);
}
function setStatus(msg, isError) { record('setStatus', String(msg), !!isError); }
async function renderManagePanel() { record('renderManagePanel'); }

function heading(text) { record('heading', text); const h = new El('h3'); h.textContent = text; return h; }
function inlineEditable(container, opts) { record('inlineEditable', opts.value); }
function renderMarkdown(text) { record('renderMarkdown', text); return new El('span'); }
function linkify(text) { record('linkify', text); return new El('span'); }
function commentEl(c) { record('commentEl', c.id); return new El('div'); }
function renderDetailLabels() { record('renderDetailLabels'); }
function renderDetailDue() { record('renderDetailDue'); }
function renderDetailAttachments() { record('renderDetailAttachments'); }

// ── driver helpers ─────────────────────────────────────────────────

function out(v) { console.log(JSON.stringify(v)); }

// The drawer as the assertions see it.
function drawer() {
  return {
    hidden: detailEl.classList.contains('hidden'),
    overlayHidden: overlayEl.classList.contains('hidden'),
    openCardId: openCard ? openCard.id : null,
    drawerIsCard,
    detailReqSeq,
    error: textOf(detailEl, 'error'),
    hasError: hasClass(detailEl, 'error'),
    html: detailEl.innerHTML,
    childTags: detailEl.children.map((c) => c.tagName),
    params: urlParams(),
    calls: callNames(),
  };
}
