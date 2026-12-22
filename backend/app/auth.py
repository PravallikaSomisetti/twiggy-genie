"""Passwords (scrypt) and opaque bearer tokens (stored only as hashes)."""
import hashlib
import hmac
import secrets
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Restaurant, Token, User, engine

DIETS = {"veg", "jain", "eggetarian", "nonveg"}
ALLERGENS = {"dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish"}


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}:{digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    salt = bytes.fromhex(stored.split(":")[0])
    return hmac.compare_digest(hash_password(password, salt), stored)


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    with Session(engine) as s:
        s.add(Token(hash=_sha(token), user_id=user_id, expires_at=time.time() + 45 * 86400))
        s.commit()
    return token


def user_for_token(token: str) -> int | None:
    with Session(engine) as s:
        row = s.get(Token, _sha(token))
        return row.user_id if row and row.expires_at > time.time() else None


def create_user(email: str, password: str, diet: str, allergens: list[str], city: str,
                budget: int = 500, address: str = "", lat: float | None = None,
                lng: float | None = None) -> int:
    diet = diet.lower().replace("-", "")
    allergens = sorted({a.lower().strip().replace(" ", "_") for a in allergens})
    if diet not in DIETS:
        raise ValueError(f"diet must be one of {sorted(DIETS)}")
    # An unknown allergen would silently match nothing, so reject it.
    if unknown := set(allergens) - ALLERGENS:
        raise ValueError(f"unknown allergens {sorted(unknown)}; use {sorted(ALLERGENS)}")
    with Session(engine) as s:
        rows = s.scalars(select(Restaurant).where(Restaurant.city.ilike(city))).all()
        if not rows:
            raise ValueError("we do not deliver in that city")
        if s.scalar(select(User).where(User.email == email.lower())):
            raise ValueError("email already registered")
        # Without coordinates, use the centre of the city's restaurants.
        user = User(email=email.lower(), password_hash=hash_password(password), diet=diet,
                    allergens=allergens, city=rows[0].city, budget=budget,
                    address=address or f"{rows[0].city} centre",
                    lat=lat if lat is not None else sum(r.lat for r in rows) / len(rows),
                    lng=lng if lng is not None else sum(r.lng for r in rows) / len(rows))
        s.add(user)
        s.commit()
        return user.id
