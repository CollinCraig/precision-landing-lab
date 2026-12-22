# Set up on Windows with WSL2 (Ubuntu 22.04)

Safety rules and numbered setup, run and check procedures follow ASD-STE100 Simplified Technical English (D-047). The rest is plain English.

Use this page on Windows with WSL2 and Ubuntu 22.04. The main setup (`docs/m1-container-setup.md`) uses a pinned distrobox container on Linux. This page uses no container.

**Scope.** A native WSL run is an **equipment check**. It does not give v1 provenance: run format v1 needs a container image pinned by digest (`docs/run-format-m1.md`), and the SITL binary here has a local hash, not the pinned hash. The runner records the run as an equipment check, and `plv` refuses it as M1 evidence (D-046). Do not publish it as evidence. Acceptance runs use the pinned container (`docs/m1-container-setup.md`).

This procedure was tested on 2026-11-29 with a new clone of the platform, a new ArduPilot clone and a new package folder. The Ubuntu packages and the ArduPilot prerequisites were already on that computer, so steps 0 and the prerequisite step in section 2 were not tested from a clean system. Versions: Git 2.34.1, Python 3.10.12, rustc 1.75.0 and Node 22.16.0.

## 0. Install the tools (once)

These steps need `sudo`. Get approval before you change the system.

1. Install the Ubuntu packages: `sudo apt install git python3-pip rustc cargo`. On Ubuntu 22.04 the `rustc` package is 1.75, the minimum version of the validator.
2. Install Node 22 or later from nodejs.org. The Ubuntu `nodejs` package is version 12. It cannot run the viewer tests.
3. Keep the Windows interop of WSL on (the default). The power guard calls `powershell.exe` (section 4).

## 1. Get the platform

```sh
git clone https://github.com/CollinCraig/precision-landing-lab.git ~/precision-landing-lab
cd ~/precision-landing-lab
cargo build --locked --manifest-path validator/Cargo.toml
```

All later commands start in `~/precision-landing-lab`.

**A checkout from before `.gitattributes`.** Every text file now has LF line endings, on Windows too. A checkout that Git for Windows made earlier keeps its CRLF files, and then `lab.sweep` refuses its default suite and the scripts do not start. A new clone is the simplest fix. To convert the checkout in place, commit or stash your changes first, because the second command discards them:

```sh
git read-tree --empty
git reset --hard
```

`git checkout -- .` is not enough: Git sees no change in those files and leaves them as they are.

## 2. Build the SITL binary

```sh
git clone --depth 1 --branch Copter-4.7.2 --recurse-submodules --shallow-submodules \
    https://github.com/ArduPilot/ardupilot.git ~/src/ardupilot
cd ~/src/ardupilot
git rev-parse HEAD        # must show fb773567896014da007bca58358704d4a0d8516f
Tools/environment_install/install-prereqs-ubuntu.sh   # once; it uses sudo: get approval first
. ~/.profile              # the prerequisite script adds the build tools to this file
./waf configure --board sitl
./waf copter
cd ~/precision-landing-lab
mkdir -p local
sha256sum ~/src/ardupilot/build/sitl/bin/arducopter | cut -d' ' -f1 > local/sitl-bin.sha256
cat local/sitl-bin.sha256
```

The build took 130 s with 8 jobs. The `local/` folder is not in Git.

The pin in the SITL launcher script is the hash from the first build computer. A different compiler or build folder gives a different hash: two WSL builds on the same computer, in two folders, gave two hashes. Hash each build again. `SITL_BIN_SHA256` is a test override (`docs/sitl-up.md`). This page uses it only for equipment checks, and records the local hash in the run manifest (section 6).

## 3. Install MAVProxy and pymavlink

`requirements-m1.lock` is for Python 3.12. Ubuntu 22.04 has Python 3.10, so the lock does not install here. WSL Ubuntu often has no `python3-venv`. Install the two pinned packages into a private folder. This changes no system file and no user site.

```sh
python3 -m pip install --target ~/m1-pkgs mavproxy==1.8.75 pymavlink==2.4.50
PYTHONPATH=~/m1-pkgs python3 -c "import pymavlink; print(pymavlink.__file__)"   # must show ~/m1-pkgs
```

MAVProxy 1.8.75 and pymavlink 2.4.50 are the versions in the lock file. pip resolves their other dependencies separately, and it does not check hashes. Give `PYTHONPATH=~/m1-pkgs` to every command that uses MAVLink: MAVProxy, `scripts/learn listen` and the runner.

## 4. Check the power guard

The runner refuses to start without wall power (D-008). WSL shows no power supply in `/sys/class/power_supply`, and it hides a laptop battery. Under WSL the guard reads the Windows host power (`GetSystemPowerStatus`) instead:

- A desktop with no battery, or a laptop on its adapter: the guard accepts the run.
- A laptop on battery: the guard refuses the run.
- Unknown power, or no reading: the guard refuses the run. There is no bypass.
- The guard accepts a start only after 3 consecutive AC-online readings over 1 s or more (first to last reading). It asks for the next reading 0.5 s after it accepted the previous one. The guard counts a reading only when it accepts it within 2 s of its request.
- After one offline, unknown, late or missing reading, the guard refuses until you start again. A later online reading does not cancel it.
- When you unplug during a run, the runner stops the pilot. The result code is `ac_lost`. Before the first telemetry record, the code is `runner_error`, and the detail contains `ac_lost`.
- The SITL launcher has no power check of its own. Always start it as `python3 -m lab.supervise -- scripts/sitl-up` (section 6). The supervisor stops SITL when the power check fails.

Do this check first:

```sh
python3 -m lab.power      # must show "AC online (Windows host: AC online, ...)" and exit 0
```

## 5. Run the platform checks

```sh
PLV="$PWD/validator/target/debug/plv" python3 -m unittest tests.test_runner tests.test_sitl_up \
    tests.test_export_tlog tests.test_m1_infrastructure tests.test_pilot_api tests.test_learn_cli \
    tests.test_step_checks tests.test_learner_text tests.test_sweep tests.test_sweep_plot tests.test_lua_scripting
python3 -m unittest discover -s tests -p test_power.py
node --test viewer/tests/*.test.js
cargo test --locked --manifest-path validator/Cargo.toml
```

`cargo fmt` and `cargo clippy` need `rustup` components. The Ubuntu `rustc` package does not include them. CI runs them.

## 6. Run a pilot in SITL (equipment check)

Make the pilot folder once: `scripts/learn init` (it creates `~/Projects/landing-pilot`).

**Terminal A** (keep it open; stop SITL with Ctrl-C at the end):

```sh
cd ~/precision-landing-lab
SITL_BIN_SHA256="$(cat local/sitl-bin.sha256)" python3 -m lab.supervise -- scripts/sitl-up
```

- The supervisor starts SITL only after the power check passes. It checks power every 0.1 s.
- On AC loss, unknown power or a lost reading, it stops the SITL process group and exits with status 4. This also applies during a manual MAVProxy flight.
- Ctrl-C or closing the terminal stops the SITL process group. A second Ctrl-C does not interrupt the stop.
- If the supervisor itself is killed (`kill -9`), SITL can keep running. The supervisor printed `started process group <ID>` at the start. Check that group first: `pgrep -a -g <ID>`. Stop it with `kill -- -<ID>` only when the list shows the `arducopter` process of this run. When the list is empty, SITL has stopped: do not send a signal (the number can belong to a new process later).
- The warning line about `SITL_BIN_SHA256` is correct: the local hash differs from the pin. The commit check and the source checks stay on.

**Terminal B**, optional manual flight with MAVProxy:

```sh
PYTHONPATH=~/m1-pkgs python3 ~/m1-pkgs/bin/mavproxy.py --master=udpin:127.0.0.1:14550
```

MAVProxy and the runner both listen on UDP 14550. Stop MAVProxy (`exit`) before you start the runner.

**Terminal B**, the runner:

```sh
cd ~/precision-landing-lab
RUN_ID="wsl-check-$(date +%Y%m%d-%H%M%S)"
PYTHONPATH=~/m1-pkgs python3 -m lab.run --pilot "$HOME/Projects/landing-pilot" --profile sitl \
    --runs "$HOME/lab-runs" --run-id "$RUN_ID" --seed 1 --scenario m1-sitl --mode offline \
    --input-source runner --input-source autopilot \
    --ardupilot-version "Copter-4.7.2 fb77356 local-build sha256:$(cat local/sitl-bin.sha256)" \
    --equipment-check --timeout 240
validator/target/debug/plv check "$HOME/lab-runs/$RUN_ID"
```

- The run ID must be new. The runner never changes an existing run folder.
- A native run has no container image, so no digest exists. `--equipment-check` records `"container": null` and the host `equipment-check` in `manifest.json`. A copied run folder keeps this label.
- The runner refuses a digest of zeros. Do not invent a digest.
- `plv` checks the run, then reports `INVALID: equipment check ...` and exits 3. This is correct: an equipment check is never M1 evidence. The end of the line shows the reported outcome.
- The ArduPilot version records the local binary hash.
- With the starter pilot, the run ends with `NotImplementedError: STEP 1` before the first telemetry record. The result code is then `runner_error`, and the detail starts with `Before telemetry: mission_exception`. `plv` shows `reported: runner_error`. This is correct until you write step 1.

## Network

- SITL binds UDP 5501 (RC input) on all interfaces of the WSL virtual machine. With the default WSL network mode (NAT), the LAN cannot reach it.
- If `.wslconfig` sets `networkingMode=mirrored`, the port is on the Windows interfaces. Then check the Windows firewall before a flight.
