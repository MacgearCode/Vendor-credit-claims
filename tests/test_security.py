"""Sign-in hardening (2026-12-05): failed-sign-in throttling, HTTPS-only cookies, browser security
headers, and a new password ending every other session."""
from app import main
from app.security import sign
from tests.test_audit import PW, add, client, events, login_as  # noqa: F401  (client is a fixture)

HTTPS = {"X-Forwarded-Proto": "https"}       # what Caddy adds in production


def _login(c, email, pw, **headers):
    return c.post("/login", data={"username": email, "password": pw}, headers=headers,
                  follow_redirects=False)


def test_repeated_failures_lock_the_email_for_a_while(client, monkeypatch):
    monkeypatch.setattr(main, "_login_fails", main.defaultdict(list))
    add("sam@example.com")
    add("kim@example.com")
    for _ in range(main.LOGIN_MAX_FAILS):
        assert _login(client, "sam@example.com", "wrong-guess").status_code == 401
    r = _login(client, "sam@example.com", PW)                  # right password, still refused
    assert r.status_code == 429 and "Too many sign-in attempts" in r.text
    assert events("sign_in_failed")[-1][2] == "too many attempts"
    assert _login(client, "kim@example.com", PW).status_code == 303   # other people unaffected
    # the window passes
    monkeypatch.setattr(main.time, "time", lambda: 10**12)
    assert _login(client, "sam@example.com", PW).status_code == 303


def test_one_address_trying_many_emails_is_slowed_too(client, monkeypatch):
    monkeypatch.setattr(main, "_login_fails", main.defaultdict(list))
    add("sam@example.com")
    for i in range(main.LOGIN_MAX_FAILS_IP):
        _login(client, f"nobody{i}@example.com", "x", **{"X-Forwarded-For": "198.51.100.7"})
    assert _login(client, "sam@example.com", PW, **{"X-Forwarded-For": "198.51.100.7"}).status_code == 429
    assert _login(client, "sam@example.com", PW, **{"X-Forwarded-For": "198.51.100.8"}).status_code == 303


def test_success_clears_the_count(client, monkeypatch):
    monkeypatch.setattr(main, "_login_fails", main.defaultdict(list))
    add("sam@example.com")
    for _ in range(main.LOGIN_MAX_FAILS - 1):
        _login(client, "sam@example.com", "wrong-guess")
    assert _login(client, "sam@example.com", PW).status_code == 303
    for _ in range(main.LOGIN_MAX_FAILS - 1):
        _login(client, "sam@example.com", "wrong-guess")
    assert _login(client, "sam@example.com", PW).status_code == 303


def test_session_cookie_is_https_only_behind_caddy(client, monkeypatch):
    monkeypatch.setattr(main, "_login_fails", main.defaultdict(list))
    add("sam@example.com")
    r = _login(client, "sam@example.com", PW, **HTTPS)
    cookie = r.headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=lax" in cookie
    r = _login(client, "sam@example.com", PW)                  # plain http (local dev)
    assert "secure" not in r.headers["set-cookie"].lower()


def test_security_headers_on_every_page(client):
    r = client.get("/login")
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "strict-transport-security" not in r.headers        # only over HTTPS
    assert "max-age" in client.get("/login", headers=HTTPS).headers["strict-transport-security"]


def test_new_password_ends_other_sessions_but_not_this_one(client):
    uid = add("sam@example.com")
    other = main.session_token(uid)                            # e.g. a laptop left signed in
    login_as(client, uid)
    r = client.post("/settings/password", data={"current": PW, "password": "a-new-long-password",
                                                "confirm": "a-new-long-password"}, follow_redirects=False)
    assert r.status_code == 303 and "ok=password" in r.headers["location"]
    assert client.get("/settings", follow_redirects=False).status_code == 200      # still signed in here
    client.cookies.clear()
    client.cookies.set(main.COOKIE_NAME, other)
    assert client.get("/settings", follow_redirects=False).headers["location"] == "/login"


def test_old_style_and_forged_cookies_are_refused(client):
    uid = add("sam@example.com")
    client.cookies.set(main.COOKIE_NAME, sign(str(uid), main.APP_SECRET))   # pre-2026-12-05 format
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    client.cookies.set(main.COOKIE_NAME, sign(f"{uid}.0000000000000000", main.APP_SECRET))
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
