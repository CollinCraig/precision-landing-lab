"""Run a seeded, randomized SITL sweep with one command: python3 -m lab.sweep

Each run starts a fresh SITL under the power supervisor (lab.supervise), sets the wind and
the fault that its seed gives, flies, and writes a run directory: the schema-1 files
(manifest.json, result.json, flight.tlog) plus sweep-run.json with the conditions, the
touchdown error and the outcome class. Seeds and ranges come from a suite file that is in
the repository before the sweep runs. See docs/sweep.md.

Without --lua, the vehicle flies the baseline: ArduPilot's own AUTO mission (takeoff, hold,
LAND at the pad). That is not the owner's controller, and every record says so.
With --lua DIR, SITL loads the Lua scripts in DIR (the owner's hand-written controller).
"""
import argparse
import hashlib
import json
import math
import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path

from .link import CODES, EQUIPMENT_HOST, Evidence, RunFailure
from .run import provenance
from . import sweep_flight

REPO = Path(__file__).resolve().parent.parent
DEFAULT_SUITE = REPO / "evals" / "suites" / "dev-sweep-v1.json"
RUN_FORMAT, RUN_FORMAT_VERSION = "pll-sweep-run", 1
SUMMARY_FORMAT = "pll-sweep-summary"
FAULT_KINDS = ("none", "stale_altitude", "gps_glitch", "gps_loss")  # the order is part of the suite contract
# Outcome classes, most specific first. docs/sweep.md explains each one.
CLASSES = ("landed_on_pad", "landed_off_pad", "failsafe", "abort", "crash", "timeout", "not_armed",
           "no_touchdown", "infrastructure")
BASELINE_LABEL = "baseline: ArduPilot AUTO mission (takeoff, hold, LAND at the pad). Not the owner's controller."
BUILTIN_SHA256 = "4caa3e509113eb1622383fa55f11a0078f2526042481095c056a22d04c1b9b95"  # scripts/sitl-up pin


# --- suite and conditions (pure) --------------------------------------------------------------
def load_suite(path):
    """Read and check a suite file. Return (suite, sha256 of the file)."""
    data = Path(path).read_bytes()
    suite = json.loads(data)
    need = {"suite", "version", "purpose", "registered", "ardupilot", "speedup", "limits", "mission",
            "scoring", "wind", "faults", "seeds"}
    if set(suite) != need:
        raise ValueError(f"suite fields must be exactly {sorted(need)}")
    seeds = suite["seeds"]
    if not seeds or len(set(seeds)) != len(seeds) or any(type(s) is not int or not 0 <= s < 2**63 for s in seeds):
        raise ValueError("seeds must be distinct non-negative integers")
    if set(suite["faults"]["weights"]) != set(FAULT_KINDS):
        raise ValueError(f"fault weights must name exactly {FAULT_KINDS}")
    if not math.isclose(sum(suite["faults"]["weights"].values()), 1.0, abs_tol=1e-9):
        raise ValueError("fault weights must add up to 1")
    if type(suite["speedup"]) is not int or not 1 <= suite["speedup"] <= 20:
        raise ValueError("speedup must be a whole number from 1 to 20")
    for key in ("run_wall_s", "start_wall_s", "ready_sim_s", "flight_sim_s"):
        if not 0 < suite["limits"][key] <= 3600:
            raise ValueError(f"limits.{key} must be in (0, 3600]")
    return suite, hashlib.sha256(data).hexdigest()


def conditions(suite, seed):
    """The wind and the fault of one run. The same suite and seed always give the same values.

    Only random.Random(seed).random() is used, in a fixed order, so the draw does not depend
    on the Python version. Every value is drawn for every seed, also when the fault is "none".
    """
    rng = random.Random(seed)

    def draw(bounds, digits):
        low, high = bounds
        return round(low + (high - low) * rng.random(), digits)

    wind, faults = suite["wind"], suite["faults"]
    result = {"wind": {"speed_mps": draw(wind["speed_mps"], 2),
                       "direction_deg": draw(wind["direction_deg"], 1),
                       "turbulence_mps": draw(wind["turbulence_mps"], 2)}}
    pick, total, kind = rng.random(), 0.0, FAULT_KINDS[-1]
    for name in FAULT_KINDS:
        total += faults["weights"][name]
        if pick < total:
            kind = name
            break
    start = draw(faults["start_after_descent_s"], 2)
    duration = draw(faults["duration_s"], 2)
    offset = draw(faults["gps_glitch_m"], 2)
    bearing = draw((0.0, 360.0), 1)
    fault = {"kind": kind}
    if kind != "none":
        fault.update(start_after_descent_s=start, duration_s=duration)
    if kind == "gps_glitch":
        fault.update(offset_m=offset, bearing_deg=bearing)
    result["fault"] = fault
    return result


