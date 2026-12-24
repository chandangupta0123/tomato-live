import os
import threading
import time
from collections import deque

import httpx


def classify(o):
    age = time.time() - o["updated"]
    if o["status"] in ("CANCELLED", "DELIVERED"):
        return "closed"
    if o.get("issue"):
        return o["issue"].lower()
    if not o["paid"] and o.get("payment_method") != "COD":
        return "awaiting_payment"
    if o.get("online") is False:
        return "rider_signal_lost"
    if o["status"] == "PLACED" and age > 120:
        return "restaurant_confirmation"
    if o["status"] == "ACCEPTED" and age > 1200:
        return "preparation"
    if o["status"] == "READY" and not o["rider_id"]:
        return "awaiting_assignment"
    if o["status"] == "READY" and age > 600:
        return "pickup_delay"
    if o["status"] == "PICKED_UP" and age > 1800:
        return "long_transit"
    return "no_confirmed_delay"


lock = threading.Lock()
calls = deque()


def route(question):
    delay = any(w in question.lower() for w in ("late", "delay", "taking so long"))
    key = os.getenv("GEMINI_API_KEY")
    if key:
        with lock:
            now = time.monotonic()
            while calls and calls[0] < now - 60:
                calls.popleft()
            if len(calls) >= 20:
                key = None
            else:
                calls.append(now)
    if key:
        model = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")
        tools = [
            {"name": "get_order", "description": "Current status, location and ETA"},
            {
                "name": "explain_delay",
                "description": "Why the order is late or delayed",
            },
        ]
        try:
            r = httpx.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": key},
                timeout=5,
                json={
                    "contents": [{"parts": [{"text": question}]}],
                    "tools": [{"functionDeclarations": tools[1:] if delay else tools}],
                    "toolConfig": {"functionCallingConfig": {"mode": "ANY"}},
                },
            )
            r.raise_for_status()
            for part in r.json()["candidates"][0]["content"]["parts"]:
                name = part.get("functionCall", {}).get("name")
                if name == "explain_delay" or (name == "get_order" and not delay):
                    return name, "gemini"
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            pass
    return (
        "explain_delay"
        if any(w in question.lower() for w in ("late", "delay", "why", "taking"))
        else "get_order"
    ), "local"


def answer(question, lookup):
    tool, provider = route(question)
    o = lookup()
    reason = classify(o)
    message = f"Your order is {o['status'].lower().replace('_', ' ')}."
    if o.get("issue"):
        message += {
            "UNREACHABLE": " The rider could not reach you. Confirm availability before the return starts.",
            "ADDRESS_UNCLEAR": " The rider needs a corrected delivery pin.",
            "RETURN_REQUIRED": " The rider must return the order to the restaurant.",
        }[o["issue"]]
    if o.get("payment_status") == "REFUNDED":
        message += f" The rider could not reach you. The restaurant received the return and your full mock payment of {o['refund']['amount']} was refunded."
    if o.get("payment_status") == "REFUND_REVIEW":
        message += " Your payment needs refund review. No refund is confirmed."
    if any(word in question.lower() for word in ("pay", "cash", "cod", "refund", "paid", "amount", "total")):
        payment = {"PAID": "Payment received.", "CASH_DUE": "Cash is due at delivery.",
                   "VOID": "No payment collected.", "PENDING": "Waiting for online payment.",
                   "REFUND_REVIEW": "Payment received.", "REFUNDED": "No balance due."}
        message += f" Order total: {o['total']}. " + payment[o["payment_status"]]
    if o["location"]:
        p = o["location"]
        message += f" Last rider position was {p['lat']:.5f}, {p['lng']:.5f}."
    if o["eta_seconds"] is not None and o["status"] != "DELIVERED":
        message += f" Estimated arrival in {(o['eta_seconds'] + 59) // 60} min."
    if tool == "explain_delay" or reason in (
        "awaiting_payment",
        "awaiting_assignment",
        "rider_signal_lost",
    ):
        message += " " + reason.replace("_", " ").capitalize() + "."
    return dict(
        answer=message,
        order_id=o["id"],
        status=o["status"],
        eta_seconds=o["eta_seconds"],
        delay_reason=reason,
        tool=tool,
        provider=provider,
    )
