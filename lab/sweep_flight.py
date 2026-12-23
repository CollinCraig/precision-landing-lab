"""Fly one sweep run on a SITL that already runs, and observe it. See docs/sweep.md.

This module holds no landing logic. The baseline is ArduPilot's own AUTO mission
(NAV_TAKEOFF, NAV_LOITER_TIME, NAV_LAND at the pad): this code only uploads that mission,
arms, sets the seeded fault parameters at their times and records what the vehicle did.
With a Lua script loaded (the owner's controller), the same code runs: the script decides
what the vehicle does, and this module still only observes and scores.

Simulator truth (SIM_STATE) has three uses here, and docs/sweep.md names them: the mission
setup (home and pad coordinates of the uploaded mission items), the fault timing (the descent
start that the fault schedule counts from) and the scoring (touchdown point and speed).
"""
import collections
import math
import time

from .link import RunFailure, diag_id

M_PER_DEG = 111319.49  # metres for one degree of latitude
AUTO, GUIDED, LAND_MODE = 3, 4, 9
PREARM_OK = 0x10000000  # SYS_STATUS health bit MAV_SYS_STATUS_PREARM_CHECK
MSG = {"GLOBAL_POSITION_INT": 33, "SIM_STATE": 108, "EXTENDED_SYS_STATE": 245,
       "MISSION_CURRENT": 42, "SYS_STATUS": 1, "EKF_STATUS_REPORT": 193}
INTERVAL_US = {"GLOBAL_POSITION_INT": 50000, "SIM_STATE": 50000, "EXTENDED_SYS_STATE": 200000,
               "MISSION_CURRENT": 200000, "SYS_STATUS": 500000, "EKF_STATUS_REPORT": 500000}
CMD_SET_MODE, CMD_ARM, CMD_INTERVAL, CMD_MISSION_START = 176, 400, 511, 300
NAV_WAYPOINT, NAV_LOITER_TIME, NAV_LAND, NAV_TAKEOFF = 16, 19, 21, 22
ABORT_MARK = "PLL-ABORT"  # a controller declares an abort with a STATUSTEXT that starts with this
SCRIPTING = 32  # ArduPilot ModeReason::SCRIPTING: a Lua script requested the mode (lab/vehicle_log.py)
# Takeover evidence (B5, D-052): the vehicle's own log names who requested each mode change. A run
# counts for the Lua controller only when that log holds a MODE record with reason SCRIPTING that
# was in force while the vehicle was airborne, before the touchdown. A mode alone (for example
# GUIDED in a heartbeat) shows that something selected it, not who: a ground station can too.
TAKEOVER_RULE = ("a MODE record with reason SCRIPTING (32) in the vehicle log, in force while armed and airborne "
                 "and before the touchdown (the first of touchdown and disarm ends the credit); a mode seen in "
                 "telemetry is not enough")
DURATION_TOLERANCE_S = 0.2  # a measured fault duration this close to the assigned one counts as the whole duration


# How ArduPilot Copter starts its failsafe messages. Free text with the word elsewhere does not count.
FAILSAFE_STARTS = ("ekf failsafe", "ekf variance", "radio failsafe", "gcs failsafe", "battery failsafe",
                   "terrain failsafe", "dead reckoning failsafe", "failsafe")


def text_event(text):
    """Name the event that one STATUSTEXT reports: abort, lua_error, crash, failsafe or None.

    Only ArduPilot's own message shapes count. A pre-arm warning, a recovery notice ("... Cleared")
    or free text that happens to hold the word is not an event.
    """
    low = text.lower()
    if text.startswith(ABORT_MARK):
        return "abort"
    if text.startswith("Lua:"):
        return "lua_error"
    if low.startswith(("prearm:", "arm:")) or "cleared" in low:
        return None
    if low.startswith("crash:"):
        return "crash"
    if low.startswith(FAILSAFE_STARTS):
        return "failsafe"
    return None


def flight_end(obs):
    """The simulation time at which the flight of an observation ended: the touchdown, or the disarm
    when no touchdown was seen. None while the vehicle still flies (or never flew), and for a timeline
    that holds neither key."""
    return obs.get("touchdown_s") if obs.get("touchdown_s") is not None else obs.get("disarmed_s")


def credit_end(timeline):
    """The simulation time at which Lua credit ends (B5): the first known of the touchdown and the
    disarm. A mode request after either earns nothing. With neither, the end of the observation.
    None when the timeline holds none of the three: such a timeline has no end and earns no credit."""
    known = [timeline[key] for key in ("touchdown_s", "disarmed_s") if timeline.get(key) is not None]
    return min(known) if known else timeline.get("end_s")


