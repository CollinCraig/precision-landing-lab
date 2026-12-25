"""Run a seeded, randomized SITL sweep with one command: python3 -m lab.sweep

Each run starts a fresh SITL under the power supervisor (lab.supervise), sets the wind and
the fault that its seed gives, flies, and writes a run directory: the schema-1 files
(manifest.json, result.json, flight.tlog) plus sweep-run.json with the conditions, the
touchdown error and the outcome class. Seeds and ranges come from a registered suite file
(evals/suites/registered.json pins its content). See docs/sweep.md.

Without --lua, the vehicle flies the baseline: ArduPilot's own AUTO mission (takeoff, hold,
LAND at the pad). That is not the owner's controller, and every record says so.
With --lua DIR, the sweep copies the Lua scripts in DIR once and SITL loads the copies. A run
counts as a Lua controller run only when the vehicle's own log shows that a script requested a
mode in flight (sweep_flight.TAKEOVER_RULE). A loaded script that never takes over leaves the run
a baseline run. A run in which the mode changed and nothing shows who asked is "unattributed".
Fault timing also comes from the vehicle's log (sweep_flight.exposure).
"""
import argparse
import hashlib
import json
import math
import os
import random
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from .endpoint import Reservation
from .link import CODES, EQUIPMENT_HOST, Evidence, RunFailure, valid_run_id
from .run import provenance
from .supervise import AC_LOST, CLEANUP_FAILED, REFUSED
from . import sweep_flight, vehicle_log

REPO = Path(__file__).resolve().parent.parent
DEFAULT_SUITE = REPO / "evals" / "suites" / "dev-sweep-v1.json"
REGISTRY = REPO / "evals" / "suites" / "registered.json"
# Format 3: attribution and fault timing come from the vehicle log (controller.takeover.evidence,
# fault_exposure.duration, vehicle_log). Format 2 records are still read by the plotter.
RUN_FORMAT, RUN_FORMAT_VERSION = "pll-sweep-run", 3
SUMMARY_FORMAT, PLAN_FORMAT = "pll-sweep-summary", "pll-sweep-plan"
ATTEMPT_CHARS = 8  # hexadecimal characters of the attempt token that a sweep adds to its run IDs
SNAPSHOT = "lua-snapshot"  # the sweep-owned copy of the Lua inputs, inside the sweep folder
PROTECTED = [REPO / "lua" / "landing"]  # the owner's folder: the platform never writes inside it
FAULT_KINDS = ("none", "stale_altitude", "gps_glitch", "gps_loss")  # the order is part of the suite contract
# Outcome classes, most specific first. docs/sweep.md explains each one.
CLASSES = ("landed_on_pad", "landed_off_pad", "failsafe", "abort", "crash", "timeout", "not_armed",
           "no_touchdown", "infrastructure")
INFRA_STOPS = ("connection_failed", "ac_unavailable", "ac_lost", "interrupted", "runner_error")
BASELINE_LABEL = "baseline: ArduPilot AUTO mission (takeoff, hold, LAND at the pad). Not the owner's controller."
SCRIPTS_LABEL = ("baseline: ArduPilot AUTO mission with Lua scripts supplied. No script took control, "
                 "so this is not a controller result.")
LUA_LABEL = "Lua controller: a supplied script took control (" + sweep_flight.TAKEOVER_RULE + ")."
UNATTRIBUTED_LABEL = ("unattributed: Lua scripts were supplied and the mode changed in flight, but nothing shows that "
                      "a script requested it. Not a controller result and not a clean baseline.")
LABELS = {"lua": LUA_LABEL, "unattributed": UNATTRIBUTED_LABEL, "baseline": SCRIPTS_LABEL}
BUILTIN_SHA256 = "4caa3e509113eb1622383fa55f11a0078f2526042481095c056a22d04c1b9b95"  # scripts/sitl-up pin


# --- suite and conditions (pure) --------------------------------------------------------------
def _number(value, low=0.0):
    """True for a finite number from `low` to 1e6. The largest value keeps every parameter inside the
    single-precision range of MAVLink. json.loads accepts NaN, and a comparison with NaN is false."""
    return type(value) in (int, float) and low <= value <= 1e6


def valid_seed(value):
    return type(value) is int and 0 <= value < 2**63


def run_name(suite, arm, seed, attempt=None):
    """The run ID of one seed. It must pass lab.link.valid_run_id, which load_suite checks. A sweep gives its
    attempt token, so two sweeps of one suite never share a run ID. Without it, the suite, arm and seed decide."""
    return f"{suite['suite']}-v{suite['version']}-{arm}-s{seed}" + ("" if attempt is None else f"-a{attempt}")


