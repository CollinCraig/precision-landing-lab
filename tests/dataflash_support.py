"""Make a small ArduPilot DataFlash log for tests. Everything made here is SYNTHETIC FIXTURE DATA.

The layouts are those of the pinned Copter-4.7.2 (AP_Logger/LogStructure.h): MODE is "QMBB"
(TimeUS, Mode, ModeNum, Rsn) and PARM is "QNff" (TimeUS, Name, Value, Default). A real log holds
many more record types; ATT stands in for them here, so a reader must skip records it does not want.
"""
import struct
from pathlib import Path

HEAD = b"\xa3\x95"
TYPES = {"FMT": (128, "BBnNZ", "Type,Length,Name,Format,Columns"),
         "PARM": (64, "QNff", "TimeUS,Name,Value,Default"),
         "MODE": (72, "QMBB", "TimeUS,Mode,ModeNum,Rsn"),
         "ATT": (30, "Qccc", "TimeUS,Roll,Pitch,Yaw")}
SIZE = {"B": 1, "M": 1, "n": 4, "N": 16, "Z": 64, "Q": 8, "f": 4, "c": 2}
AUTO, GUIDED, LAND = 3, 4, 9
GCS_COMMAND, EKF_FAILSAFE, SCRIPTING = 2, 6, 32


def _fmt(name):
    number, layout, columns = TYPES[name]
    length = 3 + sum(SIZE[char] for char in layout)
    return HEAD + bytes([128]) + struct.pack("<BB4s16s64s", number, length, name.encode(), layout.encode(), columns.encode())


def mode_record(t, mode, reason):
    return HEAD + bytes([72]) + struct.pack("<QBBB", int(round(t * 1e6)), mode, mode, reason)


def param_record(t, name, value, default=float("nan")):
    return HEAD + bytes([64]) + struct.pack("<Q16sff", int(round(t * 1e6)), name.encode(), value, default)


def other_record(t):
    return HEAD + bytes([30]) + struct.pack("<Qhhh", int(round(t * 1e6)), 1, 2, 3)


def dataflash(modes=(), params=()):
    """The bytes of a made-up log. `modes` is (time s, mode, reason) and `params` is (time s, name, value).
    The records come out in time order, with an unrelated record between them."""
    records = [(t, mode_record(t, mode, reason)) for t, mode, reason in modes]
    records += [(t, param_record(t, name, value)) for t, name, value in params]
    body = b"".join(record + other_record(t) for t, record in sorted(records, key=lambda item: item[0]))
    return b"".join(_fmt(name) for name in TYPES) + body


def write_log(run_path, modes=(), params=(), name="00000001.BIN"):
    """Write the made-up log where a sweep run keeps the log of its SITL: <run>/sitl/logs/."""
    folder = Path(run_path) / "sitl" / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(dataflash(modes, params))
    return folder / name