def boot_params(suite, cond, lua):
    """Parameters that SITL gets at boot for this run, as (name, value) in file order."""
    wind, wind_cfg = cond["wind"], suite["wind"]
    params = [("AUTO_OPTIONS", 3),               # allow arming and takeoff in AUTO without a throttle stick
              ("SIM_WIND_SPD", wind["speed_mps"]),
              ("SIM_WIND_DIR", wind["direction_deg"]),
              ("SIM_WIND_TURB", wind["turbulence_mps"]),
              ("SIM_WIND_T", 0),                 # square-root profile: no wind at the ground,
              ("SIM_WIND_T_ALT", wind_cfg["full_strength_alt_m"])]  # full wind at and above this height
    if lua:
        params += [("SCR_USER1", suite["mission"]["pad_north_m"]), ("SCR_USER2", suite["mission"]["pad_east_m"])]
    return params


def classify(obs, suite, baseline):
    """Give one outcome class and a short detail for an observation from sweep_flight.Flight.run()."""
    scoring = suite["scoring"]
    texts = [text for _, _, text in obs["statustext"]]
    touchdown = obs["touchdown"]
    crash_text = next((t for t in texts if "crash" in t.lower()), None)
    if obs["stop"] in ("connection_failed", "ac_unavailable", "ac_lost", "interrupted", "runner_error"):
        return "infrastructure", f"{obs['stop']}: {obs['stop_detail']}"
    if obs["armed_s"] is None:
        return "not_armed", obs["stop_detail"] or "the vehicle did not arm"
    if crash_text or (touchdown and touchdown["speed_mps"] > scoring["crash_speed_mps"]):
        return "crash", crash_text or f"touchdown at {touchdown['speed_mps']} m/s"
    if obs["stop"] != "complete":
        return "timeout", obs["stop_detail"] or obs["stop"]
    abort = next((t for t in texts if t.startswith(sweep_flight.ABORT_MARK)), None)
    if abort:
        return "abort", abort
    failsafe = next((t for t in texts if "failsafe" in t.lower() or "ekf variance" in t.lower()), None)
    if failsafe is None and baseline and any(mode != sweep_flight.AUTO for t, mode in obs["modes"]
                                              if obs["armed_s"] is not None and t is not None and t > obs["armed_s"]):
        failsafe = "the autopilot left AUTO during the baseline mission"
    if failsafe:
        return "failsafe", failsafe
    if touchdown is None:
        return "no_touchdown", "the vehicle disarmed, but no touchdown was observed"
    if touchdown["radial_err_m"] > scoring["pad_radius_m"]:
        return "landed_off_pad", f"{touchdown['radial_err_m']} m from the pad centre"
    return "landed_on_pad", f"{touchdown['radial_err_m']} m from the pad centre"


def v1_failure(cls, detail, stop):
    """Map an outcome class to a schema-1 failure (None for landed_on_pad). Schema 1 has no code
    for a flight outcome, so those use mission_exception and name the class in the detail."""
    if cls == "landed_on_pad":
        return None
    if cls == "infrastructure" and stop in CODES:
        return RunFailure(stop, detail)
    code = {"timeout": "timeout", "not_armed": "readiness_failed"}.get(cls, "mission_exception")
    return RunFailure(code, f"sweep outcome {cls}: {detail}")


def wilson(successes, total, z=1.959964):
    """Wilson score interval (95 % by default) for a rate. Return (low, high), or None for no runs."""
    if total == 0:
        return None
    p = successes / total
    centre = p + z * z / (2 * total)
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return (max(0.0, (centre - spread) / (1 + z * z / total)), min(1.0, (centre + spread) / (1 + z * z / total)))


