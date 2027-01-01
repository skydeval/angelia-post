"""Passwords, connected accounts and sessions, with a stand-in for GitHub and atproto."""
import asyncio
import base64
import hashlib
import json
import sqlite3
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from angelia_post import admin, oauth, signin
from angelia_post.dashboard import create_dashboard
from angelia_post.store import COMPUTERS, SCHEMA, SIGN_IN_TABLES, Store, StorageError

from .support import Relay

ORIGIN = "https://relay.example.net"
API = "/dashboard/api/"
FIRST = "correct horse battery"
SECOND = "Zoë likes a long walk"
DID = "did:plc:" + "a" * 24
SECRET = "PROVIDER-TEXT"


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Providers:
    """Answers `fetch` like GitHub, a handle, plc.directory, a PDS and its authorization server."""

    def __init__(self):
        self.calls, self.user, self.sub, self.scope = [], 42, DID, "atproto"
        self.changes, self.token = {}, {}
        self.challenge = self.hold = None

    def __call__(self, url, end, *, form=None, headers=None):
        self.calls.append((url, form, headers))
        if self.hold:
            self.hold()
        place = url.split("?")[0]
        if place in self.changes:
            return self.changes[place]
        answer = lambda value, status=200, **more: (status, {"content-type": "application/json", **more},
                                                    json.dumps(value).encode())
        if place == "https://github.com/login/oauth/access_token":
            good = form["code"] == "good" and form["client_secret"] == "s3cret" and self.verified(form)
            return answer({"access_token": "gho_x"} if good else {"error": SECRET})
        if place == "https://api.github.com/user":
            return answer({"id": self.user, "login": "Sky"})
        if place == "https://sky.example.com/.well-known/atproto-did":
            return 200, {"content-type": "text/plain"}, DID.encode() + b"\n"
        if place == "https://plc.directory/" + DID:
            return answer({"id": DID, "alsoKnownAs": ["at://sky.example.com"], "service": [
                {"id": "#atproto_pds", "type": "AtprotoPersonalDataServer", "serviceEndpoint": "https://pds.example"}]})
        if place == "https://pds.example/.well-known/oauth-protected-resource":
            return answer({"authorization_servers": ["https://auth.example"]})
        if place == "https://auth.example/.well-known/oauth-authorization-server":
            return answer({"issuer": "https://auth.example", "authorization_endpoint": "https://auth.example/authorize",
                           "token_endpoint": "https://auth.example/token",
                           "pushed_authorization_request_endpoint": "https://auth.example/par"})
        if place in ("https://auth.example/par", "https://auth.example/token"):
            if self.proof(headers["DPoP"], place).get("nonce") != "n1":
                return answer({"error": "use_dpop_nonce"}, 400, **{"dpop-nonce": "n1"})
            if place.endswith("par"):
                self.challenge = form["code_challenge"]
                return answer({"request_uri": "urn:x:1"}, 201)
            if form["code"] != "good" or not self.verified(form):
                return answer({"error": SECRET}, 400)
            return answer({"access_token": "t", "token_type": "DPoP", "sub": self.sub, "scope": self.scope, **self.token})
        return answer({}, 404)

    def verified(self, form):
        return self.challenge == oauth.b64(hashlib.sha256(form["code_verifier"].encode()).digest())

    @staticmethod
    def proof(token, url):
        head, claims, signature = token.split(".")
        jwk, raw, claims_read = json.loads(unb64(head))["jwk"], unb64(signature), json.loads(unb64(claims))
        point = ec.EllipticCurvePublicNumbers(*(int.from_bytes(unb64(jwk[n]), "big") for n in "xy"), ec.SECP256R1())
        point.public_key().verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                                  f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
        assert (claims_read["htm"], claims_read["htu"]) == ("POST", url)
        return claims_read


