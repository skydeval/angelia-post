"""Joining by folder, the command and wakes, run as real processes against a real relay."""
import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from angelia_post import agent, computers, wake_rules
from angelia_post.store import token_hash

from .support import Relay, serve_store
from .test_connect import Client

FILE = Path(agent.__file__)
THREAD = "01a2d2b0-8dbc-7613-b15d-c5aba33d1f78"
OTHER_THREAD = "01a2d2b0-8dbc-7613-b15d-000000000000"


class Mcp(Client):
    """A client that started agent.py as its server."""

    def __init__(self, test, name, folder, setup="", **env):
        self.command = [sys.executable, "-I", "-c", test.runner(setup), "--agent", name]
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, cwd=folder, env=test.env(**env))
        self.process.stderr = open(os.devnull)
        import threading
        self.answers, self.raw, self.count = {}, [], 0
        self.arrived = threading.Condition()
        threading.Thread(target=self.read, daemon=True).start()
        test.addCleanup(self.close)


class Case(Relay, unittest.TestCase):
    wakes = True

    def setUp(self):
        self.make_store(lock_wait_ms=2000)
        self.store.clock = time.time
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(os.path.realpath(folder.name))
        self.home = self.root / "home"
        self.base = self.home / ".config" / "angelia"
        self.work = self.root / "work"
        self.base.mkdir(parents=True, mode=0o700)
        self.work.mkdir()
        self.url = serve_store(self) + "/mcp"
        self.set_up_computer("laptop", ["claude", "codex"])

    def set_up_computer(self, name, agents, rotate=False):
        self.private("computer.key", computers.issue(self.store, name, rotate=rotate, wakes=self.wakes) + "\n")
        self.write_computer(agents)

    def write_computer(self, agents, **changes):
        self.private("computer.json", json.dumps({"url": self.url, "key_file": str(self.base / "computer.key"),
                                                  "agents": agents, **changes}))

    def private(self, name, text):
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(text)
        path.chmod(0o600)
        return str(path)

    def folder(self, name, git=False):
        path = self.work / name
        path.mkdir(parents=True, exist_ok=True)
        if git:
            (path / ".git").mkdir()
        return path

    def runner(self, setup=""):
        return (f"import sys; sys.path.insert(0, {str(FILE.parent)!r}); import agent as a; "
                f"a.HOME = {str(self.home)!r}; a.BASE = {str(self.base)!r}; a.connect.RETRY_FOR = 0.5; "
                f"a.connect.PAUSES = (0.1,); a.ROUND = 0.3; {setup}sys.exit(a.main())")

    def env(self, **more):
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX"))}
        return {**clean, **more}

    def run_command(self, name, folder, *words, setup="", code=0, **env):
        done = subprocess.run([sys.executable, "-I", "-c", self.runner(setup), "--agent", name, *words],
                              cwd=folder, env=self.env(**env), capture_output=True, text=True, timeout=40)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return json.loads(done.stdout) if done.stdout.strip() else done.stderr

    def join(self, name, folder, code=0, **arguments):
        return self.run_command(name, folder, "join", json.dumps(arguments), code=code)

    def call(self, name, folder, tool, code=0, **arguments):
        answer = self.run_command(name, folder, tool, json.dumps(arguments), code=code)
        return answer["result"] if code == 0 else answer["error"]

    def names(self):
        return sorted(p.name for p in (self.base / "projects").iterdir())


