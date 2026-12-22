"""All commerce rules. REST, MCP and Genie all go through this file,
so a guardrail written here cannot be skipped by any of them."""
import contextvars
import hashlib
import json
import math
import os
import secrets
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from .db import CartItem, Confirmation, Dish, Order, Restaurant, User, engine

HIGH_VALUE = 2000
CONFIRM_TTL = 600
MAX_QTY = 50
SPEED_KMPH = 20
# Allergens mentioned in chat, added on top of the profile for that request.
extra_allergens: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "extra_allergens", default=frozenset())


class Refused(Exception):
    """A business rule said no. The message is safe to show the user."""


def eta_minutes(user: User, r: Restaurant, prep: int) -> int:
    p = math.pi / 180
    h = (math.sin((r.lat - user.lat) * p / 2) ** 2
         + math.cos(user.lat * p) * math.cos(r.lat * p) * math.sin((r.lng - user.lng) * p / 2) ** 2)
    km = 12742 * math.asin(math.sqrt(h))
    return math.ceil(prep + km / SPEED_KMPH * 60)


def is_open(r: Restaurant) -> bool:
    if not r.is_open:
        return False
    if os.getenv("ENFORCE_HOURS", "0") != "1":
        return True
    now = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%H:%M")
    start, end = r.open_hours.split("-")
    return start <= now < end if start < end else now >= start or now < end


def violation(user: User, d: Dish) -> str | None:
    """Why this user must not be served this dish, or None."""
    bad = (set(user.allergens) | extra_allergens.get()) & set(d.allergens)
    if bad:
        return f"{d.name} contains {', '.join(sorted(bad))}"
    ok = {"veg": d.veg_type == "veg",
          "jain": d.veg_type == "veg" and d.jain_friendly,
          "eggetarian": d.veg_type in ("veg", "egg"),
          "nonveg": True}[user.diet]
    return None if ok else f"{d.name} does not fit your {user.diet} diet"


def _dish(user: User, d: Dish, r: Restaurant) -> dict:
    # Deliberately no description field: injected text never reaches a model.
    return {"dish_id": d.id, "name": d.name, "price": d.price, "veg_type": d.veg_type,
            "spice_level": d.spice_level, "allergens": d.allergens, "rating": d.rating,
            "restaurant_id": r.id, "restaurant": r.name, "cuisine": r.cuisine,
            "eta_minutes": eta_minutes(user, r, d.prep_minutes), "open": is_open(r)}


def search(uid: int, query: str = "", cuisine: str = "", veg_only: bool = False,
           max_price: int | None = None, min_rating: float = 0, max_eta: int | None = None,
           min_spice: int = 0, max_spice: int = 5, exclude_allergens: list[str] | None = None,
           limit: int = 10) -> list[dict]:
    """Dishes this user can safely order, best rated first."""
    with Session(engine) as s:
        user = s.get_one(User, uid)
        q = (select(Dish, Restaurant).join(Restaurant)
             .where(Restaurant.city == user.city, Restaurant.rating >= min_rating,
                    Dish.spice_level.between(min_spice, max_spice))
             .order_by(Dish.rating.desc(), Dish.price))
        if cuisine:
            q = q.where(Restaurant.cuisine.ilike(f"%{cuisine}%"))
        if max_price is not None:
            q = q.where(Dish.price <= max_price)
        if veg_only:
            q = q.where(Dish.veg_type == "veg")
        words = [w for w in query.lower().split() if w]
        out = []
        for d, r in s.execute(q):
            text = f"{d.name} {r.name} {r.cuisine}".lower()
            if not all(w in text for w in words) or not is_open(r) or violation(user, d):
                continue
            if set(exclude_allergens or []) & set(d.allergens):
                continue
            item = _dish(user, d, r)
            if max_eta is None or item["eta_minutes"] <= max_eta:
                out.append(item)
            if len(out) >= min(limit, 25):
                break
        return out


def menu(uid: int, restaurant_id: str) -> dict:
    with Session(engine) as s:
        user, r = s.get_one(User, uid), s.get(Restaurant, restaurant_id)
        if not r:
            raise Refused("No such restaurant")
        dishes = s.scalars(select(Dish).where(Dish.restaurant_id == r.id).order_by(Dish.id))
        return {"restaurant_id": r.id, "restaurant": r.name, "open": is_open(r),
                "dishes": [_dish(user, d, r) | {"blocked_reason": violation(user, d)}
                           for d in dishes]}


def _cart(s: Session, user: User) -> dict:
    rows = s.execute(select(CartItem, Dish, Restaurant)
                     .join(Dish, CartItem.dish_id == Dish.id).join(Restaurant)
                     .where(CartItem.user_id == user.id).order_by(Dish.id)).all()
    items = [{"dish_id": d.id, "name": d.name, "quantity": c.quantity, "unit_price": d.price,
              "line_total": d.price * c.quantity} for c, d, _ in rows]
    r = rows[0][2] if rows else None
    return {"restaurant_id": r.id if r else None, "restaurant": r.name if r else None,
            "items": items, "total": sum(i["line_total"] for i in items),
            "eta_minutes": max((eta_minutes(user, r, d.prep_minutes) for _, d, r in rows), default=0)}


def view_cart(uid: int) -> dict:
    with Session(engine) as s:
        return _cart(s, s.get_one(User, uid))


