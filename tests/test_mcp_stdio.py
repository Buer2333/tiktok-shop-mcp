"""Exercise the actual stdio entry point with a protocol client and mocked TikTok."""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest


# Runs in the child before the real CLI. An unexpected provider call fails the
# fixture instead of reaching the internet or silently returning fake success.
MOCKED_CLI = r'''
import json
import os
import runpy
import time

import httpx

writes = 0

def mock(request):
    global writes
    path = request.url.path
    method = request.method
    if (method, path) == ("GET", "/finance/202501/statements/43/statement_transactions"):
        data = {"id": "43", "currency": "USD", "total_settlement_amount": "10.00",
                "total_count": 1, "transactions": [{"id": "41", "type": "ORDER", "settlement_amount": "10.00"}]}
    elif (method, path) == ("GET", "/order/202507/orders"):
        assert request.url.params["ids"] == "100"
        data = {"orders": [{"id": "100", "status": "AWAITING_SHIPMENT", "shipping_type": "SELLER",
                            "fulfillment_type": "FULFILLMENT_BY_SELLER", "line_items": [{"id": "200"}],
                            "packages": [], "recipient_address": {"name": "Not for the host"}}]}
    elif (method, path) == ("POST", "/order/202309/orders/search"):
        data = {"orders": [{"id": "100", "order_status": "AWAITING_SHIPMENT",
                           "create_time": int(time.time()) - 7200}]}
    elif (method, path) == ("POST", "/return_refund/202309/returns/search"):
        data = {"return_orders": [{"return_id": "800", "order_id": "100",
                                   "return_status": "RETURN_OR_REFUND_REQUEST_PENDING"}]}
    elif (method, path) == ("GET", "/return_refund/202601/decision_eligibility"):
        assert request.url.params["return_or_cancel_id"] == "800"
        data = {"decisions": [{"decision": "APPROVE_RETURN", "eligible": True},
                              {"decision": "REJECT_RETURN", "eligible": False}]}
    elif (method, path) == ("POST", "/fulfillment/202610/orders/100/packages"):
        writes += 1
        assert writes == 1 and os.environ["EXPECT_SHIP"] == "1"
        assert json.loads(request.content) == {"order_line_list": [{"order_line_id": "200"}],
            "shipping_info_list": [{"shipping_provider_id": "400", "tracking_number": "TRACK-1"}]}
        data = {"package_id": "300"}
    elif (method, path) == ("GET", "/fulfillment/202309/packages/300"):
        data = {"package_id": "300", "package_status": "PROCESSING", "tracking_number": "TRACK-1",
                "shipping_provider_id": "400"}
    else:
        raise AssertionError(f"Unexpected fixture request: {method} {path}")
    return httpx.Response(200, json={"code": 0, "data": data, "request_id": "fixture"})

class MockedAsyncClient(httpx.AsyncClient):
    def __init__(self, **kwargs):
        super().__init__(transport=httpx.MockTransport(mock), **kwargs)

httpx.AsyncClient = MockedAsyncClient
runpy.run_module("tiktok_shop_mcp", run_name="__main__")
'''


class MCPClient:
    def __init__(self, process, approval):
        self.process = process
        self.approval = approval
        self.prompts = []
        self.request_id = 0

    async def send(self, message):
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        await self.process.stdin.drain()

    async def request(self, method, params):
        self.request_id += 1
        request_id = self.request_id
        await self.send({"id": request_id, "method": method, "params": params})
        while True:
            line = await asyncio.wait_for(self.process.stdout.readline(), timeout=8)
            assert line, f"Server exited before responding to {method}"
            message = json.loads(line)  # stdout must contain ONLY protocol frames.
            if message.get("method") == "elicitation/create":
                assert self.approval in {"accept", "decline", "cancel"}
                preview = json.loads(message["params"]["message"].split("\n", 1)[1])
                self.prompts.append(preview)
                response = {"action": self.approval}
                if self.approval == "accept":
                    response["content"] = {"approve": True}
                await self.send({"id": message["id"], "result": response})
            elif "method" not in message:
                assert message["id"] == request_id, message
                assert "error" not in message, message
                return message["result"]

    async def tool(self, name, **arguments):
        result = await self.request("tools/call", {"name": name, "arguments": {"seller_name": "Fixture", **arguments}})
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])


