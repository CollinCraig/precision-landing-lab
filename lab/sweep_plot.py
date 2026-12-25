"""Plot a sweep with one command: python3 -m lab.sweep_plot <sweep folder>

It reads every <run>/sweep-run.json in the folder, checks the set against the sweep's own plan and
summary (a missing, duplicate, extra or mixed record stops it), and writes in <sweep folder>/plots/:
  touchdown-dispersion.png/.svg  touchdown points around the pad, with CEP circles
  failure-taxonomy.png/.svg      run counts for each outcome class, split by fault
  summary.md, runs.csv           the same numbers as a table (every run is listed)
A fault counts as injected only when the evidence proves it, and its duration is called measured only
when the vehicle log holds the switch-on and the switch-off. A run counts for the Lua controller only
when the vehicle log shows that a script requested a mode in flight (MODE reason SCRIPTING). Format 3
records carry that evidence. For format 2 records the plotter reads the vehicle logs in the run
folders (read-only) and applies the same rules; a run without that evidence is never a Lua run.
See docs/sweep.md for the definitions. The statistics need no extra package; the two
pictures need matplotlib (it is in requirements-m1.lock).
"""
import argparse
import csv
import hashlib
import json
import math
import sys
from pathlib import Path

from . import sweep_flight, vehicle_log
from .sweep import (CLASSES, FAULT_KINDS, PLAN_FORMAT, REGISTRY, RUN_FORMAT, SUMMARY_FORMAT, refuse_protected,
                    run_name, valid_attempt, valid_seed, wilson)

FORMATS = (1, 2, 3)
ATTRIBUTIONS = ("lua", "unattributed", "baseline", "unknown")
ATTRIBUTION_LABEL = {"lua": "Lua controller (a script requested the mode: vehicle log)",
                     "unattributed": "unattributed (mode changed, requester not shown)",
                     "baseline": "baseline (no script took control)",
                     "unknown": "unknown (format 1: no takeover evidence)"}

# Colour follows the injected fault, in this fixed order (validated for colour-vision deficiency;
# the marker shape repeats the same information).
FAULT_STYLE = {"none": ("#257de0", "o", "no fault"), "stale_altitude": ("#f47230", "s", "stale altitude"),
               "gps_glitch": ("#00b894", "^", "GPS glitch"), "gps_loss": ("#f2a600", "D", "GPS loss"),
               "unconfirmed": ("#8a8a8a", "X", "assigned, not confirmed injected")}
FAULT_COLUMNS = FAULT_KINDS + ("unconfirmed",)
INK, INK2, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"
OUTPUTS = ("summary.md", "runs.csv", "touchdown-dispersion.png", "touchdown-dispersion.svg",
           "failure-taxonomy.png", "failure-taxonomy.svg")
CLASS_LABEL = {"landed_on_pad": "landed on pad", "landed_off_pad": "landed off pad", "failsafe": "failsafe",
               "abort": "abort", "crash": "crash", "timeout": "timeout", "not_armed": "not armed",
               "no_touchdown": "no touchdown seen", "infrastructure": "infrastructure"}


def _dest(out, name):
    """The path of one output file. An existing output folder can hold a link under that name: refuse
    the file when it resolves into the owner's folder, before it is created or opened."""
    path = Path(out) / name
    refuse_protected(path, "the output file")
    return path


def _same(records, what, key):
    """Raise ValueError unless every record gives the same value for `key`. Return that value."""
    values = {}
    for record in records:
        values.setdefault(json.dumps(key(record), sort_keys=True), record["run_id"])
    if len(values) != 1:
        raise ValueError(f"mixed records: {what} differs between runs "
                         f"(for example {' and '.join(list(values.values())[:2])}). Plot one sweep at a time")
    return key(records[0])


def _read(path, fmt):
    if not path.is_file():
        return None
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or data.get("format") != fmt:
        raise ValueError(f"{path}: not a {fmt} file")
    return data


def _registered_seed_count(suite):
    """How many seeds the registered suite with this name, version and file hash has, or None."""
    for entry in json.loads(REGISTRY.read_text())["suites"]:
        if (entry["suite"], entry["version"], entry["file_sha256"]) == (suite["name"], suite["version"], suite["sha256"]):
            return entry["seeds"]
    return None


def _checked_seeds(values, source):
    # Check before set membership or equality: JSON booleans can alias integer seeds.
    if not isinstance(values, list) or not all(map(valid_seed, values)):
        raise ValueError(f"{source}: invalid seed list, expected non-negative integers below 2**63")
    return values


def load_sweep(folder, allow_partial=False):
    """Return (records, context) for a sweep folder, or raise ValueError when the set cannot be trusted.

    The records must be one sweep: one record format, one suite (name, version, file hash), one pad,
    one controller arm with the same script hashes, unique run IDs and seeds. They are compared with
    the sweep's plan (sweep-plan.json) and summary (sweep-summary.json): every run that the sweep
    reported must have its record, and no record may be outside the plan. The outcome counts are
    counted again from the records, and a summary that disagrees with them (in a count, or in the
    seed, run ID and class of one run) is refused. When the summary holds the SHA-256 of each record
    file, the files must have it (_check_digests). Format 2 and 3 records need the plan and its
    digest: they must have the arm, script hashes and plan digest of sweep-plan.json, and a folder
    without that plan identity is refused (B6). Seeds that the sweep itself listed as not run make
    the output PARTIAL, and the output says so. That list is checked like the records: every seed in
    it must be a planned seed, once. A folder whose sweep died before its summary is refused unless
    `allow_partial` is set, also when every planned run has a record. The context then says
    `incomplete`, and every output says that the sweep did not finish.
    """
    folder = Path(folder)
    records, digests = [], {}
    for path in sorted(folder.glob("*/sweep-run.json")):
        data = path.read_bytes()  # the digest and the record come from the same bytes
        record = json.loads(data)
        if not isinstance(record, dict) or record.get("format") != RUN_FORMAT or record.get("format_version") not in FORMATS:
            raise ValueError(f"{path}: not a {RUN_FORMAT} version 1, 2 or 3 record")
        if record["outcome"]["class"] not in CLASSES or record["conditions"]["fault"]["kind"] not in FAULT_KINDS:
            raise ValueError(f"{path}: unknown outcome class or fault kind")
        if record["run_id"] != path.parent.name:
            raise ValueError(f"{path}: the record names run {record['run_id']!r}, not its folder (a copied record?)")
        _check_touchdown(path, record)
        digests[record["run_id"]] = hashlib.sha256(data).hexdigest()
        records.append(record)
    if not records:
        raise ValueError(f"no */sweep-run.json in {folder}")
    seeds = _checked_seeds([r.get("seed") for r in records], "sweep-run.json")
    doubles = sorted({seed for seed in seeds if seeds.count(seed) > 1})
    if doubles:
        raise ValueError(f"duplicate records for seeds {doubles}: one sweep flies each seed once")
    version = _same(records, "the record format version", lambda r: r["format_version"])
    suite = _same(records, "the suite (name, version, file hash)",
                  lambda r: {key: r["suite"][key] for key in ("name", "version", "sha256")})
    _same(records, "the pad", lambda r: r["pad"])
    _same(records, "the synthetic-fixture marker", lambda r: bool(r.get("synthetic")))
    _same(records, "the supplied Lua scripts",
          lambda r: r["controller"].get("files" if version == 1 else "scripts_supplied"))
    if version == 1:
        _same(records, "the controller", lambda r: r["controller"]["kind"])

    plan = _read(folder / "sweep-plan.json", PLAN_FORMAT)
    summary = _read(folder / "sweep-summary.json", SUMMARY_FORMAT)
    if plan is None and summary is None:
        raise ValueError(f"{folder} has no sweep-plan.json and no sweep-summary.json: nothing says which runs "
                         "the sweep planned, so a missing run cannot be seen")
    for name, source in (("sweep-plan.json", plan), ("sweep-summary.json", summary)):
        if source is not None and {key: source["suite"][key] for key in ("name", "version", "sha256")} != suite:
            raise ValueError(f"mixed records: {name} is for another suite than the run records")
    if version >= 2:
        # B6: the plan is written before the first flight and names the seed-to-condition mapping.
        # Without it nothing ties these records to one planned sweep, so the summary alone is not enough.
        if plan is None:
            raise ValueError(f"{folder} has format {version} records but no sweep-plan.json: the records have no "
                             "plan identity to be checked against")
        if not plan["suite"].get("plan_sha256"):
            raise ValueError("sweep-plan.json has no plan digest (suite.plan_sha256): the records have no plan "
                             "identity to be checked against")
    not_run = _checked_seeds(summary["not_run_seeds"], "not_run_seeds") if summary else []
    runs = summary.get("runs") if summary is not None else []
    if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs):
        raise ValueError("sweep-summary.json: runs must be a list of objects")
    reported = _checked_seeds([run.get("seed") for run in runs], "sweep-summary.json")
    if plan is not None:
        planned = _checked_seeds(plan["selection"]["seeds"], "sweep-plan.json")
    else:
        planned = reported + not_run
    repeated = sorted({seed for seed in planned if planned.count(seed) > 1})
    if repeated:
        raise ValueError(f"seeds {repeated} are planned or listed more than once: one sweep flies each seed once")
    # B6: the not-run list gets the same checks as the records: only planned seeds, each one once.
    repeated = sorted({seed for seed in not_run if not_run.count(seed) > 1})
    if repeated:
        raise ValueError(f"seeds {repeated} are listed as not run more than once")
    unplanned = sorted(set(not_run) - set(planned))
    if unplanned:
        raise ValueError(f"seeds {unplanned} are listed as not run, but the plan of this sweep never held them")
    if summary is not None:
        missing = sorted(run["run_id"] for run in summary["runs"] if run["seed"] not in seeds)
        if missing:
            raise ValueError(f"missing records: the sweep reported {len(summary['runs'])} runs, but these have no "
                             f"sweep-run.json: {missing}")
    extra = sorted(set(seeds) - set(planned))
    if extra:
        raise ValueError(f"records for seeds outside the plan of this sweep: {extra}")
    unexplained = [seed for seed in planned if seed not in seeds and seed not in not_run]
    if unexplained and not (summary is None and allow_partial):
        raise ValueError(f"missing records: planned seeds {unexplained} have no record and the sweep did not list "
                         "them as not run" + ("" if summary else ". The sweep has no summary (it did not finish); "
                                              "use --partial to plot what exists, labelled as partial"))
    if summary is None and not allow_partial:
        raise ValueError(f"{folder} has no sweep-summary.json: the sweep did not finish, so its records were never "
                         "checked against a summary. Every planned run has a record; use --partial to plot them, "
                         "labelled as partial")
    if summary is not None:
        _reconcile(records, summary, not_run)
        _check_digests(digests, summary, plan)
    if plan is not None and "attempt" in plan:
        _match_attempt(records, plan)
    if version >= 2:
        _match_plan(records, plan)
    _check_landing_classes(records)
    for record in records:
        _apply_rules(folder, record)
    in_suite = plan["suite"].get("seeds_in_suite") if plan else None
    registered = _registered_seed_count(suite)
    context = {"planned": len(planned), "missing": len(planned) - len(records), "incomplete": summary is None,
               "seeds_in_suite": in_suite or registered,
               "suite_registered": registered is not None,
               "evidence": _evidence(folder, records)}
    return records, context


