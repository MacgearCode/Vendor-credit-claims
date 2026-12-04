"""User groups (user, 2026-12-04): members follow the group section by section unless that
section is set on their own account; the users list sorts and shows group + sales role."""
import json

from app import perms
from app.db import SessionLocal
from app.models import User, UserGroup
from tests.test_sales_explorer import as_, client, mk  # noqa: F401  (client is a fixture)


def _group(name="PMs", role="user", tools=("sales", "items", "sell_in"), brands=None, regions=None):
    db = SessionLocal()
    g = UserGroup(name=name, role=role, allowed_tools=json.dumps(list(tools)),
                  allowed_brands=json.dumps(brands) if brands is not None else None,
                  allowed_regions=json.dumps(regions) if regions is not None else None)
    db.add(g); db.commit(); gid = g.id; db.close()
    return gid


def _user(uid):
    db = SessionLocal(); u = db.get(User, uid); db.expunge(u); db.close()
    return u


def _clear_groups():
    db = SessionLocal(); db.query(User).update({User.group_id: None}); db.query(UserGroup).delete(); db.commit(); db.close()


def test_members_follow_the_group_unless_a_section_is_their_own(client):
    _clear_groups()
    gid = _group(brands=["ANKER", "EUFY"], regions=["NZ"])
    db = SessionLocal()
    u = User(email="pm@example.com", name="Pat", role="user", password_hash="x", active=True, group_id=gid)
    db.add(u); db.commit(); uid = u.id; db.close()
    m = _user(uid)
    assert perms.effective_access(m) == ["sales", "items"]
    assert perms.effective_caps(m) == {"sell_in"}
    assert perms.effective_brands(m) == ["ANKER", "EUFY"]
    assert perms.effective_regions(m) == ["NZ"]
    # their own brands win; an explicit empty list = all brands for staff, not the group's
    db = SessionLocal(); db.get(User, uid).allowed_brands = "[]"; db.commit(); db.close()
    m = _user(uid)
    assert perms.effective_brands(m) is None and perms.effective_access(m) == ["sales", "items"]
    # the group changes -> the member changes
    db = SessionLocal(); db.get(UserGroup, gid).allowed_tools = json.dumps(["ageing"]); db.commit(); db.close()
    assert perms.effective_access(_user(uid)) == ["ageing"]


def test_a_group_counts_only_for_its_own_role(client):
    _clear_groups()
    gid = _group(name="Anker vendor", role="vendor", tools=["items", "promos", "sell_in", "margin"], brands=["ANKER"])
    db = SessionLocal()
    v = User(email="v@anker.example", role="vendor", password_hash="x", active=True, group_id=gid)
    s = User(email="s@example.com", role="user", password_hash="x", active=True, group_id=gid)
    db.add_all([v, s]); db.commit(); vid, sid = v.id, s.id; db.close()
    vm = _user(vid)
    assert perms.effective_access(vm) == ["items"]              # tools never reach a vendor
    assert perms.effective_caps(vm) == {"sell_in"}              # nor margin
    assert perms.effective_brands(vm) == ["ANKER"]
    assert perms.effective_access(_user(sid)) == []             # a staff member gets nothing from it


def test_admin_saves_a_user_into_a_group(client):
    _clear_groups()
    admin = mk("admin", [], "boss@example.com")
    as_(client, admin)
    gid = _group(brands=["MOVA"])
    u = mk("user", ["open_orders"], "sam@example.com")
    # follow the group for everything: own columns stored NULL
    r = client.post(f"/admin/users/{u}", data={"email": "sam@example.com", "name": "Sam", "role": "user",
                                                "group_id": str(gid), "active": "on", "tools": ["ageing"]},
                    follow_redirects=False)
    assert r.status_code == 303
    db = SessionLocal(); x = db.get(User, u)
    assert x.group_id == gid and x.allowed_tools is None and x.allowed_brands is None and x.allowed_regions is None
    db.close()
    assert perms.effective_brands(_user(u)) == ["MOVA"]
    # own access, group brands: access stored explicitly, even when empty
    client.post(f"/admin/users/{u}", data={"email": "sam@example.com", "role": "user", "group_id": str(gid),
                                           "active": "on", "own_access": "on"})
    db = SessionLocal(); x = db.get(User, u)
    assert x.allowed_tools == "[]" and x.allowed_brands is None
    db.close()
    assert perms.effective_access(_user(u)) == [] and perms.effective_brands(_user(u)) == ["MOVA"]
    # a staff group can't be given to a vendor
    client.post(f"/admin/users/{u}", data={"email": "sam@example.com", "role": "vendor", "group_id": str(gid),
                                           "active": "on", "brands": ["ANKER"]})
    db = SessionLocal(); assert db.get(User, u).group_id is None; db.close()


def test_group_pages_create_edit_and_guard_delete(client):
    _clear_groups()
    admin = mk("admin", [], "boss@example.com")
    as_(client, admin)
    r = client.post("/admin/groups/new", data={"name": "Finance", "role": "user", "tools": ["promos", "vendor_bills"],
                                               "regions": ["AU"]}, follow_redirects=False)
    assert r.status_code == 303
    db = SessionLocal(); g = db.query(UserGroup).filter_by(name="Finance").one(); gid = g.id
    assert json.loads(g.allowed_tools) == ["promos", "vendor_bills"] and json.loads(g.allowed_regions) == ["AU"]
    db.close()
    assert client.post("/admin/groups/new", data={"name": "finance", "role": "user"}).status_code == 400  # name taken
    page = client.get("/admin/groups").text
    assert "Finance" in page and "Vendor Promos" in page
    u = mk("user", [], "f@example.com")
    db = SessionLocal(); db.get(User, u).group_id = gid; db.get(User, u).allowed_tools = None; db.commit(); db.close()
    assert perms.effective_access(_user(u)) == ["promos", "vendor_bills"]
    assert client.post(f"/admin/groups/{gid}", data={"name": "Finance", "role": "vendor"}).status_code == 400
    assert client.post(f"/admin/groups/{gid}/delete").status_code == 400            # has a member
    db = SessionLocal(); db.get(User, u).group_id = None; db.commit(); db.close()
    assert client.post(f"/admin/groups/{gid}/delete", follow_redirects=False).status_code == 303
    db = SessionLocal(); assert db.get(UserGroup, gid) is None; db.close()


def test_groups_are_admin_only(client):
    _clear_groups()
    mk("admin", [], "boss@example.com")
    as_(client, mk("user", ["open_orders"], "s@example.com"))
    assert client.get("/admin/groups").status_code == 403
    assert client.post("/admin/groups/new", data={"name": "x"}).status_code == 403


def test_users_list_sorts_and_shows_group_and_sales_role(client):
    _clear_groups()
    admin = mk("admin", [], "boss@example.com")
    as_(client, admin)
    gid = _group(name="Product managers")
    db = SessionLocal()
    db.add(User(email="rach@example.com", name="Rachel", role="user", password_hash="x", active=True,
                group_id=gid, pm_name="Rachel", ns_rep_id=123, allowed_brands='["MOVA"]'))
    db.commit(); db.close()
    page = client.get("/admin/users").text
    assert 'data-sort="text">Name' in page and 'id="utFind"' in page
    assert "Product managers" in page and "own brands" in page
    assert "PM · Rachel" in page and "AM · NetSuite rep #123" in page
    form = client.get("/admin/users/new").text
    assert 'name="group_id"' in form and "Product managers" in form
