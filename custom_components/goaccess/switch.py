"""Switch entities for GoAccess user guest-arrival notification preferences."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import GoAccessApiError
from .coordinator import GoAccessConfigEntry, GoAccessCoordinator
from .entity import GoAccessHubEntity


@dataclass(frozen=True, slots=True)
class NotificationSwitchDescription:
    """Describes a guest-arrival notification channel switch."""

    channel: str  # "email" | "text" | "push"
    translation_key: str


NOTIFICATION_SWITCHES: tuple[NotificationSwitchDescription, ...] = (
    NotificationSwitchDescription("email", "guest_arrival_email"),
    NotificationSwitchDescription("text", "guest_arrival_sms"),
    NotificationSwitchDescription("push", "guest_arrival_push"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GoAccessConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up GoAccess notification preference switches."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            GoAccessNotificationSwitch(coordinator, desc)
            for desc in NOTIFICATION_SWITCHES
        ]
    )


class GoAccessNotificationSwitch(GoAccessHubEntity, SwitchEntity):
    """Toggle guest arrival notifications (email, SMS, or push) on the user profile."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: GoAccessCoordinator,
        description: NotificationSwitchDescription,
    ) -> None:
        super().__init__(coordinator)
        self._channel = description.channel
        self._attr_translation_key = description.translation_key
        uid = coordinator.data.user.get("id") or coordinator.data.community_id
        self._attr_unique_id = f"goaccess_{uid}_notify_{description.channel}"

    def _guest_notifications(self) -> dict[str, Any]:
        user = self.coordinator.data.user
        settings = user.get("settings")
        if isinstance(settings, dict) and isinstance(
            settings.get("guest_access_notifications"), dict
        ):
            return dict(settings["guest_access_notifications"])
        if isinstance(user.get("guest_access_notifications"), dict):
            return dict(user["guest_access_notifications"])
        return {}

    @property
    def is_on(self) -> bool:
        return bool(self._guest_notifications().get(self._channel, False))

    async def _async_set_channel(self, enabled: bool) -> None:
        user = self.coordinator.data.user
        user_id = user.get("id")
        if not user_id:
            raise HomeAssistantError("GoAccess user ID is unavailable")

        settings = dict(user.get("settings") or {})
        guest_notifs = self._guest_notifications()
        guest_notifs[self._channel] = enabled
        marketplace_notifs = dict(settings.get("marketplace_notifications") or {})

        # Keep email_notifications_enabled consistent with the GoAccess web client
        email_enabled = bool(guest_notifs.get("email")) or bool(
            marketplace_notifs.get("email")
        )
        new_settings = {
            **settings,
            "guest_access_notifications": guest_notifs,
            "email_notifications_enabled": email_enabled,
        }
        try:
            await self.coordinator.client.async_update_user(
                str(user_id),
                {"settings": new_settings},
            )
        except GoAccessApiError as err:
            raise HomeAssistantError(
                f"Failed to update {self._channel} notification setting: {err}"
            ) from err

        user["settings"] = new_settings
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set_channel(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set_channel(False)
