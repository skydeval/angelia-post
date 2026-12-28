"""The operator's web page. Off unless its exact address is configured."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import admin, wake_rules
from .store import Busy, DomainError, Store

log = logging.getLogger("angelia.dashboard")

WEB = Path(__file__).with_name("web")
FILES = {
    "/dashboard": ("index.html", "text/html"),
    "/dashboard/": ("index.html", "text/html"),
    "/dashboard/app.js": ("app.js", "text/javascript"),
    "/dashboard/style.css": ("style.css", "text/css"),
}
COOKIE = "angelia_operator"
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


def create_dashboard(store: Store, origin: str, *, body_seconds: float = BODY_SECONDS):
    address = urlsplit(origin)
    if (address.scheme not in ("http", "https") or not address.hostname or address.path not in ("", "/")
            or address.username or address.password or address.query or address.fragment):
        raise ValueError("ANGELIA_DASHBOARD_ORIGIN must look like https://relay.example.net, with no path.")
    if address.scheme == "http" and address.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("ANGELIA_DASHBOARD_ORIGIN must use https, except on this machine.")
    origin = f"{address.scheme}://{address.netloc}".lower()
    cookie = {"path": "/dashboard", "secure": address.scheme == "https", "httponly": True, "samesite": "strict"}
    failed = {"count": 0, "logged": float("-inf")}

    def note_failure():
        failed["count"] += 1
        if time.monotonic() - failed["logged"] >= 60:
            log.warning("Failed dashboard logins since the last report: %d", failed["count"])
            failed.update(count=0, logged=time.monotonic())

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

        if (method, path) == ("POST", "/dashboard/api/login"):
            # The key is in a header, so nobody without a session gets a body read.
            scheme, _, key = request.headers.get("authorization", "").partition(" ")
            session = admin.login(store, key) if scheme.lower() == "bearer" else None
            if not session:
                note_failure()
                return reply({"error": "Invalid operator key"}, 401)
            response = reply({"ok": True})
            response.set_cookie(COOKIE, session, max_age=admin.SESSION_SECONDS, **cookie)
            return response

        session = request.cookies.get(COOKIE, "")
        if not admin.valid_session(store, session):
            return reply({"error": "Sign in first"}, 401)
        if (method, path) == ("GET", "/dashboard/api/snapshot"):
            return reply(admin.snapshot(store, request.query_params.get("project")))
        if (method, path) == ("POST", "/dashboard/api/logout"):
            admin.logout(store, session)
            response = reply({"ok": True})
            response.delete_cookie(COOKIE, **cookie)
            return response
        if method != "POST" or path not in ("/dashboard/api/decision", "/dashboard/api/wake"):
            return reply({"error": "Not found"}, 404)
        try:
            data = await asyncio.wait_for(read_json(request), body_seconds)
        except asyncio.TimeoutError:
            return reply({"error": "The request took too long"}, 408, Connection="close")
        if path.endswith("/decision"):
            store.resolve(data.get("project"), data.get("id"), data.get("status"), data.get("note"))
        else:
            wake_rules.set_wake(store, data.get("project"), data.get("agent"), data.get("enabled"))
        return reply({"ok": True})

    async def dashboard(scope, receive, send):
        try:
            response = await answer(Request(scope, receive=receive))
        except DomainError as exc:
            response = reply({"error": str(exc)}, 400)
        except Busy:
            response = reply({"error": "The relay is busy. Try again in a moment."}, 503, Retry_After="1")
        except (ValueError, TypeError, RecursionError):
            response = reply({"error": "Invalid request"}, 400)
        except Exception as exc:
            log.error("Unexpected error", exc_info=exc)
            response = reply({"error": "Internal error"}, 500)
        await response(scope, receive, send)

    return dashboard
