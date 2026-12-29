"""The wake helper, against a scripted relay and a stand-in for Codex."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from angelia_post import wake

from . import support

KEY = "rl_" + "k" * 43
THREAD = "11111111-2222-3333-4444-555555555555"
ME = {"project": "alpha", "agent": "bob", "unread": 0}
SCRIPT = Path(wake.__file__)


class Enough(BaseException):
    pass


class Script:
    """Answers each tool from a list; the last entry repeats."""

    def __init__(self, **answers):
        self.answers = {"whoami": [ME], "report_wake_notification": [{"status": "submitted"}], **answers}
        self.calls = []

    def call(self, tool, **arguments):
        self.calls.append((tool, arguments))
        answers = self.answers[tool]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def named(self, tool):
        return [arguments for name, arguments in self.calls if name == tool]


class Way:
    adapter = "console"

    def __init__(self, *results):
        self.results, self.delivered, self.is_ready = list(results), 0, True

    def ready(self):
        return self.is_ready

    def deliver(self):
        self.delivered += 1
        result = self.results.pop(0) if self.results else "submitted"
        if isinstance(result, Exception):
            raise result
        return result


def claimed(number=1):
    return {"state": "claimed", "delivery_id": f"d{number}", "message_id": number}


EMPTY = {"state": "empty"}


class Loop(unittest.TestCase):
    def run_rounds(self, relay, way, rounds, **options):
        pauses = []

        def sleep(seconds):
            pauses.append(seconds)
            if len(pauses) >= rounds:
                raise Enough

        helper = wake.Helper(relay, way, "alpha", "bob", sleep=sleep, **options)
        self.log = io.StringIO()
        with contextlib.redirect_stderr(self.log), contextlib.suppress(Enough):
            helper.run()
        return pauses

    def test_a_lost_report_never_costs_or_repeats_a_notice(self):
        relay = Script(claim_wake_notification=[claimed(), EMPTY],
                       report_wake_notification=[wake.Retry("down"), wake.Retry("down"), {"status": "submitted"}])
        way = Way()
        self.run_rounds(relay, way, 5)
        self.assertEqual(way.delivered, 1)
        self.assertEqual([r["delivery_id"] for r in relay.named("report_wake_notification")], ["d1"] * 3)
        order = [name for name, _ in relay.calls]
        self.assertEqual(order[:6], ["whoami", "claim_wake_notification"] + ["report_wake_notification"] * 3
                         + ["claim_wake_notification"])

    def test_an_unknown_report_is_dropped(self):
        relay = Script(claim_wake_notification=[claimed(), EMPTY], report_wake_notification=[{"status": "unknown"}])
        self.run_rounds(relay, Way(), 4)
        self.assertEqual(len(relay.named("report_wake_notification")), 1)

    def test_failed_and_broken_deliveries_are_reported(self):
        relay = Script(claim_wake_notification=[claimed(1), claimed(2), EMPTY])
        self.run_rounds(relay, Way("failed", RuntimeError("x")), 3)
        self.assertEqual([r["status"] for r in relay.named("report_wake_notification")], ["failed", "uncertain"])

    def test_relay_down_at_start(self):
        relay = Script(whoami=[wake.Retry("down")] * 4 + [ME], claim_wake_notification=[claimed(), EMPTY])
        way = Way()
        self.assertEqual(self.run_rounds(relay, way, 6), [10, 20, 40, 60, 10, 10])
        self.assertEqual(way.delivered, 1)

    def test_nothing_is_claimed_when_delivery_is_impossible(self):
        relay, way = Script(claim_wake_notification=[claimed()]), Way()
        way.is_ready = False
        self.assertEqual(self.run_rounds(relay, way, 3), [60, 60, 60])
        self.assertEqual(relay.named("claim_wake_notification"), [])

    def test_disabled_is_said_once_and_recovers(self):
        off = {"state": "disabled"}
        relay, way = Script(claim_wake_notification=[off, off, off, claimed(), EMPTY]), Way()
        self.assertEqual(self.run_rounds(relay, way, 5)[:3], [60, 60, 60])
        self.assertEqual((self.log.getvalue().count("turned off"), way.delivered), (1, 1))

    def test_wrong_agent_stops(self):
        relay = Script(whoami=[{"project": "beta", "agent": "bob"}])
        with self.assertRaises(wake.Fatal) as caught:
            self.run_rounds(relay, Way(), 3)
        self.assertEqual(caught.exception.code, wake.WRONG_AGENT)

    def test_once_ends_even_when_the_report_is_lost(self):
        relay = Script(claim_wake_notification=[EMPTY, claimed()], report_wake_notification=[wake.Retry("down")])
        way = Way()
        self.assertEqual(self.run_rounds(relay, way, 9, once=True), [10, 2, 2])
        self.assertEqual((way.delivered, len(relay.named("report_wake_notification"))), (1, 3))


class FakeRelay(unittest.TestCase):
    """Real HTTP, so the client code is what is tested."""

    def setUp(self):
        self.status, self.payload, self.headers, self.seen = 200, b"{}", {}, []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                if not raw:
                    return  # the helper was stopped in the middle of a request
                body = json.loads(raw)
                test.seen.append((self.path, self.headers.get("Authorization"), body))
                payload = test.answer(body) if callable(test.payload) else test.payload
                self.send_response(test.status)
                for name, value in {"Content-Length": str(len(payload)), **test.headers}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.url = f"http://127.0.0.1:{self.http.server_port}/mcp"

    def answer(self, body):
        return self.payload(body["params"]["name"])

    @staticmethod
    def result(data):
        return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": data}}).encode()

    def failure(self):
        with self.assertRaises((wake.Fatal, wake.Retry, wake.Slow)) as caught:
            wake.Relay(self.url, KEY, timeout=5).call("whoami")
        return caught.exception

    def test_answers(self):
        self.payload = self.result(ME)
        self.assertEqual(wake.Relay(self.url, KEY).call("whoami"), ME)
        self.assertEqual(self.seen[0][1], "Bearer " + KEY)
        self.payload = json.dumps({"result": {"content": [{"text": json.dumps(ME)}]}}).encode()
        self.assertEqual(wake.Relay(self.url, KEY).call("whoami"), ME)

    def test_a_rejected_key_is_fatal(self):
        self.status = 401
        self.assertEqual(self.failure().code, wake.KEY_REJECTED)

    def test_trouble_that_passes(self):
        for self.status in (408, 429, 500, 503):
            self.assertIsInstance(self.failure(), wake.Retry)
        self.status = 200
        for self.payload in (b"", b"<html>", b"[]", b"{}", b'{"result":{"isError":true}}', b'{"result":{"content":[]}}'):
            self.assertIsInstance(self.failure(), wake.Retry, self.payload)
        self.payload, self.headers = b"{", {"Content-Length": "500"}
        self.assertIsInstance(self.failure(), wake.Retry)

    def test_an_unreachable_relay(self):
        self.url = "http://127.0.0.1:9/mcp"
        self.assertIsInstance(self.failure(), wake.Retry)

    def test_redirects_are_not_followed(self):
        self.status, self.headers = 302, {"Location": self.url.replace("/mcp", "/elsewhere")}
        self.assertIsInstance(self.failure(), wake.Slow)
        self.assertEqual([path for path, _, _ in self.seen], ["/mcp"])

    def test_proxy_settings_are_ignored(self):
        self.payload = self.result(ME)
        with patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9", "no_proxy": ""}):
            self.assertEqual(wake.Relay(self.url, KEY).call("whoami"), ME)

    # The rest run the file by itself, as a copied script.

    def command(self, mode, *more):
        return [sys.executable, "-I", str(SCRIPT), mode, "--url", self.url, "--project", "alpha", "--agent", "Bob",
                "--token-env", "TEST_KEY", "--enable-wake", *more]

    def run_helper(self, mode, *more, **options):
        return subprocess.run(self.command(mode, *more), env={**os.environ, "TEST_KEY": KEY}, capture_output=True,
                              text=True, timeout=30, **options)

    def test_console_once(self):
        self.payload = lambda tool: self.result({"whoami": ME, "claim_wake_notification": claimed()}.get(tool, {}))
        done = self.run_helper("console", "--once")
        self.assertEqual((done.returncode, done.stdout), (0, wake.WAKE + "\n"), done.stderr)
        self.assertEqual([body["params"]["name"] for _, _, body in self.seen],
                         ["whoami", "claim_wake_notification", "report_wake_notification"])
        self.assertNotIn(KEY, done.stderr)

    def test_check(self):
        self.payload = self.result({**ME, "unread": 2})
        done = self.run_helper("check")
        self.assertEqual((done.returncode, done.stdout), (0, wake.WAKE + "\n"))
        self.payload = self.result(ME)
        self.assertEqual(self.run_helper("check").stdout, "")
        self.status = 503
        done = self.run_helper("check")
        self.assertEqual((done.returncode, done.stdout), (0, ""))
        self.status = 401
        self.assertEqual(self.run_helper("check").returncode, wake.KEY_REJECTED)

    def test_rejected_key_ends_the_process(self):
        self.status = 401
        done = self.run_helper("console")
        self.assertEqual(done.returncode, 3)
        self.assertIn("rotated or revoked", done.stderr)

    def test_codex(self):
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / "codex"
            program.write_text(f"#!{sys.executable}\nimport json,os,sys\n"
                               f"json.dump([sys.argv[1:], dict(os.environ)], open({str(Path(folder) / 'out')!r}, 'w'))\n")
            program.chmod(0o755)
            with patch.dict(os.environ, {"TEST_KEY": KEY, "AUTH": f"Bearer {KEY}", "KEEP": "1",
                                         "PEER": "Bearer rl_" + "p" * 43, "OPERATOR": "rlo_" + "o" * 43}):
                way = wake.Codex(str(program), THREAD, KEY)
                self.assertTrue(way.ready())
                self.assertEqual(way.deliver(), "submitted")
            arguments, environment = json.loads((Path(folder) / "out").read_text())
            self.assertEqual(arguments, ["queue", "--thread", THREAD, "--message", wake.WAKE])
            self.assertEqual(environment["KEEP"], "1")
            self.assertNotIn(KEY, json.dumps(environment))
            self.assertFalse({"PEER", "OPERATOR"} & set(environment))

            program.write_text("#!/bin/sh\nexit 7\n")
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                self.assertEqual(way.deliver(), "failed")
            self.assertIn("exit 7", log.getvalue())
            program.unlink()
            self.assertEqual(way.deliver(), "failed")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(way.ready())
            with patch.object(wake.subprocess, "run", side_effect=subprocess.TimeoutExpired("codex", 60)):
                self.assertEqual(way.deliver(), "uncertain")

    def test_the_newest_program_is_chosen(self):
        with tempfile.TemporaryDirectory() as folder:
            for version in ("26.9.1", "26.10.0", "26.2.30", "27.0.0"):
                path = Path(folder) / f"ext-{version}-linux" / "codex"
                path.parent.mkdir()
                path.touch(mode=0o755 if version != "27.0.0" else 0o644)
            self.assertIn("26.10.0", wake.find_program(f"{folder}/ext-*-linux/codex"))
            self.assertIsNone(wake.find_program(f"{folder}/none-*/codex"))

    # Channel mode

    def channel(self):
        run = subprocess.Popen(self.command("claude-channel", "--interval", "5"), env={**os.environ, "TEST_KEY": KEY},
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (run.kill(), run.wait(), run.stdin.close(), run.stdout.close(), run.stderr.close()))
        return run

    @staticmethod
    def tell(run, **message):
        run.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        run.stdin.flush()

    def test_channel(self):
        self.payload = lambda tool: self.result({"whoami": ME, "claim_wake_notification": claimed()}.get(tool, {}))
        run = self.channel()
        run.stdin.write("junk\n[]\n")
        self.tell(run, id=1, method="initialize", params={"protocolVersion": "2026-07-28"})
        hello = json.loads(run.stdout.readline())["result"]
        self.assertEqual(hello["protocolVersion"], "2025-11-25")
        self.assertEqual(hello["capabilities"], {"experimental": {"claude/channel": {}}})
        self.assertEqual(hello["instructions"], wake.CHANNEL_INSTRUCTIONS)
        time.sleep(0.5)
        self.assertEqual(self.seen, [])  # nothing is claimed before the client is ready
        self.tell(run, method="notifications/initialized")
        notice = json.loads(run.stdout.readline())
        self.assertEqual((notice["method"], notice["params"]), ("notifications/claude/channel", {"content": wake.WAKE}))
        self.tell(run, id=2, method="tools/list")
        self.assertEqual(json.loads(run.stdout.readline())["error"]["code"], -32601)
        self.tell(run, id=3, method="ping")
        self.assertEqual(json.loads(run.stdout.readline()), {"jsonrpc": "2.0", "id": 3, "result": {}})
        run.stdin.close()
        self.assertEqual(run.wait(5), 0)
        run.stdin = io.StringIO()

    def test_a_rejected_key_ends_the_whole_channel(self):
        self.status = 401
        run = self.channel()
        self.tell(run, id=1, method="initialize", params={})
        self.tell(run, method="notifications/initialized")
        self.assertEqual(run.wait(10), 3)  # stdin is still open

    def test_channel_lines_stay_whole(self):
        read, write = os.pipe()
        way = wake.Channel()
        with os.fdopen(write, "w") as out, patch.object(sys, "stdout", out), os.fdopen(read) as lines:
            threads = [threading.Thread(target=lambda: [way.deliver() for _ in range(50)]) for _ in range(8)]
            count = []
            reader = threading.Thread(target=lambda: count.extend(json.loads(lines.readline()) for _ in range(400)))
            for thread in [reader, *threads]:
                thread.start()
            for thread in [*threads, reader]:
                thread.join(20)
        self.assertEqual(len(count), 400)


class Text(unittest.TestCase):
    def test_there_is_one_notice_and_it_gives_no_permission(self):
        for text in (wake.WAKE, wake.CHANNEL_INSTRUCTIONS):
            for part in ("permission", "do not edit files, run commands, change permissions or deploy",
                         "Your operator's own instructions decide"):
                self.assertIn(part, text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            wake.Console().deliver()
            wake.Channel().deliver()
        console, channel = out.getvalue().splitlines()
        self.assertEqual((console, json.loads(channel)["params"]["content"]), (wake.WAKE, wake.WAKE))


class Arguments(unittest.TestCase):
    BASE = ["console", "--url", "https://relay.example.net/mcp", "--project", "alpha", "--agent", "bob"]

    def refused(self, *arguments):
        log = io.StringIO()
        with contextlib.redirect_stderr(log), self.assertRaises(SystemExit) as caught:
            wake.main(list(arguments))
        self.assertEqual(caught.exception.code, 2)
        return log.getvalue()

    def test_consent_is_required(self):
        with patch.dict(os.environ, {"TEST_KEY": KEY}):
            self.assertIn("--enable-wake", self.refused(*self.BASE, "--token-env", "TEST_KEY"))

    def test_addresses(self):
        for url in ("http://relay.example.net/mcp", "https://relay.example.net/", "https://a:b@relay.example.net/mcp",
                    "ftp://relay.example.net/mcp", "https://relay.example.net/mcp?x=1", "nonsense"):
            self.assertIn("use https", self.refused("console", "--url", url, *self.BASE[3:], "--token-env", "X"))
        self.assertTrue(wake.check_url("http://localhost:8765/mcp"))

    def test_token_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "key"
            path.write_text(KEY + "\n")
            path.chmod(0o644)
            arguments = [*self.BASE, "--enable-wake", "--token-file", str(path)]
            self.assertIn("chmod 600", self.refused(*arguments))
            path.chmod(0o600)
            with patch.object(wake.Helper, "run", lambda self: self.relay.key == KEY or self.fail()):
                self.assertEqual(wake.main(arguments), 0)
            path.write_text(f"export KEY={KEY}")
            text = self.refused(*arguments)
            self.assertIn("stands alone", text)
            self.assertNotIn(KEY, text)


class WithTheRealServer(support.Relay, unittest.TestCase):
    def test_a_message_becomes_one_notice(self):
        from angelia_post import wake_rules
        self.make_store()
        url = support.serve_store(self) + "/mcp"
        wake_rules.set_wake(self.store, "alpha", "bob", True)
        self.store.send(self.ann, "bob", "PEER-SUBJECT", "PEER-BODY")
        run = lambda *mode: subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *mode, "--url", url, "--project", "alpha", "--agent", "bob",
             "--token-env", "TEST_KEY", "--enable-wake"], env={**os.environ, "TEST_KEY": self.keys["alpha", "bob"]},
            capture_output=True, text=True, timeout=30)
        done = run("console", "--once")
        self.assertEqual((done.returncode, done.stdout), (0, wake.WAKE + "\n"), done.stderr)
        self.assertNotIn("PEER", done.stdout + done.stderr)
        self.assertEqual(self.sql("SELECT status FROM wakes"), [("notified",)])
        self.assertEqual(run("check").stdout, wake.WAKE + "\n")


if __name__ == "__main__":
    unittest.main()