def _check_touchdown(path, record):
    """Raise ValueError unless the touchdown of one record is absent (null) or a complete, finite
    measurement whose radial error is the distance of its own coordinates, and unless the outcome
    class agrees that there was one. The speed alone may be null: the simulator gave no usable speed for
    that contact. The sweep never scores such a run as a flown result other than a crash."""
    touchdown, cls = record["touchdown"], record["outcome"]["class"]
    if touchdown is None:
        if cls in ("landed_on_pad", "landed_off_pad"):
            raise ValueError(f"{path}: the class is {cls}, but the record has no touchdown")
        return
    if cls in ("no_touchdown", "not_armed"):
        raise ValueError(f"{path}: the class is {cls}, but the record has a touchdown")
    # json.loads accepts NaN, and a list with a NaN has no order: one such value would change the CEP silently.
    need = {"t_sim_s", "east_err_m", "north_err_m", "radial_err_m", "speed_mps"}
    unknown_speed = isinstance(touchdown, dict) and touchdown.get("speed_mps", 0) is None \
        and cls in ("infrastructure", "crash")
    if not isinstance(touchdown, dict) or not need <= set(touchdown) or not all(
            _finite(value) or (unknown_speed and key == "speed_mps") for key, value in touchdown.items()):
        raise ValueError(f"{path}: a touchdown value is missing or not a finite number")
    if (touchdown["speed_mps"] or 0) < 0 or touchdown["radial_err_m"] < 0:
        raise ValueError(f"{path}: the touchdown speed or the radial error is negative")
    # Format 1 rounded each value to a millimetre. Later formats keep the unrounded values.
    distance = math.hypot(touchdown["east_err_m"], touchdown["north_err_m"])
    if abs(distance - touchdown["radial_err_m"]) > (0.002 if record["format_version"] == 1 else 1e-6):
        raise ValueError(f"{path}: the radial error {touchdown['radial_err_m']} m is not the distance of the "
                         f"touchdown coordinates ({distance:.6f} m)")


def _check_landing_classes(records):
    """Raise ValueError unless each landing is on the side of the pad radius that its class says. The
    sweep classified the recorded radial error, so the same value decides here."""
    for record in records:
        radius, cls = record["pad"]["radius_m"], record["outcome"]["class"]
        if not _finite(radius) or radius <= 0:
            raise ValueError(f"record {record['run_id']}: the pad radius is not a finite number above 0")
        if cls in ("landed_on_pad", "landed_off_pad"):
            radial = record["touchdown"]["radial_err_m"]
            if (radial <= radius) != (cls == "landed_on_pad"):
                raise ValueError(f"record {record['run_id']} has the class {cls}, but its touchdown is {radial} m "
                                 f"from the pad centre and the pad radius is {radius} m")


def _reconcile(records, summary, not_run):
    """Raise ValueError unless the records are exactly the runs that the summary reports, with the same
    outcomes. The outcome counts are counted again from the records: the summary is never trusted.

    A seed is either a reported run or a seed that the sweep listed as not run, never both. Each
    reported run must agree with its record in seed, run ID, outcome class and radial touchdown error
    (and in controller and fault where the summary has them). Every format of the summary holds the
    radial error of each run (null without a touchdown), so a summary without it is refused. These checks
    see only those fields: a touchdown that moved to another point at the same radius passes them. Only
    the record digests of newer summaries show that (_check_digests).
    """
    reported = {run["seed"]: run for run in summary["runs"]}
    if len(reported) != len(summary["runs"]):
        raise ValueError("the summary reports a seed more than once")
    both = sorted((set(reported) | {r["seed"] for r in records}) & set(not_run))
    if both:
        raise ValueError(f"seeds {both} are listed as not run, but they have a record or a reported run")
    unreported = sorted(r["run_id"] for r in records if r["seed"] not in reported)
    if unreported:
        raise ValueError(f"records that the summary of the sweep does not report: {unreported}")
    for record in records:
        run = reported[record["seed"]]
        if "radial_err_m" not in run:
            raise ValueError(f"the summary has no radial touchdown error (radial_err_m) for seed {record['seed']}, so "
                             "the touchdown of its record cannot be checked")
        have = {"run_id": record["run_id"], "class": record["outcome"]["class"],
                "controller": record["controller"]["kind"], "fault": record["conditions"]["fault"]["kind"],
                "fault_injected": (record.get("fault_exposure") or {}).get("injected"),
                "radial_err_m": (record["touchdown"] or {}).get("radial_err_m")}
        differ = sorted(key for key in ("run_id", "class", "radial_err_m") if run[key] != have[key]) \
            + sorted(key for key in ("controller", "fault", "fault_injected") if key in run and run[key] != have[key])
        if differ:
            raise ValueError(f"the summary and the record of seed {record['seed']} disagree in {differ}: the summary "
                             f"says {[run[key] for key in differ]}, the record says {[have[key] for key in differ]}")
    counts = {cls: sum(1 for r in records if r["outcome"]["class"] == cls) for cls in CLASSES}
    told = {cls: summary["counts"].get(cls, 0) for cls in CLASSES}
    if told != counts or set(summary["counts"]) - set(CLASSES):
        raise ValueError("the outcome counts of the summary disagree with the run records: the summary says "
                         f"{ {k: v for k, v in summary['counts'].items() if v} }, the records give "
                         f"{ {k: v for k, v in counts.items() if v} }")


