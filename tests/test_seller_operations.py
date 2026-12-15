"""Seller-operations tests. All TikTok calls use the existing MockTransport."""

import json
from types import SimpleNamespace

import httpx
import pytest

from tests.test_product_write import ALLOWED, SHOP_IDS, _call, http
from tiktok_shop_mcp import server
from tiktok_shop_mcp.tools import seller_operations


def reply(data, request_id="test-request"):
    return httpx.Response(200, json={"code": 0, "data": data, "request_id": request_id})


@pytest.mark.asyncio
@pytest.mark.parametrize("total,expected", [("0.30", "matched"), ("0.40", "unmatched")])
async def test_explain_settlement_pages_exact_decimal(http, total, expected):
    def handler(req):
        assert req.url.path == "/finance/202501/statements/43/statement_transactions"
        assert req.method == "GET"
        second = req.url.params.get("page_token") == "page-two"
        return reply({"id": "43", "currency": "USD", "total_settlement_amount": total,
                      "total_reserve_amount": "-0.05", "payable_amount": "0.25", "total_count": 2,
                      "transactions": [{"id": "22" if second else "21", "type": "ORDER",
                                        "settlement_amount": "0.20" if second else "0.10"}],
                      "next_page_token": None if second else "page-two"})
    http.handler = handler
    result = await _call("explain_settlement_tool", seller_name=ALLOWED, statement_id="43")
    assert result["status"] == expected
    assert result["transaction_settlement_subtotal"] == "0.30"
    assert result["unmatched_settlement"] == ("0.00" if expected == "matched" else "0.10")
    assert result["reported_reserve"] == "-0.05"
    assert result["bank_deposit_verified"] is False
    assert len(http.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,issue", [("duplicate", "duplicate_transaction_id"),
                                          ("invalid", "missing_or_invalid_row_amount_or_currency"),
                                          ("limit", "page_limit_reached")])
async def test_explain_settlement_incomplete_never_reports_a_match(http, kind, issue):
    def handler(req):
        rows = [{"id": "1", "type": "ORDER", "settlement_amount": "NaN" if kind == "invalid" else "0.10"}]
        if kind == "duplicate":
            rows.append(dict(rows[0]))
        return reply({"id": "43", "currency": "USD", "total_settlement_amount": "0.10",
                      "transactions": rows, "next_page_token": "more" if kind == "limit" else None})
    http.handler = handler
    result = await _call("explain_settlement_tool", seller_name=ALLOWED, statement_id="43", max_pages=1)
    assert result["status"] == "incomplete"
    assert issue in result["issues"] and result["unmatched_settlement"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case,issue", [
    ("changed", "statement_changed_during_pagination"),
    ("repeat", "repeated_cursor"),
    ("wrong_count", "row_count_mismatch"),
    ("missing_currency", "missing_or_invalid_statement_total_or_currency"),
    ("missing_identity", "statement_identity_missing_during_pagination"),
    ("float_amount", "missing_or_invalid_row_amount_or_currency"),
])
async def test_explain_settlement_validates_page_consistency(http, case, issue):
    def handler(req):
        second = req.url.params.get("page_token") == "next"
        assert not second or len(http.calls) == 2
        data = {"id": 43, "currency": "USD", "total_settlement_amount": "0.30",
                "total_count": 3 if case == "wrong_count" else 2,
                "transactions": [{"id": "2" if second else "1", "type": "ORDER",
                                  "settlement_amount": "0.20" if second else "0.10"}],
                "next_page_token": "next" if not second or case == "repeat" else None}
        if case == "changed" and second:
            data["total_settlement_amount"] = "0.40"
        if case == "missing_identity" and second:
            del data["id"]
        if case == "missing_currency":
            del data["currency"]
        if case == "float_amount" and second:
            data["transactions"][0]["settlement_amount"] = 0.20
        return reply(data)

    http.handler = handler
    result = await _call("explain_settlement_tool", seller_name=ALLOWED, statement_id="43")
    assert result["status"] == "incomplete"
    assert result["unmatched_settlement"] is None and issue in result["issues"]
    assert len(http.calls) == 2


