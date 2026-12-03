"""Binary sensor entities for GoAccess."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import GoAccessConfigEntry, GoAccessCoordinator
from .entity import GoAccessHouseholdEntity, GoAccessHubEntity
from .models import has_unread_payment_notifications, is_homewatch_active


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GoAccessConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up GoAccess binary sensors."""
    coordinator = entry.runtime_data
    entities: list[BinarySensorEntity] = [GoAccessIntercomEligibleBinarySensor(coordinator)]
    features = coordinator.data.features

    for household_id in coordinator.data.households:
        if not features.get("disable_resident_out_of_town"):
            entities.append(GoAccessHomewatchBinarySensor(coordinator, household_id))
        entities.append(GoAccessUnreadPaymentsBinarySensor(coordinator, household_id))

    async_add_entities(entities)


class GoAccessHomewatchBinarySensor(GoAccessHouseholdEntity, BinarySensorEntity):
    """Indicates whether an active homewatch (out-of-town) notice covers today."""

    _attr_translation_key = "homewatch_active"

    def __init__(self, coordinator: GoAccessCoordinator, household_id: str) -> None:
        super().__init__(coordinator, household_id)
        self._attr_unique_id = f"goaccess_{household_id}_homewatch_active"

    @property
    def is_on(self) -> bool:
        hh = self.household
        if not hh:
            return False
        return is_homewatch_active(hh.homewatch, self.coordinator.data.timezone)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        hh = self.household
        if not hh:
            return {}
        return {
            "notices": [
                {
                    "id": item.get("id"),
                    "start_date": item.get("start_date"),
                    "end_date": item.get("end_date"),
                    "notes": item.get("notes"),
                    "archive": item.get("archive"),
                }
                for item in hh.homewatch[:10]
            ]
        }


class GoAccessUnreadPaymentsBinarySensor(GoAccessHouseholdEntity, BinarySensorEntity):
    """Indicates whether there are unread citation/payment notices."""

    _attr_translation_key = "unread_payments"

    def __init__(self, coordinator: GoAccessCoordinator, household_id: str) -> None:
        super().__init__(coordinator, household_id)
        self._attr_unique_id = f"goaccess_{household_id}_unread_payments"

    @property
    def is_on(self) -> bool:
        hh = self.household
        return has_unread_payment_notifications(hh.payments) if hh else False


class GoAccessIntercomEligibleBinarySensor(GoAccessHubEntity, BinarySensorEntity):
    """Indicates whether SignalWire intercom calling is enabled for this user."""

    _attr_translation_key = "intercom_eligible"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: GoAccessCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"goaccess_{coordinator.data.community_id}_intercom_eligible"

    @property
    def is_on(self) -> bool:
        return self.coordinator.data.intercom_eligible
