"""Fixed, parameterized, read-only order lookup scoped to the app identity."""

from __future__ import annotations

from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import logging
import re
from typing import Any

import psycopg
from psycopg.rows import dict_row

from src.ferncastle_config import FIXED_TODAY, get_secret

logger = logging.getLogger(__name__)
CUSTOMER_ID_FORMAT = re.compile(r"^C-\d{3}$")

ORDERS_QUERY = """
WITH customer_orders AS (
    SELECT order_id, customer_id, order_date, status, delivery_method,
           delivery_slot, delivered_date, delivery_fee, payment_method,
           customer_note
    FROM ferncastle.orders
    WHERE customer_id = %s
)
SELECT o.order_id, o.order_date, o.status, o.delivery_method,
       o.delivery_slot, o.delivered_date, o.delivery_fee,
       o.payment_method, o.customer_note,
       oi.line_no, oi.sku, p.name AS product_name, p.category,
       p.made_to_order, p.current_price, oi.quantity, oi.unit_price,
       oi.clearance, oi.assembly_fee
FROM customer_orders AS o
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
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _days_from_today(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        value = value.date()
    elif isinstance(value, str):
        value = date.fromisoformat(value)
    return (FIXED_TODAY - value).days


def get_customer_orders(current_customer_id: str) -> list[dict[str, Any]]:
    """Read a customer's complete order history in a read-only transaction.

    `current_customer_id` must be supplied by trusted application context, never
    by the model. The connection role should be ferncastle_readonly and use the
    matching RLS policies in supabase/ferncastle_readonly.sql.
    """
    if not CUSTOMER_ID_FORMAT.fullmatch(current_customer_id or ""):
        raise ValueError("A valid application-provided customer ID is required.")

    database_url = get_secret("SUPABASE_READONLY_DB_URL")
    grouped: OrderedDict[str, dict[str, Any]] = OrderedDict()
    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(
                "SELECT set_config('app.current_customer_id', %s, true)",
                (current_customer_id,),
            )
            cursor.execute(ORDERS_QUERY, (current_customer_id,))
            for row in cursor.fetchall():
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
                        "delivery_fee": _money(Decimal(row["delivery_fee"])),
                        "payment_method": row["payment_method"],
                        "customer_note": row["customer_note"],
                        "items": [],
                    }
                if row["sku"] is not None:
                    quantity = int(row["quantity"])
                    paid_unit_price = Decimal(row["unit_price"])
                    current_price = Decimal(row["current_price"])
                    assembly_fee = Decimal(row["assembly_fee"])
                    grouped[order_id]["items"].append(
                        {
                            "line_no": row["line_no"],
                            "sku": row["sku"],
                            "product_name": row["product_name"],
                            "category": row["category"],
                            "made_to_order": row["made_to_order"],
                            "quantity": quantity,
                            "paid_unit_price": _money(paid_unit_price),
                            "current_list_price": _money(current_price),
                            "current_price_difference_per_unit": _money(paid_unit_price - current_price),
                            "current_price_difference_for_quantity": _money(
                                (paid_unit_price - current_price) * quantity
                            ),
                            "clearance": row["clearance"],
                            "assembly_fee_for_line": _money(assembly_fee),
                        }
                    )

    orders = list(grouped.values())
    for order in orders:
        items = order["items"]
        order["items_subtotal"] = _money(
            sum(
                (Decimal(item["paid_unit_price"]) * item["quantity"] for item in items),
                Decimal("0"),
            )
        )
        order["assembly_total"] = _money(
            sum(
                (Decimal(item["assembly_fee_for_line"]) for item in items),
                Decimal("0"),
            )
        )
        order["order_total_including_recorded_fees"] = _money(
            Decimal(order["items_subtotal"])
            + Decimal(order["assembly_total"])
            + Decimal(order["delivery_fee"])
        )

    # The log confirms the scope and read-only transaction without emitting rows.
    logger.info(
        "db_read schema=ferncastle tables=orders,order_items,products customer_scoped=true read_only=true rows=%d",
        len(orders),
    )
    return orders
