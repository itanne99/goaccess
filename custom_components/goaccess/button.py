"""Button entities for GoAccess remote gates, amenities, PDK devices, and sync."""

from __future__ import annotations

from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import GoAccessApiError
from .coordinator import GoAccessConfigEntry, GoAccessCoordinator
from .entity import GoAccessHouseholdEntity, GoAccessHubEntity
from .models import OpenableControl


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GoAccessConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up GoAccess button entities."""
    coordinator = entry.runtime_data
    entities: list[ButtonEntity] = [GoAccessSyncButton(coordinator)]

    for control in coordinator.data.openable_controls.values():
        entities.append(GoAccessOpenControlButton(coordinator, control))

    for household_id in coordinator.data.households:
        entities.append(GoAccessRefreshPassButton(coordinator, household_id))

    async_add_entities(entities)


class GoAccessOpenControlButton(GoAccessHubEntity, ButtonEntity):
    """Button to remotely open a GoAccess gate, amenity, or PDK device."""

    _attr_translation_key = "open_gate"

    def __init__(
        self,
        coordinator: GoAccessCoordinator,
        control: OpenableControl,
    ) -> None:
        super().__init__(coordinator)
        self._control_id = control.control_id
        self._attr_unique_id = (
            f"goaccess_{coordinator.data.community_id}_open_{control.control_id.replace(':', '_')}"
        )
        self._attr_name = f"Open {control.name}"

    @property
    def _control(self) -> OpenableControl | None:
        return self.coordinator.data.openable_controls.get(self._control_id)

    @property
    def available(self) -> bool:
        return super().available and self._control is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        ctrl = self._control
        if not ctrl:
            return {}
        return {
            "control_id": ctrl.control_id,
            "kind": ctrl.kind,
            "target_id": ctrl.target_id,
            "category": ctrl.category,
            "subtitle": ctrl.subtitle,
        }

    async def async_press(self) -> None:
        """Send the open command to GoAccess."""
        ctrl = self._control
        if not ctrl:
            raise HomeAssistantError(f"Control {self._control_id} is not available")
        cid = self.coordinator.data.community_id
        try:
            if ctrl.kind == "2n":
                await self.coordinator.client.async_open_resident_gate(
                    ctrl.target_id,
                    community_id=cid,
                )
            elif ctrl.kind == "amenity":
                await self.coordinator.client.async_open_amenity(
                    ctrl.target_id,
                    community_id=cid,
                )
            elif ctrl.kind == "pdk":
                await self.coordinator.client.async_open_pdk_device(
                    ctrl.pdk_device_id or ctrl.target_id,
                    ctrl.name,
                    community_id=cid,
                )
            else:
                raise HomeAssistantError(f"Unsupported control kind: {ctrl.kind}")
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to open {ctrl.name}: {err}") from err


class GoAccessRefreshPassButton(GoAccessHouseholdEntity, ButtonEntity):
    """Button to refresh/resolve the resident digital QR access pass."""

    _attr_translation_key = "refresh_access_pass"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: GoAccessCoordinator, household_id: str) -> None:
        super().__init__(coordinator, household_id)
        self._attr_unique_id = f"goaccess_{household_id}_refresh_access_pass"

    async def async_press(self) -> None:
        try:
            await self.coordinator.async_refresh_access_pass(self._household_id)
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to refresh resident access pass: {err}") from err


class GoAccessSyncButton(GoAccessHubEntity, ButtonEntity):
    """Button to force an immediate GoAccess coordinator refresh."""

    _attr_translation_key = "sync_now"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: GoAccessCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"goaccess_{coordinator.data.community_id}_sync_now"

    async def async_press(self) -> None:
        await self.coordinator.async_force_full_refresh()
