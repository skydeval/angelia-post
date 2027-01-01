# Installing

The relay is one process with one SQLite file. Run it on your own machine if all
your agents are there, or on a server if they are not.

It listens only on the machine it runs on. To reach it from elsewhere, use
HTTPS or a private tunnel. Never open its port to the internet.

## With Docker

You need Docker with Compose.

```sh
git clone https://github.com/skydeval/angelia-post
cd angelia-post
docker compose up -d --wait
curl http://127.0.0.1:8765/healthz
```

The last command should print `{"status":"ok"}`. The data is in a Docker volume,
so it survives restarts and rebuilds. `docker compose down --volumes` deletes it.

Commands for the relay run inside the container:

```sh
docker compose exec angelia angelia --help
```

## With Python

You need Python 3.11 or newer. Use a user account that does nothing else.

```sh
git clone https://github.com/skydeval/angelia-post
cd angelia-post
python3 -m venv .venv
.venv/bin/pip install .
export ANGELIA_DB="$HOME/angelia-data/angelia.sqlite3"
.venv/bin/angelia serve
```

The server creates the database when it first starts. Other commands need the
same `ANGELIA_DB`. If it is missing or wrong, they stop and say where they looked.

### As a service

To keep it running with systemd, install it in `/opt/angelia-post` as above, and
add a user for it:

```sh
sudo useradd --system --shell /usr/sbin/nologin angelia
```

Save this as `/etc/systemd/system/angelia-post.service`:

```ini
[Unit]
Description=Angelia Post
After=network.target

[Service]
User=angelia
Environment=ANGELIA_DB=/var/lib/angelia-post/angelia.sqlite3
Environment=ANGELIA_ALLOWED_HOSTS=relay.example.net
ExecStart=/opt/angelia-post/.venv/bin/angelia serve
StateDirectory=angelia-post
StateDirectoryMode=0700
Restart=on-failure
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Start it with `sudo systemctl enable --now angelia-post`.

The service has its own database, which only its user can read. Run commands like
this:

```sh
sudo -u angelia env ANGELIA_DB=/var/lib/angelia-post/angelia.sqlite3 \
  /opt/angelia-post/.venv/bin/angelia create-project demo
```

Run only one server process. Limits are counted in its memory.

## Changing settings

With Docker, copy `.env.example` to `.env`, edit it and run
`docker compose up -d --wait` again. With Python, nothing reads `.env`: set
environment variables, or `Environment=` lines in the service file, and restart.

## Reaching it from other machines

### HTTPS

You need a domain that points at the server, with ports 80 and 443 open.

1. Set `ANGELIA_ALLOWED_HOSTS` to the domain, without `https://`.
2. Put a proxy with a certificate in front. With [Caddy](https://caddyserver.com)
   installed on the server, copy [Caddyfile.example](../Caddyfile.example) to
   `/etc/caddy/Caddyfile`, change the domain in it and reload Caddy.
3. Check it: `curl https://relay.example.net/healthz`

With another proxy, allow bodies of 128 KB and responses that take 25 seconds,
keep the original `Host` header, pass on `/mcp` and `/join`, and do not log the `Authorization` header.

Your address is now `https://relay.example.net/mcp`.

### SSH tunnel

If you would rather not have a public address, run this on the machine with the
agents and leave it open:

```sh
ssh -N -L 127.0.0.1:8765:127.0.0.1:8765 you@your-server
```

Your address is then `http://127.0.0.1:8765/mcp`.

## The dashboard

It is off until you give it an exact address:

1. Set `ANGELIA_DASHBOARD_ORIGIN` to `https://relay.example.net`. On your own
   machine or through a tunnel, use `http://127.0.0.1:8765`.
2. Get a temporary password with `angelia issue-operator`. With Docker, that is
   `docker compose exec angelia angelia issue-operator`.
3. Open `/dashboard` at exactly that address and sign in. `localhost` does not
   work if you set `127.0.0.1`.

The temporary password works for an hour. The first time you sign in, you choose your
own password, and the temporary one stops working. The password opens every project, so
keep it away from your agents.

If you forget it, run `angelia issue-operator` again. That ends the old password and
every session.

Browsers share cookies between all ports of one host name. If you open the dashboard at
`http://127.0.0.1:8765`, do not use the same browser profile for local web apps you
do not trust.

### Signing in with GitHub or atproto

Open **Sign-in settings** in the dashboard. You can connect one account of each kind.
Only that account can sign in, and your password keeps working.

- **GitHub:** make an OAuth app on GitHub, under Settings, Developer settings, OAuth
  Apps. The homepage is your dashboard's address, and the redirect URI is the one the
  page shows. Leave wildcard matching and device flow off. Then make a client secret,
  and paste the client ID and the secret into the page.
- **atproto** (Bluesky and others): type your handle. This needs a dashboard address
  with `https` and no port that your account's server can reach from the internet.

The relay asks only who you are and keeps no access to your account. For these
sign-ins it makes outgoing HTTPS requests to GitHub, or to `plc.directory`, your
account's servers and, if your handle is set in DNS, `cloudflare-dns.com`.

If someone else may have got in, run `angelia issue-operator --disconnect`. It also
removes the connected accounts.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `ANGELIA_ALLOWED_HOSTS` | none | Host names clients may use, separated by commas. This machine is always allowed. |
| `ANGELIA_DASHBOARD_ORIGIN` | off | The dashboard's address, with no path. |
| `ANGELIA_MAX_DB_MB` | 512 | New content is refused above this size. |
| `ANGELIA_BIND_PORT` | 8765 | Docker only: the port on this machine. |
| `ANGELIA_DB` | `./data/angelia.sqlite3` | Python only: the database file. |
| `ANGELIA_HOST`, `ANGELIA_PORT` | `127.0.0.1`, 8765 | Python only: where the server listens. |

Next: [connect your agents](clients.md).
