import asyncio
import base64
import json
import unittest
from unittest.mock import patch

import httpx

from angelia_post import admin, signin
from angelia_post.dashboard import create_dashboard

from .support import Relay

ORIGIN = "https://relay.example.net"
API = "/dashboard/api/"


class Dashboard(Relay, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.make_store()
        self.key = "a password for tests"
        signin.issue_temporary(self.store)
        with patch.object(signin, "SCRYPT", (2, 8, 1)), self.store.connect(True) as c:
            c.execute("UPDATE operator SET temporary=NULL, password=?", (signin.make_hash(self.key),))
        self.app = create_dashboard(self.store, ORIGIN, body_seconds=0.3)

    def browser(self, **headers):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN,
                                 headers={"Origin": ORIGIN, **headers})

    async def login(self, http, key=None):
        return await http.post(API + "login", headers={
            "Authorization": "Password " + base64.b64encode((key or self.key).encode()).decode()})

    async def test_a_session(self):
        self.store.send(self.ann, "bob", "<script>", "<img onerror=x>")
        decision = self.store.propose(self.ann, "t", "r")["decision_id"]
        async with self.browser() as http:
            for path in ("", "/", "/app.js", "/style.css"):
                page = await http.get("/dashboard" + path)
                self.assertEqual(page.status_code, 200)
                self.assertIn("default-src 'none'", page.headers["content-security-policy"])
            self.assertEqual((await http.get(API + "snapshot")).status_code, 401)
            self.assertEqual((await self.login(http, self.keys["alpha", "ann"])).status_code, 401)
            answer = await self.login(http)
            for flag in ("HttpOnly", "Secure", "SameSite=strict", "Path=/dashboard"):
                self.assertIn(flag, answer.headers["set-cookie"])
            shown = await http.get(API + "snapshot?project=alpha")
            self.assertEqual(shown.json()["messages"][0]["subject"], "<script>")
            for secret in (self.key, "token_hash", self.keys["alpha", "ann"]):
                self.assertNotIn(secret, shown.text)
            self.assertEqual((await http.get(API + "snapshot?project=beta")).json()["messages"], [])
            self.assertEqual((await http.get(API + "snapshot?project=none")).status_code, 400)

            answer = await http.post(API + "decision", json={"project": "alpha", "id": decision, "status": "accepted",
                                                             "note": "Yes"})
            self.assertEqual(answer.status_code, 200)
            wake = {"project": "alpha", "agent": "bob", "enabled": True}
            bad = await http.post(API + "wake", json=wake, headers={"Origin": "https://bad.example"})
            self.assertEqual(bad.status_code, 403)
            self.assertEqual((await http.post(API + "wake", json=wake)).status_code, 200)
            self.assertTrue((await http.get(API + "snapshot")).json()["agents"][1]["wake_enabled"])
            self.assertEqual((await http.post(API + "logout")).status_code, 200)
            self.assertEqual((await http.get(API + "snapshot")).status_code, 401)
        actions = [row["action"] for row in admin.audit_list(self.store, None)]
        self.assertEqual(actions, ["dashboard.logout", "dashboard.login", "password.temporary"])

    async def test_wrong_temporary_passwords_cannot_lock_the_operator_out(self):
        with self.assertLogs("angelia.dashboard", "WARNING") as log:
            async with self.browser() as http:
                for i in range(100):
                    self.assertEqual((await self.login(http, f"rlo_{i}")).status_code, 401)
                self.assertEqual((await self.login(http)).status_code, 200)
        self.assertEqual(len(log.output), 1)

    async def test_a_recovery_ends_sessions(self):
        async with self.browser() as http:
            await self.login(http)
            signin.issue_temporary(self.store)
            self.assertEqual((await http.get(API + "snapshot")).status_code, 401)
            self.assertEqual((await self.login(http)).status_code, 401)

    async def test_a_session_that_ends_while_the_request_arrives(self):
        decision = self.store.propose(self.ann, "t", "r")["decision_id"]
        for path, data in (("wake", {"project": "alpha", "agent": "bob", "enabled": True}),
                           ("decision", {"project": "alpha", "id": decision, "status": "accepted", "note": "n"})):
            async with self.browser() as http:
                session = await signin.Passwords(self.store).login(self.key)

                async def body():
                    signin.logout(self.store, session)
                    yield json.dumps(data).encode()

                answer = await http.post(API + path, content=body(), headers={"Cookie": f"angelia_operator={session}"})
            self.assertEqual(answer.status_code, 401, path)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM wake_settings WHERE enabled=1"), [(0,)])
        self.assertEqual(self.sql("SELECT status FROM decisions"), [("proposed",)])

    async def test_waiting_proposals_stay_in_sight(self):
        waiting = self.store.propose(self.ann, "waiting", "r")["decision_id"]
        for number in range(101):
            answered = self.store.propose(self.bob, f"t{number}", "r")["decision_id"]
            self.store.resolve("alpha", answered, "accepted", "n")
        shown = admin.snapshot(self.store, "alpha")["decisions"]
        self.assertEqual((len(shown), shown[0]["id"]), (100, waiting))

    async def test_sessions_expire(self):
        async with self.browser() as http:
            await self.login(http)
            self.clock.forward(8 * 3600)
            self.assertEqual((await http.get(API + "snapshot")).status_code, 401)

    async def test_strange_requests(self):
        async with self.browser() as http:
            await self.login(http)
            with self.assertNoLogs("angelia", "ERROR"):
                for body in (b"", b"[]", b"{", b"[" * 16000, b'{"a":' * 3000, b"\xff", b"x" * 20000, b"{}",
                             b'{"project":"alpha","agent":"\\ud800","enabled":true}',
                             b'{"project":"alpha","id":"\\ud800","status":"accepted","note":"n"}'):
                    for path in ("wake", "decision"):
                        answer = await http.post(API + path, content=body)
                        self.assertEqual(answer.status_code, 400, (path, body[:40]))
                with patch("angelia_post.dashboard.json.loads", side_effect=RecursionError):  # older Pythons
                    self.assertEqual((await http.post(API + "wake", content=b"{}")).status_code, 400)
            self.assertEqual((await http.get("/dashboard", headers={"Host": "bad.example"})).status_code, 421)
            self.assertEqual((await http.get(API + "nothing")).status_code, 404)
            self.assertEqual((await http.delete(API + "snapshot")).status_code, 405)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN) as http:
            self.assertEqual((await self.login(http)).status_code, 403)  # no Origin header

    async def test_the_body_is_read_only_for_a_session_and_not_forever(self):
        reads = 0

        async def receive():
            nonlocal reads
            reads += 1
            await asyncio.sleep(60)

        async def request(path, cookie=""):
            sent = []

            async def send(message):
                sent.append(message)

            headers = [(b"host", b"relay.example.net"), (b"origin", ORIGIN.encode()), (b"cookie", cookie.encode())]
            await self.app({"type": "http", "method": "POST", "path": path.partition("?")[0], "query_string": path.partition("?")[2].encode(), "headers": headers,
                            "scheme": "https", "server": ("relay.example.net", 443)}, receive, send)
            return sent[0]["status"]

        for path in ("login", "wake", "decision", "logout", "password", "disconnect",
                     "oauth/start?provider=github&purpose=connect"):
            self.assertEqual(await request(API + path), 401)
        self.assertEqual(reads, 0)
        session = await signin.Passwords(self.store).login(self.key)
        self.assertEqual(await request(API + "wake", f"angelia_operator={session}"), 408)

    async def test_an_unexpected_error_stays_in_the_log(self):
        async with self.browser() as http:
            await self.login(http)
            with patch.object(admin, "snapshot", side_effect=RuntimeError("SECRET")), \
                    self.assertLogs("angelia.dashboard", "ERROR"):
                answer = await http.get(API + "snapshot")
        self.assertEqual((answer.status_code, json.loads(answer.text)), (500, {"error": "Internal error"}))

    def test_only_safe_addresses(self):
        for origin in ("http://relay.example.net", "relay.example.net", "https://a@relay.example.net", ORIGIN + "/x"):
            with self.assertRaises(ValueError):
                create_dashboard(self.store, origin)
        create_dashboard(self.store, "http://localhost:8765")


if __name__ == "__main__":
    unittest.main()
