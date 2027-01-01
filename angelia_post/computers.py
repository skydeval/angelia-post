"""Computer keys: what lets the agents on one machine join projects by themselves.

A computer key can make projects and add agents to the projects it made. It can
never replace an agent's key, so it opens no existing agent's mail.
"""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass

from .store import DAY, OPERATOR, RELAY, DomainError, Store, slug, token_hash

PREFIX = "rlc_"
HASH = re.compile(r"[0-9a-f]{64}")
MAX_AGENTS = 8          # in one project
NEW_AGENTS_PER_DAY = 60


class Refused(Exception):
    """The project belongs to someone else, or a name in it is taken."""

    def __init__(self, code: str, text: str, **more):
        super().__init__(text)
        self.answer = {"error": text, "code": code, **more}


@dataclass(frozen=True)
class Computer:
    name: str
    digest: str


def actor(name: str) -> str:
    return f"@computer:{name}"


# --- for the operator -------------------------------------------------------

def issue(s: Store, name: str, *, wakes: bool = True, rotate: bool = False) -> str:
    name, token = slug(name), PREFIX + secrets.token_urlsafe(32)
    with s.connect(True) as c:
        exists = c.execute("SELECT 1 FROM computers WHERE name=?", (name,)).fetchone()
        if exists and not rotate:
            raise DomainError("That computer already exists. Use rotate-computer to replace its key.")
        if rotate and not exists:
            raise DomainError("That computer does not exist.")
        if exists:
            c.execute("UPDATE computers SET digest=?, revoked=0, last_used=NULL WHERE name=?", (token_hash(token), name))
        else:
            c.execute("INSERT INTO computers(name, digest, wakes, created) VALUES(?,?,?,?)",
                      (name, token_hash(token), int(wakes), s.now()))
        s.audit(c, RELAY, OPERATOR, "computer.rotate" if rotate else "computer.issue", name)
    return token


def listing(s: Store) -> list[dict]:
    with s.connect() as c:
        return s.rows(c, "SELECT name, wakes, created, last_used, revoked, (SELECT COUNT(*) FROM projects p "
                         "WHERE p.computer=computers.name) AS projects FROM computers ORDER BY name")


def _require(c, name: str) -> str:
    name = slug(name)
    if not c.execute("SELECT 1 FROM computers WHERE name=?", (name,)).fetchone():
        raise DomainError("That computer does not exist.")
    return name


def _agents(s: Store, c, name: str) -> list[dict]:
    return s.rows(c, "SELECT a.project, a.name FROM agents a JOIN projects p ON p.id=a.project "
                     "WHERE p.computer=? AND a.revoked=0", (name,))


def revoke(s: Store, name: str, agents: bool = False) -> int:
    """Stop the key, and with `agents` every agent in its projects. Returns how many agents that were."""
    with s.connect(True) as c:
        name = _require(c, name)
        c.execute("UPDATE computers SET revoked=1 WHERE name=?", (name,))
        s.audit(c, RELAY, OPERATOR, "computer.revoke", name)
        found = _agents(s, c, name) if agents else []  # no more can be added from here on
    for agent in found:
        s.revoke(agent["project"], agent["name"])
    return len(found)


def set_wake(s: Store, name: str, enabled: bool) -> int:
    """For new agents, and for every agent in the computer's projects now."""
    with s.connect(True) as c:
        name = _require(c, name)
        c.execute("UPDATE computers SET wakes=? WHERE name=?", (int(enabled), name))
        found = _agents(s, c, name)
        for agent in found:
            _wake(c, agent["project"], agent["name"], enabled)
        s.audit(c, RELAY, OPERATOR, "computer.wake-on" if enabled else "computer.wake-off", name)
    return len(found)


def _wake(c, project: str, agent: str, enabled: bool) -> None:
    c.execute("INSERT INTO wake_settings VALUES(?,?,?) ON CONFLICT(project, agent) DO UPDATE SET "
              "enabled=excluded.enabled", (project, agent, int(enabled)))


# --- for the agents' machine ------------------------------------------------

def authenticate(s: Store, token: str) -> Computer | None:
    if not token.startswith(PREFIX) or len(token) > 128:
        return None
    digest = token_hash(token)
    with s.connect() as c:
        row = c.execute("SELECT name FROM computers WHERE digest=? AND revoked=0", (digest,)).fetchone()
        return Computer(row["name"], digest) if row else None


