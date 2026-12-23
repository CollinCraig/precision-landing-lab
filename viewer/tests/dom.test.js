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
async function openPage(search, served = {}) { // served: the files of ?run=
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
    fetch: async (url) => {
      if (url === 'scene/city.json') return { ok: true, json: async () => JSON.parse(read('scene', 'city.json')) };
      const file = served[url.split('/').pop()];
      return file ? { ok: true, text: async () => JSON.stringify(file) } : { ok: false, status: 404 };
    },
  });
  for (const f of ['world-core.js', 'hud-core.js', 'cine-core.js', 'present.js', 'app.js']) vm.runInContext(read(f), ctx, { filename: f });
  await settle();
  return {
    $, ctx, key: (key) => keys.keydown({ key, preventDefault() {} }),
    async load(files, edit = (text) => text) {
      const list = Object.entries(files).map(([name, obj]) => ({ name, text: async () => edit(JSON.stringify(obj)) }));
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

/* A runner replay whose viewer.json starts 3 s into the run (an older export). The altitude is the replay time. */
const START = 1800000000000000;
const lateExport = (over) => {
  const series = { t: [0, 1, 2], n: [0, 1, 2], e: [0, 0, 0], d: [0, -1, -2], alt: [0, 1, 2], vz: [0, 0, 0], mode: [0, 0, 0], armed: [1, 1, 1] };
  const shared = { schema_version: 1, run_id: 'S1', seed: 3, mode: 'truth' };
  return {
    'viewer.json': {
      schema_version: 1, run_id: 'S1', modes: ['GUIDED'], series, source: { kind: 'tlog', t0: 'first-record', t0_unix_us: START + 3000000 },
      perception: { version: 1, truth: { t: [0, 1, 2], n: [0, 0.2, 0.4], e: [0, 0, 0], d: [0, -1, -2] } },
    },
    'result.json': { ...shared, success: true, duration_us: 5000000, events: [{ t_us: 1000000, kind: 'ready' }, { t_us: 4000000, kind: 'at_one_metre' }], ...over },
    'manifest.json': { ...shared, started_unix_us: START },
  };
};
const seek = (page, steps) => {
  page.key('Home');
  for (let i = 0; i < steps; i++) page.$('scrub').on.keydown({ key: 'ArrowRight', preventDefault() {} }); // 0.5 s each
};

/** The big number of the horizontal error panel, in cm; undefined when the panel has no value. */
const errorOf = (page) => page.$('m3hud').all().map((e) => e.own).filter((s) => /^\d+\.\d$/.test(s))[0];
/** The points of the error sparkline: the only polyline of the HUD. */
const history = (page) => page.$('m3hud').all().filter((e) => e.tagName === 'polyline').map((e) => e.attrs.points || '').join('');

test('playback shows a sample and the runner event of the same moment together', async () => {
  const page = await openPage('?view=onboard');
  await page.load(lateExport());
  const error = () => errorOf(page);
  seek(page, 7); // 3.5 s of the run: half a second before the event
  assert.equal(page.$('evtNow').textContent, 'Ready');
  assert.equal(page.$('hudAlt').textContent, '0.50');
  assert.equal(error(), '10.0', 'perception truth, in cm');
  seek(page, 8); // 4.0 s of the run = 1.0 s of viewer.json
  assert.equal(page.$('evtNow').textContent, 'At one metre');
  assert.equal(page.$('hudAlt').textContent, '1.00');
  assert.equal(error(), '20.0');
  assert.match(page.$('timeNow').textContent, /\/ 0:05\.0$/, 'the run keeps its own duration');
  assert.equal(page.$('eventTicks').kids[1].style.left, '80%');
  assert.equal(page.$('bandArmed').kids[0].style.left, '60%', 'the samples start at 3 s of 5 s');
  assert.equal(page.$('banner').textContent, '');
});

test('playback leaves a derived result on the clock of its viewer.json', async () => {
  const page = await openPage('');
  await page.load(lateExport({ derived: true, duration_us: 2000000, events: [{ t_us: 1000000, kind: 'at_one_metre' }] }));
  seek(page, 1);
  assert.equal(page.$('evtNow').textContent, '');
  seek(page, 2);
  assert.equal(page.$('evtNow').textContent, 'At one metre');
  assert.equal(page.$('hudAlt').textContent, '1.00');
  assert.match(page.$('timeNow').textContent, /\/ 0:02\.0$/);
});

test('a runner result without the start of the run gives a clock warning', async () => {
  const page = await openPage('');
  const files = lateExport();
  delete files['manifest.json'];
  await page.load(files);
  assert.match(page.$('banner').textContent, /start of this run is not known/);
  for (const events of [[], undefined]) { // the duration has the same unknown offset
    files['result.json'].events = events;
    await page.load(files);
    assert.match(page.$('banner').textContent, /start of this run is not known/);
  }
  files['result.json'].derived = true;
  await page.load(files);
  assert.equal(page.$('banner').textContent, '', 'a derived result has the clock of viewer.json');
});

test('the header and the cinematic card show a uint64 seed as the file has it', async () => {
  const page = await openPage('');
  const files = lateExport();
  await page.load(files, (text) => text.replace('"seed":3', '"seed":9007199254740993'));
  assert.match(page.$('results').textContent, /Seed 9007199254740993/);
  page.key('k');
  assert.match(page.$('cine').textContent, /seed 9007199254740993/);
});

test('nothing of the telemetry shows before its first sample, but the events do', async () => {
  const page = await openPage('?view=onboard');
  const files = lateExport();
  const { series, perception } = files['viewer.json'];
  series.alt = [8, 9, 10]; series.d = [-8, -9, -10];
  perception.truth.n = [0.5, 0.6, 0.7];
  await page.load(files);
  const empty = (when) => {
    for (const id of ['hudState', 'hudFmode', 'hudArm']) assert.equal(page.$(id).textContent, '', id + ' at ' + when);
    for (const id of ['hudAlt', 'hudVs', 'valAlt', 'valVz']) assert.equal(page.$(id).textContent, '\u2013', id + ' at ' + when);
    assert.equal(errorOf(page), undefined, 'error at ' + when);
    assert.equal(history(page), '', 'sparkline at ' + when);
    assert.doesNotMatch(page.$('m3hud').textContent, /NaN|undefined/);
  };
  empty('load');
  for (const [steps, evt] of [[0, ''], [2, 'Ready'], [5, 'Ready']]) { // 0 s, 1 s and 2.5 s; the telemetry starts at 3 s
    seek(page, steps);
    empty(steps / 2 + ' s');
    assert.equal(page.$('evtNow').textContent, evt);
  }
  seek(page, 6);
  assert.equal(page.$('hudAlt').textContent, '8.00');
  assert.equal(page.$('hudArm').textContent, 'ARMED');
  assert.equal(errorOf(page), '50.0');
  assert.equal(history(page).split(' ').length, 1, 'the sparkline starts at the first value');
  seek(page, 1); // back again
  empty('0.5 s after scrubbing back');
});

test('a truth stream that starts after the telemetry shows no value before its own start', async () => {
  const page = await openPage('?view=onboard');
  const files = lateExport();
  files['viewer.json'].perception.truth = { t: [1, 2], n: [0.5, 0.5], e: [0, 0], d: [-1, -2] };
  files['viewer.json'].series.n = [0.1, 0.1, 0.1];
  await page.load(files);
  seek(page, 7);
  assert.equal(errorOf(page), '10.0');
  assert.match(page.$('m3hud').textContent, /HORIZONTAL ERROR · TELEMETRY/);
  seek(page, 8);
  assert.equal(errorOf(page), '50.0');
  assert.match(page.$('m3hud').textContent, /HORIZONTAL ERROR · TRUTH/);
});

test('a sample, a perception tick and an event of the same microsecond show together', async () => {
  // offset + sample time = event time; as numbers 0.1 + 0.2 is not 0.3, and 1.1 + 2.2 is not 3.3
  for (const [offset, tick, at] of [[100000, 0.2, '0.3'], [1100000, 2.2, '3.3'], [0, 0.1 + 0.2, '0.3'], [700000, 0.1, '0.8']]) {
    const t_us = Math.round(at * 1e6), files = lateExport({ events: [{ t_us, kind: 'armed' }] });
    const viewer = files['viewer.json'];
    viewer.source.t0_unix_us = START + offset;
    Object.assign(viewer.series, { t: [0, tick, tick + 0.5], armed: [0, 1, 1], n: [0, 0, 0], d: [-5, -5, -5], alt: [5, 5, 5] });
    const corners = [[1, 1, 9, 1, 9, 9, 1, 9]];
    viewer.perception = { version: 1, estimate: { t: [tick], valid: [1], confidence: [0.9], n: [0], e: [0], source: 'tag' }, detection: { t: [tick], margin: [77], corners } };
    const page = await openPage('?view=onboard&run=x&t=' + at, files);
    assert.equal(page.$('timeNow').textContent.split(' ')[0], '0:0' + at);
    const shown = [page.$('hudArm').textContent, page.$('evtNow').textContent, /estimate src = tag/.test(page.$('m3hud').textContent), /dm 77/.test(page.$('m3hud').textContent)];
    assert.deepEqual(shown, ['ARMED', 'Armed', true, true], offset + ' us + ' + tick + ' s');
    // one microsecond earlier none of them shows
    const before = await openPage('?view=onboard&run=x&t=' + (t_us - 1) / 1e6, files);
    assert.equal(before.$('hudArm').textContent, 'DISARMED');
    assert.equal(before.$('evtNow').textContent, '');
    assert.doesNotMatch(before.$('m3hud').textContent, /estimate src = tag|dm 77/);
  }
});

test('perception that starts before the telemetry waits for the first sample', async () => {
  const page = await openPage('?view=onboard');
  const files = lateExport();
  const viewer = files['viewer.json'];
  viewer.series.t = [1, 1.5, 2]; // 4 s of the run; the perception starts at 3 s
  viewer.perception.truth.n = [0.5, 0.5, 0.5];
  viewer.perception.estimate = { t: [0, 1], valid: [1, 1], confidence: [0.9, 0.9], n: [0, 0], e: [0, 0], source: 'tag' };
  await page.load(files);
  seek(page, 6);
  assert.equal(page.$('evtNow').textContent, 'Ready', 'the events play');
  assert.equal(errorOf(page), undefined);
  assert.equal(history(page), '');
  assert.match(page.$('m3hud').textContent, /no estimate stream/);
  seek(page, 8);
  assert.equal(errorOf(page), '50.0');
  assert.notEqual(history(page), '');
  assert.match(page.$('m3hud').textContent, /estimate src = tag/);
});