def _check_digests(digests, summary, plan):
    """Raise ValueError unless every record file has the SHA-256 that the summary gives for it (`digests`
    holds the SHA-256 of each file as it was read, by run ID).

    This shows any change to a record after the sweep, as long as the summary was not changed too. It is
    a check against mix-ups and accidental edits, not a signature. Sweeps from before the digests have
    none and stay readable. A summary with digests for only some runs is refused, and so is one without
    digests when the plan of the sweep says that it has them (record_digests)."""
    without = sorted(run["run_id"] for run in summary["runs"] if "record_sha256" not in run)
    if len(without) == len(summary["runs"]) and not (plan or {}).get("record_digests"):
        return
    if without:
        raise ValueError(f"the summary has no record digest (record_sha256) for {without}, but "
                         + ("the plan of this sweep says that every run has one" if (plan or {}).get("record_digests")
                            else "it has one for other runs"))
    for run in summary["runs"]:
        if run["record_sha256"] != digests[run["run_id"]]:
            raise ValueError(f"the record of seed {run['seed']} ({run['run_id']}/sweep-run.json) changed after the "
                             f"sweep: its SHA-256 is {digests[run['run_id']]}, the summary says "
                             f"{run['record_sha256']}")


def _match_attempt(records, plan):
    """Raise ValueError unless every record has the run ID that this sweep gave its seed. The attempt token of the
    plan is a part of it, so a record of another sweep of the same suite and seeds is refused, also when the
    summary was changed with it or is absent. Plans from before the token have none and are not checked."""
    attempt = plan["attempt"]
    if not valid_attempt(attempt):
        raise ValueError(f"sweep-plan.json has an attempt token that is not 8 hexadecimal characters: {attempt!r}")
    suite = {"suite": plan["suite"]["name"], "version": plan["suite"]["version"]}
    for record in records:
        want = run_name(suite, plan["arm"], record["seed"], attempt)
        if record["run_id"] != want:
            raise ValueError(f"record {record['run_id']} does not belong to this sweep: its plan gives seed "
                             f"{record['seed']} the run ID {want} (a record of another attempt?)")


def _match_plan(records, plan):
    """Raise ValueError unless every format 2 or 3 record has the arm, the script hashes and the plan
    digest that the plan of the sweep wrote before the first flight. A record without a plan digest
    has no plan identity: two absent digests never count as equal."""
    for record in records:
        have = {"arm": record["arm"], "scripts_supplied": record["controller"]["scripts_supplied"],
                "plan_sha256": record["suite"].get("plan_sha256")}
        if not have["plan_sha256"]:
            raise ValueError(f"record {record['run_id']} has no plan digest (suite.plan_sha256): it cannot be "
                             "matched to the plan of this sweep")
        want = {"arm": plan["arm"], "scripts_supplied": plan["scripts_supplied"],
                "plan_sha256": plan["suite"].get("plan_sha256")}
        differ = sorted(key for key in want if want[key] != have[key])
        if differ:
            raise ValueError(f"record {record['run_id']} does not belong to the plan of this sweep: "
                             f"{differ} differ from sweep-plan.json")


def _apply_rules(folder, record):
    """Add `shown` to one record: who flew it and what its fault evidence proves, under the current
    rules (sweep_flight.attribution and sweep_flight.exposure). Nothing on disk is changed.

    Format 3 records carry both, made from the vehicle log when the run ended. Format 2 records were
    written under the earlier rules (GUIDED seen in telemetry earned Lua credit, and delayed replies
    gave a fault duration). For them the vehicle log in the run folder is read now and the same
    rules are applied. Without a readable log a format 2 run is never a Lua run and its fault duration
    is a bound at most. Format 1 records hold no takeover and no injection evidence at all.
    """
    version, controller = record["format_version"], record["controller"]
    if version == 1:
        record["shown"] = {"kind": "baseline" if controller["kind"] == "baseline" else "unknown", "exposure": None,
                           "source": "format 1 record", "detail": "format 1 records hold no takeover evidence"}
    elif version == 3:
        kind, detail, source = controller["kind"], (controller.get("takeover") or {}).get("detail", ""), "record"
        refused = _lua_label_refused(record) if kind == "lua" else None
        if refused:
            kind, detail, source = "unattributed", f"Lua label of the record refused: {refused}", "record, Lua label refused"
        exposure, weak, digests, log_alone = _fault_claim(folder, record)
        record["shown"] = {"kind": kind, "exposure": exposure, "source": source, "detail": detail,
                           "lua_refused": bool(refused), "duration_refused": weak == "refused",
                           "duration_replaced": weak == "replaced", "log_mismatch": digests, "log_alone": log_alone}
    else:
        scripts, fault = bool(controller["scripts_supplied"]), record["conditions"]["fault"]
        timeline, actions = record.get("timeline_sim_s"), record.get("fault_actions")
        need_log = (scripts or fault["kind"] != "none") and timeline is not None
        log = vehicle_log.evidence(folder / record["run_id"]) if need_log else {"modes": None, "params": None}
        if timeline is None:  # a record without its timeline cannot be checked against a log
            took = {"kind": "unattributed" if controller["kind"] == "lua" else "baseline",
                    "detail": "the record has no timeline, so no vehicle log evidence applies"}
        else:
            guided = (controller.get("takeover") or {}).get("t_sim_s")
            took = sweep_flight.attribution(scripts, timeline, guided, log["modes"])
        if actions is None or timeline is None:
            exposure = dict(record["fault_exposure"], complete=fault["kind"] == "none", evidence="replies",
                            duration={"status": "none" if fault["kind"] == "none" else "unknown", "seconds": None,
                                      "at_least_s": None, "at_most_s": None, "assigned_s": fault.get("duration_s")})
        else:
            exposure = sweep_flight.exposure(fault, actions, sweep_flight.flight_end(timeline), log["params"])
        record["shown"] = {"kind": took["kind"], "exposure": exposure, "detail": took["detail"],
                           "source": "vehicle log read at plot time (format 2 record)" if log["modes"] is not None
                           else "format 2 record, no vehicle log"}
    record["shown"].setdefault("lua_refused", False)
    record["shown"].setdefault("duration_refused", False)
    record["shown"].setdefault("duration_replaced", False)
    record["shown"].setdefault("log_mismatch", None)
    record["shown"].setdefault("log_alone", None)


def _lua_label_refused(record):
    """Why a format 3 record may not carry its Lua label, or None when its own evidence supports it (B5).

    The record must hold the evidence that the label rests on: the takeover evidence with reason
    SCRIPTING, the identity of the vehicle log, the MODE records of that log and the timeline. The
    current rule (sweep_flight.attribution) is applied to those MODE records again, so a request
    after the disarm or after the touchdown supports nothing. The log file itself is not opened."""
    controller, log = record["controller"], record.get("vehicle_log") or {}
    takeover, timeline = controller.get("takeover") or {}, record.get("timeline_sim_s")
    if not controller.get("scripts_supplied"):
        return "the record lists no supplied script"
    if (takeover.get("evidence") or {}).get("reason") != sweep_flight.SCRIPTING:
        return "the record holds no takeover evidence (controller.takeover.evidence with reason SCRIPTING)"
    if not log.get("sha256") or log.get("modes") is None:
        return "the record names no vehicle log with its MODE records (vehicle_log.sha256, vehicle_log.modes)"
    if timeline is None:
        return "the record has no timeline, so its MODE records cannot be placed in the flight"
    try:
        took = sweep_flight.attribution(True, timeline, takeover.get("guided_seen_s"), log["modes"])
    except (KeyError, TypeError, ValueError) as exc:
        return f"the evidence in the record cannot be read ({type(exc).__name__}: {exc})"
    if took["kind"] != "lua":
        return ("the MODE records in the record hold no request with reason SCRIPTING that was in force while "
                "armed and airborne, before the touchdown and the disarm")
    return None


