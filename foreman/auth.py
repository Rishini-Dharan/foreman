"""Identity for shared deployments: OIDC login + hashed API tokens. Stdlib only.

Two independent pieces:

  OIDC       authorization-code login with PKCE against any OpenID provider.
             Discovery, code exchange and RS256 ID-token verification against the
             provider's JWKS — no third-party dependency and no session secrets
             stored in config.
  AuthStore  users, browser sessions and API tokens in the same DB as runs.
             API tokens are stored as salted PBKDF2-HMAC-SHA256 hashes (the value
             is shown once; pre-PBKDF2 SHA-256 tokens still verify),
             carry scopes (read / run / approve) and can expire.

Enable the browser login with an issuer + client id (env wins over config.toml):

    FOREMAN_OIDC_ISSUER=https://accounts.example.com
    FOREMAN_OIDC_CLIENT_ID=foreman
    FOREMAN_OIDC_CLIENT_SECRET=...          # only for confidential clients
    FOREMAN_OIDC_REDIRECT_URI=https://foreman.example.com/auth/callback

Foreman keeps working exactly as before when neither is set: the dashboard is
guarded by the per-launch token and runs have no owner.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
from collections.abc import Callable, Iterable
from contextlib import closing
from typing import Any, TypedDict

from .config import Config
from .db import add_column, connect_db
from .fetch import send
from .urls import assert_http_url

READ, RUN, APPROVE = "read", "run", "approve"
ALL_SCOPES = frozenset({READ, RUN, APPROVE})
SESSION_TTL = 12 * 3600
NOTE_USE_EVERY = 60.0  # seconds between two writes of a token's `last_used`
NOTE_USE_WAIT_MS = 250  # how long that write may wait for the database
SESSION_COOKIE = "foreman_session"
LOGIN_COOKIE = "foreman_login"  # ties a sign-in to the browser that started it
LOGIN_TTL = 300
CLOCK_SKEW = 60.0
PBKDF2_ITERATIONS = 210_000  # OWASP floor for PBKDF2-HMAC-SHA256 (M1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  sub TEXT PRIMARY KEY, email TEXT, name TEXT, created REAL, last_login REAL,
  email_verified INTEGER);
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY, sub TEXT, created REAL, expires REAL, csrf TEXT);
CREATE TABLE IF NOT EXISTS api_tokens (
  id TEXT PRIMARY KEY, sub TEXT, name TEXT, hash TEXT UNIQUE, scopes TEXT,
  created REAL, last_used REAL, expires REAL);
"""


class User(TypedDict):
    sub: str
    email: str | None
    name: str | None
    created: float
    last_login: float


class Session(TypedDict):
    user: dict[str, str | None]
    expires: float
    csrf: str


class TokenRecord(TypedDict):
    """A token without its secret."""

    id: str
    sub: str
    name: str
    scopes: frozenset[str]
    created: float
    expires: float | None


class TokenRow(TypedDict):
    """A token as `foreman token list` and the page show it."""

    id: str
    sub: str
    name: str
    scopes: list[str]
    created: float
    last_used: float | None
    expires: float | None


class TokenUser(TypedDict):
    """Whom a valid token acts for."""

    id: str
    sub: str
    scopes: frozenset[str]
    expires: float | None
    email: str | None
    name: str | None


# May this person (claims as in an ID token) still use Foreman?
MayUse = Callable[[dict], bool]


class AuthError(Exception):
    """Login or token problem worth showing to the caller (never a crash)."""


def _digest(value: str) -> str:
    # Session lookup hash only: sessions must be findable by cookie value, and
    # sid is 256-bit random with a 12h TTL. API tokens use salted PBKDF2 below.
    return hashlib.sha256(value.encode()).hexdigest()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(value: str) -> bytes:
    pad = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + pad)
    except (ValueError, TypeError) as e:
        raise AuthError("malformed base64url") from e


