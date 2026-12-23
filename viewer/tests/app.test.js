// Run: node --test viewer/tests/
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const P = require('../app.js');

const good = () => ({
  schema_version: 1, run_id: 'x', modes: ['STABILIZE', 'GUIDED'], states: ['idle', 'takeoff'],
  series: {
    t: [0, 1, 2], n: [0, 0, 0], e: [0, 0, 0], d: [0, -1, -2], alt: [0, 1, 2], vz: [0, -1, -1],
    mode: [0, 1, 1], armed: [0, 1, 1], state: [0, 1, 1], hdg: [350, 10, 10],
  },
});

test('parseViewer accepts a valid file and exposes columns', () => {
  const s = P.parseViewer(good());
  assert.equal(s.length, 3);
  assert.equal(s.endTime, 2);
  assert.equal(s.hasState, true);
});

test('parseViewer rejects bad schema, length, order and indices', () => {
  const bad = (mut, re) => { const o = good(); mut(o); assert.throws(() => P.parseViewer(o), re); };
  bad((o) => { o.schema_version = 2; }, /schema_version/);
  bad((o) => { o.series.alt.pop(); }, /series\.alt has length/);
  bad((o) => { o.series.t[1] = -1; }, /negative|nondecreasing/);
  bad((o) => { o.series.t = [0, 2, 1]; }, /nondecreasing/);
  bad((o) => { o.series.mode[0] = 5; }, /modes/);
  bad((o) => { o.series.armed[0] = 2; }, /armed/);
  bad((o) => { o.series.vz[0] = null; }, /finite/);
  bad((o) => { delete o.states; }, /states/);
});

test('mission state is optional; labels fall back to flight mode', () => {
  const o = good(); delete o.series.state; delete o.states;
  const s = P.parseViewer(o);
  assert.equal(s.hasState, false);
  assert.deepEqual(s.labelTable().names, ['STABILIZE', 'GUIDED']);
});

test('sampleAt interpolates numbers, holds steps, wraps heading', () => {
  const s = P.parseViewer(good());
  const a = s.sampleAt(0.5);
  assert.equal(a.alt, 0.5);
  assert.equal(a.mode, 0);          // step value from the earlier sample
  assert.ok(Math.abs(a.hdg - 0) < 1e-9 || Math.abs(a.hdg - 360) < 1e-9); // 350 -> 10 passes through north
  assert.equal(s.sampleAt(-5).index, 0);
  assert.equal(s.liveAt(-5), null, 'playback shows nothing before the first sample');
  assert.equal(s.liveAt(0).index, 0);
  assert.equal(new P.TelemetryStore().liveAt(0), null);
  assert.equal(s.sampleAt(99).alt, 2);
});

test('append keeps time monotonic (live-source path)', () => {
  const s = P.parseViewer(good());
  s.append({ t: 3, n: 0, e: 0, d: -2, alt: 2, vz: 0, mode: 1, armed: 1, state: 1, hdg: 10 });
  assert.equal(s.length, 4);
  assert.throws(() => s.append({ t: 1, n: 0, e: 0, d: 0, alt: 0, vz: 0, mode: 0, armed: 0, state: 0, hdg: 0 }), /backwards/);
});

test('runLengths groups codes and closes the last run at tEnd', () => {
  assert.deepEqual(P.runLengths([0, 1, 2, 3], [0, 0, 1, 1], 5).map((r) => [r.code, r.t0, r.t1]), [[0, 0, 2], [1, 2, 5]]);
  assert.deepEqual(P.runLengths([], [], 5), []);
});

test('niceTicks and formatTime', () => {
  const t = P.niceTicks(0, 6.4, 5);
  assert.deepEqual(t.ticks, [0, 2, 4, 6, 8]);
  assert.equal(P.niceTicks(3, 3, 5).ticks.length > 1, true);
  assert.equal(P.formatTime(65.25), '1:05.3');
  assert.equal(P.formatTime(-1), '0:00.0');
});

test('summarizeResult: verdict, failure rows, derived values', () => {
  const store = P.parseViewer(good());
  const ok = P.summarizeResult({ success: true, failure_reason: null, duration_us: 2000000, seed: 1, scenario: { name: 's' } }, { mode: 'truth' }, store);
  assert.equal(ok.verdict, 'pass'); assert.equal(ok.mode, 'truth');
  assert.ok(ok.rows.some((r) => r.k === 'Peak altitude' && r.derived));
  const bad = P.summarizeResult({ success: false, failure_reason: { code: 'timeout', detail: 'late' } }, null, null);
  assert.equal(bad.verdict, 'fail');
  assert.ok(bad.rows.some((r) => r.k === 'Failure' && r.v === 'timeout'));
  assert.equal(P.summarizeResult(null, null, null).verdict, 'unknown');
});

