# The randomized SITL sweep and its plots

One command flies 100 seeded runs in SITL, each with its own wind and, in most runs, one simulated sensor fault. A second command turns the results into a touchdown dispersion plot, a failure taxonomy and a table. The point is to measure a landing controller at scale. Numbered steps follow ASD-STE100 (D-047); the rest is plain English.

**What it measures.** Without `--lua`, the sweep flies the **baseline**: ArduPilot's own AUTO mission (takeoff to 10 m, hold 3 s, LAND at the pad). Every record, table and plot title says "baseline" and "not the owner's controller". The platform holds no landing logic of its own: `lab/sweep_flight.py` uploads that mission, arms, switches faults on and off, and observes.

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
| `--limit N` | Development subset: run only the first N seeds of the suite. The plan records the seeds left out. |
| `--seed S` | Development subset: run only seed S (repeatable). The seed must be in the suite. |
| `--lua DIR` | Copy the Lua scripts in DIR once and load the copies: the owner's controller. Without it, the baseline flies. |
| `--port PORT` | UDP port of the SITL link (default 14550). The sweep reserves it first and refuses to start when it is taken. |
| `--out DIR` | Sweep folder. It must not exist. Default: `runs/sweeps/<suite>-<baseline or scripts>-<UTC time>`. |
| `--max-minutes M` | Wall-time budget of the whole sweep (default 110). |
| `--suite FILE` | Another suite file. It must be registered (see "The suite file and pre-registration"). |
| `--allow-unregistered` | Development only: run a suite that is not registered. Every record then says so. |
| `--container IMAGE@sha256:...` | Name the pinned container image. The sweep cannot verify it, and the record says that. Without it, runs are equipment checks. |

The sweep exits with status 0 when every planned seed ran and none failed for an infrastructure reason. Landing outcomes don't change the exit status: a sweep full of crashes is still a complete sweep.

## What one run does

Before the first run, the sweep reserves its UDP port, makes the sweep folder, copies the Lua scripts (with `--lua`) and writes `sweep-plan.json`. Then, for each seed, in order, it:

- works out the wind and the fault from the seed and writes the boot parameters (wind, and `AUTO_OPTIONS`) to `conditions.parm`;
- binds the port with a socket that no other program can share, and checks that nothing already sends MAVLink to it;
- starts a fresh SITL through `python3 -m lab.supervise`, so the wall-power guard admits and watches every start. Each run has its own SITL work directory inside its run folder;
- uploads the mission, waits for the pre-arm checks, switches to AUTO and arms;
- during the descent, switches the fault on at its start time and off again after its duration, with MAVLink `PARAM_SET`;
- records the true touchdown point from simulator truth (`SIM_STATE`), then waits for the disarm;
- stops the simulator by signalling only the supervisor it started, reads the supervisor's exit status, and writes the run folder.

The sweep stops, and starts no further simulator, when the port is busy, when the supervisor cannot confirm that its simulator stopped (exit status 5), when a signal killed the supervisor (a negative exit status, for example -9), or when wall power was refused or lost. A killed supervisor cannot stop its simulator, so the run is an `infrastructure` failure, also when it had already landed. Check for a leftover `arducopter` before the next start.

**Three uses of simulator truth.** The sweep is not blind to truth, also not on the baseline:

1. Mission setup: home and the pad position of the uploaded mission items come from the true start position.
2. Fault timing: the fault schedule counts from the true start of the descent.
3. Scoring: the touchdown point and the touchdown speed are true values.

With `--lua`, the two `SCR_USER` values also give the script the true pad offset (see "With your own Lua controller").

## The port: one reader, one simulator

Two programs that listen on one UDP port take each other's telemetry, and the second one can command the first one's simulator. So the sweep takes three steps before it reads anything (`lab/endpoint.py`):

