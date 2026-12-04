"""My settings (user, 2026-12-04): a default country and home view saved on the account,
a password change that needs the current password, open to everyone signed in."""
from starlette.requests import Request

from app import main
from app.db import SessionLocal
from app.models import User
from app.security import hash_password, verify_password
from tests.test_sales_explorer import as_, client, mk  # noqa: F401  (client is a fixture)


def _req(uid):
    r = Request({"type": "http", "headers": [], "query_string": b"", "path": "/", "method": "GET"})
    db = SessionLocal(); r.state.user = db.get(User, uid); db.close()
    return r


def test_default_country_is_saved_and_used(client):
    mk("admin", [], "boss@example.com")
    u = mk("user", ["open_orders"], "nz@example.com")
    as_(client, u)
    assert main._region(_req(u), "")[0] == "AU"                       # site default
    assert client.post("/settings", data={"region": "NZ"}, follow_redirects=False).status_code == 303
    assert main._region(_req(u), "")[0] == "NZ"                       # their default now
    assert main._region(_req(u), "AU")[0] == "AU"                     # an explicit pick still wins
    assert 'value="NZ" checked' in client.get("/settings").text
    client.post("/settings", data={"region": "XX"})                   # not a country they have
    assert main._region(_req(u), "")[0] == "AU"


def test_vendors_can_open_their_settings(client):
    mk("admin", [], "boss@example.com")
    v = mk("vendor", ["sell_through"], "v@example.com")
    as_(client, v)
    page = client.get("/settings")
    assert page.status_code == 200 and "Your access" in page.text and "ANKER" in page.text
    assert client.get("/admin/users").status_code == 403


def test_password_change_needs_the_current_password(client):
    mk("admin", [], "boss@example.com")
    u = mk("user", [], "pw@example.com")
    db = SessionLocal(); db.get(User, u).password_hash = hash_password("old-password-1"); db.commit(); db.close()
    as_(client, u)
    r = client.post("/settings/password", data={"current": "wrong", "password": "new-password-22",
                                                "confirm": "new-password-22"}, follow_redirects=False)
    assert "err=current" in r.headers["location"]
    r = client.post("/settings/password", data={"current": "old-password-1", "password": "short",
                                                "confirm": "short"}, follow_redirects=False)
    assert "err=short" in r.headers["location"]
    r = client.post("/settings/password", data={"current": "old-password-1", "password": "new-password-22",
                                                "confirm": "new-password-22"}, follow_redirects=False)
    assert "ok=password" in r.headers["location"]
    db = SessionLocal(); assert verify_password("new-password-22", db.get(User, u).password_hash); db.close()


def test_profile_button_opens_settings(client):
    mk("admin", [], "boss@example.com")
    u = mk("user", ["open_orders"], "me@example.com")
    as_(client, u)
    page = client.get("/settings").text
    assert 'href="/settings" class="nr-item nr-me' in page
