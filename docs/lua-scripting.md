# Lua scripting in SITL

ArduPilot can run Lua scripts inside the autopilot. Collin's landing controller is such a script, written by hand, in its own repository ([landing-pilot](https://github.com/CollinCraig/landing-pilot)). This page covers the platform side: how the launcher switches scripting on, a test card that proves a script loads and runs, and how to run your own script. Numbered steps follow ASD-STE100 (D-047); the rest is plain English.

## What the launcher does

`--lua DIR` is an option of the SITL launcher. With it, the launcher:

- adds `sitl/lua-scripting.parm` to the boot parameters. That file sets `SCR_ENABLE 1` (start the scripting engine) and `SCR_HEAP_SIZE 307200` (memory for all scripts, in bytes; the SITL default is 204800);
- makes `scripts` in the SITL work directory a link to `DIR`. ArduPilot SITL loads every `.lua` file from `./scripts` when it boots;
- changes nothing else. Without `--lua`, scripting stays off, as before.

The pinned build (Copter 4.7.2) includes the scripting engine. A script that fails to load or that stops with an error shows up as a text message that starts with `Lua:`.

Two more launcher options help with scripts and sweeps: `--speedup N` runs the simulation N times faster (1 to 20), and `--port PORT` moves the MAVLink link to another UDP port so that two simulators on one computer don't mix their traffic. `docs/sitl-up.md` lists all options.

## Test card: the hello script

`lua/hello/hello.lua` sends the text `pll-hello: Lua scripting works (n/3)` three times, one second apart, and then ends. It reads nothing from the vehicle and commands nothing.

1. Go to the repository folder.
2. Check the power guard: `python3 -m lab.power`. It must show "AC online".
3. Start SITL with the hello script: `python3 -m lab.supervise -- scripts/sitl-up --lua lua/hello`. Keep this terminal open.
4. Open a second terminal. Connect MAVProxy: `mavproxy.py --master=udpin:127.0.0.1:14550`.
5. Look for three messages that start with `pll-hello: Lua scripting works`. The last message ends with `(3/3)`.
6. Type `param show SCR_ENABLE` in MAVProxy. The value must be 1.
7. Type `exit` in MAVProxy. Then stop SITL with Ctrl-C in the first terminal.

The card passes when all three messages arrive, `SCR_ENABLE` is 1, the vehicle stays disarmed and no message starts with `Lua:`.

On WSL, put `SITL_BIN_SHA256="$(cat local/sitl-bin.sha256)"` in front of the command in step 3 and use the MAVProxy command from `docs/setup-wsl.md`, section 6.

The same check runs as a test. It starts SITL under the power supervisor, waits for the third message, checks that the vehicle never armed or changed mode, and stops the simulator again:

```sh
LUA_RUN_SITL=1 python3 -m unittest tests.test_lua_scripting -v
```

On WSL the command needs the same prefix as above plus `PYTHONPATH=~/m1-pkgs`. The test reserves its port before it listens and stops when the port is taken. Set `LUA_SITL_PORT` to a free port when another simulator already uses 14550. Without `LUA_RUN_SITL=1`, only the static checks run: the landing folder holds nothing but its README, and the hello script uses no call except `gcs:send_text`.

Checked on 2026-11-29 on WSL2 (Ubuntu 22.04) with the pinned source and a local build: the test passed, with all three messages and no arming.

## Run your own script

This is for the script that you wrote yourself. The folder can be `lua/landing` or any folder of your own.

1. Put your script in the folder. Keep only the scripts that must run in that folder.
2. Start SITL with your folder: `python3 -m lab.supervise -- scripts/sitl-up --lua lua/landing`. Keep this terminal open.
3. Open a second terminal. Connect MAVProxy: `mavproxy.py --master=udpin:127.0.0.1:14550`.
4. Read the messages. A message that starts with `Lua:` shows a load error or a run error in your script.
5. Fly the vehicle with MAVProxy commands. Watch what your script does.
6. Change your script. Then type `scripting restart` in MAVProxy. SITL loads the new script without a new start.
7. Type `exit` in MAVProxy. Then stop SITL with Ctrl-C in the first terminal.

When the script flies the way you want, measure it: `python3 -m lab.sweep --lua lua/landing` runs it over the 100 registered seeds with wind and faults (`docs/sweep.md`). The sweep copies your scripts once and flies the copies. It counts a run for your controller only when the vehicle's own log shows that a script requested a mode in flight (a MODE record with the reason SCRIPTING); a script that only loads is recorded as a baseline run. GUIDED alone is not enough: a run in which the mode changed and nothing shows who asked is recorded as unattributed (D-052, `docs/sweep.md`).

## Things that go wrong

- **Nothing loads.** Check that the start command has `--lua` and that the folder holds a `.lua` file. `param show SCR_ENABLE` must show 1.
- **`Lua: ... out of memory`.** Raise `SCR_HEAP_SIZE` in MAVProxy and restart SITL with `--no-wipe`, or tell an agent to raise the value in `sitl/lua-scripting.parm`.
- **`Lua: ... exceeded time limit`.** One call of your update function ran too long. Do less work per call, or raise `SCR_VM_I_COUNT`.
- **The launcher says the scripts link exists.** A start with `--no-wipe` and without `--lua` refuses to run while the `scripts` link of an earlier start is still in the work directory, because the kept parameters could load those scripts again. Use `--lua` again or move the link away.
- **The launcher says a parameter file switches scripting on.** A file given with `--param-file` sets `SCR_ENABLE`, and `--lua` is missing. The scripts of an earlier start could load. Start with `--lua` and your folder, or remove that line from the file.
- **Two simulators.** Use `--port` with a different port for each one, and give MAVProxy the same port.
