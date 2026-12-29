import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from angelia_post import store as module
from angelia_post.store import DAY, DomainError, StorageError, Store

from .support import Relay


class Case(Relay, unittest.TestCase):
    def setUp(self):
        self.make_store()

    def refused(self, text, call, *args, **kwargs):
        with self.assertRaises(DomainError) as caught:
            call(*args, **kwargs)
        self.assertIn(text, str(caught.exception))


class Keys(Case):
    def test_a_replaced_key_leaves_no_trace_of_activity(self):
        self.store.issue("alpha", "ann", rotate=True)
        self.store.revoke("alpha", "bob")
        for who in (self.ann, self.bob):
            for column in ("last_seen", "helper_seen"):
                self.store.touch(who, column)
        self.assertEqual(self.sql("SELECT last_seen, helper_seen FROM agents WHERE project='alpha' "
                                  "AND name IN ('ann', 'bob')"), [(None, None)] * 2)

    def test_rotation_and_revocation_end_the_old_key(self):
        old = self.keys["alpha", "ann"]
        new = self.store.issue("alpha", "ann", rotate=True)
        self.assertIsNone(self.store.authenticate(old))
        self.refused("revoked or rotated", self.store.inbox, self.ann)
        self.assertEqual(self.store.authenticate(new).agent, "ann")
        self.store.revoke("alpha", "ann")
        self.assertIsNone(self.store.authenticate(new))
        self.assertIsNotNone(self.store.authenticate(self.keys["beta", "ann"]))

    def test_keys_are_not_stored(self):
        everything = self.store.path.read_bytes() + b"".join(
            p.read_bytes() for p in self.store.path.parent.glob("*-wal"))
        for key in self.keys.values():
            self.assertNotIn(key.encode(), everything)

    def test_names_ignore_case(self):
        message = self.store.send(self.ann, "BOB", "s", "b")["message_id"]
        self.assertEqual(self.store.inbox(self.bob)["messages"][0]["id"], message)
        task = self.store.create_task(self.ann, "t", "d", "Bob")
        self.assertEqual(task["assignee"], "bob")
        self.refused("already exists", self.store.issue, "Alpha", "ANN")

    def test_revoking_reopens_tasks_and_frees_paths(self):
        task = self.store.create_task(self.ann, "t", "d")["task_id"]
        done = self.store.create_task(self.ann, "t2", "d")["task_id"]
        for key in (task, done):
            self.store.claim(self.bob, key)
        self.store.update_task(self.bob, done, "done")
        self.store.update_task(self.bob, task, "blocked", "waiting")
        self.store.reserve(self.bob, ["src"])
        self.assertEqual(self.store.revoke("alpha", "bob"), 1)
        shown = self.store.get_task(self.ann, task)
        self.assertEqual((shown["task"]["status"], shown["task"]["assignee"], shown["task"]["note"]),
                         ("open", None, "waiting"))
        self.assertEqual(shown["events"][0]["actor"], "@operator")
        self.assertEqual(self.store.get_task(self.ann, done)["task"]["status"], "done")
        self.store.claim(self.ann, task)
        self.store.reserve(self.ann, ["src/a"])

    def test_activity_is_written_rarely_and_never_waits(self):
        self.store.touch(self.ann)
        first = self.sql("SELECT last_seen FROM agents WHERE project='alpha' AND name='ann'")
        self.clock.forward(20)
        self.store.touch(self.ann)
        self.assertEqual(self.sql("SELECT last_seen FROM agents WHERE project='alpha' AND name='ann'"), first)
        self.clock.forward(20)
        with self.store.connect(True):
            self.store.touch(self.ann)  # must return at once, with nothing written
        self.assertEqual(self.sql("SELECT last_seen FROM agents WHERE project='alpha' AND name='ann'"), first)
        self.store.touch(self.ann)
        self.assertNotEqual(self.sql("SELECT last_seen FROM agents WHERE project='alpha' AND name='ann'"), first)


