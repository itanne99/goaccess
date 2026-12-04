"""Config flow and options flow for GoAccess."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import GoAccessApiError, GoAccessAuthError, GoAccessClient, GoAccessConnectionError
from .models import resolve_community_id
from .const import (
    CONF_COMMUNITY_ID,
    CONF_EMAIL,
    CONF_ENABLE_ACCESS_LOGS,
    CONF_ENABLE_COMMUNITY_DATA,
    CONF_HOUSEHOLDS,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    CONF_USER_ID,
    DEFAULT_ENABLE_ACCESS_LOGS,
    DEFAULT_ENABLE_COMMUNITY_DATA,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

CONF_PASSWORD = "password"
CONF_OTP_CODE = "code"


class GoAccessConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle config, reauth, and reconfigure flows for GoAccess."""

    VERSION = 1

    def __init__(self) -> None:
        self._email: str = ""
        self._refresh_token: str = ""
        self._user_id: str = ""
        self._community_id: str = ""
        self._community_name: str = ""
        self._households: list[dict[str, Any]] = []
        self._is_reauth: bool = False
        self._is_reconfigure: bool = False

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose Email/Password or Email One-Time Code login."""
        return self.async_show_menu(
            step_id="user",
            menu_options=["password", "otp_email"],
        )

    async def async_step_password(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Authenticate using email and password."""
        errors: dict[str, str] = {}
        default_email = self._email
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            password = user_input[CONF_PASSWORD]
            default_email = email
            session = aiohttp_client.async_get_clientsession(self.hass)
            client = GoAccessClient(session=session)
            try:
                token = await client.async_login_password(email, password)
                return await self._async_after_login(client, email, token.refresh_token, token.user_id)
            except GoAccessAuthError:
                errors["base"] = "invalid_auth"
            except GoAccessConnectionError as err:
                _LOGGER.warning("GoAccess connection error during login: %s", err)
                errors["base"] = "cannot_connect"
            except GoAccessApiError as err:
                _LOGGER.warning("GoAccess API error during login: %s", err)
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during GoAccess password login")
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="password",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL, default=default_email): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.EMAIL)
                    ),
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_otp_email(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Request a 6-digit one-time sign-in code sent to the user's email."""
        errors: dict[str, str] = {}
        default_email = self._email
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            default_email = email
            session = aiohttp_client.async_get_clientsession(self.hass)
            client = GoAccessClient(session=session)
            try:
                await client.async_send_otp(email)
            except GoAccessAuthError:
                errors["base"] = "otp_send_failed"
            except GoAccessConnectionError as err:
                _LOGGER.warning("GoAccess connection error requesting OTP: %s", err)
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error requesting GoAccess OTP")
                errors["base"] = "unknown"
            else:
                self._email = email
                return await self.async_step_otp_verify()

        return self.async_show_form(
            step_id="otp_email",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL, default=default_email): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.EMAIL)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_otp_verify(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Verify the 6-digit email OTP code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            code = user_input[CONF_OTP_CODE].strip()
            session = aiohttp_client.async_get_clientsession(self.hass)
            client = GoAccessClient(session=session)
            try:
                token = await client.async_verify_otp(self._email, code)
                return await self._async_after_login(
                    client, self._email, token.refresh_token, token.user_id
                )
            except GoAccessAuthError:
                errors["base"] = "invalid_otp"
            except GoAccessConnectionError as err:
                _LOGGER.warning("GoAccess connection error verifying OTP: %s", err)
                errors["base"] = "cannot_connect"
            except GoAccessApiError as err:
                _LOGGER.warning("GoAccess API error verifying OTP: %s", err)
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error verifying GoAccess OTP")
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="otp_verify",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_OTP_CODE): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                }
            ),
            description_placeholders={"email": self._email},
            errors=errors,
        )

    async def _async_after_login(
        self,
        client: GoAccessClient,
        email: str,
        refresh_token: str,
        user_id: str | None,
    ) -> ConfigFlowResult:
        """Load user, resident, community, and households after authentication."""
        user = await client.async_get_user(user_id)
        resolved_uid = str(user.get("id") or user_id or "")

        resident: dict[str, Any] | None = None
        households_map: dict[str, dict[str, Any]] = {}
        if user.get("resident_id") is not None or user.get("community_id") is None:
            try:
                resident = await client.async_get_resident(resolved_uid)
                for hh in resident.get("household_info") or []:
                    if isinstance(hh, dict) and hh.get("id") is not None:
                        households_map[str(hh["id"])] = hh
            except GoAccessApiError as err:
                _LOGGER.debug("Skipping resident lookup during login: %s", err)

        community_id = resolve_community_id(user, resident)
        if not community_id:
            raise GoAccessApiError("No community assigned to this account")

        client.community_id = community_id
        community = await client.async_get_community(community_id)
        community_name = str(community.get("name") or f"GoAccess ({community_id})")

        for hh in user.get("household_info") or []:
            if isinstance(hh, dict) and hh.get("id") is not None:
                households_map.setdefault(str(hh["id"]), hh)

        if user.get("role") == "admin" and not households_map:
            try:
                for hh in await client.async_get_households():
                    if isinstance(hh, dict) and hh.get("id") is not None:
                        households_map[str(hh["id"])] = hh
            except GoAccessApiError:
                pass

        self._email = email
        self._refresh_token = client.refresh_token or refresh_token
        self._user_id = resolved_uid
        self._community_id = community_id
        self._community_name = community_name
        self._households = list(households_map.values())

        unique_id = resolved_uid or email.lower()
        await self.async_set_unique_id(unique_id)

        if self._is_reauth:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(),
                data_updates={
                    CONF_EMAIL: self._email,
                    CONF_REFRESH_TOKEN: self._refresh_token,
                    CONF_USER_ID: self._user_id,
                    CONF_COMMUNITY_ID: self._community_id,
                },
            )

        if self._is_reconfigure:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            if len(self._households) > 1:
                return await self.async_step_households()
            selected = [str(hh["id"]) for hh in self._households]
            return self.async_update_reload_and_abort(
                self._get_reconfigure_entry(),
                data_updates={
                    CONF_EMAIL: self._email,
                    CONF_REFRESH_TOKEN: self._refresh_token,
                    CONF_USER_ID: self._user_id,
                    CONF_COMMUNITY_ID: self._community_id,
                    CONF_HOUSEHOLDS: selected,
                },
            )

        self._abort_if_unique_id_configured()

        if len(self._households) > 1:
            return await self.async_step_households()

        selected = [str(hh["id"]) for hh in self._households]
        return self.async_create_entry(
            title=f"{self._community_name} ({self._email})",
            data={
                CONF_EMAIL: self._email,
                CONF_REFRESH_TOKEN: self._refresh_token,
                CONF_USER_ID: self._user_id,
                CONF_COMMUNITY_ID: self._community_id,
                CONF_HOUSEHOLDS: selected,
            },
        )

    async def async_step_households(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow selecting one or more households when an account has multiple."""
        errors: dict[str, str] = {}
        if user_input is not None:
            selected = [str(x) for x in (user_input.get(CONF_HOUSEHOLDS) or [])]
            if not selected:
                errors["base"] = "no_households_selected"
            elif self._is_reconfigure:
                return self.async_update_reload_and_abort(
                    self._get_reconfigure_entry(),
                    data_updates={
                        CONF_EMAIL: self._email,
                        CONF_REFRESH_TOKEN: self._refresh_token,
                        CONF_USER_ID: self._user_id,
                        CONF_COMMUNITY_ID: self._community_id,
                        CONF_HOUSEHOLDS: selected,
                    },
                )
            else:
                return self.async_create_entry(
                    title=f"{self._community_name} ({self._email})",
                    data={
                        CONF_EMAIL: self._email,
                        CONF_REFRESH_TOKEN: self._refresh_token,
                        CONF_USER_ID: self._user_id,
                        CONF_COMMUNITY_ID: self._community_id,
                        CONF_HOUSEHOLDS: selected,
                    },
                )

        options = [
            SelectOptionDict(
                value=str(hh["id"]),
                label=str(
                    hh.get("address")
                    or (f"Lot {hh['lot_number']}" if hh.get("lot_number") else f"Household {hh['id']}")
                ),
            )
            for hh in self._households
        ]
        default_selected = [opt["value"] for opt in options]
        if self._is_reconfigure:
            existing = self._get_reconfigure_entry().data.get(CONF_HOUSEHOLDS)
            if existing:
                default_selected = [str(x) for x in existing]

        return self.async_show_form(
            step_id="households",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOUSEHOLDS, default=default_selected): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication when tokens expire or are revoked."""
        self._is_reauth = True
        self._email = str(entry_data.get(CONF_EMAIL) or "")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer password or email OTP re-authentication."""
        return self.async_show_menu(
            step_id="reauth_confirm",
            menu_options=["password", "otp_email"],
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration of credentials or selected households."""
        self._is_reconfigure = True
        entry = self._get_reconfigure_entry()
        self._email = str(entry.data.get(CONF_EMAIL) or "")
        return self.async_show_menu(
            step_id="reconfigure",
            menu_options=["password", "otp_email"],
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: Any) -> GoAccessOptionsFlow:
        """Return the options flow handler."""
        return GoAccessOptionsFlow()


class GoAccessOptionsFlow(OptionsFlow):
    """Handle options for GoAccess polling and optional feature groups."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage integration options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        opts = self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SCAN_INTERVAL,
                        default=opts.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_SCAN_INTERVAL,
                            max=MAX_SCAN_INTERVAL,
                            step=5,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="seconds",
                        )
                    ),
                    vol.Required(
                        CONF_ENABLE_ACCESS_LOGS,
                        default=opts.get(
                            CONF_ENABLE_ACCESS_LOGS, DEFAULT_ENABLE_ACCESS_LOGS
                        ),
                    ): BooleanSelector(),
                    vol.Required(
                        CONF_ENABLE_COMMUNITY_DATA,
                        default=opts.get(
                            CONF_ENABLE_COMMUNITY_DATA, DEFAULT_ENABLE_COMMUNITY_DATA
                        ),
                    ): BooleanSelector(),
                }
            ),
        )
