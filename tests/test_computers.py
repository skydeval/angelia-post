"""Computer keys: joining projects, what they cannot do, and the upgrade that adds them."""
import json
import socket
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from angelia_post import computers, wake_rules
from angelia_post.store import DAY, SCHEMA, SCHEMA_VERSION, UPGRADES, DomainError, Store, token_hash

from .support import Relay, serve_store


def key(name):
    return "rl_" + name.ljust(43, "x")


def hashes(**keys):
    return {name: token_hash(key(value)) for name, value in keys.items()}


class Case(Relay, unittest.TestCase):
    def setUp(self):
        self.make_store(lock_wait_ms=2000)
        self.laptop = self.computer("laptop")
        self.desk = self.computer("desk")

    def computer(self, name, **options):
        return computers.authenticate(self.store, computers.issue(self.store, name, **options))

    def join(self, project="demo", by=None, **keys):
        keys = keys or {"claude": "c", "codex": "x"}
        return computers.join(self.store, by or self.laptop, {"project": project, "agents": hashes(**keys)})

    def refused(self, *args, **keys):
        with self.assertRaises(computers.Refused) as caught:
            self.join(*args, **keys)
        return caught.exception.answer

    def states(self, answer):
        return {name: agent["state"] for name, agent in answer["agents"].items()}