def _hash_token_secret(secret: str) -> str:
    """Salted PBKDF2-HMAC-SHA256 of an API token secret (M1)."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", secret.encode(), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${_b64e(salt)}${_b64e(dk)}"


# Tokens this process has verified. PBKDF2 takes about 0.2 s, and an agent sends its token
# with every request. Keyed by a MAC, so memory holds no token; the row is still read each
# time, so revoking and expiry work at once.
_VERIFIED: set[bytes] = set()
_VERIFIED_KEY = secrets.token_bytes(32)


def _verify_token_secret(secret: str, stored: str) -> bool:
    seen = hmac.digest(_VERIFIED_KEY, f"{stored}|{secret}".encode(), "sha256")
    if seen in _VERIFIED:
        return True
    if not _verify_pbkdf2(secret, stored):
        return False
    if len(_VERIFIED) >= 1024:
        _VERIFIED.clear()
    _VERIFIED.add(seen)
    return True


def _verify_pbkdf2(secret: str, stored: str) -> bool:
    try:
        kind, iters_s, salt_b64, dk_b64 = stored.split("$")
        iters = int(iters_s)
        if kind != "pbkdf2_sha256" or not (1_000 <= iters <= 2_000_000):
            return False
        dk = hashlib.pbkdf2_hmac("sha256", secret.encode(), _b64d(salt_b64), iters)
    except (ValueError, AuthError):
        return False
    return secrets.compare_digest(_b64e(dk), dk_b64)


# --- store ---------------------------------------------------------------------------


class AuthStore:
    """Users, sessions and API tokens over a sqlite3/Postgres connection.

    The dashboard opens one connection per request. The MCP server runs for weeks, and a
    connection it kept would be dead for good after a restart of the database, so it passes
    `target` instead of `db` and `token_lookup`, all it uses, connects each time.

    `may_use` is asked again on each use of a session or token, so taking someone off
    `oidc_allowed` ends their access and not only their next sign-in.
    """

    def __init__(
        self,
        db: Any = None,
        clock: Callable[[], float] = time.time,
        may_use: MayUse | None = None,
        target: str = "",
    ) -> None:
        self.db, self.now, self.may_use, self.target = db, clock, may_use, target
        self._lock = threading.Lock()

    @staticmethod
    def ensure_schema(db: Any) -> None:
        db.executescript(SCHEMA)
        add_column(db, "users", "email_verified", "INTEGER")
        db.commit()

    def _still_allowed(self, sub: str, email: str | None, verified: int | None) -> bool:
        if self.may_use is None:
            return True
        # NULL = signed in before this was stored; the sign-in itself did check it.
        return self.may_use({"sub": sub, "email": email, "email_verified": verified != 0})

    # --- users ----------------------------------------------------------------------
    def upsert_user(
        self, sub: str, email: str = "", name: str = "", email_verified: bool | None = None
    ) -> User:
        now = self.now()
        with self._lock:
            self.db.execute(
                "INSERT OR IGNORE INTO users (sub,email,name,created,last_login) "
                "VALUES (?,?,?,?,?)",
                (sub, email, name, now, now),
            )
            self.db.execute(
                "UPDATE users SET email=?, name=?, last_login=?, email_verified=? WHERE sub=?",
                (email, name, now, None if email_verified is None else int(email_verified), sub),
            )
            self.db.commit()
            user = self.get_user(sub)
            assert user is not None
            return user

    def get_user(self, sub: str) -> User | None:
        row = self.db.execute(
            "SELECT sub,email,name,created,last_login FROM users WHERE sub=?", (sub,)
        ).fetchone()
        return (
            {
                "sub": row[0],
                "email": row[1],
                "name": row[2],
                "created": row[3],
                "last_login": row[4],
            }
            if row
            else None
        )

    # --- browser sessions ------------------------------------------------------------
    def _purge_expired_locked(self) -> None:
        self.db.execute("DELETE FROM sessions WHERE expires < ?", (self.now(),))

    def session_purge_expired(self) -> None:
        """Maintenance: drop expired sessions. Reads never delete (M3)."""
        with self._lock:
            self._purge_expired_locked()
            self.db.commit()

    def session_create(self, sub: str, ttl: float = SESSION_TTL) -> tuple[str, str, float]:
        """Returns (session id, csrf token, ttl). The id is stored hashed."""
        sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        now, expires = self.now(), self.now() + ttl
        with self._lock:
            self._purge_expired_locked()
            self.db.execute(
                "INSERT INTO sessions (id,sub,created,expires,csrf) VALUES (?,?,?,?,?)",
                (_digest(sid), sub, now, expires, csrf),
            )
            self.db.commit()
        return sid, csrf, ttl

    def session_get(self, sid: str) -> Session | None:
        if not sid:
            return None
        row = self.db.execute(
            "SELECT u.sub,u.email,u.name,s.expires,s.csrf,u.email_verified FROM sessions s "
            "JOIN users u ON u.sub = s.sub WHERE s.id=?",
            (_digest(sid),),
        ).fetchone()
        if not row:
            return None
        if row[3] < self.now():
            return None  # expired row stays until session_purge_expired (M3)
        if not self._still_allowed(row[0], row[1], row[5]):
            return None
        return {
            "user": {"sub": row[0], "email": row[1], "name": row[2]},
            "expires": row[3],
            "csrf": row[4],
        }

    def session_delete(self, sid: str) -> None:
        with self._lock:
            self.db.execute("DELETE FROM sessions WHERE id=?", (_digest(sid),))
            self.db.commit()

    # --- API tokens ------------------------------------------------------------------
    def token_create(
        self, sub: str, name: str, scopes: Iterable[str] = ALL_SCOPES, ttl: float | None = None
    ) -> tuple[str, TokenRecord]:
        """Create a token and return it once (`fm_...`); only the hash is stored."""
        scopes = frozenset(scopes)
        bad = scopes - ALL_SCOPES
        if bad:
            raise ValueError(f"unknown scopes: {', '.join(sorted(bad))}")
        token_id = secrets.token_hex(6)
        secret = secrets.token_urlsafe(32)
        token = f"fm_{token_id}.{secret}"
        now = self.now()
        rec: TokenRecord = {
            "id": token_id,
            "sub": sub,
            "name": name,
            "scopes": scopes,
            "created": now,
            "expires": (now + ttl) if ttl else None,
        }
        with self._lock:
            self.db.execute(
                "INSERT INTO api_tokens (id,sub,name,hash,scopes,created,last_used,expires) "
                "VALUES (?,?,?,?,?,?,NULL,?)",
                (
                    rec["id"],
                    sub,
                    name,
                    _hash_token_secret(secret),
                    ",".join(sorted(scopes)),
                    now,
                    rec["expires"],
                ),
            )
            self.db.commit()
        return token, rec

    def token_lookup(self, token: str) -> TokenUser | None:
        if not token:
            return None
        if self.db is None:
            with closing(connect_db(self.target)) as db:
                return AuthStore(db, self.now, self.may_use).token_lookup(token)
        # New tokens embed their record id (fm_<id>.<secret>) so the salted
        # PBKDF2 hash can be fetched by id and verified (M1). Legacy tokens
        # (no dot) are found by their stored SHA-256 and still verify.
        # Verification runs outside the lock (it costs ~0.2s by design); the
        # _note_use re-checks that the row still exists (revoke race).
        if token.startswith("fm_") and "." in token[3:]:
            token_id, secret = token[3:].split(".", 1)
            with self._lock:
                row = self.db.execute(
                    "SELECT t.id,t.sub,t.scopes,t.expires,u.email,u.name,t.hash,"
                    "u.sub,u.email_verified "
                    "FROM api_tokens t LEFT JOIN users u ON u.sub = t.sub WHERE t.id=?",
                    (token_id,),
                ).fetchone()
            if not row or not _verify_token_secret(secret, row[6]):
                return None
        else:
            with self._lock:
                row = self.db.execute(
                    "SELECT t.id,t.sub,t.scopes,t.expires,u.email,u.name,t.hash,"
                    "u.sub,u.email_verified "
                    "FROM api_tokens t LEFT JOIN users u ON u.sub = t.sub WHERE t.hash=?",
                    (_digest(token),),
                ).fetchone()
            if not row:
                return None
        if row[3] is not None and row[3] < self.now():
            return None
        # No user row: the operator made this token for a name that never signed in.
        if row[7] is not None and not self._still_allowed(row[7], row[4], row[8]):
            return None
        if not self._note_use(row[0]):
            return None
        return {
            "id": row[0],
            "sub": row[1],
            "scopes": frozenset(s for s in (row[2] or "").split(",") if s),
            "expires": row[3],
            "email": row[4],
            "name": row[5],
        }

    def _note_use(self, token_id: str) -> bool:
        """Write `last_used`, once a minute at most. False: the token was revoked meanwhile.

        The time stamp is only for information, so a database that another process is writing
        to must not turn a valid token away, nor make it wait for the usual time."""
        with self._lock:
            row = self.db.execute(
                "SELECT last_used FROM api_tokens WHERE id=?", (token_id,)
            ).fetchone()
            self.db.commit()
            if row is None:
                return False
            if row[0] is not None and 0 <= self.now() - row[0] < NOTE_USE_EVERY:
                return True
            usual = self.db.execute("PRAGMA busy_timeout").fetchone()  # None on Postgres
            self.db.execute(f"PRAGMA busy_timeout={NOTE_USE_WAIT_MS}")
            try:
                cur = self.db.execute(
                    "UPDATE api_tokens SET last_used=? WHERE id=?", (self.now(), token_id)
                )
                self.db.commit()
                return bool(cur.rowcount == 1)
            except sqlite3.OperationalError:
                self.db.rollback()
                return True
            finally:
                if usual:
                    self.db.execute(f"PRAGMA busy_timeout={int(usual[0])}")

    def token_list(self, sub: str | None = None) -> list[TokenRow]:
        sql = (
            "SELECT id,sub,name,scopes,created,last_used,expires FROM api_tokens "
            + ("WHERE sub=? " if sub else "")
            + "ORDER BY created DESC"
        )
        rows = self.db.execute(sql, (sub,) if sub else ()).fetchall()
        return [
            {
                "id": r[0],
                "sub": r[1],
                "name": r[2],
                "scopes": [s for s in (r[3] or "").split(",") if s],
                "created": r[4],
                "last_used": r[5],
                "expires": r[6],
            }
            for r in rows
        ]

    def token_revoke(self, token_id: str, sub: str | None = None) -> bool:
        """Delete a token. With `sub`, only that owner's token is deleted (0 rows else)."""
        sql = "DELETE FROM api_tokens WHERE id=?" + (" AND sub=?" if sub else "")
        with self._lock:
            cur = self.db.execute(sql, (token_id, sub) if sub else (token_id,))
            self.db.commit()
            return cur.rowcount == 1


