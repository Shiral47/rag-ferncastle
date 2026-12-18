"""Policy-grounded deterministic return estimates from live RAG/DB evidence."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import re
import unicodedata
from typing import Any, Callable

from src.financial_calculator import money


def _section_text(chunks: list[dict[str, Any]], section: str) -> str:
    selected = [chunk for chunk in chunks if str(chunk.get("section")) == section]
    selected.sort(key=lambda chunk: int(chunk.get("chunk_index", 0) or 0))
    return "\n".join(dict.fromkeys(str(chunk.get("content") or "") for chunk in selected))


def _singular(token: str) -> str:
    return token[:-1] if len(token) > 3 and token.endswith("s") else token


def _ascii_words(value: str) -> set[str]:
    normalized = unicodedata.normalize("NFKD", value)
    normalized = normalized.encode("ascii", "ignore").decode("ascii").lower()
    return {_singular(word) for word in re.findall(r"[a-z]+", normalized)}


def _return_window(section_text: str, product_category: str) -> tuple[int, str, Decimal | None] | None:
    category_words = _ascii_words(product_category)
    if not category_words:
        return None

    text = unicodedata.normalize("NFKD", section_text)
    text = text.encode("ascii", "ignore").decode("ascii")
    heading_pattern = re.compile(
        r"\b(Sofas and armchairs|Outdoor furniture|Rugs and decor|"
        r"Mattresses|Storage|Lighting|Beds|Tables|Chairs)\b",
        re.I,
    )
    headings = list(heading_pattern.finditer(text))
    for index, heading in enumerate(headings):
        heading_words = _ascii_words(heading.group(1))
        if not category_words.intersection(heading_words):
            continue
        row_end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        row = text[heading.end():row_end]
        duration = re.search(r"\b(\d+)\s*(days?|nights?)\b", row, re.I)
        if not duration:
            continue
        rate = re.search(r"\b(\d+(?:\.\d+)?)\s*%", row)
        return (
            int(duration.group(1)),
            duration.group(2).lower(),
            Decimal(rate.group(1)) if rate else None,
        )
    return None


def _build_whole_order_return_answer(
    order_context: dict[str, Any],
    policy_chunks: list[dict[str, Any]],
    fixed_today: date,
    execute_calculation: Callable[[dict[str, Any]], dict[str, str]],
) -> str | None:
    """Estimate returns across the latest delivered order, item by item."""
    sections = {str(chunk.get("section")) for chunk in policy_chunks}
    if not {"1.3", "5.1", "5.2", "5.4"}.issubset(sections):
        return None
    orders = list(order_context.get("orders") or [])
    if not orders:
        return None
    order = max(orders, key=lambda item: str(item.get("order_date") or ""))
    if str(order.get("status", "")).lower() != "delivered" or not order.get("delivered_date"):
        return None

    section_5_1 = _section_text(policy_chunks, "5.1")
    section_5_2 = re.sub(r"\s+", " ", _section_text(policy_chunks, "5.2"))
    section_5_4 = re.sub(r"\s+", " ", _section_text(policy_chunks, "5.4"))
    final_sale_supported = bool(
        re.search(r"clearance items?.{0,100}final sale", section_5_2, re.I)
        and re.search(r"cannot be returned.{0,100}change of mind", section_5_2, re.I)
    )
    if not final_sale_supported:
        return None

    try:
        delivered_date = date.fromisoformat(str(order["delivered_date"]))
        delivery_fee = Decimal(str(order["delivery_fee"]))
    except (KeyError, ValueError, ArithmeticError):
        return None
    customer = order_context.get("customer") or {}
    if not isinstance(customer, dict) or not isinstance(customer.get("club_member"), bool):
        return None
    is_club_member = customer["club_member"]
    waiver_supported = bool(
        re.search(r"restocking fee.{0,180}unless you are a Ferncastle Club member", section_5_4, re.I)
    )
    if not waiver_supported:
        return None

    returnable: list[tuple[dict[str, Any], tuple[int, str, Decimal | None], date]] = []
    excluded: list[dict[str, Any]] = []
    expired: list[dict[str, Any]] = []
    for item in order.get("items") or []:
        if item.get("clearance") or item.get("made_to_order"):
            excluded.append(item)
            continue
        window = _return_window(section_5_1, str(item.get("category") or ""))
        if window is None or window[1] != "days":
            return None
        deadline = delivered_date + timedelta(days=window[0])
        if fixed_today > deadline:
            expired.append(item)
            continue
        returnable.append((item, window, deadline))
    if not returnable:
        return None

    item_prices: list[Decimal] = []
    restocking_fees: list[Decimal] = []
    details: list[str] = []
    for item, window, deadline in returnable:
        try:
            item_price = Decimal(str(item["paid_line_total"]))
        except (KeyError, ArithmeticError):
            return None
        item_prices.append(item_price)
        rate = window[2]
        fee_text = "no restocking fee"
        if rate is not None and rate > 0 and not is_club_member:
            fee_result = execute_calculation({
                "operation": "percent_of",
                "amounts": [money(item_price)],
                "rate_percent": str(rate),
                "policy_section": "5.1",
            })
            fee = Decimal(fee_result["result"])
            restocking_fees.append(fee)
            fee_text = f"{rate.normalize()}% restocking fee {_display_money(fee)}"
        elif rate is not None and rate > 0:
            fee_text = f"{rate.normalize()}% restocking fee waived for Club members"
        details.append(
            f"{item.get('product_name') or 'Item'}: {_display_money(item_price)}, {fee_text}, "
            f"return request by {_format_date(deadline)}"
        )

    if len(item_prices) > 1:
        eligible_subtotal = Decimal(execute_calculation({
            "operation": "sum",
            "amounts": [money(value) for value in item_prices],
            "rate_percent": None,
            "policy_section": None,
        })["result"])
    else:
        eligible_subtotal = item_prices[0]
    restocking_total = Decimal("0.00")
    if len(restocking_fees) == 1:
        restocking_total = restocking_fees[0]
    elif len(restocking_fees) > 1:
        restocking_total = Decimal(execute_calculation({
            "operation": "sum",
            "amounts": [money(value) for value in restocking_fees],
            "rate_percent": None,
            "policy_section": None,
        })["result"])

    method = str(order.get("delivery_method") or "").replace("_", "-").lower()
    white_glove = "white-glove" in method
    pickup_fee = _policy_fee(section_5_4, r"pickup fee")
    if white_glove and pickup_fee is None:
        return None
    applicable_pickup = pickup_fee if white_glove else Decimal("0.00")
    deductions = [money(eligible_subtotal)]
    if restocking_total:
        deductions.append(money(restocking_total))
    if applicable_pickup:
        deductions.append(money(applicable_pickup))
    if len(deductions) > 1:
        refund = Decimal(execute_calculation({
            "operation": "subtract",
            "amounts": deductions,
            "rate_percent": None,
            "policy_section": None,
        })["result"])
    else:
        refund = eligible_subtotal

    if not re.search(r"original delivery fee.{0,100}not refunded", section_5_4, re.I):
        return None
    deadline = max(item[2] for item in returnable)
    lines = [
        f"For your latest order {order.get('order_id')}, the eligible items are: "
        + "; ".join(details) + f" (Sections 1.3 and 5.1).",
    ]
    if excluded:
        excluded_names = ", ".join(
            str(item.get("product_name") or "item") for item in excluded
        )
        lines.append(
            f"{excluded_names} is excluded because clearance and made-to-order items are final sale "
            "for a change of mind (Section 5.2)."
        )
    if expired:
        lines.append(
            "Some other items are outside their return window and are not included in this estimate."
        )
    if white_glove:
        lines.append(
            f"One white-glove pickup fee of {_display_money(applicable_pickup)} applies to this pickup, "
            f"regardless of the number of items (Section 5.4)."
        )
    lines.append(
        f"The original delivery fee of {_display_money(delivery_fee)} is not refundable and is not "
        "included in the item refund calculation (Section 5.4)."
    )
    lines.append(
        f"Based on eligible item prices totaling {_display_money(eligible_subtotal)}, the estimated "
        f"refund is {_display_money(refund)} after restocking fees and pickup (Section 5.4). "
        f"Please contact customer care to request the return by {_format_date(deadline)}."
    )
    return "\n\n".join(lines)


def _policy_fee(text: str, phrase: str) -> Decimal | None:
    match = re.search(
        phrase + r"\s*(?:of\s*)?\$\s*([\d,]+(?:\.\d{1,2})?)",
        text,
        re.I,
    )
    return Decimal(match.group(1).replace(",", "")) if match else None


def _format_date(value: date) -> str:
    return f"{value:%A, %B} {value.day}, {value.year}"


def _display_money(value: Decimal) -> str:
    return f"${value:,.2f}"


def build_return_answer(
    question: str,
    order_context: dict[str, Any],
    policy_chunks: list[dict[str, Any]],
    fixed_today: date,
    execute_calculation: Callable[[dict[str, Any]], dict[str, str]],
) -> str | None:
    """Return a complete answer for an unambiguous day-window return request.

    Every deadline, fee, rate, and waiver is parsed from the retrieved policy.
    Prices, delivery facts, Club status, and delivery method come from the active
    customer's scoped database rows. Unknown or incomplete evidence falls back
    to the regular answer path.
    """
    if not re.search(r"\b(return|returning|restock|pickup fee)\b", question, re.I):
        return None

    sections = {str(chunk.get("section")) for chunk in policy_chunks}
    if not {"5.1", "5.4"}.issubset(sections):
        return None

    if re.search(r"\b(everything|all (?:items|of it)|entire order|last order|most recent order)\b", question, re.I):
        return _build_whole_order_return_answer(
            order_context, policy_chunks, fixed_today, execute_calculation
        )

    return_policy = _section_text(policy_chunks, "5.1")
    fee_policy = _section_text(policy_chunks, "5.4")
    terms = re.sub(r"\s+", " ", fee_policy)
    if not re.search(r"original delivery fee.{0,100}not refunded", terms, re.I):
        return None
    pickup_fee = _policy_fee(terms, r"pickup fee")
    if pickup_fee is None:
        return None
    waiver_supported = bool(
        re.search(
            r"restocking fee.{0,140}unless.{0,80}Ferncastle Club member",
            terms,
            re.I,
        )
    )

    customer = order_context.get("customer") or {}
    if not isinstance(customer, dict) or not isinstance(customer.get("club_member"), bool):
        return None
    is_club_member = bool(customer.get("club_member"))
    matches: list[tuple[dict[str, Any], dict[str, Any], tuple[int, str, Decimal | None]]] = []
    for order in order_context.get("orders") or []:
        delivered = order.get("delivered_date")
        if not delivered or str(order.get("status", "")).lower() != "delivered":
            continue
        method = str(order.get("delivery_method") or "").replace("_", "-").lower()
        for item in order.get("items") or []:
            if item.get("clearance") or item.get("made_to_order"):
                continue
            product_words = {
                _singular(word.lower())
                for word in re.findall(
                    r"[a-z]+",
                    f"{item.get('product_name', '')} {item.get('category', '')}",
                    flags=re.I,
                )
            }
            query_words = {
                _singular(word.lower())
                for word in re.findall(r"[a-z]+", question, flags=re.I)
            }
            if not product_words.intersection(query_words):
                continue
            item_terms = _return_window(return_policy, str(item.get("category") or ""))
            if not item_terms or item_terms[1] != "days":
                continue
            if "white-glove" in method and "white-glove delivery" not in terms.lower():
                continue
            matches.append((order, item, item_terms))

    # Avoid guessing when the customer's words match multiple order lines.
    if len(matches) != 1:
        return None

    order, item, (window_length, _unit, restock_rate) = matches[0]
    try:
        delivered_date = date.fromisoformat(str(order["delivered_date"]))
        item_price = Decimal(str(item["paid_line_total"]))
        original_delivery = Decimal(str(order["delivery_fee"]))
    except (KeyError, ValueError, ArithmeticError):
        return None

    deadline = delivered_date + timedelta(days=window_length)
    eligible_by_date = fixed_today <= deadline
    if not eligible_by_date:
        return None

    standard_restock = Decimal("0.00")
    if restock_rate is not None:
        fee_result = execute_calculation({
            "operation": "percent_of",
            "amounts": [money(item_price)],
            "rate_percent": str(restock_rate),
            "policy_section": "5.1",
        })
        standard_restock = Decimal(fee_result["result"])
    restock_applies = not (is_club_member and waiver_supported)
    deduction_values = [money(item_price)]
    if restock_applies and standard_restock:
        deduction_values.append(money(standard_restock))
    white_glove = "white-glove" in str(order.get("delivery_method") or "").replace("_", "-").lower()
    applicable_pickup = pickup_fee if white_glove else Decimal("0.00")
    if applicable_pickup:
        deduction_values.append(money(applicable_pickup))
    if len(deduction_values) > 1:
        refund_result = execute_calculation({
            "operation": "subtract",
            "amounts": deduction_values,
            "rate_percent": None,
            "policy_section": None,
        })
        refund = Decimal(refund_result["result"])
    else:
        refund = item_price

    item_name = str(item.get("product_name") or "the item")
    section_5_1_citation = "(Section 5.1)"
    section_5_4_citation = "(Section 5.4)"
    date_citation = (
        "(Sections 5.1 and 1.3)" if "1.3" in sections else section_5_1_citation
    )
    answer_lines = [
        f"Yes. Based on the delivery date, your {item_name} can be returned until {_format_date(deadline)} {date_citation}.",
        f"The item price paid was {_display_money(item_price)}.",
    ]
    if restock_rate is not None:
        rate_text = format(restock_rate.normalize(), "f")
        standard_text = f"The standard restocking fee is {rate_text}% ({_display_money(standard_restock)})."
        if waiver_supported:
            if restock_applies:
                standard_text += f" It is waived for Ferncastle Club members; your profile is not a Club member, so it applies to this estimate {section_5_4_citation}."
            else:
                standard_text += f" It is waived for you as a Ferncastle Club member {section_5_4_citation}."
        else:
            standard_text += f" {section_5_1_citation}"
        answer_lines.append(standard_text)
    if white_glove:
        answer_lines.append(
            f"The white-glove pickup fee is {_display_money(pickup_fee)} per pickup {section_5_4_citation}."
        )
    if re.search(r"original delivery fee.{0,100}not refunded", terms, re.I):
        answer_lines.append(
            f"The original delivery fee of {_display_money(original_delivery)} is non-refundable and is not deducted again from the item-refund estimate {section_5_4_citation}."
        )
    answer_lines.append(
        f"Your estimated refund is {_display_money(refund)}"
        + (f" ({_display_money(item_price)} - {_display_money(standard_restock)} - {_display_money(applicable_pickup)})." if restock_applies and standard_restock else f" ({_display_money(item_price)} - {_display_money(applicable_pickup)}).")
    )
    answer_lines.append("Contact customer care before the return window closes to request the return; this estimate does not initiate one.")
    condition_policy = _section_text(policy_chunks, "5.3")
    if re.search(r"complete and in the condition in which they were delivered", condition_policy, re.I):
        answer_lines.append("The estimate assumes the item is complete and in the condition in which it was delivered (Section 5.3).")
    return "\n\n".join(answer_lines)