class Joining(Case):
    def test_the_first_join_makes_everything_and_mail_can_wait(self):
        answer = self.join()
        self.assertEqual(answer, {"project": "demo", "computer": "laptop", "created": True, "agents": {
            "claude": {"state": "ok", "wakes": True}, "codex": {"state": "ok", "wakes": True}}})
        claude = self.store.authenticate(key("c"))
        sent = self.store.send(claude, "codex", "s", "b")["message_id"]
        self.assertEqual({a["name"]: a["last_seen"] for a in self.store.agents(claude)}, {"claude": None, "codex": None})
        codex = self.store.authenticate(key("x"))
        self.assertEqual(self.store.inbox(codex)["messages"][0]["id"], sent)

    def test_repeating_it_changes_nothing(self):
        self.join()
        before = self.sql("SELECT * FROM agents"), self.sql("SELECT * FROM audit")
        wake_rules.set_wake(self.store, "demo", "codex", False)
        answer = self.join()
        self.assertFalse(answer["created"])
        self.assertEqual(answer["agents"]["codex"], {"state": "ok", "wakes": False})
        self.assertEqual(self.sql("SELECT * FROM agents"), before[0])
        self.assertEqual(len(self.sql("SELECT * FROM audit")), len(before[1]) + 1)  # set_wake's own

    def test_a_key_is_never_replaced_or_brought_back(self):
        self.join()
        self.assertEqual(self.states(self.join(claude="c", codex="stolen")), {"claude": "ok", "codex": "taken"})
        new = self.store.issue("demo", "codex", rotate=True)
        self.assertEqual(self.states(self.join(codex="x")), {"codex": "taken"})
        self.assertEqual(self.store.authenticate(new).agent, "codex")
        self.store.revoke("demo", "claude")
        self.assertEqual(self.states(self.join(claude="c", third="t")), {"claude": "taken", "third": "ok"})
        for dead in ("c", "x", "stolen"):
            self.assertIsNone(self.store.authenticate(key(dead)))

    def test_other_projects_are_out_of_reach(self):
        self.join()
        self.assertEqual(self.refused("demo", self.desk, eve="e")["by"], "computer")
        answer = self.refused("alpha", eve="e")
        self.assertEqual((answer["code"], answer["by"]), ("project_taken", "operator"))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM agents WHERE name='eve'"), [(0,)])

    def test_a_hash_in_use_elsewhere_makes_no_project(self):
        self.join()
        for keys in ({"claude": "c"}, {"one": "new", "two": "new"}):
            self.assertEqual(self.refused("second", **keys)["code"], "agent_taken")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM projects WHERE id='second'"), [(0,)])
        self.assertEqual(self.states(self.join("demo", other="c")), {"other": "taken"})

    def test_requests_are_checked(self):
        good = hashes(claude="c")
        for request in ([], {"project": "demo"}, {"project": "demo", "agents": {}}, {"project": "demo", "agents": []},
                        {"project": "-x", "agents": good}, {"project": 5, "agents": good},
                        {"project": "demo", "agents": {"Claude": good["claude"]}},
                        {"project": "demo", "agents": {"claude": good["claude"].upper()}},
                        {"project": "demo", "agents": {"claude": None}}, {"project": "demo", "agents": {"claude": key("c")}},
                        {"project": "demo", "agents": good, "more": 1},
                        {"project": "demo", "agents": hashes(**{f"a{n}": str(n) for n in range(9)})}):
            with self.assertRaises(DomainError, msg=request):
                computers.join(self.store, self.laptop, request)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM projects"), [(2,)])
        self.assertEqual(computers.join(self.store, self.laptop, {}), {"computer": "laptop", "wakes": True})

    def test_limits(self):
        self.join("full", **{f"a{n}": f"a{n}" for n in range(8)})
        answer = self.join("full", a1="a1", ninth="n")  # the others carry on
        self.assertEqual(self.states(answer), {"a1": "ok", "ninth": "full"})
        self.assertIn("8 agents", answer["problem"])
        self.assertIsNone(self.store.authenticate(key("n")))
        for turn in range(6):
            self.join(f"more{turn}", **{f"b{n}": f"b{turn}{n}" for n in range(8)})
        self.join("last", **{f"c{n}": f"c{n}" for n in range(4)})
        with self.assertRaisesRegex(DomainError, "60 agents"):
            self.join("over", d="d")
        self.join("full", a1="a1")  # nothing new, so still fine
        self.join("theirs", self.desk, d="d")
        self.clock.forward(DAY)
        self.join("over", e="e")
        self.store.max_bytes = 1
        with self.assertRaisesRegex(DomainError, "full"):
            self.join("none", f="f")
        self.join("full", a1="a1")

    def test_agents_at_once(self):
        with ThreadPoolExecutor(6) as pool:
            answers = list(pool.map(lambda _: self.join(), range(6)))
        self.assertEqual([a["created"] for a in answers].count(True), 1)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM agents WHERE project='demo'"), [(2,)])

    def test_it_does_not_count_against_an_agent_of_that_name(self):
        claude = self.computer("claude")
        self.join("own", claude, claude="c")
        self.assertEqual(self.sql("SELECT DISTINCT actor FROM audit WHERE project='own'"), [("@computer:claude",)])


class Operator(Case):
    def test_rotating_keeps_the_projects(self):
        self.join()
        computers.revoke(self.store, "laptop")
        with self.assertRaisesRegex(DomainError, "revoked"):
            self.join()
        self.assertTrue(self.store.authenticate(key("c")))
        token = computers.issue(self.store, "laptop", rotate=True)
        self.assertEqual(self.states(self.join(by=computers.authenticate(self.store, token))), {"claude": "ok", "codex": "ok"})
        with self.assertRaisesRegex(DomainError, "revoked"):
            self.join()
        self.assertNotIn(token, json.dumps(self.sql("SELECT * FROM computers")))
        computers.revoke(self.store, "laptop")
        self.assertIsNone(computers.authenticate(self.store, token))

    def test_revoking_with_agents(self):
        self.join()
        self.join("theirs", self.desk, claude="d")
        self.assertEqual(computers.revoke(self.store, "laptop", agents=True), 2)
        self.assertIsNone(self.store.authenticate(key("c")))
        self.assertTrue(self.store.authenticate(key("d")))
        self.assertTrue(self.store.authenticate(self.keys["alpha", "ann"]))

    def test_names(self):
        for action in (lambda: computers.issue(self.store, "laptop"), lambda: computers.issue(self.store, "none", rotate=True),
                       lambda: computers.revoke(self.store, "none"), lambda: computers.set_wake(self.store, "none", True)):
            with self.assertRaises(DomainError):
                action()
        self.join()
        self.assertEqual([(c["name"], c["projects"]) for c in computers.listing(self.store)], [("desk", 0), ("laptop", 1)])


