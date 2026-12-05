"""View as a vendor (user, 2026-12-05): an admin browses the site as a vendor without a vendor
account. The middleware swaps in a VendorPreview, so the real vendor rules apply; read-only."""
import json
from datetime import date

from app import main, open_orders as oo
from app.db import SessionLocal
from app.models import AuthEvent, User, UserGroup
from tests.test_sales_explorer import as_, client, mk  # noqa: F401  (client is a fixture)


def _start(c, **data):
    return c.post("/admin/preview-vendor", data=data, follow_redirects=False)


def test_admin_previews_a_vendor_with_vendor_rules(client, monkeypatch):
    seen = []
    monkeypatch.setattr(main.open_orders, "for_user",
                        lambda b, r, money: seen.append((b, money)) or oo.shape([], date(2026, 12, 5), money))
    as_(client, mk("admin", [], "boss@example.com"))
    r = _start(client, label="Bonelk", brands=["BONELK"], tools=["open_orders", "items", "sell_in", "margin"],
               regions=["AU", "NZ"])
    assert r.status_code == 303 and main.PREVIEW_COOKIE in r.cookies
    page = client.get("/reports/open-orders")
    assert page.status_code == 200 and "Viewing the site as a vendor" in page.text and "Bonelk" in page.text
    assert seen[-1] == (["BONELK"], False)                          # vendor scope, never money
    assert client.get("/reports/sales").status_code == 403          # not a vendor report
    assert client.get("/reports/ageing").status_code == 403         # not ticked in the preview
    assert client.get("/admin/users").status_code == 403            # admin pages are off while previewing
    assert client.post("/settings", data={"region": "NZ"}).status_code == 403   # read only
    # stop: back to the admin
    r = client.post("/preview/stop", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin/preview-vendor"
    client.cookies.delete(main.PREVIEW_COOKIE)
    assert client.get("/admin/users").status_code == 200


def test_preview_copies_a_vendor_account_and_is_logged(client):
    admin = mk("admin", [], "boss@example.com")
    as_(client, admin)
    db = SessionLocal()
    v = User(email="v@bonelk.example", company="Bonelk", role="vendor", password_hash="x", active=True,
             allowed_tools=json.dumps(["items", "st_weekly", "sell_in"]), allowed_brands=json.dumps(["BONELK"]),
             allowed_regions=json.dumps(["NZ"]))
    db.add(v); db.commit(); vid = v.id; db.close()
    assert _start(client, user_id=str(vid)).status_code == 303
    p = main._preview_from_cookie(type("R", (), {"cookies": client.cookies})())
    assert p.company == "Bonelk" and p.brand_list == ["BONELK"] and p.region_list == ["NZ"] and p.of_user == vid
    assert json.loads(p.allowed_tools) == ["items", "st_weekly", "sell_in"]
    assert client.post("/preview/stop", follow_redirects=False).headers["location"] == f"/admin/users/{vid}"
    db = SessionLocal()
    ev = db.query(AuthEvent).filter_by(event="vendor_preview").order_by(AuthEvent.id.desc()).first()
    assert ev is not None and ev.actor_email == "boss@example.com" and "BONELK" in ev.detail
    assert db.get(User, vid).allowed_tools == json.dumps(["items", "st_weekly", "sell_in"])   # untouched
    db.close()


def test_preview_from_a_vendor_group(client):
    as_(client, mk("admin", [], "boss@example.com"))
    db = SessionLocal()
    g = UserGroup(name="Bonelk vendor", role="vendor", allowed_tools=json.dumps(["items", "ageing"]),
                  allowed_brands=json.dumps(["BONELK"]))
    db.add(g); db.commit(); gid = g.id; db.close()
    assert _start(client, group_id=str(gid)).status_code == 303
    p = main._preview_from_cookie(type("R", (), {"cookies": client.cookies})())
    assert p.brand_list == ["BONELK"] and json.loads(p.allowed_tools) == ["items", "ageing"]


def test_needs_a_brand_and_a_report(client, monkeypatch):
    monkeypatch.setattr(main.warehouse, "brand_names", lambda: ["BONELK"])
    as_(client, mk("admin", [], "boss@example.com"))
    assert _start(client, tools=["items"]).status_code == 400
    assert "View the site as this vendor" in client.get("/admin/preview-vendor").text


def test_only_admins_can_preview(client):
    mk("admin", [], "boss@example.com")
    token = main._preview_token("x", ["items"], ["BONELK"], [])
    staff = mk("user", ["open_orders"], "s@example.com")
    as_(client, staff)
    client.cookies.set(main.PREVIEW_COOKIE, token)                  # a copied cookie does nothing for staff
    assert "Viewing the site as a vendor" not in client.get("/").text
    assert _start(client, brands=["BONELK"], tools=["items"]).status_code == 403
    client.cookies.set(main.PREVIEW_COOKIE, token[:-2] + "00")      # tampered: ignored
    as_(client, mk("admin", [], "boss2@example.com"))
    assert "Viewing the site as a vendor" not in client.get("/").text


def test_vendors_read_vendor_wording_on_report_cards(client, monkeypatch):
    monkeypatch.setattr(main.items, "leaderboard_for", lambda b, r: {"weeks": [], "items": []})
    monkeypatch.setattr(main.open_orders, "for_user", lambda b, r, m: oo.shape([], date(2026, 12, 5), m))
    as_(client, mk("admin", [], "boss@example.com"))
    staff = client.get("/").text
    assert "at cost." in staff and "value, picking lines, age" in staff
    _start(client, label="Bonelk", brands=["BONELK"], tools=["ageing", "open_orders", "items"])
    home = client.get("/").text
    assert "units by product and location" in home and "units ready to ship and back-ordered" in home
    assert "at cost." not in home and "value, picking lines" not in home
