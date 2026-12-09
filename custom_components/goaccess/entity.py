"""Base entity classes for GoAccess."""

from __future__ import annotations

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import APP_ORIGIN, DOMAIN
from .coordinator import GoAccessCoordinator
from .models import HouseholdSnapshot


class GoAccessHubEntity(CoordinatorEntity[GoAccessCoordinator]):
    """Base entity attached to the GoAccess community hub device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: GoAccessCoordinator) -> None:
        super().__init__(coordinator)
        community_id = coordinator.data.community_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"community_{community_id}")},
            name=coordinator.data.community_name,
            manufacturer="GoAccess",
            model="Community Access Control",
            configuration_url=APP_ORIGIN,
            entry_type=DeviceEntryType.SERVICE,
        )


class GoAccessHouseholdEntity(CoordinatorEntity[GoAccessCoordinator]):
    """Base entity attached to a specific GoAccess household device."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: GoAccessCoordinator,
        household_id: str,
    ) -> None:
        super().__init__(coordinator)
        self._household_id = household_id
        community_id = coordinator.data.community_id
        household = coordinator.data.households.get(household_id)
        hh_name = household.name if household else f"Household {household_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"household_{household_id}")},
            name=hh_name,
            manufacturer="GoAccess",
            model="Resident Household" if not (household and household.is_tenant) else "Tenant Household",
            via_device_id=dr.async_get_device_id_by_identifier(
                coordinator.hass,
                (DOMAIN, f"community_{community_id}"),
                config_entry_id=coordinator.config_entry.entry_id,
            ),
        )

    @property
    def household(self) -> HouseholdSnapshot | None:
        """Return the current HouseholdSnapshot if available."""
        if not self.coordinator.data:
            return None
        return self.coordinator.data.households.get(self._household_id)

    @property
    def available(self) -> bool:
        """Entity is available when coordinator succeeded and household exists."""
        return super().available and self.household is not None
