"""Deterministic per-order price-match checks from live RAG and DB evidence."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import re
from typing import Any, Callable

from src.financial_calculator import money

STOP_WORDS = {
    "a", "an", "and", "are", "back", "bought", "can", "cheaper", "difference", "do",
    "for", "get", "i", "in", "is", "it", "match", "my", "now", "of",
    "on", "price", "recently", "site", "the", "them", "their", "they",
    "this", "to", "twice", "we", "what", "when", "will", "with", "your",
}


def _singular(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def _section_text(chunks: list[dict[str, Any]], section: str) -> str:
    selected = [chunk for chunk in chunks if str(chunk.get("section")) == section]
    selected.sort(key=lambda chunk: int(chunk.get("chunk_index", 0) or 0))
    return "\n".join(dict.fromkeys(str(chunk.get("content") or "") for chunk in selected))


def _format_date(value: date) -> str:
    return f"{value:%A, %B} {value.day}, {value.year}"


def _display_money(value: Decimal) -> str:
    return f"${value:,.2f}"


def build_price_match_answer(
    question: str,
    order_context: dict[str, Any],
    policy_chunks: list[dict[str, Any]],
    fixed_today: date,
    execute_calculation: Callable[[dict[str, Any]], dict[str, str]],
) -> str | None:
    """Check each matching order independently; never net unrelated orders."""
    if not re.search(
        r"\b(price[- ]match|cheaper|price difference|difference back|price went down)\b",
        question,
        re.I,
    ):
        return None

    sections = {str(chunk.get("section")) for chunk in policy_chunks}
    if not {"2.2", "1.3"}.issubset(sections):
        return None
    policy_text = re.sub(r"\s+", " ", _section_text(policy_chunks, "2.2"))
    window_match = re.search(r"\bwithin\s+(\d+)\s+days?\b", policy_text, re.I)
    if not window_match:
        return None
    window_days = int(window_match.group(1))

    question_tokens = {
        _singular(word.lower())
        for word in re.findall(r"[a-z]+", question, flags=re.I)
    } - STOP_WORDS
    if not question_tokens:
        return None

    matched: list[tuple[date, dict[str, Any], dict[str, Any], Decimal]] = []
    for order in order_context.get("orders") or []:
        if str(order.get("status", "")).lower() == "cancelled":
            continue
        try:
            order_date = date.fromisoformat(str(order.get("order_date")))
        except (TypeError, ValueError):
            continue
        for item in order.get("items") or []:
            product_tokens = {
                _singular(word.lower())
                for word in re.findall(
                    r"[a-z]+",
                    f"{item.get('product_name', '')} {item.get('category', '')}",
                    flags=re.I,
                )
            }
            specific_tokens = question_tokens & product_tokens
            if not specific_tokens:
                continue
            # When the question names more than one distinguishing product
            # word (e.g. Fenn and oak), require all of them to avoid mixing in
            # another finish or product with a shared brand/category.
            if len(question_tokens) > 1 and not question_tokens.issubset(product_tokens):
                continue
            try:
                paid_unit = Decimal(str(item["paid_unit_price"]))
                current_unit = Decimal(str(item["current_price"]))
                quantity = int(item["quantity"])
            except (KeyError, TypeError, ValueError):
                continue
            if quantity <= 0:
                continue
            matched.append((order_date, order, item, paid_unit - current_unit))

    if not matched:
        return None
    matched.sort(key=lambda entry: (entry[0], str(entry[1].get("order_id"))), reverse=True)

    rendered_orders: list[str] = []
    eligible_amounts: list[str] = []
    for order_date, order, item, unit_delta in matched:
        try:
            deadline = order_date + timedelta(days=window_days)
        except OverflowError:
            continue
        order_id = str(order.get("order_id") or "the order")
        quantity = int(item["quantity"])
        paid_unit = Decimal(str(item["paid_unit_price"]))
        current_unit = Decimal(str(item["current_price"]))
        eligible = fixed_today <= deadline
        if bool(item.get("clearance")):
            rendered_orders.append(
                f"{order_id}: no price match; the item is marked clearance, which Section 2.2 excludes."
            )
            continue
        if not eligible:
            rendered_orders.append(
                f"{order_id}: no; its {window_days}-day price-match period ended on {_format_date(deadline)} (Sections 2.2 and 1.3)."
            )
            continue
        if unit_delta <= 0:
            rendered_orders.append(
                f"{order_id}: the current unit price is not lower than the paid unit price, so there is no price difference to request (Section 2.2)."
            )
            continue

        unit_result = execute_calculation({
            "operation": "subtract",
            "amounts": [money(paid_unit), money(current_unit)],
            "rate_percent": None,
            "policy_section": None,
        })
        unit_difference = Decimal(unit_result["result"])
        total_result = execute_calculation({
            "operation": "sum",
            "amounts": [money(unit_difference)] * quantity,
            "rate_percent": None,
            "policy_section": None,
        })
        total_difference = Decimal(total_result["result"])
        eligible_amounts.append(money(total_difference))
        rendered_orders.append(
            f"{order_id}: yes, you may request {_display_money(total_difference)} "
            f"({_display_money(paid_unit)} paid - {_display_money(current_unit)} current "
            f"= {_display_money(unit_difference)} per chair × {quantity}), by {_format_date(deadline)} (Sections 2.2 and 1.3)."
        )

    if not rendered_orders:
        return None
    answer = "I checked each matching order separately:\n\n" + "\n\n".join(rendered_orders)
    if eligible_amounts:
        answer += (
            "\n\nSection 2.2 allows each item to be price-matched once. "
            "The order records do not show whether a previous match was used, "
            "so customer care must confirm final eligibility."
        )
    return answer