def _same(value, wanted):
    return math.isclose(value, wanted, rel_tol=1e-5, abs_tol=1e-9)


def _logged(action, log_params):
    """Where the vehicle log shows this parameter request applied: the index of the PARM record, or None.

    It is the first PARM record of the parameter with the requested value at or after the time the
    request was sent. The log start lists every parameter once, before any request, so that list
    never matches a later request."""
    if log_params is None or action["t_sim_s"] is None:
        return None
    for index, (t, name, value) in enumerate(log_params):
        if name == action["param"] and t >= action["t_sim_s"] and _same(value, action["value"]):
            return index
    return None


def _left_on_value(log_params, on_values, after, before=None):
    """The time of the first PARM record after index `after` (and before index `before`) that gives a
    fault parameter another value than its switch-on value, or None. This is the vehicle's own record
    of the fault ending, whoever asked for it: the sweep, a script or a ground station."""
    stop = len(log_params) if before is None else before
    for t, name, value in log_params[after + 1:stop]:
        if name in on_values and not _same(value, on_values[name]):
            return t
    return None


def exposure(fault, actions, flight_end_s=None, log_params=None):
    """Say what the evidence proves about the assigned fault of one run.

    `log_params` is the PARM list of the vehicle log (lab.vehicle_log.evidence), or None when the
    run has no readable log. Each parameter request is in one of three states. Logged: the vehicle
    log holds the change, with the autopilot's own time. Replied: only a PARAM_VALUE reply with the
    requested value came. Open: neither, so the change may never have happened.

    `injected` is "confirmed" only when every switch-on request is logged or replied. A reply to
    the switch-off request never counts for it. With `flight_end_s` (see flight_end), a switch-on
    that took effect, or may have taken effect, at or after the end of the flight is "after_flight".

    `duration` is the time in flight with the whole fault switched on (B3). Only the vehicle log
    measures it. The time of a request or of a reply is the time of the latest position sample that
    the sweep had received: a request time is never later than the change, but a reply time can be
    earlier than the change that it reports, and two such times can be equal. So times from
    telemetry never give a measured duration, and never an upper limit of the switch-off.
      measured          every switch-on is in the vehicle log, and the log holds the record that
                        ended the fault (a fault parameter left its switch-on value) before the
                        flight ended. `seconds` is the interval between those log records. The
                        ending record counts whoever requested it.
      until_flight_end  every switch-on is in the vehicle log, the log holds no end of the fault
                        before the flight ended, and no switch-off was requested before that end.
                        `seconds` runs from the logged switch-on to that end.
      bound             anything else with a confirmed injection. `seconds` is None: only `at_least_s`
                        and `at_most_s` are given (`at_most_s` is None when nothing limits it).
                        With replies alone, `at_least_s` is 0 and `at_most_s` runs from the last
                        switch-on request to the end of the flight.
      unknown           the injection is not confirmed.
    `duration.basis` names the evidence: "vehicle_log" (measured, until_flight_end), "vehicle_log_and_requests"
    (a bound from the logged switch-on) or "telemetry" (a bound from request times alone).
    `on_s` and `off_s` are vehicle log times, or None. `complete` is true only for a measured
    duration within DURATION_TOLERANCE_S of the assigned one.
    """
    kind = fault["kind"]
    duration = {"status": "none", "basis": None, "seconds": None, "at_least_s": None, "at_most_s": None,
                "assigned_s": fault.get("duration_s")}
    if kind == "none":
        return {"assigned": "none", "injected": "none", "cleared": "none", "evidence": "none",
                "on_s": None, "off_s": None, "duration": duration, "complete": True}
    expected = dict(zip(("on", "off"), map(len, fault_actions(fault, 0.0))))
    spans = {"on": [], "off": []}  # (applied, earliest time, latest time) of each request, for the states
    marks = {"on": [], "off": []}  # (index of the PARM record or None, time the request was sent)
    logged = []
    for action in actions:
        index = _logged(action, log_params)
        logged.append(index is not None)
        sent = action["t_sim_s"]
        if index is not None:
            span = (True, log_params[index][0], log_params[index][0])
        elif action["confirmed"]:
            reply = action.get("confirmed_t_sim_s")
            span = (True, -math.inf if sent is None else sent, math.inf if reply is None else reply)
        else:
            span = (False, sent, math.inf)
        spans[action["phase"]].append(span)
        marks[action["phase"]].append((index, sent))

    def state(phase):
        chosen = spans[phase]
        if not chosen:
            return "not_sent"
        if phase == "on" and flight_end_s is not None:
            for applied, low, high in chosen:
                last = high if applied else low
                if last is None or last >= flight_end_s:
                    return "after_flight"
        return "confirmed" if len(chosen) == expected[phase] and all(span[0] for span in chosen) else "unconfirmed"

    def limit(seconds):
        return None if seconds is None else round(max(0.0, seconds), 6)

    injected, cleared = state("on"), state("off")
    on_s = off_s = None
    if injected != "confirmed":
        duration["status"] = "unknown"
    elif all(index is not None for index, _ in marks["on"]):
        # Every switch-on is in the vehicle log. The whole fault is on from the last of them.
        ons = [action for action in actions if action["phase"] == "on"]
        on_values = {action["param"]: action["value"] for action in ons}
        indexes = [index for index, _ in marks["on"]]
        start = max(indexes)
        # A part that left its switch-on value again before the last part went on. Each part is checked
        # from its own switch-on: the log repeats the other parts of a vector parameter with their
        # values of that moment, so a part that is not on yet shows its old value there.
        split = any(_left_on_value(log_params, {action["param"]: action["value"]}, index, start) is not None
                    for action, index in zip(ons, indexes))
        on_s = log_params[start][0]
        to_end = None if flight_end_s is None else flight_end_s - on_s
        ended = _left_on_value(log_params, on_values, start)
        # A switch-off whose request time is unknown may have been requested at any time.
        requested = min([-math.inf if sent is None else sent for _, sent in marks["off"]], default=math.inf)
        if split:
            # One part of the fault ended before the last part went on: the whole fault was not on from on_s.
            duration.update(status="bound", basis="vehicle_log_and_requests", at_least_s=0.0, at_most_s=limit(to_end))
        elif ended is not None and (flight_end_s is None or ended <= flight_end_s):
            off_s = ended
            duration.update(status="measured", basis="vehicle_log", seconds=round(ended - on_s, 6))
        elif flight_end_s is not None and (ended is not None or requested >= flight_end_s):
            duration.update(status="until_flight_end", basis="vehicle_log", seconds=round(to_end, 6))
        else:
            # The log holds no end of the fault, but a switch-off was requested in flight (or the flight
            # has no known end). A request time is never later than the change that it asks for.
            sure = min(requested, math.inf if flight_end_s is None else flight_end_s)
            duration.update(status="bound", basis="vehicle_log_and_requests",
                            at_least_s=0.0 if math.isinf(sure) else limit(sure - on_s), at_most_s=limit(to_end))
    else:
        # At least one switch-on is known from a reply alone. A reply time is no limit of the change
        # (see above), so nothing is measured: the fault was on for some time between zero and the
        # time from the last switch-on request (or log record) to the end of the flight.
        earliest = max(log_params[index][0] if index is not None else -math.inf if sent is None else sent
                       for index, sent in marks["on"])
        open_ended = flight_end_s is None or math.isinf(earliest)
        duration.update(status="bound", basis="telemetry", at_least_s=0.0,
                        at_most_s=None if open_ended else limit(flight_end_s - earliest))
    assigned = fault.get("duration_s")
    complete = duration["status"] == "measured" and (
        assigned is None or abs(duration["seconds"] - assigned) <= DURATION_TOLERANCE_S)
    return {"assigned": kind, "injected": injected, "cleared": cleared,
            "evidence": "vehicle_log" if actions and all(logged) else "replies",
            "on_s": on_s, "off_s": off_s, "duration": duration, "complete": complete}


