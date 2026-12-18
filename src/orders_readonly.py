"""Read-only order context scoped to the trusted active customer."""

from __future__ import annotations

from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import logging
import re
from typing import Any

import psycopg
from langsmith import traceable
from psycopg.rows import dict_row

from src.ferncastle_config import FIXED_TODAY, get_secret

logger = logging.getLogger(__name__)
CUSTOMER_ID_FORMAT = re.compile(r"^C-\d{3}$")
CENT = Decimal("0.01")

ORDERS_QUERY = """
WITH active_customer AS (
    SELECT customer_id, full_name, city, delivery_zone, club_member, club_since
    FROM ferncastle.customers
    WHERE customer_id = %s
), customer_orders AS (
    SELECT o.order_id, o.customer_id, o.order_date, o.status, o.delivery_method,
           o.delivery_slot, o.delivered_date, o.delivery_fee, o.payment_method,
           o.customer_note
    FROM ferncastle.orders AS o
    JOIN active_customer AS c ON c.customer_id = o.customer_id
)
SELECT c.customer_id AS active_customer_id, c.full_name, c.city,
       c.delivery_zone, c.club_member, c.club_since,
       o.order_id, o.order_date, o.status, o.delivery_method,
       o.delivery_slot, o.delivered_date, o.delivery_fee, o.payment_method,
       o.customer_note, oi.line_no, oi.sku, p.name AS product_name,
       p.category, p.made_to_order, p.list_price, p.current_price,
       oi.quantity, oi.unit_price, oi.clearance, oi.assembly_fee
FROM active_customer AS c
LEFT JOIN customer_orders AS o ON o.customer_id = c.customer_id
LEFT JOIN ferncastle.order_items AS oi ON oi.order_id = o.order_id
LEFT JOIN ferncastle.products AS p ON p.sku = oi.sku
ORDER BY o.order_date DESC, o.order_id, oi.line_no
"""


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (date, datetime)):
        return value.date().isoformat() if isinstance(value, datetime) else value.isoformat()
    return str(value)


def _money(value: Decimal) -> str:
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def _days_from_today(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        value = value.date()
    elif isinstance(value, str):
        value = date.fromisoformat(value)
    return (FIXED_TODAY - value).days


def _customer_context(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "customer_id": row["active_customer_id"],
        "full_name": row["full_name"],
        "city": row["city"],
        "delivery_zone": row["delivery_zone"],
        "club_member": bool(row["club_member"]),
        "club_since": _iso(row["club_since"]),
    }


@traceable(name="Read-only scoped customer orders", run_type="tool")
def get_customer_orders(current_customer_id: str) -> dict[str, Any]:
    """Return the active customer's profile and orders, with exact money facts.

    The identifier must come from trusted application context. Both the SQL
    predicate and transaction-local RLS setting use that identifier; no order
    lookup is ever performed from a model-provided order/customer ID.
    """
    if not CUSTOMER_ID_FORMAT.fullmatch(current_customer_id or ""):
        raise ValueError("A valid application-provided customer ID is required.")

    database_url = get_secret("SUPABASE_DB_URI")
    customer: dict[str, Any] | None = None
    grouped: OrderedDict[str, dict[str, Any]] = OrderedDict()

    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(
                "SELECT set_config('app.current_customer_id', %s, true)",
                (current_customer_id,),
            )
            cursor.execute(ORDERS_QUERY, (current_customer_id,))
            rows = cursor.fetchall()

    for row in rows:
        if row["active_customer_id"] != current_customer_id:
            raise RuntimeError("Database customer-scope invariant failed.")
        if customer is None:
            customer = _customer_context(row)

        # A valid customer with no orders still appears once through the LEFT JOIN.
        if row["order_id"] is None:
            continue

        order_id = row["order_id"]
        if order_id not in grouped:
            grouped[order_id] = {
                "order_id": order_id,
                "order_date": _iso(row["order_date"]),
                "order_age_days_as_of_fixed_today": _days_from_today(row["order_date"]),
                "status": row["status"],
                "delivery_method": row["delivery_method"],
                "delivery_slot": _iso(row["delivery_slot"]),
                "days_until_delivery_as_of_fixed_today": (
                    -_days_from_today(row["delivery_slot"])
                    if row["delivery_slot"] is not None
                    else None
                ),
                "delivered_date": _iso(row["delivered_date"]),
                "days_since_delivery_as_of_fixed_today": _days_from_today(row["delivered_date"]),
                "delivery_fee": Decimal(row["delivery_fee"]),
                "payment_method": row["payment_method"],
                "customer_note": row["customer_note"],
                "items": [],
            }

        if row["sku"] is None:
            continue

        quantity = int(row["quantity"])
        paid_unit_price = Decimal(row["unit_price"])
        list_price = Decimal(row["list_price"])
        current_price = Decimal(row["current_price"])
        assembly_fee = Decimal(row["assembly_fee"])
        paid_line_total = paid_unit_price * quantity
        current_line_total = current_price * quantity
        paid_minus_current = paid_line_total - current_line_total
        item = {
            "line_no": row["line_no"],
            "sku": row["sku"],
            "product_name": row["product_name"],
            "category": row["category"],
            "made_to_order": bool(row["made_to_order"]),
            "quantity": quantity,
            "unit_price": _money(paid_unit_price),
            "paid_unit_price": _money(paid_unit_price),
            "list_price_at_sale": _money(list_price),
            "current_price": _money(current_price),
            "current_list_price": _money(current_price),
            "paid_line_total": _money(paid_line_total),
            "current_line_total": _money(current_line_total),
            "current_price_difference_per_unit": _money(paid_unit_price - current_price),
            "current_price_difference_for_quantity": _money(paid_minus_current),
            "paid_minus_current_for_quantity": _money(paid_minus_current),
            "price_reduction_if_policy_eligible": _money(max(paid_minus_current, Decimal("0"))),
            "clearance": bool(row["clearance"]),
            # The seed schema stores assembly_fee as the total fee for the line.
            "assembly_fee_for_line": _money(assembly_fee),
        }
        grouped[order_id]["items"].append(item)

    orders = list(grouped.values())
    for order in orders:
        items = order["items"]
        order["items_subtotal"] = _money(
            sum((Decimal(item["paid_line_total"]) for item in items), Decimal("0"))
        )
        order["current_items_subtotal"] = _money(
            sum((Decimal(item["current_line_total"]) for item in items), Decimal("0"))
        )
        order["paid_minus_current_for_items"] = _money(
            Decimal(order["items_subtotal"]) - Decimal(order["current_items_subtotal"])
        )
        order["assembly_total"] = _money(
            sum((Decimal(item["assembly_fee_for_line"]) for item in items), Decimal("0"))
        )
        order["delivery_fee"] = _money(order["delivery_fee"])
        order["order_total_including_recorded_fees"] = _money(
            Decimal(order["items_subtotal"])
            + Decimal(order["assembly_total"])
            + Decimal(order["delivery_fee"])
        )

    logger.info(
        "db_read schema=ferncastle tables=customers,orders,order_items,products "
        "customer_scoped=true read_only=true customers=%d orders=%d order_items=%d",
        int(customer is not None),
        len(orders),
        sum(len(order["items"]) for order in orders),
    )
    return {"customer": customer, "orders": orders}
