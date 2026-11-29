# The randomized SITL sweep and its plots

One command flies 100 seeded runs in SITL, each with its own wind and, in most runs, one simulated sensor fault. A second command turns the results into a touchdown dispersion plot, a failure taxonomy and a table. The point is to measure a landing controller at scale. Numbered steps follow ASD-STE100 (D-047); the rest is plain English.

**What it measures today.** Collin has not written his landing controller yet. Until he has, the sweep flies the **baseline**: ArduPilot's own AUTO mission (takeoff to 10 m, hold 3 s, LAND at the pad). Every record, table and plot title says "baseline" and "not the owner's controller". The platform holds no landing logic of its own: `lab/sweep_flight.py` uploads that mission, arms, switches faults on and off, and observes.

**What it is not.** The suite `dev-sweep-v1` is a platform development suite. It is not the evaluation seed set and not a held-out set; Collin designs those (M4, plan v2 section 7). On WSL every run is an equipment check, never M1 evidence (D-046).

## Run it

1. Go to the repository folder.
2. Check the power guard: `python3 -m lab.power`. It must show "AC online".
3. Run the sweep: `python3 -m lab.sweep`. It prints one line for each run.
4. Read the last lines. They show the count for each outcome class and the sweep folder.
5. Make the plots: `python3 -m lab.sweep_plot <sweep folder>`.
6. Open `plots/summary.md` and the two pictures in the sweep folder.

On WSL the sweep command is:

```sh
SITL_BIN_SHA256="$(cat local/sitl-bin.sha256)" PYTHONPATH=~/m1-pkgs python3 -m lab.sweep
```

One run takes 12 to 13 s on the development PC, at ten times real speed. The full 100 runs took 21 minutes there. Useful options:

| Option | Meaning |
|---|---|
| `--limit N` | Run only the first N seeds of the suite. |
| `--seed S` | Run only seed S (repeatable). The seed must be in the suite. |
| `--lua DIR` | Load the Lua scripts in DIR: the owner's controller. Without it, the baseline flies. |
| `--port PORT` | UDP port of the SITL link (default 14550). Use a free port when another simulator runs on the computer. |
| `--out DIR` | Sweep folder. It must not exist. Default: `runs/sweeps/<suite>-<controller>-<UTC time>`. |
| `--max-minutes M` | Wall-time budget of the whole sweep (default 110). |
| `--suite FILE` | Another suite file. |
| `--container IMAGE@sha256:...` | Record the pinned container image. Without it, runs are equipment checks. |

The sweep exits with status 0 when every planned seed ran and none failed for an infrastructure reason. Landing outcomes don't change the exit status: a sweep full of crashes is still a complete sweep.

## What one run does

For each seed, in order, the sweep:

- works out the wind and the fault from the seed and writes them to `conditions.parm`;
- checks that nothing else sends MAVLink to its port, then starts a fresh SITL through `python3 -m lab.supervise`, so the wall-power guard admits and watches every start;
- waits for the pre-arm checks, uploads the mission, switches to AUTO and arms;
- during the descent, switches the fault on at its start time and off again after its duration;
- records the true touchdown point from simulator truth (`SIM_STATE`), then waits for the disarm;
- stops the simulator by signalling only the supervisor it started, and writes the run folder.

Truth is used for scoring only. Nothing sends it to the vehicle, except the two `SCR_USER` values described under "With your own Lua controller".

## Conditions and the SIM_ parameters behind them

Every value comes from `random.Random(seed)`, drawn in a fixed order, so a seed always gives the same conditions. `tests/test_sweep.py` pins the values of three seeds.

| Condition | Range in `dev-sweep-v1` | ArduPilot parameter | What the parameter does |
|---|---|---|---|
| Wind speed | 0 to 8 m/s | `SIM_WIND_SPD` | Mean wind speed. Set at boot. |
| Wind direction | 0 to 360 degrees | `SIM_WIND_DIR` | Direction the wind comes from, true degrees. Set at boot. |
| Gusts | 0 to 2 m/s | `SIM_WIND_TURB` | Random variation on top of the mean wind. Set at boot. |
| Wind profile | fixed | `SIM_WIND_T 0`, `SIM_WIND_T_ALT 10` | Square-root profile: no wind at the ground, full wind at 10 m and above. |
| Stale altitude | 20 % of seeds | `SIM_BARO_FREEZE`, `SIM_BAR2_FREEZE` | Both simulated barometers keep reporting their last height. |
| GPS glitch | 20 % of seeds | `SIM_GPS1_GLTCH_X`, `SIM_GPS1_GLTCH_Y` | Adds a fixed offset to the GPS position, in degrees of latitude and longitude. The sweep converts 2 to 10 m in a random direction. |
| GPS loss | 20 % of seeds | `SIM_GPS1_ENABLE` | 0 switches the simulated GPS off; 1 switches it on again. |
| No fault | 40 % of seeds | none | Wind only. |