def add_to_cart(uid: int, dish_id: str, quantity: int = 1, replace_cart: bool = False) -> dict:
    with Session(engine) as s:
        user, d = s.get_one(User, uid), s.get(Dish, dish_id)
        if not d:
            raise Refused("No such dish")
        if replace_cart and quantity > 0:
            s.execute(delete(CartItem).where(CartItem.user_id == uid))
        item = s.get(CartItem, (uid, dish_id))
        new_qty = (item.quantity if item else 0) + quantity
        if new_qty > MAX_QTY:
            raise Refused(f"At most {MAX_QTY} of one dish")
        if quantity > 0:  # removing is always allowed
            if reason := violation(user, d):
                raise Refused(reason)
            r = s.get_one(Restaurant, d.restaurant_id)
            if not is_open(r) or r.city != user.city:
                raise Refused(f"{r.name} is closed or does not deliver to you")
            current = _cart(s, user)["restaurant_id"]
            if current and current != r.id:
                raise Refused("Cart holds another restaurant. Pass replace_cart=true to replace it.")
        if new_qty <= 0:
            if item:
                s.delete(item)
        elif item:
            item.quantity = new_qty
        else:
            s.add(CartItem(user_id=uid, dish_id=dish_id, quantity=new_qty))
        s.commit()
        return _cart(s, user)


def _validate(s: Session, user: User) -> dict:
    """Re-check the whole cart. The profile or restaurant may have changed."""
    cart = _cart(s, user)
    if not cart["items"]:
        raise Refused("Your cart is empty")
    if not is_open(s.get_one(Restaurant, cart["restaurant_id"])):
        raise Refused(f"{cart['restaurant']} is closed")
    for item in cart["items"]:
        if reason := violation(user, s.get_one(Dish, item["dish_id"])):
            raise Refused(reason)
    return cart


def _hash(user: User, cart: dict) -> str:
    key = [user.address, cart["total"], [(i["dish_id"], i["quantity"]) for i in cart["items"]]]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def preview_order(uid: int) -> dict:
    with Session(engine) as s:
        user = s.get_one(User, uid)
        cart = _validate(s, user)
        cid = secrets.token_urlsafe(16)
        s.add(Confirmation(id=cid, user_id=uid, cart_hash=_hash(user, cart), total=cart["total"],
                           eta_minutes=cart["eta_minutes"], expires_at=time.time() + CONFIRM_TTL))
        s.commit()
        return cart | {"confirmation_id": cid, "expires_in_seconds": CONFIRM_TTL,
                       "address": user.address, "over_budget": cart["total"] > user.budget,
                       "requires_high_value_confirmation": cart["total"] > HIGH_VALUE}


def place_order(uid: int, confirmation_id: str, confirm_high_value: bool = False) -> dict:
    with Session(engine) as s:
        user, c = s.get_one(User, uid), s.get(Confirmation, confirmation_id)
        if not c or c.user_id != uid or c.used or c.expires_at < time.time():
            raise Refused("Invalid, used or expired confirmation id. Call preview_order again.")
        cart = _validate(s, user)
        if _hash(user, cart) != c.cart_hash:
            raise Refused("Cart changed after the preview. Call preview_order again.")
        if cart["total"] > HIGH_VALUE and not confirm_high_value:
            raise Refused(f"Total ₹{cart['total']} is above ₹{HIGH_VALUE}. Ask the user again, "
                          "then pass confirm_high_value=true.")
        # Conditional update: two parallel calls cannot both claim the id.
        claimed = s.execute(update(Confirmation).where(
            Confirmation.id == c.id, Confirmation.used.is_(False)).values(used=True))
        if claimed.rowcount != 1:
            raise Refused("Confirmation id already used")
        order = Order(id="O" + secrets.token_hex(5), user_id=uid,
                      restaurant_id=cart["restaurant_id"], items=cart["items"],
                      total=cart["total"], eta_minutes=c.eta_minutes, created_at=time.time())
        s.add(order)
        s.execute(delete(CartItem).where(CartItem.user_id == uid))
        s.commit()
        return _order(order)


def _order(o: Order) -> dict:
    """Simulator: status is derived from the order's age, so no worker process is needed."""
    mins = (time.time() - o.created_at) / 60 * float(os.getenv("SIM_SPEED", "1"))
    eta = o.eta_minutes
    stages = [(1, "PLACED"), (3, "ACCEPTED"), (eta * 0.6, "PREPARING"), (eta, "OUT_FOR_DELIVERY")]
    status = next((name for until, name in stages if mins < until), "DELIVERED")
    return {"order_id": o.id, "status": "CANCELLED" if o.cancelled else status,
            "items": o.items, "total": o.total, "eta_minutes": eta,
            "restaurant_id": o.restaurant_id}


def _own_order(s: Session, uid: int, order_id: str) -> Order:
    o = s.get(Order, order_id)
    if not o or o.user_id != uid:
        raise Refused("No such order")
    return o


def track_order(uid: int, order_id: str) -> dict:
    with Session(engine) as s:
        return _order(_own_order(s, uid, order_id))


def cancel_order(uid: int, order_id: str) -> dict:
    with Session(engine) as s:
        o = _own_order(s, uid, order_id)
        if _order(o)["status"] not in ("PLACED", "ACCEPTED"):
            raise Refused("Only PLACED or ACCEPTED orders can be cancelled")
        o.cancelled = True
        s.commit()
        return _order(o)


def orders(uid: int, limit: int = 5) -> list[dict]:
    with Session(engine) as s:
        q = select(Order).where(Order.user_id == uid).order_by(Order.created_at.desc()).limit(limit)
        return [_order(o) for o in s.scalars(q)]