@pytest.mark.asyncio
@pytest.mark.parametrize("approval", ["accept", "decline", "cancel", "url-only", None])
async def test_stdio_client_exercises_seller_tools(tmp_path, approval):
    config_path = tmp_path / "shops.json"
    config_path.write_text(json.dumps([{"seller_name": "Fixture", "shop_id": "700", "shop_cipher": "dummy",
                                        "app_key": "dummy", "app_secret": "dummy", "access_token": "dummy"}]))
    root = Path(__file__).resolve().parents[1]
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-c", MOCKED_CLI, cwd=root, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, env={**os.environ, "TIKTOK_SHOP_CONFIG": str(config_path),
                                             "TIKTOK_SHOP_WRITE_SHOPS": "Fixture", "TIKTOK_SHOP_WRITE_SHOP_IDS": "700",
                                             "TIKTOK_SHOP_SHIPMENT_PILOTS": "700:US", "TIKTOK_SHOP_TRUST_HOST_APPROVAL": "1",
                                             "EXPECT_SHIP": "1" if approval == "accept" else "0"},
    )
    try:
        client = MCPClient(process, approval)
        capabilities = {}
        if approval == "url-only":
            capabilities = {"elicitation": {"url": {}}}
        elif approval:
            capabilities = {"elicitation": {"form": {}}}
        result = await client.request("initialize", {"protocolVersion": "2025-11-25",
                                      "capabilities": capabilities,
                                      "clientInfo": {"name": "seller-operations-smoke", "version": "1"}})
        assert result["serverInfo"]["name"] == "tiktok-shop"
        await client.send({"method": "notifications/initialized"})
        tools = {tool["name"]: tool["inputSchema"] for tool in (await client.request("tools/list", {}))["tools"]}
        assert "ctx" not in tools["confirm_seller_shipment_tool"]["properties"]
        assert "approve" not in tools["confirm_seller_shipment_tool"]["properties"]
        if approval == "accept":
            report = await client.tool("explain_settlement_tool", statement_id="43")
            assert report["status"] == "matched" and report["bank_deposit_verified"] is False
            inbox = await client.tool("shop_exceptions_inbox_tool", shipment_age_hours=1)
            assert inbox["orders"]["items"][0]["order_id"] == "100"
            assert inbox["returns"]["items"][0]["return_id"] == "800"
            order = await client.tool("get_shipping_order_tool", order_id="100")
            assert order["line_item_ids"] == ["200"] and "Not for the host" not in json.dumps(order)
            package = await client.tool("get_shipping_package_tool", package_id="300")
            assert package["tracking_number"] == "TRACK-1"
            now = int(time.time())
            preview = await client.tool("preview_return_decision_tool", return_id="800",
                                        start_time=now - 86400, end_time=now)
            assert preview["eligibility_status"] == "checked" and not preview["sent"]
        args = dict(order_id="100", order_line_ids=["200"], shipping_provider_id="400", tracking_number="TRACK-1")
        preview = await client.tool("confirm_seller_shipment_tool", **args)
        assert preview["outcome"] == "preview" and not preview["sent"] and not client.prompts
        result = await client.tool("confirm_seller_shipment_tool", **args, dry_run=False)
        if approval == "accept":
            assert result["outcome"] == "submitted" and result["verified"]
        else:
            assert result["refused"] and not result["sent"]
        if approval in {"accept", "decline", "cancel"}:
            assert len(client.prompts) == 1 and client.prompts[0]["request"] == preview["request"]
        else:
            assert not client.prompts
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
