"""Text checks for the learner files: role rules, exercise text, hint levels and sentence length."""
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "pilot-template"
# Platform pages with numbered setup, run and check procedures (D-047). Their prose is plain English.
STE_PAGES = ("README.md", "docs/sitl-up.md", "docs/setup-wsl.md", "docs/export-flight.md",
             "docs/learning/mastery-gate.md", "docs/lua-scripting.md", "docs/sweep.md")
# The owner's folder. No test opens, lists or checks a file in it: the walker below never enters it.
OWNER_FOLDER = ("lua", "landing")
SKIP_FOLDERS = {".git", "node_modules", "target", "local", "runs", "__pycache__"}


def markdown_pages(root=ROOT, skip=SKIP_FOLDERS, owner=OWNER_FOLDER):
    """Return every Markdown page below root, sorted, without the skipped folders.

    The walk drops the owner's folder (lua/landing) from the list of folders before it goes down, so
    that folder is never listed and no file in it is opened or checked. Its name in the listing of
    lua/ is all that the walk sees."""
    root = Path(root)
    pages = []
    for folder, names, files in os.walk(root):
        parts = Path(folder).relative_to(root).parts
        names[:] = sorted(name for name in names if name not in skip and parts + (name,) != tuple(owner))
        pages += [Path(folder) / name for name in files if name.endswith(".md")]
    return sorted(pages)


def read(path):
    return (ROOT / path).read_text()


def procedural_sentences(path, text=None):
    """Yield (line, sentence) for each sentence that STE covers (D-047): numbered steps (with their
    indented continuation lines) and the items of a "Safety" section. Prose, tables, headings and
    code blocks are plain English and are skipped."""
    in_code = in_step = in_safety = False
    text = path.read_text() if text is None else text
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if stripped.startswith("#"):
            in_safety = "safety" in stripped.lower()
            in_step = False
            continue
        if re.match(r"\d+\. ", stripped):
            in_step = True
        elif not (in_step and line.startswith((" ", "\t")) and stripped):
            in_step = False
        if not stripped or stripped.startswith("|") or not (in_step or (in_safety and stripped[:2] in ("- ", "* "))):
            continue
        stripped = re.sub(r"^([-*]|\d+\.) ", "", stripped)
        stripped = re.sub(r"`[^`]*`", "CODE", stripped)
        for sentence in re.split(r"(?<=[.!?:])\s+", stripped):
            yield number, sentence


# Review round 3, finding 1: a guide started SITL without the power supervisor (D-008, A4).
SITL_LAUNCHER = re.compile(r"(?:\./)?(?:scripts/)?sitl-up(?=\s|$)")
ENV_PREFIX = re.compile(r"""^(?:[A-Za-z_][A-Za-z0-9_]*=(?:"[^"]*"|'[^']*'|[^\s"']+)\s+)+""")
INSPECT_ONLY = {"--print", "-h", "--help"}


def command_texts(text, markdown=True):
    """Yield (line, text) for each command in a page: inline code spans and code-block lines.
    For other text (markdown=False), every line without a leading "Usage:" or "Example:" label."""
    in_code = False
    for number, line in enumerate(text.splitlines(), 1):
        if markdown and line.strip().startswith("```"):
            in_code = not in_code
            continue
        if not markdown:
            yield number, re.sub(r"^\s*(?:[Uu]sage|[Ee]xample|[Rr]un|[Ss]tart)(?: it| SITL)?:\s*", "", line)
        elif in_code:
            yield number, line
        else:
            for span in re.findall(r"`([^`]+)`", line):
                yield number, span


