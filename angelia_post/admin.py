"""What only the operator can do: dashboard sessions, overview, prune, backup."""
from __future__ import annotations

import os
import secrets
import sqlite3
import time
from pathlib import Path

from . import wake_rules
from .store import DAY, FINAL, HELPER_SILENT, OPERATOR, RELAY, DomainError, Store, token_hash

SESSION_SECONDS = 8 * 3600
PRUNE_BATCH = 200
PRUNE_PAUSE = 0.05  # lets waiting writes in between batches


def issue_operator(s: Store) -> str:
    key = "rlo_" + secrets.token_urlsafe(32)
    with s.connect(True) as c:
        replaced = c.execute("SELECT 1 FROM operator_key").fetchone()
        c.execute("INSERT INTO operator_key VALUES(1,?) ON CONFLICT(singleton) DO UPDATE SET digest=excluded.digest",
                  (token_hash(key),))
        c.execute("DELETE FROM operator_sessions")
        s.audit(c, RELAY, OPERATOR, "operator_key.rotate" if replaced else "operator_key.issue", "dashboard")
    return key


def login(s: Store, key: str) -> str | None:
    if not isinstance(key, str) or not key.startswith("rlo_") or len(key) > 128:
        return None
    # Read first: a wrong key must not take the write lock.
    with s.connect() as c:
        row = c.execute("SELECT digest FROM operator_key").fetchone()
    if not row or not secrets.compare_digest(row[0], token_hash(key)):
        return None
    session = secrets.token_urlsafe(32)
    with s.connect(True) as c:
        row = c.execute("SELECT digest FROM operator_key").fetchone()
        if not secrets.compare_digest(row[0], token_hash(key)):
            return None
        c.execute("DELETE FROM operator_sessions WHERE expires<=?", (s.now(),))
        c.execute("INSERT INTO operator_sessions VALUES(?,?)", (token_hash(session), s.now() + SESSION_SECONDS))
        s.audit(c, RELAY, OPERATOR, "dashboard.login", "dashboard")
    return session


def valid_session(s: Store, session: str) -> bool:
    if not session or len(session) > 128:
        return False
    with s.connect() as c:
        return bool(c.execute("SELECT 1 FROM operator_sessions WHERE digest=? AND expires>?",
                              (token_hash(session), s.now())).fetchone())


def logout(s: Store, session: str) -> None:
    with s.connect(True) as c:
        c.execute("DELETE FROM operator_sessions WHERE digest=?", (token_hash(session),))
        s.audit(c, RELAY, OPERATOR, "dashboard.logout", "dashboard")


def audit_list(s: Store, project: str | None, limit: int = 50) -> list[dict]:
    """Newest first. `None` means events that belong to no project."""
    with s.connect() as c:
        scope = RELAY if project is None else s.require_project(c, project)
        return s.rows(c, "SELECT id, actor, action, target, created FROM audit WHERE project=? ORDER BY id DESC LIMIT ?",
                      (scope, min(max(limit, 1), 1000)))