def _finite(value):
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:  # JSON holds whole numbers of any size; this one is too large for a float
        return False


def _without_log(record):
    """The fault exposure that the current rule gives a format 3 record with no vehicle log: a bound from
    its request times, or unknown. Never measured and never complete."""
    exposure, fault = record["fault_exposure"], record["conditions"]["fault"]
    actions, timeline = record.get("fault_actions"), record.get("timeline_sim_s")
    if actions is None or timeline is None:
        return dict(exposure, complete=False, evidence="replies", on_s=None, off_s=None,
                    duration={"status": "unknown", "basis": None, "seconds": None, "at_least_s": None,
                              "at_most_s": None, "assigned_s": fault.get("duration_s")})
    return sweep_flight.exposure(fault, actions, sweep_flight.flight_end(timeline), None)


def _log_alone(record, params):
    """The fault exposure of a format 3 record that lost its action list, from the vehicle log alone, and
    one sentence that says why whenever that exposure is not what the scorer gives from the log.
    (None, sentence) when the log never shows a parameter of the fault away from its switch-off value.

    Without the action list nothing says when the sweep asked for the fault, or for what. So the log
    itself must show the assigned fault, in the flight, before a duration is measured or whole:
      the fault   The switch-on of a parameter is its first PARM record, after its entry in the parameter
                  list at the log start, with the ASSIGNED switch-on value: same parameter, value and sign,
                  within the tolerance of the scorer. Any other value is another fault, for example a GPS
                  glitch in another direction. The longitude part of a GPS glitch depends on the latitude;
                  it is computed with SIM_OPOS_LAT of the log, and cannot be checked without it.
      the flight  The fault must be switched on inside the flight window, which runs from the takeoff to
                  the end of the flight (the end of the observation when no touchdown or disarm was seen).
    With both, the current rule scores the rebuilt requests. No request time is known, so each switch-off
    is given as requested at an unknown time: a duration is measured only when the log holds the end of
    the fault, and is a bound otherwise.

    In every other case nothing is measured and nothing is whole. The duration is a bound (at least 0 s,
    at most the overlap) when the time with a fault parameter away from its switch-off value overlaps
    the flight window, and unknown when it does not. The injection counts as confirmed only when the log
    shows the assigned values."""
    exposure, fault, timeline = record["fault_exposure"], record["conditions"]["fault"], record["timeline_sim_s"]
    latitude = next((value for _, name, value in params if name == "SIM_OPOS_LAT" and _finite(value)), None)
    try:
        ons, offs = sweep_flight.fault_actions(fault, 0.0 if latitude is None else latitude)
        by_latitude = {name for (name, value), (_, other) in zip(ons, sweep_flight.fault_actions(fault, 60.0)[0])
                       if latitude is None and value != other}
    except (KeyError, TypeError, ValueError):
        return None, "the assigned fault of the record cannot be read"
    start, end = timeline.get("airborne_s"), sweep_flight.flight_end(timeline)
    end = end if end is not None else timeline.get("end_s")
    end = end if _finite(end) else math.inf

    def weak(status, at_most, injected, reason):
        bound = status == "bound"
        return dict(exposure, injected=injected, complete=False, evidence="vehicle_log", on_s=None, off_s=None,
                    duration={"status": status, "basis": "vehicle_log_and_requests" if bound else None,
                              "seconds": None, "at_least_s": 0.0 if bound else None,
                              "at_most_s": None if not bound or math.isinf(at_most) else round(at_most, 6),
                              "assigned_s": fault.get("duration_s")}), reason

    def in_flight(low, high):
        return max(0.0, min(high, end) - max(low, start))

    # The time with any parameter of the fault away from its switch-off value, as (from, to) spans.
    off_values, away, since, spans = dict(offs), {}, None, []
    for t, name, value in params:
        if name in off_values:
            away[name] = not sweep_flight._same(value, off_values[name])
            if since is None and any(away.values()):
                since = t
            elif since is not None and not any(away.values()):
                spans.append((since, t))
                since = None
    if since is not None:
        spans.append((since, math.inf))
    if not spans:
        return None, "the vehicle log never shows a parameter of the assigned fault switched on"
    if not _finite(start):
        return weak("unknown", None, "unconfirmed",
                    "the timeline has no takeoff, so nothing places the logged fault in the flight")
    found, missing = [], None
    for name, value in ons:
        own = [(t, logged) for t, logged_name, logged in params if logged_name == name]
        on = None if name in by_latitude else next((t for t, logged in own[1:] if sweep_flight._same(logged, value)), None)
        if on is None and missing is None:
            seen = next((logged for _, logged in own[1:] if not sweep_flight._same(logged, off_values[name])), None)
            missing = (f"the vehicle log holds no SIM_OPOS_LAT, so the assigned value of {name} cannot be checked"
                       if name in by_latitude else
                       f"the vehicle log never shows {name} at its assigned switch-on value {value:.6g}"
                       + ("" if seen is None else f" (it shows {seen:.6g})"))
        found.append((on, name, value))
    if missing:
        overlap = sum(in_flight(low, high) for low, high in spans)
        if overlap > 0:
            return weak("bound", overlap, "unconfirmed", missing + "; a parameter of the fault had another value "
                        "than its switch-off value during the flight")
        return weak("unknown", None, "unconfirmed", missing)
    rebuilt = [{"t_sim_s": on, "param": name, "value": value, "phase": "on", "confirmed": False,
                "confirmed_t_sim_s": None} for on, name, value in found]
    rebuilt += [{"t_sim_s": None, "param": name, "value": value, "phase": "off", "confirmed": False,
                 "confirmed_t_sim_s": None} for name, value in offs]
    again = sweep_flight.exposure(fault, rebuilt, sweep_flight.flight_end(timeline), params)
    again["evidence"] = "vehicle_log"  # the log alone gave this result
    on_s, off_s = again["on_s"], again["off_s"]
    if on_s is None:
        return again, "the vehicle log shows the assigned fault switched on only at or after the end of the flight"
    if on_s >= start:
        return again, None
    if off_s is not None and off_s <= start:
        return weak("unknown", None, "unconfirmed", f"the assigned fault was on from {on_s:.3f} s to {off_s:.3f} s in "
                    f"the vehicle log, before the takeoff at {start:.3f} s, and not in the flight")
    overlap = in_flight(on_s, math.inf if off_s is None else off_s)
    reason = (f"the assigned fault was switched on at {on_s:.3f} s in the vehicle log, before the takeoff at "
              f"{start:.3f} s")
    if overlap > 0:
        return weak("bound", overlap, again["injected"], reason)
    return weak("unknown", None, "unconfirmed", reason)


def _open_window(exposure, timeline):
    """A measured duration becomes a bound when the timeline has a takeoff and no end at all (no touchdown,
    no disarm, no end of the observation): nothing shows how much of the logged fault time was in flight."""
    duration = exposure.get("duration") or {}
    if (not timeline or timeline.get("airborne_s") is None or sweep_flight.credit_end(timeline) is not None
            or duration.get("status") != "measured"):
        return exposure
    return dict(exposure, complete=False,
                duration=dict(duration, status="bound", basis="vehicle_log_and_requests", seconds=None,
                              at_least_s=0.0, at_most_s=duration.get("seconds")))


