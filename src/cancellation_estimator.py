"""Deterministic cancellation estimates parsed from live policy and scoped rows."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import math
import re
from typing import Any, Callable

from src.financial_calculator import money

CANCELLATION_ESTIMATOR_VERSION = 1


def _section_text(chunks: list[dict[str, Any]], section: str) -> str:
    selected = [chunk for chunk in chunks if str(chunk.get("section")) == section]
    selected.sort(key=lambda chunk: int(chunk.get("chunk_index", 0) or 0))
    return "\n".join(dict.fromkeys(str(chunk.get("content") or "") for chunk in selected))


def _format_date(value: date) -> str:
    return f"{value:%A, %B} {value.day}, {value.year}"


def _free_window_days(policy_text: str) -> int | None:
    """Read the free-cancellation window duration from the retrieved section."""
    text = re.sub(r"\s+", " ", policy_text.lower())
    words = {
        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
        "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
        "twelve": 12, "twenty-four": 24,
    }
    # Match a duration only when the nearby sentence refers to free cancellation.
    for match in re.finditer(
        r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten|twelve|twenty-four)\s*(hours?|days?)\b",
        text,
    ):
        context = text[max(0, match.start() - 120): min(len(text), match.end() + 120)]
        if not re.search(r"free|without (?:a )?penalty|no (?:cancellation )?fee", context):
            continue
        amount = int(match.group(1)) if match.group(1).isdigit() else words[match.group(1)]
        unit = match.group(2)
        return max(1, math.ceil(amount / 24)) if unit.startswith("hour") else amount
    return None


def _deposit_rate(policy_text: str) -> Decimal | None:
    text = re.sub(r"\s+", " ", policy_text.lower())
    for match in re.finditer(r"\b(\d+(?:\.\d+)?)\s*%", text):
        context = text[max(0, match.start() - 120): min(len(text), match.end() + 120)]
        if re.search(r"deposit|made.to.order", context):
            return Decimal(match.group(1))
    return None


def build_cancellation_answer(
    question: str,
    order_context: dict[str, Any],
    policy_chunks: list[dict[str, Any]],
    fixed_today: date,
    execute_calculation: Callable[[dict[str, Any]], dict[str, str]],
) -> str | None:
    """Estimate the outcome for one unambiguous active order; never cancel it."""
    if not re.search(r"\b(cancel|cancellation|cancelling|canceled|cancelled)\b", question, re.I):
        return None
    if not any(str(chunk.get("section")) == "8.2" for chunk in policy_chunks):
        return None

    policy = _section_text(policy_chunks, "8.2")
    free_days = _free_window_days(policy)
    deposit_rate = _deposit_rate(policy)
    if free_days is None or deposit_rate is None:
        return None

    active_orders = [
        order for order in (order_context.get("orders") or [])
        if str(order.get("status", "")).lower() not in {"delivered", "cancelled", "canceled"}
        and order.get("order_date")
        and order.get("items")
    ]
    if len(active_orders) != 1:
        return None

    order = active_orders[0]
    try:
        order_date = date.fromisoformat(str(order["order_date"]))
        order_total = Decimal(str(order["order_total_including_recorded_fees"]))
    except (KeyError, ValueError, ArithmeticError):
        return None

    made_to_order_items = [
        item for item in order.get("items") or []
        if item.get("made_to_order")
    ]
    if not made_to_order_items:
        return None

    free_until = order_date + timedelta(days=free_days)
    if fixed_today <= free_until:
        deposit = Decimal("0.00")
        refund = order_total
        free_text = f"The policy's free-cancellation period lasts through {_format_date(free_until)} (Section 8.2)."
    else:
        deposits: list[Decimal] = []
        deposit_details: list[tuple[str, Decimal, Decimal, Decimal]] = []
        for item in made_to_order_items:
            try:
                base = money(Decimal(str(item["paid_line_total"])))
                result = execute_calculation({
                    "operation": "percent_of",
                    "amounts": [base],
                    "rate_percent": str(deposit_rate),
                    "policy_section": "8.2",
                })
                retained = Decimal(result["result"])
                balance_result = execute_calculation({
                    "operation": "subtract",
                    "amounts": [base, money(retained)],
                    "rate_percent": None,
                    "policy_section": None,
                })
                deposits.append(retained)
                deposit_details.append((
                    str(item.get("product_name") or "made-to-order item"),
                    Decimal(base), retained, Decimal(balance_result["result"]),
                ))
            except (KeyError, ValueError, ArithmeticError):
                return None

        deposit = sum(deposits, Decimal("0.00"))
        if len(deposits) > 1:
            try:
                summed = execute_calculation({
                    "operation": "sum",
                    "amounts": [money(value) for value in deposits],
                    "rate_percent": None,
                    "policy_section": None,
                })
                deposit = Decimal(summed["result"])
            except (KeyError, ValueError, ArithmeticError):
                return None
        try:
            refund_result = execute_calculation({
                "operation": "subtract",
                "amounts": [money(order_total), money(deposit)],
                "rate_percent": None,
                "policy_section": None,
            })
            refund = Decimal(refund_result["result"])
        except (KeyError, ValueError, ArithmeticError):
            return None
        free_text = f"The free-cancellation period ended on {_format_date(free_until)}."

    order_id = str(order.get("order_id") or "")
    mto_names = ", ".join(str(item.get("product_name") or "made-to-order item") for item in made_to_order_items)
    if fixed_today > free_until:
        deposit_summary = "; ".join(
            f"{deposit_rate.normalize()}% deposit retained: {_display_money(retained)} ({_display_money(price)} × {deposit_rate.normalize()}%); {_display_money(balance)} of {name} returned"
            for name, price, retained, balance in deposit_details
        )
    else:
        deposit_summary = f"no deposit retained during the free period; made-to-order item(s): {mto_names}"
    answer = [
        f"For order {order_id}, {free_text}",
        f"It can still be cancelled. Under Section 8.2, {deposit_summary}.",
    ]
    other_items = [item for item in (order.get("items") or []) if not item.get("made_to_order")]
    if other_items:
        other_summary = "; ".join(
            f"{item.get('product_name') or 'other item'} ({_display_money(Decimal(str(item['paid_line_total'])))})"
            for item in other_items
        )
        answer.append(f"The other items, {other_summary}, are included in full in the refund.")
    delivery_fee = Decimal(str(order.get("delivery_fee") or "0.00"))
    if delivery_fee:
        answer.append(f"The recorded delivery fee of {_display_money(delivery_fee)} is included in full.")
    answer.append(
        f"The recorded total paid was {_display_money(order_total)}; the estimated refund is {_display_money(refund)}. This is an estimate only and does not cancel the order."
    )
    return "\n\n".join(answer)


def _display_money(value: Decimal) -> str:
    return f"${value:,.2f}"