class Joining(Case):
    def test_two_agents_meet_in_one_project(self):
        shop = self.folder("My Shop", git=True)
        (shop / "src").mkdir()
        answer = self.join("claude", shop / "src")
        self.assertEqual(answer, {"project": "my-shop", "folder": str(shop), "agent": "claude", "wakes": True,
                                  "agents": ["claude", "codex"]})
        self.call("claude", shop, "send_message", recipient="codex", subject="s", body="waiting for you")
        self.assertEqual(self.join("codex", shop)["project"], "my-shop")
        self.assertEqual(self.call("codex", shop, "inbox")["messages"][0]["body"], "waiting for you")
        for path in (self.base / "projects" / "my-shop").iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)

    def test_nothing_happens_before_joining(self):
        shop = self.folder("shop", git=True)
        client = Mcp(self, "claude", shop)
        names = [tool["name"] for tool in client.wait(client.ask("tools/list"))["result"]["tools"]]
        self.assertEqual((names[0], len(names)), ("join_project", 22))
        hello = client.wait(client.ask("initialize", protocolVersion="2025-06-18"))["result"]["instructions"]
        self.assertIn("call join_project first", hello)
        self.assertIn("call join_project first", client.error("whoami"))
        self.assertIn("not joined", self.call("codex", shop, "inbox", code=1))
        self.assertFalse((self.base / "projects").exists())
        self.assertEqual(client.call("join_project")["project"], "shop")
        self.assertEqual(client.call("whoami")["agent"], "claude")
        self.assertIn("takes only new", client.error("join_project", folder="/"))

    def test_both_at_once(self):
        shop = self.folder("shop")
        words = [sys.executable, "-I", "-c", self.runner(), "--agent"]
        runs = [subprocess.Popen([*words, name, "join"], cwd=shop, env=self.env(), stdout=subprocess.PIPE)
                for name in ("claude", "codex") * 3]
        answers = [json.loads(run.communicate(timeout=40)[0]) for run in runs]
        self.assertEqual({a["project"] for a in answers}, {"shop"})
        self.assertEqual(self.names(), ["shop"])

    def test_one_waits_for_the_other(self):
        shop = self.folder("shop")
        with agent.locked(str(self.base / "join.lock"), time.monotonic() + 5):
            run = subprocess.Popen([sys.executable, "-I", "-c", self.runner(), "--agent", "claude", "join"], cwd=shop,
                                   env=self.env(), stdout=subprocess.PIPE)
            self.addCleanup(run.stdout.close)
            with self.assertRaises(subprocess.TimeoutExpired):
                run.wait(1.5)
            self.assertFalse((self.base / "projects" / "shop").exists())
        self.assertEqual(json.loads(run.communicate(timeout=30)[0])["project"], "shop")

    def test_it_repairs_a_cut_off_join_and_a_restored_backup(self):
        shop = self.folder("shop")
        url, self.url = self.url, "http://127.0.0.1:9/mcp"
        self.write_computer(["claude", "codex"])
        self.assertIn("cannot be reached", self.join("claude", shop, code=1)["error"])
        self.assertIn("not joined", self.call("claude", shop, "whoami", code=1))
        self.url = url
        self.write_computer(["claude", "codex"])
        self.join("claude", shop)
        with self.store.connect(True) as c:  # as if the backup was older
            for table in ("wake_settings", "agents"):
                c.execute(f"DELETE FROM {table} WHERE project='shop'")
            c.execute("DELETE FROM projects WHERE id='shop'")
        self.assertIn("refused the key", self.call("claude", shop, "whoami", code=1))
        self.join("claude", shop)
        self.assertEqual(self.call("claude", shop, "whoami")["project"], "shop")
        self.assertEqual(self.names(), ["shop"])

    def test_a_client_added_later(self):
        shop = self.folder("shop")
        self.join("claude", shop)
        self.assertIn("not set up for an agent called antigravity", self.join("antigravity", shop, code=1)["error"])
        self.write_computer(["claude", "codex", "antigravity"])
        self.assertIn("not joined", self.call("antigravity", shop, "whoami", code=1))
        self.assertEqual(self.join("antigravity", shop)["agents"], ["antigravity", "claude", "codex"])
        self.assertEqual(self.call("antigravity", shop, "whoami")["agent"], "antigravity")

    def test_no_room_for_one_more(self):
        shop = self.folder("shop")
        self.join("claude", shop)
        self.write_computer(["claude", "codex", "antigravity"])
        self.store.max_bytes = 1
        self.assertEqual(self.join("claude", shop)["agents"], ["claude", "codex"])
        self.assertIn("storage is full", self.join("antigravity", shop, code=1)["error"])

    def test_names_that_are_in_use(self):
        first, second = self.folder("a/app"), self.folder("b/app")
        self.assertEqual(self.join("claude", first)["project"], "app")
        name = self.join("claude", second)["project"]
        self.assertRegex(name, r"\Aapp-[0-9a-f]{6}\Z")
        self.assertEqual(self.join("codex", second)["project"], name)
        desk = computers.authenticate(self.store, computers.issue(self.store, "desk"))
        computers.join(self.store, desk, {"project": "site", "agents": {"claude": token_hash("rl_x")}})
        self.assertRegex(self.join("claude", self.folder("site"))["project"], r"\Asite-[0-9a-f]{6}\Z")
        self.assertEqual(self.join("claude", self.folder("???"))["project"], "project")

    def test_a_project_made_by_hand_is_not_doubled(self):
        alpha = self.folder("alpha")
        self.assertIn("setup.py link", self.join("claude", alpha, code=1)["error"])
        self.assertEqual(self.names(), [])
        self.assertRegex(self.join("claude", alpha, new=True)["project"], r"\Aalpha-[0-9a-f]{6}\Z")

    def test_a_linked_project(self):
        alpha = self.folder("alpha")
        key = self.private("hand/ann.key", self.keys["alpha", "ann"])
        config = self.private("hand/ann.json", json.dumps({"url": self.url, "token_file": key, "project": "alpha",
                                                           "agent": "ann"}))
        self.private("projects/alpha/project.json", json.dumps({"folder": str(alpha), "joined": True, "linked": True,
                                                                "agents": {"claude": config}}))
        answer = self.join("claude", alpha)
        self.assertEqual((answer["project"], answer["agent"], answer["agents"]), ("alpha", "ann", ["ann"]))
        self.assertEqual(self.call("claude", alpha, "whoami")["agent"], "ann")
        self.assertIn("no key for codex", self.join("codex", alpha, code=1)["error"])
        self.assertEqual(sorted(p.name for p in (self.base / "projects" / "alpha").iterdir()), ["project.json"])

    def test_a_refused_new_project_gives_the_old_one_back(self):
        shop = self.folder("shop")
        self.join("claude", shop)
        computers.revoke(self.store, "laptop")
        (self.base / "projects" / "shop" / "project.json").write_text(json.dumps({
            **json.loads((self.base / "projects" / "shop" / "project.json").read_text()), "linked": True}))
        self.assertIn("refused this computer's key", self.join("claude", shop, code=1, new=True)["error"])
        self.assertEqual(self.names(), ["shop"])
        self.assertEqual(self.call("claude", shop, "whoami")["project"], "shop")
        self.url, url = "http://127.0.0.1:9/mcp", self.url  # nobody knows what became of this one
        self.write_computer(["claude", "codex"])
        self.join("claude", shop, code=1, new=True)
        self.url = url
        self.set_up_computer("laptop", ["claude", "codex"], rotate=True)
        name = self.join("claude", shop)["project"]
        self.assertRegex(name, r"\Ashop-[0-9a-f]{6}\Z")
        self.assertEqual(self.names(), ["shop", name])

    def test_replaced_and_revoked_keys(self):
        shop = self.folder("shop")
        self.join("claude", shop)
        self.store.revoke("shop", "codex")
        answer = self.join("claude", shop)
        self.assertEqual((answer["agents"], answer["refused"]), (["claude"], ["codex"]))
        self.assertIn("With new", self.join("codex", shop, code=1)["error"])
        self.set_up_computer("laptop", ["claude", "codex"], rotate=True)
        self.assertEqual(self.join("claude", shop)["project"], "shop")
        self.set_up_computer("other", ["claude", "codex"])
        self.assertIn("no longer accepts", self.join("claude", shop, code=1)["error"])
        self.assertEqual(self.names(), ["shop"])

    def test_new_is_the_way_back_every_time(self):
        shop = self.folder("shop")
        seen = [self.join("claude", shop)["project"]]
        old_key = (self.base / "projects" / "shop" / "claude.key").read_text()
        for _ in range(3):
            computers.revoke(self.store, "laptop", agents=True)
            self.set_up_computer("laptop", ["claude", "codex"], rotate=True)
            self.join("claude", shop, code=1)
            seen.append(self.join("claude", shop, new=True)["project"])
            self.assertEqual(self.join("codex", shop, new=True)["project"], seen[-1])
            self.assertEqual(self.call("codex", shop, "whoami")["project"], seen[-1])
        self.assertEqual(len(set(seen)), 4)
        self.assertEqual((self.base / "projects" / "shop" / "claude.key").read_text(), old_key)