A fault starts 0 to 8 s (simulation time) after the descent begins and lasts 2 to 10 s. The sweep sets and clears it with MAVLink `PARAM_SET` and records the time and the autopilot's confirmation of each change. `AUTO_OPTIONS 3` is also set at boot so that the baseline mission can arm and take off in AUTO without a throttle stick.

Why the wind profile: with full wind at ground level, the simulated vehicle touched down but ArduPilot's landing detector never saw it settle, so every windy run ended as a timeout. The square-root profile is ArduPilot's default shape; the sweep only lowers its full-strength height from 60 m to 10 m so that the wind in the suite file is the wind at the hold height.

In the 100 registered seeds the draw gives 33 runs without a fault, 24 with stale altitude, 21 with a GPS glitch and 22 with a GPS loss.

## The suite file and pre-registration

`evals/suites/dev-sweep-v1.json` holds the 100 seeds, every range above, the mission, the limits and the scoring thresholds. It is committed before the runs it describes, and each run record stores the SHA-256 of the suite file it used.

- Don't edit a suite after results exist. Make `dev-sweep-v2.json` instead.
- Every seed counts. A seed that didn't run is listed in `sweep-summary.json` under `not_run_seeds`.
- The plan asks for TOML suite files; this one is JSON because the WSL Python (3.10) has no TOML reader. The format can change with the next suite.

## Bounded time

- One run: at most 240 s of wall time and 180 s of simulated flight after arming; 120 simulated seconds to become ready; 60 s for the first telemetry after the start.
- The whole sweep: `--max-minutes` (default 110). The sweep starts a run only when a full run still fits in the budget. Seeds that don't fit are listed as not run.
- Ctrl-C stops the current run, stops its simulator, writes the summary and exits.

## Results

The sweep folder holds `sweep-summary.json` and one folder for each run:

| File | Content |
|---|---|
| `manifest.json`, `result.json`, `flight.tlog` | The run format of `docs/run-format-m1.md`, schema 1, unchanged. `plv check` reads them. |
| `sweep-run.json` | The sweep record: format `pll-sweep-run`, version 1 (below). |
| `conditions.parm` | The boot parameters of this run. |
| `sitl.log` | Output of the supervisor and SITL. |
| `sitl/` | The SITL work directory with the full dataflash log (`sitl/logs/*.BIN`, about 5 MB for each run). |
| `aux.tlog` | Diagnostic MAVLink messages, as in other runs. |

