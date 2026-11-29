# Follow-ups

Items that a review raised but that don't block a merge (D-048). They are recorded here and are not re-reviewed. Pick one up as its own task, or close it with a note.

| Date | From | Item | Status |
|---|---|---|---|
| 2026-11-29 | Landing pilot readiness, round 4 | The SITL launcher has no interlock of its own. Typed by hand, it starts SITL without the power supervisor. The docs and generated guides never say to do that, and `tests/test_learner_text.py` keeps it that way. A launcher that refuses to start outside `lab.supervise` would close the gap. | Open (scope decision for the owner) |
| 2026-11-29 | Landing pilot readiness, round 4 | No physical unplug or dock transition has been tested. Battery cases use stand-in helpers, and AC loss on real SITL was simulated. | Open |
| 2026-11-29 | Landing pilot readiness, round 4 | Local checks ran on Python 3.10 without `rustfmt` and `clippy`. Hosted CI (Python 3.12, Rust 1.75 format and lint) has not run on this branch. | Open: check on the first CI run |
