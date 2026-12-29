"""Proves which GitHub or atproto account someone holds. Keeps no tokens.

Every request goes through `fetch`, which reaches only public addresses over
HTTPS. Whatever a provider says is reduced to a Failure with a fixed word.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import ipaddress
import json
import re
import secrets
import socket
import ssl
import threading
import time
from urllib.parse import urlencode, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

EACH, WHOLE = 5, 20
MAX_ANSWER = 65536
NOT_PUBLIC = [ipaddress.ip_network(net) for net in ("2002::/16", "64:ff9b::/96", "64:ff9b:1::/48")]
HANDLE = re.compile(r"(?=.{3,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?")
DID = re.compile(r"did:plc:[a-z2-7]{24}|did:web:[a-z0-9.-]{3,253}")


class Failure(Exception):
    """args[0] is a word that the page knows."""


# --- outgoing requests ------------------------------------------------------

def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast and not any(ip in net for net in NOT_PUBLIC if net.version == ip.version)


def connect(host: str, end: float) -> ssl.SSLSocket:
    addresses = [found[4][0] for found in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    # The connection goes to the address that was checked, not to a second lookup.
    if not addresses or not all(map(is_public, addresses)):
        raise Failure("unreachable")
    error: Exception = OSError()
    for address in addresses:
        try:
            left = end - time.monotonic()
            if left <= 0:
                break
            plain = socket.create_connection((address, 443), timeout=min(EACH, left))
            try:
                return ssl.create_default_context().wrap_socket(plain, server_hostname=host)
            except BaseException:
                plain.close()
                raise
        except OSError as exc:
            error = exc
    raise error


def hang_up(sock: socket.socket) -> None:
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)  # below TLS, which another thread is using
    except OSError:
        pass


def fetch(url: str, end: float, *, form: dict | None = None, headers: dict | None = None) -> tuple[int, dict, bytes]:
    """GET, or POST a form. Follows no redirect and uses no proxy."""
    try:
        to = urlsplit(url)
        if to.scheme != "https" or not to.hostname or to.port not in (None, 443) or to.username or to.password:
            raise Failure("unreachable")
        link = http.client.HTTPSConnection(to.hostname)
        link.sock = connect(to.hostname, end)
        # Each read has its own limit; this one covers slow answers as a whole, headers included.
        cut = threading.Timer(max(0, end - time.monotonic()), hang_up, [link.sock])
        cut.daemon = True
        cut.start()
        try:
            body = None if form is None else urlencode(form)
            sent = {"User-Agent": "angelia-post", "Accept": "application/json", **(headers or {})}
            if form is not None:
                sent["Content-Type"] = "application/x-www-form-urlencoded"
            link.request("GET" if form is None else "POST", (to.path or "/") + ("?" + to.query if to.query else ""),
                         body, sent)
            response, data = link.getresponse(), b""
            while chunk := response.read1(8192):
                data += chunk
                if len(data) > MAX_ANSWER:
                    raise Failure("unreachable")
            if time.monotonic() > end:  # it may have been cut short
                raise Failure("unreachable")
            return response.status, {k.lower(): v for k, v in response.getheaders()}, data
        finally:
            cut.cancel()
            link.close()
    except (OSError, ValueError, http.client.HTTPException):
        raise Failure("unreachable") from None


def get_json(fetch, url: str, end: float, **options) -> dict:
    status, headers, data = fetch(url, end, **options)
    if status != 200 or "json" not in headers.get("content-type", ""):
        raise Failure("refused")
    return read_object(data)


def read_object(data: bytes) -> dict:
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        raise Failure("refused")
    return value


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def challenge(verifier: str) -> str:
    return b64(hashlib.sha256(verifier.encode()).digest())


# --- GitHub -----------------------------------------------------------------

def github_url(client_id: str, redirect: str, state: str, verifier: str, connecting: bool) -> str:
    query = {"client_id": client_id, "redirect_uri": redirect, "state": state, "allow_signup": "false",
             "code_challenge": challenge(verifier), "code_challenge_method": "S256"}
    if connecting:  # or a browser signed in to another GitHub account would connect that one silently
        query["prompt"] = "select_account"
    return "https://github.com/login/oauth/authorize?" + urlencode(query)


def github_account(fetch, client_id: str, secret: str, redirect: str, code: str, verifier: str) -> tuple[str, str]:
    end = time.monotonic() + WHOLE
    _, _, data = fetch("https://github.com/login/oauth/access_token", end, form={
        "client_id": client_id, "client_secret": secret, "code": code, "redirect_uri": redirect,
        "code_verifier": verifier})
    token = read_object(data).get("access_token")
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,1000}", token):
        raise Failure("refused")
    user = get_json(fetch, "https://api.github.com/user", end, headers={
        "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"})
    if type(user.get("id")) is not int or not isinstance(user.get("login"), str):
        raise Failure("refused")
    return str(user["id"]), user["login"][:100]


# --- atproto ----------------------------------------------------------------

def client_metadata(origin: str, client_id: str, redirect: str) -> dict:
    return {"client_id": client_id, "client_name": "Angelia Post", "client_uri": origin,
            "application_type": "web", "grant_types": ["authorization_code"], "response_types": ["code"],
            "redirect_uris": [redirect], "scope": "atproto", "token_endpoint_auth_method": "none",
            "dpop_bound_access_tokens": True}


def is_origin(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        to = urlsplit(value)
        return bool(to.scheme == "https" and to.hostname and not to.username and not to.password
                    and value.rstrip("/") == f"https://{to.netloc}")
    except ValueError:
        return False


def resolve_handle(fetch, handle: str, end: float) -> str:
    try:
        status, _, data = fetch(f"https://{handle}/.well-known/atproto-did", end)
        found = data.decode("ascii", "replace").strip()
        if status == 200 and DID.fullmatch(found):
            return found
    except Failure:
        pass
    answer = get_json(fetch, "https://cloudflare-dns.com/dns-query?" + urlencode({"name": "_atproto." + handle, "type": "TXT"}),
                      end, headers={"Accept": "application/dns-json"})
    records = answer.get("Answer")
    texts = [str(row.get("data")).strip('"') for row in records if isinstance(row, dict)] if isinstance(records, list) else []
    found = {text[4:] for text in texts if text.startswith("did=")}
    if len(found) != 1 or not DID.fullmatch(min(found)):
        raise Failure("no-such-handle")
    return found.pop()


def atproto_server(fetch, account: str, end: float) -> dict:
    """From a handle or DID to the server that can prove who holds it."""
    did = account if account.startswith("did:") else resolve_handle(fetch, account, end)
    if not DID.fullmatch(did):
        raise Failure("no-such-handle")
    where = f"https://plc.directory/{did}" if did.startswith("did:plc:") else f"https://{did[8:]}/.well-known/did.json"
    status, _, data = fetch(where, end)  # did:web hosts do not all send a JSON type
    document = read_object(data)
    if status != 200 or document.get("id") != did:
        raise Failure("no-such-handle")
    known = document.get("alsoKnownAs")
    names = [n[5:].lower() for n in known if isinstance(n, str) and n.startswith("at://")] if isinstance(known, list) else []
    if account != did and account not in names:
        raise Failure("no-such-handle")
    services = document.get("service")
    host = next((s.get("serviceEndpoint") for s in services if isinstance(s, dict)
                 and str(s.get("id")).endswith("#atproto_pds") and s.get("type") == "AtprotoPersonalDataServer"),
                None) if isinstance(services, list) else None
    if not is_origin(host):
        raise Failure("refused")
    issuers = get_json(fetch, host.rstrip("/") + "/.well-known/oauth-protected-resource", end).get("authorization_servers")
    issuer = issuers[0] if isinstance(issuers, list) and issuers else None
    if not is_origin(issuer):
        raise Failure("refused")
    server = get_json(fetch, issuer.rstrip("/") + "/.well-known/oauth-authorization-server", end)
    ends = {name: server.get(name) for name in ("authorization_endpoint", "token_endpoint",
                                                "pushed_authorization_request_endpoint")}
    if server.get("issuer") != issuer or not all(isinstance(u, str) and u.startswith("https://") for u in ends.values()):
        raise Failure("refused")
    name = account if account != did else names[0] if names else did
    return {"did": did, "name": name[:253], "issuer": issuer, **ends}


def new_key() -> str:
    return f"{ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value:x}"


def proof(key: str, url: str, nonce: str | None) -> str:
    private = ec.derive_private_key(int(key, 16), ec.SECP256R1())
    point = private.public_key().public_numbers()
    head = {"typ": "dpop+jwt", "alg": "ES256", "jwk": {"kty": "EC", "crv": "P-256", "x": b64(point.x.to_bytes(32, "big")),
                                                       "y": b64(point.y.to_bytes(32, "big"))}}
    claims = {"jti": secrets.token_urlsafe(16), "htm": "POST", "htu": url.partition("?")[0], "iat": int(time.time())}
    if nonce:
        claims["nonce"] = nonce
    text = ".".join(b64(json.dumps(part, separators=(",", ":")).encode()) for part in (head, claims))
    r, s = decode_dss_signature(private.sign(text.encode(), ec.ECDSA(hashes.SHA256())))
    return f"{text}.{b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def post_with_proof(fetch, url: str, form: dict, key: str, end: float) -> dict:
    nonce = None
    for _ in range(2):  # the first answer usually only asks for a nonce
        status, headers, data = fetch(url, end, form=form, headers={"DPoP": proof(key, url, nonce)})
        answer = read_object(data)
        if status in (200, 201):
            return answer
        if answer.get("error") != "use_dpop_nonce" or not re.fullmatch(r"[!-~]{1,500}", headers.get("dpop-nonce", "")):
            break
        nonce = headers["dpop-nonce"]
    raise Failure("refused")


def atproto_start(fetch, account: str, client_id: str, redirect: str, state: str, verifier: str,
                  key: str, connecting: bool) -> tuple[str, dict]:
    end = time.monotonic() + WHOLE
    server = atproto_server(fetch, account, end)
    form = {"client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": "atproto",
            "state": state, "code_challenge": challenge(verifier), "code_challenge_method": "S256"}
    if connecting:
        form["login_hint"] = account
    pushed = post_with_proof(fetch, server["pushed_authorization_request_endpoint"], form, key, end).get("request_uri")
    if not isinstance(pushed, str) or len(pushed) > 1000:
        raise Failure("refused")
    page = server["authorization_endpoint"]
    url = page + ("&" if "?" in page else "?") + urlencode({"client_id": client_id, "request_uri": pushed})
    return url, {name: server[name] for name in ("did", "name", "issuer", "token_endpoint")}


def atproto_account(fetch, attempt: dict, client_id: str, redirect: str, code: str, issuer) -> tuple[str, str]:
    if issuer != attempt["issuer"]:
        raise Failure("refused")
    answer = post_with_proof(fetch, attempt["token_endpoint"], {
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect, "client_id": client_id,
        "code_verifier": attempt["verifier"]}, attempt["key"], time.monotonic() + WHOLE)
    if answer.get("sub") != attempt["did"]:
        raise Failure("wrong-account")
    token = answer.get("access_token")
    if "error" in answer or not (isinstance(token, str) and token) or str(answer.get("token_type")).lower() != "dpop":
        raise Failure("refused")
    if "atproto" not in str(answer.get("scope")).split():
        raise Failure("refused")
    return attempt["did"], attempt["name"]
