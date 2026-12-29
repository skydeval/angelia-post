"""The operator's web page. Off unless its exact address is configured."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import admin, oauth, signin, wake_rules
from .signin import Bucket, Denied
from .store import Busy, DomainError, Store, token_hash

log = logging.getLogger("angelia.dashboard")

WEB = Path(__file__).with_name("web")
FILES = {
    "/dashboard": ("index.html", "text/html"),
    "/dashboard/": ("index.html", "text/html"),
    "/dashboard/app.js": ("app.js", "text/javascript"),
    "/dashboard/style.css": ("style.css", "text/css"),
}
COOKIE = "angelia_operator"
ATTEMPT = "angelia_attempt"
ATTEMPT_SECONDS = 600
PROVIDERS = ("github", "atproto")
CHANGES = tuple("/dashboard/api/" + name for name in ("decision", "wake", "password", "disconnect"))
MAX_BODY = 16384
BODY_SECONDS = 5
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


def reply(data, status=200, **headers) -> JSONResponse:
    return JSONResponse(data, status_code=status,
                        headers={**HEADERS, **{k.replace("_", "-"): v for k, v in headers.items()}})


async def read_json(request: Request) -> dict:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY:
            raise ValueError("too large")
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


class SignIn:
    """Signing in with, and connecting, a GitHub or atproto account.

    An attempt lives in an encrypted cookie, so strangers cannot fill a list here.
    """

    def __init__(self, store: Store, origin: str, passwords: signin.Passwords, fetch):
        self.store, self.origin, self.passwords, self.fetch = store, origin, passwords, fetch
        self.base = origin + "/dashboard/oauth/"
        self.client_id = self.base + "client-metadata.json"
        address = urlsplit(origin)
        self.atproto_possible = address.scheme == "https" and address.port is None
        self.secure = address.scheme == "https"
        self.box = Fernet(Fernet.generate_key())
        self.used: dict[str, float] = {}
        # Connects have their own allowance, so strangers cannot get in the operator's way.
        self.limits = {"signin": (Bucket(60, 1), threading.Semaphore(3)),
                       "connect": (Bucket(20, 10), threading.Semaphore(1))}

    def redirect(self, provider: str) -> str:
        return self.base + "callback/" + provider

    def settings(self) -> dict:
        found = signin.accounts(self.store)
        return {"accounts": {name: {"name": row["name"], "client_id": row["client_id"], "connected": row["connected"]}
                             for name, row in found.items()},
                "github_callback": self.redirect("github"), "atproto_possible": self.atproto_possible}

    async def outside(self, purpose: str, work, *args, attempt: dict | None = None):
        """Run provider requests in a thread. Refuses instead of queueing. Uses up the attempt."""
        bucket, gate = self.limits[purpose]
        if not gate.acquire(blocking=False):
            raise oauth.Failure("busy")
        if not bucket.take():
            gate.release()
            raise oauth.Failure("busy")

        if attempt:  # noted only now, so that the bucket limits how many are kept
            now = time.time()
            self.used = {state: end for state, end in self.used.items() if end > now}
            self.used[attempt["state"]] = attempt["expires"]

        def run():
            try:
                return work(self.fetch, *args)
            finally:
                gate.release()

        job = asyncio.get_running_loop().run_in_executor(None, run)
        job.add_done_callback(lambda done: done.exception())  # seen, even if nobody waits any more
        try:
            return await asyncio.wait_for(asyncio.shield(job), oauth.WHOLE + 5)
        except asyncio.TimeoutError:
            raise oauth.Failure("unreachable") from None

    async def start(self, provider: str, session: str | None, data: dict) -> Response:
        """session is set for a connect and None for a sign-in."""
        purpose = "connect" if session else "signin"
        attempt = {"provider": provider, "purpose": purpose, "state": secrets.token_urlsafe(32),
                   "verifier": secrets.token_urlsafe(48), "expires": time.time() + ATTEMPT_SECONDS}
        saved = signin.accounts(self.store).get(provider)
        if session:
            await self.passwords.confirm(data.get("password"))
            attempt["session"] = token_hash(session)
        elif provider not in signin.offered(self.store):
            raise Denied(400, "That account is not connected.")
        if provider == "github":
            if session:
                attempt["client_id"] = self.text(data, "client_id", "Client ID")
                attempt["secret"] = self.text(data, "secret", "Client secret")
            client_id = attempt.get("client_id") or saved["client_id"]
            url = oauth.github_url(client_id, self.redirect(provider), attempt["state"], attempt["verifier"], bool(session))
        else:
            if not self.atproto_possible:
                raise Denied(400, "atproto needs a dashboard address with https and no port.")
            account = saved["subject"] if not session else str(data.get("handle", "")).strip().lstrip("@").lower()
            if not (oauth.HANDLE.fullmatch(account) or oauth.DID.fullmatch(account)):
                raise DomainError("Write your full handle, such as name.example.com.")
            attempt["key"] = oauth.new_key()
            url, found = await self.outside(purpose, oauth.atproto_start, account, self.client_id,
                                            self.redirect(provider), attempt["state"], attempt["verifier"],
                                            attempt["key"], bool(session))
            attempt.update(found)
        response = reply({"url": url})
        # Lax, because the provider sends the browser back from another site.
        response.set_cookie(ATTEMPT, self.box.encrypt(json.dumps(attempt).encode()).decode(), max_age=ATTEMPT_SECONDS,
                            path="/dashboard/oauth", secure=self.secure, httponly=True, samesite="lax")
        return response

    @staticmethod
    def text(data: dict, name: str, label: str) -> str:
        value = str(data.get(name, "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", value):
            raise DomainError(f"{label}: paste it exactly as GitHub shows it.")
        return value

    def open_attempt(self, request: Request, provider: str) -> dict:
        try:
            attempt = json.loads(self.box.decrypt(request.cookies.get(ATTEMPT, "").encode()))
        except (InvalidToken, ValueError):
            raise oauth.Failure("expired") from None
        state = request.query_params.get("state", "")
        if attempt["expires"] <= time.time() or attempt["state"] in self.used:
            raise oauth.Failure("expired")
        if attempt["provider"] != provider or not secrets.compare_digest(attempt["state"].encode(), state.encode()):
            raise oauth.Failure("refused")
        return attempt

    async def finish(self, request: Request, provider: str) -> tuple[str, str | None]:
        """Returns the word for the page and, after a sign-in, a session."""
        attempt, query = self.open_attempt(request, provider), request.query_params
        if query.get("error"):
            raise oauth.Failure("cancelled" if query["error"] == "access_denied" else "refused")
        code = query.get("code", "")
        if not 1 <= len(code) <= 2000:
            raise oauth.Failure("refused")
        purpose = attempt["purpose"]
        if provider == "github":
            saved = signin.accounts(self.store).get("github")
            keys = attempt if purpose == "connect" else saved
            if not keys:
                raise oauth.Failure("refused")
            subject, name = await self.outside(purpose, oauth.github_account, keys["client_id"], keys["secret"],
                                               self.redirect(provider), code, attempt["verifier"], attempt=attempt)
        else:
            subject, name = await self.outside(purpose, oauth.atproto_account, attempt, self.client_id,
                                               self.redirect(provider), code, query.get("iss"), attempt=attempt)
        if purpose == "connect":
            if not signin.connect_account(self.store, attempt["session"], provider, subject, name,
                                          attempt.get("client_id"), attempt.get("secret")):
                raise oauth.Failure("expired")
            return "connected", None
        session = signin.login_account(self.store, provider, subject)
        if not session:
            raise oauth.Failure("wrong-account")
        return "", session

    async def callback(self, request: Request, provider: str) -> tuple[Response, str | None]:
        session = None
        try:
            word, session = await self.finish(request, provider)
        except oauth.Failure as exc:
            word = exc.args[0]
        except Busy:
            word = "busy"
        except Exception as exc:  # never the text: it may come from the provider
            log.error("Unexpected error in a sign-in: %s", type(exc).__name__)
            word = "refused"
        response = Response(status_code=303, headers={**HEADERS, "Location": "/dashboard" + (f"#{word}" if word else "")})
        response.delete_cookie(ATTEMPT, path="/dashboard/oauth", secure=self.secure, httponly=True, samesite="lax")
        return response, session


def sent_password(request: Request) -> str | None:
    """From a header, so nobody without a session gets a body read. Base64 of UTF-8."""
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    try:
        return base64.b64decode(value, validate=True).decode() if scheme.lower() == "password" else None
    except ValueError:
        return None


FAILURES = {
    "busy": (429, "Too many sign-ins at once. Try again in a moment."),
    "no-such-handle": (400, "That handle could not be found."),
    "unreachable": (502, "The account's server cannot be reached."),
}


def create_dashboard(store: Store, origin: str, *, body_seconds: float = BODY_SECONDS, fetch=oauth.fetch):
    address = urlsplit(origin)
    if (address.scheme not in ("http", "https") or not address.hostname or address.path not in ("", "/")
            or address.username or address.password or address.query or address.fragment):
        raise ValueError("ANGELIA_DASHBOARD_ORIGIN must look like https://relay.example.net, with no path.")
    if address.scheme == "http" and address.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("ANGELIA_DASHBOARD_ORIGIN must use https, except on this machine.")
    origin = f"{address.scheme}://{address.netloc}".lower()
    cookie = {"path": "/dashboard", "secure": address.scheme == "https", "httponly": True, "samesite": "strict"}
    passwords = signin.Passwords(store)
    outside = SignIn(store, origin, passwords, fetch)
    failed = {"count": 0, "logged": float("-inf")}

    def note_failure():
        failed["count"] += 1
        if time.monotonic() - failed["logged"] >= 60:
            log.warning("Failed dashboard logins since the last report: %d", failed["count"])
            failed.update(count=0, logged=time.monotonic())

    def with_session(response: Response, session: str) -> Response:
        response.set_cookie(COOKIE, session, max_age=signin.SESSION_SECONDS, **cookie)
        return response

    async def answer(request: Request) -> Response:
        path, method = request.url.path, request.method
        if request.headers.get("host", "").lower() != address.netloc.lower():
            return reply({"error": "Host denied"}, 421)
        sent_origin = request.headers.get("origin")
        if (sent_origin or "").lower() != origin and (sent_origin is not None or method != "GET"):
            return reply({"error": "Origin denied"}, 403)
        if method == "GET" and path in FILES:
            name, kind = FILES[path]
            return Response((WEB / name).read_bytes(), media_type=kind, headers=HEADERS)
        if method not in ("GET", "POST"):
            return reply({"error": "Method not allowed"}, 405, Allow="GET, POST")

        if method == "GET" and path == "/dashboard/oauth/client-metadata.json" and outside.atproto_possible:
            return reply(oauth.client_metadata(origin, outside.client_id, outside.redirect("atproto")))
        if method == "GET" and path in [f"/dashboard/oauth/callback/{name}" for name in PROVIDERS]:
            response, session = await outside.callback(request, path.rpartition("/")[2])
            return with_session(response, session) if session else response
        if (method, path) == ("GET", "/dashboard/api/signin"):
            return reply({"accounts": signin.offered(store)})
        if (method, path) == ("POST", "/dashboard/api/login"):
            password = sent_password(request)
            try:
                if not password:
                    session = None
                elif password.startswith(signin.TEMPORARY):
                    session = signin.login_temporary(store, password)
                else:
                    session = await passwords.login(password)
            except Denied:
                note_failure()
                raise
            if not session:
                note_failure()
                return reply({"error": "Wrong password"}, 401)
            return with_session(reply({"ok": True}), session)
        provider, purpose = request.query_params.get("provider"), request.query_params.get("purpose")
        starting = (method, path) == ("POST", "/dashboard/api/oauth/start") and provider in PROVIDERS
        if starting and purpose == "signin":
            return await outside.start(provider, None, {})

        session = request.cookies.get(COOKIE, "")
        kind = signin.session_kind(store, session)
        if not kind:
            return reply({"error": "Sign in first"}, 401)
        if kind == "limited" and path not in ("/dashboard/api/password", "/dashboard/api/logout"):
            return reply({"error": "Choose your password first", "code": "password_required"}, 403)
        if (method, path) == ("GET", "/dashboard/api/settings"):
            return reply(outside.settings())
        if (method, path) == ("GET", "/dashboard/api/snapshot"):
            return reply(admin.snapshot(store, request.query_params.get("project")))
        if (method, path) == ("POST", "/dashboard/api/logout"):
            signin.logout(store, session)
            response = reply({"ok": True})
            response.delete_cookie(COOKIE, **cookie)
            return response
        if method != "POST" or not (starting and purpose == "connect" or path in CHANGES):
            return reply({"error": "Not found"}, 404)
        try:
            data = await asyncio.wait_for(read_json(request), body_seconds)
        except asyncio.TimeoutError:
            return reply({"error": "The request took too long"}, 408, Connection="close")
        if starting:
            return await outside.start(provider, session, data)
        if path.endswith("/password"):
            return with_session(reply({"ok": True}), await passwords.change(session, data.get("current"), data.get("new")))
        if path.endswith("/disconnect"):
            await passwords.disconnect(session, data.get("password"), data.get("provider"))
        elif path.endswith("/decision"):
            store.resolve(data.get("project"), data.get("id"), data.get("status"), data.get("note"),
                          signin.still_signed_in(store, session))
        else:
            wake_rules.set_wake(store, data.get("project"), data.get("agent"), data.get("enabled"),
                                signin.still_signed_in(store, session))
        return reply({"ok": True})

    async def dashboard(scope, receive, send):
        try:
            response = await answer(Request(scope, receive=receive))
        except DomainError as exc:
            response = reply({"error": str(exc)}, 400)
        except Denied as exc:
            response = reply({"error": str(exc)}, exc.status)
        except oauth.Failure as exc:
            status, text = FAILURES.get(exc.args[0], (502, "The account's server did not accept the request."))
            response = reply({"error": text}, status)
        except Busy:
            response = reply({"error": "The relay is busy. Try again in a moment."}, 503, Retry_After="1")
        except (ValueError, TypeError, RecursionError):
            response = reply({"error": "Invalid request"}, 400)
        except Exception as exc:
            log.error("Unexpected error", exc_info=exc)
            response = reply({"error": "Internal error"}, 500)
        await response(scope, receive, send)

    dashboard.sign_in = outside  # for the tests
    return dashboard
