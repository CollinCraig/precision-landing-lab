// Run: node --test viewer/tests/
// The page code (app.js section 3, present.js) in a node vm context with a small stand-in for the DOM.
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..');
const read = (...p) => fs.readFileSync(path.join(ROOT, ...p), 'utf8');

class El {
  constructor(tag) {
    this.tagName = tag; this.kids = []; this.own = ''; this.attrs = {}; this.on = {}; this.dataset = {}; this.options = [];
    this.className = ''; this.clientWidth = 0; this.clientHeight = 0;
    this.style = { setProperty() {} };
    this.classList = { toggle() {}, add() {}, remove() {} };
  }
  get textContent() { return this.own + this.kids.map((k) => k.textContent).join(' '); }
  set textContent(v) { this.kids = []; this.own = String(v); }
  get firstChild() { return this.kids[0] || null; }
  appendChild(k) { this.kids.push(k); return k; }
  insertBefore(k) { this.kids.unshift(k); return k; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(type, fn) { this.on[type] = fn; }
  all() { return [this].concat(...this.kids.map((k) => k.all())); }
}

const settle = async () => { for (let i = 0; i < 5; i++) await new Promise(setImmediate); };

/** Boot the real page scripts. The 3D world is the only part that is replaced. */
async function openPage(search) {
  const ids = {}, keys = {};
  const $ = (id) => (ids[id] = ids[id] || new El(id));
  $('sceneCard').clientWidth = 1280; $('sceneCard').clientHeight = 720;
  const world = new Proxy({}, { get: (o, k) => (k in o ? o[k] : () => {}) });
  const ctx = vm.createContext({
    console, URL, URLSearchParams, performance, THREE: {}, PLVWorld: { createWorld: () => world },
    document: { documentElement: new El('html'), body: new El('body'), getElementById: $, createElement: (t) => new El(t), createElementNS: (_, t) => new El(t), querySelectorAll: () => [] },
    window: { innerWidth: 1280, addEventListener: (type, fn) => { keys[type] = fn; } },
    location: { href: 'http://127.0.0.1/viewer/index.html' + search, search },
    navigator: { userAgent: '' }, localStorage: { getItem: () => null, setItem() {} },
    getComputedStyle: () => ({ getPropertyValue: () => '#123456' }),
    ResizeObserver: class { observe() {} }, requestAnimationFrame() {},
    fetch: async (url) => (url === 'scene/city.json' ? { ok: true, json: async () => JSON.parse(read('scene', 'city.json')) } : { ok: false, status: 404 }),
  });
  for (const f of ['world-core.js', 'hud-core.js', 'cine-core.js', 'present.js', 'app.js']) vm.runInContext(read(f), ctx, { filename: f });
  await settle();
  return {
    $, ctx, key: (key) => keys.keydown({ key, preventDefault() {} }),
    async load(files) {
      const list = Object.entries(files).map(([name, obj]) => ({ name, text: async () => JSON.stringify(obj) }));
      $('fileInput').on.change({ target: { files: list } });
      await settle();
      assert.doesNotMatch($('banner').textContent, /Could not load/);
    },
  };
}

const run = (name, ...files) => Object.fromEntries(files.map((f) => [f, JSON.parse(read('samples', name, f))]));
const failed = () => run('sample-timeout-failure', 'viewer.json', 'result.json', 'manifest.json');
const emptyRun = () => {
  const o = run('sample-clean-hold', 'viewer.json');
  for (const k in o['viewer.json'].series) o['viewer.json'].series[k] = [];
  return o;
};

test('a run without a result does not keep the failure label of the previous run', async () => {
  const page = await openPage('');
  await page.load(failed());
  page.key('End');
  assert.equal(page.$('evtNow').textContent, 'Run failed');
  assert.equal(page.$('hudEvt').textContent, 'Run failed');
  await page.load(run('sample-clean-hold', 'viewer.json'));
  assert.equal(page.$('evtNow').textContent, '');
  assert.equal(page.$('hudEvt').textContent, '');
});

test('an empty series clears the state, the values and the overlays of the previous run', async () => {
  const page = await openPage('?view=onboard');
  const banner = () => page.$('m3hud').all().find((e) => e.kids.some((k) => /^(ABORT|LANDED) ·/.test(k.own)));
  await page.load(failed());
  page.key('End');
  assert.equal(page.$('hudState').textContent, 'failed');
  assert.equal(page.$('hudArm').textContent, 'DISARMED');
  assert.match(banner().textContent, /ABORT · TIMEOUT/);
  assert.equal(banner().attrs.opacity, '1');
  page.key('k'); // cinematic mode shows the verdict cards
  assert.equal(page.$('cine').hidden, false);

  await page.load(emptyRun());
  for (const id of ['hudState', 'hudFmode', 'hudArm', 'evtNow', 'hudEvt']) assert.equal(page.$(id).textContent, '', id);
  for (const id of ['hudAlt', 'hudVs', 'valAlt', 'valVz']) assert.equal(page.$(id).textContent, '\u2013', id);
  assert.equal(page.$('hudState').style.background, '');
  assert.equal(page.$('hudArm').className, '');
  assert.equal(banner().attrs.opacity, '0');
  assert.equal(page.$('cine').hidden, true, 'the cinematic cards of the previous run are gone');
});

test('the HUD and the cinematic cards name the operator as the source of an operator verdict', async () => {
  const page = await openPage('?view=onboard');
  const files = run('sample-clean-hold', 'viewer.json');
  files['result.json'] = { schema_version: 1, run_id: 'sample-clean-hold', derived: true, success: true, verdict: 'PASS', verdict_source: 'operator', duration_us: 22000000, events: [] };
  await page.load(files);
  page.key('End');
  assert.match(page.$('m3hud').textContent, /LANDED · PASS \(OPERATOR\)/);
  assert.doesNotMatch(page.$('m3hud').textContent, /RUN PASS/);
  page.key('k');
  const cards = page.$('cine').all().filter((e) => /^PASS/.test(e.own)).map((e) => e.own);
  assert.deepEqual(cards, ['PASS (operator)', 'PASS (operator)'], 'result card and end card');
});

test('pad offsets in the HUD inset use the scale of the limit ring', async () => {
  const { ctx } = await openPage('');
  const svg = new El('svg'), hud = ctx.PLVPresent.createM3Hud(svg);
  const viewer = run('sample-clean-hold', 'viewer.json')['viewer.json'];
  const store = ctx.PLV.parseViewer(viewer), intr = ctx.PLVHud.cameraIntrinsics();
  hud.setCamera(intr);
  const model = ctx.PLVHud.hudModel({ sample: store.sampleAt(0), store, per: null, t: 0, intr, pad: { n: 0, e: 0, d: 0 } });
  const drawn = (limit, n) => {
    hud.update({ ...model, limit, offsetNE: { n, e: 0 } }, { t: 0 });
    return svg.all().map((e) => e.attrs.transform);
  };
  assert.ok(drawn(0.25, -0.25).includes('translate(0.0 75.0)'), 'at the default limit');
  assert.ok(drawn(0.5, -0.5).includes('translate(0.0 75.0)'), 'an offset equal to the limit is on the ring');
  assert.ok(drawn(0.5, -0.25).includes('translate(0.0 37.5)'), 'half the limit is half the ring');
  for (const limit of [undefined, 0, NaN, Infinity]) {
    assert.ok(drawn(limit, -0.1).includes('translate(0.0 30.0)'), 'default scale for limit ' + limit);
    assert.doesNotMatch(svg.textContent, /NaN|Infinity/);
  }
});
