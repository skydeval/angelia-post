"""Who may use the dashboard: the operator's password, connected accounts and sessions."""
from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
import unicodedata

from .store import OPERATOR, RELAY, DomainError, Store, token_hash

SESSION_SECONDS = 8 * 3600
TEMPORARY_SECONDS = 3600
SHORTEST, LONGEST = 15, 256
TEMPORARY = "rlo_"
SCRYPT = (2**15, 8, 3)  # about 32 MB


class Denied(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status = status


class Bucket:
    """Holds up to `size` tokens and gains one every `seconds`."""

    def __init__(self, size: int, seconds: float):
        self.size, self.seconds = size, seconds
        self.tokens, self.at = float(size), time.monotonic()

    def take(self) -> bool:
        now = time.monotonic()
        self.tokens, self.at = min(self.size, self.tokens + (now - self.at) / self.seconds), now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True

    def give_back(self) -> None:
        self.tokens = min(self.size, self.tokens + 1)


# --- stored state -----------------------------------------------------------

def issue_temporary(s: Store, disconnect: bool = False) -> tuple[str, list[dict]]:
    """A new temporary password. The old password and all sessions end. Returns the accounts that remain."""
    key = TEMPORARY + secrets.token_urlsafe(32)
    with s.connect(True) as c:
        c.execute("INSERT INTO operator VALUES(1,?,NULL,?) ON CONFLICT(singleton) DO UPDATE "
                  "SET temporary=excluded.temporary, password=NULL, temporary_until=excluded.temporary_until",
                  (token_hash(key), s.now() + TEMPORARY_SECONDS))
        c.execute("DELETE FROM operator_sessions")
        if disconnect:
            c.execute("DELETE FROM operator_accounts")
        s.audit(c, RELAY, OPERATOR, "password.temporary", "dashboard")
        return key, s.rows(c, "SELECT provider, name FROM operator_accounts ORDER BY provider")


def _operator(c):
    return c.execute("SELECT temporary, password, temporary_until FROM operator").fetchone() or {
        "temporary": None, "password": None, "temporary_until": None}


def _session(c, s: Store, digest: str) -> str | None:
    row = c.execute("SELECT limited FROM operator_sessions WHERE digest=? AND expires>?", (digest, s.now())).fetchone()
    return None if row is None else "limited" if row["limited"] else "full"


def session_kind(s: Store, session: str) -> str | None:
    """'full', 'limited' (may only set a password) or None."""
    if not session or len(session) > 128:
        return None
    with s.connect() as c:
        return _session(c, s, token_hash(session))


def still_signed_in(s: Store, session: str):
    """A check to run inside the write itself: the session may have ended while the request was read."""
    def check(c) -> None:
        if _session(c, s, token_hash(session)) != "full":
            raise Denied(401, "Sign in first")
    return check


def _open(c, s: Store, how: str, limited: bool = False) -> str:
    session = secrets.token_urlsafe(32)
    c.execute("DELETE FROM operator_sessions WHERE expires<=?", (s.now(),))
    c.execute("INSERT INTO operator_sessions VALUES(?,?,?)",
              (token_hash(session), s.now() + (TEMPORARY_SECONDS if limited else SESSION_SECONDS), int(limited)))
    s.audit(c, RELAY, OPERATOR, "dashboard.login", how)
    return session


def logout(s: Store, session: str) -> None:
    with s.connect(True) as c:
        c.execute("DELETE FROM operator_sessions WHERE digest=?", (token_hash(session),))
        s.audit(c, RELAY, OPERATOR, "dashboard.logout", "dashboard")


def login_temporary(s: Store, key: str) -> str | None:
    """A limited session. The key is random, so guessing needs no limit."""
    digest = token_hash(key)

    def good(c) -> bool:
        row = _operator(c)
        if not secrets.compare_digest(row["temporary"] or "", digest):
            return False
        if (row["temporary_until"] or 0) <= s.now():
            raise Denied(401, "This temporary password has expired. Run angelia issue-operator again.")
        return True

    # Read first: a wrong key must not take the write lock.
    with s.connect() as c:
        if not good(c):
            return None
    with s.connect(True) as c:
        return _open(c, s, "temporary password", limited=True) if good(c) else None


def accounts(s: Store) -> dict[str, dict]:
    with s.connect() as c:
        return {row["provider"]: row for row in s.rows(c, "SELECT * FROM operator_accounts")}


def offered(s: Store) -> list[str]:
    """Providers the sign-in page may show. None until a password is set."""
    with s.connect() as c:
        if not _operator(c)["password"]:
            return []
        return [row[0] for row in c.execute("SELECT provider FROM operator_accounts ORDER BY provider DESC")]


def login_account(s: Store, provider: str, subject: str) -> str | None:
    with s.connect(True) as c:
        row = c.execute("SELECT subject FROM operator_accounts WHERE provider=?", (provider,)).fetchone()
        if not row or row["subject"] != subject or not _operator(c)["password"]:
            return None
        return _open(c, s, provider)


def connect_account(s: Store, digest: str, provider: str, subject: str, name: str, client_id=None, secret=None) -> bool:
    with s.connect(True) as c:
        if _session(c, s, digest) != "full":
            return False
        c.execute("INSERT INTO operator_accounts VALUES(?,?,?,?,?,?) ON CONFLICT(provider) DO UPDATE SET "
                  "subject=excluded.subject, name=excluded.name, client_id=excluded.client_id, "
                  "secret=excluded.secret, connected=excluded.connected",
                  (provider, subject, name, client_id, secret, s.now()))
        c.execute("DELETE FROM operator_sessions WHERE digest!=?", (digest,))
        s.audit(c, RELAY, OPERATOR, "account.connect", provider)
        return True


# --- passwords --------------------------------------------------------------

def check_new(password) -> str:
    if not isinstance(password, str):
        raise DomainError("Send a password.")
    try:
        password.encode()
    except UnicodeEncodeError:
        raise DomainError("The password contains invalid Unicode.") from None
    password = unicodedata.normalize("NFC", password)
    if not SHORTEST <= len(password) <= LONGEST:
        raise DomainError(f"Use {SHORTEST} to {LONGEST} characters. A few random words work well.")
    if password.startswith(TEMPORARY):
        raise DomainError("Choose your own password, not the temporary one.")
    return password


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=64 * 1024 * 1024, dklen=32)