class Wakes(Case):
    def test_one_switch(self):
        self.join()
        self.assertEqual(computers.set_wake(self.store, "laptop", False), 2)
        self.assertEqual(self.join("next", claude="n")["agents"]["claude"]["wakes"], False)
        self.assertEqual(self.join()["agents"]["claude"]["wakes"], False)
        self.assertEqual(computers.set_wake(self.store, "laptop", True), 3)
        self.assertEqual(self.join()["agents"]["claude"]["wakes"], True)
        quiet = self.computer("quiet", wakes=False)
        self.assertEqual(self.join("calm", quiet, claude="q")["agents"]["claude"]["wakes"], False)

    def exchange(self, minutes, pairs):
        """Every pair answers each other as fast as it is woken. Returns how many wakes that took."""
        wakes = 0
        for _ in range(minutes):
            for one, two in pairs:
                for sender, receiver in ((one, two), (two, one)):
                    message = self.store.send(sender, receiver.agent, "s", "b")["message_id"]
                    claim = wake_rules.claim(self.store, receiver, "console")
                    if claim["state"] == "claimed":
                        wakes += 1
                        wake_rules.report(self.store, receiver, claim["delivery_id"], "notified")
                    self.store.ack(receiver, message)
            self.clock.forward(61)
        return wakes

    def pairs(self, count, by, prefix):
        found = []
        for number in range(count):
            one, two = f"{prefix}{number}c", f"{prefix}{number}x"
            self.join(f"{prefix}{number}", by, claude=one, codex=two)
            found.append((self.store.authenticate(key(one)), self.store.authenticate(key(two))))
        return found

    def test_all_projects_of_a_computer_share_a_limit(self):
        mine = self.pairs(4, self.laptop, "p")
        self.assertEqual(self.exchange(30, mine[:1]), 24)  # the limit of each agent
        self.assertEqual(self.exchange(20, mine), 24)      # 48 in all
        theirs = self.pairs(1, self.desk, "q")
        self.assertEqual(self.exchange(5, theirs), 10)
        for name in ("ann", "bob"):
            wake_rules.set_wake(self.store, "alpha", name, True)
        self.assertEqual(self.exchange(5, [(self.ann, self.bob)]), 10)  # made by hand

    def test_the_daily_limit(self):
        mine = self.pairs(4, self.laptop, "p")
        total = 0
        for _ in range(12):
            total += self.exchange(20, mine)
            self.clock.forward(3600)
        self.assertEqual(total, 300)


