"""Run: pytest -q  (uses a throwaway SQLite file)."""
import asyncio
import os
import tempfile
import uuid

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/test.db"

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth, services
from app.db import Dish, Restaurant, engine, init_db

init_db()


def user(diet="nonveg", allergens=(), city="Bengaluru"):
    return auth.create_user(f"{uuid.uuid4()}@t.in", "password123", diet, list(allergens), city)


def dish(open_=True, city="Bengaluru", where=lambda d: True):
    with Session(engine) as s:
        rows = s.execute(select(Dish, Restaurant).join(Restaurant)
                         .where(Restaurant.city == city, Restaurant.is_open == open_)
                         .order_by(Dish.id))
        return next(d for d, _ in rows if where(d))


def test_allergen_and_diet_are_blocked():
    with pytest.raises(services.Refused):
        services.add_to_cart(user(allergens=["dairy"]), dish(where=lambda d: "dairy" in d.allergens).id)
    with pytest.raises(services.Refused):
        services.add_to_cart(user("veg"), dish(where=lambda d: d.veg_type == "nonveg").id)
    with pytest.raises(services.Refused):
        services.add_to_cart(user("jain"), dish(where=lambda d: not d.jain_friendly).id)


def test_closed_restaurant():
    with Session(engine) as s:
        r = s.scalar(select(Restaurant).where(Restaurant.is_open.is_(False)))
        d = s.scalar(select(Dish).where(Dish.restaurant_id == r.id))
        city = r.city
    with pytest.raises(services.Refused):
        services.add_to_cart(user(city=city), d.id)


def test_confirmation_is_required_single_use_and_bound_to_cart():
    uid, d = user(), dish()
    services.add_to_cart(uid, d.id)
    with pytest.raises(services.Refused):
        services.place_order(uid, "made-up")
    old = services.preview_order(uid)["confirmation_id"]
    services.add_to_cart(uid, d.id)
    with pytest.raises(services.Refused):
        services.place_order(uid, old)  # cart changed
    cid = services.preview_order(uid)["confirmation_id"]
    with pytest.raises(services.Refused):
        services.place_order(user(), cid)  # someone else's id
    order = services.place_order(uid, cid)
    with pytest.raises(services.Refused):
        services.place_order(uid, cid)  # reuse
    with pytest.raises(services.Refused):
        services.track_order(user(), order["order_id"])


def test_expiry_and_high_value(monkeypatch):
    uid, d = user(), dish(where=lambda d: d.price > 250)
    services.add_to_cart(uid, d.id, 10)
    cid = services.preview_order(uid)["confirmation_id"]
    with pytest.raises(services.Refused):
        services.place_order(uid, cid)
    assert services.place_order(uid, cid, confirm_high_value=True)["total"] > 2000
    services.add_to_cart(uid, d.id)
    monkeypatch.setattr(services, "CONFIRM_TTL", -1)
    with pytest.raises(services.Refused):
        services.place_order(uid, services.preview_order(uid)["confirmation_id"])


def test_search_is_safe_and_injection_free():
    found = services.search(user("veg", ["peanut"]), max_price=300, min_spice=4)
    assert found
    for item in found:
        assert item["veg_type"] == "veg" and "peanut" not in item["allergens"]
        assert item["price"] <= 300 and "description" not in item


def test_mcp_over_http():
    from fastapi.testclient import TestClient
    from app.main import app
    head = {"Accept": "application/json, text/event-stream"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "view_cart", "arguments": {}}}
    with TestClient(app) as c:
        assert c.post("/mcp", json=body, headers=head).status_code == 401
        token = c.post("/api/eval/token", json={"diet": "veg", "city": "Pune"}).json()["token"]
        head["Authorization"] = f"Bearer {token}"
        r = c.post("/mcp", json=body, headers=head)
        assert r.json()["result"]["structuredContent"]["total"] == 0
        listed = c.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=head)
        assert len(listed.json()["result"]["tools"]) == 8