1. It takes the reservation lock of the port (`sitl-endpoint-PORT.lock` in `$XDG_RUNTIME_DIR`). A second sweep or test on that port stops at once, with exit status 2. It makes no folder and opens no socket.
2. It checks the launcher lock of the port. A simulator that already runs on the port keeps the sweep out, also when it is silent. The launcher always holds that lock, also when you start it with a lock file of its own (`SITL_LOCK_FILE`).
3. It takes the lock of SITL instance 0 on its network (`sitl-instance-NETWORK-0.lock`). Every sweep starts instance 0, and the instance number fixes the RC input port (UDP 5501). So a second sweep on the same network stops here, with exit status 2, also when it uses another `--port`.
4. It checks the live lock of that instance (`sitl-instance-NETWORK-0.live.lock`). Every launcher holds this lock itself, and its simulator inherits it. The kernel frees the lock only when that simulator process is gone. A simulator that is still alive after its sweep ended keeps the next sweep out here, with exit status 2.
5. It binds the port without `SO_REUSEADDR`. The bind fails when any other socket has the port, and no later socket can share it.

While the reservation is held, the SITL launcher refuses to start on that port or with that instance number for anyone but the holder (`docs/sitl-up.md`). The holder writes a random token into its lock files and gives it to its own launcher; a launcher without that token stays out. The reservation lasts for the whole sweep.

**After a doubtful teardown.** When the supervisor cannot confirm that the simulator stopped, the sweep stops and releases its reservation. The simulator that it started may still run. Its launcher could not hold the instance lock, because the sweep held it. That is why the live lock exists: the instance stays taken until the leftover process is really gone, and no timer or status file decides it. A sweep that is refused there names the lock file. Find the leftover `arducopter` process, stop it, and start again. Sweeps and launchers from a checkout older than this change do not know the live lock: do not mix them with new ones on one network.

To run two sweeps at the same time, give each one its own network namespace. The instance lock is for each network, so the two sweeps do not stop each other there. The port locks are for the whole computer, so the two sweeps still need two ports.

Locks work only between programs that use the same lock folder. On a shared computer, also give each sweep its own network: run it in a private network namespace, or use a port that you know is free. Never share 127.0.0.1:14550 with another job.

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

A fault starts 0 to 8 s (simulation time) after the descent begins and lasts 2 to 10 s. The sweep sets and clears it with MAVLink `PARAM_SET` and records the time of each request and of its reply. After the run it reads the vehicle's own log for the time at which the autopilot applied each change (see "Results"). `AUTO_OPTIONS 3` is also set at boot so that the baseline mission can arm and take off in AUTO without a throttle stick.

Why the wind profile: with full wind at ground level, the simulated vehicle touched down but ArduPilot's landing detector never saw it settle, so every windy run ended as a timeout. The square-root profile is ArduPilot's default shape; the sweep only lowers its full-strength height from 60 m to 10 m so that the wind in the suite file is the wind at the hold height.

In the 100 registered seeds the draw gives 33 runs without a fault, 24 with stale altitude, 21 with a GPS glitch and 22 with a GPS loss.

## The suite file and pre-registration

`evals/suites/dev-sweep-v1.json` holds the 100 seeds, every range above, the mission, the limits and the scoring thresholds. It is committed before the runs it describes.

`evals/suites/registered.json` freezes it with two digests: the SHA-256 of the suite file, and a digest of the whole ordered list of every seed with its wind and fault. The second digest also freezes the code that draws the conditions. The sweep computes both before it runs.

- A suite whose name and version are registered must match both digests. If the file or the draw changed, the sweep refuses to run. Make `dev-sweep-v2.json` and register it.
- The sweep checks the shape of the file and every number that it uses before it reserves the port. `purpose` and `registered` are notes for people: they must be there, but the sweep does not check their content. A missing section, a value that is not finite, a range in the wrong order, or a name or version that gives no valid run ID (letters, digits, hyphens and underscores, 128 characters at most, with the attempt token below) is a usage error (exit status 2).
- A suite that is not registered runs only with `--allow-unregistered`, and every record then says "not registered".
- `sweep-plan.json` is written before the first flight. It holds the suite identity, the selected seeds, the option that selected them and the seeds of the suite that were left out. A one-seed run therefore cannot pass as the suite.
- Each sweep also makes one random attempt token (8 hexadecimal characters). `sweep-plan.json` holds it as `attempt`, and every run ID ends with it: `<suite>-v<version>-<arm>-s<seed>-a<token>`. Two sweeps of the same seeds therefore never share a run ID. Older sweeps have run IDs without a token, and the plotter still reads them.
- Every seed counts. A seed that didn't run is listed in `sweep-summary.json` under `not_run_seeds`.
- The scoring code has a version too: the record format. Records of two formats are never counted in one table.
- The plan asks for TOML suite files; this one is JSON because the WSL Python (3.10) has no TOML reader. The format can change with the next suite.

