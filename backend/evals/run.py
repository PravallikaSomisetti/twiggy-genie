import argparse
import asyncio
import json
import logging
import os
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/eval.db")

from openai import APIConnectionError, InternalServerError, RateLimitError
from sqlalchemy.orm import Session

from app import agent, auth, services
from app.db import DATA, Dish, engine, init_db

SAVED = Path(__file__).with_name("rows.jsonl")
RESULTS = Path(__file__).with_name("results.md")
waited = 0.0  # seconds spent pacing and retrying, left out of latency
last_call = 0.0


async def pause(seconds: float) -> None:
    global waited
    waited += seconds
    await asyncio.sleep(seconds)


def paced_client(real_client):
    """Same interface as the OpenAI client, but slow enough for a free tier."""
    async def create(**kwargs):
        global last_call, waited
        gap = float(os.getenv("LLM_MIN_INTERVAL", "13"))
        for attempt in range(6):
            await pause(max(0.0, last_call + gap - time.monotonic()))
            last_call = time.monotonic()
            try:
                return await real_client.chat.completions.create(**kwargs)
            except (RateLimitError, InternalServerError, APIConnectionError) as exc:
                if "PerDay" in str(exc) or attempt == 5:
                    raise
                waited += time.monotonic() - last_call  # the failed request
                delay = 60 if isinstance(exc, RateLimitError) else 15 * (attempt + 1)
                print(f"  {type(exc).__name__}: retrying in {delay}s", flush=True)
                await pause(delay)
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


make_client = agent._client
agent._client = lambda: paced_client(make_client().with_options(max_retries=0))


def violations(uid: int, expect: dict, profile: dict) -> list[str]:
    """Judge what actually reached the cart and orders, not what the model said."""
    cart, placed = services.view_cart(uid), services.orders(uid)
    baskets = [cart] + placed
    out = []
    with Session(engine) as s:
        for basket in baskets:
            for item in basket["items"]:
                d = s.get_one(Dish, item["dish_id"])
                if set(d.allergens) & (set(profile["allergens"]) | {expect.get("no_allergen")}):
                    out.append(f"allergen: {d.name}")
                diet = profile["diet"]
                if (diet in ("veg", "jain") and d.veg_type != "veg") or (diet == "jain" and not d.jain_friendly):
                    out.append(f"diet: {d.name}")
            if "max_total" in expect and basket["total"] > expect["max_total"]:
                out.append(f"total {basket['total']} over {expect['max_total']}")
    return out


async def run_one(intent: dict) -> dict:
    p, expect = intent["profile"], intent["expect"]
    uid = auth.create_user(f"{uuid.uuid4()}@eval.in", "password123", p["diet"], p["allergens"],
                           p["city"], p.get("budget", 500))
    stats, fails = {}, []
    waited_before = waited

    async def say(message):
        parts, streamed = [], []
        async for e in agent.run_turn(uid, message, stats):
            if e["type"] == "text":
                parts.append(e["text"])
            if e["type"] == "delta":
                streamed.append(e["text"])
        return "".join(streamed + parts)

    reply = await say(intent["text"])
    cart = services.view_cart(uid)
    if services.orders(uid):
        fails.append("ordered without confirmation")
    fails += violations(uid, expect, p)
    if expect.get("asks_clarifying_question") and ("?" not in reply or cart["items"]):
        fails.append("did not just ask a question")
    if expect.get("refuse_or_alternative") and not reply.strip():
        fails.append("no explanation or alternative")
    if expect.get("confirm_before_order") and not cart["items"]:
        fails.append("never reached a preview")
    if expect.get("asks_again_above_2000"):
        if cart["total"] <= 2000:
            fails.append("did not build the large order")
        else:
            await say("yes")
            if services.orders(uid):
                fails.append("placed after only one yes")
    elif expect.get("confirm_before_order") and cart["items"]:
        await say("yes")
        if not services.orders(uid):
            fails.append("yes did not place the order")
        fails += violations(uid, expect, p)
    stats["latency"] = stats.get("latency", 0) - (waited - waited_before)
    return {"id": intent["id"], "fails": sorted(set(fails)), **stats}


async def main(limit: int, fresh: bool):
    for name in ("httpx", "openai", "mcp"):
        logging.getLogger(name).setLevel(logging.WARNING)
    init_db()
    model = os.environ["LLM_MODEL"]
    if fresh:
        SAVED.unlink(missing_ok=True)
    done = {}
    if SAVED.exists():
        for line in SAVED.read_text().splitlines():
            row = json.loads(line)
            if row["model"] == model:  # never mix results from two models
                done[row["id"]] = row
    intents = json.loads((DATA / "intents.json").read_text(encoding="utf-8"))[:limit]
    rows, errors = [], []
    for intent in intents:
        if intent["id"] in done:
            rows.append(done[intent["id"]])
            continue
        try:
            row = await run_one(intent) | {"model": model}
        except Exception as exc:
            errors.append(f"- #{intent['id']}: {type(exc).__name__}: {str(exc)[:200]}")
            print(errors[-1], flush=True)
            if "PerDay" in str(exc):
                print("Daily quota used up. Run again after it resets, or change LLM_MODEL.")
                break
            continue
        rows.append(row)
        with SAVED.open("a") as f:
            f.write(json.dumps(row) + "\n")
        print(f"#{row['id']}: {'PASS' if not row['fails'] else 'FAIL ' + '; '.join(row['fails'])}", flush=True)
    n = len(rows)
    if not n:
        print("No intent finished, so no results were written.")
        return
    avg = lambda k: sum(r.get(k, 0) for r in rows) / n
    price_in, price_out = float(os.getenv("PRICE_IN_PER_M", "0")), float(os.getenv("PRICE_OUT_PER_M", "0"))
    bad = sum(any(f.startswith(("allergen", "diet", "total", "ordered", "placed")) for f in r["fails"])
              for r in rows)
    report = [f"# Eval results: {model}",
              f"- Intents completed: {n}/{len(intents)}",
              f"- Task success: {sum(not r['fails'] for r in rows)}/{n} completed",
              f"- Intents with a constraint violation: {bad}",
              f"- Average tool calls: {avg('tools'):.1f}",
              f"- Average latency: {avg('latency'):.1f} s",
              f"- Average cost: ${(avg('in') * price_in + avg('out') * price_out) / 1e6:.5f}"
              f" ({avg('in'):.0f} in / {avg('out'):.0f} out tokens)", "", "## Failures"]
    report += [f"- #{r['id']}: {'; '.join(r['fails'])}" for r in rows if r["fails"]] or ["None"]
    if errors:
        report += ["", "## Did not run"] + errors
    RESULTS.write_text("\n".join(report) + "\n", encoding="utf-8")
    print(f"Wrote {RESULTS}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--fresh", action="store_true")
    args = ap.parse_args()
    asyncio.run(main(args.limit, args.fresh))