def unsupervised_sitl_starts(text, markdown=True):
    """Return (line, command) for each command that starts the SITL launcher directly.
    A start must go through `python3 -m lab.supervise -- scripts/sitl-up`. Only --print and --help
    may call the launcher directly: they do not start SITL. A bare `scripts/sitl-up` span counts as a start."""
    found = []
    nested = re.compile(r"\"([^\"]*)\"|'([^']*)'|\$\(([^()]*)\)")  # quoted text and $(...)
    for number, command in command_texts(text, markdown):
        # Check the command with each quoted part and $(...) replaced by one word, and each such part
        # as a command of its own (for example bash -c "...").
        parts = [nested.sub("Q", command)] + [next(g for g in m.groups() if g is not None)
                                               for m in nested.finditer(command)]
        starts = False
        for part in parts:
            for segment in re.split(r"&&|\|\||[;|()]|\bthen\b|\bdo\b", part):
                segment = ENV_PREFIX.sub("", segment.strip())
                segment = re.sub(r"^(?:exec|bash|sh|env|sudo|command|nohup|setsid)\s+(?:-c\s+)?", "", segment)
                words = segment.split()
                if words and SITL_LAUNCHER.fullmatch(words[0]) and not INSPECT_ONLY & set(words[1:]):
                    starts = True
        if starts:
            found.append((number, command.strip()))
    return found


PASSIVE = re.compile(r"\b(is|are|was|were|be|been|being) (\w+(ed|en)|refused|written|given|shown|sent|made|done|read|set)\b")