test('operator verdict is labelled as operator, never as a runner result', () => {
  const op = P.summarizeResult({ derived: true, success: true, verdict: 'PASS', verdict_source: 'operator' }, null, null);
  assert.equal(op.source, 'operator');
  for (const success of [true, false]) {
    const sum = P.summarizeResult({ success, verdict_source: 'operator' }, null, null);
    const l = P.verdictLabels(sum);
    assert.match(l.pill, /operator/i);
    assert.match(l.resultEy, /OPERATOR/);
    for (const text of [l.pillTitle, l.resultEy, l.foot, l.note]) assert.doesNotMatch(text, /reported (by the runner|outcome)|runner's reported/i);
    assert.match(l.foot, /operator/i);
  }
  const rn = P.summarizeResult({ success: true }, null, null);
  assert.equal(rn.source, 'runner');
  assert.match(P.verdictLabels(rn).resultEy, /RUNNER/);
  assert.equal(P.summarizeResult(null, null, null).source, 'none');
});

test('stateToken is stable and flags failures red', () => {
  assert.equal(P.stateToken('timeout', 0), 'red');
  assert.equal(P.stateToken('takeoff', 3), 'vblue');
  assert.equal(P.stateToken('mystery', 1), P.stateToken('mystery', 1));
});

test('runUrls: directory, file, and cross-origin rejection', () => {
  const base = 'http://127.0.0.1:8765/viewer/index.html';
  const d = P.runUrls('samples/a', base);
  assert.equal(d.viewer, 'http://127.0.0.1:8765/viewer/samples/a/viewer.json');
  assert.equal(d.result, 'http://127.0.0.1:8765/viewer/samples/a/result.json');
  assert.equal(P.runUrls('/runs/R1/viewer.json', base).manifest, 'http://127.0.0.1:8765/runs/R1/manifest.json');
  assert.throws(() => P.runUrls('https://example.com/x/', base), /same-origin/);
});

test('shipped sample runs parse and agree with their result.json', () => {
  const dir = path.join(__dirname, '..', 'samples');
  const index = JSON.parse(fs.readFileSync(path.join(dir, 'index.json'), 'utf8')).samples;
  assert.equal(index.length, 2);
  for (const e of index) {
    const base = path.join(dir, e.path.replace(/^samples\//, ''));
    const store = P.parseViewer(JSON.parse(fs.readFileSync(path.join(base, 'viewer.json'), 'utf8')));
    const result = JSON.parse(fs.readFileSync(path.join(base, 'result.json'), 'utf8'));
    assert.ok(store.length > 100);
    assert.ok(store.endTime <= result.duration_us / 1e6 + 1e-9);
    assert.equal(result.run_id, store.runId);
  }
});

test('stateToken gives each M3 phase its own colour', () => {
  const toks = ['takeoff', 'search', 'approach', 'descend', 'landed'].map((n, i) => P.stateToken(n, i));
  assert.equal(new Set(toks).size, toks.length);
  assert.equal(P.stateToken('land', 3), 'lit');
  assert.equal(P.stateToken('landed', 5), 'landed');
  assert.equal(P.stateToken('target_lost', 2), 'red');
});

test('contrastRatio follows WCAG 2.1 and readableOn picks the stronger text colour', () => {
  assert.equal(P.contrastRatio('#000000', '#ffffff'), 21);
  assert.equal(P.contrastRatio('#fff', '#ffffff'), 1);
  assert.ok(Math.abs(P.contrastRatio('#777777', '#ffffff') - 4.48) < 0.01);
  assert.ok(Number.isNaN(P.contrastRatio('rgb(0,0,0)', '#fff')));
  assert.equal(P.luminance('not a colour'), null);
  assert.equal(P.readableOn('#2a5bd7'), '#ffffff'); // light-theme blue
  assert.equal(P.readableOn('#7d9dff'), '#0d1115'); // dark-theme blue: white text has 2.6:1 only
  assert.equal(P.readableOn('#f0c02e'), '#0d1115');
  assert.equal(P.readableOn('var(--x)'), '#ffffff');
  for (const bg of ['#2a5bd7', '#7d9dff', '#626a73', '#8a949e', '#06788f', '#3fd0ee', '#f0c02e', '#2fd16b', '#1a7a3e', '#1f9a52', '#d98a00', '#cf3a2c']) {
    assert.ok(P.contrastRatio(bg, P.readableOn(bg)) >= 4.5, bg + ' label contrast');
  }
});

test('fmtSigned never shows a negative zero', () => {
  assert.equal(P.fmtSigned(1.756, 2), '+1.76');
  assert.equal(P.fmtSigned(-0.32, 2), '−0.32');
  assert.equal(P.fmtSigned(-0.004, 2), '+0.00');
  assert.equal(P.fmtSigned(0, 2), '+0.00');
  assert.equal(P.fmtSigned(-0.005, 1), '+0.0');
  assert.equal(P.fmtSigned(NaN, 2), '–');
});

test('eventLabel makes event kinds readable', () => {
  assert.equal(P.eventLabel('state:hold'), 'State: hold');
  assert.equal(P.eventLabel('mode_land'), 'Mode land');
  assert.equal(P.eventLabel('wait_altitude_timeout'), 'Wait altitude timeout');
  assert.equal(P.eventLabel(''), '');
  assert.equal(P.eventLabel(undefined), '');
});

/* Both loaders with the bundled samples: a verdict must belong to the flight that is on screen. */
const sample = (run, name) => fs.readFileSync(path.join(__dirname, '..', 'samples', run, name), 'utf8');
const FLIGHT = 'sample-timeout-failure', OTHER = 'sample-clean-hold';
const LOADERS = {
  fromFiles: (texts) => P.ReplaySource.fromFiles(Object.entries(texts).map(([name, text]) => ({ name, text: async () => text }))),
  fromUrl: async (texts) => {
    const real = globalThis.fetch;
    globalThis.fetch = async (url) => {
      const text = texts[new URL(url).pathname.split('/').pop()];
      return { ok: text !== undefined, status: text === undefined ? 404 : 200, text: async () => text, json: async () => JSON.parse(text) };
    };
    try { return await P.ReplaySource.fromUrl('runs/x/', 'http://127.0.0.1:8000/viewer/'); } finally { globalThis.fetch = real; }
  },
};

for (const [name, load] of Object.entries(LOADERS)) {
  test(name + ' refuses a result or a manifest of another run', async () => {
    const own = { 'viewer.json': sample(FLIGHT, 'viewer.json'), 'result.json': sample(FLIGHT, 'result.json'), 'manifest.json': sample(FLIGHT, 'manifest.json') };
    const run = await load(own);
    assert.equal(P.summarizeResult(run.result, run.manifest, run.store).verdict, 'fail');
    await assert.rejects(load({ ...own, 'result.json': sample(OTHER, 'result.json') }), /different runs.*sample-timeout-failure.*sample-clean-hold/);
    await assert.rejects(load({ ...own, 'manifest.json': sample(OTHER, 'manifest.json') }), /different runs/);
    const unnamed = JSON.parse(own['result.json']);
    delete unnamed.run_id;
    await assert.rejects(load({ ...own, 'result.json': JSON.stringify(unnamed) }), /result\.json has no run_id/);
  });

  test(name + ' still loads viewer.json alone', async () => {
    const run = await load({ 'viewer.json': JSON.stringify(good()) });
    assert.equal(run.result, null);
    assert.equal(run.store.length, 3);
  });
}

/* A run_id can repeat (older sweeps), so the other facts in the files must agree too. */
const START = 1800000000000000;
const runnerSet = (over) => {
  const o = Object.assign({ t: [0.5, 1, 2], t0: 'run-start', t0Us: START, records: 25, resRecords: 25, durUs: 2100000, start: START, result: {}, manifest: {} }, over);
  const viewer = Object.assign(good(), { run_id: 'S1', source: { kind: 'tlog', t0: o.t0, t0_unix_us: o.t0Us, tlog_records: o.records } });
  viewer.series.t = o.t;
  const shared = { schema_version: 1, run_id: 'S1', seed: 3, scenario: { name: 'm1-first-flight' }, mode: 'truth' };
  const set = {
    'viewer.json': viewer,
    'result.json': { ...shared, success: true, failure_reason: null, duration_us: o.durUs, tlog_records: o.resRecords, events: [], ...o.result },
    'manifest.json': { ...shared, started_unix_us: o.start, ...o.manifest },
  };
  return Object.fromEntries(Object.entries(set).map(([k, v]) => [k, JSON.stringify(v)]));
};

for (const [name, load] of Object.entries(LOADERS)) {
  const loads = async (over, msg) => assert.equal((await load(runnerSet(over))).store.runId, 'S1', msg);
  const refuses = (over, re) => assert.rejects(load(runnerSet(over)), re);

  test(name + ' refuses a 2-record replay with the 25-record result of the same run_id', async () => {
    await loads({});
    await refuses({ records: 2 }, /different runs.*viewer\.json has source\.tlog_records 2, result\.json has tlog_records 25/);
  });

  test(name + ' compares time zero of the replay with the start of the run', async () => {
    // run-start: exactly the manifest start
    await refuses({ t0Us: START + 1 }, /viewer\.json has source\.t0_unix_us 1800000000000001, manifest\.json has started_unix_us 1800000000000000/);
    // older exports: inside the run
    for (const t0 of ['first-record', 'first-position']) {
      await loads({ t0, t0Us: START + 40000 }, t0 + ' shortly after the start');
      await refuses({ t0, t0Us: START - 1 }, /viewer\.json has source\.t0_unix_us 1799999999999999, manifest\.json has started_unix_us 1800000000000000/);
      await refuses({ t0, t0Us: START + 3600e6 }, /source\.t0_unix_us 1800003600000000.*started_unix_us 1800000000000000 and result\.json has duration_us 2100000/);
    }
  });

  test(name + ' refuses samples after the end of the result, on the clock of the result', async () => {
    await loads({ t: [0, 1, 2.14] }, 'rounded sample times');
    await refuses({ t: [0, 1, 30] }, /viewer\.json has samples until 30\.000 s, but result\.json has duration_us 2100000/);
    // an older export starts 1 s into the run, so its last sample is at 3 s of the run
    await refuses({ t0: 'first-record', t0Us: START + 1000000 }, /samples until 3\.000 s.*duration_us 2100000/);
    await loads({ t0: 'first-record', t0Us: START + 1000000, durUs: 3000000 });
    // exactly at the slack: 100000 + 200000 = 250000 + 50000, but 0.1 + 0.2 > 0.25 + 0.05 as numbers
    await loads({ t: [0, 0.1, 0.2], t0: 'first-record', t0Us: START + 100000, durUs: 250000 });
    await refuses({ t: [0, 0.1, 0.2], t0: 'first-record', t0Us: START + 100000, durUs: 249999 }, /samples until 0\.300 s.*duration_us 249999/);
    // a derived result counts from t0, not from the manifest start
    const derived = { derived: true, success: undefined, seed: undefined, scenario: undefined, mode: undefined };
    await loads({ t0: 'first-record', t0Us: START + 5000000, durUs: 2000000, result: derived });
    await refuses({ t0: 'first-record', t0Us: START + 5000000, durUs: 1000000, result: derived }, /samples until 2\.000 s.*duration_us 1000000/);
  });

  test(name + ' compares seed, scenario and mode of the result and the manifest', async () => {
    await refuses({ manifest: { seed: 4 } }, /result\.json has seed 3, manifest\.json has seed 4/);
    await refuses({ manifest: { scenario: { name: 'other' } } }, /result\.json has scenario\.name "m1-first-flight", manifest\.json has scenario\.name "other"/);
    await refuses({ manifest: { mode: 'camera' } }, /result\.json has mode "truth", manifest\.json has mode "camera"/);
    await loads({ manifest: { seed: undefined, scenario: undefined, mode: undefined } }, 'a missing field is not checked');
  });

  test(name + ' compares uint64 seeds beyond Number.MAX_SAFE_INTEGER without rounding', async () => {
    const withRawSeeds = (resSeed, manSeed) => {
      const base = runnerSet({});
      base['result.json'] = base['result.json'].replace('"seed":3', '"seed":' + resSeed);
      base['manifest.json'] = base['manifest.json'].replace('"seed":3', '"seed":' + manSeed);
      return base;
    };
    await assert.rejects(
      load(withRawSeeds('9007199254740993', '9007199254740992')),
      /result\.json has seed 9007199254740993, manifest\.json has seed 9007199254740992/
    );
    await assert.rejects(
      load(withRawSeeds('18446744073709551615', '18446744073709551614')),
      /result\.json has seed 18446744073709551615, manifest\.json has seed 18446744073709551614/
    );
    assert.equal((await load(withRawSeeds('9007199254740993', '9007199254740993'))).store.runId, 'S1');
    assert.equal((await load(withRawSeeds('18446744073709551615', '18446744073709551615'))).store.runId, 'S1');
  });

  test(name + ' loads every bundled sample folder', async () => {
    const dir = path.join(__dirname, '..', 'samples');
    const runs = fs.readdirSync(dir, { withFileTypes: true }).filter((d) => d.isDirectory()).map((d) => d.name);
    assert.ok(runs.length >= 3);
    for (const run of runs) {
      const names = ['viewer.json', 'result.json', 'manifest.json'];
      assert.equal((await load(Object.fromEntries(names.map((f) => [f, sample(run, f)])))).store.runId, run);
    }
  });
}

test('fromUrl refuses unsafe integer seeds when a response provides json() without text()', async () => {
  const base = runnerSet({});
  base['result.json'] = base['result.json'].replace('"seed":3', '"seed":9007199254740993');
  base['manifest.json'] = base['manifest.json'].replace('"seed":3', '"seed":9007199254740992');
  const real = globalThis.fetch;
  globalThis.fetch = async (url) => {
    const text = base[new URL(url).pathname.split('/').pop()];
    return { ok: text !== undefined, status: text === undefined ? 404 : 200, json: async () => JSON.parse(text) };
  };
  try {
    await assert.rejects(
      P.ReplaySource.fromUrl('runs/x/', 'http://127.0.0.1:8000/viewer/'),
      /outside JavaScript safe integer range/
    );
  } finally {
    globalThis.fetch = real;
  }
});
