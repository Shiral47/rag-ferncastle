"""Deterministic Decimal arithmetic constrained to live DB/RAG values."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from typing import Any, Callable

CENT = Decimal("0.01")
MONEY_FIELDS = {
    "unit_price",
    "paid_unit_price",
    "list_price_at_sale",
    "current_price",
    "current_list_price",
    "paid_line_total",
    "current_line_total",
    "paid_minus_current_for_quantity",
    "price_reduction_if_policy_eligible",
    "assembly_fee_for_line",
    "delivery_fee",
    "items_subtotal",
    "current_items_subtotal",
    "paid_minus_current_for_items",
    "assembly_total",
    "order_total_including_recorded_fees",
}
NUMBER_RE = re.compile(r"^-?\d+(?:\.\d{1,2})?$")
RATE_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*%")
POLICY_MONEY_RE = re.compile(r"\$\s*([\d,]+(?:\.\d{1,2})?)")


def money(value: Decimal) -> str:
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def _decimal(value: Any) -> Decimal:
    text = str(value).strip()
    if not NUMBER_RE.fullmatch(text):
        raise ValueError("Calculator inputs must be plain decimal numbers.")
    try:
        parsed = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("Calculator input is not a valid decimal.") from exc
    if not parsed.is_finite():
        raise ValueError("Calculator input must be finite.")
    return parsed


def _canonical(value: Decimal) -> str:
    return money(value)


def create_financial_calculator(
    order_context: dict[str, Any],
    policy_chunks: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, str]], Callable[[dict[str, Any]], dict[str, str]]]:
    """Build a math-only tool using amounts from active-customer rows and RAG.

    This helper contains no policy rates or eligibility rules. A percentage is
    accepted only if it appears in a retrieved policy chunk, and a percentage
    base must match a precomputed amount from the authorized DB context.
    """
    allowed_amounts: set[str] = set()
    for order in order_context.get("orders", []):
        for key in MONEY_FIELDS:
            if key in order:
                allowed_amounts.add(_canonical(_decimal(order[key])))
        for item in order.get("items", []):
            for key in MONEY_FIELDS:
                if key in item:
                    allowed_amounts.add(_canonical(_decimal(item[key])))

    policy_rates: dict[str, set[str]] = {}
    policy_amounts: set[str] = set()
    for chunk in policy_chunks:
        section = str(chunk.get("section", ""))
        content = str(chunk.get("content", ""))
        policy_rates.setdefault(section, set()).update(
            _canonical(Decimal(rate)) for rate in RATE_RE.findall(content)
        )
        policy_amounts.update(
            _canonical(_decimal(value.replace(",", "")))
            for value in POLICY_MONEY_RE.findall(content)
        )

    calculation_trace: list[dict[str, str]] = []
    prior_results: set[str] = set()

    def execute(arguments: dict[str, Any]) -> dict[str, str]:
        operation = arguments.get("operation")
        raw_amounts = arguments.get("amounts")
        rate_percent = arguments.get("rate_percent")
        policy_section = arguments.get("policy_section")
        if operation not in {"percent_of", "sum", "subtract"}:
            raise ValueError("Unsupported calculation operation.")
        if not isinstance(raw_amounts, list) or not raw_amounts:
            raise ValueError("At least one amount is required.")

        values = [_decimal(value) for value in raw_amounts]
        accepted_amounts = allowed_amounts | policy_amounts | prior_results
        if any(_canonical(value) not in accepted_amounts for value in values):
            raise ValueError("An amount was not present in authorized order or policy facts.")

        if operation == "percent_of":
            if len(values) != 1 or rate_percent is None or policy_section is None:
                raise ValueError("Percentage calculations need one base, rate, and policy section.")
            rate_value = _decimal(rate_percent).quantize(CENT, rounding=ROUND_HALF_UP)
            rate = _canonical(rate_value)
            if rate not in policy_rates.get(str(policy_section), set()):
                raise ValueError("That rate is not present in the cited retrieved section.")
            result = (values[0] * rate_value / Decimal("100")).quantize(
                CENT, rounding=ROUND_HALF_UP
            )
        elif operation == "sum":
            if len(values) < 2 or rate_percent is not None or policy_section is not None:
                raise ValueError("Sum needs multiple authorized amounts and no policy rate.")
            result = sum(values, Decimal("0")).quantize(CENT, rounding=ROUND_HALF_UP)
        else:
            if len(values) < 2 or rate_percent is not None or policy_section is not None:
                raise ValueError("Subtraction needs multiple authorized amounts and no policy rate.")
            result = values[0]
            for value in values[1:]:
                result -= value
            result = result.quantize(CENT, rounding=ROUND_HALF_UP)

        result_text = money(result)
        prior_results.add(result_text)
        trace = {
            "operation": operation,
            "amounts": ", ".join(money(value) for value in values),
            "result": result_text,
        }
        if operation == "percent_of":
            trace["rate_percent"] = _canonical(rate_value)
            trace["policy_section"] = str(policy_section)
        calculation_trace.append(trace)
        return {"result": result_text, "currency": "USD"}

    tool = {
        "type": "function",
        "function": {
            "name": "calculate_financial_amount",
            "description": (
                "Perform exact USD arithmetic. Use only numeric values in the active customer's "
                "order facts or retrieved policy. For percentages, cite the retrieved policy "
                "section and use a rate shown in that section. Never infer or invent inputs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {
                        "type": "string",
                        "enum": ["percent_of", "sum", "subtract"],
                    },
                    "amounts": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                    "rate_percent": {"type": ["string", "null"]},
                    "policy_section": {"type": ["string", "null"]},
                },
                "required": ["operation", "amounts", "rate_percent", "policy_section"],
                "additionalProperties": False,
            },
        },
    }
    return tool, calculation_trace, execute


def allowed_money_values(
    order_context: dict[str, Any],
    policy_chunks: list[dict[str, Any]],
    calculation_trace: list[dict[str, str]],
) -> set[str]:
    """Values the answer may state as USD without generating new arithmetic."""
    allowed: set[str] = set()
    for order in order_context.get("orders", []):
        for key in MONEY_FIELDS:
            if key in order:
                allowed.add(_canonical(_decimal(order[key])))
        for item in order.get("items", []):
            for key in MONEY_FIELDS:
                if key in item:
                    allowed.add(_canonical(_decimal(item[key])))
    for chunk in policy_chunks:
        for value in POLICY_MONEY_RE.findall(str(chunk.get("content", ""))):
            allowed.add(_canonical(_decimal(value.replace(",", ""))))
    allowed.update(
        str(entry["result"])
        for entry in (calculation_trace or [])
        if isinstance(entry, dict) and entry.get("result") is not None
    )
    return allowed

