# Agent instructions

These rules apply to every AI agent that works in this repository.

## Writing (D-047)

Use **ASD-STE100 Simplified Technical English** only for safety rules and numbered hardware and run
procedures: the power and run guards, setup and run steps, and checklists. In those texts:

- Use a maximum of 20 words in a procedural sentence.
- Write one instruction in each sentence. Use the imperative for steps.
- Use the active voice. Use only simple tenses: present, past and future.
- Use words that have one meaning. Do not use idioms or slang.
- You can use technical names, for example MAVLink, GUIDED and NED.

Write everything else in clear, natural English, the way you would explain it to a colleague: chat
replies and reports to the owner, teaching notes (primers, hints, tutor replies, the roadmap), the
README and demo pages, research notes and the decision log. Keep it short and concrete. Skip filler
and hype, and say plainly what works and what doesn't.

`tests/test_learner_text.py` checks the STE sentence rules on numbered steps and Safety sections.
Do not put absolute home paths, usernames, hostnames or emails in tracked files.

## Review loops (D-048)

- Plan for two review rounds. Three is the hard cap; only security or data-loss work may go to five.
- Open a new round only for a blocker: a correctness, safety, security or data-loss defect, or a missed requirement.
- Nits never reopen review. Once the blocking fixes land, write the remaining nits in `docs/follow-ups.md` and close the review. Nobody re-reviews them.
- At the cap, a remaining blocker gets one confirm-only check of that blocker. It is not a new open review.

## Commit authorship (D-036)

- Agents commit with an agent identity, never as the owner. Use `git -c user.name="Landing Lab Agent (<model>)" -c user.email="agent-<model>@noreply.invalid" commit ...`.
- The owner's own commits use his identity and get no co-author line.

## Context rules (prevent compaction loops)

- Read project docs ONCE at the start. Use `grep` or `sed` ranges for the rows you need. Don't `cat` whole large files.
- After a context compaction, don't re-read the docs. Continue from your own notes file.
- Write findings or progress to a file AS YOU GO (for example after each area). Don't keep them only in context.
- Read code in slices of 150 lines or fewer, and only where you need them.
- If you have compacted TWICE in one task, stop exploring: write the result you have, mark what is unfinished, and finish.
- Keep each task to one area. Split large reviews into several tasks.

## Project rules

- Read `docs/charter.md` and `docs/decisions.md` before you start work.
- Do not write solutions for the owner's learning pieces. See the "Collin" items in `docs/architecture.md`.
- When the owner asks for help with his pieces, follow `docs/learning/tutor.md`.
- Do not push, publish, install on the host or change system settings without the owner's approval.
- Keep raw host data in `local/`. Do not commit it.
