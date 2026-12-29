import asyncio
import base64
import json
import socket
import sqlite3
import time
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from angelia_post import server
from angelia_post.signin import issue_temporary

from .support import Relay, serve_store


class Case(Relay, unittest.IsolatedAsyncioTestCase):
    options = {}

    def setUp(self):
        self.make_store(lock_wait_ms=250)
        self.base = serve_store(self, **self.options)
        self.url = self.base + "/mcp"

    def headers(self, project="alpha", name="ann", **more):
        return {"Authorization": "Bearer " + self.keys[project, name], "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream", **more}

    @asynccontextmanager
    async def client(self, project="alpha", name="ann"):
        async with httpx.AsyncClient(headers={"Authorization": "Bearer " + self.keys[project, name]}, timeout=30,
                                     trust_env=False) as http:
            async with streamable_http_client(self.url, http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session

    async def tool(self, session, name, **arguments):
        result = await session.call_tool(name, arguments)
        self.assertFalse(result.isError, result.content)
        return result.structuredContent or json.loads(result.content[0].text)

    async def tool_error(self, session, name, **arguments):
        result = await session.call_tool(name, arguments)
        self.assertTrue(result.isError, result.content)
        return result.content[0].text

    async def raw(self, http, tool="whoami", headers=None, **arguments):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        return await http.post(self.url, json=body, headers=headers or self.headers())


class Conversation(Case):
    async def test_two_agents_work_together(self):
        async with self.client() as ann, self.client(name="bob") as bob, self.client("beta") as other:
            names = {t.name for t in (await ann.list_tools()).tools}
            self.assertEqual(len(names), 21)
            self.assertFalse([n for n in names if "resolve" in n or "issue" in n or "revoke" in n])
            for tool in (await ann.list_tools()).tools:
                self.assertTrue(tool.description, tool.name)
            who = await asyncio.gather(*(self.tool(s, "whoami") for s in (ann, bob, other) for _ in range(5)))
            self.assertEqual([(w["project"], w["agent"]) for w in who],
                             [("alpha", "ann")] * 5 + [("alpha", "bob")] * 5 + [("beta", "ann")] * 5)

            waiting = asyncio.create_task(self.tool(bob, "wait_for_messages", timeout_seconds=10))
            await asyncio.sleep(0.3)
            sent = await self.tool(ann, "send_message", recipient="Bob", subject="s", body="Hello", client_key="1")
            self.assertEqual((await waiting)["messages"][0]["body"], "Hello")
            self.assertEqual((await self.tool(other, "inbox"))["messages"], [])
            # Old unread mail does not end a wait for something newer.
            newer = await self.tool(bob, "wait_for_messages", timeout_seconds=1, after_id=sent["message_id"])
            self.assertTrue(newer["timed_out"])
            await self.tool(bob, "acknowledge", message_id=sent["message_id"])
            self.assertTrue((await self.tool(ann, "outbox"))["messages"][0]["acked"])

            task = (await self.tool(ann, "create_task", title="t", description="d", assignee="bob"))["task_id"]
            await self.tool(bob, "claim_task", task_id=task)
            await self.tool(bob, "update_task", task_id=task, status="review", note='{"passed": 12}')
            await self.tool(bob, "update_task", task_id=task, status="done")
            self.assertEqual((await self.tool(ann, "get_task", task_id=task))["task"]["note"], '{"passed": 12}')
            await self.tool(bob, "reserve_paths", paths=["src"])
            self.assertIn("held by bob", await self.tool_error(ann, "reserve_paths", paths=["src/a"]))
            self.assertEqual((await self.tool(ann, "list_reservations"))["reservations"][0]["path"], "src")

    async def test_errors_are_readable_and_say_nothing_internal(self):
        async with self.client() as ann:
            self.assertIn("No message", await self.tool_error(ann, "acknowledge", message_id=999))
            self.assertIn("out of range", await self.tool_error(ann, "acknowledge", message_id=2**70))
            with patch.object(self.store, "agents", side_effect=RuntimeError("SECRET /path")), \
                    self.assertLogs("angelia", "ERROR"):
                text = await self.tool_error(ann, "list_agents")
            self.assertIn("Internal error", text)
            self.assertNotIn("SECRET", text)

    async def test_largest_pages_stay_small_enough_for_clients(self):
        for _ in range(8):
            self.store.send(self.ann, "bob", "s", 'é"\n' * 5333)
        for start in range(0, 90, 30):
            self.store.reserve(self.ann, [f"{i}" for i in range(start, start + 30)])
        async with self.client(name="bob") as bob:
            for name in ("inbox", "list_reservations"):
                result = await bob.call_tool(name, {"limit": 25})
                self.assertLess(len(result.content[0].text), 50_000, name)


class Access(Case):
    async def test_who_gets_in(self):
        async with httpx.AsyncClient(trust_env=False) as http:
            self.assertEqual((await http.post(self.url, json={})).status_code, 401)
            for value in ("Bearer nope", "Bearer rl_" + "x" * 43, "Basic abc", "Bearer", "Bearer rl_\u00e9".encode("latin-1")):
                self.assertEqual((await http.post(self.url, json={}, headers={"Authorization": value})).status_code, 401)
            self.assertEqual((await self.raw(http)).status_code, 200)
            self.assertEqual((await self.raw(http, headers=self.headers(Origin="https://bad.example"))).status_code, 403)
            self.assertEqual((await self.raw(http, headers=self.headers(Host="bad.example"))).status_code, 421)
            for method in ("GET", "DELETE", "PUT"):
                answer = await http.request(method, self.url, headers=self.headers())
                self.assertEqual((answer.status_code, answer.headers["allow"]), (405, "POST"))
                self.assertEqual((await http.request(method, self.url)).status_code, 401)
            self.assertEqual((await http.get(self.base + "/dashboard")).status_code, 404)
            self.assertEqual((await http.get(self.base + "/healthz")).json(), {"status": "ok"})
            big = await http.post(self.url, content=b"x" * 200_000, headers=self.headers())
            self.assertEqual(big.status_code, 413)
            self.store.revoke("alpha", "ann")
            self.assertEqual((await self.raw(http)).status_code, 401)

    async def test_rate(self):
        async with httpx.AsyncClient(trust_env=False) as http:
            with patch.object(server, "CALLS_PER_MINUTE", 5), patch.object(server, "REQUESTS_PER_MINUTE", 12):
                answers = [await self.raw(http) for _ in range(14)]
                self.assertEqual([a.status_code for a in answers], [200] * 12 + [429] * 2)
                slow = [a.json()["result"].get("isError", False) for a in answers[:12]]
                self.assertEqual(slow, [False] * 5 + [True] * 7)
                self.assertRegex(answers[5].json()["result"]["content"][0]["text"], r"Wait \d+ s")
                self.assertEqual((await self.raw(http, headers=self.headers(name="bob"))).status_code, 200)

    async def test_one_busy_key_does_not_block_another(self):
        limits = httpx.Limits(max_connections=100)
        async with httpx.AsyncClient(trust_env=False, limits=limits, timeout=30) as http:
            with patch.object(server, "MAX_WAITING", 99), patch.object(server, "MAX_IN_FLIGHT", 4):
                waits = [asyncio.create_task(self.raw(http, "wait_for_messages", timeout_seconds=2)) for _ in range(4)]
                await asyncio.sleep(0.5)
                self.assertEqual((await self.raw(http)).status_code, 429)
                self.assertEqual((await self.raw(http, headers=self.headers(name="bob"))).status_code, 200)
                await asyncio.gather(*waits)
                self.assertEqual((await self.raw(http)).status_code, 200)

    async def test_only_two_waits(self):
        async with httpx.AsyncClient(trust_env=False, timeout=30) as http:
            waits = [asyncio.create_task(self.raw(http, "wait_for_messages", timeout_seconds=1)) for _ in range(3)]
            texts = [(await w).text for w in waits]
            self.assertEqual(sum("already waiting" in t for t in texts), 1)
            self.assertNotIn("already waiting", (await self.raw(http, "wait_for_messages", timeout_seconds=1)).text)

    async def test_a_locked_database_does_not_freeze_the_server(self):
        async with httpx.AsyncClient(trust_env=False, timeout=30) as http:
            lock = sqlite3.connect(self.store.path, isolation_level=None)
            try:
                lock.execute("BEGIN IMMEDIATE")
                start = time.monotonic()
                write, health, read = await asyncio.gather(
                    self.raw(http, "send_message", recipient="bob", subject="s", body="b"),
                    http.get(self.base + "/healthz"), self.raw(http, "inbox"))
                self.assertLess(time.monotonic() - start, 2)
            finally:
                lock.close()
            self.assertIn("busy", write.json()["result"]["content"][0]["text"])
            self.assertEqual((health.status_code, read.status_code), (200, 200))
            self.assertFalse(read.json()["result"].get("isError", False))


def slow_request(base, path, headers):
    host, port = base.removeprefix("http://").split(":")
    s = socket.create_connection((host, int(port)), timeout=10)
    lines = [f"POST {path} HTTP/1.1", f"Host: {host}:{port}", "Content-Length: 100",
             *(f"{k}: {v}" for k, v in headers.items()), "", "{"]
    s.sendall("\r\n".join(lines).encode())
    return s


class Slow(Relay, unittest.TestCase):
    def setUp(self):
        self.make_store(lock_wait_ms=250)

    def test_strangers_cannot_hold_the_relay_or_the_dashboard(self):
        base = serve_store(self, dashboard_origin="http://localhost")
        key = base64.b64encode(issue_temporary(self.store)[0].encode()).decode()
        page = {"Host": "localhost", "Origin": "http://localhost"}
        held = [slow_request(base, "/mcp", {}) for _ in range(100)]
        host, port = base.removeprefix("http://").split(":")
        for _ in range(100):
            s = socket.create_connection((host, int(port)), timeout=10)
            s.sendall(b"POST /dashboard/api/login HTTP/1.1\r\nHost: localhost\r\nOrigin: http://localhost\r\n"
                      b"Content-Length: 100\r\n\r\n{")
            held.append(s)
        self.addCleanup(lambda: [s.close() for s in held])
        with httpx.Client(trust_env=False, timeout=5) as http:
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "whoami", "arguments": {}}}
            answer = http.post(base + "/mcp", json=body, headers={
                "Authorization": "Bearer " + self.keys["alpha", "ann"], "Accept": "application/json, text/event-stream"})
            self.assertEqual(answer.status_code, 200)
            answer = http.post(base + "/dashboard/api/login", headers={**page, "Authorization": "Password " + key})
            self.assertEqual(answer.status_code, 200)
        for s in (held[0], held[-1]):  # answered straight away, without waiting for the rest
            self.assertIn(b" 401 ", s.recv(200))

    def test_an_agent_that_hangs_up_is_not_an_error(self):
        base = serve_store(self)
        with self.assertNoLogs(level="ERROR"):
            s = slow_request(base, "/mcp", {"Authorization": "Bearer " + self.keys["alpha", "ann"],
                                            "Content-Type": "application/json",
                                            "Accept": "application/json, text/event-stream"})
            time.sleep(0.3)
            s.close()
            time.sleep(0.5)

    def test_a_body_that_keeps_coming_is_cut_off(self):
        sent = []

        async def receive():
            await asyncio.sleep(0)
            return {"type": "http.request", "body": b"x", "more_body": True}

        async def send(message):
            sent.append(message)

        async def inner(scope, receive, send):
            while True:
                await receive()

        asyncio.run(asyncio.wait_for(server._with_deadline(inner, {"type": "http"}, receive, send, 0.2), 3))
        self.assertEqual(sent[0]["status"], 408)

    def test_an_agents_slow_body_is_cut_off(self):
        base = serve_store(self, body_seconds=0.5)
        s = slow_request(base, "/mcp", {"Authorization": "Bearer " + self.keys["alpha", "ann"],
                                        "Content-Type": "application/json",
                                        "Accept": "application/json, text/event-stream"})
        self.addCleanup(s.close)
        start = time.monotonic()
        self.assertIn(b" 408 ", s.recv(300))
        self.assertLess(time.monotonic() - start, 3)


if __name__ == "__main__":
    unittest.main()