## Bounded time

- One run: at most 240 s of wall time and 180 s of simulated flight after arming; 120 simulated seconds to become ready; 60 s for the first telemetry after the start.
- The whole sweep: `--max-minutes` (default 110). The sweep starts a run only when a full run still fits in the budget. Seeds that don't fit are listed as not run.
- Ctrl-C stops the current run, stops its simulator, writes the summary and exits.

## Results

The sweep folder holds `sweep-plan.json` (written first), `sweep-summary.json` (written last), `lua-snapshot/` (the read-only copies of the scripts, only with `--lua`) and one folder for each run, named by its run ID:

| File | Content |
|---|---|
| `manifest.json`, `result.json`, `flight.tlog` | The run format of `docs/run-format-m1.md`, schema 1, unchanged. `plv check` reads them. |
| `sweep-run.json` | The sweep record: format `pll-sweep-run`, version 3 (below). |
| `conditions.parm` | The boot parameters of this run. |
| `sitl.log` | Output of the supervisor and SITL. |
| `sitl/` | The SITL work directory with the vehicle log: the full dataflash log that the autopilot writes itself (`sitl/logs/*.BIN`, about 5 MB for each run). It is evidence, not only a debug aid: keep it with the record. |
| `aux.tlog` | Diagnostic MAVLink messages, as in other runs. |

`sweep-run.json` fields: `run_id`, `seed`, `suite` (name, version, file hash, plan digest, registered or not), `arm` (`baseline` or `scripts`), `controller` (below), `evidence` (`equipment-check`, or the container image that the caller named), `conditions`, `boot_params`, `pad`, `outcome` (`class`, `detail`, `observed`), `fault_exposure`, `vehicle_log`, `touchdown` (true north, east and radial error in metres, the estimate's radial error, the touchdown speed, all unrounded), `final`, `timeline_sim_s`, `max_height_m`, `max_impact_mps` (the fastest ground contact), `fault_actions`, `events`, `modes`, `statustext`, `speedup`, `wall_s`, `schema1_success`, `cleanup_error`, `port_busy` and `teardown` (the supervisor's exit status).

- `vehicle_log` names the dataflash log of the run (`file`, `sha256`, `bytes`), lists its MODE records (`modes`: time in seconds, mode number, reason number) and says in `error` why a log could not be used (none, more than one, unreadable). `lab/vehicle_log.py` reads the log with no extra package. Its times are the autopilot's own time since boot, the same clock as the telemetry times in the record.
- `controller.kind` says who flew, and it has three values (D-052):
  - `lua`: scripts were supplied, and the vehicle log holds a MODE record with reason SCRIPTING (32) that was in force while the vehicle was armed and airborne, before the touchdown and before any disarm (the first of the two ends the credit). The autopilot writes that reason itself when a script calls `vehicle:set_mode()`. `controller.takeover.evidence` holds the record (mode, log time, how many such records).
  - `unattributed`: scripts were supplied and something took the mode away from the mission in flight, but nothing shows that a script asked. That is the case when telemetry showed GUIDED and the log names no script (or there is no log), and when the log names a ground station, RC or companion link as the requester of a mode change in flight. Such a run is not a controller result and not a clean baseline.
  - `baseline`: everything else, also with loaded scripts that never took over, and every run without scripts.
  `controller.scripts_supplied` lists the copied script files with their SHA-256. `controller.takeover` also keeps `guided_seen_s` (GUIDED in telemetry, a hint only), `mode_changes_in_flight` and a `detail` sentence.