def attribution(scripts, timeline, guided_s, log_modes):
    """Say who flew one run: "baseline", "lua" or "unattributed" (B5, D-052). See TAKEOVER_RULE.

    `scripts` is true when Lua scripts were supplied. `timeline` has airborne_s, touchdown_s,
    disarmed_s and end_s. `guided_s` is the time at which telemetry first showed GUIDED in flight,
    or None. `log_modes` is the MODE list of the vehicle log ([[time s, mode, reason], ...]), or
    None when the run has no readable log.

    "lua" needs the objective evidence: a MODE record with reason SCRIPTING that was in force in
    flight. The flight ends for this purpose at the first known of the touchdown and the disarm
    (credit_end): a request after a disarm earns nothing, also when a touchdown is recorded later.
    Without it, a run with supplied scripts in which something took the mode away from the
    mission (GUIDED seen in telemetry, or a logged mode request by a ground station, RC or companion
    link in flight) is "unattributed": nothing shows that a script asked. Every other run is a
    baseline run. Without supplied scripts a run is always a baseline run.

    The credit window runs from airborne_s to credit_end and must be longer than zero. A MODE record
    counts only when the time it was in force overlaps that window for more than zero seconds. So a
    disarm at the time of the takeoff earns nothing. A timeline with a takeoff and no end at all (no
    touchdown, no disarm, no end of the observation) is "unattributed": the flight cannot be placed.
    """
    from .vehicle_log import EXTERNAL_REASONS, reason_name
    result = {"kind": "baseline", "observed": False, "t_sim_s": None, "rule": TAKEOVER_RULE, "evidence": None,
              "guided_seen_s": guided_s, "vehicle_log_read": log_modes is not None, "mode_changes_in_flight": [],
              "detail": "no Lua scripts were supplied"}
    if not scripts:
        return result
    start = timeline["airborne_s"]
    end = credit_end(timeline)
    if start is not None and end is None:
        result.update(kind="unattributed", detail="the timeline has a takeoff and no end (no touchdown, no disarm, no "
                      "end of the observation), so no mode request can be placed in the flight. This run counts "
                      "neither for the Lua controller nor as a clean baseline")
        return result
    in_flight = []
    if log_modes is not None and start is not None and end > start:
        for index, (t, mode, reason) in enumerate(log_modes):
            until = log_modes[index + 1][0] if index + 1 < len(log_modes) else math.inf
            if max(t, start) < min(until, end):
                in_flight.append([t, mode, reason])
    result["mode_changes_in_flight"] = in_flight[:20]
    scripted = [change for change in in_flight if change[2] == SCRIPTING]
    external = [change for change in in_flight if change[2] in EXTERNAL_REASONS and change[0] > start]
    if scripted:
        t, mode, _ = scripted[0]
        result.update(kind="lua", observed=True, t_sim_s=max(t, start),
                      evidence={"source": "vehicle log, MODE record", "reason": SCRIPTING,
                                "reason_name": reason_name(SCRIPTING), "mode": mode, "t_log_s": t,
                                "records": len(scripted)},
                      detail=f"a script requested mode {mode} (MODE reason SCRIPTING at {t:.3f} s in the vehicle log)")
    elif guided_s is not None or external:
        seen = [f"mode {mode} with reason {reason_name(reason)} at {t:.3f} s" for t, mode, reason in external]
        if guided_s is not None:
            seen.append(f"GUIDED in telemetry at {guided_s:.3f} s")
        result.update(kind="unattributed",
                      detail="; ".join(seen) + ". " + ("The vehicle log names no script as the requester"
                                                       if log_modes is not None else "No vehicle log could be read")
                      + ", so this run counts neither for the Lua controller nor as a clean baseline")
    else:
        result["detail"] = "no script took control: " + (
            "the vehicle log holds no mode request by a script in flight" if log_modes is not None
            else "no vehicle log could be read, and telemetry showed no GUIDED in flight")
    return result