def _claim_holds(record):
    """Whether the strong fault claim saved in a format 3 record agrees with the record's own numbers.

    A measured duration needs finite `on_s` and `off_s` in order, not after the end of the flight, whose
    difference is the saved seconds at the six decimals of the scorer. A duration to the end of the flight
    needs a finite `on_s` and the end of the flight in the timeline, with the same agreement. `complete`
    must be what the current rule gives: measured, and within the tolerance of the assigned duration."""
    exposure, fault = record["fault_exposure"], record["conditions"]["fault"]
    duration, timeline = exposure.get("duration") or {}, record.get("timeline_sim_s")
    status, seconds, on_s, off_s = duration.get("status"), duration.get("seconds"), exposure.get("on_s"), exposure.get("off_s")
    end = sweep_flight.flight_end(timeline) if isinstance(timeline, dict) else None
    if status == "measured":
        sound = (_finite(on_s) and _finite(off_s) and _finite(seconds) and on_s <= off_s
                 and (end is None or (_finite(end) and off_s <= end)) and round(off_s - on_s, 6) == round(seconds, 6))
    elif status == "until_flight_end":
        sound = (_finite(on_s) and _finite(seconds) and _finite(end) and on_s <= end
                 and round(end - on_s, 6) == round(seconds, 6))
    else:
        sound = True  # only `complete` is claimed, and it needs a measured duration
    assigned = fault.get("duration_s")
    whole = status == "measured" and sound and (
        assigned is None or (_finite(assigned) and abs(seconds - assigned) <= sweep_flight.DURATION_TOLERANCE_S))
    return sound and bool(exposure.get("complete")) == whole


def _fault_claim(folder, record):
    """The fault exposure of a format 3 record that the plotter may show, what became of the claim in the
    record (B3): False (kept), "replaced", "refused" or "mismatch", and for a mismatch the two digests.

    When the vehicle log that the record names is in the run folder (same SHA-256), the current rule is
    applied to the PARM records of that log, and its result is shown, never the duration in the record:
    a record written under an earlier rule can hold a duration that its own log contradicts. "replaced"
    says that the status, the seconds or `complete` of the record differ from the result of the log.
    A record without its action list is scored from the log alone (_log_alone): a measured or whole
    duration then needs the assigned switch-on values in the log, inside the flight window. When the log
    cannot be scored (no timeline, or the log does not show the switch-on), a strong claim of the record
    becomes unknown: that is "refused".

    When the run folder holds a readable log with another SHA-256 than the record names, nothing in the
    folder supports the record: the result of the current rule with no log is shown (a bound from the
    request times, or unknown). That is "mismatch", whatever the record claims.

    Without a log, a measured duration, a duration to the end of the flight and `complete` need the
    vehicle log as their basis in the record, the hash of that log, and numbers that agree with each other
    (_claim_holds). A record that makes such a claim otherwise gets the result of the current rule with no
    log instead. That is "refused".

    In each case a measured duration in a timeline with a takeoff and no end is shown as a bound."""
    exposure, fault = record["fault_exposure"], record["conditions"]["fault"]
    duration = exposure.get("duration") or {}
    if fault["kind"] == "none":
        return exposure, False, None, None
    actions, timeline = record.get("fault_actions"), record.get("timeline_sim_s")
    named = (record.get("vehicle_log") or {}).get("sha256")
    claims = duration.get("status") in ("measured", "until_flight_end") or bool(exposure.get("complete"))
    log = vehicle_log.evidence(folder / record["run_id"]) if named else None
    if log is not None and log["params"] is not None:
        if log["sha256"] != named:
            return _without_log(record), "mismatch", [str(named), log["sha256"]], None
        again = reason = None
        if timeline is not None and actions is not None:
            again = sweep_flight.exposure(fault, actions, sweep_flight.flight_end(timeline), log["params"])
        elif timeline is not None:
            again, reason = _log_alone(record, log["params"])
        if again is not None:
            again = _open_window(again, timeline)
            same = (again["duration"]["status"] == duration.get("status")
                    and again["duration"]["seconds"] == duration.get("seconds")
                    and bool(again["complete"]) == bool(exposure.get("complete")))
            unknown = reason is not None and again["duration"]["status"] == "unknown" and claims
            return again, "refused" if unknown else False if same else "replaced", None, reason
        if claims:  # the log is there and cannot be scored: the saved claim has no check and is not shown
            return dict(_without_log(record), complete=False), "refused", None, reason
        return exposure, False, None, reason
    if not claims:
        return exposure, False, None, None
    by_log = duration["basis"] == "vehicle_log" if "basis" in duration else exposure.get("evidence") == "vehicle_log"
    if by_log and named and _claim_holds(record):
        kept = _open_window(exposure, timeline)
        return kept, False if kept is exposure else "refused", None, None
    return _without_log(record), "refused", None, None


def _evidence(folder, records):
    """The evidence designation of the runs: from the record (format 2) or the schema-1 manifest."""
    found = set()
    for record in records:
        if record.get("synthetic"):
            found.add("synthetic fixture")
        elif "evidence" in record:
            found.add(record["evidence"])
        else:
            manifest = folder / record["run_id"] / "manifest.json"
            found.add(json.loads(manifest.read_text())["host"] if manifest.is_file() else "unknown (no manifest)")
    return "; ".join(sorted(found))


def load_runs(folder, allow_partial=False):
    """The checked sweep-run records of a sweep folder, sorted by run_id (see load_sweep)."""
    return load_sweep(folder, allow_partial)[0]


def fault_shown(record):
    """The fault column of one run. Format 2 and 3: the assigned fault only when the evidence proves
    that it was switched on; otherwise "unconfirmed". Format 1 has no such proof: the assigned fault."""
    kind = record["conditions"]["fault"]["kind"]
    if record["format_version"] == 1 or kind == "none":
        return kind
    return kind if record["shown"]["exposure"]["injected"] == "confirmed" else "unconfirmed"