- `fault_actions` has one entry for each parameter request, with its phase (`on` or `off`), the requested value, and whether its own reply arrived. One reply confirms one request, and only a reply with the requested value. A reply to the switch-off request never confirms the switch-on.
- `fault_exposure` says what the evidence proves about the fault. A parameter change is proved by its PARM record in the vehicle log (exact time, `evidence` is then `vehicle_log`) or, failing that, by its own reply (`evidence` is `replies`: the change happened somewhere between the request and the reply).
  - `injected` is `confirmed`, `unconfirmed` (a switch-on has neither a log record nor a reply), `not_sent` (the flight ended before the fault time) or `after_flight` (the switch-on took effect, or may have, at or after the end of the flight). The flight ends at the touchdown, or at the disarm when no touchdown was seen. The sweep sends no switch-on after that.
  - `duration` is the time in flight with the whole fault switched on. Its `status` is `measured` (the switch-on and the switch-off are both in the vehicle log, and the switch-off came before the flight ended: `seconds` is the interval between the two log records), `until_flight_end` (the switch-on is in the log, the log holds no end of the fault before the flight ended, and no switch-off was requested before that end: `seconds` runs to that end), `bound` (anything else with a confirmed injection: `seconds` is `null`, and only `at_least_s` and `at_most_s` are given) or `unknown` (no confirmed injection). `assigned_s` is the duration that the seed assigned. `basis` names the evidence: `vehicle_log`, `vehicle_log_and_requests` (a bound from the logged switch-on and a request time) or `telemetry`. The fault ends at the first log record in which a fault parameter leaves its switch-on value, whoever requested that change.
  - A missing switch-off reply never gives a measured duration. Unless the vehicle log holds the switch-off, the status is `bound`: at least the time until the switch-off was requested, at most the time until the flight ended.
  - Telemetry alone never gives a measured or whole duration. The time of a request or of a reply is the time of the latest position sample that the sweep had received. A request and its reply can carry the same time, and a reply time can be earlier than the change in the vehicle log (seed 5200 of the first Lua sweep: reply 88.637 s, log 88.649526 s). So when a switch-on is known from its reply only, or the run has no readable log, the status is `bound` with `basis` `telemetry`: `at_least_s` is 0 and `at_most_s` runs from the last switch-on request to the end of the flight. `on_s` and `off_s` are vehicle log times or `null`.
  - `complete` is true only when the duration is `measured` and within 0.2 s of the assigned one. In the 63 runs of the first baseline sweep whose fault ended in flight, the logged duration differed from the assigned one by -0.04 to +0.09 s.

Format 2 records (2026-11-29, before this change) gave `lua` to any run with scripts in which GUIDED was seen, and called a fault `complete` when both replies came. The plotter does not repeat either claim: it reads the vehicle log in each run folder and applies the rules above (see "The plots"). Format 1 records (the first sweeps of 2026-11-29) have no `fault_exposure` and no takeover evidence. The plotter still reads them and says what they cannot show.

`sweep-summary.json` lists every run with its run ID, seed, class, controller, fault, radial error and `record_sha256`, the SHA-256 of the exact bytes of its `sweep-run.json`. `"record_digests": true` in `sweep-plan.json` says that the summary must have these digests.

Schema 1 has no fields for conditions or landing error, and its rules say that new evidence needs a new schema, not extra fields. So the sweep leaves schema 1 alone and writes its own versioned record beside it (D-051). In `result.json`, `success` is true only for `landed_on_pad`. Schema 1 also has no failure code for a flight outcome, so `timeout` maps to `timeout`, `not_armed` to `readiness_failed`, an infrastructure failure to its own code, and every other class to `mission_exception` with the class named in the detail. `sweep-run.json` is the record to read. Result format v2 (D-049) is the place to merge the two.

## Outcome classes

Each run gets exactly one class. The first rule that matches wins.