def offset_m(lat, lon, ref_lat, ref_lon):
    """North and east distance in metres from the reference point (flat-earth, short range)."""
    return ((lat - ref_lat) * M_PER_DEG, (lon - ref_lon) * M_PER_DEG * math.cos(math.radians(ref_lat)))


def shift_deg(north_m, east_m, ref_lat):
    """Latitude and longitude change in degrees for a north and east distance in metres."""
    return north_m / M_PER_DEG, east_m / (M_PER_DEG * math.cos(math.radians(ref_lat)))


def fault_actions(fault, ref_lat):
    """Return (start, end): lists of (parameter, value) that switch the fault on and off."""
    kind = fault["kind"]
    if kind == "none":
        return [], []
    if kind == "stale_altitude":
        names = ("SIM_BARO_FREEZE", "SIM_BAR2_FREEZE")
        return [(n, 1.0) for n in names], [(n, 0.0) for n in names]
    if kind == "gps_glitch":
        bearing = math.radians(fault["bearing_deg"])
        dlat, dlon = shift_deg(fault["offset_m"] * math.cos(bearing), fault["offset_m"] * math.sin(bearing), ref_lat)
        return ([("SIM_GPS1_GLTCH_X", dlat), ("SIM_GPS1_GLTCH_Y", dlon)],
                [("SIM_GPS1_GLTCH_X", 0.0), ("SIM_GPS1_GLTCH_Y", 0.0)])
    if kind == "gps_loss":
        return [("SIM_GPS1_ENABLE", 0.0)], [("SIM_GPS1_ENABLE", 1.0)]
    raise ValueError(f"unknown fault kind {kind!r}")


