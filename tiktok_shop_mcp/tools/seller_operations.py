"""Narrow, single-resource workflows with sanitized provider read-back."""

import asyncio
import os
import re

from ..operation_approval import approved_operation
from ..write_guard import WriteRefused
from .get_orders import get_orders
from .get_returns import search_returns
from .ids import require_numeric_id

SHIP_MARKETS = frozenset({"US", "UK", "GB", "ES", "IE", "IT", "DE", "FR", "JP"})
_IN_FLIGHT = set()
_TRACKING = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,79}")


def _pilot_market(client):
    # Require a separately verified destination market; config has a legacy US fallback.
    entries = {entry.strip() for entry in os.getenv("TIKTOK_SHOP_SHIPMENT_PILOTS", "").split(",")}
    matches = {entry.partition(":")[2].upper() for entry in entries
               if entry.partition(":")[0] == client.shop.shop_id}
    if len(matches) != 1 or not matches <= SHIP_MARKETS:
        raise WriteRefused("This shop is not configured for a supported seller-shipping pilot.")
    return next(iter(matches))


async def shipping_order(client, order_id: str):
    oid = require_numeric_id(order_id, "order_id")
    response = await client._make_request("GET", "order", "orders", params={"ids": oid}, api_version="202507")
    matches = [row for row in response["data"]["orders"] if row.get("id") == oid]
    if len(matches) != 1:
        raise ValueError("TikTok did not return the requested order for this shop")
    row = matches[0]
    # Never expose buyer messages, addresses, or user IDs in the fulfillment tool.
    lines = row.get("line_items")
    packages = row.get("packages")
    return {"order_id": oid, "status": row.get("status", row.get("order_status")),
            "shipping_type": row.get("shipping_type"), "fulfillment_type": row.get("fulfillment_type"),
            "line_item_ids": sorted({item["id"] for item in lines if isinstance(item.get("id"), str)})
            if isinstance(lines, list) else None,
            "line_item_count": len(lines) if isinstance(lines, list) else None,
            "has_combined_listing": any(item.get("combined_listing_skus") for item in lines)
            if isinstance(lines, list) else None,
            "package_ids": sorted({item["id"] for item in packages if isinstance(item.get("id"), str)})
            if isinstance(packages, list) else None,
            "package_count": len(packages) if isinstance(packages, list) else None,
            "rts_sla_time": row.get("rts_sla_time")}


async def shipping_package(client, package_id: str):
    pid = require_numeric_id(package_id, "package_id")
    result = await client._make_request("GET", "fulfillment", f"packages/{pid}", api_version="202309")
    data = result["data"]
    if data.get("package_id") != pid:
        raise ValueError("TikTok did not return the requested package")
    return {key: data.get(key) for key in ("package_id", "package_status", "package_sub_status",
                                           "tracking_number", "shipping_provider_id")}


async def mark_shipment(client, ctx, order_id, order_line_ids, shipping_provider_id, tracking_number, dry_run=True):
    _pilot_market(client)
    if not client.shop.shop_cipher:
        raise WriteRefused("A shop cipher is required for shipment confirmation.")
    oid = require_numeric_id(order_id, "order_id")
    provider = require_numeric_id(shipping_provider_id, "shipping_provider_id")
    if not 1 <= len(order_line_ids) <= 50:
        raise ValueError("Provide between 1 and 50 order-line IDs")
    ids = sorted(require_numeric_id(value, "order_line_id") for value in order_line_ids)
    if len(ids) != len(set(ids)) or not _TRACKING.fullmatch(tracking_number):
        raise ValueError("Order-line IDs must be unique and tracking must be a valid alphanumeric identifier")

    async def read():
        return {"market": _pilot_market(client), "order": await shipping_order(client, oid)}

    snapshot = await read()
    order = snapshot["order"]
    if (order["status"] != "AWAITING_SHIPMENT" or order["shipping_type"] != "SELLER"
            or order["fulfillment_type"] != "FULFILLMENT_BY_SELLER"
            or order["line_item_ids"] != ids or order["line_item_count"] != len(ids)
            or order["has_combined_listing"] is not False or order["package_count"] != 0):
        raise WriteRefused("Only an unshipped seller-fulfilled, seller-shipped order with all lines, no combined listings, and no existing package is supported.")
    path = f"/fulfillment/202610/orders/{oid}/packages"
    body = {"order_line_list": [{"order_line_id": line} for line in ids], "shipping_info_list": [
        {"shipping_provider_id": provider, "tracking_number": tracking_number}]}
    payload = {"method": "POST", "path": path, "body": body}
    if dry_run:
        return {"sent": False, "outcome": "preview", "request": payload, "state": snapshot}

    async def send():
        try:
            result = await client._write_request("POST", path, body=body, retry_auth=False)
        except Exception:
            return {"sent": None, "outcome": "unknown", "order_id": oid,
                    "next_step": "Read the order and any resulting packages before retrying."}
        data = result.get("data") or {}
        pid = data.get("package_id")
        out = {"sent": True, "outcome": "submitted", "order_id": oid,
               "package_id": pid, "request_id": result.get("request_id"),
               "provider_warning": bool(data.get("warning")), "verified": False}
        if pid:
            try:
                package = await shipping_package(client, pid)
                out.update(package=package, verified=package["tracking_number"] == tracking_number
                           and package["shipping_provider_id"] == provider)
            except Exception:
                pass  # The write was submitted; never turn a read failure into a write failure.
        return out

    key = (client.shop.shop_id, oid)
    if key in _IN_FLIGHT:
        raise WriteRefused("A shipment for this order is already awaiting confirmation or being sent.")
    _IN_FLIGHT.add(key)
    try:
        return await approved_operation(client, ctx, "confirm_seller_shipment", payload, snapshot, read, send)
    finally:
        _IN_FLIGHT.discard(key)


