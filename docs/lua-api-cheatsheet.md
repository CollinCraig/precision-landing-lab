# ArduPilot Lua cheat sheet (Copter 4.7.2)

A lookup page for the calls a landing script is most likely to touch. It is a reference: names, units and traps. It holds no landing logic and no script to copy; how to combine these calls is the part Collin writes (`lua/landing/README.md`).

Every name below was checked against the pinned source (`libraries/AP_Scripting/docs/docs.lua` at Copter-4.7.2). That file is the full, authoritative list, and `libraries/AP_Scripting/examples/` has ArduPilot's own example scripts.

## How a script runs

- ArduPilot loads each `.lua` file in the scripts folder once at boot and runs it from the top.
- A script keeps running by returning a function and a delay in milliseconds. ArduPilot calls that function after the delay, and again each time the function returns itself and a delay. `lua/hello/hello.lua` shows the pattern with a print.
- A script that returns nothing has ended. A script that raises an error stops, and a `Lua:` message tells you the line.
- Each call must finish quickly (the instruction budget is `SCR_VM_I_COUNT`). Do a little work per call instead of looping and waiting.
- Many getters return `nil` when the value isn't available yet (no position estimate, no home). Check for `nil` before you use a result.

## Reading the vehicle state

| Call | Gives | Notes |
|---|---|---|
| `ahrs:get_location()` | `Location` of the vehicle | The estimate, not truth. `nil` without a position. |
| `ahrs:get_home()` | `Location` of home | Check `ahrs:home_is_set()` first. |
| `ahrs:get_relative_position_NED_home()` | `Vector3f`, metres | North, east, down from home. Down is positive: 10 m up is `z = -10`. |
| `ahrs:get_relative_position_NED_origin()` | `Vector3f`, metres | The same, from the EKF origin. Origin and home can differ. |
| `ahrs:get_velocity_NED()` | `Vector3f`, m/s | Positive `z` is descending. |
| `ahrs:get_hagl()` | height above ground, metres | `nil` when unknown. |
| `ahrs:healthy()` | boolean | |
| `ahrs:get_roll_rad()`, `ahrs:get_yaw_rad()` | radians | |
| `baro:get_altitude()` | metres above the boot height | From the barometer's calibrated pressure, with the active offset. A baro fault shows here. |
| `gps:status(gps:primary_sensor())` | fix type number | 3 or more is a 3D fix. |
| `gps:num_sats(instance)` | satellites | |
| `rangefinder:has_data_orient(25)`, `rangefinder:distance_orient(25)` | boolean, metres | 25 is "pointing down". The default SITL vehicle has no rangefinder. |
| `vehicle:get_mode()` | mode number | See the mode table. |
| `vehicle:get_likely_flying()` | boolean | |
| `vehicle:is_landing()` | boolean | True while ArduPilot's own landing runs. |
| `arming:is_armed()` | boolean | |
| `mission:get_current_nav_index()` | active mission item | In the sweep mission: 1 takeoff, 2 hold, 3 LAND. |
| `millis()`, `micros()` | time since boot | A `uint32_t` userdata: use `:tofloat()` or `:toint()` before maths with plain numbers. |

## Locations and vectors

| Call | Meaning |
|---|---|
| `Location()` | A new, empty location. |
| `loc:lat()`, `loc:lng()` | Degrees times 1e7, as integers. Call with a value to set. |
| `loc:alt()` | Centimetres, not metres. The frame depends on the location (above home, absolute, ...). |
| `loc:get_distance(other)` | Horizontal distance in metres. |
| `loc:get_distance_NE(other)`, `loc:get_distance_NED(other)` | Offset from `loc` to `other` in metres, as a vector. |
| `loc:get_bearing(other)` | Bearing in radians. |
| `loc:offset(north_m, east_m)` | Moves `loc` in place. |
| `Vector3f()` | A new vector. `v:x()`, `v:y()`, `v:z()` read; `v:x(1.5)` writes. `v:length()`, `v:xy()`. |

## Commanding the vehicle

