"""The connector as a real process, against a relay that the tests stop, start and break."""
import http.client
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import uvicorn

from angelia_post import connect, server

from .support import Relay
from .update_connect import relay_tools

FILE = Path(connect.__file__)


def listening_socket(port=0):
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    return sock


def data(result):
    return result.get("structuredContent") or json.loads(result["content"][0]["text"])


class Front(BaseHTTPRequestHandler):
    """Stands where a proxy would. server.mode decides what goes wrong."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        tool = json.loads(body)["params"]["name"]
        mode = "pass" if tool == "whoami" and self.server.mode != "hang all" else self.server.mode
        self.server.seen.append(tool)
        if mode.startswith("hang"):
            self.server.held.append(self.connection)
            self.server.release.wait(20)
            self.close_connection = True
            return
        if mode == "redirect":
            return self.reply(307, b"", Location=self.server.elsewhere)
        if mode.isdigit():
            return self.reply(int(mode), b"secret detail")
        if mode == "refuse":
            return self.reply(200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": connect.failure("Busy.")}).encode())
        started = False
        link = http.client.HTTPConnection("127.0.0.1", self.server.behind, timeout=30)
        link.request("POST", "/mcp", body, {k: v for k, v in self.headers.items() if k.lower() != "host"})
        answer = link.getresponse()
        data = answer.read()
        link.close()
        if mode == "drop":
            self.close_connection = True
            return
        if mode == "trickle":  # each piece arrives in time, the whole does not
            self.send_response(200)
            started = True
            for number in range(10):
                self.send_header(f"X-{number}", "")
                self.flush_headers()
                time.sleep(0.2)
        self.reply(answer.status, data, started)

    def reply(self, status, data, started=False, **headers):
        if not started:
            self.send_response(status)
        for name, value in {"Content-Length": str(len(data)), **headers}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)


class Client:
    """The part of a coding agent that starts the connector."""

    def __init__(self, test, config, setup="", **constants):
        start = "import sys; sys.path.insert(0, sys.argv.pop(1)); import connect as c; "
        start += "".join(f"c.{name} = {value!r}; " for name, value in constants.items()) + setup + "c.main()"
        # Proxy settings that would break every call if they were used.
        env = {**os.environ, "http_proxy": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9"}
        self.process = subprocess.Popen([sys.executable, "-c", start, str(FILE.parent), "--config", str(config)],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.answers, self.raw, self.count = {}, [], 0
        self.arrived = threading.Condition()
        threading.Thread(target=self.read, daemon=True).start()
        test.addCleanup(self.close)

    def read(self):
        for line in self.process.stdout:
            with self.arrived:
                self.raw.append(line)
                message = json.loads(line)
                self.answers.setdefault(message["id"], []).append(message)
                self.arrived.notify_all()

    def write(self, data: bytes):
        self.process.stdin.write(data + b"\n")
        self.process.stdin.flush()

    def ask(self, method, **params):
        self.count += 1
        self.write(json.dumps({"jsonrpc": "2.0", "id": self.count, "method": method, "params": params}).encode())
        return self.count

    def wait(self, key, seconds=20):
        with self.arrived:
            if not self.arrived.wait_for(lambda: key in self.answers, seconds):
                raise AssertionError(f"no answer to {key}")
            return self.answers[key][0]

    def start(self, tool, **arguments):
        return self.ask("tools/call", name=tool, arguments=arguments)

    def result(self, key, seconds=20):
        return self.wait(key, seconds)["result"]

    def call(self, tool, **arguments):
        result = self.result(self.start(tool, **arguments))
        if result.get("isError"):
            raise AssertionError(result["content"][0]["text"])
        return data(result)

    def error(self, tool, **arguments):
        result = self.result(self.start(tool, **arguments))
        if not result.get("isError"):
            raise AssertionError(result)
        return result["content"][0]["text"]

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            try:
                pipe.close()
            except OSError:
                pass


class Case(Relay, unittest.TestCase):
    def setUp(self):
        self.make_store()
        self.folder = self.store.path.parent
        with listening_socket() as sock:
            self.port = sock.getsockname()[1]
        self.relay = None
        self.addCleanup(self.stop)
        self.config, self.key_file = self.folder / "ann.json", self.folder / "ann.key"
        self.write_key(self.keys["alpha", "ann"])
        self.write_config()

    def write_private(self, path, text):
        path.write_text(text)
        path.chmod(0o600)

    def write_key(self, key):
        self.write_private(self.key_file, key + "\n")

    def write_config(self, port=None, **changes):
        self.write_private(self.config, json.dumps({
            "url": f"http://127.0.0.1:{port or self.port}/mcp", "token_file": str(self.key_file),
            "project": "alpha", "agent": "Ann", **changes}))

    def start(self):
        sock = listening_socket(self.port)
        logging.getLogger().setLevel(logging.WARNING)  # the SDK turns on INFO
        relay = uvicorn.Server(uvicorn.Config(server.create_app(self.store), log_level="critical", access_log=False,
                                              timeout_graceful_shutdown=1))
        thread = threading.Thread(target=relay.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        self.relay = (relay, thread, sock)
        while not relay.started:
            time.sleep(0.01)

    def stop(self):
        if self.relay:
            relay, thread, sock = self.relay
            relay.should_exit = True
            thread.join(10)
            sock.close()
            self.relay = None

    def front(self, mode):
        front = ThreadingHTTPServer(("127.0.0.1", 0), Front)
        front.daemon_threads = True
        front.handle_error = lambda *args: None  # the connector hangs up when time is over
        front.mode, front.seen, front.held, front.behind = mode, [], [], self.port
        front.release = threading.Event()
        threading.Thread(target=front.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

        def close():
            front.release.set()
            front.shutdown()
            front.server_close()

        self.addCleanup(close)
        self.write_config(front.server_port)
        return front

    def client(self, setup="", **constants):
        return Client(self, self.config, setup, **{"RETRY_FOR": 1, "PAUSES": (0.1,), **constants})

    def stored(self):
        return self.sql("SELECT subject, client_key FROM messages")

    MAIL = {"recipient": "bob", "subject": "s", "body": "b"}


class Recovery(Case):
    def test_starts_without_a_relay_and_works_once_it_is_up(self):
        client = self.client()
        hello = client.wait(client.ask("initialize", protocolVersion="2025-06-18"), 5)["result"]
        self.assertEqual(hello["protocolVersion"], "2025-06-18")
        self.assertEqual(len(client.wait(client.ask("tools/list"), 5)["result"]["tools"]), 21)
        error = client.error("send_message", **self.MAIL)
        self.assertIn("cannot be reached", error)
        self.assertIn("Nothing was sent", error)
        self.start()
        self.assertEqual(client.call("whoami")["agent"], "ann")
        self.stop()
        self.assertIn("does not need a restart", client.error("inbox"))
        self.start()
        self.assertEqual(client.call("inbox")["messages"], [])
        self.assertIsNone(client.process.poll())

    def test_a_send_waits_out_a_restart(self):
        client = self.client(RETRY_FOR=10)
        key = client.start("send_message", **self.MAIL)
        time.sleep(0.5)
        self.assertNotIn(key, client.answers)
        self.start()
        self.assertFalse(client.result(key)["isError"])
        self.assertEqual(len(self.stored()), 1)

    def test_a_restart_during_a_wait(self):
        self.start()
        client = self.client(RETRY_FOR=10)
        client.call("whoami")
        key = client.start("wait_for_messages", timeout_seconds=6)
        time.sleep(0.5)
        self.stop()
        self.start()
        self.send(self.bob, "ann")
        self.assertEqual(len(data(client.result(key))["messages"]), 1)

    def test_corrections_work_on_the_next_call(self):
        self.start()
        self.write_config(url="https://127.0.0.1/wrong")
        client = self.client()
        self.assertIn("url in", client.error("whoami"))
        self.write_config(agent="bob")
        self.assertIn("another project or agent", client.error("send_message", **self.MAIL))
        self.assertEqual(self.stored(), [])
        self.write_config()
        self.assertEqual(client.call("whoami")["agent"], "ann")
        new = self.store.issue("alpha", "ann", rotate=True)
        self.assertIn("refused the key", client.error("whoami"))
        self.write_key(self.keys["alpha", "bob"])  # a mixed-up key must not send as someone else
        self.assertIn("another project or agent", client.error("send_message", **self.MAIL))
        self.assertEqual(self.stored(), [])
        self.write_key(new)
        self.assertEqual(client.call("whoami")["agent"], "ann")

    def test_bad_files_are_explained(self):
        self.start()
        self.config.unlink()
        client = self.client()
        self.assertIn("Cannot read", client.error("whoami"))
        self.write_private(self.config, '{"url": ')
        self.assertIn("not valid JSON", client.error("whoami"))
        self.write_private(self.config, '["url"]')
        self.assertIn("must set", client.error("whoami"))
        self.write_config()
        self.key_file.chmod(0o644)
        self.assertIn("chmod 600", client.error("whoami"))
        self.write_key("not a key")
        self.assertIn("no agent key", client.error("whoami"))
        self.write_key(self.keys["alpha", "ann"])
        self.config.chmod(0o666)
        self.assertIn("chmod 600", client.error("whoami"))
        self.config.chmod(0o644)
        self.assertEqual(client.call("whoami")["agent"], "ann")


    def test_files_of_another_user_are_refused(self):
        with patch.object(connect.os, "geteuid", return_value=os.geteuid() + 1), \
                self.assertRaisesRegex(connect.Problem, "another user"):
            connect.read_private(str(self.config), 0o022)
        self.assertIn("url", connect.read_private(str(self.config), 0o022))


class Faults(Case):
    def setUp(self):
        super().setUp()
        self.start()

    def test_ended_calls_let_go_of_the_network(self):
        front = self.front("hang all")
        client = self.client(DEADLINE=1)
        first = client.start("inbox")
        while len(front.held) < 1:
            time.sleep(0.02)
        client.write(json.dumps({"method": "notifications/cancelled", "params": {"requestId": first}}).encode())
        front.held[0].settimeout(0.8)  # sooner than the deadline
        self.assertEqual(front.held[0].recv(1), b"")
        self.assertIn("took too long", client.error("inbox"))
        front.held[1].settimeout(3)
        self.assertEqual(front.held[1].recv(1), b"")

    def test_workers_that_cannot_let_go_are_limited(self):
        front = self.front("hang all")
        client = self.client("c.hang_up = lambda sock: None; ", MAX_WORKERS=2)
        for number in (1, 2):
            key = client.start("inbox")
            while len(front.held) < number:
                time.sleep(0.02)
            client.write(json.dumps({"method": "notifications/cancelled", "params": {"requestId": key}}).encode())
        self.assertIn("Too many calls", client.error("inbox"))
        front.mode = "pass"
        front.release.set()
        end = time.monotonic() + 5
        while client.result(client.start("inbox")).get("isError"):
            self.assertLess(time.monotonic(), end)
            time.sleep(0.05)

    def test_a_proxy_without_a_relay(self):
        front = self.front("502")
        client = self.client(RETRY_FOR=10)
        key = client.start("send_message", **self.MAIL)
        while front.seen.count("send_message") < 2:
            time.sleep(0.02)
        front.mode = "pass"
        self.assertFalse(client.result(key)["isError"])
        self.assertEqual(len(self.stored()), 1)

    def test_a_lost_answer_does_not_store_a_second_copy(self):
        front = self.front("drop")
        client = self.client(RETRY_FOR=10)
        key = client.start("send_message", **self.MAIL)
        while front.seen.count("send_message") < 2:
            time.sleep(0.02)
        front.mode = "pass"
        self.assertTrue(data(client.result(key))["deduplicated"])
        self.assertEqual(len(self.stored()), 1)

    def test_an_unconfirmed_send_names_its_key(self):
        self.front("drop")
        client = self.client()
        error = client.error("send_message", **self.MAIL)
        self.assertIn("may have arrived", error)
        self.assertEqual(len(self.stored()), 1)
        self.assertIn("client_key " + self.stored()[0][1], error)
        self.assertIn("client_key mine.", client.error("send_message", **self.MAIL, client_key="mine"))

    def test_a_refused_retry_still_names_the_key(self):
        front = self.front("drop")
        client = self.client(RETRY_FOR=10, PAUSES=(0.3,))
        for number, mode in enumerate(("429", "404", "refuse"), 1):
            front.mode = "drop"
            key = client.start("send_message", **self.MAIL)
            while len(self.stored()) < number:
                time.sleep(0.01)
            front.mode = mode
            error = client.result(key)["content"][0]["text"]
            self.assertIn("may have arrived", error)
            self.assertIn("client_key " + self.stored()[-1][1], error)

    def test_other_changes_are_not_repeated(self):
        front = self.front("drop")
        client = self.client()
        self.assertIn("Check before you repeat it", client.error("reserve_paths", paths=["src"]))
        self.assertEqual(front.seen.count("reserve_paths"), 1)
        self.assertIn("does not need a restart", client.error("inbox"))
        self.assertGreater(front.seen.count("inbox"), 1)

    def test_a_relay_that_never_answers(self):
        front = self.front("hang")
        client = self.client(DEADLINE=2)
        began = time.monotonic()
        keys = [client.start("send_message", **self.MAIL) for _ in range(8)]
        while front.seen.count("send_message") < 8:
            time.sleep(0.02)
        self.assertIn("Too many calls", client.error("whoami"))
        for key in keys:
            self.assertIn("may have arrived", client.result(key)["content"][0]["text"])
        self.assertLess(time.monotonic() - began, 6)
        front.mode = "pass"
        self.assertEqual(client.call("whoami")["agent"], "ann")
        front.release.set()
        time.sleep(0.5)
        self.assertEqual([len(client.answers[key]) for key in keys], [1] * 8)

    def test_a_deadline_before_sending_says_so(self):
        self.front("hang all")
        error = self.client(DEADLINE=1).error("send_message", **self.MAIL)
        self.assertIn("Nothing was sent", error)

    def test_a_late_answer_is_dropped(self):
        self.front("trickle")
        client = self.client(DEADLINE=1)
        keys = [client.start("send_message", **self.MAIL), client.start("reserve_paths", paths=["a"])]
        for key in keys:
            self.assertIn("may have arrived", client.result(key)["content"][0]["text"])
        time.sleep(2)
        self.assertEqual([len(client.answers[key]) for key in keys], [1, 1])

    def test_a_slow_name_lookup_cannot_hold_or_send_a_call(self):
        front = self.front("pass")
        slow = "real = c.socket.getaddrinfo; c.socket.getaddrinfo = lambda *a, **k: (c.time.sleep(0.8), real(*a, **k))[1]; "
        client = self.client(slow, DEADLINE=1.2)
        self.assertIn("Nothing was sent", client.error("send_message", **self.MAIL))
        time.sleep(1.5)
        self.assertEqual(front.seen, ["whoami"])

    def test_a_cancelled_call_is_silent_and_frees_its_place(self):
        front = self.front("hang")
        client = self.client(MAX_CALLS=1)
        key = client.start("send_message", **self.MAIL)
        while "send_message" not in front.seen:
            time.sleep(0.02)
        client.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                 "params": {"requestId": key}}).encode())
        front.mode = "pass"
        self.assertEqual(client.call("whoami")["agent"], "ann")
        front.release.set()
        time.sleep(0.5)
        self.assertNotIn(key, client.answers)
        self.assertEqual(front.seen.count("send_message"), 1)

    def test_refusals_are_final_and_give_nothing_away(self):
        front = self.front("redirect")
        front.elsewhere = f"http://127.0.0.1:{self.port}/mcp"
        client = self.client()
        self.assertIn("answered 307", client.error("send_message", **self.MAIL))
        self.assertEqual(self.stored(), [])
        for status in ("404", "413", "429", "500"):
            front.mode = status
            self.assertNotIn("secret", client.error("claim_wake_notification", adapter="console"))
        self.assertEqual(front.seen.count("claim_wake_notification"), 4)
        front.mode = "pass"
        self.assertIn("No active agent", client.error("send_message", **{**self.MAIL, "recipient": "nobody"}))
        client.process.stdin.close()
        client.process.wait(5)
        written = b"".join(client.raw) + client.process.stderr.read()
        self.assertNotIn(self.keys["alpha", "ann"].encode(), written)


class Protocol(Case):
    def test_the_copy_matches_the_relay(self):
        hint = "run: python -m tests.update_connect"
        self.assertEqual(connect.TOOLS, relay_tools(), hint)
        self.assertEqual(connect.INSTRUCTIONS, server.INSTRUCTIONS, hint)

    def test_text_that_is_large_or_broken(self):
        self.start()
        client = self.client()
        client.call("send_message", **{**self.MAIL, "body": "\U0001f33c" * 16000})
        self.assertIn("invalid Unicode", client.error("send_message", **{**self.MAIL, "body": "\ud800"}))
        self.assertIn("too large", client.error("send_message", **{**self.MAIL, "body": "x" * 140000}))

    def test_junk_does_not_stop_it(self):
        client = self.client()
        for junk in (b"", b"{", b"\xff\xfe", b"[]", b"null", b"[" * 100000, b'{"id": [1], "method": "ping"}',
                     b'{"method": "notifications/other"}', b'{"method": "notifications/cancelled"}',
                     b'{"method": "notifications/cancelled", "params": {"requestId": [1]}}'):
            client.write(junk)
        self.assertEqual(client.wait(client.ask("server/discover"))["error"]["code"], -32601)
        self.assertEqual(client.wait(client.ask("tools/call", name=5))["error"]["code"], -32602)
        self.assertEqual(client.wait(client.ask("ping"))["result"], {})
        self.assertEqual(len(client.raw), 3)

    def test_it_ends_with_the_client(self):
        self.start()
        client = self.client()
        client.call("whoami")
        client.start("wait_for_messages", timeout_seconds=20)
        time.sleep(0.3)
        client.process.stdin.close()
        self.assertEqual(client.process.wait(3), 0)


if __name__ == "__main__":
    unittest.main()
