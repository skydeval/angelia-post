import unittest
from concurrent.futures import ThreadPoolExecutor

from angelia_post import admin, wake_rules
from angelia_post.store import DAY, DomainError

from .support import Relay


class Wakes(Relay, unittest.TestCase):
    def setUp(self):
        self.make_store()
        wake_rules.set_wake(self.store, "alpha", "bob", True)

    def claim(self):
        return wake_rules.claim(self.store, self.bob, "console")

    def state(self):
        return self.claim()["state"]

    def report(self, claim, status):
        return wake_rules.report(self.store, self.bob, claim["delivery_id"], status)["status"]

    def taken(self, status="submitted"):
        claim = self.claim()
        self.assertEqual(claim["state"], "claimed")
        self.report(claim, status)
        return claim

    def test_off_until_the_operator_allows_it(self):
        self.send(self.bob, "ann")
        self.assertEqual(wake_rules.claim(self.store, self.ann, "console"), {"state": "disabled"})
        self.send()
        self.store.issue("alpha", "bob", rotate=True)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM wake_settings"), [(0,)])

    def test_a_claim_reveals_only_ids(self):
        message = self.send()
        claim = self.claim()
        self.assertEqual(set(claim), {"state", "delivery_id", "message_id"})
        self.assertEqual(claim["message_id"], message)

    def test_a_burst_is_one_wake(self):
        for _ in range(5):
            self.send()
        self.taken()
        self.clock.forward(3599)
        self.assertEqual(self.state(), "pending")
        self.clock.forward(1)
        self.taken()  # one reminder, because the mail is still unread
        for _ in range(50):
            self.clock.forward(3600)
            self.assertEqual(self.state(), "empty")

    def test_older_mail_left_behind_gets_the_reminder(self):
        self.send()
        newest = self.send()
        self.taken()
        self.store.ack(self.bob, newest)
        self.clock.forward(600)
        self.assertEqual(self.state(), "pending")
        self.clock.forward(3000)
        self.assertEqual(self.state(), "claimed")

    def test_spaced_mail_to_a_closed_client_does_not_pile_up(self):
        wakes = 0
        for _ in range(20):  # one message every two minutes, never read
            self.send()
            claim = self.claim()
            if claim["state"] == "claimed":
                self.report(claim, "submitted")
                wakes += 1
            self.clock.forward(120)
        self.assertEqual(wakes, 1)
        self.clock.forward(3600)
        self.assertEqual(self.state(), "claimed")

    def test_new_mail_after_reading_wakes_again(self):
        message = self.send()
        self.taken()
        self.store.ack(self.bob, message)
        self.clock.forward(61)
        self.assertEqual(self.state(), "empty")
        self.send()
        self.assertEqual(self.state(), "claimed")

    def test_lost_claim_answer_is_tried_again(self):
        self.send()
        self.claim()  # the answer never arrives
        self.clock.forward(299)
        self.assertEqual(self.state(), "pending")
        self.clock.forward(1)
        self.assertEqual(self.state(), "claimed")
        self.assertEqual(self.sql("SELECT status FROM wakes ORDER BY created"), [("abandoned",), ("claimed",)])

    def test_unknown_results_stop_after_three(self):
        self.send()
        tries = 0
        for _ in range(100):
            claim = self.claim()
            if claim["state"] == "claimed":
                tries += 1
                self.report(claim, "uncertain")
            self.clock.forward(600)
        self.assertEqual(tries, 3)
        self.assertTrue(admin.snapshot(self.store, "alpha")["agents"][1]["wake_stopped"])
        self.send()
        self.assertEqual(self.state(), "claimed")

    def test_a_reminder_with_unknown_results_shows_as_stopped(self):
        self.send()
        self.taken()
        for _ in range(3):
            self.clock.forward(3600)
            self.taken("uncertain")
        self.clock.forward(3600)
        self.assertEqual(self.state(), "empty")
        self.assertTrue(admin.snapshot(self.store, "alpha")["agents"][1]["wake_stopped"])

    def test_refusals_slow_down_but_never_stop(self):
        self.send()
        start, tries = self.clock.time, []
        for _ in range(6 * 60 * 12):  # twelve hours, every ten seconds
            claim = self.claim()
            if claim["state"] == "claimed":
                tries.append(self.clock.time - start)
                self.report(claim, "failed")
            self.clock.forward(10)
        self.assertEqual(tries[:5], [0, 60, 360, 1260, 4860])
        self.assertEqual(len(tries), 15)
        self.assertLessEqual(max(b - a for a, b in zip(tries, tries[1:])), 3610)
        self.clock.forward(3600)
        self.taken()
        self.clock.forward(600)
        self.assertEqual(self.state(), "pending")

    def test_refusals_do_not_use_the_budget(self):
        for _ in range(20):
            message = self.send()
            self.taken("failed")
            self.store.ack(self.bob, message)
            self.clock.forward(61)
        self.send()
        self.assertEqual(self.state(), "claimed")

    def answer(self):
        """One wake that is read at once, as in a conversation."""
        message = self.send()
        state = self.claim()
        if state["state"] == "claimed":
            self.report(state, "submitted")
        self.store.ack(self.bob, message)
        return state["state"]

    def test_hourly_and_daily_budget(self):
        start = self.clock.time
        hour = [self.answer() for _ in range(50) if self.clock.forward(65) is None]
        self.assertEqual(hour.count("claimed"), 12)
        self.clock.forward(3600)
        wakes = 12
        while self.clock.time < start + DAY - 400:
            wakes += self.answer() == "claimed"
            self.clock.forward(65)
        self.assertEqual(wakes, 96)
        resumes = admin.snapshot(self.store, "alpha")["agents"][1]["wake_resumes"]
        self.assertGreater(resumes, self.clock.time)
        self.clock.time = resumes
        self.assertEqual(self.answer(), "claimed")

    def test_an_agent_at_work_is_not_interrupted(self):
        self.store.touch(self.bob)
        self.send()
        self.assertEqual(self.state(), "pending")
        self.clock.forward(60)
        self.assertEqual(self.state(), "claimed")

    def test_reports(self):
        self.send()
        claim = self.claim()
        self.clock.forward(301)
        second = self.claim()
        self.assertEqual(self.report(claim, "submitted"), "submitted")  # late, but it did arrive
        self.assertEqual(self.report(claim, "failed"), "submitted")  # settled, so nothing changes
        self.assertEqual(self.report(second, "failed"), "failed")
        self.assertEqual(wake_rules.report(self.store, self.ann, claim["delivery_id"], "failed")["status"], "unknown")
        self.assertEqual(wake_rules.report(self.store, self.bob, "nope", "failed")["status"], "unknown")
        with self.assertRaises(DomainError):
            self.report(claim, "claimed")

    def test_two_helpers_get_one_wake(self):
        for _ in range(10):
            self.send()
            with ThreadPoolExecutor(6) as pool:
                states = list(pool.map(lambda _: self.state(), range(6)))
            self.assertEqual(states.count("claimed"), 1)
            with self.store.connect(True) as c:
                c.execute("DELETE FROM wakes")

    def test_peers_can_see_whether_a_helper_runs(self):
        listening = lambda: {a["name"]: a["listening"] for a in self.store.agents(self.ann)}
        self.assertEqual(listening(), {"ann": "off", "bob": "no"})
        self.claim()
        self.assertEqual(listening()["bob"], "yes")
        self.assertEqual(self.store.send(self.ann, "bob", "s", "b", client_key="k")["recipient_listening"], "yes")
        repeat = self.store.send(self.ann, "bob", "s", "b", client_key="k")
        self.assertEqual((repeat["deduplicated"], repeat["recipient_listening"]), (True, "yes"))
        self.clock.forward(151)
        self.assertEqual(self.store.send(self.ann, "bob", "s", "b")["recipient_listening"], "no")
        self.assertEqual(self.sql("SELECT last_seen FROM agents WHERE project='alpha' AND name='bob'"), [(None,)])


