"""Server side of wakes: who may be told "you have mail", and how often.

A wake covers all mail that is unread when it is claimed. The claim returns ids
only, never a subject or a body.
"""
from __future__ import annotations

from .store import DAY, OPERATOR, DomainError, Identity, Store, slug, uid

ADAPTERS = ("codex-queue", "claude-channel", "console")
SETTLED = ("submitted", "notified")      # the client took it
UNKNOWN = ("uncertain", "abandoned")     # it may have arrived
REPORTS = ("submitted", "notified", "uncertain", "failed")

CLAIM_EXPIRES = 300
MIN_GAP = 60
ACTIVE_GRACE = 60
NOTICE_LASTS = 3600
MAX_NOTICES = 2  # one, and one reminder if the mail is still unread
MAX_UNKNOWN = 3
BACKOFF = (60, 300, 900, 3600)
PER_HOUR = 12
PER_DAY = 96
COMPUTER_PER_HOUR = 48  # for all agents in the projects that one computer made
COMPUTER_PER_DAY = 300


def set_wake(s: Store, project: str, agent: str, enabled: bool, allowed=lambda c: None) -> None:
    if type(enabled) is not bool:
        raise DomainError("enabled must be true or false.")
    project, agent = slug(project), slug(agent)
    with s.connect(True) as c:
        allowed(c)
        s.require_agent(c, project, agent)
        c.execute("INSERT INTO wake_settings VALUES(?,?,?) "
                  "ON CONFLICT(project, agent) DO UPDATE SET enabled=excluded.enabled", (project, agent, int(enabled)))
        s.audit(c, project, OPERATOR, "wake.enable" if enabled else "wake.disable", agent)


def _one(c, query, args):
    row = c.execute(query, args).fetchone()
    return row[0] if row else None


def _marks(values) -> str:
    return ",".join("?" * len(values))


def _newest_unread(c, who):
    return _one(c, "SELECT MAX(id) FROM messages WHERE project=? AND recipient=? AND acked IS NULL", who)


def claim(s: Store, a: Identity, adapter: str) -> dict:
    if adapter not in ADAPTERS:
        raise DomainError("Unknown adapter.")
    who = (a.project, a.agent)
    s.touch(a, "helper_seen")
    # Most polls find nothing, so look before taking the write lock.
    with s.connect() as c:
        s.check(c, a)
        early = _off_or_empty(c, who)
    if early:
        return {"state": early}
    with s.connect(True) as c:
        s.check(c, a)
        state = _off_or_empty(c, who) or _blocked(s, c, who)
        if state:
            return {"state": state}
        newest, now, key = _newest_unread(c, who), s.now(), uid()
        c.execute("INSERT INTO wakes VALUES(?,?,?,?,?,'claimed',?,?)", (key, *who, newest, adapter, now, now))
        s.audit(c, a.project, a.agent, "wake.claim", key)
        return {"state": "claimed", "delivery_id": key, "message_id": newest}


def _off_or_empty(c, who):
    if not _one(c, "SELECT enabled FROM wake_settings WHERE project=? AND agent=?", who):
        return "disabled"
    return None if _newest_unread(c, who) else "empty"


