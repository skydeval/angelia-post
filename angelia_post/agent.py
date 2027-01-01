#!/usr/bin/env python3
"""Angelia Post for a computer that was set up once: it finds the project by the folder.

    agent.py --agent NAME                  the MCP server that a client starts
    agent.py --agent NAME COMMAND [JSON]   one call, for a session without the tools

It uses connect.py and wake.py, which lie beside it, and needs only Python 3.11
or newer. setup.py installs all three.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

sys.path.append(os.path.dirname(os.path.realpath(__file__)))  # python -I leaves it out
import connect  # noqa: E402
import wake  # noqa: E402
from connect import Call, Connector, Ended, Failed, Problem, Settings  # noqa: E402

HOME = os.path.realpath(pwd.getpwuid(os.geteuid()).pw_dir)  # not $HOME, which a caller could set
BASE = os.path.join(HOME, ".config", "angelia")
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
SHELLS = {"sh", "bash", "zsh", "dash", "fish", "ksh", "ash", "timeout", "env"}
PROC = "/proc"
ROUND = 10
TAKEN_OVER, WAKES_OFF, OTHER_PROJECT = 5, 6, 7

JOIN = {
    "name": "join_project",
    "description": "Join this folder's project, so that you and the other coding agents on this computer can write to "
                   "each other. Call it when the operator asks you to work with another agent. Repeating it is "
                   "harmless. Set new only if the operator chose to start a separate project here.",
    "inputSchema": {"properties": {"new": {"default": False, "title": "New", "type": "boolean"}},
                    "title": "join_projectArguments", "type": "object"},
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
}
NOT_JOINED = ("This folder has not joined Angelia Post yet: {folder}. Nothing was sent. If the operator asked you to work "
              "with another agent, call join_project first (with the command: join).")
OUTSIDE = (" If this command ran in a sandbox, run the same command again outside it, with the operator's permission.")


# --- files ------------------------------------------------------------------

def write_private(path: str, text: str) -> None:
    """Whole or not at all, and readable only by this user."""
    spare = f"{path}.{secrets.token_hex(4)}"
    try:
        with os.fdopen(os.open(spare, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(spare, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(spare)
        raise


def read_json(path: str) -> dict:
    try:
        data = json.loads(connect.read_private(path, 0o022))
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise Problem(f"{path} is damaged.")
    return data


@contextlib.contextmanager
def locked(path: str, deadline: float):
    """A lock that ends with the process."""
    with open(path, "a", encoding="utf-8") as file:
        while True:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if time.monotonic() >= deadline:
                    raise Problem("Another agent is busy with the same files. Try again in a moment.") from None
                time.sleep(0.05)
        yield


# --- which folder -----------------------------------------------------------

def contains(outer: str, inner: str) -> bool:
    return inner == outer or inner.startswith(outer.rstrip("/") + "/")


def first_line(path: str) -> str:
    with open(path, encoding="utf-8") as file:
        return file.read(4096).partition("\n")[0].strip()


def main_checkout(folder: str) -> str:
    """For a linked worktree the folder it belongs to, and otherwise the folder itself."""
    try:
        marker, _, target = first_line(os.path.join(folder, ".git")).partition(":")
        if marker != "gitdir":
            return folder
        own = os.path.realpath(os.path.join(folder, target.strip()))
        # Git keeps the way back too. Without this check a repository could name someone else's folder.
        if os.path.realpath(os.path.join(own, first_line(os.path.join(own, "gitdir")))) != os.path.join(folder, ".git"):
            return folder
        common = os.path.realpath(os.path.join(own, first_line(os.path.join(own, "commondir"))))
    except (OSError, UnicodeDecodeError):
        return folder  # an ordinary checkout, a submodule, or no repository
    return os.path.dirname(common) if os.path.basename(common) == ".git" else common


def find_folder(start: str, known) -> str:
    """The nearest folder that is known or holds .git, or else the start itself."""
    start = os.path.realpath(start)
    found, here = start, start
    while not contains(here, HOME):
        if here in known:
            return here
        if os.path.exists(os.path.join(here, ".git")):
            found = main_checkout(here)
            break
        here = os.path.dirname(here)
    if contains(found, HOME):
        raise Problem(f"{found} is not a project folder. Work in the project's own folder.")
    return found


def slug(folder: str) -> str:
    text = re.sub(r"[^a-z0-9_]+", "-", os.path.basename(folder).lower()).strip("-_")[:57].rstrip("-_")
    return text or "project"


# --- what is saved about projects -------------------------------------------

@dataclass
class Project:
    name: str
    folder: str
    joined: bool
    linked: bool
    agents: dict  # name: settings file

    @property
    def home(self) -> str:
        return os.path.join(BASE, "projects", self.name)

    def save(self) -> None:
        os.makedirs(self.home, 0o700, exist_ok=True)
        write_private(os.path.join(self.home, "project.json"), json.dumps({
            "folder": self.folder, "joined": self.joined, "linked": self.linked, "agents": self.agents}, indent=2) + "\n")


def projects() -> dict[str, Project]:
    """By folder. A folder that was given a new project keeps only that one."""
    root, found = os.path.join(BASE, "projects"), {}
    try:
        names = sorted(name for name in os.listdir(root) if NAME.fullmatch(name))
    except FileNotFoundError:
        return {}
    for name in names:
        path = os.path.join(root, name, "project.json")
        if not os.path.exists(path):
            continue
        data = read_json(path)
        agents = data.get("agents")
        if isinstance(data.get("folder"), str) and isinstance(agents, dict):
            found[data["folder"]] = Project(name, data["folder"], data.get("joined") is True,
                                            data.get("linked") is True, agents)
    return found


@dataclass
class Computer:
    url: str
    key: str
    agents: list


def read_computer() -> Computer:
    path = os.path.join(BASE, "computer.json")
    if not os.path.exists(path):
        raise Problem("This computer is not set up for Angelia Post. The operator can run setup.py.")
    data = read_json(path)
    agents, url, key_file = data.get("agents"), data.get("url"), data.get("key_file")
    if not (isinstance(url, str) and connect.good_url(url) and isinstance(key_file, str) and isinstance(agents, list)
            and all(isinstance(name, str) and NAME.fullmatch(name) for name in agents)):
        raise Problem(f"{path} is damaged. Run setup.py again.")
    key = connect.read_private(key_file, 0o077).strip()
    if not re.fullmatch(r"rlc_[A-Za-z0-9_-]{20,120}", key):
        raise Problem(f"{key_file} holds no computer key. Run setup.py again.")
    return Computer(url, key, agents)


# --- joining ----------------------------------------------------------------

class Unsure(Problem):
    """The relay may have carried out the request."""


class Taken(Exception):
    def __init__(self, answer: dict):
        super().__init__(answer.get("error"))
        self.code, self.by = answer.get("code"), answer.get("by")


def ask_join(computer: Computer, body: dict, deadline: float) -> dict:
    """One request to /join, repeated while the relay cannot be reached. Repeating it is harmless."""
    host, attempt, give_up_at = urlsplit(computer.url).netloc, 0, None
    while True:
        try:
            left = deadline - time.monotonic()
            if left <= 0:
                raise Unsure("This took too long. Try again; joining twice is harmless.")
            status, wait, text = connect.exchange(computer.url, "/join", computer.key, json.dumps(body).encode(),
                                                  statuses=(200, 400, 409), seconds=left)
            if status == 401:
                raise Problem("The relay refused this computer's key. The operator can replace it with rotate-computer "
                              "and setup.py.")
            if status == 404:
                raise Problem("This relay is older than 0.2.0, or a proxy in front of it does not pass on /join.")
            if status not in (200, 400, 409):
                connect.refuse(status, wait, host, os.path.join(BASE, "computer.json"))
            try:
                answer = json.loads(text)
            except (ValueError, RecursionError):
                answer = None
            if not isinstance(answer, dict):
                raise Failed(f"{host} did not answer like a relay.")
            if status == 409:
                raise Taken(answer)
            if status == 400:
                raise Problem(f"The relay did not accept this: {answer.get('error')}")
            return answer
        except Failed as exc:
            now = time.monotonic()
            give_up_at = give_up_at or min(now + connect.RETRY_FOR, deadline)
            pause = connect.PAUSES[min(attempt, len(connect.PAUSES) - 1)]
            attempt += 1
            if now + pause > give_up_at:
                raise Unsure(f"{exc} Nothing is lost: try again later.") from None
            time.sleep(pause)


def join(agent: str, start: str, new: bool, seconds: float = connect.DEADLINE - 3) -> dict:
    deadline = time.monotonic() + seconds
    computer = read_computer()
    if agent not in computer.agents:
        raise Problem(f"This computer is not set up for an agent called {agent}. It has: {', '.join(computer.agents)}.")
    os.makedirs(os.path.join(BASE, "projects"), 0o700, exist_ok=True)
    with locked(os.path.join(BASE, "join.lock"), deadline):
        known = projects()
        folder = find_folder(start, known)
        project = known.get(folder)
        if project and project.linked and not new:
            return check_linked(project, agent)
        near = sorted(f for f in known if f != folder and (contains(f, folder) or contains(folder, f)))
        if not project and near and not new:
            raise Problem(f"Nothing was joined. {near[0]} has a project already, and this folder ({folder}) is not in the "
                          "same one. Ask the operator whether to work there, or to start a separate project here "
                          "with new.")
        # Also folders left from before: their keys must not be used again, or deleted.
        used = set(os.listdir(os.path.join(BASE, "projects")))
        if project and not project.linked:
            try:
                return send_join(computer, project, agent, deadline)
            except Taken as exc:
                if not project.joined:  # cut off before the relay ever had it, so nothing is lost
                    shutil.rmtree(project.home)
                    project = None
                    if exc.by == "operator":
                        used.discard(slug(folder))  # asked once more below, for the right explanation
                elif not new:
                    raise Problem("The relay no longer accepts this project from this computer. "
                                  f"{exc} Ask the operator. With new, this folder starts a fresh project.") from None
            except Lost as exc:
                if not new:
                    raise Problem(str(exc)) from None
        return start_project(computer, folder, agent, new, used, project, deadline)


class Lost(Exception):
    """This agent's key no longer works in the saved project."""


