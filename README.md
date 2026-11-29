# Precision Landing Lab

A simulated copter has to find a rooftop vertiport pad and land on it. When a landing isn't safe, it has to abort and go around instead. The lab is built around Advanced Air Mobility (AAM). So far, a scripted SITL flight has taken off to 5 m, held and landed. Rooftop-pad landings and go-arounds are still planned.

Safety rules and numbered setup and run procedures follow ASD-STE100 Simplified Technical English, because those are the steps someone follows with the simulator or hardware running.

## Where it stands

It's early. Milestone M1, the first flight, is in progress.

| Works now | Not yet |
|---|---|
| ArduPilot Copter 4.7.2 SITL builds and flies a scripted GUIDED takeoff to 5 m, hold and LAND (gate P2-a) | The owner's own mission code (`landing-pilot`) |
| Pinned SITL launcher, locked MAVProxy dependencies | Gazebo world with the camera and AprilTag pad |
| MAVLink log exporter (CRC-checked) and a three.js replay viewer | Vision-based landing, abort and go-around logic |
| Learner package: `scripts/learn init`, step tests, hints, mastery gate | Any measured landing accuracy |
| Rust run validator (`plv`) and CI | |
| Lua scripting in SITL, proven with an inert hello script (`docs/lua-scripting.md`) | The owner's Lua landing controller (`lua/landing/` is empty) |
| A 100-seed SITL sweep with wind and sensor faults, and dispersion and failure plots (`docs/sweep.md`). It flies ArduPilot's own LAND as a baseline | Any sweep result for the owner's code |

There are no landing-accuracy numbers yet. There won't be until they come from pre-registered, held-out seeds (`docs/plan/landing-lab-plan-v2.md`, section 7).

## Who wrote what

This repository is the **platform**. A team of AI agents (Claude and Codex models) builds it, and Collin Craig directs and reviews the work. Agent commits carry an agent identity such as `Landing Lab Agent (claude-sonnet-5-5)`. The agent-team log (`docs/evals/agent-team-log.md`) records selected platform tasks, who reviewed them and what the reviews found.

One caveat about older history: until 2026-11-11 (decision D-036), agent commits went out under Collin's name, so some of his commits from before that date contain agent-written changes. Since then, agents commit only under an agent identity.

Collin hasn't written his own autonomy code yet. He plans to write the mission state machine, the frame chain, the estimator and the abort logic himself, without AI-written solutions, in a separate repository, `landing-pilot`. After his code's first flight, he'll decide whether to make it public.

## Architecture

![Architecture](docs/architecture.svg)

Details: `docs/architecture.md`, `docs/pilot-interface.md`.

## Try it

You need Linux, distrobox with an Ubuntu container, and an ArduPilot Copter 4.7.2 SITL build; `docs/m1-container-setup.md` covers the setup. On Windows, WSL2 works for equipment checks only (`docs/setup-wsl.md`).

1. Start SITL under the power supervisor: `python3 -m lab.supervise -- scripts/sitl-up` (see `docs/sitl-up.md`). It starts SITL only on wall power and stops it when AC power is lost.
2. Connect MAVProxy: `mavproxy.py --master udpin:127.0.0.1:14550`.
3. Export a flight log and replay it in the viewer: see `docs/export-flight.md`.
4. Create a pilot repository for the learner exercises: `scripts/learn init` (see `docs/pilot-interface.md`).
5. Run the seeded sweep: `python3 -m lab.sweep`. Then make the plots: `python3 -m lab.sweep_plot <sweep folder>` (see `docs/sweep.md`).

## Plan and decisions

- Plan and sequence: `docs/plan/landing-lab-plan-v2.md`
- Milestones: `docs/milestones.md`
- Decision log: `docs/decisions.md`
- Upstream problems found by the lab: `docs/upstream-candidates.md`
- Open follow-ups: `docs/follow-ups.md`

## License

Apache-2.0. See `LICENSE` and `NOTICE`. Third-party material: `THIRD_PARTY.md`. ArduPilot is not included in this repository.