def join(s: Store, computer: Computer, request: dict) -> dict:
    """Add agents by the hashes of keys that were made on their own machine."""
    if not isinstance(request, dict) or set(request) not in (set(), {"project", "agents"}):
        raise DomainError("Send project and agents, or an empty object.")
    project = agents = None
    if request:
        project, agents = slug(request["project"]), request["agents"]
        if not isinstance(agents, dict) or not 1 <= len(agents) <= MAX_AGENTS:
            raise DomainError(f"agents must name 1–{MAX_AGENTS} agents.")
        if any(slug(name) != name for name in agents):
            raise DomainError("Write agent names in lower case.")
        if not all(isinstance(key, str) and HASH.fullmatch(key) for key in agents.values()):
            raise DomainError("A key hash is the SHA-256 of the key, as 64 lower-case hex digits.")
    with s.connect(True) as c:
        row = c.execute("SELECT wakes FROM computers WHERE name=? AND digest=? AND revoked=0",
                        (computer.name, computer.digest)).fetchone()
        if not row:
            raise DomainError("This computer key was revoked or replaced.")
        c.execute("UPDATE computers SET last_used=? WHERE name=?", (s.now(), computer.name))
        if project is None:
            return {"computer": computer.name, "wakes": bool(row["wakes"])}
        return _join(s, c, computer, bool(row["wakes"]), project, agents)


def _join(s: Store, c, computer: Computer, wakes: bool, project: str, agents: dict) -> dict:
    owner = c.execute("SELECT computer FROM projects WHERE id=?", (project,)).fetchone()
    if owner and owner["computer"] != computer.name:
        by = "computer" if owner["computer"] else "operator"
        text = {"operator": "The operator made a project of this name by hand.",
                "computer": "Another computer uses a project of this name."}[by]
        raise Refused("project_taken", text, by=by)
    known = {row["name"]: row for row in c.execute("SELECT name, token_hash, revoked FROM agents WHERE project=?",
                                                   (project,))}
    state, new = {}, []
    for name, key in agents.items():
        if name in known:
            good = not known[name]["revoked"] and secrets.compare_digest(known[name]["token_hash"], key)
        else:
            good = not c.execute("SELECT 1 FROM agents WHERE token_hash=?", (key,)).fetchone()
            good = good and key not in [agents[other] for other in new]
            if good:
                new.append(name)
        state[name] = "ok" if good else "taken"
    if not owner and len(new) < len(agents):
        raise Refused("agent_taken", "One of these keys is in use elsewhere.")
    problem = None
    if new:
        try:
            _room(s, c, computer, len(known) + len(new), len(new))
        except DomainError as exc:
            if not owner:
                raise
            problem = str(exc)  # the agents that are there already carry on
            state.update(dict.fromkeys(new, "full"))
            new = []
    who = actor(computer.name)
    if not owner:
        c.execute("INSERT INTO projects(id, created, computer) VALUES(?,?,?)", (project, s.now(), computer.name))
        s.audit(c, project, who, "project.create", project)
    for name in new:
        c.execute("INSERT INTO agents(project, name, token_hash) VALUES(?,?,?)", (project, name, agents[name]))
        _wake(c, project, name, wakes)
        s.audit(c, project, who, "agent.join", name)
        s.audit(c, RELAY, who, "agent.join", f"{project}/{name}")  # the daily limit counts these
    on = {row["agent"] for row in c.execute("SELECT agent FROM wake_settings WHERE project=? AND enabled=1", (project,))}
    answer = {"project": project, "computer": computer.name, "created": not owner,
              "agents": {name: {"state": state[name], "wakes": name in on} for name in agents}}
    return {**answer, "problem": problem} if problem else answer


def _room(s: Store, c, computer: Computer, total: int, new: int) -> None:
    if total > MAX_AGENTS:
        raise DomainError(f"Limit reached: {MAX_AGENTS} agents in one project.")
    today = c.execute("SELECT COUNT(*) FROM audit WHERE project=? AND actor=? AND action='agent.join' AND created>?",
                      (RELAY, actor(computer.name), s.now() - DAY)).fetchone()[0]
    if today + new > NEW_AGENTS_PER_DAY:
        raise DomainError(f"This computer may add {NEW_AGENTS_PER_DAY} agents in 24 hours. Try again later.")
    if s.used_bytes(c) >= s.max_bytes:
        raise DomainError("The relay's storage is full. Ask the operator to prune it.")