# --- one run ----------------------------------------------------------------------------------
def sitl_identity(suite):
    """The connected build: version name, source commit and binary hash. Never a guess."""
    src = Path(os.environ.get("SITL_SRC_DIR", Path.home() / "src" / "ardupilot"))
    digest = hashlib.sha256((src / "build/sitl/bin/arducopter").read_bytes()).hexdigest()
    commit = subprocess.check_output(["git", "-C", str(src), "rev-parse", "HEAD"], text=True).strip()
    local = "" if digest == BUILTIN_SHA256 else " local-build"
    return f"{suite['ardupilot']} {commit[:7]}{local} sha256:{digest}"


def lua_files(directory):
    files = sorted(Path(directory).glob("*.lua"))
    if not files:
        raise ValueError(f"no .lua file in {directory}. Without a script, run the baseline (no --lua)")
    return [{"name": f.name, "sha256": hashlib.sha256(f.read_bytes()).hexdigest()} for f in files]


def _die_with_parent():
    import ctypes
    ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


def start_sitl(run_path, suite, lua, log, port=14550):
    """Start SITL through the power supervisor. Return the supervisor process (the only PID we own)."""
    command = [sys.executable, "-m", "lab.supervise", "--", str(REPO / "scripts" / "sitl-up"),
               "--workdir", str(run_path / "sitl"), "--speedup", str(suite["speedup"]), "--port", str(port),
               "--param-file", str(run_path / "conditions.parm")]
    if lua:
        command += ["--lua", str(Path(lua).resolve())]
    return subprocess.Popen(command, cwd=REPO, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                            preexec_fn=_die_with_parent)


def stop_sitl(process):
    """Ask the supervisor to stop its SITL group, and wait. Signal only the supervisor that we started."""
    if process.poll() is None:
        process.send_signal(signal.SIGINT)
    for sig in (signal.SIGTERM, None):
        try:
            return process.wait(15)
        except subprocess.TimeoutExpired:
            if sig is None:
                raise RuntimeError(f"the supervisor (PID {process.pid}) did not stop. Check it before another start")
            process.send_signal(sig)


def write_json(path, value):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=1, allow_nan=False) + "\n")
    os.replace(tmp, path)


def quiet_port(mav, seconds=0.5, clock=time.monotonic, sleep=time.sleep):
    """Check that no other vehicle already sends to our UDP port. Raise RunFailure when one does."""
    end = clock() + seconds
    while clock() < end:
        if mav.recv_match(blocking=False) is not None:
            raise RunFailure("connection_failed", "another SITL already sends MAVLink to this UDP port. "
                                                  "Use --port with a free port")
        sleep(0.01)


