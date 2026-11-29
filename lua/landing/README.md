# Collin's landing controller goes here

This folder is for the Lua landing controller that Collin writes by hand. It is empty on purpose.

- No agent writes, edits, completes or "fixes" a script in this folder. That includes starter code, templates and worked examples of a landing. `tests/test_lua_scripting.py` fails if the platform tracks anything here except this page.
- Git ignores every other file in this folder. Collin's controller belongs to his own repository (`landing-pilot`, D-038). A copy or a link that he puts here to test it never gets committed to the platform.
- When Collin asks for help with his script, agents follow `docs/learning/tutor.md`: questions and pointers, not code.

## How to drop a script in

1. Write the script yourself, for example `my-landing.lua`, in your `landing-pilot` repository.
2. Copy it into this folder, or make a link: `ln -s ~/Projects/landing-pilot/my-landing.lua lua/landing/`.
3. Fly it once by hand first. Follow "Run your own script" in `docs/lua-scripting.md`.
4. Measure it over the 100 seeds: `python3 -m lab.sweep --lua lua/landing`.
5. Plot the result: `python3 -m lab.sweep_plot <sweep folder>`.

You can also point the tools at any other folder: `--lua ~/Projects/landing-pilot/lua` works the same way. SITL loads every `.lua` file in the folder it gets, so keep only the scripts that should run.

## What the platform gives your script

- A simulator that loads it at boot, with scripting switched on and a 300 kB heap (`sitl/lua-scripting.parm`).
- In a sweep: the vehicle takes off to 10 m and holds for 3 s under ArduPilot's own AUTO mission. The last mission item is ArduPilot's LAND at the pad. What your script does from the hold onward, and how it takes over, is your design.
- The pad position: `SCR_USER1` is the pad's distance north of home in metres, and `SCR_USER2` is its distance east. This is simulator truth (the camera comes later, in M2).
- A way to declare an abort: send a text message that starts with `PLL-ABORT`. The sweep then counts the run as an abort and not as a failed landing.
- Scoring that does not trust your script: the touchdown point comes from simulator truth.

These three conventions (the mission hand-over, `SCR_USER1`/`SCR_USER2` and `PLL-ABORT`) are proposals (D-050). Change them if they don't fit the controller you want to write.

## Where to look things up

- `docs/lua-api-cheatsheet.md`: the ArduPilot Lua calls you are most likely to need, with units and traps. It is a reference, not a controller.
- `docs/lua-scripting.md`: how scripts load, the hello test card and how to read script errors.
- `lua/hello/hello.lua`: an inert script that only prints a message. It shows that scripting works, nothing else.
- `docs/sweep.md`: what the sweep varies, how it scores and what the plots mean.