def percentile(values, q):
    """Percentile with linear interpolation between the sorted values (q from 0 to 100)."""
    ordered = sorted(values)
    if not ordered:
        return None
    position = (len(ordered) - 1) * q / 100.0
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def statistics(records, context=None):
    """Numbers for the table and the plots. CEP50 and CEP95 are the estimated 50th and 95th percentile
    of the radial touchdown error around the pad centre (linear interpolation, no model). They use the
    unrounded touchdown coordinates of the records."""
    context = context or {"planned": len(records), "missing": 0, "seeds_in_suite": None, "suite_registered": False,
                          "evidence": "unknown"}
    points = [(r["touchdown"]["east_err_m"], r["touchdown"]["north_err_m"], r) for r in records if r["touchdown"]]
    radial = [math.hypot(e, n) for e, n, _ in points]
    counts = {cls: {kind: 0 for kind in FAULT_COLUMNS} for cls in CLASSES}
    for r in records:
        counts[r["outcome"]["class"]][fault_shown(r)] += 1
    totals = {cls: sum(by_fault.values()) for cls, by_fault in counts.items()}
    flown = len(records) - totals["infrastructure"]
    interval = wilson(totals["landed_on_pad"], flown)
    version = records[0]["format_version"]
    exposure = {kind: {"assigned": 0, "confirmed": 0, "measured": 0, "until_flight_end": 0, "bound": 0, "complete": 0}
                for kind in FAULT_KINDS if kind != "none"}
    for r in records:
        kind = r["conditions"]["fault"]["kind"]
        if kind != "none":
            exposure[kind]["assigned"] += 1
            if version >= 2:
                shown = r["shown"]["exposure"]
                exposure[kind]["confirmed"] += shown["injected"] == "confirmed"
                exposure[kind]["complete"] += bool(shown["complete"])
                if shown["duration"]["status"] in ("measured", "until_flight_end", "bound"):
                    exposure[kind][shown["duration"]["status"]] += 1
    supplied = records[0]["controller"].get("files" if version == 1 else "scripts_supplied")
    # Who flew (B5): counted under the current rule for every record format, with the outcome of each group.
    attribution = {}
    for name in ATTRIBUTIONS:
        group = [r for r in records if r["shown"]["kind"] == name]
        errors = [math.hypot(r["touchdown"]["east_err_m"], r["touchdown"]["north_err_m"]) for r in group if r["touchdown"]]
        attribution[name] = {"runs": len(group), "touchdowns": len(errors),
                             "classes": {cls: sum(1 for r in group if r["outcome"]["class"] == cls) for cls in CLASSES},
                             "cep50_m": percentile(errors, 50), "cep95_m": percentile(errors, 95)}
    # The class is the first rule that matches, and abort ranks before failsafe. An abort run that also
    # logged a failsafe message is therefore not in the failsafe row: count that overlap on its own.
    aborts = [r for r in records if r["outcome"]["class"] == "abort"]
    texts = [(r["outcome"].get("observed") or {}).get("failsafe") for r in aborts]
    texts = [text for text in texts if text and sweep_flight.text_event(text) == "failsafe"]
    ekf = sum(1 for text in texts if text.lower().startswith("ekf"))
    return {"runs": len(records), "flown": flown, "touchdowns": len(points), "points": points,
            "abort_overlap": {"aborts": len(aborts), "ekf_failsafe": ekf, "other_failsafe": len(texts) - ekf},
            "lua_refused": sorted(r["run_id"] for r in records if r["shown"]["lua_refused"]),
            "duration_refused": sorted(r["run_id"] for r in records if r["shown"]["duration_refused"]),
            "duration_replaced": sorted(r["run_id"] for r in records if r["shown"]["duration_replaced"]),
            "log_mismatch": sorted([r["run_id"]] + r["shown"]["log_mismatch"] for r in records
                                   if r["shown"]["log_mismatch"]),
            "log_alone": sorted([r["run_id"], r["shown"]["log_alone"]] for r in records if r["shown"]["log_alone"]),
            "attribution": attribution,
            "attribution_sources": sorted({r["shown"]["source"] for r in records}),
            # A format 2 class was decided under the earlier rule. A run that the vehicle log now gives to
            # the Lua controller may carry the baseline-only class "left AUTO = failsafe".
            "stale_classes": sorted(r["run_id"] for r in records if version == 2 and r["shown"]["kind"] == "lua"
                                    and r["controller"]["kind"] != "lua" and r["outcome"]["class"] == "failsafe"),
            "counts": counts, "totals": totals,
            "on_pad_rate": None if not flown else totals["landed_on_pad"] / flown,
            "on_pad_wilson95": interval,
            "cep50_m": percentile(radial, 50), "cep95_m": percentile(radial, 95),
            "max_radial_m": max(radial) if radial else None,
            "mean_east_m": sum(e for e, _, _ in points) / len(points) if points else None,
            "mean_north_m": sum(n for _, n, _ in points) / len(points) if points else None,
            "pad_radius_m": records[0]["pad"]["radius_m"],
            "format_version": version, "scripts_supplied": bool(supplied),
            # A format 1 "lua" record says only that scripts were loaded: its takeover is unknown.
            "takeovers": attribution["lua"]["runs"], "unattributed": attribution["unattributed"]["runs"],
            "exposure": exposure,
            "fault_basis": "fault confirmed injected" if version >= 2 else "assigned fault (format 1: not confirmed)",
            "suite": f"{records[0]['suite']['name']} v{records[0]['suite']['version']}",
            "suite_sha256": records[0]["suite"]["sha256"],
            "planned": context["planned"], "missing": context["missing"],
            "incomplete": context.get("incomplete", False),  # the sweep has no summary: it did not finish
            "seeds_in_suite": context["seeds_in_suite"], "suite_registered": context["suite_registered"],
            "evidence": context["evidence"],
            "synthetic": any(r.get("synthetic") for r in records)}


def controller_label(stats):
    """Who flew. "Lua controller" needs the vehicle log evidence in every run; scripts alone, or a mode
    alone, are not a controller."""
    if not stats["scripts_supplied"]:
        return "Baseline: ArduPilot AUTO LAND (not the owner's controller)"
    if stats["format_version"] == 1:
        return ("Lua scripts supplied; takeover unknown (format 1 records hold no takeover evidence; "
                "not a controller result)")
    took, unattributed, runs = stats["takeovers"], stats["unattributed"], stats["runs"]
    if took == 0 and unattributed == 0:
        return ("Baseline: ArduPilot AUTO mission with Lua scripts supplied; no script took control "
                "(not a controller result)")
    if took == runs:
        return ("Lua controller (a supplied script took control in every run: MODE reason SCRIPTING "
                "in the vehicle log)")
    return (f"MIXED: a Lua script took control in {took} of {runs} runs (MODE reason SCRIPTING in the vehicle log); "
            f"{unattributed} unattributed (the mode changed, the requester is not shown); "
            f"{runs - took - unattributed} flew the ArduPilot baseline")


def headline(stats):
    mark = "SYNTHETIC FIXTURE DATA, not a flight result. " if stats["synthetic"] else ""
    if stats["incomplete"]:  # first in the title: a long title can run out of the picture
        mark += "UNFINISHED SWEEP (it has no summary). "
    sub = f"suite {stats['suite']}, {stats['runs']} runs"
    if stats["missing"] or stats["incomplete"]:
        sub = f"PARTIAL: {stats['runs']} of {stats['planned']} planned runs have a record. " + sub
    if stats["seeds_in_suite"] and stats["planned"] < stats["seeds_in_suite"]:
        sub += f" (development subset: {stats['planned']} of the {stats['seeds_in_suite']} seeds of the suite)"
    if not stats["suite_registered"] and not stats["synthetic"]:
        sub += " (suite not registered)"
    return f"{mark}{controller_label(stats)}", sub


def csv_controller(record):
    controller, kind = record["controller"], record["shown"]["kind"]
    if record["format_version"] == 1:
        return "baseline" if controller["kind"] == "baseline" else "lua_scripts_supplied_no_takeover_evidence"
    if kind == "lua":
        return "lua_took_control"
    if kind == "unattributed":
        return "unattributed_mode_change_requester_not_shown"
    return "baseline_lua_scripts_supplied" if controller["scripts_supplied"] else "baseline"


def fmt(value, digits=3):
    return "n/a" if value is None else f"{value:.{digits}f}"


