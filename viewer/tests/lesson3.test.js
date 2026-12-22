// Run: node --test viewer/tests/
// The toy spread model of lesson 3 (section E), run from the script that the page itself uses.
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../../learn/03-precision-landing-big-picture.html'), 'utf8');
const found = html.match(/<script id="spreadToy">([\s\S]*?)<\/script>/);
assert.ok(found, 'lesson 3 has the toy model in its own script');
const page = vm.createContext({}); // no document or window: the model must not need the page
vm.runInContext(found[1], page);

const BASE = { noise: 6, lostB: 0, est: 'kf', gust: 1, seed: 7 };
const LANDINGS = 60;
function sim(change) {
  const steps = [];
  const points = page.SpreadToy.run({ ...BASE, ...change }, (s) => steps.push({ ...s }));
  return { steps, points: Array.from(points, (p) => Array.from(p)) };
}
const gusts = (r) => r.steps.map((s) => [s.wx, s.wy]);
function median(r) {
  const d = r.points.map((p) => Math.hypot(p[0], p[1])).sort((a, b) => a - b);
  return (d[LANDINGS / 2 - 1] + d[LANDINGS / 2]) / 2;
}
const near = (a, b, what) => assert.ok(Math.abs(a - b) < 1e-9, `${what}: ${a} and ${b}`);

test('the page draws the points of this model and has no second copy', () => {
  assert.match(html, /pts=SpreadToy\.run\(T\)/);
  assert.equal(html.split('function landing(').length, 2);
});

test('the same seed gives the same run, and a new seed gives a different run', () => {
  const a = sim({ lostB: 2 }), b = sim({ lostB: 2 });
  assert.equal(a.points.length, LANDINGS);
  assert.deepEqual(a, b);
  assert.notDeepEqual(sim({ lostB: 2, seed: 8 }).points, a.points);
});

test('target loss, noise and the estimate type do not change the gusts of any landing', () => {
  const want = gusts(sim({}));
  assert.ok(want.some(([x, y]) => Math.hypot(x, y) > 0.05), 'the gusts are not zero');
  for (const change of [{ lostB: 1 }, { lostB: 5 }, { noise: 0 }, { noise: 40 }, { est: 'raw' }, { noise: 40, lostB: 3, est: 'raw' }]) {
    assert.deepEqual(gusts(sim(change)), want, JSON.stringify(change));
  }
});

test('gusts and target loss do not change the camera errors', () => {
  // With "raw", the estimate after a camera frame is the true position plus the camera error, plus one
  // step of commanded motion. Even steps have a frame.
  const errors = (r) => {
    const out = [];
    let k = 0, before = null;
    for (const s of r.steps) {
      k = before && s.h < before.h ? k + 1 : 1;
      if (k % 2 === 0 && s.seen) out.push([k, s.ex - s.vx * s.dt - before.px, s.ey - s.vy * s.dt - before.py]);
      before = s;
    }
    return out;
  };
  const calm = errors(sim({ est: 'raw', gust: 0 }));
  const strong = errors(sim({ est: 'raw', gust: 2 }));
  assert.equal(calm.length, strong.length);
  calm.forEach((e, i) => { near(e[1], strong[i][1], 'x error'); near(e[2], strong[i][2], 'y error'); });
  // Landing 60 still gets its own errors when earlier landings lost the target.
  const lost = errors(sim({ est: 'raw', gust: 0, lostB: 5 }));
  assert.ok(lost.length > 0 && lost.length < calm.length);
  near(lost.at(-1)[1], calm.filter((e) => e[0] === lost.at(-1)[0]).at(-1)[1], 'last landing');
});

test('during target loss the estimate moves by the commanded motion only, never by the gusts', () => {
  for (const est of ['raw', 'kf']) {
    const { steps } = sim({ est, gust: 2, lostB: 3 });
    let lostSteps = 0, pushed = 0;
    for (let i = 1; i < steps.length; i++) {
      const a = steps[i - 1], b = steps[i];
      if (b.seen || b.h > a.h) continue;
      lostSteps++;
      near(b.ex - a.ex, b.vx * b.dt, 'estimate x');
      near(b.ey - a.ey, b.vy * b.dt, 'estimate y');
      // The vehicle itself does get the push, so the error of the estimate grows by exactly that much.
      near((b.px - b.ex) - (a.px - a.ex), b.wx * b.dt, 'error x');
      near((b.py - b.ey) - (a.py - a.ey), b.wy * b.dt, 'error y');
      pushed = Math.max(pushed, Math.hypot(b.px - b.ex, b.py - b.ey));
    }
    assert.ok(lostSteps > LANDINGS * 100, 'the target was lost for most of the descent');
    assert.ok(pushed > 0.5, 'strong gusts moved the vehicle away from its estimate');
  }
});

test('the things that the lesson tells the reader to see are true', () => {
  const calm = { gust: 0 }, strong = { gust: 2 };
  // The filter shrinks the spread of a noisy estimate that the toy must keep.
  assert.ok(median(sim({ ...calm, lostB: 1, noise: 40 })) < 0.5 * median(sim({ ...calm, lostB: 1, noise: 40, est: 'raw' })));
  // The loss alone does little. Loss plus a disturbance grows the spread.
  assert.ok(median(sim({ ...calm, lostB: 4 })) < 0.05);
  assert.ok(median(sim({ ...strong, lostB: 4 })) > 2 * median(sim(strong)));
  // The filter reacts late to a push.
  assert.ok(median(sim(strong)) > median(sim({ ...strong, est: 'raw' })));
});
