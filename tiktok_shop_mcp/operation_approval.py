"""Ask a trusted MCP host for approval inside the tool call, not via tool arguments."""

import asyncio
import json
import os

from pydantic import BaseModel, StrictBool

from .write_guard import WriteRefused, require_write_shop


class ConfirmOperation(BaseModel):
    approve: StrictBool


def _shop_identity(shop):
    return shop.seller_name, shop.shop_id, shop.shop_cipher, shop.app_key


async def approved_operation(client, ctx, operation, payload, snapshot, read_snapshot, send):
    """Approve just this operation. No bearer approval or caller-supplied flag."""
    if os.getenv("TIKTOK_SHOP_TRUST_HOST_APPROVAL") != "1" or ctx is None:
        raise WriteRefused("Live operations require an explicitly trusted human-approval MCP host.")
    session = ctx.request_context.session
    capabilities = getattr(session, "client_capabilities", None)
    if capabilities is None:
        capabilities = getattr(getattr(session, "client_params", None), "capabilities", None)
    elicitation = getattr(capabilities, "elicitation", None)
    if getattr(elicitation, "form", None) is None:
        raise WriteRefused("The MCP host did not advertise confirmation-form support.")
    identity = _shop_identity(client.shop)
    preview = {"operation": operation, "seller_name": identity[0], "shop_id": identity[1],
               "request": payload, "current_state": snapshot}
    deadline = asyncio.get_running_loop().time() + 90
    try:
        result = await asyncio.wait_for(
            ctx.elicit("Approve exactly this TikTok Shop action?\n" + json.dumps(preview, sort_keys=True),
                       ConfirmOperation),
            timeout=90,
        )
    except Exception:
        raise WriteRefused("Human approval was not available or expired.") from None
    if getattr(result, "action", None) != "accept" or getattr(getattr(result, "data", None), "approve", None) is not True:
        raise WriteRefused("The action was not approved.")
    if _shop_identity(require_write_shop(identity[0])) != identity or _shop_identity(client.shop) != identity:
        raise WriteRefused("Shop identity changed. Preview and approve again.")
    try:
        current_snapshot = await read_snapshot()
    except WriteRefused:
        raise
    except Exception:
        raise WriteRefused("Could not re-check the resource after approval. Preview and approve again.") from None
    if current_snapshot != snapshot:
        raise WriteRefused("The resource changed after preview. Preview and approve again.")
    # The provider read awaited above can refresh credentials in place.
    if _shop_identity(require_write_shop(identity[0])) != identity or _shop_identity(client.shop) != identity:
        raise WriteRefused("Shop identity changed. Preview and approve again.")
    if asyncio.get_running_loop().time() >= deadline or os.getenv("TIKTOK_SHOP_TRUST_HOST_APPROVAL") != "1":
        raise WriteRefused("Human approval expired or was disabled. Preview and approve again.")
    return await send()