class Flight:
    """One observed flight. `mav` is a pymavlink connection (nonblocking reads)."""

    def __init__(self, mav, evidence, conditions, suite, *, alive=lambda: None, wall=time.monotonic,
                 sleep=time.sleep):
        self.mav, self.evidence, self.cond, self.suite = mav, evidence, conditions, suite
        self.alive, self.wall, self.sleep = alive, wall, sleep
        self.limits, self.mission = suite["limits"], suite["mission"]
        self.wall_end = wall() + self.limits["run_wall_s"]
        self.sim_t = None            # seconds since autopilot boot (GLOBAL_POSITION_INT.time_boot_ms)
        self.truth = None            # latest SIM_STATE: (lat, lon, alt, vd)
        self.estimate = None         # latest GLOBAL_POSITION_INT: (lat, lon, relative alt)
        self.ground = None           # truth (lat, lon, alt) on the ground before arming
        self.pad = None              # truth (lat, lon) of the pad centre
        self.mode = None
        self.armed = False
        self.prearm_ok = False
        self.seq = None              # active mission item
        self.recent = collections.deque(maxlen=64)  # (sim_t, finite downward speed) for the touchdown speed
        self.height_t = -math.inf    # sim_t of the latest usable (finite) truth height
        self.blind_end = False       # the latest height was not usable, and the vehicle could still hit the ground
        self.blind_takeoff = False   # a height was not usable while armed, before the vehicle was seen airborne
        self.blind_vd = 0.0          # fastest descent while the height was unusable, since last seen airborne
        self.last_gcs_heartbeat = 0.0
        self.telemetry_ready = False  # true when truth, estimate and heartbeat have all arrived
        self.mission_msgs = collections.deque()  # MISSION_REQUEST(_INT) and MISSION_ACK, in order
        self.land_seq = None
        self.obs = self.empty()

    @staticmethod
    def empty():
        """An observation in which nothing happened yet."""
        return {"armed_s": None, "airborne_s": None, "descent_s": None, "touchdown_s": None,
                "disarmed_s": None, "end_s": None, "max_height_m": 0.0, "max_impact_mps": 0.0,
                # A ground contact had no usable speed sample, or an unusable height hid the takeoff or the end of the flight.
                "impact_unmeasured": False,
                "touchdown": None,  # the contact that counts as the landing (see track)
                "final": None, "statustext": [], "events": [], "modes": [], "fault_actions": [],
                "takeover": None,  # GUIDED seen in flight: a hint only, never credit (see attribution)
                "stop": None, "stop_detail": None}

    # --- link -------------------------------------------------------------------------------
    def pump(self):
        """Read every waiting message. Raise RunFailure at a limit. Return the number read."""
        self.alive()
        now = self.wall()
        if now >= self.wall_end:
            raise RunFailure("timeout", f"run wall-time limit ({self.limits['run_wall_s']} s)")
        if now - self.last_gcs_heartbeat >= 1.0:
            self.last_gcs_heartbeat = now
            self.mav.mav.heartbeat_send(6, 8, 0, 0, 0)  # GCS, no autopilot
        count = 0
        while True:
            try:
                msg = self.mav.recv_match(blocking=False)
            except Exception as exc:
                raise RunFailure("connection_failed", f"Receiving telemetry: {type(exc).__name__}: {exc}") from exc
            if msg is None:
                break
            kind = msg.get_type()
            if kind == "BAD_DATA" or msg.get_srcSystem() != 1 or msg.get_srcComponent() != 1:
                continue
            count += 1
            packet = bytes(msg.get_msgbuf())
            if self.evidence.record(packet) is None and diag_id(packet) is not None:
                self.evidence.record_aux(packet)
            self.handle(kind, msg)
        if not count:
            self.sleep(0.002)
        return count

    def handle(self, kind, msg):
        o = self.obs
        if kind == "GLOBAL_POSITION_INT":
            self.sim_t = msg.time_boot_ms / 1000.0
            self.estimate = (msg.lat / 1e7, msg.lon / 1e7, msg.relative_alt / 1000.0)
        elif kind == "SIM_STATE":
            # NaN and Inf are no measurements. A comparison with NaN is always false, so one that got
            # past this point could slip through a threshold or hide a real value in max().
            if self.sim_t is not None and math.isfinite(msg.vd):
                self.recent.append((self.sim_t, msg.vd))
            if math.isfinite(msg.alt):
                self.blind_end = False
                self.truth = (msg.lat_int / 1e7, msg.lon_int / 1e7, msg.alt, msg.vd)
                self.track()
            else:
                height = self.height()  # the last usable one
                if self.armed and o["airborne_s"] is None:
                    self.blind_takeoff = True
                # A disarmed vehicle that was last seen on the ground stays there: a gap that starts then hides nothing.
                if self.armed or height is None or height >= 0.10:
                    self.blind_end = True
                if math.isfinite(msg.vd):  # kept apart from `recent`, which forgets after 64 samples
                    self.blind_vd = max(self.blind_vd, msg.vd)
        elif kind == "HEARTBEAT":
            armed = bool(msg.base_mode & 128)
            if msg.custom_mode != self.mode:
                self.mode = msg.custom_mode
                o["modes"].append([self.sim_t, self.mode])
            if armed and not self.armed and o["armed_s"] is None:
                o["armed_s"] = self.sim_t
                self.evidence.event("armed", "autopilot")
            if self.armed and not armed and o["disarmed_s"] is None and o["airborne_s"] is not None:
                o["disarmed_s"] = self.sim_t
                self.evidence.event("disarmed", "autopilot")
            self.armed = armed
            # Airborne means after the takeoff and before the touchdown, not "has been airborne".
            if armed and self.mode == GUIDED and o["airborne_s"] is not None and o["touchdown_s"] is None \
                    and o["takeover"] is None:
                o["takeover"] = {"t_sim_s": self.sim_t, "mode": GUIDED}
        elif kind == "SYS_STATUS":
            self.prearm_ok = bool(msg.onboard_control_sensors_health & PREARM_OK)
        elif kind == "MISSION_CURRENT":
            self.seq = msg.seq
        elif kind in ("MISSION_REQUEST_INT", "MISSION_REQUEST", "MISSION_ACK"):
            self.mission_msgs.append((kind, msg))
        elif kind == "STATUSTEXT":
            text = msg.text.rstrip("\0")
            if len(o["statustext"]) < 300:  # display copy; the classifier reads `events`
                o["statustext"].append([self.sim_t, msg.severity, text])
            event = text_event(text)
            if event and sum(1 for e in o["events"] if e[1] == event) < 50:
                o["events"].append([self.sim_t, event, "before_arming" if o["armed_s"] is None else "after_arming", text])
        elif kind == "PARAM_VALUE":
            # One reply confirms one request: the oldest open request for this parameter that asked
            # for this value. A reply with the switch-off value can never confirm a switch-on.
            name = msg.param_id.rstrip("\0")
            for action in o["fault_actions"]:
                if action["param"] == name and not action["confirmed"] \
                        and math.isclose(msg.param_value, action["value"], rel_tol=1e-5, abs_tol=1e-9):
                    action["confirmed"], action["confirmed_t_sim_s"] = True, self.sim_t
                    break

    def height(self):
        return None if self.truth is None or self.ground is None else self.truth[2] - self.ground[2]

    def track(self):
        """Follow the truth height: airborne, descent start and touchdown."""
        o, h = self.obs, self.height()
        if h is None or not math.isfinite(h) or self.sim_t is None:
            return
        height_before, self.height_t = self.height_t, self.sim_t
        o["max_height_m"] = max(o["max_height_m"], h)
        if self.armed and h > 1.0:
            self.blind_vd = 0.0  # airborne at a usable height: a speed from before is no part of the next contact
        if o["airborne_s"] is None:
            if self.armed and h > 1.0:
                o["airborne_s"] = self.sim_t
                self.evidence.event("airborne", "truth")
                if self.mode == GUIDED and o["takeover"] is None:  # GUIDED since before this crossing
                    o["takeover"] = {"t_sim_s": self.sim_t, "mode": GUIDED}
            return
        if o["descent_s"] is None and o["max_height_m"] - h > 1.0 \
                and o["max_height_m"] >= 0.8 * self.mission["takeoff_alt_m"]:
            o["descent_s"] = self.sim_t
            self.evidence.event("descent_started", "truth")
        # A vehicle that is airborne again has not landed: the touch before was a bounce or a go-around.
        # The next return to the ground is the touchdown that counts. Without one there is none.
        if o["touchdown_s"] is not None and self.armed and h > 1.0:
            o["touchdown"] = o["touchdown_s"] = None
            self.evidence.event("airborne_again", "truth")
        if h >= 0.10:
            return
        # The hardest contact of the whole flight, whatever the vehicle did next: a bounce, a new landing
        # or a disarm in the air does not undo an impact.
        # The speeds since the last usable height count too: the contact may have been among them.
        speeds = [vd for t, vd in self.recent
                  if math.isfinite(vd) and (self.sim_t - t <= 0.5 or t > height_before)]
        speed = max(speeds + [self.blind_vd]) if speeds else None
        if speed is None:
            o["impact_unmeasured"] = True  # unknown, and never the same as a soft contact
        o["max_impact_mps"] = max(o["max_impact_mps"], self.blind_vd, speed or 0.0)
        # A return to the ground after the vehicle was airborne is a touchdown. It does not need the
        # nominal descent above: a vehicle that climbs to 3 m and falls is scored too. A vehicle that
        # disarmed before it touched the ground fell: it has an impact, but no touchdown.
        if o["touchdown_s"] is None and o["disarmed_s"] is None:
            o["touchdown_s"] = self.sim_t
            o["touchdown"] = dict(self.position(), speed_mps=speed)
            self.evidence.event("touchdown", "truth")

    def position(self):
        """Truth and estimated position relative to the pad centre, in metres. Not rounded: the
        classifier and the CEP use these values, and only the tables round them."""
        north, east = offset_m(self.truth[0], self.truth[1], *self.pad)
        result = {"t_sim_s": self.sim_t, "north_err_m": north, "east_err_m": east,
                  "radial_err_m": math.hypot(north, east)}
        if self.estimate is not None:
            n, e = offset_m(self.estimate[0], self.estimate[1], *self.pad)
            result["estimate_radial_err_m"] = math.hypot(n, e)
        return result

    def wait(self, done, sim_limit, what):
        """Pump until done() is true. `sim_limit` is a simulation time in seconds, or None."""
        while not done():
            self.pump()
            if sim_limit is not None and self.sim_t is not None and self.sim_t >= sim_limit:
                raise RunFailure("timeout", f"simulation-time limit while waiting for {what}")

    def command(self, command, *params):
        params = list(params) + [0] * (7 - len(params))
        self.mav.mav.command_long_send(1, 1, command, 0, *params)

    def set_param(self, name, value, label):
        self.obs["fault_actions"].append({"t_sim_s": self.sim_t, "param": name, "value": value,
                                          "phase": label, "confirmed": False, "confirmed_t_sim_s": None})
        self.mav.mav.param_set_send(1, 1, name.encode(), value, 9)  # MAV_PARAM_TYPE_REAL32

    # --- the flight -------------------------------------------------------------------------
    def upload_mission(self):
        alt = float(self.mission["takeoff_alt_m"])
        home = (int(round(self.ground[0] * 1e7)), int(round(self.ground[1] * 1e7)))
        pad = (int(round(self.pad[0] * 1e7)), int(round(self.pad[1] * 1e7)))
        items = [(NAV_WAYPOINT, 0, home, 0.0),                       # item 0: home (the autopilot replaces it)
                 (NAV_TAKEOFF, 0, home, alt),
                 (NAV_LOITER_TIME, self.mission["hold_s"], home, alt),
                 (NAV_LAND, 0, pad, 0.0)]
        self.land_seq = len(items) - 1
        self.mav.mav.mission_count_send(1, 1, len(items))
        acked = []
        resend = self.wall() + 2.0

        def step():
            nonlocal resend
            while self.mission_msgs:
                kind, msg = self.mission_msgs.popleft()
                if kind == "MISSION_ACK":
                    acked.append(msg.type)
                elif msg.seq < len(items):
                    cmd, p1, (lat, lon), z = items[msg.seq]
                    self.mav.mav.mission_item_int_send(1, 1, msg.seq, 6, cmd, 0, 1, p1, 0, 0, 0, lat, lon, z)
                    resend = self.wall() + 2.0
            if not acked and self.wall() >= resend:
                self.mav.mav.mission_count_send(1, 1, len(items))
                resend = self.wall() + 2.0
            return bool(acked)

        try:
            self.wait(step, self.limits["ready_sim_s"], "the mission upload")
        except RunFailure as failure:
            if failure.code != "timeout":
                raise
            raise RunFailure("command_rejected", f"mission upload did not finish: {failure.detail}") from failure
        if acked[0] != 0:
            raise RunFailure("command_rejected", f"mission upload refused (MISSION_ACK type {acked[0]})")

    def run(self):
        """Fly and observe. Always return the observation; `stop` tells why it ended."""
        o = self.obs
        try:
            self._run()
            o["stop"] = "complete"
        except RunFailure as failure:
            o["stop"], o["stop_detail"] = failure.code, failure.detail
        o["end_s"] = self.sim_t
        # What a flying vehicle did after the last usable height was never seen. A vehicle that was never seen
        # airborne did not fly, unless a height was unusable while it was armed: then nobody saw its takeoff.
        flew = o["airborne_s"] is not None
        if (flew and self.blind_end) or (not flew and self.blind_takeoff):
            o["impact_unmeasured"] = True
        if self.truth is not None and self.pad is not None:
            o["final"] = dict(self.position(), height_m=self.height())
        return o

    def _run(self):
        limits = self.limits
        for name, us in INTERVAL_US.items():
            self.command(CMD_INTERVAL, MSG[name], us)
        asked = self.wall()

        def telemetry():
            nonlocal asked
            if self.wall() - asked > 2.0:  # the first requests can arrive before the autopilot listens
                asked = self.wall()
                for name, us in INTERVAL_US.items():
                    self.command(CMD_INTERVAL, MSG[name], us)
            return self.truth is not None and self.estimate is not None and self.mode is not None

        self.wait(telemetry, None, "the first telemetry")
        self.telemetry_ready = True
        self.ground = self.truth[:3]
        dlat, dlon = shift_deg(self.mission["pad_north_m"], self.mission["pad_east_m"], self.ground[0])
        self.pad = (self.ground[0] + dlat, self.ground[1] + dlon)
        self.upload_mission()
        self.wait(lambda: self.prearm_ok, limits["ready_sim_s"], "the pre-arm checks")
        self.evidence.event("ready_to_arm", "autopilot")

        tried = [None, None]  # simulation time of the last mode request and the last arm request

        def armed_in_auto():
            if self.mode != AUTO and (tried[0] is None or self.sim_t - tried[0] > 2.0):
                tried[0] = self.sim_t
                self.command(CMD_SET_MODE, 1, AUTO)
            elif self.mode == AUTO and not self.armed and (tried[1] is None or self.sim_t - tried[1] > 2.0):
                tried[1] = self.sim_t
                self.command(CMD_ARM, 1)
            return self.armed
        try:
            self.wait(armed_in_auto, limits["ready_sim_s"], "arming in AUTO")
        except RunFailure as failure:
            if failure.code != "timeout":  # power loss, link loss and a stop signal keep their own cause
                raise
            raise RunFailure("readiness_failed", f"not armed: {failure.detail}") from failure

        armed_at = self.sim_t
        end = armed_at + limits["flight_sim_s"]
        started = [False]

        def airborne():
            if not started[0] and self.sim_t - armed_at > 3.0:
                started[0] = True  # only when the mission did not start by itself
                self.command(CMD_MISSION_START)
            return self.obs["airborne_s"] is not None or not self.armed
        self.wait(airborne, end, "the takeoff")

        fault = self.cond["fault"]
        on, off = fault_actions(fault, self.ground[0])
        state = {"on": None, "off": None}

        def finished():
            o = self.obs
            # The fault belongs to the flight. After the touchdown or the disarm it is never switched
            # on: a late switch-on would be recorded as an injection that the vehicle never flew with.
            flying = self.armed and o["touchdown_s"] is None
            if on and o["descent_s"] is not None:
                if state["on"] is None and flying and self.sim_t >= o["descent_s"] + fault["start_after_descent_s"]:
                    state["on"] = self.sim_t
                    self.evidence.event(f"fault_on:{fault['kind']}", "runner")
                    for name, value in on:
                        self.set_param(name, value, "on")
                if state["on"] is not None and state["off"] is None and self.sim_t >= state["on"] + fault["duration_s"]:
                    state["off"] = self.sim_t
                    self.evidence.event(f"fault_off:{fault['kind']}", "runner")
                    for name, value in off:
                        self.set_param(name, value, "off")
            return not self.armed
        self.wait(finished, end, "the landing and the disarm")
        settle = self.wall() + 0.3
        self.wait(lambda: self.wall() >= settle, None, "the last telemetry")


def open_mav(port):
    """Open the receiver of the SITL link on 127.0.0.1:port, with MAVLink 2. Never start SITL here.

    The caller holds the port reservation (lab.endpoint.Reservation) first. The socket is
    exclusive: the open fails when any other socket has the port.
    """
    from .endpoint import open_exclusive
    return open_exclusive(port)