async def exceptions_inbox(client, shipment_age_hours: int, start_time: int, now: int):
    if not 1 <= shipment_age_hours <= 720 or not 0 < start_time < now or now - start_time > 90 * 86400:
        raise ValueError("Use an age of 1–720 hours and a lookback of up to 90 days")
    cutoff = now - shipment_age_hours * 3600
    orders, returns = await asyncio.gather(
        get_orders(client, order_status="AWAITING_SHIPMENT", create_time_ge=start_time,
                   create_time_lt=cutoff, page_size=50) if cutoff > start_time else asyncio.sleep(0, result={"orders": []}),
        search_returns(client, create_time_ge=start_time, create_time_lt=now, page_size=50),
        return_exceptions=True,
    )
    result = {}
    for stream, key in ((orders, "orders"), (returns, "returns")):
        if isinstance(stream, Exception):
            result[key] = {"status": "not_checked", "items": []}
            continue
        items = stream[key]
        if key == "orders":
            items = [{"order_id": row["order_id"], "create_time": row["create_time"],
                      "reason": "awaiting shipment past seller-configured order age (not a platform deadline)"}
                     for row in items if row["status"] == "AWAITING_SHIPMENT"
                     and isinstance(row["create_time"], int) and start_time <= row["create_time"] < cutoff]
        else:
            items = [{name: row[name] for name in ("return_id", "order_id", "return_status", "create_time")}
                     for row in items if row["return_status"] == "RETURN_OR_REFUND_REQUEST_PENDING"]
        partial = bool(stream.get("next_page_token")) or stream.get("total_count", len(stream[key])) != len(stream[key])
        result[key] = {"status": "partial" if partial else "checked", "items": items}
    return result


async def return_decision_preview(client, return_id: str, start_time: int, end_time: int):
    rid = require_numeric_id(return_id, "return_id")
    if not 0 < start_time < end_time or end_time - start_time > 30 * 86400:
        raise ValueError("Use a return search window of up to 30 days")
    cursor = None
    seen = set()
    for _ in range(10):
        page = await search_returns(client, create_time_ge=start_time, create_time_lt=end_time,
                                    page_size=50, next_page_token=cursor)
        matches = [row for row in page["returns"] if row["return_id"] == rid]
        if len(matches) > 1:
            raise ValueError("TikTok returned ambiguous return records")
        if matches:
            row = matches[0]
            decisions = []
            eligibility = "not_checked"
            if row["return_status"] == "RETURN_OR_REFUND_REQUEST_PENDING":
                try:
                    response = await client._make_request(
                        "GET", "return_refund", "decision_eligibility", api_version="202601",
                        params={"return_or_cancel_id": rid, "check_decisions": "APPROVE_RETURN,REJECT_RETURN"},
                    )
                    for decision in response["data"]["decisions"]:
                        if decision.get("decision") not in {"APPROVE_RETURN", "REJECT_RETURN"}:
                            continue
                        decisions.append({"decision": decision["decision"],
                                          "eligible": decision.get("eligible") is True,
                                          "rejection_reasons": [
                                              {"name": reason.get("name"), "text": reason.get("text")}
                                              for reason in decision.get("available_reject_reasons", [])
                                          ]})
                    eligibility = "checked" if {d["decision"] for d in decisions} == {
                        "APPROVE_RETURN", "REJECT_RETURN"
                    } else "partial"
                except Exception:
                    decisions = []  # A failed eligibility lookup is not a negative decision.
                    eligibility = "lookup_failed"
            return {"sent": False, "outcome": "preview_only", "return": row,
                    "eligibility_status": eligibility, "decisions": decisions,
                    "note": "Eligibility is advisory and may change. Complete the decision in Seller Center."}
        cursor = page["next_page_token"]
        if not cursor:
            return {"sent": False, "outcome": "not_found_in_window"}
        if cursor in seen:
            break
        seen.add(cursor)
    return {"sent": False, "outcome": "incomplete_search"}
