"""Tests for OIDC login + scoped API tokens (foreman.auth and the dashboard wiring)."""

import base64
import hashlib
import http.client
import json
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from foreman import auth, dashboard
from foreman import policy as pol
from foreman.events import Tool
from foreman.mcp_server import Server, serve_http, tool_body
from foreman.runtime import Runtime
from foreman.store import Store

# 1024-bit RS256 test key (n, e, d). Test-only; generated for these fixtures.
N = int(
    "128373057021311945518298659104760604877964623906286089843104222243100470324208743701252505222458330602009488515329333754546088620563303717463607564667147150525647331592806081585034824412370733969976817770909489017220556184650758321315061193940384414986639558941283634053000131138663345678368925236228823972539"
)
E = 65537
D = int(
    "90648768372557093164103107344707741772471227934374592455546900178009423160409116087195987559469103309577721127186336077221781423965524351691118465563975079329135166384549600714246784695706831959898603414117868704725650211827464952447639372254035183381290658234807323966142710430178862473295742845401804099313"
)
KID = "test-key"


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwk_int(value: int) -> str:
    return _b64u(value.to_bytes((value.bit_length() + 7) // 8, "big"))


JWK = {"kty": "RSA", "kid": KID, "use": "sig", "alg": "RS256", "n": _jwk_int(N), "e": _jwk_int(E)}


def _rs256_sign(signing_input: bytes) -> bytes:
    """RSASSA-PKCS1-v1_5 + SHA-256 with the fixed key."""
    digest = auth._SHA256_DIGEST_INFO + hashlib.sha256(signing_input).digest()
    size = (N.bit_length() + 7) // 8
    block = b"\x00\x01" + b"\xff" * (size - len(digest) - 3) + b"\x00" + digest
    return pow(int.from_bytes(block, "big"), D, N).to_bytes(size, "big")


def make_id_token(claims: dict, header: dict | None = None, tamper: bool = False) -> str:
    head = _b64u(json.dumps(header or {"alg": "RS256", "typ": "JWT", "kid": KID}).encode())
    body = _b64u(json.dumps(claims).encode())
    sig = bytearray(_rs256_sign(f"{head}.{body}".encode()))
    if tamper:
        sig[0] ^= 0xFF
    return f"{head}.{body}.{_b64u(bytes(sig))}"


def claims(**over) -> dict:
    now = int(time.time())
    base = {
        "iss": "https://issuer.test",
        "aud": "foreman",
        "sub": "alice",
        "email": "alice@example.com",
        "name": "Alice",
        "iat": now,
        "exp": now + 300,
        "nonce": "n-1",
    }
    base.update(over)
    return base


def make_oidc() -> auth.OIDC:
    o = auth.OIDC("https://issuer.test", "foreman", redirect_uri="http://f.test/auth/callback")
    o._discovery = {
        "issuer": "https://issuer.test",
        "authorization_endpoint": "https://issuer.test/authorize",
        "token_endpoint": "https://issuer.test/token",
        "jwks_uri": "https://issuer.test/jwks",
    }
    o._discovery_at = time.time()
    o._jwks, o._jwks_at = {KID: dict(JWK)}, time.time()
    return o


def _schema(db) -> None:
    auth.AuthStore.ensure_schema(db)


# --- AuthStore: tokens -------------------------------------------------------------


def test_tokens_are_hashed_scoped_and_revocable():
    db = sqlite3.connect(":memory:")
    _schema(db)
    store = auth.AuthStore(db)
    store.upsert_user("alice", "alice@example.com", "Alice")
    token, rec = store.token_create("alice", "ci", {"read", "run"})

    assert token.startswith("fm_")
    raw = db.execute("SELECT hash FROM api_tokens").fetchone()[0]
    # M1: salted PBKDF2, not a plain SHA-256 (this assertion previously pinned the
    # old SHA-256 format; updated to the stronger storage format, coverage kept)
    assert raw.startswith("pbkdf2_sha256$210000$")
    assert raw != hashlib.sha256(token.encode()).hexdigest()
    assert raw != token  # the value itself is never stored

    found = store.token_lookup(token)
    assert found["sub"] == "alice" and found["scopes"] == {"read", "run"}
    assert found["email"] == "alice@example.com"
    assert store.token_lookup(token) is not None  # last_used was stamped
    assert store.token_lookup("fm_nope") is None
    assert store.token_list("alice")[0]["scopes"] == ["read", "run"]

    assert store.token_revoke(rec["id"]) is True
    assert store.token_lookup(token) is None
    assert store.token_revoke(rec["id"]) is False


def test_tokens_expire_and_reject_unknown_scopes():
    db = sqlite3.connect(":memory:")
    _schema(db)
    clock = [1_000_000.0]
    store = auth.AuthStore(db, clock=lambda: clock[0])
    token, _ = store.token_create("alice", "ci", {"read"}, ttl=60)
    assert store.token_lookup(token)["sub"] == "alice"
    clock[0] += 61
    assert store.token_lookup(token) is None
    with pytest.raises(ValueError):
        store.token_create("alice", "bad", {"read", "admin"})


def test_new_api_tokens_use_salted_pbkdf2():
    db = sqlite3.connect(":memory:")
    _schema(db)
    store = auth.AuthStore(db)
    store.upsert_user("alice", "alice@example.com", "Alice")
    token, rec = store.token_create("alice", "ci", {"read"})
    assert token.startswith(f"fm_{rec['id']}.")  # id embedded for salted lookup
    raw = db.execute("SELECT hash FROM api_tokens WHERE id=?", (rec["id"],)).fetchone()[0]
    assert raw.startswith("pbkdf2_sha256$210000$")
    found = store.token_lookup(token)
    assert found["sub"] == "alice" and found["scopes"] == {"read"}
    # tampered secret and tampered id both fail
    flipped = token[:-1] + ("A" if token[-1] != "A" else "B")
    assert store.token_lookup(flipped) is None
    assert store.token_lookup(f"fm_{rec['id']}.wrong-secret") is None
    assert store.token_lookup("fm_deadbeef00.wrong-secret") is None
    db.close()


def test_legacy_sha256_api_token_still_verifies():
    """Tokens minted before PBKDF2 (plain SHA-256 at rest) keep working until revoked."""
    db = sqlite3.connect(":memory:")
    _schema(db)
    store = auth.AuthStore(db)
    store.upsert_user("alice", "alice@example.com", "Alice")
    legacy = "fm_" + secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO api_tokens (id,sub,name,hash,scopes,created,last_used,expires) "
        "VALUES (?,?,?,?,?,?,NULL,NULL)",
        ("legacy1", "alice", "old", hashlib.sha256(legacy.encode()).hexdigest(), "read", 123.0),
    )
    db.commit()
    found = store.token_lookup(legacy)
    assert found is not None and found["sub"] == "alice" and found["scopes"] == {"read"}
    assert store.token_lookup(legacy + "x") is None
    db.close()


def test_session_get_is_side_effect_free_and_purge_is_explicit():
    """M3: an expired read returns None without deleting; purge is separate."""
    db = sqlite3.connect(":memory:")
    _schema(db)
    clock = [3_000_000.0]
    store = auth.AuthStore(db, clock=lambda: clock[0])
    store.upsert_user("alice", "a@example.com", "Alice")
    sid, _, _ = store.session_create("alice", ttl=60)
    clock[0] += 61
    assert store.session_get(sid) is None  # expired: invisible
    assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1  # but not deleted
    store.session_purge_expired()
    assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0  # explicit cleanup
    db.close()


# --- AuthStore: sessions -----------------------------------------------------------


def test_sessions_are_hashed_and_expire():
    db = sqlite3.connect(":memory:")
    _schema(db)
    clock = [2_000_000.0]
    store = auth.AuthStore(db, clock=lambda: clock[0])
    store.upsert_user("alice", "a@example.com", "Alice")

    sid, csrf, ttl = store.session_create("alice", ttl=120)
    stored = db.execute("SELECT id FROM sessions").fetchone()[0]
    assert stored == hashlib.sha256(sid.encode()).hexdigest() and stored != sid

    sess = store.session_get(sid)
    assert sess["user"] == {"sub": "alice", "email": "a@example.com", "name": "Alice"}
    assert sess["csrf"] == csrf and sess["expires"] == clock[0] + ttl

    clock[0] += 121
    assert store.session_get(sid) is None  # expired and pruned
    sid2, _, _ = store.session_create("alice")
    store.session_delete(sid2)
    assert store.session_get(sid2) is None
    assert store.session_get("") is None


# --- OIDC: RS256 verification ------------------------------------------------------


def test_valid_id_token_verifies():
    got = make_oidc().verify_id_token(make_id_token(claims()), nonce="n-1")
    assert got["sub"] == "alice" and got["email"] == "alice@example.com"


@pytest.mark.parametrize(
    "header, override, nonce, tamper",
    [
        ({"alg": "RS256", "kid": KID}, {}, "n-1", True),  # tampered signature
        ({"alg": "none"}, {}, "n-1", False),  # alg downgrade
        ({"alg": "RS256", "kid": KID}, {"aud": "someone-else"}, "n-1", False),
        ({"alg": "RS256", "kid": KID}, {"iss": "https://evil.test"}, "n-1", False),
        ({"alg": "RS256", "kid": KID}, {"exp": 1_000_000}, "n-1", False),
        ({"alg": "RS256", "kid": KID}, {}, "different-nonce", False),
    ],
)
def test_bad_id_tokens_are_rejected(header, override, nonce, tamper):
    token = make_id_token(claims(**override), header=header, tamper=tamper)
    with pytest.raises(auth.AuthError):
        make_oidc().verify_id_token(token, nonce=nonce)


def test_id_token_with_unknown_key_is_rejected(monkeypatch):
    o = make_oidc()
    monkeypatch.setattr(o, "_load_jwks", lambda: None)  # no network: pretend rotation found nothing
    token = make_id_token(claims(), header={"alg": "RS256", "kid": "rotated"})
    with pytest.raises(auth.AuthError):
        o.verify_id_token(token, nonce="n-1")


# --- OIDC: authorization-code flow against a local fake provider --------------------


def start_provider() -> tuple[ThreadingHTTPServer, dict]:
    """Minimal OpenID provider: discovery, JWKS, authorize, token (PKCE checked)."""
    state = {"issuer": "", "codes": {}, "seen": []}

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path == "/.well-known/openid-configuration":
                return self._json(
                    {
                        k: state["issuer"] + p
                        for k, p in [
                            ("issuer", ""),
                            ("authorization_endpoint", "/authorize"),
                            ("token_endpoint", "/token"),
                            ("jwks_uri", "/jwks"),
                        ]
                    }
                )
            if u.path == "/jwks":
                return self._json({"keys": [dict(JWK)]})
            if u.path == "/authorize":
                q = urllib.parse.parse_qs(u.query)
                state["seen"].append({k: v[0] for k, v in q.items()})
                code = "code-" + secrets.token_hex(4)
                state["codes"][code] = {
                    "nonce": q["nonce"][0],
                    "challenge": q["code_challenge"][0],
                    "redirect": q["redirect_uri"][0],
                }
                loc = (
                    q["redirect_uri"][0]
                    + "?"
                    + urllib.parse.urlencode({"code": code, "state": q["state"][0]})
                )
                self.send_response(302)
                self.send_header("Location", loc)
                self.send_header("Content-Length", "0")
                return self.end_headers()
            return self._json({"error": "not found"}, 404)

        def do_POST(self):
            if urllib.parse.urlparse(self.path).path != "/token":
                return self._json({"error": "not found"}, 404)
            length = int(self.headers.get("Content-Length") or 0)
            form = urllib.parse.parse_qs(self.rfile.read(length).decode())
            rec = state["codes"].pop(form.get("code", [""])[0], None)
            if not rec:
                return self._json({"error": "invalid_grant"}, 400)
            verifier = form.get("code_verifier", [""])[0]
            if _b64u(hashlib.sha256(verifier.encode()).digest()) != rec["challenge"]:
                return self._json({"error": "invalid_grant"}, 400)
            now = int(time.time())
            token = make_id_token(
                {
                    "iss": state["issuer"],
                    "aud": "foreman",
                    "sub": "alice",
                    "email": "alice@example.com",
                    "name": "Alice",
                    "iat": now,
                    "exp": now + 300,
                    "nonce": rec["nonce"],
                }
            )
            return self._json({"access_token": "at", "token_type": "Bearer", "id_token": token})

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    httpd.daemon_threads = True
    state["issuer"] = f"http://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, state


def http_req(port, method, path, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    data = r.read()
    hdrs = {k.lower(): v for k, v in r.getheaders()}
    c.close()
    return r.status, hdrs, data


def _cookie_from(headers: dict) -> str:
    raw = headers.get("set-cookie", "")
    return raw.split(";", 1)[0]


def test_dashboard_oidc_login_and_owner_scoping(tmp_path):
    db = tmp_path / "f.db"
    alice_run = bob_run = bob_aid = alice_aid = alice_pending = None
    tool = Tool("write_x", "", {"type": "object"}, lambda v: "wrote", writes=True)
    with Store(db) as s:
        rt = Runtime(s.db)
        alice_run = rt.create("ask", "alice's run", owner="alice")
        bob_run = rt.create("ask", "bob's run", owner="bob")
        for user in ("alice", "bob"):
            rid = rt.create("mcp_tool", json.dumps({"tool": "write_x", "args": {}}), owner=user)
            rt.execute(rid, tool_body(tool, {}, pol.Policy()))
            aid = s.db.execute("SELECT id FROM approvals WHERE run_id=?", (rid,)).fetchone()[0]
            if user == "alice":
                alice_aid, alice_pending = aid, rid
            else:
                bob_aid = aid

    provider, _state = start_provider()
    # no redirect_uri configured: the dashboard derives http://<Host>/auth/callback
    app = dashboard.App(db, tmp_path, oidc=auth.OIDC(_state["issuer"], "foreman"))
    httpd = dashboard.serve(app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    host = f"127.0.0.1:{port}"
    try:
        # 1. no session -> login; login redirects to the provider with PKCE
        status, hdrs, _ = http_req(port, "GET", "/", headers={"Host": host})
        assert status == 302 and hdrs["location"] == "/auth/login"
        status, hdrs, _ = http_req(port, "GET", "/auth/login", headers={"Host": host})
        assert status == 302
        authz = urllib.parse.urlparse(hdrs["location"])
        assert f"{authz.scheme}://{authz.netloc}" == _state["issuer"]
        q = urllib.parse.parse_qs(authz.query)
        assert q["code_challenge_method"] == ["S256"] and q["state"] and q["nonce"]
        login_cookie = _cookie_from(hdrs)  # a browser sends this back to the callback

        # 2. provider redirects back to the callback; we get a session cookie
        pport = provider.server_address[1]
        status, hdrs, _ = http_req(pport, "GET", authz.path + "?" + authz.query)
        assert status == 302
        cb = urllib.parse.urlparse(hdrs["location"])
        status, hdrs, _ = http_req(
            port,
            "GET",
            cb.path + "?" + cb.query,
            headers={"Host": host, "Cookie": login_cookie},
        )
        assert status == 302 and hdrs["location"] == "/"
        cookie = _cookie_from(hdrs)
        assert cookie.startswith("foreman_session=")
        assert (
            "httponly" in hdrs["set-cookie"].lower()
            and "samesite=lax" in hdrs["set-cookie"].lower()
        )

        # 3. the page now embeds the CSRF value instead of the launch token
        status, _, body = http_req(port, "GET", "/", headers={"Host": host, "Cookie": cookie})
        assert status == 200
        csrf = re.search(r'name="foreman-token" content="([^"]+)"', body.decode()).group(1)
        assert csrf != app.token

        def api(method, path, payload=None, csrf_token=True):
            h = {"Host": host, "Cookie": cookie}
            if csrf_token:
                h["X-Foreman-Token"] = csrf
            if payload is not None:
                h["Content-Type"] = "application/json"
            # the dashboard's Host guard uses the port too
            return http_req(
                port,
                method,
                path,
                headers=h,
                body=json.dumps(payload) if payload is not None else None,
            )

        # 4. /api/me says who we are; reads only see our own runs
        status, _, body = api("GET", "/api/me")
        me = json.loads(body)
        assert status == 200 and me["via"] == "session" and me["user"]["sub"] == "alice"
        assert set(me["scopes"]) == {"read", "run", "approve"}
        status, _, body = api("GET", "/api/runs")
        assert status == 200
        assert {r["id"] for r in json.loads(body)} == {alice_run, alice_pending}  # bob's is hidden
        assert json.loads(api("GET", f"/api/runs/{bob_run}")[2]) == {"error": "no such run"}

        # 5. only our own approval is visible; another user's cannot be decided
        assert [a["id"] for a in json.loads(api("GET", "/api/approvals")[2])] == [alice_aid]
        status, _, _ = api("POST", f"/api/approvals/{bob_aid}", {"approve": True})
        assert status == 403
        status, _, body = api("POST", f"/api/approvals/{alice_aid}", {"approve": True})
        assert status == 200 and json.loads(body)["resuming"] is True

        # 6. writes need the CSRF header even with a valid cookie
        status, _, _ = api("POST", f"/api/approvals/{bob_aid}", {"approve": True}, csrf_token=False)
        assert status == 403

        # 7. logout clears the session
        status, hdrs, _ = api("POST", "/auth/logout", {})
        assert status == 302 and "max-age=0" in hdrs["set-cookie"].lower()
        status, hdrs, _ = http_req(port, "GET", "/", headers={"Host": host, "Cookie": cookie})
        assert status == 302 and hdrs["location"] == "/auth/login"
    finally:
        httpd.shutdown()
        httpd.server_close()
        provider.shutdown()
        provider.server_close()


def test_dashboard_accepts_api_token_and_enforces_scopes(tmp_path):
    db = tmp_path / "f.db"
    with Store(db) as s:
        rt = Runtime(s.db)
        rid = rt.create("ask", "owned", owner="alice")
    with sqlite3.connect(db) as conn:
        _schema(conn)
        store = auth.AuthStore(conn)
        read_token, _ = store.token_create("alice", "reader", {"read"})
    app = dashboard.App(db, tmp_path)
    httpd = dashboard.serve(app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    host = f"127.0.0.1:{port}"
    try:
        status, _, body = http_req(
            port, "GET", "/api/runs", headers={"Host": host, "X-Foreman-Token": read_token}
        )
        assert status == 200 and [r["id"] for r in json.loads(body)] == [rid]
        me = json.loads(
            http_req(port, "GET", "/api/me", headers={"Host": host, "X-Foreman-Token": read_token})[
                2
            ]
        )
        assert me["via"] == "token" and me["scopes"] == ["read"]
        status, _, _ = http_req(
            port,
            "POST",
            "/api/approvals/1",
            headers={
                "Host": host,
                "X-Foreman-Token": read_token,
                "Content-Type": "application/json",
            },
            body=json.dumps({"approve": True}),
        )
        assert status == 403  # the token has no approve scope
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_token_revoke_can_be_scoped_to_owner():
    db = sqlite3.connect(":memory:")
    _schema(db)
    store = auth.AuthStore(db)
    store.upsert_user("alice", "a@example.com", "Alice")
    store.upsert_user("bob", "b@example.com", "Bob")
    token, rec = store.token_create("alice", "ci", {"read"})

    assert store.token_revoke(rec["id"], sub="bob") is False  # someone else's token
    assert store.token_lookup(token) is not None
    assert store.token_revoke(rec["id"], sub="alice") is True
    assert store.token_lookup(token) is None


def test_dashboard_token_management_is_session_scoped(tmp_path):
    db = tmp_path / "f.db"
    app = dashboard.App(db, tmp_path)
    with sqlite3.connect(db) as conn:
        store = auth.AuthStore(conn)
        for sub in ("alice", "bob"):
            store.upsert_user(sub, f"{sub}@example.com", sub.title())
        alice_sid, alice_csrf, _ = store.session_create("alice")
        bob_sid, bob_csrf, _ = store.session_create("bob")
        _bob_value, bob_rec = store.token_create("bob", "bob's token", {"read"})

    httpd = dashboard.serve(app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    host = f"127.0.0.1:{port}"

    def call(method, path, sid="", csrf="", payload=None, token=""):
        h = {"Host": host}
        if sid:
            h["Cookie"] = f"foreman_session={sid}"
        if csrf:
            h["X-Foreman-Token"] = csrf
        if token:
            h["X-Foreman-Token"] = token
        if payload is not None:
            h["Content-Type"] = "application/json"
        return http_req(
            port, method, path, headers=h, body=json.dumps(payload) if payload is not None else None
        )

    try:
        # no session: the launch token cannot manage tokens (there is no user to own them)
        assert call("GET", "/api/tokens")[0] == 403
        assert call("GET", "/api/tokens", token=app.token)[0] == 403
        assert call("POST", "/api/tokens", token=app.token, payload={"name": "x"})[0] == 403

        # the signed-in user starts empty; another user's tokens stay hidden
        status, _, body = call("GET", "/api/tokens", sid=alice_sid, csrf=alice_csrf)
        assert status == 200 and json.loads(body) == []

        # create defaults to read+run (approve is opt-in) and the value is shown once
        status, _, body = call(
            "POST", "/api/tokens", sid=alice_sid, csrf=alice_csrf, payload={"name": "ci"}
        )
        assert status == 200
        first = json.loads(body)
        assert first["token"].startswith("fm_")
        assert first["scopes"] == ["read", "run"] and first["expires"] is None

        status, _, body = call(
            "POST",
            "/api/tokens",
            sid=alice_sid,
            csrf=alice_csrf,
            payload={"name": "deploy", "scopes": ["read"], "expires_days": 7},
        )
        assert status == 200
        second = json.loads(body)
        assert second["scopes"] == ["read"]
        assert second["expires"] > time.time() + 6 * 86400

        # the list never contains the value, a hash, or bob's token
        status, _, body = call("GET", "/api/tokens", sid=alice_sid, csrf=alice_csrf)
        rows = json.loads(body)
        assert status == 200 and {r["id"] for r in rows} == {first["id"], second["id"]}
        assert all("hash" not in r and "token" not in r for r in rows)
        assert first["token"].encode() not in body and second["token"].encode() not in body
        assert bob_rec["id"] not in {r["id"] for r in rows}

        # the created token authenticates as alice and cannot mint or revoke more tokens
        status, _, body = http_req(
            port, "GET", "/api/me", headers={"Host": host, "X-Foreman-Token": first["token"]}
        )
        me = json.loads(body)
        assert status == 200 and me["via"] == "token"
        assert me["user"]["sub"] == "alice" and me["scopes"] == ["read", "run"]
        assert (
            http_req(
                port, "GET", "/api/runs", headers={"Host": host, "X-Foreman-Token": first["token"]}
            )[0]
            == 200
        )
        assert (
            call("POST", "/api/tokens", token=first["token"], payload={"name": "escalate"})[0]
            == 403
        )

        # revoking is owner-only and needs the CSRF header
        assert (
            call(
                "POST", f"/api/tokens/{first['id']}/revoke", sid=bob_sid, csrf=bob_csrf, payload={}
            )[0]
            == 404
        )
        assert (
            call("POST", f"/api/tokens/{first['id']}/revoke", sid=alice_sid, payload={})[0] == 403
        )
        assert (
            call(
                "POST",
                f"/api/tokens/{first['id']}/revoke",
                sid=alice_sid,
                csrf=alice_csrf,
                payload={},
            )[0]
            == 200
        )
        assert (
            http_req(
                port, "GET", "/api/me", headers={"Host": host, "X-Foreman-Token": first["token"]}
            )[0]
            == 403
        )
        remaining = json.loads(call("GET", "/api/tokens", sid=alice_sid, csrf=alice_csrf)[2])
        assert [r["id"] for r in remaining] == [second["id"]]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_dashboard_token_creation_validates_input(tmp_path):
    db = tmp_path / "f.db"
    app = dashboard.App(db, tmp_path)
    with sqlite3.connect(db) as conn:
        store = auth.AuthStore(conn)
        store.upsert_user("alice", "alice@example.com", "Alice")
        sid, csrf, _ = store.session_create("alice")
    httpd = dashboard.serve(app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    host = f"127.0.0.1:{port}"

    def create(payload):
        return http_req(
            port,
            "POST",
            "/api/tokens",
            headers={
                "Host": host,
                "Cookie": f"foreman_session={sid}",
                "X-Foreman-Token": csrf,
                "Content-Type": "application/json",
            },
            body=json.dumps(payload),
        )

    try:
        for payload in (
            {"name": ""},
            {"name": "x", "scopes": []},
            {"name": "x", "scopes": ["admin"]},
            {"name": "x" * 81},
            {"name": "x", "expires_days": 0},
            {"name": "x", "expires_days": -1},
            {"name": "x", "expires_days": 3651},
        ):
            assert create(payload)[0] == 400, payload
        assert create({"name": "ok", "scopes": ["read", "run"]})[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_signed_in_page_has_account_controls(tmp_path):
    db = tmp_path / "f.db"
    app = dashboard.App(db, tmp_path, oidc=auth.OIDC("https://issuer.test", "foreman"))
    with sqlite3.connect(db) as conn:
        store = auth.AuthStore(conn)
        store.upsert_user("alice", "alice@example.com", "Alice")
        sid, csrf, _ = store.session_create("alice")
    httpd = dashboard.serve(app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    host = f"127.0.0.1:{port}"
    try:
        status, _, body = http_req(
            port, "GET", "/", headers={"Host": host, "Cookie": f"foreman_session={sid}"}
        )
        html = body.decode()
        assert status == 200
        assert 'id="account"' in html and 'id="signout"' in html and 'id="tokenForm"' in html
        assert csrf in html and app.token not in html

        status, hdrs, _ = http_req(port, "GET", "/", headers={"Host": host})
        assert status == 302 and hdrs["location"] == "/auth/login"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_mcp_api_token_is_accepted_and_attributes_runs(tmp_path):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    _schema(conn)
    tokens = auth.AuthStore(conn)
    token, _ = tokens.token_create("alice", "agent", {"read", "run"})
    tools = [Tool("read_x", "Read X.", {"type": "object", "properties": {}}, lambda: "x-data")]
    srv = Server(tools, Runtime(conn), pol.Policy())
    httpd = serve_http(srv, "127.0.0.1", 0, "shared", tokens)
    port = httpd.server_address[1]
    accept = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    try:

        def rpc(method, params=None, headers=None, id=1):
            h = {**accept, "Authorization": "Bearer " + token, **(headers or {})}
            return http_req(
                port,
                "POST",
                "/mcp",
                headers=h,
                body=json.dumps(
                    {"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}
                ),
            )

        status, hdrs, body = rpc("initialize", {"protocolVersion": "2025-06-18"})
        assert status == 200 and hdrs.get("mcp-session-id")
        sid = hdrs["mcp-session-id"]
        status, _, body = rpc(
            "tools/call", {"name": "read_x", "arguments": {}}, headers={"Mcp-Session-Id": sid}
        )
        r = json.loads(body)
        assert status == 200 and r["result"]["content"][0]["text"] == "x-data"
        rid = conn.execute("SELECT id FROM runs2 WHERE agent='mcp_tool'").fetchone()[0]
        assert Runtime(conn).owner(rid) == "alice"

        # a bad token and a read-only token are both refused
        status, _, _ = rpc("ping", headers={"Authorization": "Bearer fm_wrong"})
        assert status == 403
        read_only, _ = tokens.token_create("bob", "reader", {"read"})
        status, _, _ = rpc("ping", headers={"Authorization": "Bearer " + read_only})
        assert status == 403
        # the shared bearer still works and stays unowned
        status, _, body = rpc(
            "tools/call",
            {"name": "read_x", "arguments": {}},
            headers={"Mcp-Session-Id": sid, "Authorization": "Bearer shared"},
        )
        assert status == 200
    finally:
        httpd.shutdown()
        httpd.server_close()
        conn.close()