def token_store(cfg: Config) -> AuthStore:
    """The store for the MCP server, which accepts tokens but signs nobody in."""
    oidc = OIDC.from_env(cfg)
    return AuthStore(target=cfg.db_target, may_use=oidc.may_use if oidc else None)


# --- OIDC ----------------------------------------------------------------------------


class OIDC:
    """Authorization-code + PKCE client and RS256 ID-token verifier."""

    def __init__(
        self,
        issuer: str,
        client_id: str,
        client_secret: str = "",
        redirect_uri: str = "",
        scopes: str = "openid email profile",
        timeout: float = 10.0,
        clock: Callable[[], float] = time.time,
        allowed: list[str] | None = None,
    ) -> None:
        if not issuer or not client_id:
            raise ValueError("OIDC needs an issuer and a client id")
        self.issuer, self.client_id = issuer.rstrip("/"), client_id
        self.client_secret, self.redirect_uri = client_secret, redirect_uri
        self.scopes, self.timeout, self.now = scopes, timeout, clock
        self.allowed = allowed  # who may sign in; None = no list was given
        self._discovery: dict | None = None
        self._discovery_at = 0.0
        self._jwks: dict[str, dict] = {}
        self._jwks_at = 0.0
        self._lock = threading.RLock()  # _key -> _load_jwks -> discovery re-enters

    @classmethod
    def from_env(cls, cfg: Config | None = None) -> OIDC | None:
        """OIDC when an issuer + client id are configured; env wins over config."""
        getc = (lambda k: getattr(cfg, k, "") or "") if cfg is not None else (lambda k: "")
        issuer = os.environ.get("FOREMAN_OIDC_ISSUER") or getc("oidc_issuer")
        client_id = os.environ.get("FOREMAN_OIDC_CLIENT_ID") or getc("oidc_client_id")
        if not (issuer and client_id):
            return None
        env_allowed = os.environ.get("FOREMAN_OIDC_ALLOWED") or ""
        return cls(
            issuer,
            client_id,
            client_secret=os.environ.get("FOREMAN_OIDC_CLIENT_SECRET") or "",
            redirect_uri=os.environ.get("FOREMAN_OIDC_REDIRECT_URI") or getc("oidc_redirect_uri"),
            scopes=os.environ.get("FOREMAN_OIDC_SCOPES")
            or getc("oidc_scopes")
            or "openid email profile",
            allowed=[a.strip() for a in env_allowed.split(",") if a.strip()]
            or list(getattr(cfg, "oidc_allowed", None) or [])
            or None,
        )

    def check_allowed(self, claims: dict) -> None:
        """A provider vouches for who someone is, not that they may use this Foreman: a public
        one signs in anybody. Entries: an email, "@domain", "sub:<id>", or "*"."""
        if (
            self.allowed is None
            or "*" in self.allowed
            or f"sub:{claims.get('sub')}" in self.allowed
        ):
            return
        email = str(claims.get("email") or "").lower()
        if "@" in email and claims.get("email_verified") in (True, "true"):
            wanted = {a.lower() for a in self.allowed}
            if email in wanted or "@" + email.rpartition("@")[2] in wanted:
                return
        raise AuthError(
            f"this account may not use Foreman; the owner can add it to oidc_allowed "
            f"(sub:{claims.get('sub')})"
        )

    def may_use(self, claims: dict) -> bool:
        try:
            self.check_allowed(claims)
        except AuthError:
            return False
        return True

    def discovery(self) -> dict:
        with self._lock:
            if self._discovery and self.now() - self._discovery_at < 3600:
                return self._discovery
            doc = _get_json(self.issuer + "/.well-known/openid-configuration", self.timeout)
            for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not doc.get(key):
                    raise AuthError(f"provider discovery is missing {key}")
            self._discovery, self._discovery_at = doc, self.now()
            return doc

    def authorize_url(self, state: str, nonce: str, verifier: str, redirect_uri: str = "") -> str:
        doc = self.discovery()
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri or self.redirect_uri,
            "scope": self.scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": _b64e(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256",
        }
        sep = "&" if "?" in doc["authorization_endpoint"] else "?"
        return doc["authorization_endpoint"] + sep + urllib.parse.urlencode(params)

    def exchange(
        self, code: str, verifier: str, redirect_uri: str = "", nonce: str | None = None
    ) -> dict:
        """Swap an authorization code for a verified ID-token claim set."""
        doc = self.discovery()
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri or self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": verifier,
        }
        if self.client_secret:
            form["client_secret"] = self.client_secret
        payload = _post_json(doc["token_endpoint"], form, self.timeout)
        id_token = payload.get("id_token")
        if not id_token:
            raise AuthError("token endpoint returned no id_token")
        claims = self.verify_id_token(id_token, nonce=nonce)
        self.check_allowed(claims)
        return claims

    def verify_id_token(
        self, token: str, nonce: str | None = None, now: float | None = None
    ) -> dict:
        header, claims, signing_input, signature = self._parse_id_token(token)
        self._check_id_token_alg(header)
        key = self._key(header.get("kid"))
        self._check_id_token_signature(signing_input, signature, key)

        now = self.now() if now is None else now
        self._check_id_token_issuer(claims)
        self._check_id_token_audience(claims)
        self._check_id_token_expiry(claims, now)
        self._check_id_token_issued_at(claims, now)
        self._check_id_token_nonce(claims, nonce)
        return claims

    def _parse_id_token(self, token: str) -> tuple[dict, dict, bytes, bytes]:
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthError("malformed id_token")
        try:
            header = json.loads(_b64d(parts[0]))
            claims = json.loads(_b64d(parts[1]))
        except ValueError as e:
            raise AuthError("malformed id_token") from e
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise AuthError("malformed id_token")
        signing_input = f"{parts[0]}.{parts[1]}".encode()
        signature = _b64d(parts[2])
        return header, claims, signing_input, signature

    def _check_id_token_alg(self, header: dict) -> None:
        if header.get("alg") != "RS256":
            raise AuthError(f"unsupported id_token alg {header.get('alg')!r} (RS256 only)")

    def _check_id_token_signature(self, signing_input: bytes, signature: bytes, key: dict) -> None:
        if not _rs256_verify(signing_input, signature, key):
            raise AuthError("bad id_token signature")

    def _check_id_token_issuer(self, claims: dict) -> None:
        expected_iss = (self._discovery or {}).get("issuer") or self.issuer
        if claims.get("iss") != expected_iss:
            raise AuthError("wrong id_token issuer")

    def _check_id_token_audience(self, claims: dict) -> None:
        aud = claims.get("aud")
        audiences = [aud] if isinstance(aud, str) else list(aud or [])
        if self.client_id not in audiences:
            raise AuthError("wrong id_token audience")

    def _check_id_token_expiry(self, claims: dict, now: float) -> None:
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or exp + CLOCK_SKEW < now:
            raise AuthError("id_token expired")

    def _check_id_token_issued_at(self, claims: dict, now: float) -> None:
        iat = claims.get("iat")
        if isinstance(iat, (int, float)) and iat - CLOCK_SKEW > now:
            raise AuthError("id_token issued in the future")

    def _check_id_token_nonce(self, claims: dict, nonce: str | None) -> None:
        if nonce is not None and claims.get("nonce") != nonce:
            raise AuthError("id_token nonce mismatch")

    def _key(self, kid: str | None) -> dict:
        with self._lock:
            if not self._jwks or self.now() - self._jwks_at > 3600:
                self._load_jwks()
            if kid and kid not in self._jwks:  # provider rotated keys
                self._load_jwks()
            if kid:
                if kid not in self._jwks:
                    raise AuthError("id_token signed with an unknown key")
                return self._jwks[kid]
            if len(self._jwks) != 1:
                raise AuthError("id_token has no kid and the provider has several keys")
            return next(iter(self._jwks.values()))

    def _load_jwks(self) -> None:
        doc = _get_json(self.discovery()["jwks_uri"], self.timeout)
        keys = {}
        for jwk in doc.get("keys") or []:
            if jwk.get("kty") != "RSA" or "n" not in jwk or "e" not in jwk:
                continue
            if jwk.get("use") not in (None, "sig") or jwk.get("alg") not in (None, "RS256"):
                continue
            keys[jwk.get("kid") or ""] = jwk
        if not keys:
            raise AuthError("provider published no usable RS256 signing keys")
        self._jwks, self._jwks_at = keys, self.now()


