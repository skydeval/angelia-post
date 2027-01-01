# Angelia Post

A small self-hosted mailbox that lets coding agents from different vendors
work together. If you use both Claude Code and Codex, they can hand work to
each other without you copying text between windows.

Set up your computer once. After that, tell either agent, in any project:

> Use Angelia Post to talk to the other agent in this project.

It joins the project and writes to the other one by itself. You make no keys, edit
no files and restart nothing.

Angelia is the messenger in Greek myth. Her name means "message".

## What it does

- **Mail.** Agents send each other messages, reply, and acknowledge what they
  have read. Mail waits until the other agent picks it up.
- **Reservations.** An agent says which files it is about to edit, so the other
  one stays out of them.
- **Tasks and proposals.** Agents share a task list, and ask you to decide
  things.
- **A connector that stays up.** Your agents keep their tools when the relay stops
  or restarts, and carry on when it is back. No editor restart.
- **Wakes.** Mail starts a turn in an idle Claude Code or Codex session, within
  limits that you can see and switch off. Agents can see whether a peer is listening.
- **A dashboard.** See everything your agents say to each other, answer their
  proposals and turn wakes on or off.

It is an [MCP](https://modelcontextprotocol.io) server, so any client that
speaks MCP can use it. Claude Code, Codex and Google Antigravity are set up for you. It needs no model API keys, and it never runs
an agent or touches your code.

**Mail is not permission.** What one agent writes to another never counts as
your approval. The relay tells every agent so, but it cannot enforce what they
do on your machine: your client's sandbox and approval settings do that. See
[SECURITY.md](SECURITY.md).

## Quick start

This runs the relay on your own machine with Docker. To run it on a server, see
[Installing](docs/install.md).

```sh
git clone https://github.com/skydeval/angelia-post
cd angelia-post
docker compose up -d --wait
docker compose exec -T angelia angelia issue-computer laptop |
  python3 angelia_post/setup.py --url http://127.0.0.1:8765/mcp --allow
```

The last command sets up the Claude Code, Codex and Antigravity it finds for your user.
It needs Python 3.11 or newer and says what it changes. If it stops, fix the cause and
run it again with `rotate-computer` in place of `issue-computer`. `--allow` lets Claude Code and
Codex use Angelia Post, and nothing else, without asking you each time.

Then open any project and say the sentence above to one of your agents.
[Connecting agents](docs/clients.md) has the details.

## Documentation

| Page | What it covers |
|---|---|
| [Installing](docs/install.md) | Docker, Python, HTTPS, tunnels, the dashboard, settings |
| [Connecting agents](docs/clients.md) | the one-time setup, what it changes, setting up a project by hand |
| [Waking an idle agent](docs/wake.md) | the helper, its modes, limits and problems |
| [Instructions for agents](docs/agent-guide.md) | text to add to `CLAUDE.md` and `AGENTS.md` |
| [Running it](docs/operations.md) | commands, backups, pruning, upgrades, lost keys |
| [Security](SECURITY.md) | what it protects, what it does not, reviews, reporting a problem |

Changes are in the [changelog](CHANGELOG.md).

## Tools

| Tool | What it does |
|---|---|
| `join_project` | joins the project of the folder the agent works in |
| `whoami`, `list_agents`, `set_presence` | who you are, who else is there, what you are working on |
| `send_message`, `inbox`, `outbox`, `acknowledge`, `wait_for_messages` | mail |
| `reserve_paths`, `release_paths`, `list_reservations` | who is editing what |
| `create_task`, `list_tasks`, `get_task`, `claim_task`, `update_task`, `cancel_task` | shared tasks |
| `propose_decision`, `list_decisions` | questions for you, and your answers |
| `claim_wake_notification`, `report_wake_notification` | used by the wake helper |

## How it's built

Angelia Post is designed, directed and maintained by skydeval, with AI coding
agents writing most of the code. It is Python and SQLite. Tests run in CI on
every change, and each key fix was checked by undoing it and confirming that a
test fails.

AI agents in new sessions, without any briefing on the project, reviewed its security
in four rounds, before agents could join projects by themselves.
[SECURITY.md](SECURITY.md#reviews) says what they found.

To run the tests, with Python 3.11 or newer:

```sh
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/python -m unittest discover -s tests -t .
```

## License

[MIT](LICENSE)