def write_tables(records, stats, out):
    title, sub = headline(stats)
    lines = [f"# Sweep summary", "", f"{title}. {sub[0].upper() + sub[1:]}.", ""]
    if stats["synthetic"]:
        lines += ["**These numbers come from synthetic fixture data. They say nothing about a flight.**", ""]
    interval = stats["on_pad_wilson95"]
    lines += [f"Evidence: {stats['evidence']}. Fault columns: {stats['fault_basis']}.", "",
              "| Measure | Value |", "|---|---|",
              f"| Runs planned by the sweep | {stats['planned']} |",
              f"| Runs in the folder | {stats['runs']} |",
              f"| Runs flown (infrastructure failures left out) | {stats['flown']} |",
              f"| Runs with a touchdown | {stats['touchdowns']} |",
              f"| Landed on the pad (within {stats['pad_radius_m']} m) | {stats['totals']['landed_on_pad']} |",
              f"| On-pad rate of the flown runs | {fmt(stats['on_pad_rate'])} |",
              "| 95 % Wilson interval of that rate | "
              + ("n/a" if interval is None else f"{interval[0]:.3f} to {interval[1]:.3f}") + " |",
              f"| CEP50 (m) | {fmt(stats['cep50_m'])} |", f"| CEP95 (m) | {fmt(stats['cep95_m'])} |",
              f"| Largest touchdown error (m) | {fmt(stats['max_radial_m'])} |",
              f"| Mean touchdown point, east / north of the pad centre (m) | {fmt(stats['mean_east_m'])} / {fmt(stats['mean_north_m'])} |",
              "", "## Outcome classes", "",
              "| Class | Runs | " + " | ".join(FAULT_STYLE[k][2] for k in FAULT_COLUMNS) + " |",
              "|---|---|" + "---|" * len(FAULT_COLUMNS)]
    for cls in CLASSES:
        lines.append(f"| {CLASS_LABEL[cls]} | {stats['totals'][cls]} | "
                     + " | ".join(str(stats["counts"][cls][k]) for k in FAULT_COLUMNS) + " |")
    overlap = stats["abort_overlap"]
    also = [f"{overlap[key]} of {overlap['aborts']} aborts also logged {name} failsafe message"
            for key, name in (("ekf_failsafe", "an EKF"), ("other_failsafe", "another")) if overlap[key]]
    if also:
        lines += ["", "; ".join(also) + ". Each run has one class, the first rule that matches, and abort ranks before "
                  "failsafe. So the failsafe row does not count these runs, and it is not the number of runs "
                  "with a failsafe message. `outcome.observed` in each record keeps both observations."]
    if stats["scripts_supplied"]:
        lines += ["", "## Controller attribution", "",
                  "A run is credited to a supplied script only when the vehicle's own log holds a MODE record with reason "
                  "SCRIPTING (32) that was in force while armed and airborne, before the touchdown and the disarm: the "
                  "autopilot itself names the script as the requester. "
                  "A mode seen in telemetry is not enough. Evidence source: " + "; ".join(stats["attribution_sources"]) + ".",
                  "", "| Attribution | Runs | Landed on pad | Landed off pad | Other classes | Touchdowns | CEP50 (m) | CEP95 (m) |",
                  "|---|---|---|---|---|---|---|---|"]
        for name in ATTRIBUTIONS:
            row = stats["attribution"][name]
            if row["runs"]:
                on, off = row["classes"]["landed_on_pad"], row["classes"]["landed_off_pad"]
                lines.append(f"| {ATTRIBUTION_LABEL[name]} | {row['runs']} | {on} | {off} | {row['runs'] - on - off} | "
                             f"{row['touchdowns']} | {fmt(row['cep50_m'])} | {fmt(row['cep95_m'])} |")
        if stats["lua_refused"]:
            lines += ["", f"**The Lua label of {len(stats['lua_refused'])} records was refused.** These records say `lua`, "
                      "but they do not hold the evidence for it (takeover evidence, vehicle log identity, a SCRIPTING "
                      "MODE record in flight). They are counted as unattributed: " + ", ".join(stats["lua_refused"]) + "."]
        if stats["stale_classes"]:
            lines += ["", f"**Check these {len(stats['stale_classes'])} runs by hand.** Their format 2 records class them "
                      "as a failsafe under the baseline rule (the mode left AUTO), but the vehicle log shows that a "
                      "script requested the mode: " + ", ".join(stats["stale_classes"]) + "."]
    if stats["format_version"] >= 2:
        lines += ["", "A run is in a fault column only when the evidence proves that the fault was switched on: every "
                  "switch-on request is in the vehicle log or got its own reply. Other runs with an assigned fault are "
                  "in the last column.",
                  "", "## Fault exposure", "",
                  "| Fault | Runs assigned | Confirmed injected | Duration measured (on and off in the vehicle log) | "
                  "Flight ended during the fault | Duration only bounded | "
                  f"Measured and within {sweep_flight.DURATION_TOLERANCE_S} s of the assigned duration |",
                  "|---|---|---|---|---|---|---|"]
        for kind, row in stats["exposure"].items():
            lines.append(f"| {FAULT_STYLE[kind][2]} | {row['assigned']} | {row['confirmed']} | {row['measured']} | "
                         f"{row['until_flight_end']} | {row['bound']} | {row['complete']} |")
        lines += ["", "Compare faults only over runs with a confirmed injection. A duration is measured only from the "
                  "switch-on and the end of the fault in the vehicle log. A run without a vehicle log, or with a "
                  "switch-on that only a telemetry reply confirms, has a bound (`runs.csv`: at least, at most) or "
                  "is unknown, never a measured or whole duration."]
        if stats["duration_refused"]:
            lines += ["", f"**The fault duration of {len(stats['duration_refused'])} records was refused.** These records "
                      "claim a measured or whole duration without vehicle log evidence. They are shown with a bound "
                      "from their request times: " + ", ".join(stats["duration_refused"]) + "."]
        if stats["duration_replaced"]:
            lines += ["", f"**The fault duration of {len(stats['duration_replaced'])} records was replaced.** The vehicle "
                      "log in the run folder gives another duration than these records hold. The duration from the log "
                      "is shown: " + ", ".join(stats["duration_replaced"]) + "."]
        if stats["log_mismatch"]:
            lines += ["", f"**The vehicle log of {len(stats['log_mismatch'])} records is not the log that the record "
                      "names.** The log in the run folder has another SHA-256, so it proves nothing about the record, "
                      "and the fault duration in the record is not shown. These runs have a bound from their request "
                      "times, or unknown, and no whole duration:"]
            lines += [f"- SHA-256 mismatch in {run_id}: the record names `{named}`, the log in the run folder has "
                      f"`{found}`." for run_id, named, found in stats["log_mismatch"]]
        if stats["log_alone"]:
            lines += ["", f"**The fault duration of {len(stats['log_alone'])} records without an action list is not "
                      "measured from the vehicle log.** Such a record gets a measured or whole duration only when its "
                      "log shows the assigned switch-on values inside the flight window (takeoff to the end of the "
                      "flight). These runs have a bound when the logged change overlaps that window, or unknown:"]
            lines += [f"- Vehicle log alone in {run_id}: {reason}." for run_id, reason in stats["log_alone"]]
    else:
        lines += ["", "These are format 1 records. The columns show the fault that each seed assigned. Format 1 cannot "
                  "prove that each switch-on request got its own reply, so the columns do not claim an injection."]
    lines += ["", "Every run is in `runs.csv`. Definitions: `docs/sweep.md`.", ""]
    _dest(out, "summary.md").write_text("\n".join(lines))
    with _dest(out, "runs.csv").open("w", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["run_id", "seed", "class", "fault_assigned", "fault_injected", "fault_whole_duration",
                         "wind_speed_mps", "wind_direction_deg",
                         "wind_turbulence_mps", "east_err_m", "north_err_m", "radial_err_m",
                         "touchdown_speed_mps", "detail", "controller", "suite", "suite_sha256", "evidence",
                         "synthetic", "fault_duration_status", "fault_duration_s", "fault_duration_at_least_s",
                         "fault_duration_at_most_s", "fault_duration_assigned_s", "fault_evidence",
                         "controller_evidence", "sweep_complete"])
        old = "not_recorded_format_1"
        whole = "no" if stats["incomplete"] or stats["missing"] else "yes"
        for r in records:
            t, wind = r["touchdown"] or {}, r["conditions"]["wind"]
            exposure = r["shown"]["exposure"] or {"injected": old, "complete": old, "evidence": old, "duration": {
                "status": old, "seconds": None, "at_least_s": None, "at_most_s": None, "assigned_s": None}}
            duration = exposure["duration"]
            writer.writerow([r["run_id"], r["seed"], r["outcome"]["class"], r["conditions"]["fault"]["kind"],
                             exposure["injected"], exposure["complete"],
                             wind["speed_mps"], wind["direction_deg"], wind["turbulence_mps"],
                             t.get("east_err_m", ""), t.get("north_err_m", ""), t.get("radial_err_m", ""),
                             t.get("speed_mps", ""), r["outcome"]["detail"], csv_controller(r), stats["suite"],
                             stats["suite_sha256"], stats["evidence"], "yes" if r.get("synthetic") else "no",
                             duration["status"]]
                            + ["" if duration[key] is None else duration[key]
                               for key in ("seconds", "at_least_s", "at_most_s", "assigned_s")]
                            + [exposure["evidence"], f"{r['shown']['source']}: {r['shown']['detail']}", whole])


def _style(ax):
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(AXIS)
    ax.tick_params(colors=INK2, labelsize=9, length=0)
    ax.set_axisbelow(True)


def _titles(fig, stats, what):
    title, sub = headline(stats)
    fig.text(0.02, 0.965, what, fontsize=13, fontweight="bold", color=INK, va="top")
    fig.text(0.02, 0.915, f"{title}. {sub}.", fontsize=9, color="#b3261e" if stats["synthetic"] else INK2, va="top")