class Upgrade(unittest.TestCase):
    def shape(self, path):
        c = sqlite3.connect(path)
        try:
            tables = [row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE "
                                                  "'sqlite_%' ORDER BY name")]
            return {t: [tuple(r)[1:] for r in c.execute(f"PRAGMA table_info({t})")] for t in tables}
        finally:
            c.close()

    def test_a_version_3_database_becomes_the_same_as_a_new_one(self):
        with tempfile.TemporaryDirectory() as folder:
            old, new = Path(folder) / "old.sqlite3", Path(folder) / "new.sqlite3"
            Store(new).init()
            Store(old).init()
            before = Store(old)
            before.project_create("kept")
            bob = before.issue("kept", "bob")
            before.send(before.authenticate(before.issue("kept", "ann")), "bob", "s", "old mail")
            wake_rules.set_wake(before, "kept", "bob", True)
            c = sqlite3.connect(old)
            c.executescript("PRAGMA foreign_keys=OFF; DROP TABLE computers; DROP TABLE projects; "
                            "CREATE TABLE projects (id TEXT PRIMARY KEY, created INTEGER NOT NULL); "
                            "INSERT INTO projects VALUES('kept', 1); PRAGMA user_version=3;")
            c.close()
            store = Store(old)
            store.init()
            self.assertEqual(self.shape(old), self.shape(new))
            self.assertIn(SCHEMA_VERSION, UPGRADES)
            self.assertTrue(SCHEMA)
            store.project_create("by-hand")
            self.assertEqual(store.inbox(store.authenticate(bob))["messages"][0]["body"], "old mail")
            with store.connect() as c:
                self.assertEqual([tuple(r) for r in c.execute("SELECT * FROM wake_settings")], [("kept", "bob", 1)])
                self.assertEqual(c.execute("PRAGMA foreign_key_check").fetchall(), [])
            laptop = computers.authenticate(store, computers.issue(store, "laptop"))
            for project in ("kept", "by-hand"):
                with self.assertRaises(computers.Refused):
                    computers.join(store, laptop, {"project": project, "agents": hashes(eve="e")})


class Http(Case):
    def setUp(self):
        super().setUp()
        self.token = computers.issue(self.store, "laptop", rotate=True)
        self.base = serve_store(self, body_seconds=0.5, allowed_hosts=["relay.example.net"])
        self.http = httpx.Client(trust_env=False, timeout=10)
        self.addCleanup(self.http.close)

    def post(self, body=None, token=None, path="/join", **headers):
        return self.http.post(self.base + path, content=json.dumps({} if body is None else body), headers={
            "Authorization": "Bearer " + (token or self.token), "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream", **headers})

    def test_join_and_its_answers(self):
        self.assertEqual(self.post().json(), {"computer": "laptop", "wakes": True})
        body = {"project": "demo", "agents": hashes(claude="c")}
        answer = self.post(body)
        self.assertEqual((answer.status_code, answer.json()["created"]), (200, True))
        self.assertEqual(answer.headers["cache-control"], "no-store")
        taken = self.post({"project": "alpha", "agents": hashes(claude="n")})
        self.assertEqual((taken.status_code, taken.json()["code"]), (409, "project_taken"))
        self.assertEqual(self.post({"project": "demo"}).status_code, 400)
        self.assertEqual(self.post(body, Host="relay.example.net").status_code, 200)

    def test_each_key_works_only_at_its_own_address(self):
        self.assertEqual(self.post(token=self.keys["alpha", "ann"]).status_code, 401)
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "whoami", "arguments": {}}}
        self.assertEqual(self.post(call, path="/mcp").status_code, 401)
        self.assertEqual(self.post(call, self.keys["alpha", "ann"], "/mcp").status_code, 200)
        self.assertEqual(self.post(token="rlc_" + "x" * 43).status_code, 401)

    def test_what_is_refused(self):
        self.assertEqual(self.post(Origin="https://example.com").status_code, 403)
        self.assertEqual(self.post(Host="evil.example.com").status_code, 421)
        self.assertEqual(self.http.get(self.base + "/join", headers={"Authorization": "Bearer " + self.token}).status_code, 405)
        self.assertEqual(self.post({"project": "x" * 5000}).status_code, 413)
        answer = self.http.post(self.base + "/join", content=b"[" * 4000, headers={
            "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        self.assertEqual(answer.status_code, 400)

    def test_a_slow_body_and_the_rate(self):
        host, port = self.base.removeprefix("http://").split(":")
        with socket.create_connection((host, int(port)), timeout=10) as s:
            s.sendall(f"POST /join HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {self.token}\r\n"
                      "Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{".encode())
            self.assertIn(b" 408 ", s.recv(300))
        codes = [self.post().status_code for _ in range(125)]
        self.assertEqual(codes[0], 200)
        self.assertEqual(codes[-1], 429)


if __name__ == "__main__":
    unittest.main()
