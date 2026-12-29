# Changelog

## Unreleased

First release.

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