`sweep-run.json` fields: `run_id`, `seed`, `suite` (name, version, file hash), `controller` (kind `baseline` or `lua`, with the script file hashes), `conditions`, `boot_params`, `pad`, `outcome` (`class`, `detail`), `touchdown` (true north, east and radial error in metres, the estimate's radial error, the touchdown speed), `final`, `timeline_sim_s`, `max_height_m`, `fault_actions`, `modes`, `statustext`, `speedup`, `wall_s`, `schema1_success` and `cleanup_error`.

Schema 1 has no fields for conditions or landing error, and its rules say that new evidence needs a new schema, not extra fields. So the sweep leaves schema 1 alone and writes its own versioned record beside it (D-051). In `result.json`, `success` is true only for `landed_on_pad`. Schema 1 also has no failure code for a flight outcome, so `timeout` maps to `timeout`, `not_armed` to `readiness_failed`, an infrastructure failure to its own code, and every other class to `mission_exception` with the class named in the detail. `sweep-run.json` is the record to read. Result format v2 (D-049) is the place to merge the two.

## Outcome classes

Each run gets exactly one class. The first rule that matches wins.

| Class | Rule |
|---|---|
| `infrastructure` | The run could not be flown or observed: no link, power refused or lost, SITL stopped, a stop signal, a runner error. Left out of the rates, always listed. |
| `not_armed` | The vehicle never armed inside the ready limit. |
| `crash` | ArduPilot reported a crash, or the true touchdown speed was above 2.0 m/s. |
| `timeout` | A time limit ended the run before the disarm. |
| `abort` | The controller declared an abort: a text message that starts with `PLL-ABORT`. |
| `failsafe` | A fault triggered an ArduPilot failsafe: a failsafe or EKF-variance message, or, for the baseline, a mode change out of AUTO. |
| `no_touchdown` | The vehicle disarmed, but the tracker saw no touchdown. |
| `landed_off_pad` | It landed and disarmed, and the true touchdown point is more than 0.25 m from the pad centre. |
| `landed_on_pad` | It landed and disarmed within 0.25 m. |

The touchdown is the first truth sample below 0.10 m after the descent began. Touchdown speed is the fastest true descent rate in the 0.5 s before it. The 0.25 m radius is the success threshold in `docs/architecture.md`; the 2.0 m/s crash speed is a platform guess. Both are in the suite file.

## The plots

`python3 -m lab.sweep_plot <sweep folder>` writes into `<sweep folder>/plots/`:

- `touchdown-dispersion.png` and `.svg`: every true touchdown point relative to the pad centre, coloured and shaped by the injected fault, with the pad circle and two CEP circles. When some touchdowns are far from the pad, a second panel shows the area near the pad and says how many points are outside it.
- `failure-taxonomy.png` and `.svg`: the number of runs in each outcome class, split by injected fault.
- `summary.md` and `runs.csv`: the same numbers as text, with one row for every run.

Definitions: **CEP50** and **CEP95** are the radii, centred on the pad centre, that contain 50 % and 95 % of the observed touchdowns. They are plain percentiles of the radial error with linear interpolation; no distribution is assumed. They include every run that touched down, whatever its class, and the table says how many runs did not. The on-pad rate comes with a 95 % Wilson interval. The tables need only Python; the pictures need matplotlib, which is in `requirements-m1.lock`.

Unit tests use synthetic fixture data only. Those records carry `"synthetic": true`, and the plotter then writes "SYNTHETIC FIXTURE DATA" on every output.

## First baseline sweep (2026-11-29, equipment check)

The first full run of `dev-sweep-v1` flew the baseline on WSL2 with a local SITL build, so it is an equipment check and not evidence (D-046). All 100 seeds ran in 21 minutes.

| Outcome | Runs | Notes |
|---|---|---|
| landed on pad | 86 | 95 % Wilson interval of the rate: 0.78 to 0.92 |
| landed off pad | 7 | 0.26 to 1.9 m from the centre |
| failsafe | 6 | All six had a GPS loss. ArduPilot's EKF failsafe took over and the vehicle came down 8 to 21 m from the pad. |
| timeout | 1 | A GPS glitch run that touched down 2.2 m away and did not disarm inside the limit. |

CEP50 was 0.12 m and CEP95 was 8.2 m: the six failsafe landings set the tail. No run crashed, and none failed for an infrastructure reason. These numbers describe ArduPilot's own LAND under this suite. They are not a result for the owner's controller, and repeats of a seed differ by a few centimetres.

## With your own Lua controller

`python3 -m lab.sweep --lua lua/landing` loads your scripts into every run and labels the records `lua`, with the SHA-256 of each script file. The sweep refuses an empty folder; it never falls back to the baseline silently.

- The mission is the same as the baseline's, including ArduPilot's LAND as its last item. When and how your script takes over is your design.
- `SCR_USER1` and `SCR_USER2` hold the pad centre's distance north and east of home in metres (20 and 10 in this suite).
- Start a text message with `PLL-ABORT` to declare an abort.
- A mode change by your script does not count as a failsafe.

These conventions are proposals (D-050). `lua/landing/README.md` and `docs/lua-api-cheatsheet.md` have the rest.

## Limits

- Runs are not bit-exact. Faults are switched over MAVLink, so their timing moves by a few hundredths of a simulated second between repeats of the same seed. The conditions are exact; the trajectory is close.
- The wind model, the sensor faults and the vehicle are ArduPilot's SITL models. Nothing here says how a real aircraft behaves.
- The baseline lands under ArduPilot's own position controller with a noise-free simulated GPS, so its touchdown error is small whenever the GPS works. That is a property of the baseline, not a target the platform sets.
- One simulator at a time for each port. Two sweeps on one computer need two ports.
- A full sweep keeps about 500 MB of dataflash logs. Move old sweep folders away when they are no longer needed.
