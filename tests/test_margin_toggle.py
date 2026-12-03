"""Hide margin on screen (user, 2026-12-04): the top-bar eye button sets a per-browser
cookie; net profit leaves the on-screen pages, Excel downloads keep it."""
from fastapi.testclient import TestClient

from app import main
from tests.test_sales_explorer import as_, client, mk  # noqa: F401  (client is a fixture)

MARGIN = ["sales", "sell_in", "sell_in_value", "margin"]


def test_cookie_hides_margin_on_screen_but_not_in_the_export(client):
    mk("admin", [], "boss@example.com")
    u = mk("user", MARGIN, "pm@example.com")
    as_(client, u)
    client.get("/reports/sales/data")
    assert client.calls[-1][6] is True
    client.cookies.set(main.HIDE_MARGIN_COOKIE, "1")
    client.get("/reports/sales/data")
    assert client.calls[-1][6] is False                         # hidden on screen
    client.get("/reports/sales")
    assert client.calls[-1][6] is False
    quiet = TestClient(main.app, raise_server_exceptions=False)
    quiet.cookies = client.cookies
    quiet.get("/reports/sales/export.xlsx")
    assert client.calls[-1][6] is True                          # downloads keep margin


def test_eye_button_only_for_users_with_margin(client):
    mk("admin", [], "boss@example.com")
    plain = mk("user", ["sales", "sell_in", "sell_in_value"], "a@example.com")
    as_(client, plain)
    assert "data-margin-toggle" not in client.get("/reports/sales").text
    pm = mk("user", MARGIN, "pm@example.com")
    as_(client, pm)
    page = client.get("/reports/sales").text
    assert 'data-margin-toggle="0"' in page
    client.cookies.set(main.HIDE_MARGIN_COOKIE, "1")
    assert 'data-margin-toggle="1"' in client.get("/reports/sales").text


def test_brand_profit_says_margin_is_hidden(monkeypatch):
    from app.brand_profit import data
    from app.db import SessionLocal
    from app.models import User
    from tests.test_access import login_as, make_user
    s = SessionLocal(); s.query(User).delete(); s.commit(); s.close()
    built = []
    monkeypatch.setattr(data, "report", lambda *a, **k: built.append(a))
    make_user("admin", email="boss@example.com")
    c = TestClient(main.app)
    login_as(c, make_user("user", areas=["brand_profit", "sell_in", "sell_in_value", "margin"]))
    c.cookies.set(main.HIDE_MARGIN_COOKIE, "1")
    r = c.get("/reports/brand-profit")
    assert r.status_code == 200 and "Margin is hidden" in r.text and "mhShow" in r.text
    assert built == []                                          # nothing built or sent
    assert c.get("/reports/brand-profit/gl.json?brand=MOVA").status_code == 403