class Mail(Case):
    def test_repeated_send_is_one_message(self):
        first = self.store.send(self.ann, "bob", "s", "b", client_key="k")
        again = self.store.send(self.ann, "bob", "s", "b", client_key="k")
        self.assertEqual((again["message_id"], again["deduplicated"]), (first["message_id"], True))
        self.refused("different message", self.store.send, self.ann, "bob", "s", "changed", client_key="k")

    def test_projects_cannot_see_each_other(self):
        message = self.send()
        self.assertEqual(self.store.inbox(self.other)["messages"], [])
        self.refused("No message", self.store.ack, self.other, message)
        self.refused("No message", self.store.ack, self.ann, message)
        self.refused("No active agent", self.store.send, self.ann, "cat", "s", "b")
        self.refused("reply_to", self.store.send, self.other, "cat", "s", "b", reply_to=message)
        task = self.store.create_task(self.ann, "t", "d")["task_id"]
        self.refused("No task", self.store.get_task, self.other, task)
        self.refused("No task", self.store.claim, self.other, task)
        self.refused("No task", self.store.send, self.other, "cat", "s", "b", task_id=task)

    def test_pages_return_everything_once(self):
        sent = [self.store.send(self.ann, "bob", "s", "é" * 16000)["message_id"] for _ in range(11)]
        seen, after, pages = [], 0, 0
        while True:
            page = self.store.inbox(self.bob, after_id=after, limit=25)
            seen += [m["id"] for m in page["messages"]]
            after, pages = page["next_after_id"], pages + 1
            if not page["has_more"]:
                break
        self.assertEqual(seen, sent)
        self.assertGreater(pages, 1)
        seen, before = [], None
        while True:
            page = self.store.outbox(self.ann, before, limit=3)
            seen += [m["id"] for m in page["messages"]]
            before = page["next_before_id"]
            if not page["has_more"]:
                break
        self.assertEqual(seen, sent[::-1])

    def test_outbox_starts_with_the_latest(self):
        sent = [self.send() for _ in range(15)]
        self.assertEqual([m["id"] for m in self.store.outbox(self.ann)["messages"]], sent[:-11:-1])

    def test_a_silent_peer_does_not_block_mail_to_others(self):
        self.store.issue("alpha", "dan")
        with unittest.mock.patch.object(module, "MAX_UNREAD_PER_PEER", 3):
            messages = [self.send() for _ in range(3)]
            self.refused("3 unacknowledged", self.send)
            self.send(to="dan")
            self.store.ack(self.bob, messages[0])
            self.send()

    def test_text_is_checked(self):
        self.refused("Body", self.store.send, self.ann, "bob", "s", "x" * 16001)
        self.refused("invalid Unicode", self.store.send, self.ann, "bob", "s", "\ud800")
        self.refused("yourself", self.store.send, self.ann, "ann", "s", "b")
        self.refused("out of range", self.store.inbox, self.ann, after_id=2**70)


class Tasks(Case):
    def test_only_one_agent_can_claim(self):
        for _ in range(10):
            task = self.store.create_task(self.ann, "t", "d")["task_id"]

            def attempt(agent):
                try:
                    return self.store.claim(agent, task)
                except DomainError:
                    return None

            with ThreadPoolExecutor(8) as pool:
                won = {r["assignee"] for r in pool.map(attempt, [self.ann, self.bob] * 4) if r}
            self.assertEqual(len(won), 1)

    def test_notes_survive_and_history_is_kept(self):
        task = self.store.create_task(self.ann, "t", "d")["task_id"]
        self.store.claim(self.bob, task)
        self.store.update_task(self.bob, task, "review", "Important findings")
        self.store.update_task(self.bob, task, "done")
        shown = self.store.get_task(self.ann, task)
        self.assertEqual(shown["task"]["note"], "Important findings")
        self.assertEqual([e["status"] for e in shown["events"]], ["done", "review", "in_progress", "open"])
        self.assertEqual(shown["events"][1]["note"], "Important findings")

    def test_repeating_create_after_a_claim(self):
        first = self.store.create_task(self.ann, "t", "d", client_key="k")
        self.store.claim(self.bob, first["task_id"])
        again = self.store.create_task(self.ann, "t", "d", client_key="k")
        self.assertEqual((again["task_id"], again["status"], again["deduplicated"]),
                         (first["task_id"], "in_progress", True))
        self.refused("different content", self.store.create_task, self.ann, "t", "other", client_key="k")

    def test_transitions(self):
        task = self.store.create_task(self.ann, "t", "d")["task_id"]
        self.refused("Only the agent holding", self.store.update_task, self.ann, task, "done")
        self.store.claim(self.bob, task)
        self.assertEqual(self.store.claim(self.bob, task)["status"], "in_progress")
        self.refused("held by another", self.store.claim, self.ann, task)
        self.store.update_task(self.bob, task, "blocked")
        self.store.update_task(self.bob, task, "done")
        self.refused("nothing else", self.store.update_task, self.bob, task, "in_progress")

    def test_cancel_and_operator_actions(self):
        task = self.store.create_task(self.ann, "t", "d", "bob")["task_id"]
        self.refused("Only the agent that created", self.store.cancel_task, self.bob, task)
        self.store.claim(self.bob, task)
        self.refused("already claimed", self.store.cancel_task, self.ann, task)
        self.store.operator_task("alpha", task, "open")
        self.assertIsNone(self.store.get_task(self.ann, task)["task"]["assignee"])
        self.store.cancel_task(self.ann, task)
        self.assertEqual(self.store.cancel_task(self.ann, task)["status"], "cancelled")
        self.refused("No unfinished", self.store.operator_task, "alpha", task, "open")
        self.refused("no longer open", self.store.claim, self.bob, task)

    def test_lists_shorten_and_page(self):
        made = [self.store.create_task(self.ann, str(i), "d" * 8000)["task_id"] for i in range(7)]
        seen, before = [], None
        while True:
            page = self.store.tasks(self.bob, limit=3, before_id=before)
            seen += [t["id"] for t in page["tasks"]]
            before = page["next_before_id"]
            if not page["has_more"]:
                break
        self.assertEqual(seen, made[::-1])
        self.assertEqual((len(page["tasks"][0]["description"]), page["tasks"][0]["shortened"]), (200, True))
        self.assertEqual(len(self.store.get_task(self.bob, made[0])["task"]["description"]), 8000)

    def test_long_history_pages(self):
        task = self.store.create_task(self.ann, "t", "d")["task_id"]
        self.store.claim(self.bob, task)
        for i in range(60):
            self.store.update_task(self.bob, task, "in_progress", f"{i} " + "n" * 2900)
        seen, before = [], None
        while True:
            page = self.store.get_task(self.ann, task, before)
            seen += [e["id"] for e in page["events"]]
            before = page["next_before_event_id"]
            if not page["has_more"]:
                break
        self.assertEqual((len(seen), len(set(seen)), seen), (62, 62, sorted(seen, reverse=True)))


