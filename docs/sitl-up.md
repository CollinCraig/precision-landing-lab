# Start SITL under the power supervisor

`python3 -m lab.supervise -- scripts/sitl-up` starts the pinned ArduPilot Copter SITL binary. The launcher script has no power check of its own: always start it this way. The script does not use MAVProxy.
Run it inside the `landing-lab` container.

## Pins

- Source: `~/src/ardupilot` at commit `fb773567896014da007bca58358704d4a0d8516f` (Copter-4.7.2).
- Binary: `build/sitl/bin/arducopter`, SHA-256 `4caa3e509113eb1622383fa55f11a0078f2526042481095c056a22d04c1b9b95`.
- The script checks both pins. It stops if a pin differs.
- The script also checks that the source tree has no tracked changes. It compares `copter.parm` with the pinned revision.
- The variables `SITL_SRC_COMMIT` and `SITL_BIN_SHA256` override the pins for tests only. The script prints a warning when you use them.
- A build on another computer can have another binary hash (for example WSL, `docs/setup-wsl.md`). A run with `SITL_BIN_SHA256` is then an equipment check only. It is not acceptance evidence.

## Steps

1. Enter the container: `distrobox enter landing-lab`.
2. Go to the repository directory.
3. Check that the firewall has "default deny (incoming)": `sudo ufw status verbose`. This step needs the owner or an approved step. The script does not change the firewall.
4. Show the command: `scripts/sitl-up --print`.
5. Start SITL under the power supervisor: `python3 -m lab.supervise -- scripts/sitl-up`. Keep this terminal open. The supervisor starts SITL only on wall power. It stops SITL when AC power is lost (D-008, A4).
6. In a second terminal, connect MAVProxy: `mavproxy.py --master=udpin:127.0.0.1:14550`.
7. Stop SITL with Ctrl-C. The supervisor stops the SITL process group.
   If the supervisor stopped by `kill -9`, follow the recovery in `docs/setup-wsl.md`, section 6.

## Defaults

- Model `+` (quad), speedup 1, system ID 1, home CMAC (`-35.363261,149.165230,584,353`).
- Defaults file: `Tools/autotest/default_params/copter.parm`.
- SERIAL0 is `udpclient:127.0.0.1:14550`. SITL sends to loopback only. MAVProxy listens with `udpin:127.0.0.1:14550`.
- SERIAL1 and SERIAL2 are `none`. The SITL defaults would open TCP 5762 and 5763 on all interfaces.
- The script wipes the parameters at start. Use `--no-wipe` to keep them.
- The work directory is `$HOME/sitl-run` (with `--port PORT`: `$HOME/sitl-run-PORT`). SITL writes `eeprom.bin` and logs there, not in the source tree. Only one SITL uses a work directory at a time: a second start with the same directory stops with an error, also through a link.

## Lua scripts, speed and a second simulator

- `--lua DIR` switches Lua scripting on and loads the scripts in `DIR`. It adds `sitl/lua-scripting.parm` after `copter.parm` and makes `scripts` in the work directory a link to `DIR`. See `docs/lua-scripting.md`.
- `--speedup N` runs the simulation N times faster (a whole number from 1 to 20, default 1).
- `--port PORT` moves SERIAL0 to `udpclient:127.0.0.1:PORT` (default 14550). Each port other than 14550 has its own lock file, `sitl-up-PORT.lock`, and its own default work directory, so two simulators can run on two ports. Give MAVProxy or the runner the same port.
- `--instance N` (0 to 9) gives SITL an instance number. Instance N moves the other SITL ports, for example RC input on UDP 5501, by 10 times N. Give a second simulator on the same network its own number: the launcher holds a lock for the number (`sitl-instance-NETWORK-N.lock`) and refuses a second start with a number that is in use on its network. This option was not tested against a live SITL.
- A sweep or a test reserves its port and instance 0 before it listens (`sitl-endpoint-PORT.lock`, `docs/sweep.md`). The launcher refuses to start on a reserved port or with a reserved instance number, unless the program that holds the reservation started it. That program gives its launcher the token from its lock files in `SITL_ENDPOINT_RESERVED`; the variable alone, without the right token, admits nobody. Every launcher also holds a second lock of its instance number itself, `sitl-instance-NETWORK-N.live.lock`, and its SITL inherits it. A launcher that a holder started cannot hold the instance lock (the holder has it), so this live lock is what keeps the number taken until that SITL process is gone, also after the holder let go. A sweep or a test checks it before it reserves, and a hand start with the same number is refused while it is held.
- `--param-file FILE` adds a parameter defaults file after `copter.parm`. The sweep uses it for the wind of each run (`docs/sweep.md`).
- Without `--lua`, the launcher refuses a parameter file that switches Lua scripting on: any line that sets `SCR_ENABLE` to something other than 0, in any spelling that SITL reads. A wipe does not help here, because the `scripts` entry of an earlier Lua start stays in the work directory and its scripts would load. Use `--lua DIR` to name the scripts that you want, or remove `SCR_ENABLE` from the file.
- With `--no-wipe` and without `--lua`, the launcher refuses to start while a `scripts` entry of an earlier Lua start is in the work directory. The kept parameters could load those scripts again.

## Optional UDP output

Use `--udp-out 127.0.0.1:14551` to add SERIAL1 as `udpclient:127.0.0.1:14551`. The runner can then use `udpin:127.0.0.1:14551`.
Only 127.0.0.1 and ports 1024 to 65535 are valid. The port must differ from the SERIAL0 port. The launcher locks it like a SERIAL0 port, so it cannot be the port of another simulator or of a sweep. This option was not tested against a live SITL.

## Known limits

- SITL cannot bind TCP to 127.0.0.1. It binds TCP to all host interfaces. The script avoids TCP for this reason.
- Open port: UDP 5501 (RC input). SITL binds it on all host interfaces (0.0.0.0), also LAN and Tailscale. Only `--rcin-port` moves it.
  The script cannot close it. Rely on the firewall: before the first flight, check that `ufw` shows "default deny (incoming)".
- With the default options no TCP port is open (5760, 5762 and 5763 are not used). The distrobox container shares the host network.
- The script takes a lock (`flock`, file `$XDG_RUNTIME_DIR/sitl-up.lock`) for the whole run. A second start stops with an error.
  `SITL_LOCK_FILE` and `SITL_ENDPOINT_LOCK_FILE` add a lock file of your own. They do not replace the lock files of the port:
  the launcher always holds those too, so a sweep with the default settings still finds a simulator that was started by hand.
- The script makes relative paths in `SITL_SRC_DIR` and `--workdir` absolute before it changes directory.
- The script refuses a work directory or any lock file inside `lua/landing/`, also through a link and also when the lock folder itself points there. That folder is the owner's.
- Dependencies for MAVProxy are in `requirements-m1.lock` (hash-locked, Python 3.12, `x86_64-manylinux_2_39`, wheels only).
  Install them later in a venv with `pip install --require-hashes --only-binary :all: -r requirements-m1.lock`.
  Regenerate the lock with the command in its header.
- The tests are in `tests/test_sitl_up.py`. They use a fake source tree and do not start SITL.
- UDP 5501 is the RC input port of instance 0, whatever `--port` is. A second simulator on the same network needs `--instance N`; without it the launcher refuses the start.
- The live lock of an instance number is new. A launcher from an older checkout does not take it, and an older sweep does not check it. Do not mix old and new checkouts on one network.
