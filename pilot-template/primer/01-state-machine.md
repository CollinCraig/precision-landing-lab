# Primer 01: a mission is a state machine

This takes about 10 minutes to read once. It covers the ideas behind M1 and gives no code.

## The picture

Think of your code as a pilot who can't see the aircraft and only reads messages. The autopilot does the flying. Your code asks for things, the autopilot answers, and the answer is not the same thing as the result.

## Idea 1: a request is not a state

When your code sends a request such as "arm", the autopilot replies with a COMMAND_ACK. That ACK means "I got your request" or "I refuse it". It doesn't mean the motors are running. The state changes later, and a later HEARTBEAT is what shows it.

So there are three separate things to keep apart:

- **Request:** your command.
- **Answer:** the COMMAND_ACK. Read its `result`. Zero means ACCEPTED. For other values, look up the name in `mavlite.RESULT_NAMES`.
- **Proof:** a later message that shows the new state.

Move to the next state only once you have the proof.

## Idea 2: alive is not ready

A HEARTBEAT reports the flight mode, the armed flag and the system status. It doesn't tell you the autopilot is ready. On the platform's first SITL flight, the heartbeat showed STANDBY for about 40 seconds, and during that time the autopilot refused to arm. It was waiting for a GPS fix and for the EKF (the estimator that works out position) to start using it. Without a position estimate, GUIDED flight isn't safe, so the autopilot won't arm.

That refusal showed up in two places:

- a COMMAND_ACK whose result was not 0, and
- a STATUSTEXT line such as `Arm: Need Position Estimate`.

Working out when the autopilot is actually ready is part of your job. `hints/step-1/` helps if you get stuck.

## Idea 3: every wait has a time limit

Telemetry can stop. The autopilot can refuse a command. A state you're waiting for may never arrive. A wait with no limit just waits forever, so give each wait its own limit. The platform provides them in `budgets`, and `API.md` lists them. When a limit runs out, report a failure and name the state in the failure detail.

## Idea 4: units and thresholds

`GLOBAL_POSITION_INT.relative_alt` is the height above the home point, in millimetres. Don't test for exactly 5.0 m, because the measured height rarely matches one exact value. The climb target is 5 m. The step test counts the target as reached at 4.75 m or higher.

## The nine states

CONNECT, WAIT_READY, SET_GUIDED, ARM, TAKEOFF, CLIMB, HOLD, LAND, WAIT_DISARM.
The platform gives you this list. How each state works is up to you.

## What you see when you run

The tool logs each ACK and STATUSTEXT it receives to `mission.stderr`. In this example, the refusal reason arrives before the ACK:

    [  3.20s] [send] COMMAND_LONG 400 (1,)
    [  3.25s] [text] STATUSTEXT severity=3 text='Arm: Need Position Estimate'
    [  3.25s] [ack] COMMAND_ACK command=400 result=4 (FAILED)

The text depends on the cause. For the fault `arm_denied`, the fake autopilot says `PreArm: Compass not healthy`. When a test fails, read these lines first. `API.md` lists all the names and fault names.

## Time

Time the M1 hold with the monotonic wall clock (`time.monotonic`). The launcher sets SITL to normal speed (`--speedup 1`).
