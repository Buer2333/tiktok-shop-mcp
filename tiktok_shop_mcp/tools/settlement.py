"""Read-only reconciliation against a TikTok settlement, not bank deposits."""

import re
from collections import defaultdict
from decimal import Decimal, localcontext

from .get_finance import get_transactions
from .ids import require_numeric_id

_MONEY = re.compile(r"-?[0-9]{1,24}(?:\.[0-9]{1,12})?")


def _money(value):
    # The API's decimal strings preserve precision; a JSON float does not.
    if isinstance(value, (str, int)) and _MONEY.fullmatch(str(value)):
        return Decimal(str(value))
    return None


def _text(value):
    return format(value, "f") if value is not None else None


async def explain_settlement(client, statement_id: str, max_pages: int = 10):
    statement_id = require_numeric_id(statement_id, "statement_id")
    if not 1 <= max_pages <= 50:
        raise ValueError("max_pages must be between 1 and 50")
    rows, problems, seen = [], set(), set()
    cursor = None
    summary = None
    for _ in range(max_pages):
        page = await get_transactions(client, statement_id=statement_id, page_size=100,
                                      next_page_token=cursor)
        current = page["summary"]
        returned_id = current.get("statement_id")
        if summary is not None and returned_id is None:
            problems.add("statement_identity_missing_during_pagination")
            break
        if str(returned_id) != statement_id:
            raise ValueError("TikTok did not return the requested statement")
        if summary is None:
            summary = current
        elif any(current.get(key) != summary.get(key) for key in (
            "currency", "total_settlement_amount", "total_reserve_amount", "payable_amount", "total_count"
        )):
            problems.add("statement_changed_during_pagination")
        rows.extend(page["transactions"])
        cursor = page["next_page_token"]
        if not cursor:
            break
        if cursor in seen:
            problems.add("repeated_cursor")
            break
        seen.add(cursor)
    else:
        problems.add("page_limit_reached")

    currency = summary["currency"]
    reported = _money(summary["total_settlement_amount"])
    if not currency or reported is None:
        problems.add("missing_or_invalid_statement_total_or_currency")
    totals, row_count = defaultdict(Decimal), defaultdict(int)
    components = ("revenue_amount", "fee_tax_amount", "shipping_cost_amount", "adjustment_amount")
    component_totals, component_counts = defaultdict(Decimal), defaultdict(int)
    ids = set()
    count = summary.get("total_count")
    if count is not None and str(count) != str(len(rows)):
        problems.add("row_count_mismatch")
    with localcontext() as ctx:
        ctx.prec = 48  # 24 integer + 12 fraction digits plus up to 5000 rows.
        for row in rows:
            row_id = row.get("transaction_id")
            if row_id is not None:
                if row_id in ids:
                    problems.add("duplicate_transaction_id")
                    continue
                ids.add(row_id)
            value = _money(row.get("settlement_amount"))
            if value is None or row.get("currency") != currency or not currency:
                problems.add("missing_or_invalid_row_amount_or_currency")
                continue
            kind = row.get("type") or "UNCLASSIFIED"
            row_count[kind] += 1
            totals[kind] += value
            for field in components:
                amount = _money(row.get(field))
                if amount is not None:
                    component_totals[field] += amount
                    component_counts[field] += 1
        subtotal = sum(totals.values(), Decimal(0))
        difference = reported - subtotal if not problems else None
    return {
        "statement_id": statement_id,
        "currency": currency,
        "statement_settlement": _text(reported),
        "transaction_settlement_subtotal": _text(subtotal),
        "unmatched_settlement": _text(difference),
        "status": "incomplete" if problems else "matched" if difference == 0 else "unmatched",
        "issues": sorted(problems),
        "rows_fetched": len(rows),
        "by_transaction_type": {
            kind: {"rows": row_count[kind], "settlement": _text(total)}
            for kind, total in sorted(totals.items())
        },
        "reported_components": {
            field: {"subtotal": _text(component_totals[field]), "rows_reported": component_counts[field]}
            for field in components if component_counts[field]
        },
        "reported_reserve": _text(_money(summary.get("total_reserve_amount"))),
        "reported_payable": _text(_money(summary.get("payable_amount"))),
        "bank_deposit_verified": False,
    }