def _draw_dispersion(ax, stats, reach, title):
    """Draw the pad, the CEP circles and the touchdown points on one axes, out to `reach` metres."""
    from matplotlib.patches import Circle

    _style(ax)
    ax.grid(color=GRID, linewidth=0.8)
    pad = stats["pad_radius_m"]
    ax.add_patch(Circle((0, 0), pad, facecolor="#f3f3f3", edgecolor=AXIS, linewidth=1.2, zorder=1))
    if pad > reach * 0.12:  # label the pad only where the circle is large enough to read
        ax.annotate(f"pad, {pad:g} m", (0, -pad), xytext=(0, -6), textcoords="offset points",
                    ha="center", va="top", fontsize=8, color=INK2)
    ax.plot([0], [0], marker="+", color=INK2, markersize=9, zorder=2)
    for key, style, angle in (("cep50_m", (0, (4, 3)), 45), ("cep95_m", (0, (1, 2)), 135)):
        radius = stats[key]
        if radius and reach * 0.12 < radius < reach * 1.4:
            ax.add_patch(Circle((0, 0), radius, fill=False, edgecolor=INK, linewidth=1.3, linestyle=style, zorder=3))
            x, y = radius * math.cos(math.radians(angle)), radius * math.sin(math.radians(angle))
            if abs(x) < reach and abs(y) < reach:
                ax.annotate(f"{key[:5].upper()} {radius:.2f} m", (x, y), xytext=(4 if x > 0 else -4, 4),
                            textcoords="offset points", ha="left" if x > 0 else "right", fontsize=8.5, color=INK,
                            bbox=dict(facecolor="white", edgecolor="none", pad=1.0, alpha=0.85), zorder=6)
    for kind in FAULT_COLUMNS:
        colour, marker, label = FAULT_STYLE[kind]
        chosen = [(e, n) for e, n, r in stats["points"] if fault_shown(r) == kind]
        if chosen:
            ax.scatter([e for e, _ in chosen], [n for _, n in chosen], s=46, marker=marker, color=colour,
                       edgecolors="white", linewidths=1.0, label=f"{label} ({len(chosen)})", zorder=5,
                       clip_on=True)
    ax.set_xlim(-reach, reach)
    ax.set_ylim(-reach, reach)
    ax.set_aspect("equal")
    ax.set_xlabel("east of the pad centre (m)", color=INK2, fontsize=9)
    ax.set_title(title, fontsize=9.5, color=INK, loc="left", pad=8)


def plot_dispersion(stats, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    pad = stats["pad_radius_m"]
    reach = max([pad * 1.6] + [v * 1.15 for v in (stats["max_radial_m"], stats["cep95_m"]) if v])
    near = pad * 2.4
    inside = sum(1 for e, n, _ in stats["points"] if abs(e) <= near and abs(n) <= near)
    two = reach > near * 1.5  # far touchdowns hide the pad: add a second panel near the pad
    if two:
        fig, (wide, close) = plt.subplots(1, 2, figsize=(12.4, 7.2), dpi=160)
        fig.subplots_adjust(left=0.07, right=0.98, bottom=0.16, top=0.80, wspace=0.16)
        _draw_dispersion(wide, stats, reach, f"All {stats['touchdowns']} touchdowns")
        _draw_dispersion(close, stats, near, f"Near the pad: {inside} of {stats['touchdowns']} touchdowns "
                                             f"({stats['touchdowns'] - inside} are outside this panel)")
        wide.set_ylabel("north of the pad centre (m)", color=INK2, fontsize=9)
        legend_ax, anchor = wide, (1.08, -0.11)
    else:
        fig, wide = plt.subplots(figsize=(7.2, 7.6), dpi=160)
        fig.subplots_adjust(left=0.11, right=0.97, bottom=0.14, top=0.83)
        _draw_dispersion(wide, stats, reach, f"All {stats['touchdowns']} touchdowns")
        wide.set_ylabel("north of the pad centre (m)", color=INK2, fontsize=9)
        legend_ax, anchor = wide, (0.5, -0.09)
    if stats["points"]:
        legend_ax.legend(title=stats["fault_basis"], loc="upper center", bbox_to_anchor=anchor, ncol=4, frameon=False,
                         fontsize=8.5, title_fontsize=8.5, labelcolor=INK2, handletextpad=0.3, columnspacing=1.4)
    else:
        wide.text(0, reach * 0.5, "no touchdown in this sweep", ha="center", color=INK2, fontsize=10)
    _titles(fig, stats, f"Touchdown dispersion: true touchdown point of {stats['touchdowns']} of {stats['runs']} runs")
    for suffix in ("png", "svg"):
        fig.savefig(_dest(out, f"touchdown-dispersion.{suffix}"), facecolor="white")
    plt.close(fig)


def plot_taxonomy(stats, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    classes = [c for c in CLASSES if stats["totals"][c] or c in ("landed_on_pad", "landed_off_pad", "crash", "timeout")]
    fig, ax = plt.subplots(figsize=(7.2, 1.7 + 0.42 * len(classes)), dpi=160)
    top = 1 - 0.75 / fig.get_figheight()
    fig.subplots_adjust(left=0.24, right=0.94, bottom=0.62 / fig.get_figheight() + 0.12, top=top)
    _style(ax)
    ax.spines["bottom"].set_visible(False)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    rows = range(len(classes))
    left = [0] * len(classes)
    for kind in FAULT_COLUMNS:
        colour, _, label = FAULT_STYLE[kind]
        widths = [stats["counts"][c][kind] for c in classes]
        if kind == "unconfirmed" and not any(widths):
            continue
        ax.barh(rows, widths, left=left, height=0.56, color=colour, edgecolor="white", linewidth=1.5, label=label)
        left = [a + b for a, b in zip(left, widths)]
    for row, total in zip(rows, left):
        ax.text(total + max(left + [1]) * 0.015, row, str(total), va="center", fontsize=9, color=INK)
    ax.set_yticks(list(rows))
    ax.set_yticklabels([CLASS_LABEL[c] for c in classes], color=INK, fontsize=9.5)
    ax.invert_yaxis()
    ax.set_xlim(0, max(left + [1]) * 1.1)
    ax.xaxis.get_major_locator().set_params(integer=True)
    ax.set_xlabel("runs", color=INK2, fontsize=9)
    ax.legend(title=stats["fault_basis"], loc="upper center", bbox_to_anchor=(0.4, -0.5 / (0.42 * len(classes))),
              ncol=4, frameon=False, fontsize=8.5, title_fontsize=8.5, labelcolor=INK2, columnspacing=1.4)
    fig.text(0.02, 1 - 0.12 / fig.get_figheight(), f"Outcome of each run, by class ({stats['runs']} runs)",
             fontsize=13, fontweight="bold", color=INK, va="top")
    title, sub = headline(stats)
    fig.text(0.02, 1 - 0.42 / fig.get_figheight(), f"{title}. {sub}.", fontsize=9,
             color="#b3261e" if stats["synthetic"] else INK2, va="top")
    for suffix in ("png", "svg"):
        fig.savefig(_dest(out, f"failure-taxonomy.{suffix}"), facecolor="white")
    plt.close(fig)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", help="the sweep folder (it holds one folder for each run)")
    parser.add_argument("--out", help="output folder (default: <sweep folder>/plots)")
    parser.add_argument("--partial", action="store_true",
                        help="plot a sweep that did not finish (it has no summary). Every output says PARTIAL")
    args = parser.parse_args(argv)
    out = Path(args.out) if args.out else Path(args.folder) / "plots"
    try:
        refuse_protected(out, "the output folder")
        for name in OUTPUTS:  # every file, before the first one is written
            _dest(out, name)
        records, context = load_sweep(args.folder, allow_partial=args.partial)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"sweep_plot: {exc}\n")
    out.mkdir(parents=True, exist_ok=True)
    stats = statistics(records, context)
    write_tables(records, stats, out)
    try:
        plot_dispersion(stats, out)
        plot_taxonomy(stats, out)
    except ImportError as exc:
        print(f"sweep_plot: wrote the tables, but not the pictures: {exc}. Install matplotlib.", file=sys.stderr)
        return 1
    print(f"sweep_plot: {stats['runs']} runs, {stats['touchdowns']} touchdowns, CEP50 {fmt(stats['cep50_m'])} m, "
          f"CEP95 {fmt(stats['cep95_m'])} m")
    print(f"sweep_plot: wrote {out}/touchdown-dispersion.png, failure-taxonomy.png (and .svg), summary.md, runs.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
