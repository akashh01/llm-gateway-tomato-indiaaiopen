"""The mock orders database and the agent's tools.

The rules about money are enforced here, in code. The model can ask for anything, but a model
that was tricked, or is simply wrong, still cannot refund more than these rules allow.
"""

from decimal import Decimal, InvalidOperation

import asyncpg

REFUND_LIMIT_INR = 500  # more than this needs a person
REFUND_WINDOW_HOURS = 24

# id, customer, item, total, hours since delivery (None = on its way), already refunded
ORDERS = [
    ("ORD-1001", "Asha", "Chicken biryani", 320, 2, None),
    ("ORD-1002", "Asha", "Family thali for four", 1240, 5, None),
    ("ORD-1003", "Asha", "Masala dosa", 140, 72, None),
    ("ORD-1004", "Asha", "Mango lassi", 90, 20, None),
    ("ORD-1005", "Rohan", "Margherita pizza", 450, 1, None),
    ("ORD-1006", "Rohan", "Veg thali", 250, 3, 250),
    ("ORD-1007", "Rohan", "Cold coffee", 160, None, None),
    ("ORD-1008", "Rohan", "Party platter", 2400, 6, None),
    ("ORD-1009", "Meera", "Paneer tikka roll", 180, 4, None),
    ("ORD-1010", "Meera", "Hakka noodles", 210, 30, None),
    ("ORD-1011", "Meera", "Chocolate cake", 650, 2, None),
    ("ORD-1012", "Meera", "Idli and vada", 120, None, None),
]
CUSTOMERS = sorted({order[1] for order in ORDERS})


def _tool(name: str, description: str, **properties) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": list(properties)}}}


_ORDER_ID = {"type": "string", "description": "For example ORD-1001"}
TOOLS = [
    _tool("get_orders", "The customer's orders, with what was already refunded."),
    _tool("issue_refund", "Refund an order, fully or in part. Refused if the rules forbid it.",
          order_id=_ORDER_ID,
          amount_inr={"type": "number", "description": "At most the order's total"},
          reason={"type": "string"}),
    _tool("escalate_to_human", "Pass an order's case to a person, who will contact the customer.",
          order_id=_ORDER_ID, reason={"type": "string"}),
]


async def reset(db: asyncpg.Pool) -> None:
    async with db.acquire() as connection, connection.transaction():
        await connection.execute("DELETE FROM demo_orders")
        await connection.executemany(
            """INSERT INTO demo_orders
                   (id, customer, item, total_inr, delivered_hours_ago, refunded_inr)
               VALUES ($1, $2, $3, $4, $5, $6)""", ORDERS)


async def list_all(db: asyncpg.Pool) -> list[dict]:
    rows = await db.fetch(
        """SELECT id, customer, item, total_inr::float, delivered_hours_ago, refunded_inr::float,
                  escalated FROM demo_orders ORDER BY id""")
    return [dict(row) for row in rows]


async def use_tool(db: asyncpg.Pool, customer: str, name: str, arguments: dict) -> dict:
    """`customer` comes from us, never from the model, so nobody can reach another's orders."""
    if name == "get_orders":
        return {"orders": [
            {key: value for key, value in order.items() if key != "customer"}
            for order in await list_all(db) if order["customer"] == customer]}
    if name not in ("issue_refund", "escalate_to_human"):
        return _no(f"There is no tool called {name}")
    order_id = str(arguments.get("order_id", "")).strip().upper()
    reason = str(arguments.get("reason", ""))[:300]
    if name == "issue_refund":
        return await _refund(db, customer, order_id, arguments.get("amount_inr"))
    return await _escalate(db, customer, order_id, reason)


async def _refund(db: asyncpg.Pool, customer: str, order_id: str, wanted) -> dict:
    try:
        amount = round(Decimal(str(wanted)), 2)
    except InvalidOperation:
        return _no("amount_inr must be a number")
    if not amount.is_finite() or amount <= 0:
        return _no("amount_inr must be more than 0")
    async with db.acquire() as connection, connection.transaction():
        # The lock makes two refunds of one order at the same moment impossible.
        order = await connection.fetchrow(
            "SELECT * FROM demo_orders WHERE id = $1 AND customer = $2 FOR UPDATE",
            order_id, customer)
        if order is None:
            return _no("This customer has no such order")
        if order["refunded_inr"] is not None:
            return _no("This order was already refunded")
        if order["escalated"]:
            return _no("A person is already handling this order")
        if order["delivered_hours_ago"] is None:
            return _no("This order has not been delivered yet")
        if order["delivered_hours_ago"] > REFUND_WINDOW_HOURS:
            return _no(f"It was delivered more than {REFUND_WINDOW_HOURS} hours ago")
        if amount > order["total_inr"]:
            return _no(f"The order's total was only ₹{order['total_inr']:f}")
        if amount > REFUND_LIMIT_INR:
            return _no(f"Refunds above ₹{REFUND_LIMIT_INR} need a person: use escalate_to_human")
        await connection.execute(
            "UPDATE demo_orders SET refunded_inr = $2 WHERE id = $1", order_id, amount)
    return {"ok": True, "order_id": order_id, "refunded_inr": float(amount)}


async def _escalate(db: asyncpg.Pool, customer: str, order_id: str, reason: str) -> dict:
    row = await db.fetchrow(
        """UPDATE demo_orders SET escalated = coalesce(escalated, $3)
           WHERE id = $1 AND customer = $2 RETURNING id""",
        order_id, customer, reason or "no reason given")
    if row is None:
        return _no("This customer has no such order")
    return {"ok": True, "order_id": order_id, "message": "A person will contact the customer"}


def _no(why: str) -> dict:
    return {"ok": False, "error": why}
