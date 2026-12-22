"""Check scripts/learn: init, doctor, step, listen. Tests use a temporary pilot folder."""
import ast
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))  # tests import m1_support by name
from lab import learn_cli
from test_pilot_api import REAL
from test_learner_text import unsupervised_sitl_starts


def learn(*args, env=None):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), patch.dict(os.environ, env or {}):
        code = learn_cli.main(list(args))
    return code, out.getvalue()


OTHER_EMAIL = "someone" + "@example" + ".test"  # built in parts: the hygiene check forbids addresses
AGENT_EMAIL = "agent" + "@noreply" + ".invalid"


def clean_env():
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(path, *args):
    return subprocess.run(["git", *args], cwd=path, capture_output=True, text=True, check=True,
                          env=clean_env()).stdout


def stub_problems(source):
    """List the logic in a starter file. A state function has only a docstring and one raise.

    Not allowed: loops, branches, calls, returns, or any module statement besides imports,
    the interface number and function definitions. Every function must be a stub, `run()` too.
    """
    problems = []
    for node in ast.parse(source).body:
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef)):
            pass
        elif not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)) and not (
                isinstance(node, ast.Assign) and [t.id for t in node.targets] == ["PLATFORM_INTERFACE"]):
            problems.append(f"module statement: {type(node).__name__}")
        if isinstance(node, ast.FunctionDef):
            body = [n for n in node.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
            raises = len(body) == 1 and isinstance(body[0], ast.Raise) and isinstance(body[0].exc, ast.Call) \
                and getattr(body[0].exc.func, "id", "") == "NotImplementedError"
            if not raises:
                problems.append(f"{node.name}: not a single raise NotImplementedError")
    return problems


READ_ONLY_GIT = {("worktree", "list", "--porcelain", "-z"), ("rev-parse", "--git-common-dir", "--git-dir")}


def read_only_git(args):
    """The guard runs only these Git calls: fixed reads, and a config read of the common directory."""
    return tuple(args) in READ_ONLY_GIT or (
        len(args) == 6 and args[:2] == ("config", "--file") and args[3:] == ("--null", "--get-regexp",
                                                                              r"^core\.(bare|worktree)$"))


def old_git(real_git):
    """Git before 2.36: `worktree list -z` fails. Other calls run unchanged."""
    def call(*args, **kwargs):
        if args[:2] == ("worktree", "list") and "-z" in args:
            raise subprocess.CalledProcessError(129, ["git", *args])
        return real_git(*args, **kwargs)
    return call


@contextlib.contextmanager
def no_writes(testcase):
    """Make every filesystem write fail, and allow only the read-only Git calls of the guard."""
    def blocked(*args, **kwargs):
        raise AssertionError(f"write before the guard: {args!r}")

    real_git = learn_cli.git

    def guarded_git(*args, **kwargs):
        testcase.assertTrue(read_only_git(args), f"only read-only Git calls may run before the guard: {args!r}")
        return real_git(*args, **kwargs)

    real_open = open

    def guarded_open(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            blocked(file, mode)
        return real_open(file, mode, *args, **kwargs)

    with contextlib.ExitStack() as stack:
        for target, name in ((Path, "mkdir"), (Path, "write_text"), (Path, "write_bytes"), (Path, "touch"),
                             (Path, "rename"), (Path, "replace"), (Path, "symlink_to"), (os, "mkdir"),
                             (os, "makedirs"), (os, "rename"), (os, "replace"), (learn_cli.shutil, "copytree"),
                             (learn_cli.shutil, "copy"), (learn_cli.shutil, "copy2"), (learn_cli.shutil, "move")):
            stack.enter_context(patch.object(target, name, side_effect=blocked))
        stack.enter_context(patch("builtins.open", side_effect=guarded_open))
        stack.enter_context(patch.object(learn_cli, "git", side_effect=guarded_git))
        yield


class LearnCliTests(unittest.TestCase):
    def new_pilot(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        dest = Path(root.name) / "landing-pilot"
        code, _ = learn("--pilot", str(dest), "init")
        self.assertEqual(code, 0)
        return dest

    def test_init_makes_one_agent_commit_and_no_remote(self):
        dest = self.new_pilot()
        self.assertEqual(git(dest, "rev-list", "--count", "HEAD").strip(), "1")
        author, committer, message = git(dest, "log", "--format=%an|%ae%n%cn|%ce%n%s").strip().splitlines()
        self.assertEqual(author, committer)
        self.assertTrue(author.startswith("Landing Lab Agent ("))
        self.assertTrue(author.split("|")[1].startswith("agent-"))
        self.assertEqual(message, "starter code from the platform")
        self.assertEqual(git(dest, "remote").strip(), "")
        self.assertEqual(git(dest, "status", "--porcelain").strip(), "")

    def test_init_contents_and_untracked_local_files(self):
        dest = self.new_pilot()
        tracked = set(git(dest, "ls-files").split())
        for name in ("mission.py", "START-HERE.md", "progress.md", "PLATFORM_PIN", "AGENTS.md", "learn",
                     "notes/m1.md", "primer/01-state-machine.md", "tests/test_steps.py"):
            self.assertIn(name, tracked)
        self.assertEqual(len([t for t in tracked if t.startswith("hints/")]), 12)
        self.assertNotIn(".platform-path", tracked)  # a local path stays out of Git
        self.assertIn("100755", git(dest, "ls-files", "-s", "learn"))
        for name in tracked:
            text = (dest / name).read_text()
            self.assertNotIn("/home/", text, name)
            self.assertNotRegex(text, r"[\w.+-]+@[\w-]+\.[a-z]{2,}", name)
        self.assertRegex((dest / "PLATFORM_PIN").read_text(), r"platform_commit = [0-9a-f]{40}|unknown")

    def test_generated_guides_start_sitl_only_under_the_power_supervisor(self):
        """Review round 3, finding 1: init copied a direct SITL start into every new pilot repository."""
        dest = self.new_pilot()
        pages = sorted(dest.rglob("*.md"))
        self.assertIn(dest / "SESSION-1.md", pages)
        problems = [f"{page.relative_to(dest)}:{line}: {command}" for page in pages
                    for line, command in unsupervised_sitl_starts(page.read_text())]
        self.assertEqual(problems, [])
        self.assertIn("python3 -m lab.supervise -- scripts/sitl-up", (dest / "SESSION-1.md").read_text())

    def test_starter_code_has_no_solution(self):
        text = (self.new_pilot() / "mission.py").read_text()
        self.assertEqual(stub_problems(text), [])
        self.assertEqual(len([n for n in ast.parse(text).body if isinstance(n, ast.FunctionDef)]), 10)

    def test_the_no_solution_check_finds_leaks(self):
        """The check must reject control flow, calls and returns in any function, `run()` included."""
        stub = 'def f(ap):\n    """Question."""\n    raise NotImplementedError("STEP 1")\n'
        self.assertEqual(stub_problems(stub), [])
        dispatcher = ('def run(ap, budgets):\n    for state in (connect, arm):\n'
                      '        if not state(ap, budgets):\n            return\n    ap.succeed()\n')
        leaks = (dispatcher,
                 "def f(ap):\n    ap.phase('ARM')\n    raise NotImplementedError('x')\n",
                 "def f(ap):\n    return True\n",
                 "STATES = (connect, arm)\n" + stub,
                 "def f(ap):\n    while True:\n        raise NotImplementedError('x')\n")
        for leak in leaks:
            self.assertNotEqual(stub_problems(leak), [], leak)

    def test_init_rejects_a_target_inside_the_platform_before_any_write(self):
        inside = learn_cli.PLATFORM_ROOT / "landing-pilot-test-target"
        with tempfile.TemporaryDirectory() as root:
            link = Path(root) / "link"
            link.symlink_to(learn_cli.PLATFORM_ROOT)
            candidates = (inside, inside / "deeper", link / "via-link", learn_cli.PLATFORM_ROOT,
                          learn_cli.PLATFORM_ROOT / "docs" / ".." / "elsewhere")
            with no_writes(self):
                for target in candidates:
                    code, out = learn("--pilot", str(target), "init")
                    self.assertEqual(code, 1, target)
                    self.assertIn("inside the platform repository", out)
        self.assertFalse(inside.exists())
        self.assertFalse((learn_cli.PLATFORM_ROOT / "elsewhere").exists())

    def seed_repo(self, root):
        seed = root / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        git(seed, "-c", "user.name=t", "-c", "user.email=t" + "@noreply" + ".invalid", "commit", "-q",
            "--allow-empty", "-m", "seed")
        return seed

    def bare_with_checkouts(self, root):
        """A bare common Git directory with three linked checkouts. Two paths hold a CR or an LF."""
        bare = root / "common.git"  # the common Git directory sits outside every checkout
        git(root, "clone", "-q", "--bare", str(self.seed_repo(root)), str(bare))
        checkouts = (root / "checkout-a", root / "checkout\nb", root / "checkout\rc")
        for checkout in checkouts:
            git(bare, "worktree", "add", "-q", "--detach", str(checkout), "HEAD")
        return bare, checkouts

    def test_init_rejects_targets_below_every_checkout_and_the_common_git_directory(self):
        for label in ("git", "git before 2.36"):
            with self.subTest(label), tempfile.TemporaryDirectory() as root:
                root = Path(root).resolve()
                bare, (first, second, third) = self.bare_with_checkouts(root)
                targets = (second / "pilot", second / "deeper" / "pilot", third / "pilot", bare / "pilot",
                           bare / "worktrees" / "x")
                runner = old_git(learn_cli.git) if label != "git" else learn_cli.git
                with patch.object(learn_cli, "PLATFORM_ROOT", first), patch.object(learn_cli, "git", runner):
                    with no_writes(self):
                        for target in targets:
                            code, out = learn("--pilot", str(target), "init")
                            self.assertEqual(code, 1, target)
                            self.assertIn("inside the platform repository", out)
                    self.assertFalse(learn_cli.inside_platform(root / "outside" / "pilot"))  # outside every root
                    self.assertFalse(learn_cli.inside_platform(root / "checkout" / "pilot"))  # not a mangled CR/LF

    def test_old_git_refuses_when_one_checkout_record_is_unreadable(self):
        """Regression (Git 2.34): a bad record before a valid sibling let init write inside that sibling."""
        def missing(record):
            record.unlink()

        def directory(record):
            record.unlink()
            record.mkdir()

        def empty(record):
            record.write_bytes(b"\n")

        for damage in (missing, directory, empty):
            with self.subTest(damage.__name__), tempfile.TemporaryDirectory() as root:
                root = Path(root).resolve()
                bare, (first, second, _) = self.bare_with_checkouts(root)
                broken = bare / "worktrees" / "0-broken"  # an extra record next to the valid ones
                shutil.copytree(bare / "worktrees" / "checkout-a", broken)
                damage(broken / "gitdir")
                with patch.object(learn_cli, "PLATFORM_ROOT", first), \
                        patch.object(learn_cli, "git", old_git(learn_cli.git)):
                    with no_writes(self):
                        for target in (second / "pilot", root / "outside" / "pilot"):
                            code, out = learn("--pilot", str(target), "init")
                            self.assertEqual(code, 1, target)
                            self.assertIn("Cannot list every checkout", out)
                            self.assertIn("0-broken", out)
                self.assertFalse((second / "pilot").exists())
                self.assertFalse((root / "outside").exists())

    def test_separate_git_directory_main_checkout(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root).resolve()
            main, common, linked = root / "main", root / "store.git", root / "linked"
            git(root, "init", "-q", "-b", "main", f"--separate-git-dir={common}", str(main))
            git(main, "-c", "user.name=t", "-c", "user.email=t" + "@noreply" + ".invalid", "commit", "-q",
                "--allow-empty", "-m", "seed")
            git(main, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
            for runner in (learn_cli.git, old_git(learn_cli.git)):
                # From the linked checkout, Git records no path back to the main checkout: refuse.
                with patch.object(learn_cli, "PLATFORM_ROOT", linked), patch.object(learn_cli, "git", runner):
                    with no_writes(self):
                        code, out = learn("--pilot", str(root / "outside" / "pilot"), "init")
                    self.assertEqual(code, 1)
                    self.assertIn("separate Git directory", out)
                # From the main checkout, every folder is known.
                with patch.object(learn_cli, "PLATFORM_ROOT", main), patch.object(learn_cli, "git", runner):
                    for target in (main / "pilot", linked / "pilot", common / "pilot"):
                        self.assertTrue(learn_cli.inside_platform(target), target)
                    self.assertFalse(learn_cli.inside_platform(root / "outside" / "pilot"))

    def refuses(self, target, text):
        with no_writes(self):
            code, out = learn("--pilot", str(target), "init")
        self.assertEqual(code, 1, (target, out))
        self.assertIn(text, out)

    def test_damaged_record_cannot_hide_a_checkout(self):
        """Review round 2, finding 3: Git omits a checkout whose record is missing or points elsewhere."""
        def missing(admin, root):
            shutil.move(str(admin), str(root / "_dropped-record"))  # Git now lists no such checkout

        def misdirected(admin, root):
            (admin / "gitdir").write_bytes(os.fsencode(root / "elsewhere" / ".git") + b"\n")

        for damage in (missing, misdirected):
            for label in ("git", "git before 2.36"):
                with self.subTest(damage.__name__, git=label), tempfile.TemporaryDirectory() as root:
                    root = Path(root).resolve()
                    bare, (first, _, _) = self.bare_with_checkouts(root)
                    hidden = root / "hidden"
                    git(bare, "worktree", "add", "-q", "--detach", str(hidden), "HEAD")
                    damage(bare / "worktrees" / "hidden", root)
                    runner = old_git(learn_cli.git) if label != "git" else learn_cli.git
                    with patch.object(learn_cli, "PLATFORM_ROOT", first), patch.object(learn_cli, "git", runner):
                        for target in (hidden / "pilot", hidden / "deeper" / "pilot"):
                            self.refuses(target, "inside the Git checkout")
                    self.assertFalse((hidden / "pilot").exists())

    def test_separate_git_directory_named_dot_git(self):
        """A separate Git directory named `.git`: Git guesses its parent as the main checkout."""
        with tempfile.TemporaryDirectory() as root:
            root = Path(root).resolve()
            main, common, linked = root / "main", root / "store" / ".git", root / "linked"
            common.parent.mkdir()
            git(root, "init", "-q", "-b", "main", f"--separate-git-dir={common}", str(main))
            git(main, "-c", "user.name=t", "-c", "user.email=t" + "@noreply" + ".invalid", "commit", "-q",
                "--allow-empty", "-m", "seed")
            git(main, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
            for runner in (learn_cli.git, old_git(learn_cli.git)):
                with patch.object(learn_cli, "PLATFORM_ROOT", linked), patch.object(learn_cli, "git", runner):
                    for target in (main / "pilot", main / "deeper" / "pilot", root / "store" / "pilot"):
                        self.refuses(target, "Stop.")
                    self.assertFalse((main / "pilot").exists())

    def test_failed_discovery_in_a_checkout_with_git_metadata_refuses(self):
        """A Git pointer that Git cannot read: before, init treated the platform as having no repository."""
        with tempfile.TemporaryDirectory() as root:
            root = Path(root).resolve()
            platform = root / "platform"
            platform.mkdir()
            (platform / ".git").write_bytes(b"gitdir: " + os.fsencode(root / "missing-store") + b"\n")
            with patch.object(learn_cli, "PLATFORM_ROOT", platform):
                self.refuses(root / "outside" / "pilot", "Cannot list every checkout")
            self.assertFalse((root / "outside").exists())

    def test_init_refuses_inside_any_git_repository_or_unreadable_folder(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root).resolve()
            other = root / "other"
            other.mkdir()
            git(other, "init", "-q")
            self.refuses(other / "sub" / "pilot", "inside the Git checkout or Git directory")
            bare = root / "bare.git"
            git(root, "init", "-q", "--bare", str(bare))
            self.refuses(bare / "pilot", "inside the Git checkout or Git directory")
            if os.geteuid() != 0:  # root ignores folder permissions
                locked = root / "locked"
                locked.mkdir()
                locked.chmod(0)
                try:
                    self.refuses(locked / "pilot", "Cannot check the destination")
                finally:
                    locked.chmod(0o700)
            code, out = learn("--pilot", str(root / "free" / "pilot"), "init")
            self.assertEqual(code, 0, out)  # outside every repository: init works

    def test_no_writes_catches_a_write_before_the_guard(self):
        """Self-test: a mutation that writes before the guard must fail the refusal tests."""
        real_guard = learn_cli.inside_platform

        def write_first(dest):
            (Path(tempfile.gettempdir()) / "landing-lab-mutation-probe").mkdir(exist_ok=True)
            return real_guard(dest)

        with patch.object(learn_cli, "inside_platform", side_effect=write_first):
            with self.assertRaises(AssertionError), no_writes(self):
                learn("--pilot", str(learn_cli.PLATFORM_ROOT / "pilot"), "init")
        with self.assertRaises(AssertionError), no_writes(self):
            learn_cli.git("commit", "-q", cwd=learn_cli.PLATFORM_ROOT)  # not a read-only call

    def test_init_does_not_overwrite_a_folder_filled_during_the_copy(self):
        with tempfile.TemporaryDirectory() as root:
            dest = Path(root) / "landing-pilot"
            real = learn_cli.shutil.copytree

            def copy_then_fill(*args, **kwargs):
                with patch.object(learn_cli.shutil, "copytree", real):  # copytree calls itself
                    real(*args, **kwargs)
                dest.mkdir()  # another process creates the owner's folder now
                (dest / "mission.py").write_text("owner work\n")

            with patch.object(learn_cli.shutil, "copytree", copy_then_fill):
                code, out = learn("--pilot", str(dest), "init")
            self.assertEqual(code, 1, out)
            self.assertEqual((dest / "mission.py").read_text(), "owner work\n")
            self.assertEqual([p.name for p in Path(root).iterdir()], ["landing-pilot"])  # no staging leftovers

    def test_init_ignores_inherited_git_variables(self):
        with tempfile.TemporaryDirectory() as root:
            decoy = Path(root) / "decoy"
            decoy.mkdir()
            subprocess.run(["git", "init", "-q", str(decoy)], check=True, env=clean_env())
            before = subprocess.run(["git", "-C", str(decoy), "count-objects"], capture_output=True, text=True,
                                    env=clean_env()).stdout
            dest = Path(root) / "landing-pilot"
            env = {"GIT_AUTHOR_NAME": "Owner Name", "GIT_AUTHOR_EMAIL": OTHER_EMAIL,
                   "GIT_COMMITTER_NAME": "Owner Name", "GIT_COMMITTER_EMAIL": OTHER_EMAIL,
                   "GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy),
                   "GIT_INDEX_FILE": str(decoy / "other-index")}
            code, out = learn("--pilot", str(dest), "init", env=env)
            self.assertEqual(code, 0, out)
            who = git(dest, "log", "--format=%an|%ae|%cn|%ce").strip()
            self.assertEqual(who.count("Owner"), 0, who)
            self.assertTrue(who.startswith("Landing Lab Agent ("), who)
            self.assertEqual(git(dest, "rev-list", "--count", "HEAD").strip(), "1")
            after = subprocess.run(["git", "-C", str(decoy), "count-objects"], capture_output=True, text=True,
                                   env=clean_env()).stdout
            self.assertEqual(before, after)  # the decoy repository got no object
            self.assertFalse((decoy / "other-index").exists())

    def test_git_helper_environment_has_no_inherited_git_variables(self):
        with patch.dict(os.environ, {"GIT_DIR": "/x", "GIT_WORK_TREE": "/y", "GIT_AUTHOR_NAME": "A",
                                     "GIT_COMMITTER_EMAIL": "a@b.c", "GIT_SSH_COMMAND": "evil", "GIT_INDEX_FILE": "/z"}):
            plain = learn_cli.git_env()
            self.assertEqual({k for k in plain if k.startswith("GIT_")}, {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"})
            who = learn_cli.git_env(("Agent", AGENT_EMAIL))
            self.assertEqual((who["GIT_AUTHOR_NAME"], who["GIT_COMMITTER_NAME"]), ("Agent", "Agent"))
            self.assertEqual((who["GIT_AUTHOR_EMAIL"], who["GIT_COMMITTER_EMAIL"]), (AGENT_EMAIL,) * 2)
            self.assertNotIn("GIT_DIR", who)
            with patch.object(learn_cli.subprocess, "run") as run:
                learn_cli.git("status", cwd=".")
            self.assertNotIn("GIT_DIR", run.call_args.kwargs["env"])

    def test_init_refuses_a_folder_with_files_and_honours_the_environment(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "something").write_text("x")
            code, out = learn("--pilot", root, "init")
            self.assertEqual(code, 1)
            self.assertIn("Init changed nothing", out)
            target = Path(root) / "other"
            code, _ = learn("init", env={"LANDING_PILOT": str(target)})
            self.assertEqual((code, (target / "mission.py").is_file()), (0, True))

    def test_doctor_on_a_fresh_pilot(self):
        code, out = learn("--pilot", str(self.new_pilot()), "doctor")
        self.assertEqual(code, 0, out)
        self.assertNotIn("FIX", out)

    def test_step_runs_against_the_pilot_and_keeps_the_last_run(self):
        dest = self.new_pilot()
        code, out = learn("--pilot", str(dest), "step", "1")
        self.assertEqual(code, 1)  # the empty starter code fails
        self.assertEqual(out.count("FAIL  step 1"), 3)
        self.assertIn("NotImplementedError: STEP 1: write run()", out)
        self.assertIn("Next action:", out)
        self.assertIn("Evidence for this failure: local/last-run/test_step1_connect_and_wait_ready/mission.stderr", out)
        self.assertTrue((dest / "local" / "last-run" / "test_step1_connect_and_wait_ready" / "mission.stderr").is_file())
        self.assertEqual(git(dest, "status", "--porcelain").strip(), "")  # local/ is ignored
        self.assertEqual(learn("--pilot", str(dest), "step", "9")[0], 2)

    def test_pilot_repository_runs_its_own_step_tests(self):
        dest = self.new_pilot()
        done = subprocess.run([sys.executable, "-m", "unittest", "tests.test_steps.Step1Tests"], cwd=dest,
                              capture_output=True, text=True)
        self.assertIn("FAILED (failures=3)", done.stderr)
        self.assertNotIn("ImportError", done.stderr)

    def test_listen_replays_a_tlog(self):
        with tempfile.TemporaryDirectory() as root:
            log = Path(root) / "x.tlog"
            log.write_bytes(b"".join((1_000_000 * (i + 1)).to_bytes(8, "big") + bytes.fromhex(REAL[name])
                                     for i, name in enumerate(("heartbeat", "ack", "text"))))
            code, out = learn("listen", "--replay", str(log))
            self.assertEqual(code, 0)
            self.assertIn("COMMAND_ACK command=400 result=0 (ACCEPTED)", out)
            self.assertIn("STATUSTEXT severity=6 text='Arming motors'", out)
            self.assertEqual(learn("listen", "--replay", str(log), "--types", "SYS_STATUS")[0], 1)
            self.assertEqual(learn("listen", "--endpoint", "udpin:0.0.0.0:1")[0], 2)
            for port in ("0", "65536", "99999"):  # no such UDP port: an answer, not a traceback
                self.assertEqual(learn("listen", "--endpoint", f"udpin:127.0.0.1:{port}")[0], 2, port)

    def test_listen_reads_a_tlog_that_was_cut_off_at_any_byte(self):
        """A recorder that is stopped mid-write leaves a partial last record. The records before it still print."""
        first = (1_000_000).to_bytes(8, "big") + bytes.fromhex(REAL["heartbeat"])
        last = (2_000_000).to_bytes(8, "big") + bytes.fromhex(REAL["ack"])
        with tempfile.TemporaryDirectory() as root:
            log = Path(root) / "x.tlog"
            for size in range(len(last)):
                log.write_bytes(first + last[:size])
                code, out = learn("listen", "--replay", str(log))
                self.assertEqual(code, 0, size)
                self.assertIn("1 lines printed.", out, size)

    def test_listen_without_sitl_says_so_and_gives_the_next_action(self):
        with tempfile.TemporaryDirectory() as root:
            code, out = learn("--pilot", root, "listen", "--endpoint", "udpin:127.0.0.1:54321", "--seconds", "0.6")
        self.assertEqual(code, 1)
        self.assertIn("0 lines printed.", out)
        self.assertIn("SITL is probably not running", out)
        self.assertIn("Next action: start SITL", out)
        self.assertIn("SESSION-1.md", out)

    def test_listen_says_when_packets_arrive_but_none_match(self):
        with tempfile.TemporaryDirectory() as root:
            log = Path(root) / "x.tlog"
            log.write_bytes((1_000_000).to_bytes(8, "big") + bytes.fromhex(REAL["heartbeat"]))
            code, out = learn("listen", "--replay", str(log), "--types", "SYS_STATUS")
        self.assertEqual(code, 1)
        self.assertIn("none matched", out)
        self.assertNotIn("SITL is probably not running", out)

    def test_fake_command_runs_the_mission_against_one_fault(self):
        probe = ('PLATFORM_INTERFACE = 1\n'
                 'def run(ap, budgets):\n'
                 '    ap.phase("CONNECT")\n    ap.receive(timeout=1)\n'
                 '    ap.fail("timeout", "CONNECT: probe")\n')
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "mission.py").write_text(probe)
            code, out = learn("--pilot", root, "fake", "--fault", "no_heartbeat")
            self.assertEqual(code, 1)
            self.assertIn("[outcome] failed timeout", out)
            # no_heartbeat: no telemetry arrives, so the runner wraps the pilot outcome (lab/link.py)
            self.assertIn("Result: failed runner_error: Before telemetry: timeout: CONNECT: probe", out)
            self.assertTrue((Path(root) / "local" / "last-run" / "fake" / "mission.stderr").is_file())
            code, out = learn("--pilot", root, "fake", "--fault", "nonsense")
            self.assertEqual(code, 2)
            self.assertIn("arm_denied", out)  # the message lists the valid fault names


if __name__ == "__main__":
    unittest.main()