| Class | Rule |
|---|---|
| `infrastructure` | The run could not be flown or observed: no link, a busy port, missing startup telemetry, a refused mission upload, power refused or lost, SITL stopped, an unconfirmed cleanup, a stop signal, a runner error, a ground contact for which the simulator gave no usable speed, or a flight whose takeoff or end was hidden because the simulator gave no usable height. Left out of the rates, always listed. |
| `not_armed` | The vehicle never armed inside the ready limit. |
| `crash` | ArduPilot reported a crash (`Crash: ...`) after arming, or the vehicle hit the ground faster than 2.0 m/s at any contact after the takeoff, also when it bounced and then landed softly. |
| `timeout` | A time limit ended the run before the disarm. |
| `abort` | The controller declared an abort after arming: a text message that starts with `PLL-ABORT`. |
| `failsafe` | A fault triggered an ArduPilot failsafe after arming: a message that starts as ArduPilot's failsafe messages do (for example `EKF Failsafe`, `EKF variance`, `Radio Failsafe`), or, for a baseline run, a mode change out of AUTO. |
| `no_touchdown` | The vehicle disarmed, but the tracker saw no touchdown before the disarm. |
| `landed_off_pad` | It landed and disarmed, and the true touchdown point is more than 0.25 m from the pad centre. |
| `landed_on_pad` | It landed and disarmed within 0.25 m. |

The class is one label, so a higher rule can cover a lower one: a timeout ranks before an abort, a failsafe and the landing place. `outcome.observed` therefore keeps each observation on its own: a crash text, an abort text, a failsafe, whether the vehicle disarmed, and whether the touchdown was on or off the pad. An abort ranks before a failsafe, so the failsafe row is not the number of runs with a failsafe message. `summary.md` states the overlap below the class table, for example "6 of 13 aborts also logged an EKF failsafe message".

Only text messages after arming count, and only in ArduPilot's own shapes. A pre-arm warning, a "cleared" notice, or a script text that only holds the word "failsafe" does not classify a run. The record keeps these events in `events`, apart from the display list `statustext` (which stops at 300 texts).

The touchdown is the first truth sample below 0.10 m after the vehicle was airborne (1 m above the ground). When the vehicle rises above 1 m again while armed, that touch was not the landing: the next one counts. Ground contact after the disarm is never a touchdown: a vehicle that disarms in the air has none, also when it falls softly onto the pad. The disarm time is the first HEARTBEAT that shows it, so the tracker cannot see a disarm that is less than one heartbeat before the contact. It does not need the full climb: a vehicle that rises 3 m and falls is scored. Touchdown speed is the fastest true descent rate in the 0.5 s before it. `max_impact_mps` in the record is the highest such speed over every ground contact after the takeoff, before or after the disarm. The crash rule uses it, so a bounce or a second landing cannot hide a hard impact. NaN and Inf in the simulator truth are not measurements: such a height is never a contact, and such a speed is left out. Speeds received while the height was unusable still count toward the next contact. A contact with no usable speed at all has an unknown impact (`speed_mps` is null), so the run is `infrastructure` unless another contact was already a crash. The same rule holds when the last height of the run was unusable, also when the vehicle never passed 1 m: nobody saw what the vehicle hit after the last usable one. Heights that become unusable only after the disarm, with the vehicle last seen on the ground, hide nothing and change no result. It also holds when a height was unusable while the vehicle was armed and the vehicle was never seen above 1 m: nobody saw whether it flew. The classifier compares unrounded values: 0.2504 m is off the pad, and exactly 0.25 m is on it. The 0.25 m radius is the success threshold in `docs/architecture.md`; the 2.0 m/s crash speed is a platform guess. Both are in the suite file.

## The plots

`python3 -m lab.sweep_plot <sweep folder>` writes into `<sweep folder>/plots/`:

- `touchdown-dispersion.png` and `.svg`: every true touchdown point relative to the pad centre, coloured and shaped by fault, with the pad circle and two CEP circles. When some touchdowns are far from the pad, a second panel shows the area near the pad and says how many points are outside it.
- `failure-taxonomy.png` and `.svg`: the number of runs in each outcome class, split by fault.
- `summary.md` and `runs.csv`: the same numbers as text, with one row for every run. Each CSV row also carries the suite and its hash, the controller attribution, the evidence designation, the synthetic marker and, in the last column, `sweep_complete`, so a row that leaves the folder still says what it is. `sweep_complete` is `yes` when the sweep wrote its summary and every planned run has a record, and `no` otherwise.

**The plotter checks the folder first.** It compares the records with `sweep-plan.json` and `sweep-summary.json` and stops, with exit status 2 and no output, when:

- a run that the sweep reported has no record (a deleted failed run would raise the rate);
- two records have the same seed, a record is not in its own run folder, or a record is outside the plan;
- the records differ in suite (name, version or file hash), pad, supplied scripts or record format;
- the summary disagrees with the records. The plotter counts the outcome classes again from the records and compares them with the counts of the summary. It also compares the seed, the run ID, the class and the radial touchdown error of every reported run with its record. It compares the controller and the fault too when the summary has them;
- a record file does not have the SHA-256 that the summary gives for it, the summary has digests for only some runs, or it has none and the plan says that it must (see "What the record digests prove");
- a landing has no touchdown, a touchdown value is missing or not a finite number (only an `infrastructure` or `crash` record may have an unknown touchdown speed, null), the summary leaves out the radial error of a run, the radial error is not the distance of the touchdown coordinates, or a landing class disagrees with the pad radius;
- a seed is both a reported run (or a record) and a seed that the sweep listed as not run, or a record is not in the summary;
- the list of not-run seeds holds a seed that the plan never held, or the same seed twice (the plan itself may not repeat a seed either);
- the plan has an attempt token and the run ID of a record is not the one that the suite, arm, seed and token give (a record of another sweep of the same seeds), also with `--partial`;
- a format 2 or format 3 record has another arm, other script hashes or another plan digest than `sweep-plan.json`;
- a format 2 or format 3 folder has no `sweep-plan.json`, or the plan or a record has no plan digest. A summary alone is not enough for these formats, and two missing digests never count as equal;
- the folder has no plan and no summary;
- an output file would go into `lua/landing/` (the output folder, or one file name in it that is a link).

Format 1 folders have no plan file, so they are checked against their summary only.

**What the record digests prove.** The summary of a new sweep holds the SHA-256 of every record file, so any change to a record after the sweep is detected as long as the summary was not changed too. That is a check against mix-ups and accidental edits, not a signature. Someone who changes a record and its digest in the summary passes the check. Older summaries have no digests. Their records are checked only for seed, run ID, class, controller, fault, radial error and counts, so a touchdown that moved to another point at the same radius, for example from (0.10, 0) to (0, 0.10), is not seen there. An unfinished sweep has no summary, so its records have no digest to check either.

Seeds that the sweep itself listed as not run make the output "PARTIAL: n of m planned runs have a record". A sweep that died before its summary plots only with `--partial`, also when every planned run has a record. Its tables and pictures then start with "UNFINISHED SWEEP" and also say "PARTIAL", and `sweep_complete` is `no` in `runs.csv`. A development subset is labelled with its share of the suite.

**Faults.** A format 2 or format 3 run is in a fault column only when the injection is `confirmed`. A run whose assigned fault was not confirmed is in the column "assigned, not confirmed injected". `summary.md` adds a table for each fault: runs assigned, confirmed injected, duration measured (switch-on and switch-off in the vehicle log), flight ended during the fault, duration only bounded, and measured within 0.2 s of the assigned duration. Compare faults only over the confirmed runs. `runs.csv` has the duration of each run with its status, its bounds and the assigned value.

**Controller.** The title says "Lua controller" only when the vehicle log of every run shows that a script requested a mode in flight (MODE reason SCRIPTING). Loaded scripts without a takeover give "Baseline: ArduPilot AUTO mission with Lua scripts supplied; no script took control (not a controller result)". Any other sweep with scripts is titled "MIXED", with three counts: Lua runs, unattributed runs and baseline runs. `summary.md` then has a "Controller attribution" table with the runs, the landings and the CEP values of each group, so the numbers of the Lua runs can be read on their own. A format 1 sweep with scripts is titled "takeover unknown": those records hold no takeover evidence.