class Paths(Case):
    def test_peers_cannot_hold_overlapping_paths(self):
        self.store.reserve(self.ann, ["src/game"])
        for path in ("src/game", "src/game/physics.py", "src", "SRC/Game", "src/game/"):
            self.refused("held by ann", self.store.reserve, self.bob, ["README.md", path])
        self.assertEqual(len(self.store.leases(self.ann)["reservations"]), 1)  # all or nothing
        self.store.reserve(self.bob, ["src/gamepad"])
        self.store.reserve(self.other, ["src/game"])
        self.assertEqual(self.store.release(self.bob, ["src/game"])["released"], [])
        self.clock.forward(901)
        self.store.reserve(self.bob, ["src/game/physics.py"])

    def test_spelling_of_unicode_does_not_matter(self):
        self.store.reserve(self.ann, ["caf\u00e9.md"])
        self.refused("held by ann", self.store.reserve, self.bob, ["cafe\u0301.md"])

    def test_which_paths_are_allowed(self):
        self.store.reserve(self.ann, ["app/[id]/page.tsx", "a b/c"])
        for path in ("/etc", "../x", "a/./b", "a//b", "a\\b", "a/*.py", "a?", "{a}", "c:x", " a", "a /b", "a\n", ""):
            with self.assertRaises(DomainError) as caught:
                self.store.reserve(self.ann, ["fine", path])
            if path:
                self.assertIn(repr(path), str(caught.exception))

    def test_renewal_is_not_audited_and_works_at_the_limit(self):
        self.store.reserve(self.ann, ["a", "b", "c"])
        count = lambda: self.sql("SELECT COUNT(*) FROM audit WHERE action='lease.reserve'")[0][0]
        self.assertEqual(count(), 1)
        with unittest.mock.patch.object(module, "MAX_ACTIONS_PER_DAY", 1):
            self.clock.forward(600)
            until = self.store.reserve(self.ann, ["a", "b", "c"])["expires"]
            self.refused("Daily limit", self.store.reserve, self.ann, ["a", "d"])
        self.assertEqual((count(), until), (1, self.clock.time + 900))

    def test_limit_and_pages(self):
        for start in range(0, 100, 25):
            self.store.reserve(self.ann, [f"Dir{i:03}/{'x' * 490}" for i in range(start, start + 25)])
        self.refused("100 active", self.store.reserve, self.ann, ["one-more"])
        self.store.reserve(self.bob, ["one-more"])
        seen, after = [], None
        while True:
            page = self.store.leases(self.bob, after, 40)
            seen += [r["path"] for r in page["reservations"]]
            after = page["next_after_path"]
            if not page["has_more"]:
                break
        self.assertEqual((len(seen), len(set(seen))), (101, 101))