def check_linked(project: Project, agent: str) -> dict:
    path = project.agents.get(agent)
    if not path:
        raise Problem(f"The project {project.name} was set up by hand and has no key for {agent}. The operator can add one "
                      "with setup.py link.")
    settings = connect.read_settings(path)
    connector = Connector()
    connector.settings = lambda: settings
    result = connector.perform(Call("whoami", {}))
    if result.get("isError"):
        raise Problem(result["content"][0]["text"])
    names = {settings.agent}
    for other in project.agents.values():
        with contextlib.suppress(Problem):  # another agent's file is not this one's trouble
            names.add(connect.read_settings(other).agent)
    return {"project": settings.project, "folder": project.folder, "agent": settings.agent, "linked": True,
            "agents": sorted(names)}


def start_project(computer: Computer, folder: str, agent: str, new: bool, used: set, old: Project | None,
                  deadline: float) -> dict:
    name = slug(folder)
    for _ in range(5):
        if name in used:
            name = f"{slug(folder)}-{secrets.token_hex(3)}"
        project = Project(name, folder, False, False, {})
        project.save()
        if old:  # one folder, one project; its files stay for the operator
            old_file = os.path.join(old.home, "project.json")
            os.replace(old_file, old_file + ".old")
        try:
            return send_join(computer, project, agent, deadline)
        except (Taken, Lost, Problem) as exc:
            if isinstance(exc, Unsure):
                raise  # kept, and sent again by the next join
            shutil.rmtree(project.home)  # made a moment ago, and the relay never accepted its keys
            if old:
                os.replace(old_file + ".old", old_file)
            if isinstance(exc, Problem):
                raise
            if isinstance(exc, Taken) and exc.by == "operator" and not new:
                raise Problem(f"The operator made a project called {name} by hand, so nothing was joined. Ask the operator to "
                              "link this folder to it with setup.py link, or to start a separate project here with "
                              "new.") from None
            used.add(name)
    raise Problem("No free name was found for this project. Try again.")


