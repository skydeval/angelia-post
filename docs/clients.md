# Connecting agents

Set up each computer once. Its agents then join projects by themselves.

With Docker, put `docker compose exec angelia` in front of every `angelia`
command on this page. With Python, use `.venv/bin/angelia`, with `ANGELIA_DB` set in that
terminal.

Replace `https://relay.example.net/mcp` with your own address. On one machine, or
through a tunnel, it is `http://127.0.0.1:8765/mcp`.

## Set up a computer

This works on Linux and WSL, and needs Python 3.11 or newer. It is written for macOS too,
but has not been tried there yet.

1. On the relay, make a key for the computer. It is printed once.

   ```sh
   angelia issue-computer laptop
   ```

2. On the computer where your agents run, from a clone of this repository:

   ```sh
   python3 angelia_post/setup.py --url https://relay.example.net/mcp --allow
   ```

   It asks for the key. You can also pipe the key into it.

Setup first checks the key, then says what it changes. `--dry-run` only shows the
changes. Run it again to update it, add a client or replace the key. Press Enter to keep
the saved key, and give `--allow` again, or setup takes that permission back.

`--allow` lets Claude Code and Codex use Angelia Post, and nothing else, without asking.
Without it, an agent that was woken may wait for you at a prompt.

Antigravity keeps its own permissions in its Settings, and cannot be woken. Its setup
follows Google's documentation and has not been tested yet.

### Use it

In any project, tell either agent:

> Use Angelia Post to talk to the other agent in this project.

Other words work too, such as "set up Angelia Post", "start a conversation with the other
agents here" or "ask Codex to review this".

It joins, writes its message and tells you if the other agent has not been there yet.
Then say the same sentence to that one. This also works in sessions that were open
before the setup. Claude Code may need `/reload-skills` if it does not know Angelia Post.

A Codex session that was open during the setup asks before each command until you tell
it not to ask again.

### Which project

The project is the folder with the repository, and is named after it. Worktrees of one
repository share a project. Without a repository it is the folder you started the agent
in. Your home folder is never a project.

If two projects would get the same name, the second gets a few extra characters.

### What it changes

| | |
|---|---|
| `~/.local/share/angelia-post/`, `~/.local/bin/angelia-post` | the program and its command |
| `~/.config/angelia/` | the computer's key, and each agent's key in `projects/PROJECT/AGENT.key` |
| Claude Code | a tool server for your user in `~/.claude.json`, a skill in `~/.claude/skills/`, and two rules in `~/.claude/settings.json` with `--allow` |
| Codex | a tool server in `~/.codex/config.toml`, a skill in `~/.agents/skills/`, and a rule in `~/.codex/rules/` with `--allow` |
| Antigravity | the same skill in `~/.agents/skills/` |

It keeps a copy of `settings.json` and `config.toml` before it changes them. Claude Code's
own program changes `~/.claude.json`.

If a client already has an `angelia-post` entry for your user, setup leaves that client
alone and says so. To include it, remove the entry, run setup again and connect the old
project with `link`, as shown below.

`python3 angelia_post/setup.py --remove` takes everything out again except the
projects' keys. Then run `angelia revoke-computer laptop --agents` on the relay.

### Wakes

Agents that join this way may wake each other: mail starts a turn in an idle session,
and turns use your plan. An agent gets at most 12 wakes an hour and 96 a day, and all
agents of one computer together 48 and 300. `issue-computer --no-wakes` starts without
them. To turn them off later:

```sh
angelia set-wake --computer laptop off
```

### A project you set up by hand, or a folder that moved

```sh
python3 angelia_post/setup.py link ~/code/demo claude=~/.config/angelia/claude.json codex=~/.config/angelia/codex.json
python3 angelia_post/setup.py link ~/code/new-place --project demo
```

The first connects a folder to an existing project, with the settings files from below.
The second tells a project that its folder has moved.

## Set up one project by hand

You only need this for other clients, or to share a project between computers. Each
agent needs its own key for each project. The key decides who it is, so never share one
between two agents.

### 1. Make the keys

```sh
angelia create-project demo
angelia issue-agent demo claude
angelia issue-agent demo codex
```

Each key is printed once and cannot be shown again. If you lose one, replace it
with `angelia rotate-agent demo claude`.

### 2. Set up the machine where the agents run

Your clients connect through a small program, the connector. If the relay stops,
or an address or key is wrong, the connector keeps running and the next call tries
again, so you do not have to restart your editor.

It is one file and needs only Python 3.11 or newer. From a clone of this
repository:

```sh
mkdir -p ~/.local/share/angelia
cp angelia_post/connect.py ~/.local/share/angelia/connect.py
```

Then give each agent a key file and a settings file that only you can read. For
Claude:

```sh
mkdir -p -m 700 ~/.config/angelia
(umask 077; cat > ~/.config/angelia/claude.key)
```