@pytest.fixture
def pilot(monkeypatch, http):
    monkeypatch.setenv("TIKTOK_SHOP_WRITE_SHOPS", ALLOWED)
    monkeypatch.setenv("TIKTOK_SHOP_SHIPMENT_PILOTS", f"{SHOP_IDS[ALLOWED]}:US")
    monkeypatch.setenv("TIKTOK_SHOP_TRUST_HOST_APPROVAL", "1")
    state = {"order_status": "AWAITING_SHIPMENT", "post_status": 200, "combined_listing": False}

    def handler(req):
        if req.url.path == "/order/202507/orders":
            assert req.url.params["ids"] == "100"
            if state.get("order_read_failed"):
                return httpx.Response(403, json={"code": 1})
            lines = [{"id": "200", "sku_id": "900"}]
            if state["combined_listing"]:
                lines[0]["combined_listing_skus"] = [{"sku_id": "901"}]
            return reply({"orders": [{"id": "100", "status": state["order_status"],
                                      "shipping_type": "SELLER", "fulfillment_type": "FULFILLMENT_BY_SELLER",
                                      "line_items": lines, "packages": [],
                                      "recipient_address": {"name": "Private Detail"}}]})
        if req.url.path == "/fulfillment/202610/orders/100/packages":
            assert req.method == "POST" and "access_token" not in req.url.params
            assert json.loads(req.content) == {"order_line_list": [{"order_line_id": "200"}],
                                             "shipping_info_list": [{"shipping_provider_id": "400",
                                                                     "tracking_number": "TRACK-1"}]}
            if state["post_status"] != 200:
                return httpx.Response(state["post_status"], json={"code": 1})
            return reply({"package_id": "300"})
        if req.url.path == "/fulfillment/202309/packages/300":
            return reply({"package_id": "300", "tracking_number": "TRACK-1",
                          "shipping_provider_id": "400", "package_status": "PROCESSING"})
        pytest.fail(f"Unexpected route {req.url.path}")
    http.handler = handler
    return state


async def shipment(ctx, **overrides):
    args = dict(seller_name=ALLOWED, order_id="100", order_line_ids=["200"],
                shipping_provider_id="400", tracking_number="TRACK-1", ctx=ctx, dry_run=False)
    args.update(overrides)
    return await _call("confirm_seller_shipment_tool", **args)


class Host:
    def __init__(self, action="accept", approve=True, hook=None):
        self.action, self.approve, self.hook = action, approve, hook
        self.prompts = []
        self.request_context = SimpleNamespace(session=SimpleNamespace(
            client_capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={}))
        ))

    async def elicit(self, message, schema):
        self.prompts.append(json.loads(message.split("\n", 1)[1]))
        if self.hook:
            self.hook()
        return SimpleNamespace(action=self.action, data=schema(approve=self.approve))


def writes(http):
    return [req for req in http.calls if req.method == "POST"]


@pytest.mark.asyncio
async def test_preview_does_not_prompt_or_write(http, pilot):
    host = Host()
    result = await shipment(host, dry_run=True)
    assert result["outcome"] == "preview" and not result["sent"]
    assert not host.prompts and not writes(http)
    assert "Private Detail" not in json.dumps(result)


@pytest.mark.asyncio
async def test_live_confirm_shows_exact_request_and_reads_back(http, pilot):
    host = Host()
    result = await shipment(host)
    assert len(writes(http)) == 1 and len(host.prompts) == 1
    assert host.prompts[0]["shop_id"] == SHOP_IDS[ALLOWED]
    assert host.prompts[0]["request"]["body"] == json.loads(writes(http)[0].content)
    assert result["sent"] and result["verified"] and result["package_id"] == "300"