def run_one(suite, suite_sha, seed, out, *, lua=None, container=None, port=14550,
            stopping=lambda: False, version=None, git=None, start=start_sitl, stop=stop_sitl,
            connect=sweep_flight.open_mav, flight_class=sweep_flight.Flight):
    """Run one seed. Return its sweep-run record (also written to <out>/<run_id>/sweep-run.json)."""
    cond = conditions(suite, seed)
    controller = ({"kind": "lua", "files": lua_files(lua)} if lua
                  else {"kind": "baseline", "label": BASELINE_LABEL})
    run_id = f"{suite['suite']}-v{suite['version']}-{controller['kind']}-s{seed}"
    metadata = dict(run_id=run_id, seed=seed,
                    scenario={"name": f"{suite['suite']}-v{suite['version']}-{controller['kind']}"},
                    mode="truth", input_sources=["runner", "autopilot", "truth"],
                    versions={"ardupilot": version or sitl_identity(suite), "container": container},
                    git=git or provenance(), host=EQUIPMENT_HOST if container is None else os.uname().nodename)
    evidence = Evidence(out, metadata)
    run_path = evidence.path
    params = boot_params(suite, cond, lua)
    (run_path / "conditions.parm").write_text(
        f"# {run_id}: boot parameters of this run (lab.sweep). Do not edit.\n"
        + "".join(f"{name} {value}\n" for name, value in params))
    began = time.monotonic()
    process = mav = None
    obs = None
    cleanup_error = None
    try:
        with (run_path / "sitl.log").open("wb") as log:
            try:
                mav = connect(f"udpin:127.0.0.1:{port}")
                quiet_port(mav)
                process = start(run_path, suite, lua, log, port)
                started = time.monotonic()
                flight = None

                def alive():
                    if stopping():
                        raise RunFailure("interrupted", "the sweep received a stop signal")
                    code = process.poll()
                    if code is not None:
                        reason = {3: "ac_unavailable", 4: "ac_lost"}.get(code, "runner_error")
                        raise RunFailure(reason, f"SITL stopped during the run (supervisor exit status {code}). See sitl.log")
                    if flight.sim_t is None and time.monotonic() - started > suite["limits"]["start_wall_s"]:
                        raise RunFailure("connection_failed",
                                         f"no telemetry within {suite['limits']['start_wall_s']} s of the start. See sitl.log")
                flight = flight_class(mav, evidence, cond, suite, alive=alive)
                obs = flight.run()
            except RunFailure as failure:
                obs = dict(flight_class.empty(), stop=failure.code, stop_detail=failure.detail)
            except Exception as exc:
                obs = dict(flight_class.empty(), stop="runner_error", stop_detail=f"{type(exc).__name__}: {exc}")
            finally:
                if process is not None:
                    try:
                        stop(process)
                    except Exception as exc:
                        cleanup_error = str(exc)
                if mav is not None:
                    mav.close()
        if cleanup_error:
            obs["stop"], obs["stop_detail"] = "runner_error", cleanup_error
        cls, detail = classify(obs, suite, baseline=lua is None)
    finally:
        if obs is None:  # an error before the flight object existed
            cls, detail = "infrastructure", "runner_error: the run did not start"
            obs = dict(flight_class.empty(), stop="runner_error", stop_detail=detail)
        result = evidence.finish(v1_failure(cls, detail, obs["stop"]))
    record = {"format": RUN_FORMAT, "format_version": RUN_FORMAT_VERSION, "run_id": run_id, "seed": seed,
              "suite": {"name": suite["suite"], "version": suite["version"], "sha256": suite_sha},
              "controller": controller, "conditions": cond,
              "boot_params": {name: value for name, value in params},
              "pad": {"north_m": suite["mission"]["pad_north_m"], "east_m": suite["mission"]["pad_east_m"],
                      "radius_m": suite["scoring"]["pad_radius_m"]},
              "outcome": {"class": cls, "detail": detail},
              "touchdown": obs["touchdown"], "final": obs["final"],
              "timeline_sim_s": {key: obs[key] for key in ("armed_s", "airborne_s", "descent_s", "touchdown_s",
                                                           "disarmed_s", "end_s")},
              "max_height_m": round(obs["max_height_m"], 3),
              "fault_actions": obs["fault_actions"], "modes": obs["modes"], "statustext": obs["statustext"],
              "speedup": suite["speedup"], "wall_s": round(time.monotonic() - began, 1),
              "schema1_success": result["success"], "cleanup_error": cleanup_error}
    write_json(run_path / "sweep-run.json", record)
    return record


# --- the sweep --------------------------------------------------------------------------------
def summarize(suite, suite_sha, records, not_run, controller_kind, started_unix, wall_s, git):
    counts = {name: 0 for name in CLASSES}
    for record in records:
        counts[record["outcome"]["class"]] += 1
    flown = len(records) - counts["infrastructure"]
    interval = wilson(counts["landed_on_pad"], flown)
    return {"format": SUMMARY_FORMAT, "format_version": RUN_FORMAT_VERSION,
            "suite": {"name": suite["suite"], "version": suite["version"], "sha256": suite_sha,
                      "seeds_planned": len(records) + len(not_run)},
            "controller": controller_kind,
            "label": BASELINE_LABEL if controller_kind == "baseline" else "Lua scripts loaded with --lua",
            "git": git, "started_unix_s": started_unix, "wall_s": round(wall_s, 1),
            "counts": counts, "runs_flown": flown,
            "on_pad_rate": None if not flown else round(counts["landed_on_pad"] / flown, 4),
            "on_pad_wilson95": None if interval is None else [round(interval[0], 4), round(interval[1], 4)],
            "not_run_seeds": not_run,
            "runs": [{"run_id": r["run_id"], "seed": r["seed"], "class": r["outcome"]["class"],
                      "fault": r["conditions"]["fault"]["kind"],
                      "radial_err_m": None if r["touchdown"] is None else r["touchdown"]["radial_err_m"]}
                     for r in records]}


