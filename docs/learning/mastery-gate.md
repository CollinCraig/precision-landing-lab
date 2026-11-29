# Mastery gate (M1)

Safety rules and numbered setup, run and check procedures follow ASD-STE100 Simplified Technical English (D-047). The rest is plain English.

Passing tests doesn't prove you understand the code, and with a tutor agent around, tests alone can't show it (review A-06). So M1 ends with a short gate in five parts, 45 minutes at most. Do it after your code's first SITL flight (session 6).

## What "explain each state transition" means

For each of the nine transitions you explain five facts. You write them in `notes/m1.md` in your own words.

1. The request: which command or mode request leaves the state.
2. The proof: which message and which field show that the new state is true.
3. The difference: why the ACK alone is not the proof.
4. The limit: the time limit for the wait and the reason for its size.
5. The failure: which failure code you report when the limit ends, and what the detail says.

Two transitions need more:

- WAIT_READY: explain why a STANDBY heartbeat is not enough. Name the facts that the real autopilot needed.
- HOLD: explain which clock you use and what you do when telemetry stops.

## The five parts

| Part | What you do | Pass rule |
|---|---|---|
| 1. Explain-back | Fill in `notes/m1.md`: the state diagram and the transition table. No agent edits it. | You fill in all rows with your own words. The checker finds no row that only repeats the hints. |
| 2. Predict, then run | The checker sets two faults in the fake. Before the run, you write which state fails and which failure code you report. | At least one of two predictions is exact. For the other, you explain the difference. |
| 3. Transfer | One change with no tests and no hints: "hold 8 seconds at 5 m, then land with the other landing request". You write the change and one test for it. The fake autopilot accepts both landing requests. It records `reached_at` and `land_at`. It accepts a takeoff height of 5 m only, so keep 5 m. | The change works on the fake. Your test fails for a 5 second hold. Your test also fails for the old landing request. |
| 4. Cold recall | One week later you answer three questions without your code open. | Two of three answers are correct. |
| 5. Help record | `progress.md` shows the columns "Hint file" (0 to 3) and "Help level" (0 to 3) for each step. All hint files are help level 2. | The record is complete. The level is information. It is not a grade. |

## Who checks

- Collin is the author of all written answers.
- The checker is a tutor agent that did not write the starter code and the hints. A fresh agent session is enough.
- The checker follows `docs/learning/tutor.md`. It asks the questions in the table. It writes down the result only: pass or not yet, and the help levels. It does not correct the notes.
- Collin decides when to try again. "Not yet" has no penalty. The checker names the one part to repeat.
- A "not yet" in part 4 uses the same questions with different numbers after one more week.

The result goes in `progress.md` and in the milestone report. The report states the ratio of owner steps finished to agent lines merged (review A-12).

## Cold recall questions (part 4)

Use three of these. The checker changes the numbers.

1. Your code sends an arm command. The ACK result is 4. What do you see next? What does your code do?
2. The heartbeat says STANDBY. Why can the autopilot still refuse to arm?
3. Telemetry stops for 3 seconds in HOLD. What happens in your code? Why?
4. Why does each state have its own time limit?
5. Why do you test the height with a band and not with exactly 5.0 m?
