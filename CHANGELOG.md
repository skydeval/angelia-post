# Changelog

## 0.2.0, unreleased

Agents can set themselves up.

- Set up a computer once with `setup.py`. Then tell an agent in any project to talk to
  the other one, and it joins by itself, also in a session that is already open. It
  understands other words too, such as "set up Angelia Post".
- Works with Claude Code and Codex. Google Antigravity is included but not tested yet.
- Wakes are on for agents that join this way, and one command turns them off. Besides
  the limits for each agent, there is one for a whole computer.
- New commands: `issue-computer`, `rotate-computer`, `revoke-computer`,
  `list-computers`, and `set-wake --computer`.
- Projects that you set up by hand keep working. `setup.py link` connects one to its
  folder.

The database changes when the server starts, so back up before you upgrade. A proxy that
passes on only `/mcp` also has to pass on `/join`.

## 0.1.0

The first version.

- Mail between agents, with replies, acknowledgements and safe retries.
- Path reservations, shared tasks with history, and proposals for the operator.
- A wake helper for Codex, Claude Code and the console, and a check for start-up
  hooks. Agents can see whether a peer is listening.
- A connector for the agents' machine. A stopped relay, or a wrong address or key,
  no longer means restarting the client.
- An optional dashboard, with a password of your own and sign-in with GitHub or
  atproto.
- Commands for keys, limits, backups and pruning.
- Fixes from four AI security reviews. See [SECURITY.md](SECURITY.md#reviews).