def sweep(suite, suite_sha, seeds, out, *, max_minutes, lua=None, container=None, port=14550, say=print, run=run_one,
          clock=time.monotonic):
    """Run the seeds in order. Return (summary, exit status)."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)  # never write into an earlier sweep
    stop_flag = []
    previous = {sig: signal.signal(sig, lambda signum, frame: stop_flag.append(signum))
                for sig in (signal.SIGINT, signal.SIGTERM)}
    began, started_unix = clock(), int(time.time())
    git = provenance()
    records, not_run = [], []
    why_stopped = None
    try:
        for index, seed in enumerate(seeds, 1):
            if stop_flag:
                why_stopped = "stop signal"
            elif clock() - began + suite["limits"]["run_wall_s"] > max_minutes * 60:
                why_stopped = f"the sweep wall-time budget ({max_minutes} min) has no room for another run"
            if why_stopped:
                not_run = list(seeds[index - 1:])
                break
            record = run(suite, suite_sha, seed, out, lua=lua, container=container, port=port,
                         stopping=lambda: bool(stop_flag), git=git)
            records.append(record)
            touchdown = record["touchdown"]
            say(f"[{index}/{len(seeds)}] seed {seed}: {record['outcome']['class']}"
                f" (fault {record['conditions']['fault']['kind']}, wind {record['conditions']['wind']['speed_mps']} m/s"
                + ("" if touchdown is None else f", touchdown error {touchdown['radial_err_m']} m")
                + f", {record['wall_s']} s)")
            if record["cleanup_error"]:
                why_stopped = "SITL cleanup could not be confirmed"
                not_run = list(seeds[index:])
                break
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    summary = summarize(suite, suite_sha, records, not_run, "lua" if lua else "baseline", started_unix,
                        clock() - began, git)
    summary["stopped_early"] = why_stopped
    write_json(out / "sweep-summary.json", summary)
    complete = not not_run and not summary["counts"]["infrastructure"]
    return summary, 0 if complete else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--suite", default=str(DEFAULT_SUITE), help="suite file (default: the 100-run development suite)")
    parser.add_argument("--out", help="new folder for this sweep (default: runs/sweeps/<suite>-<UTC time>)")
    parser.add_argument("--limit", type=int, help="run only the first N seeds of the suite")
    parser.add_argument("--seed", type=int, action="append", help="run only this seed of the suite (repeatable)")
    parser.add_argument("--lua", help="folder with the Lua scripts to load (the owner's controller). "
                                      "Without it, the sweep flies the ArduPilot baseline")
    parser.add_argument("--max-minutes", type=float, default=110, help="wall-time budget of the whole sweep (default 110)")
    parser.add_argument("--port", type=int, default=14550,
                        help="UDP port for the SITL link on 127.0.0.1 (default 14550). Use another port when "
                             "a second SITL runs on this computer")
    parser.add_argument("--container", help="image@sha256:<digest> when SITL and the sweep run in the pinned container. "
                                            "Without it, each run is recorded as an equipment check (D-046)")
    args = parser.parse_args(argv)
    try:
        suite, suite_sha = load_suite(args.suite)
        seeds = list(suite["seeds"])
        if args.seed:
            unknown = [s for s in args.seed if s not in seeds]
            if unknown:
                parser.error(f"seeds not in the suite: {unknown}")
            seeds = [s for s in seeds if s in args.seed]
        if args.limit is not None:
            if args.limit < 1:
                parser.error("--limit must be 1 or more")
            seeds = seeds[:args.limit]
        if args.lua:
            lua_files(args.lua)
        if not 1024 <= args.port <= 65535:
            parser.error("--port must be 1024..65535")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    kind = "lua" if args.lua else "baseline"
    out = Path(args.out) if args.out else (
        REPO / "runs" / "sweeps" / f"{suite['suite']}-v{suite['version']}-{kind}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
    print(f"sweep: suite {suite['suite']} v{suite['version']}, {len(seeds)} of {len(suite['seeds'])} seeds, controller: "
          + (BASELINE_LABEL if kind == "baseline" else f"Lua scripts in {args.lua}"), flush=True)
    print(f"sweep: results in {out}", flush=True)
    summary, status = sweep(suite, suite_sha, seeds, out, max_minutes=args.max_minutes, lua=args.lua,
                            container=args.container, port=args.port, say=lambda text: print(text, flush=True))
    counts = ", ".join(f"{name} {count}" for name, count in summary["counts"].items() if count)
    print(f"sweep: {len(summary['runs'])} runs: {counts or 'none'}"
          + (f"; not run: {len(summary['not_run_seeds'])} ({summary['stopped_early']})" if summary["not_run_seeds"] else ""))
    print(f"sweep: plots: python3 -m lab.sweep_plot {out}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