class Folders(Case):
    def setUp(self):
        super().setUp()
        for target, value in (("HOME", str(self.home)), ("BASE", str(self.base))):
            change = patch.object(agent, target, value)
            change.start()
            self.addCleanup(change.stop)

    def find(self, start, *known):
        return agent.find_folder(str(start), {str(k) for k in known})

    def worktree(self, main, name):
        tree, own = self.folder(name), main / ".git" / "worktrees" / name
        own.mkdir(parents=True)
        (tree / ".git").write_text(f"gitdir: {own}\n")
        (own / "gitdir").write_text(f"{tree}/.git\n")
        (own / "commondir").write_text("../..\n")
        return tree, own

    def test_where_a_project_begins(self):
        repo, plain = self.folder("repo", git=True), self.folder("plain/inner")
        (repo / "src" / "deep").mkdir(parents=True)
        self.assertEqual(self.find(repo / "src" / "deep"), str(repo))
        self.assertEqual(self.find(plain), str(plain))
        self.assertEqual(self.find(plain, plain.parent), str(plain.parent))
        link = self.work / "link"
        link.symlink_to(repo / "src")
        self.assertEqual(self.find(link), str(repo))

    def test_the_home_folder_is_never_a_project(self):
        (self.home / ".git").mkdir()
        inside = self.home / "code" / "app"
        inside.mkdir(parents=True)
        self.assertEqual(self.find(inside), str(inside))
        for bad in (self.home, self.root, "/"):
            with self.assertRaisesRegex(agent.Problem, "not a project folder"):
                self.find(bad)

    def test_worktrees(self):
        repo = self.folder("repo", git=True)
        tree, own = self.worktree(repo, "tree")
        self.assertEqual(self.find(tree), str(repo))
        (own / "gitdir").write_text("../../../../tree/.git\n")  # as newer versions of Git may write it
        self.assertEqual(self.find(tree), str(repo))
        (own / "gitdir").write_text(f"{self.work}/elsewhere/.git\n")  # a forged .git file
        self.assertEqual(self.find(tree), str(tree))
        module = self.folder("repo/module")
        (repo / ".git" / "modules" / "module").mkdir(parents=True)
        (module / ".git").write_text("gitdir: ../.git/modules/module\n")
        self.assertEqual(self.find(module), str(module))
        bare = self.folder("bare.git")
        own = bare / "worktrees" / "one"
        own.mkdir(parents=True)
        one = self.folder("one")
        (one / ".git").write_text(f"gitdir: {own}\n")
        (own / "gitdir").write_text(f"{one}/.git\n")
        (own / "commondir").write_text("../..\n")
        self.assertEqual(self.find(one), str(bare))

    def test_real_worktrees(self):
        git = shutil.which("git")
        if not git:
            self.skipTest("git is not installed")
        repo = self.folder("real")
        run = lambda *words: subprocess.run([git, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                                             *words], check=True, capture_output=True)
        run("init")
        run("commit", "--allow-empty", "-m", "x")
        run("worktree", "add", str(self.work / "side"))
        self.assertEqual(self.find(self.work / "side"), str(repo))

    def test_neighbours_are_pointed_out(self):
        outer, inner = self.folder("outer"), self.folder("outer/inner", git=True)
        self.join("claude", outer)
        self.assertIn("has a project already", self.join("codex", inner, code=1)["error"])
        self.assertEqual(self.join("codex", inner, new=True)["project"], "inner")
        lower = self.folder("upper/lower")
        self.join("claude", lower)
        self.assertIn(str(lower), self.join("codex", lower.parent, code=1)["error"])

    def test_the_inherited_folder_counts_only_for_claudes_server(self):
        one, two = self.folder("one"), self.folder("two")
        self.join("claude", one)
        self.join("claude", two)
        inherited = {"CLAUDE_PROJECT_DIR": str(one)}
        self.assertEqual(Mcp(self, "claude", two, **inherited).call("whoami")["project"], "one")
        self.assertEqual(Mcp(self, "codex", two, **inherited).call("whoami")["project"], "two")
        self.assertEqual(self.run_command("claude", two, "whoami", **inherited)["project"], "two")