def valid_attempt(token):
    """True for an attempt token as a sweep makes it: 8 lower-case hexadecimal characters."""
    return isinstance(token, str) and re.fullmatch(rf"[0-9a-f]{{{ATTEMPT_CHARS}}}", token) is not None


def load_suite(path):
    """Read and check a suite file. Return (suite, sha256 of the file). Raise ValueError when a value
    could not be used: every number that the sweep uses is checked here, before it reserves or starts anything.
    `purpose` and `registered` are notes for people: they must be there, but their content is not checked."""
    data = Path(path).read_bytes()
    suite = json.loads(data)
    need = {"suite", "version", "purpose", "registered", "ardupilot", "speedup", "limits", "mission",
            "scoring", "wind", "faults", "seeds"}
    if not isinstance(suite, dict) or set(suite) != need:
        raise ValueError(f"suite fields must be exactly {sorted(need)}")
    # The name becomes a part of the sweep folder name and of every run ID.
    if not isinstance(suite["suite"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", suite["suite"]):
        raise ValueError("suite must be a name of letters, digits, hyphens and underscores")
    if type(suite["version"]) is not int or suite["version"] < 1:
        raise ValueError("version must be a whole number above 0")
    if not isinstance(suite["ardupilot"], str) or not suite["ardupilot"].strip() or len(suite["ardupilot"]) > 100:
        raise ValueError("ardupilot must name the version, in 100 characters at most")
    for section, keys in (("limits", ("run_wall_s", "start_wall_s", "ready_sim_s", "flight_sim_s")),
                          ("mission", ("takeoff_alt_m", "hold_s", "pad_north_m", "pad_east_m")),
                          ("scoring", ("pad_radius_m", "crash_speed_mps")),
                          ("wind", ("speed_mps", "direction_deg", "turbulence_mps", "full_strength_alt_m")),
                          ("faults", ("weights", "start_after_descent_s", "duration_s", "gps_glitch_m"))):
        if not isinstance(suite[section], dict) or not set(keys) <= set(suite[section]):
            raise ValueError(f"{section} must be an object with {', '.join(keys)}")
    seeds = suite["seeds"]
    if not isinstance(seeds, list) or not seeds or not all(map(valid_seed, seeds)) \
            or len(set(seeds)) != len(seeds):
        raise ValueError("seeds must be distinct non-negative integers")
    # The longer arm name, the seed with the most digits and the attempt token that every sweep adds.
    longest = run_name(suite, "baseline", max(seeds), "0" * ATTEMPT_CHARS)
    if not valid_run_id(longest):
        raise ValueError(f"the suite name and version make a run ID of {len(longest)} characters. The limit is 128")
    weights = suite["faults"]["weights"]
    if not isinstance(weights, dict) or set(weights) != set(FAULT_KINDS):
        raise ValueError(f"fault weights must name exactly {FAULT_KINDS}")
    if not all(_number(w) for w in weights.values()) or not math.isclose(sum(weights.values()), 1.0, abs_tol=1e-9):
        raise ValueError("fault weights must not be negative and must add up to 1")
    if type(suite["speedup"]) is not int or not 1 <= suite["speedup"] <= 20:
        raise ValueError("speedup must be a whole number from 1 to 20")
    for key in ("run_wall_s", "start_wall_s", "ready_sim_s", "flight_sim_s"):
        if not _number(suite["limits"][key]) or not 0 < suite["limits"][key] <= 3600:
            raise ValueError(f"limits.{key} must be in (0, 3600]")
    for section, key in (("scoring", "pad_radius_m"), ("scoring", "crash_speed_mps"), ("mission", "takeoff_alt_m"),
                         ("wind", "full_strength_alt_m")):
        if not _number(suite[section][key]) or suite[section][key] == 0:
            raise ValueError(f"{section}.{key} must be a finite number above 0")
    for key, low in (("hold_s", 0.0), ("pad_north_m", -1e6), ("pad_east_m", -1e6)):
        if not _number(suite["mission"][key], low):
            raise ValueError(f"mission.{key} must be a finite number" + ("" if low else ", 0 or more"))
    for section, key in (("wind", "speed_mps"), ("wind", "direction_deg"), ("wind", "turbulence_mps"),
                         ("faults", "start_after_descent_s"), ("faults", "duration_s"), ("faults", "gps_glitch_m")):
        bounds = suite[section][key]
        if not isinstance(bounds, list) or len(bounds) != 2 or not all(_number(b) for b in bounds) or bounds[0] > bounds[1]:
            raise ValueError(f"{section}.{key} must be [low, high]: two finite numbers, 0 or more, in that order")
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


def plan_digest(suite):
    """SHA-256 of the full ordered mapping from every seed of the suite to its conditions.

    The file hash freezes the suite file. This digest also freezes the draw code above: a change
    to conditions() that gives any seed another wind or fault changes it.
    """
    mapping = [[seed, conditions(suite, seed)] for seed in suite["seeds"]]
    return hashlib.sha256(json.dumps(mapping, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def suite_identity(suite, suite_sha, registry=None):
    """Return the identity that every record stores: name, version, file hash, plan digest and whether
    the suite is registered. Raise ValueError when a registered name and version has other content:
    a published suite never changes, a change needs a new version."""
    plan_sha = plan_digest(suite)
    identity = {"name": suite["suite"], "version": suite["version"], "sha256": suite_sha,
                "plan_sha256": plan_sha, "registered": False, "seeds_in_suite": len(suite["seeds"])}
    for entry in json.loads(Path(registry or REGISTRY).read_text())["suites"]:
        if (entry["suite"], entry["version"]) != (suite["suite"], suite["version"]):
            continue
        name = f"{suite['suite']} v{suite['version']}"
        if entry["file_sha256"] != suite_sha:
            raise ValueError(f"suite {name} differs from its registered file (sha256 {suite_sha[:12]}..., registered "
                             f"{entry['file_sha256'][:12]}...). A registered suite never changes: make a new version")
        if entry["plan_sha256"] != plan_sha or entry["seeds"] != len(suite["seeds"]):
            raise ValueError(f"suite {name} now gives its seeds other conditions than the registered ones "
                             "(the draw code changed). Restore the code, or make a new suite version")
        identity["registered"] = True
    return identity


def refuse_protected(path, what, roots=None):
    """Raise ValueError when `path` resolves inside the owner's folder, also through a link."""
    real = Path(os.path.realpath(path))
    for root in PROTECTED if roots is None else roots:
        root = Path(os.path.realpath(root))
        if real == root or root in real.parents:
            raise ValueError(f"{what} ({path}) resolves inside {root}. That folder is the owner's: "
                             "the platform never writes there")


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
    """Give one outcome class, a short detail and the separate observations for an observation from
    sweep_flight.Flight.run(). The class is the first rule that matches. `observed` keeps what else
    was seen, so a timeout does not hide an abort, a failsafe or where the vehicle came down.

    Comparisons use the unrounded measurements. Only texts that sweep_flight.text_event() names,
    received after the vehicle armed, count as a crash, abort or failsafe report.
    """
    scoring = suite["scoring"]
    touchdown = obs["touchdown"]
    flight = [event for event in obs["events"] if event[2] == "after_arming"]

    def first(kind):
        return next((event[3] for event in flight if event[1] == kind), None)

    crash_text, abort, failsafe = first("crash"), first("abort"), first("failsafe")
    # The hardest contact of the flight, not only the final touchdown: a hard impact stays a crash after a bounce.
    speeds = [obs["max_impact_mps"]] + ([touchdown["speed_mps"]] if touchdown else [])
    measured = [speed for speed in speeds if speed is not None and math.isfinite(speed)]
    impact = max(measured, default=0.0)
    unmeasured = obs["impact_unmeasured"] or len(measured) < len(speeds)
    if failsafe is None and baseline and obs["armed_s"] is not None and any(
            mode != sweep_flight.AUTO for t, mode in obs["modes"] if t is not None and t > obs["armed_s"]):
        failsafe = "the autopilot left AUTO during the baseline mission"
    observed = {"crash_text": crash_text, "abort": abort, "failsafe": failsafe,
                "disarmed": obs["disarmed_s"] is not None,
                "touchdown": None if touchdown is None else
                "on_pad" if touchdown["radial_err_m"] <= scoring["pad_radius_m"] else "off_pad"}

    def decide():
        if obs["stop"] in INFRA_STOPS:
            return "infrastructure", f"{obs['stop']}: {obs['stop_detail']}"
        if obs["armed_s"] is None:
            if obs["stop"] == "command_rejected":  # the mission upload failed: the run was never set up
                return "infrastructure", f"{obs['stop']}: {obs['stop_detail']}"
            return "not_armed", obs["stop_detail"] or "the vehicle did not arm"
        if crash_text or impact > scoring["crash_speed_mps"]:
            return "crash", crash_text or f"ground impact at {impact:.4f} m/s"
        if unmeasured:  # it may have been a crash: neither a landing nor any other flown result
            return "infrastructure", ("the simulator truth was not finite at the takeoff, at a ground contact or at the "
                                      "end of the flight, so no speed is known for the impact")
        if obs["stop"] != "complete":
            return "timeout", obs["stop_detail"] or obs["stop"]
        if abort:
            return "abort", abort
        if failsafe:
            return "failsafe", failsafe
        if touchdown is None:
            return "no_touchdown", "the vehicle disarmed, but no touchdown was observed before the disarm"
        where = f"{touchdown['radial_err_m']:.4f} m from the pad centre"
        return ("landed_off_pad" if observed["touchdown"] == "off_pad" else "landed_on_pad"), where

    cls, detail = decide()
    return cls, detail, observed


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


def lua_names(directory):
    """The .lua files that SITL would load from `directory`. Raise ValueError when there is none."""
    names = sorted(p.name for p in Path(directory).glob("*.lua") if p.is_file())
    if not names:
        raise ValueError(f"no .lua file in {directory}. Without a script, run the baseline (no --lua)")
    return names


def hash_tree(root):
    root = Path(root)
    return [{"name": p.relative_to(root).as_posix(), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
            for p in sorted(root.rglob("*")) if p.is_file()]


def stage_lua(source, dest):
    """Copy the Lua inputs of a sweep into sweep-owned storage, once, and hash the copies.

    Every run of the sweep loads these copies, so one sweep cannot fly different script bytes under
    one label, and SITL gets no path back to the originals. The copies are read-only. Only the
    top-level .lua files and a `modules` folder are copied: that is what ArduPilot loads.
    """
    source, dest = Path(source), Path(dest)
    names = lua_names(source)
    dest.mkdir()
    for name in names:
        shutil.copyfile(source / name, dest / name)
    if (source / "modules").is_dir():
        shutil.copytree(source / "modules", dest / "modules")
    files = hash_tree(dest)
    for path in dest.rglob("*"):
        path.chmod(0o555 if path.is_dir() else 0o444)
    dest.chmod(0o555)
    return {"path": str(dest), "source": str(source), "files": files}


def _die_with_parent():
    import ctypes
    ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


def start_sitl(run_path, suite, scripts, log, port, env):
    """Start SITL through the power supervisor. Return the supervisor process (the only PID we own).
    `env` comes from the port reservation: it tells the launcher that its caller holds the port."""
    command = [sys.executable, "-m", "lab.supervise", "--", str(REPO / "scripts" / "sitl-up"),
               "--workdir", str(run_path / "sitl"), "--speedup", str(suite["speedup"]), "--port", str(port),
               "--param-file", str(run_path / "conditions.parm")]
    if scripts:
        command += ["--lua", scripts["path"]]
    return subprocess.Popen(command, cwd=REPO, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                            env=env, preexec_fn=_die_with_parent)


def stop_sitl(process):
    """Ask the supervisor to stop its SITL group, and wait. Signal only the supervisor that we started.
    Return the supervisor's exit status: the caller must read it (5 means cleanup is not confirmed)."""
    if process.poll() is None:
        process.send_signal(signal.SIGINT)
    for sig in (signal.SIGTERM, None):
        try:
            return process.wait(15)
        except subprocess.TimeoutExpired:
            if sig is None:
                raise RuntimeError(f"the supervisor (PID {process.pid}) did not stop. Check it before another start")
            process.send_signal(sig)


def json_bytes(value):
    """The exact bytes that write_json puts in a file. The record digests of the summary use them too."""
    return (json.dumps(value, indent=1, allow_nan=False) + "\n").encode()


def write_json(path, value):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(json_bytes(value))
    os.replace(tmp, path)


def quiet_port(mav, seconds=0.5, clock=time.monotonic, sleep=time.sleep):
    """A last check after the reservation and the exclusive bind: nothing may already send MAVLink to
    our port (a simulator outside the lock protocol). Raise RunFailure when something does."""
    end = clock() + seconds
    while clock() < end:
        if mav.recv_match(blocking=False) is not None:
            raise RunFailure("connection_failed", "another SITL already sends MAVLink to this UDP port. "
                                                  "Use --port with a free port")
        sleep(0.01)


def run_one(suite, suite_id, seed, out, *, reservation, scripts=None, container=None, port=14550,
            stopping=lambda: False, version=None, git=None, start=start_sitl, stop=stop_sitl,
            connect=sweep_flight.open_mav, flight_class=sweep_flight.Flight, attempt=None):
    """Run one seed. Return its sweep-run record (also written to <out>/<run_id>/sweep-run.json).

    `reservation` is the held port reservation of the sweep (lab.endpoint.Reservation): no socket is
    opened without it. `scripts` is the staged Lua snapshot of the sweep (stage_lua), or None.
    `attempt` is the token of the sweep, a part of the run ID (run_name).
    """
    if reservation is None:
        raise ValueError("run_one needs the held port reservation of the sweep")
    cond = conditions(suite, seed)
    arm = "scripts" if scripts else "baseline"
    run_id = run_name(suite, arm, seed, attempt)
    metadata = dict(run_id=run_id, seed=seed,
                    scenario={"name": f"{suite['suite']}-v{suite['version']}-{arm}"},
                    mode="truth", input_sources=["runner", "autopilot", "truth"],
                    versions={"ardupilot": version or sitl_identity(suite), "container": container},
                    git=git or provenance(), host=EQUIPMENT_HOST if container is None else os.uname().nodename)
    evidence = Evidence(out, metadata)
    run_path = evidence.path
    params = boot_params(suite, cond, scripts)
    (run_path / "conditions.parm").write_text(
        f"# {run_id}: boot parameters of this run (lab.sweep). Do not edit.\n"
        + "".join(f"{name} {value}\n" for name, value in params))
    began = time.monotonic()
    process = mav = None
    obs = None
    cleanup_error = exit_code = None
    port_busy = False
    try:
        with (run_path / "sitl.log").open("wb") as log:
            try:
                try:
                    mav = connect(port)
                    quiet_port(mav)
                except RunFailure:
                    port_busy = True
                    raise
                process = start(run_path, suite, scripts, log, port, reservation.child_env())
                started = time.monotonic()
                flight = None

                def alive():
                    if stopping():
                        raise RunFailure("interrupted", "the sweep received a stop signal")
                    code = process.poll()
                    if code is not None:
                        reason = {REFUSED: "ac_unavailable", AC_LOST: "ac_lost"}.get(code, "runner_error")
                        raise RunFailure(reason, f"SITL stopped during the run (supervisor exit status {code}). See sitl.log")
                    # The start limit stays active until truth, estimate and heartbeat have all arrived.
                    if not flight.telemetry_ready and time.monotonic() - started > suite["limits"]["start_wall_s"]:
                        raise RunFailure("connection_failed", "the required telemetry (truth, estimate, heartbeat) did not "
                                         f"all arrive within {suite['limits']['start_wall_s']} s of the start. See sitl.log")
                flight = flight_class(mav, evidence, cond, suite, alive=alive)
                obs = flight.run()
            except RunFailure as failure:
                obs = dict(flight_class.empty(), stop=failure.code, stop_detail=failure.detail)
            except Exception as exc:
                obs = dict(flight_class.empty(), stop="runner_error", stop_detail=f"{type(exc).__name__}: {exc}")
            finally:
                if process is not None:
                    try:
                        exit_code = stop(process)
                    except Exception as exc:
                        cleanup_error = str(exc)
                if mav is not None:
                    mav.close()
        if exit_code == CLEANUP_FAILED:
            cleanup_error = ("the supervisor could not confirm that its SITL process group stopped "
                             f"(exit status {CLEANUP_FAILED}). Check for a leftover arducopter before another start")
        elif exit_code is not None and exit_code < 0:  # killed by a signal, during the run or at teardown
            cleanup_error = (f"the supervisor was killed by signal {-exit_code} (exit status {exit_code}), so nothing "
                             "confirms that its SITL stopped. Check for a leftover arducopter before another start")
        if scripts and hash_tree(scripts["path"]) != scripts["files"]:
            cleanup_error = (cleanup_error or "") + " The staged Lua scripts changed during the run."
        if cleanup_error:
            cleanup_error = cleanup_error.strip()
            obs["stop"], obs["stop_detail"] = "runner_error", cleanup_error
        elif exit_code in (REFUSED, AC_LOST) and obs["stop"] not in INFRA_STOPS:
            obs["stop"] = "ac_unavailable" if exit_code == REFUSED else "ac_lost"
            obs["stop_detail"] = f"wall power was refused or lost (supervisor exit status {exit_code} at teardown)"
        # SITL has stopped, so its log is complete. The vehicle log is the evidence for who requested
        # a mode (B5) and for when a fault parameter changed (B3). Without a log, neither is claimed.
        log = vehicle_log.evidence(run_path)
        took = sweep_flight.attribution(scripts is not None, obs, (obs["takeover"] or {}).get("t_sim_s"), log["modes"])
        controller = {"kind": took["kind"], "label": LABELS[took["kind"]] if scripts else BASELINE_LABEL,
                      "scripts_supplied": scripts["files"] if scripts else None}
        if scripts:
            controller["takeover"] = {key: took[key] for key in took if key != "kind"}
            controller["lua_errors"] = [event[3] for event in obs["events"] if event[1] == "lua_error"]
        # The rule "leaving AUTO is a failsafe" holds only for a baseline run.
        cls, detail, observed = classify(obs, suite, baseline=took["kind"] == "baseline")
    finally:
        if obs is None:  # an error before the flight object existed
            cls, detail, observed = "infrastructure", "runner_error: the run did not start", None
            obs = dict(flight_class.empty(), stop="runner_error", stop_detail=detail)
            controller = {"kind": "baseline", "label": SCRIPTS_LABEL if scripts else BASELINE_LABEL,
                          "scripts_supplied": scripts["files"] if scripts else None}
            log = vehicle_log.evidence(run_path)
        result = evidence.finish(v1_failure(cls, detail, obs["stop"]))
    record = {"format": RUN_FORMAT, "format_version": RUN_FORMAT_VERSION, "run_id": run_id, "seed": seed,
              "suite": {key: suite_id[key] for key in ("name", "version", "sha256", "plan_sha256", "registered")},
              "arm": arm, "controller": controller,
              "evidence": EQUIPMENT_HOST if container is None
              else f"container image named by the caller, not verified: {container}",
              "conditions": cond,
              "boot_params": {name: value for name, value in params},
              "pad": {"north_m": suite["mission"]["pad_north_m"], "east_m": suite["mission"]["pad_east_m"],
                      "radius_m": suite["scoring"]["pad_radius_m"]},
              "outcome": {"class": cls, "detail": detail, "observed": observed},
              "fault_exposure": sweep_flight.exposure(cond["fault"], obs["fault_actions"], sweep_flight.flight_end(obs),
                                                      log["params"]),
              "vehicle_log": {key: log[key] for key in ("file", "sha256", "bytes", "skipped_bytes", "modes", "error")},
              "touchdown": obs["touchdown"], "final": obs["final"],
              "timeline_sim_s": {key: obs[key] for key in ("armed_s", "airborne_s", "descent_s", "touchdown_s",
                                                           "disarmed_s", "end_s")},
              "max_height_m": obs["max_height_m"], "max_impact_mps": obs["max_impact_mps"],
              "fault_actions": obs["fault_actions"], "events": obs["events"], "modes": obs["modes"],
              "statustext": obs["statustext"],
              "speedup": suite["speedup"], "wall_s": round(time.monotonic() - began, 1),
              "schema1_success": result["success"], "cleanup_error": cleanup_error, "port_busy": port_busy,
              "teardown": {"supervisor_exit": exit_code}}
    write_json(run_path / "sweep-run.json", record)
    return record


# --- the sweep --------------------------------------------------------------------------------
def summarize(suite_id, plan, records, not_run, started_unix, wall_s, git):
    counts = {name: 0 for name in CLASSES}
    for record in records:
        counts[record["outcome"]["class"]] += 1
    flown = len(records) - counts["infrastructure"]
    interval = wilson(counts["landed_on_pad"], flown)
    took = sum(1 for r in records if r["controller"]["kind"] == "lua")
    unattributed = sum(1 for r in records if r["controller"]["kind"] == "unattributed")
    return {"format": SUMMARY_FORMAT, "format_version": RUN_FORMAT_VERSION,
            "suite": dict(suite_id, seeds_planned=len(plan["selection"]["seeds"])),
            "selection": {"kind": plan["selection"]["kind"], "how": plan["selection"]["how"],
                          "excluded_seeds": len(plan["selection"]["excluded_seeds"])},
            "arm": plan["arm"], "runs_with_lua_takeover": took, "runs_unattributed": unattributed,
            "label": BASELINE_LABEL if plan["arm"] == "baseline" else
            f"Lua scripts supplied. The vehicle log shows that a script took control in {took} of {len(records)} runs; "
            f"{unattributed} are unattributed; the other runs are baseline runs.",
            "git": git, "started_unix_s": started_unix, "wall_s": round(wall_s, 1),
            "counts": counts, "runs_flown": flown,
            "on_pad_rate": None if not flown else round(counts["landed_on_pad"] / flown, 4),
            "on_pad_wilson95": None if interval is None else [round(interval[0], 4), round(interval[1], 4)],
            "not_run_seeds": not_run,
            # record_sha256: the digest of the exact bytes of <run_id>/sweep-run.json. The plotter compares it.
            "runs": [{"run_id": r["run_id"], "seed": r["seed"], "class": r["outcome"]["class"],
                      "controller": r["controller"]["kind"],
                      "fault": r["conditions"]["fault"]["kind"], "fault_injected": r["fault_exposure"]["injected"],
                      "radial_err_m": None if r["touchdown"] is None else r["touchdown"]["radial_err_m"],
                      "record_sha256": hashlib.sha256(json_bytes(r)).hexdigest()}
                     for r in records]}


def sweep(suite, suite_id, seeds, out, *, max_minutes, lua=None, container=None, port=14550, say=print, run=run_one,
          clock=time.monotonic, reserve=Reservation, how="all seeds of the suite"):
    """Run the seeds in order. Return (summary, exit status).

    Order: reserve the port (before any socket, folder or SITL), make the sweep folder, copy the Lua
    inputs, write sweep-plan.json, then fly. The plan is on disk before the first flight, so a sweep
    that dies still shows which seeds were planned and which seeds of the suite were left out.
    Each sweep makes one attempt token, writes it in the plan and adds it to every run ID.
    """
    out = Path(out)
    refuse_protected(out, "the sweep folder")
    reservation = reserve(port)
    stop_flag = []
    previous = {sig: signal.signal(sig, lambda signum, frame: stop_flag.append(signum))
                for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        out.mkdir(parents=True, exist_ok=False)  # never write into an earlier sweep
        scripts = stage_lua(lua, out / SNAPSHOT) if lua else None
        began, started_unix = clock(), int(time.time())
        git = provenance()
        seeds = list(seeds)
        attempt = secrets.token_hex(ATTEMPT_CHARS // 2)
        plan = {"format": PLAN_FORMAT, "format_version": 1, "run_format_version": RUN_FORMAT_VERSION,
                "suite": suite_id, "attempt": attempt,
                "record_digests": True,  # the summary of this sweep must hold record_sha256 for every run
                "selection": {"kind": "full" if seeds == list(suite["seeds"]) else "subset", "how": how, "seeds": seeds,
                              "excluded_seeds": [s for s in suite["seeds"] if s not in seeds]},
                "arm": "scripts" if scripts else "baseline",
                "scripts_supplied": scripts["files"] if scripts else None,
                "scripts_source": scripts["source"] if scripts else None,
                "container": container, "port": port, "max_minutes": max_minutes,
                "git": git, "started_unix_s": started_unix}
        write_json(out / "sweep-plan.json", plan)
        records, not_run = [], []
        why_stopped = None
        for index, seed in enumerate(seeds, 1):
            if stop_flag:
                why_stopped = "stop signal"
            elif clock() - began + suite["limits"]["run_wall_s"] > max_minutes * 60:
                why_stopped = f"the sweep wall-time budget ({max_minutes} min) has no room for another run"
            if why_stopped:
                not_run = seeds[index - 1:]
                break
            try:
                record = run(suite, suite_id, seed, out, reservation=reservation, scripts=scripts, container=container,
                             port=port, stopping=lambda: bool(stop_flag), git=git, attempt=attempt)
            except Exception as exc:  # a setup failure (no binary, a full disk): keep the account of the sweep
                why_stopped = f"seed {seed} could not be set up: {type(exc).__name__}: {exc}"
                not_run = seeds[index - 1:]
                say(f"[{index}/{len(seeds)}] seed {seed}: not run ({why_stopped})")
                break
            records.append(record)
            touchdown = record["touchdown"]
            say(f"[{index}/{len(seeds)}] seed {seed}: {record['outcome']['class']}"
                f" (fault {record['conditions']['fault']['kind']}, wind {record['conditions']['wind']['speed_mps']} m/s"
                + ("" if touchdown is None else f", touchdown error {touchdown['radial_err_m']:.3f} m")
                + f", {record['wall_s']} s)")
            # Never start another simulator after a doubtful teardown, a busy port or a power loss.
            # After a doubtful teardown the simulator may still run. Its launcher holds the "live" lock
            # of the SITL instance until that process is gone, so no other sweep can take the instance
            # when this one releases its reservation (B2, lab/endpoint.py).
            if record["cleanup_error"]:
                why_stopped = "SITL cleanup could not be confirmed"
            elif record["port_busy"]:
                why_stopped = f"UDP port {port} is in use by something else"
            elif record["teardown"]["supervisor_exit"] in (REFUSED, AC_LOST):
                why_stopped = "wall power was refused or lost"
            if why_stopped:
                not_run = seeds[index:]
                break
        summary = summarize(suite_id, plan, records, not_run, started_unix, clock() - began, git)
        summary["stopped_early"] = why_stopped
        write_json(out / "sweep-summary.json", summary)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        reservation.release()
    complete = not not_run and not summary["counts"]["infrastructure"]
    return summary, 0 if complete else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--suite", default=str(DEFAULT_SUITE), help="suite file (default: the 100-run development suite)")
    parser.add_argument("--allow-unregistered", action="store_true",
                        help="development only: run a suite that evals/suites/registered.json does not list. "
                             "Every record then says that the suite is not registered")
    parser.add_argument("--out", help="new folder for this sweep (default: runs/sweeps/<suite>-<UTC time>)")
    parser.add_argument("--limit", type=int, help="development subset: run only the first N seeds of the suite")
    parser.add_argument("--seed", type=int, action="append",
                        help="development subset: run only this seed of the suite (repeatable)")
    parser.add_argument("--lua", help="folder with the Lua scripts to load (the owner's controller). The sweep copies "
                                      "them once. Without it, the sweep flies the ArduPilot baseline")
    parser.add_argument("--max-minutes", type=float, default=110, help="wall-time budget of the whole sweep (default 110)")
    parser.add_argument("--port", type=int, default=14550,
                        help="UDP port for the SITL link on 127.0.0.1 (default 14550). The sweep reserves it and "
                             "refuses to start when it is taken. Use another port when a second SITL runs here")
    parser.add_argument("--container", help="image@sha256:<digest> when SITL and the sweep run in the pinned container. "
                                            "Without it, each run is recorded as an equipment check (D-046)")
    args = parser.parse_args(argv)
    try:
        suite, suite_sha = load_suite(args.suite)
        suite_id = suite_identity(suite, suite_sha)
        if not suite_id["registered"] and not args.allow_unregistered:
            parser.error(f"suite {suite['suite']} v{suite['version']} is not in {REGISTRY.name}. Register it, or use "
                         "--allow-unregistered for development")
        seeds, how = list(suite["seeds"]), []
        if args.seed:
            unknown = [s for s in args.seed if s not in seeds]
            if unknown:
                parser.error(f"seeds not in the suite: {unknown}")
            seeds = [s for s in seeds if s in args.seed]
            how.append("--seed " + " ".join(str(s) for s in seeds))
        if args.limit is not None:
            if args.limit < 1:
                parser.error("--limit must be 1 or more")
            seeds = seeds[:args.limit]
            how.append(f"--limit {args.limit}")
        if args.lua:
            lua_names(args.lua)
        if not 1024 <= args.port <= 65535:
            parser.error("--port must be 1024..65535")
        kind = "scripts" if args.lua else "baseline"
        out = Path(args.out) if args.out else (
            REPO / "runs" / "sweeps"
            / f"{suite['suite']}-v{suite['version']}-{kind}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
        refuse_protected(out, "the sweep folder")
        if out.exists():
            parser.error(f"the sweep folder {out} exists. A sweep never writes into an earlier one: name a new folder")
        if not (math.isfinite(args.max_minutes) and args.max_minutes > 0):
            parser.error("--max-minutes must be a finite number above 0")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"sweep: suite {suite['suite']} v{suite['version']}"
          + ("" if suite_id["registered"] else " (NOT REGISTERED)")
          + f", {len(seeds)} of {len(suite['seeds'])} seeds, "
          + ("controller: " + BASELINE_LABEL if kind == "baseline" else
             f"Lua scripts from {args.lua} (a run counts as a controller run only when the vehicle log shows "
             "that a script requested a mode in flight)"),
          flush=True)
    print(f"sweep: results in {out}", flush=True)
    try:
        summary, status = sweep(suite, suite_id, seeds, out, max_minutes=args.max_minutes, lua=args.lua,
                                container=args.container, port=args.port, say=lambda text: print(text, flush=True),
                                how=", ".join(how) or "all seeds of the suite")
    except RunFailure as failure:  # the port reservation: nothing was bound, read or started
        print(f"sweep: not started: {failure.detail}", file=sys.stderr)
        return 2
    counts = ", ".join(f"{name} {count}" for name, count in summary["counts"].items() if count)
    print(f"sweep: {len(summary['runs'])} runs: {counts or 'none'}"
          + (f"; not run: {len(summary['not_run_seeds'])} ({summary['stopped_early']})" if summary["not_run_seeds"] else ""))
    print(f"sweep: plots: python3 -m lab.sweep_plot {out}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
