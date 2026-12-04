"""Start-up warm-up (user, 2026-12-04): each active person's home page is built in their
own scope and default view before anyone visits; people who see the same page share one."""
import json

from app import main
from app.db import SessionLocal
from app.models import User


def _user(email, areas, caps=(), rep=None, active=True):
    db = SessionLocal()
    db.add(User(email=email, name=email, role="user", password_hash="x", active=active,
                allowed_tools=json.dumps(list(areas) + list(caps)), ns_rep_id=rep))
    db.commit(); db.close()


def test_each_persons_home_page_is_warmed_once(monkeypatch):
    db = SessionLocal(); db.query(User).delete(); db.commit(); db.close()
    calls = []
    monkeypatch.setattr(main.sales, "summary", lambda t, margin, f: calls.append(("sales", margin, repr(f))))
    monkeypatch.setattr(main.items, "leaderboard_for", lambda b, r: calls.append(("st", r)))
    monkeypatch.setattr(main.open_orders, "for_user", lambda b, r, m: calls.append(("oo", m)))
    money = ["sales", "sell_in", "sell_in_value"]
    _user("am@example.com", money, rep=42)
    _user("am2@example.com", money, rep=42)          # same page as am -> shared
    _user("pm@example.com", money + ["margin"])
    _user("gone@example.com", money, rep=7, active=False)
    for task in main._warm_people_tasks(main.sales_today()):
        task()
    sales_calls = sorted(c for c in calls if c[0] == "sales")
    assert sales_calls == [("sales", False, repr({"rep": 42})), ("sales", True, "None")]