def _get_json(url: str, timeout: float) -> dict:
    assert_http_url(url)
    headers = {"Accept": "application/json", "User-Agent": "foreman"}
    try:
        return json.loads(send(url, headers=headers, timeout=timeout))
    except (urllib.error.URLError, ValueError, OSError) as e:
        raise AuthError(f"cannot fetch {url}: {e}") from e


def _post_json(url: str, form: dict, timeout: float) -> dict:
    body = urllib.parse.urlencode(form).encode()
    assert_http_url(url)
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "foreman",
    }
    try:
        reply = send(url, method="POST", data=body, headers=headers, timeout=timeout)
        return json.loads(reply)
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode("utf-8", "replace")
        raise AuthError(f"token endpoint returned {e.code}: {detail}") from e
    except (urllib.error.URLError, ValueError, OSError) as e:
        raise AuthError(f"cannot reach token endpoint {url}: {e}") from e


# PKCS#1 v1.5 DigestInfo prefix for SHA-256 (RFC 8017).
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def _rs256_verify(signing_input: bytes, signature: bytes, jwk: dict) -> bool:
    """RSASSA-PKCS1-v1_5 + SHA-256 with a JWK public key (no crypto dependency)."""
    try:
        n = int.from_bytes(_b64d(jwk["n"]), "big")
        e = int.from_bytes(_b64d(jwk["e"]), "big")
    except (KeyError, AuthError):
        return False
    size = (n.bit_length() + 7) // 8
    if len(signature) != size:
        return False
    message = pow(int.from_bytes(signature, "big"), e, n).to_bytes(size, "big")
    digest = _SHA256_DIGEST_INFO + hashlib.sha256(signing_input).digest()
    padding = size - len(digest) - 3
    if padding < 8:
        return False
    expected = b"\x00\x01" + b"\xff" * padding + b"\x00" + digest
    return secrets.compare_digest(message, expected)