class Case(Relay, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fast = patch.object(signin, "SCRYPT", (2, 8, 1))  # one test uses the real one
        fast.start()
        self.addCleanup(fast.stop)
        self.make_store()
        self.temporary, _ = signin.issue_temporary(self.store)
        self.providers = Providers()
        self.app = create_dashboard(self.store, ORIGIN, body_seconds=0.3, fetch=self.providers)

    def browser(self):
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.addAsyncCleanup(http.aclose)
        return http

    async def login(self, http, password):
        value = base64.b64encode(password.encode()).decode()
        return await http.post(API + "login", headers={"Authorization": "Password " + value})

    async def status(self, http):
        return (await http.get(API + "snapshot")).status_code

    async def ready(self):
        """A browser that has set the first password."""
        http = self.browser()
        await self.login(http, self.temporary)
        self.assertEqual((await http.post(API + "password", json={"new": FIRST})).status_code, 200)
        return http

    async def start(self, http, provider, purpose="connect", **data):
        fields = {"github": {"client_id": "Iv1.x", "secret": "s3cret"}, "atproto": {"handle": "@Sky.example.com"}}
        data = {**fields[provider], "password": FIRST, **data} if purpose == "connect" else {}
        return await http.post(f"{API}oauth/start?provider={provider}&purpose={purpose}", json=data)

    async def back(self, http, provider, started, **changes):
        """The provider sends the browser back. Returns the word it ends with."""
        url = started.json()["url"]
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        form = next((call[1] for call in reversed(self.providers.calls) if call[1] and "state" in call[1]), None)
        if provider == "github":
            self.providers.challenge = query["code_challenge"]
        state = query["state"] if provider == "github" else form["state"]
        params = {"state": state, "code": "good", **({"iss": "https://auth.example"} if provider == "atproto" else {})}
        params = {k: v for k, v in {**params, **changes}.items() if v is not None}
        answer = await http.get(f"/dashboard/oauth/callback/{provider}", params=params)
        self.assertEqual(answer.status_code, 303)
        self.assertNotIn(SECRET, answer.headers["location"])
        return answer.headers["location"].removeprefix("/dashboard")

    async def connect(self, http, provider, **changes):
        started = await self.start(http, provider)
        self.assertEqual(started.status_code, 200, started.text)
        return await self.back(http, provider, started, **changes)


class PasswordTests(Case):
    async def test_the_temporary_password_only_sets_a_password(self):
        http = self.browser()
        self.assertEqual((await self.login(http, self.temporary)).status_code, 200)
        for method, path in (("GET", "snapshot"), ("GET", "settings"), ("POST", "wake"), ("POST", "disconnect"),
                             ("POST", "oauth/start?provider=github&purpose=connect")):
            answer = await http.request(method, API + path, json={} if method == "POST" else None)
            self.assertEqual((answer.status_code, answer.json()["code"]), (403, "password_required"), path)
        for bad in ("short", "x" * 257, self.temporary, "\ud800" * 20, None, 5):
            answer = await http.post(API + "password", content=json.dumps({"new": bad}))
            self.assertEqual(answer.status_code, 400, bad)
        other = self.browser()
        await self.login(other, self.temporary)
        self.assertEqual((await http.post(API + "password", json={"new": FIRST})).status_code, 200)
        self.assertEqual(await self.status(http), 200)
        self.assertEqual(await self.status(other), 401)
        self.assertEqual((await self.login(other, self.temporary)).status_code, 401)
        self.assertEqual((await self.login(other, FIRST)).status_code, 200)
        self.assertEqual(await self.status(other), 200)

    async def test_the_temporary_password_expires(self):
        http, late = self.browser(), self.browser()
        self.clock.forward(3599)
        self.assertEqual((await self.login(http, self.temporary)).status_code, 200)
        self.clock.forward(1)
        answer = await self.login(late, self.temporary)
        self.assertEqual(answer.status_code, 401)
        self.assertIn("expired", answer.json()["error"])
        self.assertEqual((await http.post(API + "password", json={"new": FIRST})).status_code, 200)

        self.temporary, _ = signin.issue_temporary(self.store)
        await self.login(late, self.temporary)
        self.clock.forward(3600)  # and so does a setup that was never finished
        self.assertEqual((await late.post(API + "password", json={"new": SECOND})).status_code, 401)

    async def test_change(self):
        http, other = await self.ready(), self.browser()
        await self.login(other, FIRST)
        wrong = await http.post(API + "password", json={"current": "x" * 20, "new": SECOND})
        self.assertEqual(wrong.status_code, 400)
        decomposed = SECOND.replace("ë", "e\u0308")
        self.assertEqual((await http.post(API + "password", json={"current": FIRST, "new": decomposed})).status_code, 200)
        self.assertEqual((await self.status(http), await self.status(other)), (200, 401))
        self.assertEqual((await self.login(other, FIRST)).status_code, 401)
        self.assertEqual((await self.login(other, SECOND)).status_code, 200)

    async def test_guessing_stops_but_the_operator_gets_through(self):
        http, stranger = await self.ready(), self.browser()
        await self.connect(http, "github")
        with patch.object(signin, "matches", wraps=signin.matches) as hashed, \
                self.assertLogs("angelia.dashboard", "WARNING"):
            answers = [(await self.login(stranger, "wrong password " + str(n))).status_code for n in range(15)]
            self.assertEqual(answers, [401] * 10 + [429] * 5)
            self.assertEqual(hashed.call_count, 10)
        self.assertEqual((await self.login(stranger, FIRST)).status_code, 429)
        changed = await http.post(API + "password", json={"current": FIRST, "new": SECOND})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(await self.back(stranger, "github", await self.start(stranger, "github", "signin")), "")
        self.assertEqual(await self.status(stranger), 200)
        key, _ = signin.issue_temporary(self.store)
        self.assertEqual((await self.login(stranger, key)).status_code, 200)

    async def test_guesses_that_arrive_together(self):
        await self.ready()
        with patch.object(signin, "matches", side_effect=lambda *a: time.sleep(0.02)) as hashed, \
                self.assertLogs("angelia.dashboard", "WARNING"):
            await asyncio.gather(*(self.login(self.browser(), "wrong password") for _ in range(30)))
        self.assertEqual(hashed.call_count, 10)

    async def test_right_passwords_cost_nothing(self):
        await self.ready()
        for _ in range(15):
            self.assertEqual((await self.login(self.browser(), FIRST)).status_code, 200)

    async def test_a_recovery_meanwhile_wins(self):
        http = await self.ready()
        real = signin.matches

        def recover(*args):
            self.temporary, _ = signin.issue_temporary(self.store)
            return real(*args)

        with patch.object(signin, "matches", recover):
            self.assertEqual((await self.login(self.browser(), FIRST)).status_code, 401)
        limited = self.browser()
        await self.login(limited, self.temporary)
        stolen = signin.make_hash(FIRST)

        def recover_again(*args):
            self.temporary, _ = signin.issue_temporary(self.store)
            return stolen

        with patch.object(signin, "make_hash", recover_again):
            self.assertEqual((await limited.post(API + "password", json={"new": FIRST})).status_code, 401)
        self.assertEqual((await self.login(self.browser(), FIRST)).status_code, 401)
        self.assertEqual((await self.login(http, self.temporary)).status_code, 200)

    def test_the_real_hash(self):
        with patch.object(signin, "SCRYPT", (2**15, 8, 3)):
            stored = signin.make_hash(FIRST)
        self.assertTrue(signin.matches(FIRST, stored))
        self.assertFalse(signin.matches(SECOND, stored))
        self.assertNotIn(FIRST, stored)


class AccountTests(Case):
    async def test_connect_and_sign_in(self):
        http, other = await self.ready(), self.browser()
        await self.login(other, FIRST)
        for provider in ("github", "atproto"):
            self.assertEqual((await self.start(self.browser(), provider, "signin")).status_code, 400)
            self.assertEqual(await self.connect(http, provider), "#connected")
            guest = self.browser()
            started = await self.start(guest, provider, "signin")
            for hint in ("Sky", "sky.example.com", "login="):
                self.assertNotIn(hint, started.json()["url"])
            if provider == "atproto":
                hints = [form.get("login_hint") for _, form, _ in self.providers.calls if form and "state" in form]
                self.assertEqual((hints[0], hints[-1]), ("sky.example.com", None))
            for flag in ("HttpOnly", "Secure", "SameSite=lax", "Path=/dashboard/oauth"):
                self.assertIn(flag, started.headers["set-cookie"])
            self.assertEqual(await self.back(guest, provider, started), "")
            self.assertEqual(await self.status(guest), 200)
        self.assertEqual(await self.status(other), 401)  # connecting ends other sessions
        self.assertEqual((await other.get(API + "signin")).json(), {"accounts": ["github", "atproto"]})
        settings = await guest.get(API + "settings")
        self.assertEqual(settings.json()["accounts"]["atproto"]["name"], "sky.example.com")
        self.assertNotIn("s3cret", settings.text)

        self.assertEqual((await http.post(API + "disconnect", json={"provider": "github", "password": "no"})).status_code, 400)
        self.assertEqual((await http.post(API + "disconnect", json={"provider": "github", "password": FIRST})).status_code, 200)
        self.assertEqual((await self.status(http), await self.status(guest)), (200, 401))
        self.assertEqual((await self.start(guest, "github", "signin")).status_code, 400)

    async def test_only_the_connected_account(self):
        http = await self.ready()
        for provider in ("github", "atproto"):
            await self.connect(http, provider)
        self.providers.user, self.providers.sub = 43, "did:plc:" + "b" * 24
        for provider in ("github", "atproto"):
            guest = self.browser()
            word = await self.back(guest, provider, await self.start(guest, provider, "signin"))
            self.assertEqual((word, await self.status(guest)), ("#wrong-account", 401))

    async def test_answers_that_do_not_fit(self):
        http = await self.ready()
        for provider in ("github", "atproto"):
            for change, word in (({"state": "x"}, "#refused"), ({"code": "bad"}, "#refused"), ({"code": None}, "#refused"),
                                 ({"error": "access_denied"}, "#cancelled"), ({"error": SECRET}, "#refused")):
                self.assertEqual(await self.connect(http, provider, **change), word, (provider, change))
        for change in ({"iss": "https://evil.example"}, {"iss": None}):
            self.assertEqual(await self.connect(http, "atproto", **change), "#refused")
        self.providers.scope = "other"
        self.assertEqual(await self.connect(http, "atproto"), "#refused")
        self.assertEqual(signin.accounts(self.store), {})

    async def test_an_attempt_works_once_and_not_for_long(self):
        http = await self.ready()
        started = await self.start(http, "github")
        cookie = http.cookies["angelia_attempt"]
        put_back = lambda: http.cookies.set("angelia_attempt", cookie, "relay.example.net", "/dashboard/oauth")
        self.assertEqual(await self.back(http, "atproto", await self.start(http, "atproto"), state="x"), "#refused")
        http.cookies.delete("angelia_attempt") if "angelia_attempt" in http.cookies else None
        put_back()
        self.assertEqual(await self.back(http, "github", started), "#connected")
        self.assertNotIn("angelia_attempt", http.cookies)
        self.assertEqual(await self.back(http, "github", started), "#expired")
        put_back()
        self.assertEqual(await self.back(http, "github", started), "#expired")
        started = await self.start(http, "github")
        cookie = {"Cookie": "angelia_attempt=" + http.cookies["angelia_attempt"]}  # a browser may keep it too long
        state = parse_qs(urlsplit(started.json()["url"]).query)["state"][0]
        with patch("angelia_post.dashboard.time.time", return_value=time.time() + 601):
            late = await self.browser().get("/dashboard/oauth/callback/github", params={"state": state, "code": "good"},
                                            headers=cookie)
        self.assertEqual(late.headers["location"], "/dashboard#expired")
        http.cookies.set("angelia_attempt", "junk", "relay.example.net", "/dashboard/oauth")
        self.assertEqual(await self.back(http, "github", started), "#expired")

    async def test_a_connect_needs_its_session_to_the_end(self):
        http = await self.ready()
        started = await self.start(http, "github")
        await http.post(API + "logout")
        self.assertEqual(await self.back(http, "github", started), "#expired")
        self.assertEqual(signin.accounts(self.store), {})
        self.assertEqual((await self.start(http, "github")).status_code, 401)
        await self.login(http, FIRST)
        self.assertEqual((await self.start(http, "github", password="wrong")).status_code, 400)

    async def test_recovery_closes_account_sign_in_until_a_password_is_set(self):
        http = await self.ready()
        await self.connect(http, "github")
        guest = self.browser()
        started = await self.start(guest, "github", "signin")
        key, left = signin.issue_temporary(self.store)
        self.assertEqual(left, [{"provider": "github", "name": "Sky"}])
        self.assertEqual((await guest.get(API + "signin")).json(), {"accounts": []})
        self.assertEqual(await self.back(guest, "github", started), "#wrong-account")
        self.assertEqual((await self.start(guest, "github", "signin")).status_code, 400)
        self.assertEqual(signin.issue_temporary(self.store, disconnect=True)[1], [])

    async def test_strangers_cannot_get_in_the_way_of_a_connect(self):
        http = await self.ready()
        await self.connect(http, "atproto")
        release = asyncio.Event()
        loop = asyncio.get_running_loop()
        self.providers.hold = lambda: asyncio.run_coroutine_threadsafe(release.wait(), loop).result(10)
        held = [asyncio.create_task(self.start(self.browser(), "atproto", "signin")) for _ in range(3)]
        await asyncio.sleep(0.2)
        self.assertEqual((await self.start(self.browser(), "atproto", "signin")).status_code, 429)
        self.providers.hold = None
        self.assertEqual(await self.connect(http, "github"), "#connected")
        release.set()
        self.assertEqual([answer.status_code for answer in await asyncio.gather(*held)], [200] * 3)

    async def test_an_incomplete_token_answer_connects_nothing(self):
        http = await self.ready()
        for changes in ({"access_token": None}, {"access_token": ""}, {"access_token": 5}, {"token_type": "Bearer"},
                        {"token_type": None}, {"error": "x"}):
            self.providers.token = changes
            self.assertEqual(await self.connect(http, "atproto"), "#refused", changes)
        self.assertEqual(signin.accounts(self.store), {})
        self.providers.token = {"token_type": "dpop"}
        self.assertEqual(await self.connect(http, "atproto"), "#connected")

    async def test_used_attempts_are_limited(self):
        http = await self.ready()
        await self.connect(http, "github")
        for _ in range(100):
            guest = self.browser()
            await self.back(guest, "github", await self.start(guest, "github", "signin"), code="bad")
            await self.back(guest, "github", await self.start(guest, "github", "signin"), code=None)
        self.assertLess(len(self.app.sign_in.used), 70)

    async def test_bad_documents(self):
        http = await self.ready()
        reply = lambda value, kind="application/json", status=200: (status, {"content-type": kind}, json.dumps(value).encode())
        plc, pds = "https://plc.directory/" + DID, "https://pds.example/.well-known/oauth-protected-resource"
        auth = "https://auth.example/.well-known/oauth-authorization-server"
        document = json.loads(self.providers(plc, 0)[2])
        server = json.loads(self.providers(auth, 0)[2])
        for changed in ({"id": "did:plc:" + "b" * 24}, {"alsoKnownAs": ["at://other.example"]}):
            self.providers.changes = {plc: reply({**document, **changed})}
            self.assertEqual((await self.start(http, "atproto")).status_code, 400, changed)
        for place, answer in (
                              (plc, reply([])), (plc, reply({"id": DID, "alsoKnownAs": ["at://sky.example.com"], "service": 5})),
                              (pds, reply({"authorization_servers": ["http://auth.example"]})), (pds, reply({}, "text/html")),
                              (pds, reply({"authorization_servers": ["https://auth.example"]}, status=203)),
                              (auth, reply({**server, "issuer": "https://other.example"})),
                              (auth, reply({**server, "token_endpoint": "http://auth.example/token"})), (auth, (200, {"content-type": "application/json"}, b"[" * 60000)),
                              ("https://auth.example/par", reply({"error": SECRET}, status=400))):
            self.providers.changes = {place: answer}
            started = await self.start(http, "atproto")
            self.assertIn(started.status_code, (400, 502), (place, answer))
            self.assertIsNone(started.cookies.get("angelia_attempt"))
            self.assertNotIn(SECRET, started.text)
        self.providers.changes = {}
        for handle in ("nodots", "a b.example", "https://x.example", "", "x.example/y", "127.0.0.1", "did:web:a/b", "did:key:z"):
            self.assertEqual((await self.start(http, "atproto", handle=handle)).status_code, 400, handle)
        for secret in ("", "a b", "x\ny", "é"):
            self.assertEqual((await self.start(http, "github", secret=secret)).status_code, 400)

    async def test_an_unexpected_error_is_a_word_and_not_in_the_log(self):
        http = await self.ready()
        started = await self.start(http, "github")
        self.providers.hold = lambda: 1 / 0
        with self.assertLogs("angelia.dashboard", "ERROR") as log:
            self.assertEqual(await self.back(http, "github", started), "#refused")
        self.assertEqual(log.output, ["ERROR:angelia.dashboard:Unexpected error in a sign-in: ZeroDivisionError"])

    async def test_metadata(self):
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN)
        self.addAsyncCleanup(http.aclose)
        answer = await http.get("/dashboard/oauth/client-metadata.json")
        self.assertEqual((answer.status_code, answer.headers["content-type"]), (200, "application/json"))
        self.assertEqual(answer.json()["client_id"], ORIGIN + "/dashboard/oauth/client-metadata.json")
        self.assertEqual(answer.json()["redirect_uris"], [ORIGIN + "/dashboard/oauth/callback/atproto"])
        local = create_dashboard(self.store, "http://localhost:8765", fetch=self.providers)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=local), base_url="http://localhost:8765") as http:
            self.assertEqual((await http.get("/dashboard/oauth/client-metadata.json")).status_code, 401)