class Decisions(Case):
    def test_pages_return_every_proposal_once(self):
        made = [self.store.propose(self.ann, f"t{i}", "r")["decision_id"] for i in range(5)]
        seen, after = [], None
        for _ in range(3):
            page = self.store.decisions(self.bob, limit=2, after_id=after)
            seen += [row["id"] for row in page["decisions"]]
            after = page["next_after_id"]
        self.assertEqual(seen, made)
        self.assertFalse(page["has_more"])

    def test_only_the_operator_answers_and_only_once(self):
        made = self.store.propose(self.ann, "t", "r", client_key="k")
        self.assertTrue(self.store.propose(self.ann, "t", "r", client_key="k")["deduplicated"])
        self.refused("No waiting", self.store.resolve, "beta", made["decision_id"], "accepted", "n")
        self.store.resolve("alpha", made["decision_id"], "accepted", "Fine")
        self.refused("No waiting", self.store.resolve, "alpha", made["decision_id"], "rejected", "n")
        shown = self.store.decisions(self.bob)["decisions"][0]
        self.assertEqual((shown["status"], shown["operator_note"]), ("accepted", "Fine"))


class Limits(Case):
    def test_daily_limit_still_lets_an_agent_finish(self):
        task = self.store.create_task(self.bob, "t", "d")["task_id"]
        mine = self.store.create_task(self.ann, "t", "d")["task_id"]
        self.store.claim(self.ann, task)
        self.store.update_task(self.ann, task, "blocked")
        self.store.reserve(self.ann, ["a"])
        first = self.store.send(self.ann, "bob", "s", "b", client_key="k")["message_id"]
        mail = self.send(self.bob, "ann")
        with unittest.mock.patch.object(module, "MAX_ACTIONS_PER_DAY", 5):
            for call in (lambda: self.send(), lambda: self.store.create_task(self.ann, "t", "d"),
                         lambda: self.store.propose(self.ann, "t", "d"), lambda: self.store.claim(self.ann, mine),
                         lambda: self.store.update_task(self.ann, task, "in_progress")):
                self.refused("Daily limit", call)
            self.assertEqual(self.store.send(self.ann, "bob", "s", "b", client_key="k")["message_id"], first)
            self.store.ack(self.ann, mail)
            self.store.release(self.ann, ["a"])
            self.store.update_task(self.ann, task, "done")
            self.store.cancel_task(self.ann, mine)
            self.send(self.bob, "ann")  # only ann is over
            self.clock.forward(DAY + 1)
            self.send()

    def test_full_storage_refuses_content_only(self):
        mail = self.send()
        with self.store.connect() as c:
            self.store.max_bytes = self.store.used_bytes(c)
        self.refused("storage is full", self.send)
        self.store.ack(self.bob, mail)
        self.assertEqual(self.store.inbox(self.bob, unread_only=False)["messages"][0]["id"], mail)


class Files(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "new" / "a.sqlite3"

    def test_new_database_is_private(self):
        Store(self.path).init()
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.path.parent).st_mode), 0o700)
        self.path.chmod(0o644)  # as a restored copy may be
        with unittest.mock.patch.object(Path, "chmod"), self.assertLogs("angelia.store", "WARNING"):
            Store(self.path).init()
        with self.assertNoLogs("angelia.store"):
            Store(self.path).init()
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        Store(self.path).init()
        Store(self.path).require()

    def test_missing_database_is_not_created(self):
        with self.assertRaises(StorageError) as caught:
            Store(self.path).require()
        self.assertIn(str(self.path), str(caught.exception))
        self.assertFalse(self.path.exists())

    def test_foreign_databases_are_refused_unchanged(self):
        self.path.parent.mkdir()
        c = sqlite3.connect(self.path)
        c.executescript("CREATE TABLE theirs(x); PRAGMA user_version=1;")
        c.close()
        before = self.path.read_bytes()
        with self.assertRaises(StorageError):
            Store(self.path).init()
        self.assertEqual(self.path.read_bytes(), before)
        self.path.write_bytes(b"not a database at all, just some text" * 50)
        with self.assertRaises(StorageError):
            Store(self.path).init()

    def test_unknown_version_is_refused(self):
        Store(self.path).init()
        c = sqlite3.connect(self.path)
        c.execute("PRAGMA user_version=99")
        c.close()
        with self.assertRaisesRegex(StorageError, "99"):
            Store(self.path).init()

    def test_many_processes_can_start_at_once(self):
        code = "import sys; from angelia_post.store import Store; Store(sys.argv[1], lock_wait_ms=250).init()"
        for turn in range(4):
            path = self.path.with_name(f"{turn}.sqlite3")
            runs = [subprocess.Popen([sys.executable, "-c", code, str(path)], stderr=subprocess.PIPE)
                    for _ in range(6)]
            for run in runs:
                _, problem = run.communicate(timeout=60)
                self.assertEqual(run.returncode, 0, problem.decode())
            Store(path).require()


if __name__ == "__main__":
    unittest.main()
