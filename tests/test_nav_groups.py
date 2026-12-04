"""Site menu sections (user, 2026-12-04): reports grouped Sales / Sell-through / Product,
shown in the floating rail and the phone drawer, listing only what the user may open."""
from app import main
from tests.test_sales_explorer import as_, client, mk  # noqa: F401  (client is a fixture)


def test_every_report_has_a_menu_section():
    known = {k for k, _ in main.NAV_GROUPS}
    assert [r["key"] for r in main.REPORTS if r.get("group") not in known] == []


def test_sections_follow_the_users_access(client):
    mk("admin", [], "boss@example.com")
    u = mk("user", ["sales", "sell_in", "sell_in_value", "open_orders", "st_table"], "am@example.com")
    as_(client, u)
    page = client.get("/reports/sales").text
    assert "Sales reporting" in page and "Sell-through reporting" in page
    assert "Product reporting" not in page                      # no product reports opened to them
    assert 'href="/reports/open-orders"' in page
    assert 'href="/reports/ageing"' not in page
