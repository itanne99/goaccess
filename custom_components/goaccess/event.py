"""Event entities for GoAccess household gate and amenity check-in events."""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import ACCESS_EVENT_TYPES
from .coordinator import GoAccessConfigEntry, GoAccessCoordinator
from .entity import GoAccessHouseholdEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GoAccessConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up GoAccess event entities for each household."""
    coordinator = entry.runtime_data
    if coordinator.data.features.get("disable_resident_access_logs"):
        return

    async_add_entities(
        [
            GoAccessEntryEventEntity(coordinator, household_id)
            for household_id in coordinator.data.households
        ]
    )


class GoAccessEntryEventEntity(GoAccessHouseholdEntity, EventEntity):
    """Fires when a new gate or amenity access log arrives for the household."""

    _attr_translation_key = "access_event"
    _attr_event_types = ACCESS_EVENT_TYPES

    def __init__(self, coordinator: GoAccessCoordinator, household_id: str) -> None:
        super().__init__(coordinator, household_id)
        self._attr_unique_id = f"goaccess_{household_id}_access_event"

    @callback
    def _handle_access_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if event_type not in ACCESS_EVENT_TYPES:
            event_type = "access_event"
        self._trigger_event(event_type, payload)
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Subscribe to coordinator access log notifications."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.register_access_log_listener(
                self._household_id,
                self._handle_access_event,
            )
        )
