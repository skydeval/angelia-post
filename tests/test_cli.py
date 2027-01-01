import contextlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from unittest.mock import patch

from angelia_post import cli, computers, server
from angelia_post.store import Store, token_hash


class CommandLine(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.db = self.folder / "a.sqlite3"

    def run_cli(self, *arguments, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["--db", str(self.db), *arguments]), code, err.getvalue())
        return (err if code else out).getvalue()

    def test_nothing_creates_a_database_by_accident(self):
        self.assertIn(str(self.db), self.run_cli("create-project", "alpha", code=1))
        self.assertFalse(self.db.exists())

    def test_computers(self):
        self.run_cli("init")
        token = self.run_cli("issue-computer", "Laptop")
        self.assertRegex(token, r"\Arlc_[\w-]{43}\n\Z")
        self.assertIn("rotate-computer", self.run_cli("issue-computer", "laptop", code=1))
        self.run_cli("issue-computer", "desk", "--no-wakes")
        store = Store(self.db)
        laptop = computers.authenticate(store, token.strip())
        computers.join(store, laptop, {"project": "demo", "agents": {"ann": token_hash("rl_a")}})
        self.assertEqual([(p["id"], p["computer"]) for p in json.loads(self.run_cli("list-projects"))], [("demo", "laptop")])
        self.assertEqual([(c["name"], c["wakes"], c["projects"]) for c in json.loads(self.run_cli("list-computers"))],
                         [("desk", 0, 0), ("laptop", 1, 1)])
        self.assertIn("for 1 it has", self.run_cli("set-wake", "--computer", "laptop", "off"))
        self.assertIn("for 1 it has", self.run_cli("set-wake", "on", "--computer", "laptop"))
        self.run_cli("set-wake", "demo", "on", code=1)
        self.run_cli("set-wake", "demo", "ann", "on", "--computer", "laptop", code=1)
        self.assertRegex(self.run_cli("rotate-computer", "laptop"), r"\Arlc_")
        self.assertIsNone(computers.authenticate(store, token.strip()))
        self.assertIn("revoked: 1", self.run_cli("revoke-computer", "laptop", "--agents"))
        self.assertIn("demo/ann", self.run_cli("audit", "--relay"))

    def test_everyday_use(self):
        self.run_cli("init")
        self.run_cli("create-project", "alpha")
        keys = [self.run_cli("issue-agent", "alpha", name) for name in ("ann", "bob")]
        for key in [*keys, self.run_cli("rotate-agent", "alpha", "bob")]:
            self.assertRegex(key, r"\Arl_[\w-]{43}\n\Z")
        self.assertRegex(self.run_cli("issue-operator"), r"\Arlo_[\w-]{43}\n\Z")
        self.assertIn("already exists", self.run_cli("issue-agent", "alpha", "ann", code=1))
        self.assertEqual(self.run_cli("set-wake", "alpha", "ann", "on"), "Wake is on.\n")
        self.assertEqual([p["id"] for p in json.loads(self.run_cli("list-projects"))], ["alpha"])

        store = Store(self.db)
        ann = store.authenticate(keys[0].strip())
        task = store.create_task(ann, "t", "d")["task_id"]
        store.claim(ann, task)
        self.run_cli("release-task", "alpha", task)
        self.run_cli("cancel-task", "alpha", task)
        decision = store.propose(ann, "t", "r")["decision_id"]
        self.run_cli("resolve-decision", "alpha", decision, "rejected", "--note", "No")
        self.assertEqual(json.loads(self.run_cli("list-decisions", "alpha"))[0]["status"], "rejected")
        self.assertEqual(json.loads(self.run_cli("audit", "alpha"))[0]["action"], "decision.rejected")
        self.assertEqual(json.loads(self.run_cli("audit", "--relay"))[0]["action"], "password.temporary")
        self.run_cli("audit", code=1)
        for command in ("list-agents", "list-decisions", "audit"):
            self.assertEqual(self.run_cli(command, "ALPHA"), self.run_cli(command, "alpha"))
            self.assertIn("does not exist", self.run_cli(command, "alhpa", code=1))
        self.assertIn("Would delete", self.run_cli("prune", "--older-than", "30", "--dry-run"))
        self.assertIn("reopened: 0", self.run_cli("revoke-agent", "alpha", "ann"))
        self.assertEqual(len(json.loads(self.run_cli("list-agents", "alpha"))), 2)

    def test_backup(self):
        self.run_cli("init")
        reader = sqlite3.connect(self.db)  # keeps new changes in the second file
        self.addCleanup(reader.close)
        reader.execute("SELECT * FROM projects").fetchall()
        self.run_cli("create-project", "alpha")
        copy = self.folder / "copy.sqlite3"
        self.run_cli("backup", str(copy))
        self.assertEqual(stat.S_IMODE(os.stat(copy).st_mode), 0o600)
        self.assertIn("already exists", self.run_cli("backup", str(copy), code=1))
        self.assertIn("No such file", self.run_cli("backup", str(self.folder / "none" / "x"), code=1))
        self.db = copy
        self.assertEqual(json.loads(self.run_cli("list-projects"))[0]["id"], "alpha")

    def test_bad_settings_stop_the_server(self):
        for name, value in (("ANGELIA_MAX_DB_MB", "0"), ("ANGELIA_PORT", "x"), ("ANGELIA_DASHBOARD_ORIGIN", "nope")):
            with patch.dict(os.environ, {name: value}), self.assertRaises(SystemExit) as stopped:
                server.main(str(self.db))
            self.assertIn("angelia: ", str(stopped.exception))

    def test_the_helper_runs_as_a_plain_file(self):
        helper = Path(cli.__file__).with_name("wake.py")
        done = subprocess.run([sys.executable, helper, "--help"], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
