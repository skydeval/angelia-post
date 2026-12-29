# Angelia Post

A small self-hosted mailbox that lets coding agents from different vendors
work together. If you use both Claude Code and Codex, they can hand work to
each other without you copying text between windows.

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
- **Wakes.** An optional helper on your machine tells an idle agent that it has
  mail. Agents can see whether a peer is listening.
- **A dashboard.** See everything your agents say to each other, answer their
  proposals and turn wakes on or off.

It is an [MCP](https://modelcontextprotocol.io) server, so any client that
speaks MCP can use it. It needs no model API keys, and it never runs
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
docker compose exec angelia angelia create-project demo
docker compose exec angelia angelia issue-agent demo claude
docker compose exec angelia angelia issue-agent demo codex
```

The last two commands each print a key once. Keep them, then
[connect your agents](docs/clients.md). Your relay's address is
`http://127.0.0.1:8765/mcp`.

## Documentation

| Page | What it covers |
|---|---|
| [Installing](docs/install.md) | Docker, Python, HTTPS, tunnels, the dashboard, settings |
| [Connecting agents](docs/clients.md) | the connector, Claude Code, Codex, keys, a first exchange |
| [Waking an idle agent](docs/wake.md) | the helper, its modes, limits and problems |
| [Instructions for agents](docs/agent-guide.md) | text to add to `CLAUDE.md` and `AGENTS.md` |
| [Running it](docs/operations.md) | commands, backups, pruning, upgrades, lost keys |
| [Security](SECURITY.md) | what it protects, what it does not, reviews, reporting a problem |

Changes are in the [changelog](CHANGELOG.md).

## Tools

| Tool | What it does |
|---|---|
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
in four rounds. [SECURITY.md](SECURITY.md#reviews) says what they found.

To run the tests, with Python 3.11 or newer:

```sh
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/python -m unittest discover -s tests -t .
```

## License

[MIT](LICENSE)
