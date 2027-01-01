"""Commands for the operator. None of these are reachable over the network."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys

from . import __version__, admin, computers, signin, wake_rules
from .store import Busy, DomainError, StorageError, Store


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="angelia", description="Run and manage an Angelia Post relay.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--db", default=os.environ.get("ANGELIA_DB", "./data/angelia.sqlite3"),
                   help="database file (default: ANGELIA_DB, or ./data/angelia.sqlite3)")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name, text, *names):
        command = sub.add_parser(name, help=text, description=text)
        for argument in names:
            command.add_argument(argument)
        return command

    add("serve", "Run the server.")
    add("init", "Create the database.")
    add("create-project", "Add a project.", "project")
    add("list-projects", "List projects.")
    add("issue-agent", "Add an agent and print its key once.", "project", "agent")
    add("rotate-agent", "Replace an agent's key and print the new one once. Turns wake off.", "project", "agent")
    add("revoke-agent", "Stop an agent's key, free its reservations and reopen its tasks.", "project", "agent")
    add("list-agents", "List a project's agents.", "project")
    c = add("set-wake", "Allow or stop wakes for an agent, or for all agents that joined from a computer.")
    c.add_argument("who", nargs="*", metavar="PROJECT AGENT", help="leave out with --computer")
    c.add_argument("state", choices=["on", "off"])
    c.add_argument("--computer", metavar="NAME", help="all agents in this computer's projects, and new ones")
    c = add("issue-computer", "Print a key once that lets the agents on a computer join projects by themselves.", "name")
    c.add_argument("--no-wakes", action="store_true", help="do not allow wakes for the agents that join")
    add("rotate-computer", "Replace a computer's key. It keeps its projects.", "name")
    c = add("revoke-computer", "Stop a computer's key. Its agents keep working unless you add --agents.", "name")
    c.add_argument("--agents", action="store_true", help="also revoke every agent in the projects it made")
    add("list-computers", "List computers.")
    add("release-task", "Take a task from its holder and reopen it.", "project", "task")
    add("cancel-task", "Cancel an unfinished task.", "project", "task")
    add("list-decisions", "List a project's decisions.", "project")
    c = add("resolve-decision", "Record your answer to a proposal.", "project", "decision")
    c.add_argument("status", choices=["accepted", "rejected"])
    c.add_argument("--note", required=True)
    c = add("audit", "Show recent events, newest first.")
    c.add_argument("project", nargs="?")
    c.add_argument("--relay", action="store_true", help="show events that belong to no project, such as logins")
    c.add_argument("--limit", type=int, default=50)
    c = add("issue-operator", "Print a temporary dashboard password once. Ends the old password and all sessions.")
    c.add_argument("--disconnect", action="store_true", help="also remove the connected GitHub and atproto accounts")
    c = add("prune", "Delete old finished records. Unread mail and unfinished tasks stay.")
    c.add_argument("--older-than", type=int, required=True, metavar="DAYS")
    c.add_argument("--dry-run", action="store_true", help="only count what would go")
    add("backup", "Copy the database safely while the server runs.", "destination")
    return p


def show(value) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False))


def run(a) -> None:
    if a.command == "serve":
        from .server import main as serve
        return serve(a.db)
    s = Store(a.db)
    if a.command == "init":
        s.init()
        return print(f"Database ready: {s.path}")
    s.require()
    if a.command == "create-project":
        s.project_create(a.project)
        print("Project created.")
    elif a.command == "list-projects":
        with s.connect() as c:
            show(s.rows(c, "SELECT id, created, computer FROM projects ORDER BY id"))
    elif a.command in ("issue-agent", "rotate-agent"):
        print(s.issue(a.project, a.agent, rotate=a.command == "rotate-agent"))
    elif a.command == "revoke-agent":
        print(f"Key revoked. Tasks reopened: {s.revoke(a.project, a.agent)}.")
    elif a.command == "list-agents":
        with s.connect() as c:
            show(s.rows(c, "SELECT name, revoked, last_seen, status FROM agents WHERE project=? ORDER BY name",
                        (s.require_project(c, a.project),)))
    elif a.command == "set-wake":
        if bool(a.computer) == bool(a.who) or (a.who and len(a.who) != 2):
            raise DomainError("Name a project and an agent, or use --computer.")
        if a.computer:
            count = computers.set_wake(s, a.computer, a.state == "on")
            return print(f"Wake is {a.state} for new agents of this computer, and for {count} it has now.")
        wake_rules.set_wake(s, *a.who, a.state == "on")
        print(f"Wake is {a.state}.")
    elif a.command in ("issue-computer", "rotate-computer"):
        rotate = a.command == "rotate-computer"
        print(computers.issue(s, a.name, rotate=rotate, wakes=rotate or not a.no_wakes))
    elif a.command == "revoke-computer":
        print(f"Key revoked. Agents revoked: {computers.revoke(s, a.name, a.agents)}.")
    elif a.command == "list-computers":
        show(computers.listing(s))
    elif a.command in ("release-task", "cancel-task"):
        release = a.command == "release-task"
        s.operator_task(a.project, a.task, "open" if release else "cancelled")
        print("Task reopened." if release else "Task cancelled.")
    elif a.command == "list-decisions":
        with s.connect() as c:
            show(s.rows(c, s.DECISION + "WHERE project=? ORDER BY seq DESC", (s.require_project(c, a.project),)))
    elif a.command == "resolve-decision":
        s.resolve(a.project, a.decision, a.status, a.note)
        print("Decision recorded.")
    elif a.command == "audit":
        if bool(a.project) == a.relay:
            raise DomainError("Name a project, or use --relay.")
        show(admin.audit_list(s, a.project, a.limit))
    elif a.command == "issue-operator":
        key, accounts = signin.issue_temporary(s, a.disconnect)
        print(key)
        for account in accounts:
            print(f"Still connected: {account['provider']} account {account['name']}. "
                  "If that is not yours, run this again with --disconnect.", file=sys.stderr)
    elif a.command == "prune":
        removed = admin.prune(s, a.older_than, a.dry_run)
        print(("Would delete: " if a.dry_run else "Deleted: ") + ", ".join(f"{n} {t}" for t, n in removed.items()) + ".")
    elif a.command == "backup":
        print(f"Backup written: {admin.backup(s, a.destination)}")


def main(argv=None) -> int:
    try:
        run(parser().parse_args(argv))
    except (DomainError, StorageError, OSError, sqlite3.Error) as exc:
        print(exc, file=sys.stderr)
        return 1
    except Busy:
        print("The database is busy. Try again in a moment.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
