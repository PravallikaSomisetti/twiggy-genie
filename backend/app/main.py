"""HTTP app: REST API, chat stream, MCP endpoint at /mcp and the built React app."""
import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import agent, auth, services
from .db import Chat, User, engine, init_db
from .mcp_server import current_user, mcp

init_db()
mcp_app = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with mcp.session_manager.run():
        yield

app = FastAPI(title="Twiggy", lifespan=lifespan)


class MCPAuth:
    """Every /mcp request needs a valid bearer token; it decides who the tools act for."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/mcp":
            header = dict(scope["headers"]).get(b"authorization", b"").decode()
            uid = auth.user_for_token(header.removeprefix("Bearer ").strip())
            if uid is None:
                await JSONResponse({"error": "invalid token"}, 401,
                                   {"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
            current_user.set(uid)
        await self.app(scope, receive, send)


app.add_middleware(MCPAuth)


@app.exception_handler(services.Refused)
async def refused(_: Request, exc: services.Refused):
    return JSONResponse({"detail": str(exc)}, 409)


@app.exception_handler(ValueError)
async def invalid(_: Request, exc: ValueError):
    return JSONResponse({"detail": str(exc)}, 400)


def user_id(request: Request) -> int:
    uid = auth.user_for_token(request.headers.get("authorization", "").removeprefix("Bearer "))
    if uid is None:
        raise HTTPException(401, "Please log in")
    return uid


class Credentials(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=8, max_length=200)


class Signup(Credentials):
    diet: str
    allergens: list[str] = []
    city: str
    budget: int = Field(500, gt=0)
    address: str = ""


class EvalProfile(BaseModel):
    diet: str
    allergens: list[str] = []
    city: str
    budget: int = 500


@app.post("/api/auth/signup")
def signup(body: Signup):
    return {"token": auth.issue_token(auth.create_user(**body.model_dump()))}


@app.post("/api/auth/login")
def login(body: Credentials):
    with Session(engine) as s:
        user = s.scalar(select(User).where(User.email == body.email.lower()))
    if not user or not auth.check_password(body.password, user.password_hash):
        raise HTTPException(401, "Wrong email or password")
    return {"token": auth.issue_token(user.id)}


@app.post("/api/eval/token")
def eval_token(body: EvalProfile):
    """Required by the brief: a fresh user per call."""
    import secrets
    email = f"eval-{secrets.token_hex(8)}@test.invalid"
    uid = auth.create_user(email, secrets.token_urlsafe(16), **body.model_dump())
    return {"token": auth.issue_token(uid)}


@app.get("/api/me")
def me(uid: int = Depends(user_id)):
    with Session(engine) as s:
        u = s.get_one(User, uid)
        return {k: getattr(u, k) for k in ("email", "diet", "allergens", "city", "budget", "address")}


@app.get("/api/restaurants/search")
def search(uid: int = Depends(user_id), query: str = "", cuisine: str = "", veg_only: bool = False,
           max_price: int | None = None, min_rating: float = 0, max_eta: int | None = None):
    return services.search(uid, query, cuisine, veg_only, max_price, min_rating, max_eta)


@app.get("/api/restaurants/{restaurant_id}/menu")
def menu(restaurant_id: str, uid: int = Depends(user_id)):
    return services.menu(uid, restaurant_id)


@app.get("/api/cart")
def cart(uid: int = Depends(user_id)):
    return services.view_cart(uid)


class CartChange(BaseModel):
    dish_id: str
    quantity: int = 1
    replace_cart: bool = False


class Place(BaseModel):
    confirmation_id: str
    confirm_high_value: bool = False


@app.post("/api/cart")
def change_cart(body: CartChange, uid: int = Depends(user_id)):
    return services.add_to_cart(uid, **body.model_dump())


@app.post("/api/orders/preview")
def preview(uid: int = Depends(user_id)):
    return services.preview_order(uid)


@app.post("/api/orders")
def place(body: Place, uid: int = Depends(user_id)):
    return services.place_order(uid, **body.model_dump())


@app.get("/api/orders")
def list_orders(uid: int = Depends(user_id)):
    return services.orders(uid)


@app.post("/api/orders/{order_id}/cancel")
def cancel(order_id: str, uid: int = Depends(user_id)):
    return services.cancel_order(uid, order_id)


def sse(data) -> str:
    return f"data: {json.dumps(data)}\n\n"


@app.get("/api/orders/stream")
async def order_stream(uid: int = Depends(user_id)):
    """Push order status changes as they happen."""
    async def events():
        last = None
        while True:
            now = services.orders(uid)
            if now != last:
                last = now
                yield sse(now)
            else:
                yield ": keep-alive\n\n"
            await asyncio.sleep(5)
    return StreamingResponse(events(), media_type="text/event-stream")


class Message(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


@app.post("/api/chat")
async def chat(body: Message, uid: int = Depends(user_id)):
    async def events():
        try:
            async for event in agent.run_turn(uid, body.message):
                yield sse(event)
        except Exception:
            logging.exception("chat failed")
            yield sse({"type": "text", "text": "Genie is unavailable right now. Please try again."})
    return StreamingResponse(events(), media_type="text/event-stream")


@app.delete("/api/chat")
def reset_chat(uid: int = Depends(user_id)):
    with Session(engine) as s:
        s.execute(delete(Chat).where(Chat.user_id == uid))
        s.commit()
    return {"ok": True}


DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if DIST.exists():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"))

    @app.get("/")
    def index():
        return FileResponse(DIST / "index.html")

app.mount("/", mcp_app)  # last: serves /mcp
