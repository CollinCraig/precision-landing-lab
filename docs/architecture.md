# Architecture

The lab flies a landing controller in ArduPilot SITL, records what happened from two independent sources (simulator truth and the vehicle's own log), and scores it. This repository is the harness. The controller lives in its own repository, [landing-pilot](https://github.com/CollinCraig/landing-pilot).

![Architecture](architecture.svg)

## Components

| Part | What it does |
|---|---|
| `python3 -m lab.supervise -- scripts/sitl-up` | Starts the pinned ArduPilot Copter 4.7.2 binary directly. It checks the source commit and the binary hash, and locks the port and the simulator instance. |
| `lab/supervise.py`, `lab/power.py` | Behind that command: start a simulator only on wall power, watch the power every 0.1 s, and stop the whole process group when power is lost. |
| `lab/endpoint.py` | Reserves the MAVLink port and the simulator instance, so two jobs never read or command the same simulator. |
| `lab/sweep.py`, `lab/sweep_flight.py` | Fly every seed of a registered suite on a fresh simulator, inject its wind and fault, and write one scored record for each run. |
| `lab/vehicle_log.py` | Reads the autopilot's dataflash log. It proves which kind of source requested a mode, and when a fault really started and ended. |
| `lab/sweep_plot.py` | Checks a sweep folder against its plan, then makes the dispersion plot, the failure taxonomy and the tables. |
| `lab/run.py`, `lab/link.py`, `lab/mission_io.py` | Run one external Python mission (`--pilot`) as a child process and write schema-1 evidence. |
| `lab/pilot_api.py`, `lab/mavlite.py`, `lab/learn_cli.py` | The pilot interface, its small MAVLink codec, and the learner commands (`scripts/learn`). |
| `lab/export_tlog.py`, `viewer/` | Convert a flight log and replay it in 3D in the browser. |
| `validator/` | `plv`, a Rust crate with no dependencies. It checks the format and the consistency of one run directory. |
| `worlds/` | Generates the Gazebo rooftop vertiport from the same city file that the viewer uses. The simulator does not load it yet (M2). |
| `evals/suites/` | Suite files. `registered.json` pins each one by SHA-256. |

## Two ways to fly a controller

| | Lua sweep | Python mission |
|---|---|---|
| Command | `python3 -m lab.sweep --lua <folder>` | `python3 -m lab.run --pilot <folder> ...`: see the [full command](pilot-interface.md) |
| Where the controller runs | Inside the autopilot | In a child process that talks JSON lines to the runner |
| Who starts SITL | The sweep, once for each seed | You, before the run |
| Output | A sweep folder with one run folder for each seed | One run folder |
| Contract | `docs/sweep.md`, `docs/lua-scripting.md` | `docs/pilot-interface.md`, `lab/PROTOCOL.md` |

## Who writes what

Agents build the platform. These pieces are Collin's own code, and agents do not write solutions for them:

| Piece | Milestone or decision | Status |
|---|---|---|
| Landing controller in Lua (`prec_land_fsm.lua`): states and abort guards | D-050 | Written, in landing-pilot |
| `mission.py`: takeoff, hold and land state machine | M1 | In progress, in landing-pilot |
| AprilTag detection and camera model | M2 | Planned |
| Frame chain and `TargetEstimate` producers (truth and camera) | M3 | Planned |
| Abort and go-around decisions on a camera estimate | M3 | Planned |
| Held-out evaluation seeds and conditions | M4 | Planned |

## Modes

| Mode | Target estimate from | Purpose |
|---|---|---|
| `truth` | Simulator ground truth | Tests guidance alone, with perfect perception. |
| `camera` | AprilTag on live camera frames | Tests the full chain. The controller must not read truth. |
| `offline` | Recorded frames, scored against truth | Tests detection alone, with no flight. |

Every flight so far uses truth: the sweep gives the Lua script the true pad offset. `camera` and `offline` are reserved names until M2. `plv` already rejects a `camera` run that declares a truth input.

## Interfaces

**Run directory.** `manifest.json` (what ran, with versions and Git commit), `result.json` (outcome and events) and `flight.tlog` (MAVLink). The contract is `docs/run-format-m1.md`, and `plv check <run directory>` enforces it. A sweep run adds `sweep-run.json` with the conditions, the touchdown error, the outcome class and the evidence for the fault and the controller (`docs/sweep.md`).

**Replay data.** `viewer.json` and a derived `result.json` (`viewer/FORMAT.md`).

**TargetEstimate (planned, M3).** One record for each perception tick: `t_sim` (s), `valid` (bool), `confidence` (0 to 1), `frame` (for example `body_frd` or `local_ned`), `position_m` (x, y, z), `source` (`truth` or `camera`), and optionally `latency_s`.

## Success definition (per run)

A run succeeds when all of these are true:

- The vehicle landed and disarmed.
- The horizontal error is at most 0.25 m.
- The touchdown speed is at most 0.5 m/s (proposed).
- It finished within 120 s (proposed).
- It stays disarmed on the ground for 5 s.

This is the target definition for M3. The development sweep uses a part of it: `landed_on_pad` means landed and disarmed within 0.25 m of the pad centre. The sweep records the touchdown speed and classes more than 2.0 m/s as a crash. It does not apply the other limits yet.

A correct abort (target lost, low confidence, pad occupied) is recorded separately and is not a crash.

## Evaluation rules

- Every planned seed is counted. The plotter refuses a sweep with a missing or repeated record, and a record that no longer has the SHA-256 in the summary of its sweep (new sweeps only, see `docs/sweep.md`).
- Development seeds and held-out evaluation seeds stay separate. `dev-sweep-v1` is a development suite.
- A suite is registered by hash before it flies. A changed file needs a new version.
- A run counts for a controller only when the vehicle's own log shows that a script requested a mode in flight.
- Repeats of a seed have the same conditions and nearly the same trajectory. They are not bit-exact, so each run keeps its logs.