class Outgoing(unittest.TestCase):
    def test_only_public_addresses(self):
        for address in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1", "::1", "fd00::1", "fe80::1%eth0",
                        "::ffff:127.0.0.1", "2002:7f00:1::", "64:ff9b::7f00:1", "224.0.0.1", "0.0.0.0"):
            self.assertFalse(oauth.is_public(address), address)
        for address in ("140.82.112.3", "2606:4700::1111"):
            self.assertTrue(oauth.is_public(address), address)

    def test_a_name_with_one_private_address_is_refused(self):
        found = [(2, 1, 6, "", (ip, 443)) for ip in ("140.82.112.3", "10.0.0.1")]
        with patch.object(oauth.socket, "getaddrinfo", return_value=found), \
                patch.object(oauth.socket, "create_connection") as opened, self.assertRaises(oauth.Failure):
            oauth.fetch("https://x.example/", time.monotonic() + 5)
        opened.assert_not_called()

    def test_only_https_on_the_usual_port(self):
        for url in ("http://x.example/", "https://x.example:8443/", "https://a:b@x.example/", "https:///x", "https://x.example:z/"):
            with patch.object(oauth, "connect") as opened, self.assertRaises(oauth.Failure):
                oauth.fetch(url, time.monotonic() + 5)
            opened.assert_not_called()

    def test_large_and_slow_answers(self):
        import socket
        import threading
        ok = b"HTTP/1.1 200 OK\r\n"
        for start, piece, pause, count, limit in (
                (ok + b"Content-Length: 163840\r\n\r\n", b"x" * 8192, 0, 20, 10),  # whole and quick, only too large
                (ok + b"Content-Length: 1000000\r\n\r\n", b"x", 0.1, 30, 0.5),
                (ok + b"X: ", b"x", 0.1, 30, 0.5)):
            ours, theirs = socket.socketpair()

            def answer():
                try:
                    theirs.recv(4096)
                    theirs.sendall(start)
                    for _ in range(count):
                        theirs.sendall(piece)
                        time.sleep(pause)
                except OSError:
                    pass

            threading.Thread(target=answer, daemon=True).start()
            began = time.monotonic()
            with patch.object(oauth, "connect", return_value=ours), self.assertRaises(oauth.Failure):
                oauth.fetch("https://x.example/", time.monotonic() + limit)
            self.assertLess(time.monotonic() - began, 2)
            theirs.close()


