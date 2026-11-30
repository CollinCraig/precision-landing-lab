# Precision Landing Lab

A simulator test harness for copter landing controllers on ArduPilot. It starts ArduPilot Copter SITL, flies a seeded sweep of 100 landings with wind and sensor faults, scores every run against simulator truth and the vehicle's own log, and makes a dispersion plot, a failure taxonomy and a table.

The controller under test is not in this repository. Collin Craig wrote it by hand and it lives in its own repository: [landing-pilot](https://github.com/CollinCraig/landing-pilot) (`lua/prec_land_fsm.lua`, a Lua script that runs inside the autopilot). AI coding agents built this harness under his direction.

Everything here is simulation. There is no hardware, and no camera or marker detection yet: the controller is given the pad position from simulator truth.

## Commands

You need Linux, distrobox with an Ubuntu container, and an ArduPilot Copter 4.7.2 SITL build; `docs/m1-container-setup.md` covers the setup. On Windows, WSL2 works for equipment checks only (`docs/setup-wsl.md`).

1. Start SITL under the power supervisor: `python3 -m lab.supervise -- scripts/sitl-up` (see `docs/sitl-up.md`). It starts SITL only on wall power and stops it when AC power is lost.
2. Connect MAVProxy: `mavproxy.py --master udpin:127.0.0.1:14550`.
3. Export a flight log and replay it in the viewer: see `docs/export-flight.md`.
4. Run the seeded sweep with ArduPilot's own LAND as the baseline: `python3 -m lab.sweep`.
5. Run the same sweep with a Lua controller: `python3 -m lab.sweep --lua <folder that holds only the script>`.
6. Make the plots and the table: `python3 -m lab.sweep_plot <sweep folder>` (see `docs/sweep.md`).
7. Create a pilot repository for the learner exercises: `scripts/learn init` (see `docs/pilot-interface.md`).

## Results

Suite `dev-sweep-v1`: 100 seeded runs. Each run has its own wind (0 to 8 m/s), and 67 runs have one injected sensor fault during the descent (stale altitude, GPS glitch or GPS loss). The pad radius is 0.25 m. Both sweeps below flew on 2026-11-29 on WSL2 with a local build of Copter 4.7.2, so they are equipment checks of a development suite. They are not held-out evaluation results.

| Measure | ArduPilot AUTO + LAND baseline | `prec_land_fsm.lua` from landing-pilot |
|---|---|---|
| Landed on the pad (within 0.25 m) | 86 | 85 |
| Landed off the pad | 7 | 2 |
| Abort declared by the script | 0 | 13 |
| Runs classed as failsafe | 6 | 0 |
| Timeout | 1 | 0 |
| Crash | 0 | 0 |
| CEP50, all runs | 0.124 m | 0.033 m |
| CEP95, all runs | 8.213 m | 5.092 m |

How to read this:

- The on-pad rate is about the same: 85 against 86 of 100. The script does not land on the pad more often than the baseline.
- The gain is precision: CEP50 is 0.033 m against 0.124 m.
- Of the 13 aborts, 7 came from the script's own drift and tilt guards. The other 6 were reported as `PILOT_OVERRIDE` after ArduPilot's EKF failsafe had switched the mode to LAND. The scoring ranks the abort class before the failsafe class, so those 6 runs are counted as aborts.
- 2 runs landed off the pad without an abort: seed 5247 (2.32 m from the pad centre) and seed 5283 (0.59 m).

The controller's per-run data, plots and full discussion are in landing-pilot: [README](https://github.com/CollinCraig/landing-pilot#results) and [`runs.csv`](https://github.com/CollinCraig/landing-pilot/blob/main/results/day5-dev-sweep-v1/runs.csv). The baseline sweep is described in `docs/sweep.md`.

## Limits of the scoring

- The four sweep-scoring limits that the Build 2 review left open (B2, B3, B5 and B6) are fixed. The fixes were merged in [PR #3](https://github.com/CollinCraig/precision-landing-lab/pull/3) (merge commit `1aaad667`), each with a regression test:
  - B2: two sweeps can no longer share one simulator instance.
  - B3: fault duration comes from the vehicle's dataflash log, not from telemetry replies.
  - B5: a run counts as a Lua controller run only when the vehicle log holds a MODE record with the reason SCRIPTING while the vehicle was armed and airborne.
  - B6: the plotter refuses seeds and records that the sweep plan does not hold.
- The landing-pilot sweep was scored again with the fixed rules. The numbers are identical.
- Remaining limit: a MODE record with the reason SCRIPTING shows that a script requested the mode. It does not show which script.
- The suite is a development suite. Evaluation numbers need pre-registered, held-out seeds (`docs/plan/landing-lab-plan-v2.md`, section 7).
- The wind, the sensor faults and the vehicle are ArduPilot's SITL models. Nothing here says how a real aircraft behaves.
- More limits: `docs/sweep.md`, section "Limits".

## Where it stands

Milestone M1, the first flight, is in progress.

| Works now | Not yet |
|---|---|
| ArduPilot Copter 4.7.2 SITL builds and flies a scripted GUIDED takeoff to 5 m, hold and LAND (gate P2-a) | Gazebo world with the camera and AprilTag pad |
| Pinned SITL launcher, locked MAVProxy dependencies | Vision-based landing and go-around logic |
| MAVLink log exporter (CRC-checked) and a three.js replay viewer | Results from pre-registered, held-out seeds |
| Learner package: `scripts/learn init`, step tests, hints, mastery gate | Pinned-container evidence (the sweeps so far are WSL2 equipment checks) |
| Rust run validator (`plv`) and CI | Any flight on hardware |
| Lua scripting in SITL: `--lua DIR` loads a folder of scripts (`docs/lua-scripting.md`) | |
| A 100-seed SITL sweep with wind and sensor faults, and dispersion and failure plots (`docs/sweep.md`) | |
| One sweep each of the baseline and of the landing-pilot controller (see "Results") | |

## Who wrote what

This repository is the **platform**. A team of AI agents (Claude and Codex models) builds it, and Collin Craig directs and reviews the work. Agent commits carry an agent identity such as `Landing Lab Agent (claude-sonnet-5-5)`. The agent-team log (`docs/evals/agent-team-log.md`) records selected platform tasks, who reviewed them and what the reviews found.

One caveat about older history: until 2026-11-11 (decision D-036), agent commits went out under Collin's name, so some of his commits from before that date contain agent-written changes. Since then, agents commit only under an agent identity.

Collin's own code is the landing controller, `lua/prec_land_fsm.lua` in [landing-pilot](https://github.com/CollinCraig/landing-pilot) (commit `63808af`, SHA-256 `d6aad1efa4082854c13b78ddd6f372e1826228b8ace92ba83319ef7e84f4e062`). He wrote it by hand. It is a state machine with abort guards that uses a supplied pad position. This repository holds no landing logic. A frame chain, an estimator and pad detection are not written yet.

## Architecture

![Architecture](docs/architecture.svg)

Details: `docs/architecture.md`, `docs/pilot-interface.md`.

## Plan and decisions

- Plan and sequence: `docs/plan/landing-lab-plan-v2.md`
- Milestones: `docs/milestones.md`
- Decision log: `docs/decisions.md`
- Upstream problems found by the lab: `docs/upstream-candidates.md`
- Open follow-ups: `docs/follow-ups.md`

Safety rules and numbered setup and run procedures follow ASD-STE100 Simplified Technical English, because those are the steps someone follows with the simulator or hardware running.

## License

Apache-2.0. See `LICENSE` and `NOTICE`. Third-party material: `THIRD_PARTY.md`. ArduPilot is not included in this repository.
