"""Async REST and Supabase Auth client for GoAccess."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import time
from typing import Any
from urllib.parse import urlencode
import uuid

import aiohttp

from .const import (
    ACCESS_LOG_PAGE_LIMIT,
    BACKEND_URL,
    REQUEST_TIMEOUT_SECONDS,
    SUPABASE_PUBLISHABLE_KEY,
    SUPABASE_URL,
)


class GoAccessApiError(Exception):
    """Base error for GoAccess API failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class GoAccessAuthError(GoAccessApiError):
    """Raised on authentication or token refresh failure."""


class GoAccessConnectionError(GoAccessApiError):
    """Raised on network, timeout, or 5xx errors."""


class GoAccessPermissionError(GoAccessApiError):
    """Raised when the user lacks permission for an endpoint (403)."""


class GoAccessNotFoundError(GoAccessApiError):
    """Raised when an endpoint or resource returns 404."""


@dataclass(slots=True)
class GoAccessToken:
    """Supabase OAuth/JWT token bundle."""

    access_token: str
    refresh_token: str
    expires_at: float
    user_id: str | None = None
    email: str | None = None


class GoAccessClient:
    """Async client for GoAccess Supabase Auth and REST backend."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        refresh_token: str | None = None,
        access_token: str | None = None,
        expires_at: float = 0.0,
        user_id: str | None = None,
        community_id: str | None = None,
        on_token_update: Callable[[str], None] | None = None,
        supabase_url: str = SUPABASE_URL,
        supabase_key: str = SUPABASE_PUBLISHABLE_KEY,
        backend_url: str = BACKEND_URL,
    ) -> None:
        self._session = session
        self._refresh_token = refresh_token
        self._access_token = access_token
        self._expires_at = expires_at
        self._user_id = user_id
        self._community_id = community_id
        self._on_token_update = on_token_update
        self._supabase_url = supabase_url.rstrip("/")
        self._supabase_key = supabase_key
        self._backend_url = backend_url.rstrip("/")
        self._refresh_lock = asyncio.Lock()
        self._retry_delay = 1.5

    @property
    def user_id(self) -> str | None:
        """Return the authenticated Supabase user UUID if known."""
        return self._user_id

    @property
    def community_id(self) -> str | None:
        """Return the active community ID used on backend calls."""
        return self._community_id

    @community_id.setter
    def community_id(self, value: str | None) -> None:
        self._community_id = str(value) if value is not None else None

    @property
    def refresh_token(self) -> str | None:
        """Return the latest refresh token."""
        return self._refresh_token

    def _apply_token_payload(self, data: dict[str, Any]) -> GoAccessToken:
        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token") or self._refresh_token
        if not access_token or not refresh_token:
            raise GoAccessAuthError("Authentication response missing access or refresh token")

        expires_at_raw = data.get("expires_at")
        expires_in_raw = data.get("expires_in")
        if expires_at_raw is not None:
            expires_at = float(expires_at_raw)
        elif expires_in_raw is not None:
            expires_at = time.time() + float(expires_in_raw)
        else:
            expires_at = time.time() + 3600

        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        user_id = user.get("id") or self._user_id
        email = user.get("email")

        self._access_token = str(access_token)
        self._refresh_token = str(refresh_token)
        self._expires_at = expires_at
        if user_id:
            self._user_id = str(user_id)

        if self._on_token_update and self._refresh_token:
            self._on_token_update(self._refresh_token)

        return GoAccessToken(
            access_token=self._access_token,
            refresh_token=self._refresh_token,
            expires_at=self._expires_at,
            user_id=self._user_id,
            email=email,
        )

    async def _auth_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        retry_on_transient: bool = False,
    ) -> dict[str, Any]:
        url = f"{self._supabase_url}/{path.lstrip('/')}"
        if params:
            url = f"{url}?{urlencode(params)}"
        headers = {
            "apikey": self._supabase_key,
            "Authorization": f"Bearer {self._supabase_key}",
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
        try:
            async with self._session.request(
                method,
                url,
                headers=headers,
                json=json_body,
                timeout=timeout,
            ) as resp:
                data = await resp.json(content_type=None)
                if not isinstance(data, dict):
                    data = {}
                if resp.status >= 500:
                    if retry_on_transient:
                        if self._retry_delay > 0:
                            await asyncio.sleep(self._retry_delay)
                        return await self._auth_request(
                            method,
                            path,
                            json_body=json_body,
                            params=params,
                            retry_on_transient=False,
                        )
                    raise GoAccessConnectionError(
                        f"Supabase auth server error ({resp.status})",
                        status=resp.status,
                    )
                if resp.status >= 400:
                    msg = (
                        data.get("error_description")
                        or data.get("msg")
                        or data.get("message")
                        or data.get("error")
                        or f"Auth request failed ({resp.status})"
                    )
                    raise GoAccessAuthError(
                        str(msg),
                        code=data.get("error_code") or data.get("error"),
                        status=resp.status,
                    )
                return data
        except (aiohttp.ClientError, TimeoutError) as err:
            if retry_on_transient:
                if self._retry_delay > 0:
                    await asyncio.sleep(self._retry_delay)
                return await self._auth_request(
                    method,
                    path,
                    json_body=json_body,
                    params=params,
                    retry_on_transient=False,
                )
            raise GoAccessConnectionError(f"Network error contacting GoAccess auth: {err}") from err

    async def async_login_password(self, email: str, password: str) -> GoAccessToken:
        """Sign in with email and password via Supabase Auth."""
        data = await self._auth_request(
            "POST",
            "auth/v1/token",
            params={"grant_type": "password"},
            json_body={"email": email.strip(), "password": password},
        )
        return self._apply_token_payload(data)

    async def async_send_otp(self, email: str) -> None:
        """Send a 6-digit email OTP sign-in code (without creating new users)."""
        await self._auth_request(
            "POST",
            "auth/v1/otp",
            json_body={"email": email.strip(), "create_user": False},
        )

    async def async_verify_otp(self, email: str, token: str) -> GoAccessToken:
        """Verify an email OTP code and obtain a Supabase session."""
        data = await self._auth_request(
            "POST",
            "auth/v1/verify",
            json_body={
                "email": email.strip(),
                "token": token.strip(),
                "type": "email",
            },
        )
        return self._apply_token_payload(data)

    async def async_refresh_session(self, *, force: bool = False) -> GoAccessToken:
        """Refresh the access token using the stored refresh token under a lock."""
        async with self._refresh_lock:
            if (
                not force
                and self._access_token
                and time.time() < (self._expires_at - 60)
            ):
                return GoAccessToken(
                    access_token=self._access_token,
                    refresh_token=self._refresh_token or "",
                    expires_at=self._expires_at,
                    user_id=self._user_id,
                )
            if not self._refresh_token:
                raise GoAccessAuthError("No refresh token available")

            data = await self._auth_request(
                "POST",
                "auth/v1/token",
                params={"grant_type": "refresh_token"},
                json_body={"refresh_token": self._refresh_token},
                retry_on_transient=True,
            )
            return self._apply_token_payload(data)

    async def _ensure_access_token(self) -> str:
        if not self._access_token or time.time() >= (self._expires_at - 60):
            await self.async_refresh_session(force=False)
        if not self._access_token:
            raise GoAccessAuthError("Unable to obtain access token")
        return self._access_token

    @staticmethod
    def _extract_error(body: Any, status: int) -> tuple[str, str]:
        if isinstance(body, dict):
            err_obj = body.get("error") if isinstance(body.get("error"), dict) else {}
            code = str(
                body.get("code")
                or err_obj.get("code")
                or f"http/{status}"
            )
            message = str(
                body.get("message")
                or (body.get("error") if isinstance(body.get("error"), str) else None)
                or err_obj.get("message")
                or f"Request failed ({status})"
            )
            return code, message
        return f"http/{status}", f"Request failed ({status})"

    @staticmethod
    def _unwrap_inner(payload: Any) -> Any:
        """Unwrap an inner Supabase `{data, error}` envelope if present."""
        if isinstance(payload, dict):
            if payload.get("error"):
                err_val = payload["error"]
                if isinstance(err_val, dict):
                    raise GoAccessApiError(
                        str(err_val.get("message") or err_val),
                        code=str(err_val.get("code") or "supabase/error"),
                    )
                raise GoAccessApiError(str(err_val))
            if "data" in payload and set(payload.keys()) <= {
                "data",
                "error",
                "count",
                "status",
                "statusText",
            }:
                return payload["data"]
        return payload

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        community_id: str | None = None,
        unwrap_data: bool = True,
        unwrap_inner: bool = True,
        retry_on_auth: bool = True,
        retry_on_transient: bool = True,
    ) -> Any:
        token = await self._ensure_access_token()
        clean_path = path.lstrip("/")
        query: dict[str, Any] = {
            k: v for k, v in (params or {}).items() if v is not None
        }
        cid = community_id or self._community_id
        if cid and "community_id" not in query and "community_id=" not in clean_path:
            query["community_id"] = str(cid)

        url = f"{self._backend_url}/{clean_path}"
        if query:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{urlencode(query)}"

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)

        try:
            async with self._session.request(
                method,
                url,
                headers=headers,
                json=json_body if method != "GET" else None,
                timeout=timeout,
            ) as resp:
                try:
                    body = await resp.json(content_type=None)
                except Exception as err:
                    if resp.status >= 500:
                        raise GoAccessConnectionError(
                            f"Server error ({resp.status})",
                            status=resp.status,
                        ) from err
                    raise GoAccessApiError(
                        f"Server returned non-JSON response ({resp.status})",
                        code="network/bad-response",
                        status=resp.status,
                    ) from err

                is_app_error = isinstance(body, dict) and body.get("status") == "error"
                if not resp.ok or is_app_error:
                    code, message = self._extract_error(body, resp.status)
                    if resp.status == 401 or code == "auth/invalid-user-token":
                        if retry_on_auth and self._refresh_token:
                            await self.async_refresh_session(force=True)
                            return await self._request(
                                method,
                                path,
                                json_body=json_body,
                                params=params,
                                community_id=community_id,
                                unwrap_data=unwrap_data,
                                unwrap_inner=unwrap_inner,
                                retry_on_auth=False,
                            )
                        raise GoAccessAuthError(message, code=code, status=resp.status)
                    if resp.status == 403:
                        raise GoAccessPermissionError(message, code=code, status=resp.status)
                    if resp.status == 404:
                        raise GoAccessNotFoundError(message, code=code, status=resp.status)
                    if resp.status >= 500:
                        if method == "GET" and retry_on_transient:
                            if self._retry_delay > 0:
                                await asyncio.sleep(self._retry_delay)
                            return await self._request(
                                method,
                                path,
                                json_body=json_body,
                                params=params,
                                community_id=community_id,
                                unwrap_data=unwrap_data,
                                unwrap_inner=unwrap_inner,
                                retry_on_auth=retry_on_auth,
                                retry_on_transient=False,
                            )
                        raise GoAccessConnectionError(message, code=code, status=resp.status)
                    raise GoAccessApiError(message, code=code, status=resp.status)

                if unwrap_data and isinstance(body, dict):
                    if body.get("error"):
                        code, message = self._extract_error(body, resp.status)
                        raise GoAccessApiError(message, code=code, status=resp.status)
                    result = body["data"] if "data" in body else body
                    return self._unwrap_inner(result) if unwrap_inner else result
                return body
        except (aiohttp.ClientError, TimeoutError) as err:
            if method == "GET" and retry_on_transient:
                if self._retry_delay > 0:
                    await asyncio.sleep(self._retry_delay)
                return await self._request(
                    method,
                    path,
                    json_body=json_body,
                    params=params,
                    community_id=community_id,
                    unwrap_data=unwrap_data,
                    unwrap_inner=unwrap_inner,
                    retry_on_auth=retry_on_auth,
                    retry_on_transient=False,
                )
            raise GoAccessConnectionError(f"Network error contacting GoAccess: {err}") from err

    # ------------------------------------------------------------------
    # Identity, Community, Households, and Directory
    # ------------------------------------------------------------------

    async def async_get_user(self, user_id: str | None = None) -> dict[str, Any]:
        """Fetch user profile, role, permissions, and settings."""
        uid = user_id or self._user_id
        if not uid:
            raise GoAccessAuthError("User ID is required")
        data = await self._request("GET", f"api/v1/users/{uid}")
        if isinstance(data, dict) and data.get("community_id") and not self._community_id:
            self._community_id = str(data["community_id"])
        return data if isinstance(data, dict) else {}

    async def async_update_user(self, user_id: str, payload: dict[str, Any]) -> Any:
        """Update user profile or notification settings."""
        return await self._request("PUT", f"api/v1/users/{user_id}", json_body=payload)

    async def async_get_resident(self, user_id: str | None = None) -> dict[str, Any]:
        """Fetch resident record including household_info, vehicles, fobs, visitors."""
        uid = user_id or self._user_id
        if not uid:
            raise GoAccessAuthError("User ID is required")
        data = await self._request("GET", f"api/v1/residents/{uid}")
        return data if isinstance(data, dict) else {}

    async def async_get_community(self, community_id: str | None = None) -> dict[str, Any]:
        """Fetch community settings, amenities, and feature flags."""
        cid = community_id or self._community_id
        if not cid:
            raise GoAccessApiError("Community ID is required")
        data = await self._request("GET", f"api/v1/communities/{cid}", community_id=cid)
        return data if isinstance(data, dict) else {}

    async def async_get_household(self, household_id: str) -> dict[str, Any]:
        """Fetch full household detail."""
        data = await self._request("GET", f"api/v1/households/{household_id}")
        return data if isinstance(data, dict) else {}

    async def async_update_household(self, household_id: str, payload: dict[str, Any]) -> Any:
        """Update household metadata."""
        return await self._request("PUT", f"api/v1/households/{household_id}", json_body=payload)

    async def async_get_households(self) -> list[dict[str, Any]]:
        """Fetch community households list (admin)."""
        data = await self._request("GET", "api/v1/households")
        return data if isinstance(data, list) else []

    async def async_get_visitor_types(self, community_id: str | None = None) -> list[dict[str, Any]]:
        """Fetch configured visitor types for the community."""
        cid = community_id or self._community_id
        data = await self._request(
            "GET",
            "api/v1/visitor-types",
            params={"community_id": cid},
            community_id=cid,
        )
        return data if isinstance(data, list) else []

    async def async_get_access_groups(self) -> list[dict[str, Any]]:
        """Fetch access groups and device rules."""
        data = await self._request("GET", "api/v1/access-groups")
        return data if isinstance(data, list) else []

    async def async_get_access_group_devices(self) -> list[dict[str, Any]]:
        """Fetch PDK/Alta devices mapped to access groups."""
        data = await self._request("GET", "api/v1/access-groups-devices")
        return data if isinstance(data, list) else []

    async def async_get_gates(self, community_id: str | None = None) -> list[dict[str, Any]]:
        """Fetch community gates."""
        cid = community_id or self._community_id
        data = await self._request(
            "GET",
            "api/v1/gates",
            params={"community_id": cid},
            community_id=cid,
        )
        return data if isinstance(data, list) else []

    async def async_get_resident_directory(self, community_id: str | None = None) -> list[dict[str, Any]]:
        """Fetch community resident directory."""
        cid = community_id or self._community_id
        data = await self._request(
            "GET",
            "api/v1/residents",
            params={"community_id": cid},
            community_id=cid,
        )
        return data if isinstance(data, list) else []

    # ------------------------------------------------------------------
    # Remote Gate / Amenity / PDK / Intercom Control
    # ------------------------------------------------------------------

    async def async_get_resident_gates(self, community_id: str | None = None) -> list[dict[str, Any]]:
        """Fetch remotely openable 2N/resident gates."""
        cid = community_id or self._community_id
        data = await self._request(
            "GET",
            "api/v1/resident/gates",
            params={"community_id": cid},
            community_id=cid,
        )
        return data if isinstance(data, list) else []

    async def async_open_resident_gate(
        self,
        gate_id: str,
        *,
        community_id: str | None = None,
        request_id: str | None = None,
    ) -> Any:
        """Open a 2N / resident gate."""
        cid = community_id or self._community_id
        return await self._request(
            "POST",
            f"api/v1/resident/gates/{gate_id}/open",
            params={"community_id": cid},
            community_id=cid,
            json_body={"request_id": request_id or str(uuid.uuid4())},
            unwrap_data=False,
        )

    async def async_open_amenity(
        self,
        amenity_id: str,
        *,
        community_id: str | None = None,
    ) -> Any:
        """Trigger opening a community amenity access point."""
        cid = community_id or self._community_id
        return await self._request(
            "POST",
            "api/v1/access_logs",
            json_body={"amenity_id": amenity_id, "community_id": cid},
            community_id=cid,
            unwrap_data=False,
        )

    async def async_open_pdk_device(
        self,
        pdk_device_id: str,
        device_name: str,
        *,
        community_id: str | None = None,
    ) -> Any:
        """Trigger opening a PDK device."""
        cid = community_id or self._community_id
        return await self._request(
            "POST",
            "api/v1/access_logs",
            json_body={
                "device_id": pdk_device_id,
                "device_name": device_name,
                "gate_name": device_name,
                "community_id": cid,
            },
            community_id=cid,
            unwrap_data=False,
        )

    async def async_get_intercom_eligibility(self) -> dict[str, Any]:
        """Check whether SignalWire video/audio intercom is enabled for this account."""
        data = await self._request("GET", "api/v1/signalwire/intercom/eligibility")
        return data if isinstance(data, dict) else {}

    async def async_open_intercom_gate(self, caller_sip_user: str, call_id: str) -> Any:
        """Open gate associated with an active SignalWire intercom call."""
        return await self._request(
            "POST",
            "api/v1/signalwire/intercom/open-gate",
            json_body={"caller_sip_user": caller_sip_user, "call_id": call_id},
            unwrap_data=False,
        )

    # ------------------------------------------------------------------
    # Visitors & Passes
    # ------------------------------------------------------------------

    async def async_get_visitors(self) -> list[dict[str, Any]]:
        """Fetch visitors list."""
        data = await self._request("GET", "api/v1/visitors")
        return data if isinstance(data, list) else []

    async def async_get_visitor(self, visitor_id: str) -> dict[str, Any]:
        """Fetch single visitor details."""
        data = await self._request("GET", f"api/v1/visitors/{visitor_id}")
        return data if isinstance(data, dict) else {}

    async def async_get_visitor_public(self, visitor_id: str) -> dict[str, Any]:
        """Fetch public pass metadata for a visitor."""
        data = await self._request("GET", f"api/v1/visitors/{visitor_id}/public")
        return data if isinstance(data, dict) else {}

    async def async_get_visitor_access_logs(self, visitor_id: str) -> list[dict[str, Any]]:
        """Fetch access logs for a visitor."""
        data = await self._request("GET", f"api/v1/visitors/{visitor_id}/access-logs")
        return data if isinstance(data, list) else []

    async def async_create_visitor(self, payload: dict[str, Any]) -> Any:
        """Create a new guest/visitor pass."""
        return await self._request("POST", "api/v1/visitors", json_body=payload)

    async def async_update_visitor(self, visitor_id: str, payload: dict[str, Any]) -> Any:
        """Update an existing visitor pass."""
        return await self._request(
            "PUT",
            f"api/v1/visitors/{visitor_id}?return=minimal",
            json_body=payload,
            unwrap_data=False,
        )

    async def async_archive_visitor(self, visitor_id: str) -> Any:
        """Archive (revoke) a visitor pass."""
        return await self.async_update_visitor(visitor_id, {"archive": True})

    async def async_get_banned_visitors(self) -> list[dict[str, Any]]:
        """Fetch banned visitors list."""
        data = await self._request("GET", "api/v1/visitors/banned")
        return data if isinstance(data, list) else []

    # ------------------------------------------------------------------
    # Access Logs & Digital Pass
    # ------------------------------------------------------------------

    async def async_get_household_access_logs(
        self,
        household_id: str,
        *,
        page: int = 1,
        limit: int = ACCESS_LOG_PAGE_LIMIT,
        resident_endpoint: bool = False,
    ) -> dict[str, Any]:
        """Fetch paginated household access logs."""
        suffix = "/resident" if resident_endpoint else ""
        params: dict[str, Any] = {"page": page, "limit": limit}
        if not resident_endpoint:
            params["include_total"] = "1"
        data = await self._request(
            "GET",
            f"api/v1/access_logs/household/{household_id}{suffix}",
            params=params,
            unwrap_data=True,
            unwrap_inner=False,
        )
        return data if isinstance(data, dict) else {"data": []}

    async def async_get_resident_access_pass(
        self,
        household_id: str,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """Generate or resolve the resident's digital QR access pass."""
        payload: dict[str, Any] = {"householdId": household_id}
        if user_id:
            payload["userId"] = user_id
        data = await self._request(
            "POST",
            "api/v1/resident/access-pass",
            json_body=payload,
            unwrap_data=False,
        )
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            return data["data"]
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------------
    # Household Events, Vehicles, Pets, Homewatch, Safelists
    # ------------------------------------------------------------------

    async def async_get_household_events(self) -> list[dict[str, Any]]:
        """Fetch household events."""
        data = await self._request("GET", "api/v1/household-events")
        return data if isinstance(data, list) else []

    async def async_create_household_event(self, payload: dict[str, Any]) -> Any:
        """Create a household event."""
        return await self._request("POST", "api/v1/household-events", json_body=payload)

    async def async_update_household_event(self, event_id: str, payload: dict[str, Any]) -> Any:
        """Update a household event."""
        return await self._request("PUT", f"api/v1/household-events/{event_id}", json_body=payload)

    async def async_upload_event_visitors(self, event_id: str, visitors: list[dict[str, Any]]) -> Any:
        """Bulk upload guests to a household event."""
        return await self._request(
            "POST",
            f"api/v1/household-events/{event_id}/upload-visitors",
            json_body={"visitors": visitors},
        )

    async def async_create_vehicle(
        self,
        community_id: str,
        household_id: str,
        payload: dict[str, Any],
    ) -> Any:
        """Register a vehicle on a household."""
        body = {"community_id": community_id, "household_id": household_id, **payload}
        return await self._request("POST", "api/v1/vehicles", json_body=body)

    async def async_update_vehicle(self, vehicle_id: str, payload: dict[str, Any]) -> Any:
        """Update an existing vehicle."""
        return await self._request("PUT", f"api/v1/vehicles/{vehicle_id}", json_body=payload)

    async def async_create_pet(self, household_id: str, payload: dict[str, Any]) -> Any:
        """Add a pet to a household."""
        body = {"household_id": household_id, **payload}
        return await self._request("POST", "api/v1/pets", json_body=body)

    async def async_update_pet(self, pet_id: str, payload: dict[str, Any]) -> Any:
        """Update an existing pet."""
        return await self._request("PUT", f"api/v1/pets/{pet_id}", json_body=payload)

    async def async_get_homewatch(self) -> list[dict[str, Any]]:
        """Fetch homewatch (out-of-town) records."""
        data = await self._request("GET", "api/v1/homewatch")
        return data if isinstance(data, list) else []

    async def async_create_homewatch(
        self,
        community_id: str,
        household_id: str,
        payload: dict[str, Any],
    ) -> Any:
        """Create a homewatch / out-of-town notice."""
        body = {"household_id": household_id, "community_id": community_id, **payload}
        return await self._request("POST", "api/v1/homewatch", json_body=body)

    async def async_update_homewatch(self, homewatch_id: str, payload: dict[str, Any]) -> Any:
        """Update a homewatch notice."""
        return await self._request("PUT", f"api/v1/homewatch/{homewatch_id}", json_body=payload)

    async def async_get_household_safelists(self, household_id: str) -> list[dict[str, Any]]:
        """Fetch safelist entries for a household."""
        data = await self._request("GET", f"api/v1/safelists/{household_id}")
        return data if isinstance(data, list) else []

    async def async_create_safelist(self, payload: dict[str, Any]) -> Any:
        """Create a safelist entry."""
        return await self._request("POST", "api/v1/safelists", json_body=payload)

    async def async_update_safelist(self, safelist_id: str, payload: dict[str, Any]) -> Any:
        """Update a safelist entry."""
        return await self._request("PUT", f"api/v1/safelists/{safelist_id}", json_body=payload)

    # ------------------------------------------------------------------
    # Community Features: Bookings, Calendar, Service Requests, Posts, Payments
    # ------------------------------------------------------------------

    async def async_get_amenity_bookings(
        self,
        *,
        page: int = 1,
        limit: int = 100,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch amenity bookings."""
        params: dict[str, Any] = {"page": page, "limit": limit}
        if category:
            params["category"] = category
        data = await self._request("GET", "api/v1/amenities/bookings", params=params)
        if isinstance(data, dict) and isinstance(data.get("bookings"), list):
            return data["bookings"]
        return data if isinstance(data, list) else []

    async def async_create_amenity_booking(self, payload: dict[str, Any]) -> Any:
        """Create an amenity booking."""
        return await self._request("POST", "api/v1/amenities/bookings", json_body=payload)

    async def async_update_amenity_booking(self, booking_id: str, payload: dict[str, Any]) -> Any:
        """Update or cancel an amenity booking."""
        return await self._request("PUT", f"api/v1/amenities/bookings/{booking_id}", json_body=payload)

    async def async_get_calendar_events(self, month: str) -> list[dict[str, Any]]:
        """Fetch community calendar events for YYYY-MM."""
        data = await self._request("GET", f"api/v1/calendar_events/{month}")
        return data if isinstance(data, list) else []

    async def async_create_calendar_event(self, payload: dict[str, Any]) -> Any:
        """Create a community calendar event."""
        return await self._request("POST", "api/v1/calendar_events", json_body=payload)

    async def async_delete_calendar_event(self, event_id: str) -> Any:
        """Delete a community calendar event."""
        return await self._request("DELETE", f"api/v1/calendar_events/{event_id}")

    async def async_get_service_requests(
        self,
        *,
        community_id: str | None = None,
        page: int = 1,
        page_size: int = 50,
        status: str = "all",
        search: str = "",
    ) -> list[dict[str, Any]]:
        """Fetch resident service requests."""
        cid = community_id or self._community_id
        params = {
            "page": page,
            "page_size": page_size,
            "status": status,
            "search": search,
            "community_id": cid,
        }
        body = await self._request(
            "GET",
            "api/v1/service-requests",
            params=params,
            community_id=cid,
            unwrap_data=True,
            unwrap_inner=False,
        )
        if isinstance(body, dict):
            if isinstance(body.get("requests"), list):
                return body["requests"]
            if isinstance(body.get("data"), dict) and isinstance(body["data"].get("requests"), list):
                return body["data"]["requests"]
            if isinstance(body.get("data"), list):
                return body["data"]
        return body if isinstance(body, list) else []

    async def async_create_service_request(self, payload: dict[str, Any]) -> Any:
        """Submit a maintenance/service request."""
        return await self._request("POST", "api/v1/service-requests", json_body=payload)

    async def async_get_posts(self, community_id: str | None = None) -> list[dict[str, Any]]:
        """Fetch community marketplace/bulletin posts."""
        cid = community_id or self._community_id
        data = await self._request(
            "GET",
            "api/v1/posts",
            params={"community_id": cid},
            community_id=cid,
        )
        return data if isinstance(data, list) else []

    async def async_create_post(self, payload: dict[str, Any]) -> Any:
        """Create a community post."""
        return await self._request("POST", "api/v1/posts", json_body=payload)

    async def async_get_resident_payments(self, household_id: str | None = None) -> list[dict[str, Any]]:
        """Fetch resident citations/payments."""
        params = {"household_id": household_id} if household_id else None
        data = await self._request("GET", "api/v1/resident/payments", params=params)
        return data if isinstance(data, list) else []

    async def async_mark_payment_read(
        self,
        citation_id: str,
        hearing_notice_version: int | None = None,
    ) -> Any:
        """Mark a resident payment/citation notice as read."""
        body: dict[str, Any] = {}
        if hearing_notice_version is not None:
            body["hearingNoticeVersion"] = hearing_notice_version
        return await self._request(
            "POST",
            f"api/v1/resident/payments/{citation_id}/read",
            json_body=body,
        )

    async def async_get_onsite_vehicles(
        self,
        *,
        household_id: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> list[dict[str, Any]]:
        """Fetch currently onsite vehicles."""
        params: dict[str, Any] = {"page": page, "pageSize": page_size}
        if household_id:
            params["household_id"] = household_id
        body = await self._request(
            "GET",
            "api/v1/onsite-vehicles",
            params=params,
            unwrap_data=True,
            unwrap_inner=False,
        )
        if isinstance(body, dict):
            if isinstance(body.get("data"), list):
                return body["data"]
            if isinstance(body.get("rows"), list):
                return body["rows"]
        return body if isinstance(body, list) else []