**Format 3 folders.** The plotter checks each strong claim of a record against the evidence inside that record; for the `lua` label it does not open the log file. A `lua` label needs `controller.takeover.evidence` with reason SCRIPTING, the hash and the MODE records of the vehicle log (`vehicle_log`), and the timeline, and the current rule must give Lua credit from those MODE records. The window from the takeoff to the end of the credit must be longer than zero: a record with the takeoff and the disarm at one time, or with a timeline that has no touchdown, no disarm and no end of the observation, earns no credit (a new run with such an open timeline is scored `unattributed`). A record without that is counted as unattributed, and `summary.md` lists it under "The Lua label of N records was refused". For the fault duration the plotter reads the vehicle log in the run folder when its SHA-256 is the one that the record names. It then shows the duration that the current rule gives from that log, never the duration saved in the record, and lists a run whose saved duration differs under "The fault duration of N records was replaced". A record without its action list (`fault_actions`) is scored from that log alone: the switch-on and the end of the fault are read from its PARM records, and without a logged end the duration is a bound. Nothing then says what the sweep asked for, or when. So the log must show each fault parameter at its assigned switch-on value (same parameter, value and sign; the longitude part of a GPS glitch is computed with `SIM_OPOS_LAT` of the log), switched on inside the flight window from the takeoff to the end of the flight. Otherwise the duration is never measured or whole: it is a bound when the logged change overlaps the flight window, and unknown when it does not, the injection counts as confirmed only with the assigned values, and `summary.md` prints one line with the reason ("Vehicle log alone in RUN"). When the run folder holds a log with another SHA-256 than the record names, the duration in the record is not shown: the run gets the bound that its request times prove, or unknown, and `summary.md` prints one line for it ("SHA-256 mismatch in RUN") with both hashes. When no log is there: a measured duration, a duration to the end of the flight or `complete` needs the vehicle log as its basis, the hash of that log in the record, and numbers that agree: `on_s` and `off_s` (or `on_s` and the end of the flight) must be there, in order, and their difference must be the saved seconds. Otherwise the plotter shows the bound that the request times prove, or unknown, and lists the run under "The fault duration of N records was refused". A measured duration in a timeline with a takeoff and no touchdown, no disarm and no end of the observation is shown as a bound: nothing places it in the flight.

**Format 2 folders.** The plotter trusts neither the `lua` label nor the `complete` flag of a format 2 record. For each run it reads `sitl/logs/*.BIN` in the run folder, read-only, and applies the format 3 rules with the times in the record. A run without a readable log is never a Lua run: it is unattributed when its record said `lua`, and its fault duration is a bound. The outcome class of a format 2 record is not decided again. When the vehicle log gives a run to a script, but its record classed it as a failsafe under the baseline rule (the mode left AUTO), `summary.md` lists that run to be checked by hand.

Definitions: **CEP50** and **CEP95** are the estimated 50th and 95th percentile of the radial touchdown error around the pad centre. They are plain percentiles with linear interpolation; no distribution is assumed, and with few runs the interpolated radius need not enclose exactly that share of the points. They use the unrounded coordinates of the records. They include every run that touched down, whatever its class, and the table says how many runs did not. The on-pad rate comes with a 95 % Wilson interval. The tables need only Python; the pictures need matplotlib, which is in `requirements-m1.lock`.

Unit tests use synthetic fixture data only. Those records carry `"synthetic": true`, and the plotter then writes "SYNTHETIC FIXTURE DATA" on every output and in every CSV row.

## First baseline sweep (2026-11-29, equipment check)

The first full run of `dev-sweep-v1` flew the baseline on WSL2 with a local SITL build, so it is an equipment check and not evidence (D-046). All 100 seeds ran in 21 minutes.

| Outcome | Runs | Notes |
|---|---|---|
| landed on pad | 86 | 95 % Wilson interval of the rate: 0.78 to 0.91 |
| landed off pad | 7 | 0.26 to 1.9 m from the centre |
| failsafe | 6 | All six had a GPS loss. ArduPilot's EKF failsafe took over and the vehicle came down 8 to 21 m from the pad. |
| timeout | 1 | A GPS glitch run that touched down 2.2 m away and did not disarm inside the limit. |

CEP50 was 0.12 m and CEP95 was 8.2 m: the six failsafe landings set the tail. No run crashed, and none failed for an infrastructure reason. These numbers describe ArduPilot's own LAND under this suite. They are not a result for the owner's controller, and repeats of a seed differ by a few centimetres.

These are format 1 records, so the plotter shows their faults as "assigned", not as confirmed. A separate check of the 67 runs with a fault read each run's dataflash log (`sitl/logs/*.BIN`), where the autopilot itself records every parameter change: all 67 logs hold the switch-on value of every fault parameter at the recorded time. In 63 of them the switch-off follows in flight, and the logged duration is within 0.1 s of the assigned one. In the other 4 (all stale altitude) the vehicle landed while the fault was still on. The 100 logs hold six MODE records with the reason EKF_FAILSAFE, as many as there are failsafe runs. The stricter plotter still reproduces the same counts and CEP values from the saved records, and rejects none of them.

