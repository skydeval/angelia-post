"""Shared pieces for the tests: a clock that can be moved, and a running server."""
import logging
import socket
import tempfile
import threading
import time
from pathlib import Path

import uvicorn

from angelia_post.server import create_app
from angelia_post.store import Store


class Clock:
    def __init__(self):
        self.time = 1_800_000_000

    def __call__(self):
        return self.time

    def forward(self, seconds):
        self.time += seconds


class Relay:
    """Mix into a TestCase: two agents in `alpha`, one in `beta`."""

    def make_store(self, **options):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clock = Clock()
        self.store = Store(Path(folder.name) / "data" / "test.sqlite3", clock=self.clock, **options)
        self.store.init()
        self.keys = {}
        for project, names in {"alpha": ("ann", "bob"), "beta": ("ann", "cat")}.items():
            self.store.project_create(project)
            for name in names:
                self.keys[project, name] = self.store.issue(project, name)
        self.ann = self.store.authenticate(self.keys["alpha", "ann"])
        self.bob = self.store.authenticate(self.keys["alpha", "bob"])
        self.other = self.store.authenticate(self.keys["beta", "ann"])

    def sql(self, query, *args):
        with self.store.connect() as c:
            return [tuple(row) for row in c.execute(query, args).fetchall()]

    def send(self, sender=None, to="bob", **more):
        return self.store.send(sender or self.ann, to, "Subject", "Body", **more)["message_id"]


def serve(test, app, **options):
    """Run an app on a free port until the test ends. Returns its base address."""
    logging.getLogger().setLevel(logging.WARNING)  # the SDK turns on INFO
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, limit_concurrency=512,
                                           timeout_graceful_shutdown=1, **options))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()

    def stop():
        server.should_exit = True
        thread.join(5)
        sock.close()

    test.addCleanup(stop)
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("The test server did not start.")
        time.sleep(0.02)
    return f"http://127.0.0.1:{sock.getsockname()[1]}"


def serve_store(test, **options):
    return serve(test, create_app(test.store, **options))
