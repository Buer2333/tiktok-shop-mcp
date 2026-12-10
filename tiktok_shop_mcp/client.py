"""TikTok Shop API Client with HMAC-SHA256 Signing (multi-shop)"""

import hmac
import hashlib
import json
import time
import logging
from typing import Dict, Any, Optional

import httpx
from mcp_retry import httpx_retry

from .config import config, ShopCredentials
from .shops_file import format_expire_at

logger = logging.getLogger(__name__)


def generate_sign(path: str, params: Dict[str, str], body: Optional[str], app_secret: str) -> str:
    """Generate HMAC-SHA256 signature for TikTok Shop API.

    Algorithm:
    1. Exclude 'sign' and 'access_token' from params
    2. Sort remaining params alphabetically by key
    3. Concatenate as key1value1key2value2...
    4. Prepend API path
    5. If POST with body, append body content
    6. Wrap with app_secret on both sides
    7. HMAC-SHA256 hash → lowercase hex
    """
    filtered = {k: v for k, v in params.items() if k not in ("sign", "access_token")}
    sorted_params = sorted(filtered.items())
    param_str = "".join(f"{k}{v}" for k, v in sorted_params)
    base_string = f"{path}{param_str}"
    if body:
        base_string += body
    sign_string = f"{app_secret}{base_string}{app_secret}"
    return hmac.new(
        app_secret.encode("utf-8"),
        sign_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


class TikTokShopClient:
    """TikTok Shop API client with HMAC-SHA256 authentication.

    Supports multiple shops via ShopCredentials. Each request uses
    the credentials of the specified shop.
    """

    def __init__(self, shop: ShopCredentials):
        self.shop = shop
        self.base_url = config.BASE_URL
        self.auth_url = config.AUTH_URL
        self.api_version = config.API_VERSION
        self.request_timeout = config.REQUEST_TIMEOUT
        logger.info(f"TikTok Shop client initialized for: {shop.seller_name}")

    async def _make_request(
        self,
        method: str,
        resource: str,
        action: str,
        params: Optional[Dict[str, str]] = None,
        body: Optional[Dict[str, Any]] = None,
        _retried_auth: bool = False,
        api_version: Optional[str] = None,
        skip_cipher: bool = False,
    ) -> Dict[str, Any]:
        """Make authenticated request to TikTok Shop API.

        Auto-refreshes token on 401 and retries once.
        api_version: Override the default API version (e.g. "202407", "202509").
        skip_cipher: Set True for endpoints that don't accept shop_cipher.
        """
        return await self._do_request(method, resource, action, params, body, _retried_auth, api_version, skip_cipher)

    @httpx_retry()
    async def _do_request(
        self,
        method: str,
        resource: str,
        action: str,
        params: Optional[Dict[str, str]],
        body: Optional[Dict[str, Any]],
        _retried_auth: bool,
        api_version: Optional[str] = None,
        skip_cipher: bool = False,
    ) -> Dict[str, Any]:
        version = api_version or self.api_version
        url_path = f"/{resource}/{version}/{action}"
        full_url = f"{self.base_url}{url_path}"

        query_params = {
            "app_key": self.shop.app_key,
            "timestamp": str(int(time.time())),
        }
        if self.shop.shop_cipher and not skip_cipher:
            query_params["shop_cipher"] = self.shop.shop_cipher
        if params:
            query_params.update(params)

        body_str = json.dumps(body, separators=(",", ":")) if body else None

        sign = generate_sign(url_path, query_params, body_str, self.shop.app_secret)
        query_params["sign"] = sign
        query_params["access_token"] = self.shop.access_token

        headers = {
            "x-tts-access-token": self.shop.access_token,
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=self.request_timeout) as client:
            logger.debug(f"[{self.shop.seller_name}] {method} {full_url}")

            if method == "GET":
                response = await client.get(full_url, params=query_params, headers=headers)
            elif method == "POST":
                response = await client.post(full_url, params=query_params, headers=headers, content=body_str)
            else:
                raise Exception(f"Unsupported HTTP method: {method}")

            # Auto-refresh on 401, retry once
            if response.status_code == 401 and not _retried_auth:
                logger.info(f"[{self.shop.seller_name}] 401 received, auto-refreshing token...")
                try:
                    await self.refresh_access_token()
                    logger.info(f"[{self.shop.seller_name}] Token refreshed, retrying request...")
                    return await self._make_request(
                        method, resource, action, params, body,
                        _retried_auth=True, api_version=api_version, skip_cipher=skip_cipher
                    )
                except Exception as refresh_err:
                    raise Exception(
                        f"[{self.shop.seller_name}] Token expired and auto-refresh failed: {refresh_err}"
                    )
            elif response.status_code == 401:
                raise Exception(
                    f"[{self.shop.seller_name}] Token invalid even after refresh. Re-authorize the app."
                )

            # Retryable: 429 and 5xx
            if response.status_code == 429 or response.status_code >= 500:
                # Not raise_for_status(): its message contains the full URL with
                # access_token, which retry logs and tool errors would then print.
                raise httpx.HTTPStatusError(
                    f"HTTP {response.status_code} from {url_path}",
                    request=response.request,
                    response=response,
                )

            # Other client errors
            if response.status_code >= 400:
                raise Exception(f"HTTP {response.status_code}: {response.text}")

            result = response.json()

            if result.get("code") != 0:
                error_msg = result.get("message", "Unknown API error")
                raise Exception(
                    f"[{self.shop.seller_name}] TikTok Shop API error "
                    f"{result.get('code')}: {error_msg}"
                )

            return result

    async def _write_request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        files: Optional[Dict[str, Any]] = None,
        form: Optional[Dict[str, str]] = None,
        skip_cipher: bool = False,
        _retried_auth: bool = False,
        *,
        retry_auth: bool = True,
    ) -> Dict[str, Any]:
        """Send a write request; set retry_auth=False to disable even a 401 resend.

        Unlike _do_request this is not wrapped in mcp_retry: a write that
        timed out may still have been applied, and retrying a create would
        list the product twice. The only retry is after a 401, which the
        platform rejects before doing anything.

        path is the full API path, e.g. "/product/202309/products".
        Pass body for application/json, or files (+ form) for
        multipart/form-data. The access token goes only in the
        x-tts-access-token header (202309+ APIs), never in the URL.
        """
        if method not in ("POST", "PUT", "DELETE"):
            raise ValueError(f"Unsupported write method: {method}")
        if method in ("PUT", "DELETE") and files is not None:
            raise ValueError(f"{method} writes take a JSON body, not files")
        if body is not None and files is not None:
            raise ValueError("Pass either a JSON body or files, not both")

        query_params = {
            "app_key": self.shop.app_key,
            "timestamp": str(int(time.time())),
        }
        if self.shop.shop_cipher and not skip_cipher:
            query_params["shop_cipher"] = self.shop.shop_cipher

        headers = {"x-tts-access-token": self.shop.access_token}
        if files is not None:
            # Multipart bodies are not part of the signature.
            body_str = None
        else:
            body_str = json.dumps(body or {}, separators=(",", ":"))
            headers["Content-Type"] = "application/json"

        query_params["sign"] = generate_sign(path, query_params, body_str, self.shop.app_secret)
        full_url = f"{self.base_url}{path}"

        async with httpx.AsyncClient(timeout=self.request_timeout) as client:
            logger.info(f"[{self.shop.seller_name}] WRITE {method} {path}")
            try:
                if files is not None:
                    response = await client.post(
                        full_url, params=query_params, headers=headers, files=files, data=form or {}
                    )
                elif method == "PUT":
                    response = await client.put(
                        full_url, params=query_params, headers=headers, content=body_str
                    )
                elif method == "DELETE":
                    # httpx's delete() takes no body; request() does.
                    response = await client.request(
                        "DELETE", full_url, params=query_params, headers=headers, content=body_str
                    )
                else:
                    response = await client.post(
                        full_url, params=query_params, headers=headers, content=body_str
                    )
            except httpx.RequestError as e:
                # Not re-raised as an httpx error: the message must not carry
                # the URL, and nothing should treat this as retryable.
                raise Exception(
                    f"[{self.shop.seller_name}] Network error on {method} {path} "
                    f"({type(e).__name__}). The write may or may not have been applied; "
                    f"read the product back before trying again."
                ) from None

        # A 401 is treated as "not applied": TikTok rejects the request at the
        # auth layer before any business logic, so one resend after refreshing
        # the token cannot double-apply. This is an assumption, not documented
        # behaviour; if it ever proves false, remove this resend.
        if response.status_code == 401 and retry_auth and not _retried_auth:
            logger.info(f"[{self.shop.seller_name}] 401 on write, refreshing token and retrying once")
            try:
                await self.refresh_access_token()
            except Exception as refresh_err:
                raise Exception(
                    f"[{self.shop.seller_name}] Token expired and auto-refresh failed: {refresh_err}"
                ) from None
            return await self._write_request(
                method, path, body=body, files=files, form=form,
                skip_cipher=skip_cipher, _retried_auth=True,
            )
        if response.status_code == 401:
            raise Exception(f"[{self.shop.seller_name}] Write authorization failed. Check app scopes and credentials.")
        if response.status_code >= 400:
            raise Exception(
                f"[{self.shop.seller_name}] HTTP {response.status_code} from {method} {path}: "
                f"{response.text[:500]}"
            )

        try:
            result = response.json()
        except ValueError:
            raise Exception(
                f"[{self.shop.seller_name}] Non-JSON response from {method} {path}: "
                f"{response.text[:300]}"
            ) from None

        if result.get("code") != 0:
            raise Exception(
                f"[{self.shop.seller_name}] TikTok Shop API error {result.get('code')}: "
                f"{result.get('message', 'Unknown API error')} "
                f"(request_id={result.get('request_id', '')})"
            )
        return result

    async def refresh_access_token(self) -> Dict[str, str]:
        """Refresh the access token using the refresh token.

        Returns dict with new tokens. Updates both in-memory and shops.json.
        """
        if not self.shop.refresh_token:
            raise Exception(f"[{self.shop.seller_name}] No refresh_token available.")

        url = f"{self.auth_url}/api/v2/token/refresh"
        params = {
            "app_key": self.shop.app_key,
            "app_secret": self.shop.app_secret,
            "refresh_token": self.shop.refresh_token,
            "grant_type": "refresh_token",
        }

        async with httpx.AsyncClient(timeout=self.request_timeout) as client:
            response = await client.get(url, params=params)
            result = response.json()

            if result.get("code") != 0:
                raise Exception(
                    f"[{self.shop.seller_name}] Token refresh failed: "
                    f"{result.get('message', 'Unknown error')}"
                )

            data = result.get("data", {})
            new_access_token = data.get("access_token", "")
            new_refresh_token = data.get("refresh_token", "")

            expire_in = data.get("access_token_expire_in")
            refresh_expire_in = data.get("refresh_token_expire_in")

            if new_access_token:
                self.shop.access_token = new_access_token
            if new_refresh_token:
                self.shop.refresh_token = new_refresh_token
            if expire_in:
                self.shop.access_token_expire_at = format_expire_at(expire_in)
            if refresh_expire_in:
                self.shop.refresh_token_expire_at = format_expire_at(refresh_expire_in)

            # Persist only this shop's tokens to shops.json
            config.save_shop(self.shop.seller_name)

            return {
                "seller_name": self.shop.seller_name,
                "access_token": new_access_token,
                "refresh_token": new_refresh_token,
                "expire_in": expire_in,
            }