def snapshot(s: Store, project: str | None) -> dict:
    """Everything the dashboard shows, read at one moment."""
    with s.connect() as c:
        c.execute("BEGIN")
        projects = s.rows(c, "SELECT id, created, (SELECT COUNT(*) FROM agents a WHERE a.project=p.id AND a.revoked=0) "
                             "AS agents FROM projects p ORDER BY id")
        ids = [p["id"] for p in projects]
        if project is None:
            project = ids[0] if ids else None
        elif project not in ids:
            raise DomainError("Project not found.")
        out = {"projects": projects, "selected": project,
               "storage_percent": round(100 * s.used_bytes(c) / s.max_bytes),
               "relay_audit": s.rows(c, "SELECT actor, action, target, created FROM audit WHERE project=? "
                                        "ORDER BY id DESC LIMIT 20", (RELAY,))}
        if project is None:
            return out
        now, one = s.now(), (project,)
        agents = s.rows(c, """SELECT a.name, a.revoked, a.last_seen, a.status, a.status_set, a.helper_seen,
            COALESCE(w.enabled, 0) AS wake_enabled, COALESCE(a.helper_seen>?, 0) AS helper_running,
            (SELECT COUNT(*) FROM messages m WHERE m.project=a.project AND m.recipient=a.name AND m.acked IS NULL)
              AS unread
            FROM agents a LEFT JOIN wake_settings w ON w.project=a.project AND w.agent=a.name
            WHERE a.project=? ORDER BY a.name""", (now - HELPER_SILENT, project))
        for agent in agents:
            who = (project, agent["name"])
            agent["wake_resumes"] = wake_rules.resumes_at(s, c, who)
            agent["wake_stopped"] = wake_rules.stopped(c, who)
        count = lambda query, *args: c.execute("SELECT COUNT(*) FROM " + query, args).fetchone()[0]
        return {
            **out,
            "agents": agents,
            "messages": s.rows(c, s.MAIL + "WHERE project=? ORDER BY id DESC LIMIT 100", one),
            "tasks": s.rows(c, s.TASK + "WHERE project=? ORDER BY updated DESC, seq DESC LIMIT 100", one),
            "decisions": s.rows(c, s.DECISION + "WHERE project=? ORDER BY seq DESC LIMIT 100", one),
            "leases": s.rows(c, "SELECT path, owner, expires FROM leases WHERE project=? AND expires>? "
                                "ORDER BY path_key LIMIT 200", (project, now)),
            "wakes": s.rows(c, "SELECT w.recipient, w.covers_id, w.adapter, w.status, w.created, w.updated, "
                               "(m.id IS NOT NULL AND m.acked IS NULL) AS still_unread FROM wakes w "
                               "LEFT JOIN messages m ON m.id=w.covers_id WHERE w.project=? "
                               "ORDER BY w.created DESC, w.rowid DESC LIMIT 100", one),
            "audit": s.rows(c, "SELECT actor, action, target, created FROM audit WHERE project=? "
                               "ORDER BY id DESC LIMIT 100", one),
            "counts": {
                "unread": count("messages WHERE project=? AND acked IS NULL", project),
                "open_tasks": count("tasks WHERE project=? AND status NOT IN (?,?)", project, *FINAL),
                "pending": count("decisions WHERE project=? AND status='proposed'", project),
                "leases": count("leases WHERE project=? AND expires>?", project, now),
            },
        }


def prune(s: Store, days: int, dry_run: bool = False) -> dict[str, int]:
    """Delete old finished records in small batches, so the server is never locked out for long."""
    if days < 2:
        raise DomainError("--older-than must be at least 2 days.")
    cut = s.now() - days * DAY
    # The last notices stay, or old unread mail would start waking the agent again.
    enough = max(wake_rules.MAX_NOTICES, wake_rules.MAX_UNKNOWN)
    keep = f"""id NOT IN (SELECT id FROM (SELECT id, ROW_NUMBER() OVER (
                PARTITION BY project, recipient, status IN ('submitted','notified')
                ORDER BY covers_id DESC, created DESC) AS place FROM wakes WHERE status!='failed')
                WHERE place<={enough})"""
    revoked = "EXISTS(SELECT 1 FROM agents a WHERE a.project=messages.project AND a.name=recipient AND a.revoked=1)"
    rules = {
        "messages": (f"(acked<? OR (created<? AND {revoked}))", (cut, cut)),
        "tasks": ("status IN (?,?) AND updated<?", (*FINAL, cut)),
        "audit": ("created<?", (cut,)),
        "wakes": (f"created<? AND {keep}", (cut,)),
    }
    removed = {}
    for table, (where, args) in rules.items():
        if dry_run:
            with s.connect() as c:
                removed[table] = c.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]
            continue
        # Search without the write lock; it can take a while.
        with s.connect() as c:
            found = [row[0] for row in c.execute(f"SELECT rowid FROM {table} WHERE {where}", args)]
        if table == "wakes":  # what may go now may also go later, so skip the costly part
            where = "created<?"
        removed[table] = 0
        for start in range(0, len(found), PRUNE_BATCH):
            batch = found[start:start + PRUNE_BATCH]
            with s.connect(True) as c:
                removed[table] += c.execute(f"DELETE FROM {table} WHERE rowid IN ({','.join('?' * len(batch))}) "
                                            f"AND {where}", (*batch, *args)).rowcount
            time.sleep(PRUNE_PAUSE)
    if not dry_run and any(removed.values()):
        with s.connect(True) as c:
            s.audit(c, RELAY, OPERATOR, "prune", f"older than {days} days")
    return removed


def backup(s: Store, destination: str) -> Path:
    target = Path(destination).expanduser().resolve()
    try:
        os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        raise DomainError(f"{target} already exists.") from None
    try:
        out = sqlite3.connect(target)
        try:
            with s.connect() as c:
                c.backup(out)
        finally:
            out.close()
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target