def send_join(computer: Computer, project: Project, agent: str, deadline: float) -> dict:
    os.makedirs(project.home, 0o700, exist_ok=True)
    keys = {}
    for name in dict.fromkeys([*computer.agents, *project.agents]):
        if not NAME.fullmatch(name):
            raise Problem(f"{project.home}/project.json is damaged.")
        config, key_file = (os.path.join(project.home, f"{name}.{kind}") for kind in ("json", "key"))
        if not os.path.exists(key_file):
            write_private(key_file, "rl_" + secrets.token_urlsafe(32) + "\n")
        write_private(config, json.dumps({"url": computer.url, "token_file": key_file, "project": project.name,
                                          "agent": name}, indent=2) + "\n")
        project.agents[name] = config
        keys[name] = hashlib.sha256(connect.read_private(key_file, 0o077).strip().encode()).hexdigest()
    project.save()
    answer = ask_join(computer, {"project": project.name, "agents": keys}, deadline)
    agents = answer.get("agents")
    try:
        state = {name: agents[name]["state"] for name in keys}
        wakes = {name: bool(agents[name]["wakes"]) for name in keys}
    except (KeyError, TypeError):
        raise Unsure("The relay's answer was not understood.") from None
    if state[agent] == "full":
        raise Problem(f"The relay has no room for {agent} in {project.name}: {answer.get('problem')}")
    if state[agent] != "ok":
        raise Lost(f"The relay refuses the key of {agent} in {project.name}: it was replaced or revoked. Ask the operator. "
                   "With new, this folder starts a fresh project.")
    if not project.joined:
        project.joined = True
        project.save()
    result = {"project": project.name, "folder": project.folder, "agent": agent, "wakes": wakes[agent],
              "agents": sorted(name for name in keys if state[name] == "ok")}
    refused = sorted(name for name in keys if state[name] not in ("ok", "full"))
    if refused:
        result["refused"] = refused
        result["note"] = "The operator replaced or revoked the keys of the agents in refused."
    return result


