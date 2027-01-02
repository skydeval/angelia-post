"""setup.py in a home folder made for the test, with a stand-in for the claude program."""
import contextlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from angelia_post import computers
from angelia_post import setup as module

from .support import Relay, serve_store

CLAUDE = """#!{python}
import json, os, sys
path = os.path.join(os.environ["FAKE_HOME"], ".claude.json")
data = json.load(open(path)) if os.path.exists(path) else {{}}
servers, words = data.setdefault("mcpServers", {{}}), sys.argv[1:]
assert words[:1] == ["mcp"] and words[2:4] == ["--scope", "user"], words
if words[1] == "add":
    assert words[4] not in servers and words[5] == "--", words
    servers[words[4]] = {{"type": "stdio", "command": words[6], "args": words[7:], "env": {{}}}}
else:
    del servers[words[4]]
json.dump(data, open(path, "w"))
"""


class Case(Relay, unittest.TestCase):
    def setUp(self):
        self.make_store(lock_wait_ms=2000)
        self.store.clock = time.time
        self.url = serve_store(self) + "/mcp"
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(os.path.realpath(folder.name)) / "home"
        for name in (".claude", ".codex", ".gemini/config", "programs"):
            (self.home / name).mkdir(parents=True)
        program = self.home / "programs" / "claude"
        program.write_text(CLAUDE.format(python=sys.executable))
        program.chmod(0o755)
        self.base = self.home / ".config" / "angelia"
        self.key = computers.issue(self.store, "laptop")
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX"))}
        clean.update(PATH=f"{program.parent}:/usr/bin:/bin", FAKE_HOME=str(self.home))
        for change in (patch.object(module, "HOME", str(self.home)), patch.object(module.agent, "HOME", str(self.home)),
                       patch.object(module.agent, "BASE", str(self.base)), patch.dict(os.environ, clean, clear=True)):
            change.start()
            self.addCleanup(change.stop)

    def setup(self, *words, key=None, code=0, url=True):
        out, err = io.StringIO(), io.StringIO()
        given = io.StringIO(self.key if key is None else key)
        with patch.object(sys, "stdin", given), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = module.main([*(["--url", self.url] if url else []), *words])
        self.assertEqual(result, code, out.getvalue() + err.getvalue())
        self.assertNotIn(self.key, out.getvalue() + err.getvalue())
        return out.getvalue() + err.getvalue()

    def remove(self, *words, code=0):
        return self.setup("--remove", *words, url=False, code=code)

    def link(self, *words, code=0):
        return self.setup("link", *map(str, words), url=False, code=code)

    def text(self, name):
        return (self.home / name).read_text()

    def put(self, name, text, mode=0o644):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(mode)
        return path

    def everything(self):
        return {str(p.relative_to(self.home)): (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
                for p in self.home.rglob("*") if p.is_file()}


class Installing(Case):
    def test_all_three_clients(self):
        out = self.setup("--allow")
        self.assertIn("Ready as laptop, for: antigravity, claude, codex", out)
        self.assertIn("set-wake --computer laptop off", out)
        program = str(self.home / ".local/share/angelia-post/agent.py")
        command = str(self.home / ".local/bin/angelia-post")
        entry = json.loads(self.text(".claude.json"))["mcpServers"]["angelia-post"]
        self.assertEqual(entry["args"], ["-I", "-B", program, "--agent", "claude"])
        entry = tomllib.loads(self.text(".codex/config.toml"))["mcp_servers"]["angelia-post"]
        self.assertEqual(entry["args"], ["-I", "-B", program, "--agent", "codex"])
        self.assertEqual(entry["default_tools_approval_mode"], "approve")
        self.assertEqual(json.loads(self.text(".claude/settings.json"))["permissions"]["allow"],
                         ["mcp__angelia-post__*", f"Bash({command} --agent claude *)"])
        self.assertIn(json.dumps([command, "--agent", "codex"]), self.text(".codex/rules/angelia-post.rules"))
        self.assertEqual(json.loads(self.text(".config/angelia/computer.json"))["agents"], ["antigravity", "claude", "codex"])
        for name, mode in ((".config/angelia/computer.key", 0o600), (".config/angelia/computer.json", 0o600),
                           (".local/bin/angelia-post", 0o755), (".codex/config.toml", 0o600)):
            self.assertEqual(stat.S_IMODE((self.home / name).stat().st_mode), mode, name)
        self.assertNotIn(self.key, "".join(v[0].decode() for k, v in self.everything().items() if "computer.key" not in k))

    def test_the_installed_command_works(self):
        self.setup()
        done = subprocess.run([str(self.home / ".local/bin/angelia-post"), "--agent", "nobody", "nonsense"],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 2)
        self.assertIn("send_message", done.stdout)
        self.remove()
        self.assertFalse((self.home / ".local/share/angelia-post").exists())

    def test_the_program_comes_first_and_a_failing_client_stops_nothing(self):
        plan = self.setup("--dry-run").splitlines()
        self.assertLess(max(n for n, line in enumerate(plan) if "computer.json" in line or "share/angelia-post" in line and "run " not in line),
                        min(n for n, line in enumerate(plan) if "mcp add" in line))
        program = self.home / "programs/claude"
        working = program.read_text()
        program.write_text("#!/bin/sh\necho broken >&2\nexit 1\n")
        self.assertIn("broken", self.setup(code=1))
        self.assertIn("angelia-post", self.text(".codex/config.toml"))
        self.assertTrue((self.home / ".config/angelia/computer.json").exists())
        program.write_text(working)
        self.setup()
        self.assertIn("angelia-post", self.text(".claude.json"))
        program.write_text("#!/bin/sh\nexit 1\n")
        self.assertIn("This failed", self.remove(code=1))
        self.assertFalse((self.home / ".config/angelia/computer.key").exists())

    def test_the_skills(self):
        self.setup()
        command = str(self.home / ".local/bin/angelia-post")
        for name in (".claude/skills", ".agents/skills"):
            text = self.text(f"{name}/angelia-post/SKILL.md")
            self.assertTrue(text.startswith("---\nname: angelia-post\ndescription: "))
            self.assertLess(len(text.splitlines()[2]), 1024)
            about = text.splitlines()[2].removeprefix("description: ")
            self.assertNotRegex(about, r": | #|^[\"'\[{&*!|>%@`]")  # it is plain YAML, so these would break it
            self.assertIn("set up, start", about)
            self.assertIn(command, text)
            self.assertNotRegex(text, r"\{\{|\}\}|\{[a-z]+\}")
            for found in re.findall(r"--agent \S+ \w+ '(.*?)'", text):  # the examples are what they say they are
                json.loads(found)
            self.assertIn("It\\u0027s ready.\\nPlease", text)
            listed = re.search(r"- Other commands: (.*?)\n   -|- Other commands: (.*?)\n\n", text, re.S)
            named = {*re.findall(r"--agent \w+ (\w+)", text), *re.findall(r"`([a-z_]+)`", listed[1] or listed[2])}
            self.assertIn("send_message", named)
            self.assertLessEqual(named, set(module.agent.COMMANDS))
        self.assertIn("Your name is `claude`", self.text(".claude/skills/angelia-post/SKILL.md"))
        self.assertIn("whatever model you run", self.text(".agents/skills/angelia-post/SKILL.md"))

    def test_twice_changes_nothing(self):
        self.put(".codex/config.toml", 'model = "x"\n')
        self.put(".claude/settings.json", '{"a":1}')
        self.setup("--allow")
        before = self.everything()
        self.assertIn("in place already", self.setup("--allow", key="", url=False))
        self.assertEqual(self.everything(), before)

    def test_without_allow_the_clients_ask(self):
        self.assertIn("--allow", self.setup())
        self.assertFalse((self.home / ".claude/settings.json").exists())
        self.setup("--allow")
        self.setup()
        self.assertEqual(json.loads(self.text(".claude/settings.json"))["permissions"]["allow"], [])
        self.assertNotIn("approve", self.text(".codex/config.toml"))
        self.assertFalse((self.home / ".codex/rules/angelia-post.rules").exists())

    def test_a_dry_run_changes_nothing(self):
        before = self.everything()
        self.assertIn("would create", self.setup("--allow", "--dry-run"))
        self.assertEqual(self.everything(), before)

    def test_a_bad_key_or_relay_changes_nothing(self):
        before = self.everything()
        self.assertIn("does not accept", self.setup(key="rlc_" + "x" * 43, code=1))
        self.assertIn("No computer key", self.setup(key=self.keys["alpha", "ann"], code=1))
        self.assertIn("No computer key", self.setup(key="", code=1))
        self.assertIn("Nothing was changed", self.setup("--url", "http://127.0.0.1:9/mcp", code=1))
        self.assertIn("--url", self.setup("--url", "http://example.com/mcp", code=1))
        self.assertEqual(self.everything(), before)

    def test_the_key_may_come_with_other_text(self):
        self.setup(key=f"Warning: something\n{self.key}\n")
        self.assertEqual(self.text(".config/angelia/computer.key"), self.key + "\n")

    def test_chosen_clients_and_one_added_later(self):
        self.setup("--clients", "claude")
        self.assertFalse((self.home / ".codex/config.toml").exists())
        self.assertFalse((self.home / ".agents").exists())
        self.setup("--clients", "codex", key="")
        self.assertEqual(json.loads(self.text(".config/angelia/computer.json"))["agents"], ["claude", "codex"])

    def test_wakes_off_is_said(self):
        computers.set_wake(self.store, "laptop", False)
        self.assertIn("Wakes are off", self.setup())

    def test_other_homes(self):
        for name in ("c1", "c2"):
            (self.home / name).mkdir()
        with patch.dict(os.environ, CODEX_HOME=str(self.home / "c1"), CLAUDE_CONFIG_DIR=str(self.home / "c2"),
                        FAKE_HOME=str(self.home / "c2")):
            self.setup("--allow")
            self.assertIn("in place already", self.setup("--allow"))
        entry = tomllib.loads(self.text("c1/config.toml"))["mcp_servers"]["angelia-post"]
        self.assertEqual(entry["env"], {"CODEX_HOME": str(self.home / "c1")})
        self.assertTrue((self.home / "c2/skills/angelia-post/SKILL.md").exists())
        self.assertFalse((self.home / ".claude/settings.json").exists())


class OtherContent(Case):
    CONFIG = '# my notes\nmodel = "x"   # odd   spacing\n\n[mcp_servers.other]\ncommand = "y"\n[tui]\nz = 1\n'

    def test_removal_keeps_a_connector_that_was_put_there_by_hand(self):
        path = self.put(".local/share/angelia/connect.py", "by hand")
        self.setup()
        self.remove()
        self.assertEqual(path.read_text(), "by hand")

    def test_it_stays_and_removal_brings_it_back(self):
        self.put(".codex/config.toml", self.CONFIG, 0o640)
        self.put(".claude/settings.json", json.dumps({"permissions": {"deny": ["x"], "allow": ["y"]}, "é": [1]}, ensure_ascii=False))
        out = self.setup("--allow")
        self.assertTrue(self.text(".codex/config.toml").startswith(self.CONFIG))
        self.assertEqual(stat.S_IMODE((self.home / ".codex/config.toml").stat().st_mode), 0o640)
        copies = list((self.home / ".codex").glob("config.toml.angelia-post-*"))
        self.assertEqual([c.read_text() for c in copies], [self.CONFIG])
        self.assertIn(str(copies[0]), out)
        self.remove()
        self.assertEqual(self.text(".codex/config.toml").rstrip("\n"), self.CONFIG.rstrip("\n"))
        self.assertEqual(json.loads(self.text(".claude/settings.json")), {"permissions": {"deny": ["x"], "allow": ["y"]}, "é": [1]})
        self.assertEqual(json.loads(self.text(".claude.json"))["mcpServers"], {})
        for name in (".local/share/angelia-post", ".local/bin/angelia-post", ".config/angelia/computer.key",
                     ".claude/skills/angelia-post", ".agents/skills/angelia-post", ".codex/rules/angelia-post.rules"):
            self.assertFalse((self.home / name).exists(), name)
        self.assertIn("in place already", self.remove())

    def test_what_codex_added_between_the_marks_stays(self):
        self.setup()
        text = self.text(".codex/config.toml")
        added = '[mcp_servers.angelia-post.tools.inbox]\napproval_mode = "approve"\n\n[projects."/x"]\ntrust_level = "trusted"\n'
        self.put(".codex/config.toml", text.replace(module.END, added + module.END))
        self.setup("--allow")
        data = tomllib.loads(self.text(".codex/config.toml"))
        self.assertEqual(data["mcp_servers"]["angelia-post"]["tools"], {"inbox": {"approval_mode": "approve"}})
        self.assertEqual(data["mcp_servers"]["angelia-post"]["default_tools_approval_mode"], "approve")
        self.remove()
        self.assertEqual(tomllib.loads(self.text(".codex/config.toml")), {"projects": {"/x": {"trust_level": "trusted"}}})

    def test_what_the_operator_added_to_the_entry_stays(self):
        self.setup("--allow")
        self.put(".codex/config.toml", self.text(".codex/config.toml").replace(
            module.END, 'tool_timeout_sec = 120\nenabled_tools = ["inbox"]\nenv = { A = "b" }\n' + module.END))
        self.assertIn("in place already", self.setup("--allow"))
        self.setup()
        entry = tomllib.loads(self.text(".codex/config.toml"))["mcp_servers"]["angelia-post"]
        self.assertEqual((entry["tool_timeout_sec"], entry["enabled_tools"], entry["env"]), (120, ["inbox"], {"A": "b"}))
        self.assertNotIn("default_tools_approval_mode", entry)

    def test_a_file_that_changes_meanwhile_is_left_alone(self):
        self.put(".claude/settings.json", "{}")
        program = self.home / "programs/claude"
        program.write_text(program.read_text() + f"open({str(self.home / '.claude/settings.json')!r}, 'w').write('{{\"new\": 1}}')\n")
        self.assertIn("Run setup again", self.setup("--allow", code=1))
        self.assertEqual(self.text(".claude/settings.json"), '{"new": 1}')
        self.setup("--allow")
        self.assertEqual(json.loads(self.text(".claude/settings.json"))["new"], 1)

    def test_links_are_followed(self):
        real = self.put("dotfiles/config.toml", 'model = "x"\n')
        (self.home / ".codex/config.toml").symlink_to(real)
        self.setup()
        self.assertTrue((self.home / ".codex/config.toml").is_symlink())
        self.assertIn("angelia-post", real.read_text())

    def test_broken_or_unusual_files_stop_it_before_anything_changes(self):
        for name, text, answer in ((".codex/config.toml", "a = [", "not valid TOML"),
                                   (".codex/config.toml", 'mcp_servers = { a = { command = "x" } }\n', "by hand"),
                                   (".claude/settings.json", "{", "not valid JSON"),
                                   (".claude/settings.json", '{"permissions": {"allow": "all"}}', "not known"),
                                   (".claude.json", "[]", "not valid JSON"),
                                   (".local/bin/angelia-post", "#!/bin/sh\n", "Move it")):
            path = self.put(name, text)
            before = self.everything()
            self.assertIn(answer, self.setup("--allow", code=1))
            self.assertEqual(self.everything(), before)
            path.unlink()

    def test_a_header_inside_a_string_is_not_a_table(self):
        self.setup()
        odd = f'note = """\n[mcp_servers.angelia-post]\nkeep me\n"""\n'
        self.put(".codex/config.toml", odd + self.text(".codex/config.toml"))
        before = self.everything()
        self.assertIn("by hand", self.setup("--allow", code=1))
        self.assertEqual(self.everything(), before)

    def test_entries_that_are_not_ours_are_left_alone(self):
        self.put(".claude.json", json.dumps({"mcpServers": {"angelia-post": {"command": "mine", "args": []}}}))
        config = '[mcp_servers.angelia-post]\ncommand = "mine"\n'
        self.put(".codex/config.toml", config)
        out = self.setup("--allow")
        self.assertIn("Claude Code has its own", out)
        self.assertIn("Codex has its own", out)
        self.assertEqual(self.text(".codex/config.toml"), config)
        self.assertEqual(json.loads(self.text(".config/angelia/computer.json"))["agents"], ["antigravity"])
        self.assertFalse((self.home / ".claude/settings.json").exists())
        self.remove()
        self.assertEqual(self.text(".codex/config.toml"), config)
        self.assertIn("nothing left", self.setup("--clients", "claude", code=1))

    def test_without_the_claude_program(self):
        (self.home / "programs/claude").unlink()
        self.assertIn("was not found", self.setup())
        self.put(".claude.json", json.dumps({"mcpServers": {"angelia-post": module.server("claude")}}))
        self.assertIn("claude mcp remove", self.setup("--remove", "--dry-run", url=False))
        self.assertTrue((self.home / ".claude/skills/angelia-post/SKILL.md").exists())


class Linking(Case):
    def hand(self, agent="ann", project="alpha"):
        key = self.put(f"old/{project}-{agent}.key", self.keys[project, agent], 0o600)
        return self.put(f"old/{project}-{agent}.json", json.dumps({"url": self.url, "token_file": str(key), "project": project,
                                                                  "agent": agent}), 0o600)

    def saved(self):
        return {name: (project.name, project.linked) for name, project in module.agent.projects().items()}

    def test_a_project_made_by_hand(self):
        folder = self.home / "code" / "app"
        folder.mkdir(parents=True)
        self.link(folder, f"claude={self.hand()}", f"codex={self.hand('bob')}")
        self.assertEqual(self.saved(), {str(folder): ("alpha", True)})
        self.setup()
        answer = module.agent.join("claude", str(folder), False)
        self.assertEqual((answer["project"], answer["agent"], answer["agents"]), ("alpha", "ann", ["ann", "bob"]))

    def test_a_folder_that_moved(self):
        self.setup()
        first, second = self.home / "code" / "one", self.home / "code" / "two"
        first.mkdir(parents=True)
        module.agent.join("claude", str(first), False)
        first.rename(second)
        self.link(second, "--project", "one")
        self.assertEqual(module.agent.join("claude", str(second), False)["project"], "one")
        self.assertEqual(self.saved(), {str(second): ("one", False)})

    def test_a_folder_that_had_another_project(self):
        self.setup()
        folder = self.home / "code" / "one"
        folder.mkdir(parents=True)
        module.agent.join("claude", str(folder), False)
        self.assertIn("belonged to one", self.link(folder, f"claude={self.hand()}"))
        self.assertEqual(self.saved(), {str(folder): ("alpha", True)})
        self.assertTrue((self.base / "projects/one/claude.key").exists())

    def test_mistakes(self):
        folder = self.home / "app"
        folder.mkdir()
        self.assertIn("different projects", self.link(folder, f"claude={self.hand()}", f"codex={self.hand('ann', 'beta')}", code=1))
        self.assertIn("NAME=FILE", self.link(folder, f"gpt={self.hand()}", code=1))
        self.assertIn("Cannot read", self.link(folder, "claude=/nowhere", code=1))
        self.assertIn("not a project folder", self.link(self.home, f"claude={self.hand()}", code=1))
        self.assertIn("No project", self.link(folder, "--project", "x", code=1))
        self.assertEqual(self.saved(), {})


if __name__ == "__main__":
    unittest.main()