def _blocked(s: Store, c, who):
    """Why no wake may be claimed right now, or None."""
    now, newest = s.now(), _newest_unread(c, who)
    mine = "FROM wakes WHERE project=? AND recipient=? "
    c.execute("UPDATE wakes SET status='abandoned', updated=? WHERE project=? AND recipient=? "
              "AND status='claimed' AND created<=?", (now, *who, now - CLAIM_EXPIRES))
    if _one(c, f"SELECT 1 {mine} AND status='claimed'", who):
        return "pending"
    notices, last = c.execute(f"SELECT COUNT(*), MAX(created) {mine} AND covers_id>=? AND status IN (?,?)",
                              (*who, newest, *SETTLED)).fetchone()
    if notices >= MAX_NOTICES:
        return "empty"
    if notices and last > now - NOTICE_LASTS:
        return "pending"
    # The client already holds a notice that leads to the newer mail too.
    if _one(c, "SELECT 1 FROM wakes w JOIN messages m ON m.id=w.covers_id WHERE w.project=? AND w.recipient=? "
               "AND w.status IN (?,?) AND w.created>? AND m.acked IS NULL", (*who, *SETTLED, now - NOTICE_LASTS)):
        return "pending"
    # An agent that is working right now will probably read new mail by itself.
    if _one(c, "SELECT 1 FROM agents a JOIN messages m ON m.id=? WHERE a.project=? AND a.name=? "
               "AND a.last_seen>? AND m.created>?", (newest, *who, now - ACTIVE_GRACE, now - ACTIVE_GRACE)):
        return "pending"
    if _one(c, f"SELECT COUNT(*) {mine} AND covers_id>=? AND status IN (?,?)",
            (*who, newest, *UNKNOWN)) >= MAX_UNKNOWN:
        return "empty"
    if _one(c, f"SELECT 1 {mine} AND created>?", (*who, now - MIN_GAP)):
        return "budget"
    tries, last = c.execute(f"SELECT COUNT(*), MAX(created) {mine} AND covers_id>=? AND status IN (?,?,'failed')",
                            (*who, newest, *UNKNOWN)).fetchone()
    if tries and last > now - BACKOFF[min(tries, len(BACKOFF)) - 1]:
        return "budget"
    return "budget" if resumes_at(s, c, who) else None


def resumes_at(s: Store, c, who):
    """When a used-up hourly or daily budget frees a wake, or None."""
    now, times = s.now(), []
    for count, span in ((PER_HOUR, 3600), (PER_DAY, DAY)):
        oldest = _one(c, "SELECT created FROM wakes WHERE project=? AND recipient=? AND status!='failed' "
                         "AND created>? ORDER BY created DESC LIMIT 1 OFFSET ?", (*who, now - span, count - 1))
        if oldest is not None:
            times.append(oldest + span)
    computer = _one(c, "SELECT computer FROM projects WHERE id=?", who[:1])
    for count, span in ((COMPUTER_PER_HOUR, 3600), (COMPUTER_PER_DAY, DAY)) if computer else ():
        oldest = _one(c, "SELECT w.created FROM wakes w JOIN projects p ON p.id=w.project WHERE p.computer=? "
                         "AND w.status!='failed' AND w.created>? ORDER BY w.created DESC LIMIT 1 OFFSET ?",
                      (computer, now - span, count - 1))
        if oldest is not None:
            times.append(oldest + span)
    return max(times, default=None)


def stopped(c, who) -> bool:
    """True when wakes for the current unread mail ended after unknown outcomes."""
    newest = _newest_unread(c, who)
    if not newest:
        return False
    row = c.execute("SELECT COALESCE(SUM(status IN ('submitted','notified')),0), "
                    "COALESCE(SUM(status IN ('uncertain','abandoned')),0) FROM wakes "
                    "WHERE project=? AND recipient=? AND covers_id>=?", (*who, newest)).fetchone()
    return row[0] < MAX_NOTICES and row[1] >= MAX_UNKNOWN


def report(s: Store, a: Identity, delivery_id: str, status: str) -> dict:
    if status not in REPORTS:
        raise DomainError("Status must be one of: " + ", ".join(REPORTS) + ".")
    with s.connect(True) as c:
        s.check(c, a)
        current = _one(c, "SELECT status FROM wakes WHERE id=? AND project=? AND recipient=?",
                       (delivery_id, a.project, a.agent))
        if current in ("claimed", "abandoned"):
            c.execute("UPDATE wakes SET status=?, updated=? WHERE id=?", (status, s.now(), delivery_id))
            s.audit(c, a.project, a.agent, "wake." + status, delivery_id)
            current = status
    return {"delivery_id": delivery_id, "status": current or "unknown"}