# --- whose turn it is to be woken -------------------------------------------

def ps(pid: int, what: str) -> str:
    """For systems without /proc. The same text for every reader, and nothing if it may not be asked."""
    try:
        done = subprocess.run(["ps", "-o", what, "-p", str(pid)], capture_output=True, text=True, check=False, timeout=10,
                              env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
        return done.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def started(pid: int) -> str | None:
    """Something that differs if the number is used again, or None if there is no such process."""
    try:
        with open(f"{PROC}/{pid}/stat", "rb") as file:
            fields = file.read().rpartition(b")")[2].split()
        return None if fields[0] == b"Z" else fields[19].decode()
    except FileNotFoundError:
        if os.path.exists(f"{PROC}/self/stat"):
            return None
    except (OSError, IndexError):
        return None
    return ps(pid, "lstart=") or None


def parent(pid: int) -> tuple[int, str] | None:
    """The parent of a process, and the name of the process itself."""
    try:
        with open(f"{PROC}/{pid}/stat", "rb") as file:
            head, _, rest = file.read().rpartition(b")")
        return int(rest.split()[1]), head.partition(b"(")[2].decode(errors="replace")
    except OSError:
        pass
    number, _, name = ps(pid, "ppid=,comm=").partition(" ")
    return (int(number), os.path.basename(name.strip()).lstrip("-")) if number.isdigit() else None


def find_client() -> tuple[int, str]:
    """The program that had this command run, past the shells in between: a shell outlives a client that crashed."""
    pid = os.getppid()
    while True:
        known = parent(pid)
        if not known or known[1] not in SHELLS or known[0] <= 1:
            return pid, started(pid) or ""
        pid = known[0]


class Turn:
    """The file that names the session used last. Writing it never waits."""

    def __init__(self, project: Project, agent: str):
        self.path = os.path.join(project.home, f"{agent}.session")
        self.lock = os.path.join(project.home, f"{agent}.lock")
        self.me = {"pid": os.getpid(), "started": started(os.getpid())}

    def read(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as file:
                data = json.load(file)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def take(self, thread: str | None = None) -> None:
        write_private(self.path, json.dumps({**self.me, "thread": thread}))

    def mine(self, data: dict | None = None) -> bool:
        data = self.read() if data is None else data
        return {name: data.get(name) for name in self.me} == self.me

    def free(self) -> bool:
        """True if the session it names is gone."""
        data = self.read()
        pid = data.get("pid")
        return not (isinstance(pid, int) and pid > 0 and started(pid) is not None and started(pid) == data.get("started"))

    def step(self, helper: wake.Helper) -> float | None:
        """One round of the helper, or None if it is another session's turn."""
        helper.allowed = self.mine
        with locked(self.lock, time.monotonic() + 90):
            return helper.step() if self.mine() else None


def codex_program() -> str:
    """The Codex that runs this, or else the one on the path."""
    pid = os.getppid()
    for _ in range(4):
        try:
            path = os.readlink(f"{PROC}/{pid}/exe")
        except OSError:
            path = ps(pid, "comm=")  # the whole path on macOS
        if os.path.basename(path) == "codex" and os.path.isabs(path) and os.access(path, os.X_OK):
            return path
        known = parent(pid)
        if not known or known[0] <= 1:
            break
        pid = known[0]
    return "codex"


def listen(connector: Agent, project: Project, again: bool) -> int:
    settings = connect.read_settings(project.agents[connector.agent])
    if connector.agent == "claude":
        way, once = wake.Console(), True
    elif connector.agent == "codex" and re.fullmatch(r"[0-9a-fA-F-]{36}", os.environ.get("CODEX_THREAD_ID", "")):
        way, once = wake.Codex(codex_program(), os.environ["CODEX_THREAD_ID"], settings.key), False
    else:
        raise Problem("This program cannot be woken. Read your inbox when you work.")
    turn, client = Turn(project, connector.agent), find_client()
    if again and not turn.free():
        wake.say("another session is listening")
        return TAKEN_OVER
    turn.take()
    helper = wake.Helper(wake.Relay(settings.url, settings.key), way, settings.project, settings.agent, interval=ROUND,
                         once=once)
    delay = ROUND
    while True:
        if client[1] and started(client[0]) != client[1]:
            return 0  # nobody is left to tell
        try:
            pause = turn.step(helper)
            delay = ROUND
        except (wake.Retry, wake.Slow) as exc:
            wake.say(f"{exc}; trying again in {delay} s")
            pause, delay = delay, min(delay * 2, 60)
        if helper.finished:
            return 0
        if pause is None:
            wake.say("a newer session has taken over")
            return TAKEN_OVER
        if helper.said_disabled:
            return WAKES_OFF
        until = time.monotonic() + pause
        while time.monotonic() < until and (not client[1] or started(client[0]) == client[1]):
            time.sleep(min(2, max(0, until - time.monotonic())))


class CodexWakes:
    """Wakes the Codex session that this MCP server belongs to. It pauses on trouble and never ends."""

    def __init__(self, connector: Agent):
        self.connector = connector
        self.thread: str | None = None
        self.running = False
        self.program = ""
        self.dead: tuple | None = None

    def used(self, meta: dict, project: Project) -> None:
        """Called after each tool call. A subagent's thread is never the one to wake."""
        thread, turn = meta.get("threadId"), meta.get("x-codex-turn-metadata")
        source = turn.get("thread_source") if isinstance(turn, dict) else None
        if not isinstance(thread, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", thread) or source not in (None, "user"):
            return
        self.thread = thread
        mark = Turn(project, self.connector.agent)
        now = mark.read()
        if not mark.mine(now) or now.get("thread") != thread:
            mark.take(thread)
        if not self.running:
            self.running = True
            threading.Thread(target=self.run, daemon=True).start()

    def run(self) -> None:
        helper = made_from = None
        delay = ROUND
        while True:
            pause = ROUND
            try:
                project = self.connector.project()
                settings = self.connector.settings() if project else None
                if settings and (not self.program or os.path.isabs(self.program) and not os.path.exists(self.program)):
                    self.program = codex_program()  # an update may have moved it
                wanted = (settings, self.thread, self.program)
                if settings and wanted != self.dead:
                    if wanted != made_from:
                        helper = wake.Helper(wake.Relay(settings.url, settings.key),
                                             wake.Codex(self.program, self.thread, settings.key),
                                             settings.project, settings.agent, interval=ROUND)
                        made_from = wanted
                    turn = Turn(project, self.connector.agent)
                    if turn.free():
                        turn.take(self.thread)
                    pause = turn.step(helper) or ROUND
                    delay = ROUND
            except wake.Fatal as exc:
                wake.say(f"{exc}; waiting for a new key")
                self.dead = made_from
            except (wake.Retry, wake.Slow) as exc:
                wake.say(f"{exc}; trying again in {delay} s")
                pause, delay = delay, min(delay * 2, 60)
            except Exception as exc:
                wake.say(f"unexpected {type(exc).__name__}; trying again in a minute")
                pause = 60
            time.sleep(pause)


# --- the MCP server and the command -----------------------------------------

class Agent(Connector):
    instructions = ("This server finds the project by the folder you work in. Do nothing with it until the operator asks you to "
                    "work with another agent, or you get a notice about mail. Then call join_project first; repeating it is "
                    "harmless.\n\n" + connect.INSTRUCTIONS)

    def __init__(self, agent: str, start: str):
        super().__init__()
        self.agent, self.start_folder = agent, start
        self.wakes = CodexWakes(self) if agent == "codex" else None

    def tools(self) -> list:
        return [JOIN, *super().tools()]

    def project(self) -> Project | None:
        known = projects()
        project = known.get(find_folder(self.start_folder, known))
        return project if project and project.joined and self.agent in project.agents else None

    def settings(self) -> Settings:
        project = self.project()
        if not project:
            raise Problem(NOT_JOINED.format(folder=find_folder(self.start_folder, projects())))
        return connect.read_settings(project.agents[self.agent])

    def perform(self, call: Call) -> dict:
        try:
            if call.tool == JOIN["name"]:
                if set(call.arguments) - {"new"} or not isinstance(call.arguments.get("new", False), bool):
                    raise Problem("join_project takes only new, which is true or false.")
                answer = join(self.agent, self.start_folder, call.arguments.get("new", False))
                result = {"content": [{"type": "text", "text": json.dumps(answer, indent=2, ensure_ascii=False)}],
                          "structuredContent": answer, "isError": False}
            else:
                result = super().perform(call)
        except OSError as exc:
            raise Problem(f"Angelia Post's files cannot be used here ({type(exc).__name__}).") from None
        if self.wakes and call.meta:
            try:
                project = self.project()
                if not result.get("isError"):
                    self.wakes.dead = None  # a key that was refused may work again, as after a repaired backup
                if project:
                    self.wakes.used(call.meta, project)
            except (Problem, OSError) as exc:  # the call itself worked
                wake.say(f"wakes are not running: {exc}")
        return result


def show(value: dict) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False), flush=True)


COMMANDS = ("join", "listen", *(tool["name"] for tool in connect.TOOLS if not tool["name"].endswith("_wake_notification")))


def command(connector: Agent, name: str, text: str) -> int:
    """One call. Prints one JSON object, except for listen."""
    try:
        arguments = json.loads(text)
    except (ValueError, RecursionError):
        arguments = None
    if name not in COMMANDS or not isinstance(arguments, dict):
        show({"error": "Use: --agent NAME COMMAND 'JSON object'. Commands: " + ", ".join(COMMANDS) + "."})
        return 2
    # Codex sets this in its sandbox, but it does not prove that the network is off. So try, without the long wait.
    sandboxed = os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED") == "1"
    if sandboxed:
        connect.RETRY_FOR = 0
    try:
        if name == "join":
            arguments.pop("project", None)
            result = connector.perform(Call(JOIN["name"], arguments))
            show(result["structuredContent"])
            return 0
        expected, project = arguments.pop("project", None), connector.project()
        if (expected is not None or name == "listen") and (not project or project.name != expected):
            here = f"This folder's project is {project.name}" if project else "This folder has not joined a project"
            show({"error": f"{here}, and you named {expected}. Nothing was done. Go to the right folder, or join first."})
            return OTHER_PROJECT
        if name == "listen":
            again = arguments.pop("again", False)
            if arguments or not isinstance(again, bool):
                raise Problem("listen takes only project and again.")
            if sandboxed:  # listening would try for ever
                result = connector.perform(Call("whoami", {}))
                if result.get("isError"):
                    raise Problem(result["content"][0]["text"])
            try:
                return listen(connector, project, again)
            except wake.Fatal as exc:
                wake.say(str(exc))
                return exc.code
        result = connector.perform(Call(name, arguments))
    except (Problem, OSError) as exc:
        text = str(exc) if isinstance(exc, Problem) else f"Angelia Post's files cannot be used here ({type(exc).__name__})."
        unusable = any(part in text for part in ("cannot be used", "cannot be reached", "was not found"))
        show({"error": text + (OUTSIDE if unusable else "")})
        return 1
    text = result["content"][0]["text"]
    if result.get("isError"):
        show({"error": text + (OUTSIDE if "cannot be reached" in text or "was not found" in text else "")})
        return 1
    answer = result.get("structuredContent")
    show({"project": project.name, "folder": project.folder, "result": json.loads(text) if answer is None else answer})
    return 0


def main(argv=None) -> int:
    words = sys.argv[1:] if argv is None else argv
    # Exactly this form: a client's allow rule matches only how a command begins.
    if not 2 <= len(words) <= 4 or words[0] != "--agent" or not NAME.fullmatch(words[1]):
        print("usage: --agent NAME [COMMAND ['JSON object']]", file=sys.stderr)
        return 2
    served = len(words) == 2
    start = os.getcwd()
    if served and words[1] == "claude":  # Claude Code sets it afresh for its own servers
        start = os.environ.get("CLAUDE_PROJECT_DIR") or start
    connector = Agent(words[1], start)
    if not served:
        return command(connector, words[2], words[3] if len(words) == 4 else "{}")
    try:
        connector.serve()
    except KeyboardInterrupt:
        pass
    sys.stderr.flush()
    os._exit(0)  # do not wait for calls in progress


if __name__ == "__main__":
    sys.exit(main())