class Prune(Relay, unittest.TestCase):
    def setUp(self):
        self.make_store()

    def test_only_old_finished_records_go(self):
        wake_rules.set_wake(self.store, "alpha", "bob", True)
        self.store.issue("alpha", "dan")
        unread, read, to_dan = self.send(), self.send(), self.send(to="dan")
        self.store.ack(self.bob, read)
        done, open_ = (self.store.create_task(self.ann, "t", "d")["task_id"] for _ in range(2))
        self.store.cancel_task(self.ann, done)
        self.store.propose(self.ann, "t", "r")
        for _ in range(2):
            claim = wake_rules.claim(self.store, self.bob, "console")
            wake_rules.report(self.store, self.bob, claim["delivery_id"], "submitted")
            self.clock.forward(3600)
        self.store.revoke("alpha", "dan")
        self.clock.forward(10 * DAY)
        fresh = self.send()
        self.store.ack(self.bob, fresh)

        plan = admin.prune(self.store, 9, dry_run=True)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM messages"), [(4,)])
        self.assertEqual(admin.prune(self.store, 9), plan)
        self.assertEqual(self.sql("SELECT id FROM messages ORDER BY id"), [(unread,), (fresh,)])
        self.assertEqual(self.sql("SELECT id FROM tasks"), [(open_,)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM task_events WHERE task_id=?", done), [(0,)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM decisions"), [(1,)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM wakes"), [(2,)])
        self.assertEqual(wake_rules.claim(self.store, self.bob, "console")["state"], "empty")
        with self.assertRaises(DomainError):
            admin.prune(self.store, 1)

    def test_wakes_that_stopped_stay_stopped(self):
        wake_rules.set_wake(self.store, "alpha", "bob", True)
        self.send()
        for _ in range(3):
            claim = wake_rules.claim(self.store, self.bob, "console")
            wake_rules.report(self.store, self.bob, claim["delivery_id"], "uncertain")
            self.clock.forward(3600)
        self.clock.forward(10 * DAY)
        admin.prune(self.store, 9)
        self.assertEqual(wake_rules.claim(self.store, self.bob, "console")["state"], "empty")

    def test_many_batches(self):
        with self.store.connect(True) as c:
            c.executemany("INSERT INTO audit(project, actor, action, target, created) VALUES('alpha','x','y','z',?)",
                          [(1,)] * 1000)
        self.assertEqual(admin.prune(self.store, 2)["audit"], 1000)


if __name__ == "__main__":
    unittest.main()