These change what the aircraft does. The setpoint calls work only while ArduPilot treats the vehicle as guided: GUIDED mode, or AUTO during a guided item (`NAV_GUIDED_ENABLE`) or a `NAV_SCRIPT_TIME` item. Each call returns `false` when ArduPilot refuses it. Velocity targets time out: ArduPilot stops following a velocity target a few seconds after the last one arrived. A position target does not expire in that way.

| Call | Meaning |
|---|---|
| `vehicle:set_mode(number)` | Ask for a flight mode. Returns `false` when refused. |
| `vehicle:set_target_location(loc)` | Fly to a `Location`. |
| `vehicle:set_target_pos_NED(pos, ...)` | Position target, metres from the EKF origin, down positive. |
| `vehicle:set_target_velocity_NED(vel)` | Velocity target, m/s, down positive. |
| `vehicle:set_target_posvel_NED(pos, vel)` | Position with a feed-forward velocity. |
| `vehicle:set_target_velaccel_NED(...)`, `vehicle:set_target_posvelaccel_NED(...)` | The same family with acceleration and yaw terms. |
| `vehicle:set_land_descent_rate(rate)` | Not supported on Copter: the call exists, but it always returns `false` there. Only Plane implements it (VTOL landings, m/s). |
| `vehicle:get_target_location()` | The target ArduPilot is flying to now. |

Copter mode numbers: 0 STABILIZE, 3 AUTO, 4 GUIDED, 5 LOITER, 6 RTL, 9 LAND, 17 BRAKE.

## Parameters, messages and logs

| Call | Meaning |
|---|---|
| `param:get("NAME")` | Parameter value, or `nil` for an unknown name. |
| `param:set("NAME", value)` | Set until the next reboot. `param:set_and_save` also stores it. |
| `gcs:send_text(severity, "text")` | A text message to the ground station. Severity 6 is "info", 4 is "warning", 2 is "critical". Keep the text under 50 characters. |
| `gcs:send_named_float("name", value)` | A named number you can graph. The name is cut at 10 characters. |
| `logger:write("NAME", "labels", "format", ...)` | Your own record in the dataflash log (`sitl/logs/*.BIN` in each sweep run folder). |

## What the platform adds (proposed, D-050)

- `param:get("SCR_USER1")` and `param:get("SCR_USER2")`: in a sweep, the pad centre's distance north and east of home, in metres. This is simulator truth.
- A text message that starts with `PLL-ABORT`, sent after arming, tells the sweep that your script chose to abort. The run gets the class `abort` unless a crash or a time limit ranks first. The record keeps your abort text in `outcome.observed` in every case.
- The sweep records a run for your controller only when your script took control: the vehicle's dataflash log must hold a MODE record with the reason SCRIPTING (32) that is in force while the vehicle is armed and airborne, before the touchdown (proposed, D-052). ArduPilot writes that reason itself when a script calls `vehicle:set_mode()`. A script that loads but never takes over is a baseline run. A mode change with no such record is unattributed, never a controller run.
- The sweep scores the touchdown from simulator truth. It never reads anything your script reports about its own accuracy.

## Traps that cost people an afternoon

- **Units.** `Location` altitude is in centimetres, and latitude and longitude are integers scaled by 1e7. NED vectors are in metres.
- **Down is positive.** A positive `z` velocity target descends.
- **Home is not the origin.** `set_target_pos_NED` uses the EKF origin. `get_relative_position_NED_home` uses home.
- **`nil`.** A getter that returned a value last call can return `nil` this call. Check every result. The sweep switches the simulated GPS off for a few seconds in some runs. Whether a given getter then returns `nil` was not tested: the EKF can keep an estimate for a while without GPS.
- **The estimate can be wrong.** During a GPS glitch or a frozen barometer, the autopilot's own position and height are off while the vehicle is somewhere else. The sweep scores where the vehicle really was.
- **Mode changes can fail.** Check the return value, and check `vehicle:get_mode()` afterwards.
- **A script error stops the script, not the vehicle.** Think about what the aircraft does if your script dies halfway down.
