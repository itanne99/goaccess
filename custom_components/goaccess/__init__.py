"""The GoAccess integration."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    aiohttp_client,
    config_validation as cv,
    device_registry as dr,
)
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.typing import ConfigType

from .api import GoAccessClient
from .const import (
    APP_ORIGIN,
    CONF_COMMUNITY_ID,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
    DOMAIN,
)
from .coordinator import GoAccessConfigEntry, GoAccessCoordinator
from .services import async_register_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.BUTTON,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.EVENT,
    Platform.CALENDAR,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register GoAccess domain services."""
    await async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: GoAccessConfigEntry) -> bool:
    """Set up GoAccess from a config entry."""
    session = aiohttp_client.async_get_clientsession(hass)

    def _on_token_update(new_refresh_token: str) -> None:
        if entry.data.get(CONF_REFRESH_TOKEN) != new_refresh_token:
            hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_REFRESH_TOKEN: new_refresh_token},
            )

    client = GoAccessClient(
        session=session,
        refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
        user_id=entry.data.get(CONF_USER_ID),
        community_id=entry.data.get(CONF_COMMUNITY_ID),
        on_token_update=_on_token_update,
    )
    coordinator = GoAccessCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    # Register the community hub device upfront so household entities can resolve via_device_id.
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"community_{coordinator.data.community_id}")},
        name=coordinator.data.community_name,
        manufacturer="GoAccess",
        model="Community Access Control",
        configuration_url=APP_ORIGIN,
        entry_type=DeviceEntryType.SERVICE,
    )

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: GoAccessConfigEntry) -> None:
    """Reload entry only when options actually change (ignore token-rotation data writes)."""
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is not None:
        current_options = dict(entry.options)
        if current_options == coordinator.last_options:
            return
        coordinator.last_options = current_options
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: GoAccessConfigEntry) -> bool:
    """Unload a GoAccess config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