def make_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    return "$".join(["scrypt", *map(str, SCRYPT), salt.hex(), _scrypt(password, salt, *SCRYPT).hex()])


def matches(password: str, stored: str) -> bool:
    _, n, r, p, salt, expected = stored.split("$")
    return secrets.compare_digest(_scrypt(password, bytes.fromhex(salt), int(n), int(r), int(p)),
                                  bytes.fromhex(expected))


class Passwords:
    """Checks and changes the password: one hash at a time, and only so many guesses."""

    def __init__(self, store: Store):
        self.store = store
        self.slot = asyncio.Semaphore(1)
        self.strangers = Bucket(10, 120)
        self.signed_in = Bucket(10, 120)  # apart, so that a stranger cannot get in the operator's way

    async def _hash(self, work, *args, bucket: Bucket | None = None):
        try:
            await asyncio.wait_for(self.slot.acquire(), 2)
        except asyncio.TimeoutError:
            raise Denied(429, "Too many attempts at once. Try again in a moment.") from None
        try:
            if bucket and not bucket.take():
                raise Denied(429, "Too many wrong passwords. Wait a few minutes, or use another way to sign in.")
            result = await asyncio.to_thread(work, *args)
            if bucket and result:
                bucket.give_back()
            return result
        finally:
            self.slot.release()

    async def verify(self, password, bucket: Bucket) -> str | None:
        """The stored hash if the password is right."""
        with self.store.connect() as c:
            stored = _operator(c)["password"]
        if not stored or not isinstance(password, str) or len(password) > 4 * LONGEST:
            return None
        try:
            password = unicodedata.normalize("NFC", password)
            password.encode()
        except UnicodeEncodeError:
            return None
        return stored if await self._hash(matches, password, stored, bucket=bucket) else None

    async def confirm(self, password) -> str:
        stored = await self.verify(password, self.signed_in)
        if not stored:
            raise DomainError("That is not your current password.")
        return stored

    async def login(self, password: str) -> str | None:
        stored = await self.verify(password, self.strangers)
        if not stored:
            return None
        with self.store.connect(True) as c:
            return _open(c, self.store, "password") if _operator(c)["password"] == stored else None

    async def change(self, session: str, current, new) -> str:
        """Set the password, end every session and return a new one."""
        s, digest = self.store, token_hash(session)
        new = check_new(new)
        kind = session_kind(s, session)
        old = await self.confirm(current) if kind == "full" else None
        hashed = await self._hash(make_hash, new)
        with s.connect(True) as c:
            if kind is None or _session(c, s, digest) != kind or _operator(c)["password"] != old:
                raise Denied(401, "Sign in first")
            c.execute("UPDATE operator SET temporary=NULL, temporary_until=NULL, password=?", (hashed,))
            c.execute("DELETE FROM operator_sessions")
            s.audit(c, RELAY, OPERATOR, "password.change" if old else "password.set", "dashboard")
            return _open(c, s, "new password")

    async def disconnect(self, session: str, password, provider) -> None:
        await self.confirm(password)
        s, digest = self.store, token_hash(session)
        with s.connect(True) as c:
            if _session(c, s, digest) != "full":
                raise Denied(401, "Sign in first")
            if not c.execute("DELETE FROM operator_accounts WHERE provider=?", (provider,)).rowcount:
                raise DomainError("That account is not connected.")
            c.execute("DELETE FROM operator_sessions WHERE digest!=?", (digest,))
            s.audit(c, RELAY, OPERATOR, "account.disconnect", provider)