class LearnerTextTests(unittest.TestCase):
    def test_owner_writes_progress_and_tutor_only_proposes_the_help_level(self):
        agents, progress = read("pilot-template/AGENTS.md"), read("pilot-template/progress.md")
        tutor, sessions = read("docs/learning/tutor.md"), read("docs/learning/m1-sessions.md")
        self.assertIn("Never edit `mission.py`, `notes/` or `progress.md`", agents)
        self.assertIn("propose", agents)
        self.assertIn("You write the whole row", progress)
        self.assertIn("The tutor proposes the value in chat. You write it.", progress)
        self.assertIn("The tutor never edits `progress.md`", tutor)
        self.assertIn("The tutor proposes the highest help level", tutor)
        self.assertIn("The tutor proposes the help level in chat. You write it.", sessions)
        for text in (agents, progress, tutor, sessions):
            self.assertNotRegex(text, r"[Tt]he tutor (writes|adds)\b")

    def test_transfer_exercise_text_fits_the_fake(self):
        gate = read("docs/learning/mastery-gate.md")
        row = next(line for line in gate.splitlines() if line.startswith("| 3. Transfer"))
        for phrase in ("hold 8 seconds at 5 m", "the other landing request", "accepts both landing requests",
                       "takeoff height of 5 m only", "keep 5 m",
                       "fails for a 5 second hold", "fails for the old landing request"):
            self.assertIn(phrase, row)
        self.assertNotIn("second climb", row)

    def test_hint_files_are_help_level_2_everywhere(self):
        hints = sorted((TEMPLATE / "hints").glob("step-*/hint-*.md"))
        self.assertEqual(len(hints), 12)
        for hint in hints:
            text = hint.read_text()
            self.assertIn('column "Hint file"', text, hint)
            self.assertIn("All hint files are help level 2.", text, hint)
            self.assertNotRegex(text, r"[Hh]elp level [013]\b", hint)
        for path in ("pilot-template/START-HERE.md", "docs/learning/tutor.md", "docs/learning/m1-sessions.md"):
            self.assertIn("All hint files are help level 2", read(path), path)
        self.assertIn("2 = a hint file (any of the three)", read("pilot-template/progress.md"))
        self.assertIn("(1 to 3)", read("pilot-template/progress.md"))

    def test_procedures_and_safety_rules_use_short_active_sentences(self):
        """D-047: STE covers safety rules and numbered setup, run and check procedures only."""
        problems = []
        for path in sorted(TEMPLATE.rglob("*.md")) + [ROOT / page for page in STE_PAGES]:
            for number, sentence in procedural_sentences(path):
                where = f"{path.relative_to(ROOT)}:{number}"
                if len(sentence.split()) > 20:
                    problems.append(f"{where}: {len(sentence.split())} words: {sentence[:60]}")
                if PASSIVE.search(sentence):
                    problems.append(f"{where}: passive voice: {sentence[:60]}")
        self.assertEqual(problems, [])

    def test_the_api_page_names_everything_that_the_platform_gives(self):
        """API.md is a reference. A name that the platform adds must also appear on the page."""
        from lab import mavlite, learn_cli
        from lab.pilot_api import FAIL_CODES, Autopilot, Budgets
        import dataclasses
        page = (TEMPLATE / "API.md").read_text()
        names = ["ap." + name for name in vars(Autopilot) if not name.startswith("_") and callable(vars(Autopilot)[name])]
        names += ["ap.latest", "ap.acks", "ap.texts"]
        names += ["budgets." + field.name for field in dataclasses.fields(Budgets)]
        names += [f"`{code}`" for code in FAIL_CODES]
        names += [f"`{fault}`" for fault in learn_cli.FAKE_FAULTS if fault != "none"]
        names += [spec[0] for spec in mavlite.SPECS.values()]
        names += [f"`{field}`" for spec in mavlite.SPECS.values() for field in spec[2] if not field.startswith("errors_count")]
        names += ["message.type", "message.fields", "message.pretty()"]
        names += ["mavlite." + name for name in dir(mavlite) if name.startswith(("CMD_", "MODE_", "BASE_MODE", "EKF_", "RESULT_"))]
        missing = [name for name in names if name not in page]
        self.assertEqual(missing, [])
        self.assertNotIn("```", page, "The API page gives names. It shows no usage sequence or code block.")

    def test_hint_3_files_do_not_hold_name_tables(self):
        for hint in sorted((TEMPLATE / "hints").glob("step-*/hint-3.md")):
            text = hint.read_text()
            self.assertIn("API.md", text, hint)
            self.assertNotIn("| Item | Reference |", text, hint)
        self.assertIn("API.md", read("pilot-template/START-HERE.md"))
        self.assertIn("SESSION-1.md", read("pilot-template/START-HERE.md"))
        self.assertTrue((TEMPLATE / "SESSION-1.md").is_file())

    def test_no_page_names_a_missing_explainer(self):
        for path in list(TEMPLATE.rglob("*.md")) + [ROOT / "docs/learning/m1-sessions.md"]:
            self.assertNotIn("Explainer 01", path.read_text(), path)

    def test_every_sitl_start_instruction_uses_the_power_supervisor(self):
        """Every page and the launcher usage text start SITL only through lab.supervise (D-008, A4)."""
        pages = markdown_pages()
        self.assertIn(ROOT / "README.md", pages)
        self.assertIn(TEMPLATE / "SESSION-1.md", pages)
        problems = [f"{page.relative_to(ROOT)}:{line}: {command}" for page in pages
                    for line, command in unsupervised_sitl_starts(page.read_text())]
        script = (ROOT / "scripts/sitl-up").read_text()
        usage = script.split("<<USAGE", 1)[1].split("\nUSAGE", 1)[0]
        comments = "\n".join(line.lstrip("# ") for line in script.splitlines() if line.startswith("#"))
        for name, text in (("scripts/sitl-up usage", usage), ("scripts/sitl-up comments", comments)):
            problems += [f"{name}:{line}: {command}" for line, command in unsupervised_sitl_starts(text, False)]
        self.assertEqual(problems, [])
        for path in ("README.md", "pilot-template/SESSION-1.md", "docs/sitl-up.md", "docs/setup-wsl.md"):
            self.assertIn("python3 -m lab.supervise -- scripts/sitl-up", read(path), path)

    def test_the_sitl_start_check_finds_direct_starts(self):
        direct = ("Start SITL: `scripts/sitl-up`.", "`./scripts/sitl-up --no-wipe`",
                  "`SITL_BIN_SHA256=\"$(cat x)\" scripts/sitl-up`", "`cd lab && scripts/sitl-up`",
                  "`exec scripts/sitl-up --udp-out 127.0.0.1:14551`", "```sh\nA=1 B='x y' scripts/sitl-up\n```",
                  "`if true; then scripts/sitl-up; fi`", "`bash -c \"scripts/sitl-up --no-wipe\"`",
                  "`(cd lab; scripts/sitl-up)`")
        allowed = ("`python3 -m lab.supervise -- scripts/sitl-up`", "`scripts/sitl-up --print`",
                   "`scripts/sitl-up --help`", "Start SITL with scripts/sitl-up under the supervisor.",
                   "`X=\"$(cat y)\" python3 -m lab.supervise -- scripts/sitl-up --no-wipe`",
                   "`$XDG_RUNTIME_DIR/sitl-up.lock`", "`tests/test_sitl_up.py`")
        for text in direct:
            self.assertTrue(unsupervised_sitl_starts(text), text)
        for text in allowed:
            self.assertEqual(unsupervised_sitl_starts(text), [], text)
        self.assertTrue(unsupervised_sitl_starts("Usage: scripts/sitl-up [options]", markdown=False))

    def test_the_page_walk_never_enters_the_owner_folder(self):
        """The owner's folder (lua/landing) is not read: the walk yields no path in it and never lists it.
        The stand-in tree is a temporary one. The check on the real clone looks only at the paths."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for page in ("README.md", "docs/a.md", "lua/hello/README.md", "lua/landing/README.md",
                         "lua/landing/notes/deep.md", "other/lua/landing/kept.md", "runs/skipped.md"):
                (root / page).parent.mkdir(parents=True, exist_ok=True)
                (root / page).write_text("# page")
            listed, real_scandir = [], os.scandir

            def scandir(path="."):
                listed.append(Path(path))
                return real_scandir(path)

            with mock.patch("os.scandir", scandir):
                pages = markdown_pages(root)
            self.assertEqual([str(p.relative_to(root)) for p in pages],
                             ["README.md", "docs/a.md", "lua/hello/README.md", "other/lua/landing/kept.md"])
            self.assertIn(root / "lua", listed)  # the walk did run through the patched listing
            for path in listed:
                self.assertNotEqual(path.relative_to(root).parts[:2], OWNER_FOLDER, path)
        for path in markdown_pages():
            self.assertNotEqual(path.relative_to(ROOT).parts[:2], OWNER_FOLDER, path)
        for page in STE_PAGES:
            self.assertNotEqual(Path(page).parts[:2], OWNER_FOLDER, page)

    def test_these_suites_build_no_path_into_the_owner_folder(self):
        """The two suites that once read the README of the owner's folder join nothing to that folder."""
        for name in ("test_learner_text.py", "test_lua_scripting.py"):
            self.assertNotRegex(Path(__file__).with_name(name).read_text(), r"LANDING\s*/", name)

    def test_the_ste_check_covers_steps_and_safety_rules_only(self):
        long = "Start the supervisor in the first terminal and keep that terminal open while the simulator runs for the whole session today."
        page = (f"# Guide\n\n{long}\n\n1. Do one thing.\n2. {long}\n   {long}\n\n- {long}\n\n"
                f"## Safety\n\n- {long}\n\n## Notes\n\n- {long}\n")
        lines = sorted({number for number, sentence in procedural_sentences(None, page)
                        if len(sentence.split()) > 20})
        self.assertEqual(lines, [6, 7, 13])  # step 2, its continuation, the safety rule; never prose or notes

    def test_the_sentence_check_finds_long_and_passive_sentences(self):
        self.assertTrue(PASSIVE.search("A command can be refused."))
        self.assertFalse(PASSIVE.search("The autopilot can refuse a command."))


if __name__ == "__main__":
    unittest.main()