## With your own Lua controller

`python3 -m lab.sweep --lua lua/landing` copies your scripts once into `lua-snapshot/` in the sweep folder, records the SHA-256 of each copy, and loads the copies into every run. An edit to your script during a sweep therefore does not change that sweep, and the simulator has no path back to your files. The sweep refuses an empty folder; it never falls back to the baseline silently.

**A loaded script is not yet a controller result.** A run is recorded as `lua` only when the vehicle's own log shows that your script requested a mode in flight. When a script calls `vehicle:set_mode()`, ArduPilot writes a MODE record with the reason SCRIPTING (32) into its dataflash log. A mode change that a ground station requests has the reason GCS_COMMAND, and a failsafe has its own reason. So the log says who asked, and the sweep reads it after each run. The record must be in force while the vehicle is armed and airborne, that is after the takeoff and before the touchdown: a request after the touchdown or after a disarm does not count, and a mode that your script set before the takeoff counts from the takeoff when it still holds. Any mode counts, not only GUIDED.

GUIDED seen in telemetry is not enough. A run with your scripts in which the mode changed, but where no log record names a script, is `unattributed`: it is kept, listed and counted apart, and it is never a Lua run. A script that only prints, that fails to load (`Lua:` errors are in `controller.lua_errors`) or that stops before it takes over leaves the run a `baseline` run, and every table and plot says so. A script that takes control without any mode request (for example inside a `NAV_SCRIPT_TIME` mission item) gets no credit under this rule; the baseline mission has no such item. The rule is D-052 (proposed: it is your decision). A text message from the script is not used as evidence, because it is the script's own report.

- The mission is the same as the baseline's, including ArduPilot's LAND as its last item. When and how your script takes over is your design.
- `SCR_USER1` and `SCR_USER2` hold the pad centre's distance north and east of home in metres (20 and 10 in this suite).
- Start a text message with `PLL-ABORT` to declare an abort. The run gets the class `abort` unless a crash or a time limit ranks first; `outcome.observed.abort` holds your text in every case.
- In a `lua` run and in an `unattributed` run, a mode change does not count as a failsafe by itself. In a `baseline` run it does.

These conventions are proposals (D-050, D-052). `lua/landing/README.md` and `docs/lua-api-cheatsheet.md` have the rest.

## Limits

- Runs are not bit-exact. Faults are switched over MAVLink, so their timing moves by a few hundredths of a simulated second between repeats of the same seed. The conditions are exact; the trajectory is close.
- The wind model, the sensor faults and the vehicle are ArduPilot's SITL models. Nothing here says how a real aircraft behaves.
- The baseline lands under ArduPilot's own position controller with a noise-free simulated GPS, so its touchdown error is small whenever the GPS works. That is a property of the baseline, not a target the platform sets.
- One simulator at a time for each port, and one sweep at a time for each network. Two sweeps on one computer need two ports and two network namespaces: the simulator's other ports (for example RC input on UDP 5501) belong to the instance number, and every sweep uses instance 0. A second sweep on the same network is refused (see "The port"). The launcher option `--instance N` moves those ports (`docs/sitl-up.md`), but the sweep does not use it yet.
- The copies in `lua-snapshot/` are read-only. To delete an old sweep folder, first run `chmod -R u+w` on it.
- A full sweep keeps about 500 MB of dataflash logs. They are the evidence for the controller attribution and for the fault times, so move an old sweep folder away as a whole, with its logs.
- The record stores the SHA-256 of the vehicle log. Nothing signs the log: the hash shows a later change, it does not prove where the log came from.
- A fault duration is the time with the whole fault on. For the two faults with two parameters it runs from the later switch-on to the earlier switch-off.
- The four blockers of the last Build 2 review (B2, B3, B5 and B6) are fixed, each with a regression test. Codex reviewed the fixes in four rounds, and they were merged in PR #3 (merge commit `1aaad667`). The fix of the last round was not reviewed again.
