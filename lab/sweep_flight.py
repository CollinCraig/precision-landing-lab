"""Fly one sweep run on a SITL that already runs, and observe it. See docs/sweep.md.

This module holds no landing logic. The baseline is ArduPilot's own AUTO mission
(NAV_TAKEOFF, NAV_LOITER_TIME, NAV_LAND at the pad): this code only uploads that mission,
arms, sets the seeded fault parameters at their times and records what the vehicle did.
With a Lua script loaded (the owner's controller), the same code runs: the script decides
what the vehicle does, and this module still only observes and scores.

Simulator truth (SIM_STATE) is used for scoring only. Nothing here sends it to the vehicle.
"""
import collections
import math
import os
import time

from .link import RunFailure, diag_id

M_PER_DEG = 111319.49  # metres for one degree of latitude
AUTO, LAND_MODE = 3, 9
PREARM_OK = 0x10000000  # SYS_STATUS health bit MAV_SYS_STATUS_PREARM_CHECK
MSG = {"GLOBAL_POSITION_INT": 33, "SIM_STATE": 108, "EXTENDED_SYS_STATE": 245,
       "MISSION_CURRENT": 42, "SYS_STATUS": 1, "EKF_STATUS_REPORT": 193}
INTERVAL_US = {"GLOBAL_POSITION_INT": 50000, "SIM_STATE": 50000, "EXTENDED_SYS_STATE": 200000,
               "MISSION_CURRENT": 200000, "SYS_STATUS": 500000, "EKF_STATUS_REPORT": 500000}
CMD_SET_MODE, CMD_ARM, CMD_INTERVAL, CMD_MISSION_START = 176, 400, 511, 300
NAV_WAYPOINT, NAV_LOITER_TIME, NAV_LAND, NAV_TAKEOFF = 16, 19, 21, 22
ABORT_MARK = "PLL-ABORT"  # a controller declares an abort with a STATUSTEXT that starts with this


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
        self.recent = collections.deque(maxlen=64)  # (sim_t, downward speed) for the touchdown speed
        self.last_gcs_heartbeat = 0.0
        self.pending = {}            # parameter name -> value, until its PARAM_VALUE echo arrives
        self.mission_msgs = collections.deque()  # MISSION_REQUEST(_INT) and MISSION_ACK, in order
        self.land_seq = None
        self.obs = self.empty()

    @staticmethod
    def empty():
        """An observation in which nothing happened yet."""
        return {"armed_s": None, "airborne_s": None, "descent_s": None, "touchdown_s": None,
                "disarmed_s": None, "end_s": None, "max_height_m": 0.0, "touchdown": None,
                "final": None, "statustext": [], "modes": [], "fault_actions": [],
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
            self.truth = (msg.lat_int / 1e7, msg.lon_int / 1e7, msg.alt, msg.vd)
            if self.sim_t is not None:
                self.recent.append((self.sim_t, msg.vd))
            self.track()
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
        elif kind == "SYS_STATUS":
            self.prearm_ok = bool(msg.onboard_control_sensors_health & PREARM_OK)
        elif kind == "MISSION_CURRENT":
            self.seq = msg.seq
        elif kind in ("MISSION_REQUEST_INT", "MISSION_REQUEST", "MISSION_ACK"):
            self.mission_msgs.append((kind, msg))
        elif kind == "STATUSTEXT":
            if len(o["statustext"]) < 300:
                o["statustext"].append([self.sim_t, msg.severity, msg.text.rstrip("\0")])
        elif kind == "PARAM_VALUE":
            name = msg.param_id.rstrip("\0")
            if name in self.pending and math.isclose(msg.param_value, self.pending[name], rel_tol=1e-5, abs_tol=1e-9):
                del self.pending[name]
                for action in o["fault_actions"]:
                    if action["param"] == name and not action["confirmed"]:
                        action["confirmed"] = True

    def height(self):
        return None if self.truth is None or self.ground is None else self.truth[2] - self.ground[2]

    def track(self):
        """Follow the truth height: airborne, descent start and touchdown."""
        o, h = self.obs, self.height()
        if h is None or self.sim_t is None:
            return
        o["max_height_m"] = max(o["max_height_m"], h)
        if o["airborne_s"] is None:
            if self.armed and h > 1.0:
                o["airborne_s"] = self.sim_t
                self.evidence.event("airborne", "truth")
            return
        if o["descent_s"] is None and o["max_height_m"] - h > 1.0 \
                and o["max_height_m"] >= 0.8 * self.mission["takeoff_alt_m"]:
            o["descent_s"] = self.sim_t
            self.evidence.event("descent_started", "truth")
        if o["touchdown_s"] is None and o["descent_s"] is not None and h < 0.10:
            o["touchdown_s"] = self.sim_t
            speeds = [vd for t, vd in self.recent if self.sim_t - t <= 0.5]
            o["touchdown"] = dict(self.position(), speed_mps=round(max(speeds + [0.0]), 3))
            self.evidence.event("touchdown", "truth")

    def position(self):
        """Truth and estimated position relative to the pad centre, in metres."""
        north, east = offset_m(self.truth[0], self.truth[1], *self.pad)
        result = {"t_sim_s": self.sim_t, "north_err_m": round(north, 3), "east_err_m": round(east, 3),
                  "radial_err_m": round(math.hypot(north, east), 3)}
        if self.estimate is not None:
            n, e = offset_m(self.estimate[0], self.estimate[1], *self.pad)
            result["estimate_radial_err_m"] = round(math.hypot(n, e), 3)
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
        self.pending[name] = value
        self.obs["fault_actions"].append({"t_sim_s": self.sim_t, "param": name, "value": value,
                                          "phase": label, "confirmed": False})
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

        self.wait(step, self.limits["ready_sim_s"], "the mission upload")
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
        if self.truth is not None and self.pad is not None:
            o["final"] = dict(self.position(), height_m=round(self.height(), 3))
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
            if on and o["descent_s"] is not None:
                if state["on"] is None and self.sim_t >= o["descent_s"] + fault["start_after_descent_s"]:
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


def open_mav(endpoint):
    """Open the local UDP link with MAVLink 2. Never start SITL here."""
    os.environ.setdefault("MAVLINK20", "1")
    from .link import open_link
    return open_link(endpoint)