class Upgrade(Relay, unittest.TestCase):
    def old_database(self):
        """As the version before made it."""
        self.make_store()
        path = self.store.path.with_name("old.sqlite3")
        with sqlite3.connect(path) as c:
            for statement in SCHEMA:
                if statement not in (*SIGN_IN_TABLES, COMPUTERS):
                    c.execute(statement.replace(", computer TEXT REFERENCES computers(name)", ""))
            c.execute("CREATE TABLE operator_key (singleton INTEGER PRIMARY KEY CHECK(singleton = 1), digest TEXT NOT NULL)")
            c.execute("CREATE TABLE operator_sessions (digest TEXT PRIMARY KEY, expires INTEGER NOT NULL)")
            c.execute("INSERT INTO projects VALUES('kept', 1)")
            c.execute("INSERT INTO operator_key VALUES(1, ?)", (signin.token_hash("rlo_old"),))
            c.execute("INSERT INTO operator_sessions VALUES('x', 9999999999)")
            c.execute(f"PRAGMA application_id={0x414E4750}")
            c.execute("PRAGMA user_version=1")
        c.close()
        return Store(path, clock=self.clock)

    def test_an_old_database(self):
        old = self.old_database()
        with self.assertRaisesRegex(StorageError, "Start the server once"):
            old.require()
        old.init()
        old.init()
        old.require()
        with self.assertRaisesRegex(signin.Denied, "expired"):  # nobody knows how old it is
            signin.login_temporary(old, "rlo_old")
        session = signin.login_temporary(old, signin.issue_temporary(old)[0])
        self.assertEqual(signin.session_kind(old, session), "limited")
        self.assertEqual([p["id"] for p in admin.snapshot(old, None)["projects"]], ["kept"])
        layouts = []
        for store in (old, self.store):
            with store.connect() as c:
                layouts.append([tuple(row) for row in c.execute("SELECT name, sql FROM sqlite_master ORDER BY name")])
        self.assertEqual(*layouts)

    def test_a_failed_upgrade_changes_nothing(self):
        old = self.old_database()
        with patch.dict("angelia_post.store.UPGRADES", {2: ["DROP TABLE operator_sessions", "nonsense"]}), \
                self.assertRaises(sqlite3.Error):
            old.init()
        old.init()


if __name__ == "__main__":
    unittest.main()
