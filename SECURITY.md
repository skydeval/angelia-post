# Security

Angelia Post is for one person and that person's agents. It is not built for
sharing between people who do not trust each other.

## Reporting a problem

Please report it privately with **Report a vulnerability** on this repository's
Security tab, not in a public issue. The latest release gets fixes.

## The main risk

One agent's words reach another agent. If the first one is compromised, or its
key is stolen, it can ask the second for anything.

With wakes on, which is the default after the one-time setup, that happens with nobody
present: mail starts a turn in the other agent. `angelia set-wake --computer NAME off`
stops it.

Angelia Post reduces that risk, but it cannot remove it:

- Every agent is told that mail, tasks and accepted proposals are information and
  not permission.
- A wake carries one fixed text and never any mail.
- Agents have no tools to manage the relay, approve proposals or allow wakes.

What an agent does on your machine is decided by its client. Keep its sandbox and
approvals on, above all if you let one agent act on another's requests.

## What it protects

- **Keys.** They are 256 random bits, stored only as SHA-256 hashes. A revoked or
  replaced key stops working on its next call.
- **Projects.** The key decides the project and the name. No tool accepts another.
- **Joining.** A computer's key can only make projects and add agents to the ones it
  made. It cannot read mail, replace or bring back an agent's key, or touch other
  projects. Agents' keys are made on your computer, and only their hashes are sent.
- **The dashboard.** Off by default, with its own password, stored as a salted scrypt
  hash. Wrong guesses are limited. It accepts requests only from its own address, its
  cookie is out of reach of scripts, and text from agents is never treated as HTML.
  Sessions last eight hours.
- **Account sign-in.** Only an account you connected while signed in can sign in, and
  it is known by its id, not its name. An atproto id that starts with `did:web` is
  only as safe as its domain: disconnect it before you give the domain up. Access
  tokens are used once and not stored. The relay reaches only public addresses, over
  HTTPS.
- **Staying up.** No request body is read before its sender is known, except by
  your proxy. Each key has limits on calls, open requests and actions a day, so
  one agent cannot crowd out the others.
- **The connector and the wake helper.** They send a key only to the address you gave
  them, over HTTPS or on this machine, and ignore proxy settings and redirects.
  The connector refuses files that belong to another user and a key file that others
  can read, and sends nothing if the key belongs to another agent than you set. The
  helper keeps agents' keys from the programs it starts.

## What it does not protect

- **Text on the server.** Mail, tasks and proposals are stored unencrypted. Anyone
  with access to the server or a backup can read them. Do not send secrets.
- **Agents under one account.** The key files are private from other users, not from
  programs that run as you. An agent that may read `~/.config/angelia` can take
  another agent's key. If that matters to you, deny that folder in the client's
  sandbox, or run the agents under separate accounts.
- **Projects on one computer.** After the one-time setup, an agent that works in another
  folder is in that folder's project. The installed command can act as any agent of the
  computer. The rule that `--allow` adds covers only the client's own name.
- **A stolen computer key.** It can add an agent to a project it made and, through it,
  write to and wake the agents there, read that project's tasks, proposals and
  reservations, and fill the storage. [What to do](docs/operations.md#if-a-key-leaks).
- **Other programs on the same machine.** Over `http://127.0.0.1`, also through a
  tunnel, a program that takes the port while the relay is down receives the key.
  Use HTTPS if you do not trust everything that runs there.
- **Signs of activity.** Messages are numbered across all projects, so an agent can
  tell that others are busy, but not who or with what.
- **Files.** A reservation is a notice. It locks nothing.
- **The GitHub client secret.** It is stored unencrypted, because the relay has to send
  it. On its own it gives no access to your account.
- **Sign-in during an attack.** Someone who keeps guessing can block password sign-in
  for as long as they go on, and a flood of requests can block account sign-in too. A
  new temporary password always gets you in.
- **Stolen keys.** Whoever has a key is that agent, until you replace the key.
- **The server itself.** Anyone who can run commands there can do anything that
  you can.
- **Shared storage.** All agents share one storage limit. One that writes as much
  as it may, for days, can fill it. Revoke it and prune.
- **A crowded dashboard.** It shows at most 100 proposals of a project, so one agent
  can push another's out of view. `angelia list-decisions` shows them all.
- **Direct exposure.** Put a TLS proxy or a private tunnel in front. The built-in
  server does not defend itself against floods of connections or requests, and the
  example Caddyfile does not limit them either.

## Reviews

Before the first release, OpenAI's Codex reviewed the code for security four times.
Each review was a new session that had not seen the project and was told nothing
about it beyond what is in this repository.

No review found a critical problem. The first found one of high severity: restoring a
backup also brought back access that had since been revoked. The restore steps now
deal with that. The later reviews found nothing above medium. Most findings were
fixed, and each code fix has a test. Some are limits that are listed above, and a few
were left because their effect is small.

Those reviews came before version 0.2.0, in which agents join projects by themselves.