class Command(Case):
    def test_text_comes_through_a_shell_unchanged(self):
        shop = self.folder("shop")
        self.join("claude", shop)
        program = self.root / "angelia-post"
        program.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -c {shlex.quote(self.runner())} \"$@\"\n")
        program.chmod(0o755)
        body = "`touch hacked` $(touch hacked) \"double\" it's \\ back\nnew line $HOME ü"
        text = json.dumps({"recipient": "codex", "subject": "s", "body": body}, ensure_ascii=False).replace("'", "\\u0027")
        done = subprocess.run(["bash", "-c", f"{program} --agent claude send_message '{text}'"], cwd=shop,
                              env=self.env(), capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.sql("SELECT body FROM messages"), [(body,)])
        self.assertFalse((shop / "hacked").exists())

    def test_only_one_form_is_accepted(self):
        shop = self.folder("shop")
        self.join("codex", shop)
        for words in (["--agent", "codex", "--agent", "claude", "inbox"], ["--agent", "codex", "--config", "x"],
                      ["--config", "x"], ["--agent=claude", "inbox"], ["--ag", "claude", "inbox"],
                      ["--agent", "codex", "inbox", "{}", "more"], ["--agent", "codex", "inbox", "[]"],
                      ["--agent", "codex", "claim_wake_notification", '{"adapter":"console"}'], ["--agent", "../x", "inbox"], []):
            done = subprocess.run([sys.executable, "-I", "-c", self.runner(), *words], cwd=shop, env=self.env(),
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            self.assertEqual(done.returncode, 2, words)

    def test_the_project_is_compared_and_never_chosen(self):
        one, two = self.folder("one"), self.folder("two")
        self.join("claude", one)
        self.join("claude", two)
        self.assertEqual(self.call("claude", one, "whoami", project="one")["project"], "one")
        self.assertIn("is two", self.call("claude", two, "whoami", code=7, project="one"))
        self.assertIn("is two", self.call("claude", two, "listen", code=7, project="one"))
        self.assertIn("has not joined", self.call("claude", self.folder("three"), "listen", code=7, project="one"))
        self.assertIn("you named None", self.call("claude", two, "listen", code=7))

    def test_a_sandbox_is_explained(self):
        shop, sandbox = self.folder("shop"), {"CODEX_SANDBOX_NETWORK_DISABLED": "1"}
        # The variable alone stops nothing: a real Codex had it set, and had a network.
        self.assertEqual(self.run_command("codex", shop, "join", **sandbox)["project"], "shop")
        self.assertEqual(self.run_command("codex", shop, "whoami", **sandbox)["project"], "shop")
        settings = self.base / "projects" / "shop" / "codex.json"
        settings.write_text(settings.read_text().replace(self.url, "http://127.0.0.1:9/mcp"))
        for words in (["inbox"], ["listen", '{"project":"shop"}']):
            began = time.monotonic()
            answer = self.run_command("codex", shop, *words, code=1, setup="a.connect.RETRY_FOR = 30; ", **sandbox)
            self.assertIn("outside it", answer["error"])
            self.assertLess(time.monotonic() - began, 3)
        (self.base / "projects").chmod(0o500)
        self.addCleanup((self.base / "projects").chmod, 0o700)
        if os.geteuid():
            self.assertIn("outside it", self.join("claude", self.folder("other"), code=1)["error"])

    def test_problems_are_sentences_without_keys(self):
        shop = self.folder("shop")
        self.join("claude", shop)
        self.assertIn("No active agent", self.call("claude", shop, "send_message", code=1, recipient="eve", subject="s", body="b"))
        secret = (self.base / "computer.key").read_text().strip()
        self.private("computer.json", "{")
        self.assertIn("damaged", self.join("claude", shop, code=1)["error"])
        self.write_computer(["claude"], url="https://127.0.0.1/wrong")
        self.assertIn("damaged", self.join("claude", shop, code=1)["error"])
        self.write_computer(["claude"])
        computers.revoke(self.store, "laptop")
        answer = self.join("claude", shop, code=1)["error"]
        self.assertIn("rotate-computer", answer)
        self.assertNotIn(secret, answer)
        (self.base / "computer.json").unlink()
        self.assertIn("not set up", self.join("claude", shop, code=1)["error"])


class WithoutProc(unittest.TestCase):
    """macOS has no /proc."""

    def setUp(self):
        change = patch.object(agent, "PROC", "/nowhere")
        change.start()
        self.addCleanup(change.stop)

    def test_processes_are_found(self):
        if not shutil.which("ps"):
            self.skipTest("ps is not installed")
        mine = agent.started(os.getpid())
        self.assertTrue(mine)
        with patch.dict(os.environ, TZ="Asia/Tokyo"):
            self.assertEqual(agent.started(os.getpid()), mine)
        self.assertEqual(agent.parent(os.getpid())[0], os.getppid())
        self.assertIsNone(agent.started(2 ** 22 + 1))

    def test_codex_is_the_program_around_it(self):
        with patch.object(agent, "ps", lambda pid, what: sys.executable if what == "comm=" else ""):
            self.assertEqual(agent.codex_program(), "codex")
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder, "codex")
            program.write_text("")
            program.chmod(0o755)
            with patch.object(agent, "ps", lambda pid, what: str(program)):
                self.assertEqual(agent.codex_program(), str(program))
            program.unlink()
            with patch.object(agent, "ps", lambda pid, what: str(program) if what == "comm=" else ""):
                self.assertEqual(agent.codex_program(), "codex")

    def test_ps_may_be_refused(self):
        with patch.object(agent.subprocess, "run", side_effect=PermissionError):
            self.assertIsNone(agent.started(os.getpid()))
            self.assertIsNone(agent.parent(os.getpid()))
            self.assertEqual(agent.codex_program(), "codex")


