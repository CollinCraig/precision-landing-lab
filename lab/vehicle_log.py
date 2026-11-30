"""Read the vehicle's own log of one run: an ArduPilot DataFlash file (.BIN). See docs/sweep.md.

The autopilot writes this log itself, with its own clock. The sweep uses two record types as
evidence, because neither depends on a telemetry reply that can be late or lost:

  MODE (TimeUS, Mode, ModeNum, Rsn)   every mode change, with the reason that the autopilot gives.
                                      Rsn is ArduPilot's ModeReason. A mode change that a Lua script
                                      requests with vehicle:set_mode() has reason SCRIPTING (32).
  PARM (TimeUS, Name, Value, Default) every parameter at the log start, and every later change at
                                      the time the autopilot applied it.

The reason numbers are those of libraries/AP_Vehicle/ModeReason.h at the pinned source commit of
scripts/sitl-up (Copter-4.7.2). The Lua binding passes ModeReason::SCRIPTING as a literal
(libraries/AP_Scripting/generator/description/bindings.desc). tests/test_vehicle_log.py compares
this table with the pinned source when that source is on the computer.

This reader needs no extra package. It reads only the record types that the caller names.
"""
import hashlib
import struct
from pathlib import Path

HEAD = b"\xa3\x95"
FMT_TYPE, FMT_LENGTH = 128, 89
# DataFlash field types: struct code for each format character (AP_Logger/LogStructure.h).
FIELD = {"a": "64s", "b": "b", "B": "B", "h": "h", "H": "H", "i": "i", "I": "I", "f": "f", "d": "d",
         "n": "4s", "N": "16s", "Z": "64s", "c": "h", "C": "H", "e": "i", "E": "I", "L": "i", "M": "B",
         "q": "q", "Q": "Q"}
SCRIPTING = 32
# ModeReason values that name a requester outside the autopilot and outside a script.
EXTERNAL_REASONS = {1: "RC_COMMAND", 2: "GCS_COMMAND", 42: "FRSKY_COMMAND", 52: "DDS_COMMAND", 53: "AUX_FUNCTION"}
REASON_NAMES = {
    0: "UNKNOWN", 1: "RC_COMMAND", 2: "GCS_COMMAND", 3: "RADIO_FAILSAFE", 4: "BATTERY_FAILSAFE", 5: "GCS_FAILSAFE",
    6: "EKF_FAILSAFE", 7: "GPS_GLITCH", 8: "MISSION_END", 9: "THROTTLE_LAND_ESCAPE", 10: "FENCE_BREACHED",
    11: "TERRAIN_FAILSAFE", 12: "BRAKE_TIMEOUT", 13: "FLIP_COMPLETE", 14: "AVOIDANCE", 15: "AVOIDANCE_RECOVERY",
    16: "THROW_COMPLETE", 17: "TERMINATE", 18: "TOY_MODE", 19: "CRASH_FAILSAFE", 25: "FAILSAFE", 26: "INITIALISED",
    30: "SERVOTEST", 31: "STARTUP", 32: "SCRIPTING", 33: "UNAVAILABLE", 41: "MISSION_CMD", 42: "FRSKY_COMMAND",
    43: "FENCE_RETURN_PREVIOUS_MODE", 45: "AUTO_RTL_EXIT", 48: "RADIO_FAILSAFE_RECOVERY", 50: "DEADRECKON_FAILSAFE",
    51: "MODE_TAKEOFF_FAILSAFE", 52: "DDS_COMMAND", 53: "AUX_FUNCTION", 55: "FENCE_REENABLE"}


def reason_name(reason):
    return REASON_NAMES.get(reason, f"reason {reason}")


def read(path, names=("MODE", "PARM")):
    """Return {name: [record, ...], "skipped_bytes": n} for the named record types of a DataFlash log.

    Each record is a dict of its columns. Text columns are str. The log describes its own record
    layouts (FMT records), so nothing here fixes a layout. Bytes that are not a record (a damaged
    part of the file) are skipped and counted. A cut-off last record is ignored.
    """
    data = Path(path).read_bytes()
    lengths = {FMT_TYPE: FMT_LENGTH}
    layouts = {}  # record type number -> (name, struct, columns), only for the wanted names
    found = {name: [] for name in names}
    skipped, position, end = 0, 0, len(data)
    while position + 3 <= end:
        kind = data[position + 2]
        if data[position:position + 2] != HEAD or kind not in lengths:
            following = data.find(HEAD, position + 1)
            following = end if following < 0 else following
            skipped += following - position
            position = following
            continue
        length = lengths[kind]
        if position + length > end:
            break
        body = data[position + 3:position + length]
        if kind == FMT_TYPE:
            number, size, name, layout, columns = struct.unpack("<BB4s16s64s", body)
            name, layout = name.rstrip(b"\0").decode("ascii", "replace"), layout.rstrip(b"\0").decode("ascii", "replace")
            if size >= 3:
                lengths[number] = size
            if name in found and all(char in FIELD for char in layout):
                packer = struct.Struct("<" + "".join(FIELD[char] for char in layout))
                if packer.size == size - 3:
                    layouts[number] = (name, packer, columns.rstrip(b"\0").decode("ascii", "replace").split(","))
        elif kind in layouts:
            name, packer, columns = layouts[kind]
            values = [value.rstrip(b"\0").decode("ascii", "replace") if isinstance(value, bytes) else value
                      for value in packer.unpack(body)]
            found[name].append(dict(zip(columns, values)))
        position += length
    found["skipped_bytes"] = skipped
    return found


def find(run_path):
    """The DataFlash log of one sweep run folder: (path, None), or (None, why not).

    Each sweep run starts one fresh SITL in <run>/sitl, so there is one log. Two logs or none give
    no evidence: the caller then has no vehicle log, and says so."""
    logs = sorted(Path(run_path).glob("sitl/logs/*.BIN"))
    if len(logs) == 1:
        return logs[0], None
    return None, "no vehicle log in sitl/logs" if not logs else f"{len(logs)} vehicle logs in sitl/logs, expected one"


def evidence(run_path):
    """Read the vehicle log of one run folder for the sweep. Never raise: a run without a readable
    log has `modes` and `params` set to None and `error` says why.

    `modes` is [[time s, mode number, reason number], ...] and `params` is [[time s, name, value], ...],
    both in log order, with the autopilot's time since boot (the clock of GLOBAL_POSITION_INT).
    """
    path, error = find(run_path)
    result = {"file": None, "sha256": None, "bytes": None, "skipped_bytes": None, "modes": None, "params": None,
              "error": error}
    if path is None:
        return result
    try:
        records = read(path)
        result.update(file=path.relative_to(run_path).as_posix(), bytes=path.stat().st_size,
                      sha256=hashlib.sha256(path.read_bytes()).hexdigest(), skipped_bytes=records["skipped_bytes"],
                      modes=[[r["TimeUS"] / 1e6, r["ModeNum"], r["Rsn"]] for r in records["MODE"]],
                      params=[[r["TimeUS"] / 1e6, r["Name"], r["Value"]] for r in records["PARM"]])
    except (OSError, KeyError, struct.error) as exc:
        result.update(modes=None, params=None, error=f"the vehicle log cannot be read: {type(exc).__name__}: {exc}")
    return result