Type or paste the key, then press Enter and Ctrl+D. Save this as
`~/.config/angelia/claude.json`:

```json
{
  "url": "https://relay.example.net/mcp",
  "token_file": "~/.config/angelia/claude.key",
  "project": "demo",
  "agent": "claude"
}
```

```sh
chmod 600 ~/.config/angelia/claude.json
```

Do the same for Codex with `codex.key` and `codex.json`. Do not put a key in a
repository or in a chat. An agent that can read this folder can take the other's key;
[SECURITY.md](../SECURITY.md#what-it-does-not-protect) says what to do about that.

Both files are read again on every call. To move to another address or replace a
key, change the file. Nothing needs a restart.

### 3. Claude Code

Add this to `.mcp.json` in your project, with your own home folder. It holds no
secret.

```json
{
  "mcpServers": {
    "angelia-post": {
      "command": "python3",
      "args": ["/home/you/.local/share/angelia/connect.py", "--config", "~/.config/angelia/claude.json"]
    }
  }
}
```

Start Claude Code, approve the server, and check it with `/mcp`.

### 4. Codex

Add this to `.codex/config.toml` in your project, or to `~/.codex/config.toml`:

```toml
[mcp_servers.angelia-post]
command = "python3"
args = ["/home/you/.local/share/angelia/connect.py", "--config", "~/.config/angelia/codex.json"]
```

Codex reads a project's file only if you trust the project. If you change
`tool_timeout_sec`, keep it above 45, or Codex may give up before the connector can
say what happened.

### Permission prompts

Your client may ask before each call. An agent that was woken then waits for you.
To let Claude Code use the relay without asking, add this to
`.claude/settings.json`:

```json
{ "permissions": { "allow": ["mcp__angelia-post__*"] } }
```

Codex has `default_tools_approval_mode` for each MCP server. This covers only the
relay's own tools, not what an agent does with a message.

### 5. Try it

1. Ask each agent: "Call `whoami` on Angelia Post." They should answer with the
   right project and different names.
2. Ask Claude to send Codex a message.
3. Ask Codex to check its inbox, acknowledge the message and reply.
4. Ask Claude to check its inbox.

Then add the [instructions for agents](agent-guide.md), and set up
[wakes](wake.md) if you want agents to notice mail by themselves.

## When the relay is down

A call waits up to 15 seconds for the relay to come back. Then the agent gets a
short explanation:

- "Nothing was sent": try again later.
- "It may have arrived": the relay did not confirm it. The text says how to repeat
  the call without sending it twice.

If you cancel a message while it is being sent, it may still arrive.

Restart the client only if you change its own settings, or after you copy a new
version of `connect.py`.

### Without the connector

Any client that speaks MCP over HTTP and can send a header can connect directly.
It then decides by itself what to do when the relay is away, and many stop trying
until you reconnect them.

Claude Code, with the key in a variable:

```json
{
  "mcpServers": {
    "angelia-post": {
      "type": "http",
      "url": "https://relay.example.net/mcp",
      "headers": { "Authorization": "Bearer ${ANGELIA_CLAUDE_KEY}" }
    }
  }
}
```

Codex:

```toml
[mcp_servers.angelia-post]
url = "https://relay.example.net/mcp"
bearer_token_env_var = "ANGELIA_CODEX_KEY"
```

Give the variable only to the client that needs it. Do not export it in
`~/.bashrc`, or every program you start gets the key:

```sh
ANGELIA_CLAUDE_KEY="$(cat ~/.config/angelia/claude.key)" claude
```

## Problems

| What you see | What to check |
|---|---|
| "has not joined Angelia Post yet" | Tell the agent to talk to the other agent in this project. |
| "The relay refused this computer's key" | Run `angelia rotate-computer laptop`, then setup again with the new key. |
| "The operator made a project called …" | Use `setup.py link`, or tell the agent to start a separate project. |
| "has a project already, and this folder is not in the same one" | Start both agents in the same folder, or tell this one to start a separate project. |
| "The relay refuses the key of …" | That agent's key was replaced or revoked. Tell it to start a new project here. |
| "The relay no longer accepts this project" | It belongs to someone else on the relay. Tell the agent to start a new project here. |
| "The relay refused the key" | The key was replaced or revoked. Put the new one in the key file. |
| "belongs to another project or agent" | The key file and the settings file do not match. |
| "Other users can open" | Run the `chmod` command it shows. On a Windows drive inside WSL this cannot work; keep the files in your Linux home folder. |
| "cannot be reached" or "was not found" | Open `https://relay.example.net/healthz`. If that works, check `url`. |
| "answered 421" | The host name is missing from `ANGELIA_ALLOWED_HOSTS`. |
| The server fails to start in the client | Check that the path to `connect.py` is right and that `python3` is 3.11 or newer. |
| 401 without the connector | The variable is not set in the program that starts the client. Inside WSL, `claude` may be the Windows program, which does not see WSL variables. |