class Listening(Case):
    def setUp(self):
        super().setUp()
        self.shop = self.folder("shop")
        self.join("claude", self.shop)
        self.project = self.base / "projects" / "shop"
        keys = {name: (self.project / f"{name}.key").read_text().strip() for name in ("claude", "codex")}
        self.claude, self.codex = (self.store.authenticate(keys[name]) for name in ("claude", "codex"))

    def listen(self, name="claude", again=False, shell=False, **env):
        words = [sys.executable, "-I", "-c", self.runner(), "--agent", name, "listen",
                 json.dumps({"project": "shop", **({"again": True} if again else {})})]
        if shell:  # as a client runs it: a shell that has more to do afterwards
            words = [sys.executable, "-c", "import subprocess, sys; subprocess.run(['bash', '-c', sys.argv[1]])",
                     shlex.join(words) + "; true"]
        process = subprocess.Popen(words, cwd=self.shop, env=self.env(**env), stdout=subprocess.PIPE, text=True,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(lambda: process.poll() is None and os.killpg(process.pid, signal.SIGKILL))
        return process

    def session(self, name="claude"):
        try:
            return json.loads((self.project / f"{name}.session").read_text())
        except (OSError, ValueError):
            return {}

    def until(self, check, seconds=15):
        end = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), end, "nothing happened")
            time.sleep(0.05)

    def helper_seen(self, name="claude"):
        return self.sql("SELECT helper_seen FROM agents WHERE project='shop' AND name=?", name)[0][0] is not None

    def mail(self, to="claude"):
        sender = self.codex if to == "claude" else self.claude
        return self.store.send(sender, to, "s", "secret text")["message_id"]

    def test_mail_ends_it_with_the_notice(self):
        process = self.listen()
        self.until(self.helper_seen)
        self.mail()
        out, _ = process.communicate(timeout=15)
        self.assertEqual(process.returncode, 0)
        self.assertIn("you have unread mail", out)
        self.assertNotIn("secret", out)
        self.assertEqual(self.sql("SELECT status FROM wakes"), [("notified",)])

    def test_the_newest_session_listens(self):
        first = self.listen()
        self.until(lambda: self.session().get("pid") == first.pid)
        second = self.listen()
        self.assertEqual(first.wait(15), 5)
        again = self.listen(again=True)  # the first session, after an earlier notice
        self.assertEqual(again.wait(15), 5)
        self.assertIsNone(second.poll())
        self.mail()
        self.assertIn("unread mail", second.communicate(timeout=15)[0])
        third = self.listen(again=True)  # nobody is there any more
        self.until(lambda: self.session().get("pid") == third.pid)

    def test_a_session_that_loses_its_turn_while_asking_claims_nothing(self):
        turn = agent.Turn(agent.Project("shop", str(self.shop), True, False, {}), "claude")
        turn.path, turn.lock = (str(self.project / f"claude.{kind}") for kind in ("session", "lock"))
        turn.take()
        asked = []

        class Asked:
            def call(inner, tool, **_):
                asked.append(tool)
                agent.write_private(turn.path, json.dumps({"pid": 1, "started": "x"}))  # a newer session
                return {"project": "shop", "agent": "claude"}

        helper = agent.wake.Helper(Asked(), agent.wake.Console(), "shop", "claude", once=True)
        self.assertIsNotNone(turn.step(helper))
        self.assertEqual(asked, ["whoami"])
        self.assertIsNone(turn.step(helper))

    def test_wakes_off_and_a_revoked_key(self):
        computers.set_wake(self.store, "laptop", False)
        self.assertEqual(self.listen().wait(15), 6)
        computers.set_wake(self.store, "laptop", True)
        self.store.revoke("shop", "claude")
        self.assertEqual(self.listen().wait(15), 3)

    def test_it_ends_when_the_client_is_killed_and_its_shell_is_not(self):
        client = self.listen(shell=True)
        self.until(lambda: self.session().get("pid"))
        pid = self.session()["pid"]
        self.assertNotEqual(pid, client.pid)
        os.kill(client.pid, signal.SIGKILL)
        client.wait()
        self.until(lambda: agent.started(pid) is None, 10)
        self.mail()
        self.assertEqual(self.sql("SELECT COUNT(*) FROM wakes"), [(0,)])

    def test_antigravity_cannot_be_woken(self):
        self.write_computer(["claude", "codex", "antigravity"])
        self.join("antigravity", self.shop)
        self.assertIn("cannot be woken", self.call("antigravity", self.shop, "listen", code=1, project="shop"))

    # --- Codex

    def fake_codex(self):
        """Writes down which session it was asked to wake."""
        program = self.root / "bin" / "codex"
        program.parent.mkdir(exist_ok=True)
        program.write_text(f"#!/bin/sh\necho \"$3\" >> {shlex.quote(str(self.root / 'woken'))}\n")
        program.chmod(0o755)
        return f"a.codex_program = lambda: {str(program)!r}; "

    def woken(self):
        try:
            return (self.root / "woken").read_text().split()
        except OSError:
            return []

    def codex_call(self, client, thread, source="user", tool="whoami"):
        client.count += 1
        client.write(json.dumps({"jsonrpc": "2.0", "id": client.count, "method": "tools/call", "params": {
            "name": tool, "arguments": {}, "_meta": {"threadId": thread, "x-codex-turn-metadata": {
                "thread_source": source}}}}).encode())
        return client.result(client.count)

    def test_codex_is_woken_in_the_session_used_last(self):
        program = self.fake_codex()
        one, two = Mcp(self, "codex", self.shop, program), Mcp(self, "codex", self.shop, program)
        self.codex_call(one, THREAD)
        self.codex_call(two, OTHER_THREAD)
        self.codex_call(two, "01a2d2b0-8dbc-7613-b15d-111111111111", source="subagent")
        self.assertEqual(self.session("codex")["thread"], OTHER_THREAD)
        self.mail("codex")
        self.until(self.woken)
        self.assertEqual(self.woken(), [OTHER_THREAD])
        two.close()
        self.until(lambda: self.session("codex").get("thread") == THREAD)

    def test_codex_wakes_survive_a_new_key(self):
        client = Mcp(self, "codex", self.shop, self.fake_codex())
        self.codex_call(client, THREAD)
        self.until(lambda: self.helper_seen("codex"))
        key = self.store.issue("shop", "codex", rotate=True)
        time.sleep(1)
        (self.project / "codex.key").write_text(key)
        wake_rules.set_wake(self.store, "shop", "codex", True)
        self.mail("codex")
        self.until(self.woken)
        self.assertEqual(self.woken(), [THREAD])

    def test_codex_wakes_return_when_a_backup_is_repaired(self):
        client = Mcp(self, "codex", self.shop, self.fake_codex())
        self.codex_call(client, THREAD)
        self.until(lambda: self.helper_seen("codex"))
        with self.store.connect(True) as c:
            c.execute("UPDATE agents SET token_hash='gone', helper_seen=NULL WHERE project='shop' AND name='codex'")
        time.sleep(1)
        with self.store.connect(True) as c:  # the same key works again
            c.execute("UPDATE agents SET token_hash=? WHERE project='shop' AND name='codex'", (self.codex.token_hash,))
        self.codex_call(client, THREAD)
        self.mail("codex")
        self.until(self.woken)

    def test_codex_joins_and_is_woken_at_once(self):
        new = self.folder("new")
        client = Mcp(self, "codex", new, self.fake_codex())
        self.assertIn("not joined", self.codex_call(client, THREAD)["content"][0]["text"])
        self.assertFalse(self.codex_call(client, THREAD, tool="join_project")["isError"])
        self.call("claude", new, "send_message", recipient="codex", subject="s", body="b")
        self.until(self.woken)

    def test_the_command_listens_for_codex(self):
        setup = self.fake_codex()
        words = [sys.executable, "-I", "-c", self.runner(setup), "--agent", "codex", "listen", '{"project":"shop"}']
        process = subprocess.Popen(words, cwd=self.shop, env=self.env(CODEX_THREAD_ID=THREAD), stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.mail("codex")
        self.until(self.woken)
        self.assertEqual(self.woken(), [THREAD])
        self.assertIsNone(process.poll())


if __name__ == "__main__":
    unittest.main()