@pytest.mark.asyncio
@pytest.mark.parametrize("host_kind", ["decline", "cancel", "false", "none", "untrusted", "changed", "unsupported", "wrong_lines"])
async def test_shipment_fails_closed(http, pilot, monkeypatch, host_kind):
    kwargs = {}
    host = Host()
    if host_kind in {"decline", "cancel"}:
        host.action = host_kind
    elif host_kind == "false":
        host.approve = False
    elif host_kind == "none":
        host = None
    elif host_kind == "untrusted":
        monkeypatch.delenv("TIKTOK_SHOP_TRUST_HOST_APPROVAL")
    elif host_kind == "changed":
        host.hook = lambda: pilot.update(order_status="CANCELLED")
    elif host_kind == "unsupported":
        monkeypatch.setenv("TIKTOK_SHOP_SHIPMENT_PILOTS", f"{SHOP_IDS[ALLOWED]}:PH")
    else:
        kwargs["order_line_ids"] = ["900"]
    result = await shipment(host, **kwargs)
    assert result["refused"] and not writes(http)


@pytest.mark.asyncio
async def test_shipment_refuses_when_order_cannot_be_rechecked(http, pilot):
    host = Host(hook=lambda: pilot.update(order_read_failed=True))
    result = await shipment(host)
    assert result["refused"] and result["sent"] is False
    assert "Could not re-check" in result["message"] and not writes(http)


@pytest.mark.asyncio
async def test_shipment_refuses_combined_listings(http, pilot):
    pilot["combined_listing"] = True
    host = Host()
    result = await shipment(host)
    assert result["refused"] and "combined listings" in result["message"]
    assert not host.prompts and not writes(http)


@pytest.mark.asyncio
async def test_shipment_401_never_refreshes_or_resends(http, pilot):
    pilot["post_status"] = 401
    result = await shipment(Host())
    assert result["outcome"] == "unknown" and result["sent"] is None
    assert len(writes(http)) == 1
    assert not any("/token/" in req.url.path for req in http.calls)


@pytest.mark.asyncio
async def test_shipment_context_is_not_a_tool_argument():
    tools = await server.app.list_tools()
    tool = next(tool for tool in tools if tool.name == "confirm_seller_shipment_tool")
    schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema")
    assert "ctx" not in schema["properties"] and "approve" not in schema["properties"]


@pytest.mark.asyncio
async def test_exceptions_inbox_distinguishes_failed_and_partial_sources(http):
    def handler(req):
        if req.url.path == "/order/202309/orders/search":
            return reply({"orders": [{"id": "100", "order_status": "AWAITING_SHIPMENT", "create_time": 1600,
                                      "buyer_message": "Private Detail"}], "next_page_token": "more"})
        return httpx.Response(403, json={"code": 1})
    http.handler = handler
    result = await seller_operations.exceptions_inbox(server.get_shop_client(ALLOWED), 1, 1000, 6000)
    assert result["orders"]["status"] == "partial"
    assert result["orders"]["items"][0]["order_id"] == "100"
    assert "Private Detail" not in json.dumps(result)
    assert result["returns"]["status"] == "not_checked"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_fails", [False, True])
async def test_preview_return_reads_eligibility_never_mutates(http, provider_fails):
    def handler(req):
        if req.url.path == "/return_refund/202309/returns/search":
            return reply({"return_orders": [{"return_id": "800", "order_id": "100",
                          "return_status": "RETURN_OR_REFUND_REQUEST_PENDING", "refund_amount": {"refund_total": "4.00"}}]})
        assert req.method == "GET" and req.url.path == "/return_refund/202601/decision_eligibility"
        assert req.url.params["return_or_cancel_id"] == "800"
        if provider_fails:
            return httpx.Response(403, json={"code": 1})
        return reply({"decisions": [{"decision": "APPROVE_RETURN", "eligible": True},
                                    {"decision": "REJECT_RETURN", "eligible": True,
                                     "available_reject_reasons": [{"name": "R", "text": "Reason"}]}]})
    http.handler = handler
    result = await _call("preview_return_decision_tool", seller_name=ALLOWED, return_id="800",
                         start_time=1600, end_time=5000)
    assert result["outcome"] == "preview_only"
    if provider_fails:
        assert result["eligibility_status"] == "lookup_failed" and result["decisions"] == []
    else:
        assert result["eligibility_status"] == "checked"
        assert result["decisions"][1]["rejection_reasons"] == [{"name": "R", "text": "Reason"}]
    assert [r.url.path for r in writes(http)] == ["/return_refund/202309/returns/search"]
