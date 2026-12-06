"""Sensor entities for GoAccess households and community hub."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import GoAccessConfigEntry, GoAccessCoordinator
from .entity import GoAccessHouseholdEntity, GoAccessHubEntity
from .models import (
    GoAccessData,
    HouseholdSnapshot,
    extract_access_log_fields,
    sanitize_access_log_summary,
    visitor_public_pass_url,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class HouseholdSensorDescription(SensorEntityDescription):
    """Describes a per-household GoAccess sensor."""

    value_fn: Callable[[HouseholdSnapshot], Any]
    attrs_fn: Callable[[HouseholdSnapshot], dict[str, Any]] | None = None
    feature_check: Callable[[dict[str, Any]], bool] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class HubSensorDescription(SensorEntityDescription):
    """Describes a community-level GoAccess sensor."""

    value_fn: Callable[[GoAccessData], Any]
    attrs_fn: Callable[[GoAccessData], dict[str, Any]] | None = None
    feature_check: Callable[[GoAccessData], bool] | None = None


def _last_access_value(hh: HouseholdSnapshot) -> str | None:
    if not hh.access_logs:
        return None
    latest = hh.access_logs[0]
    fields = extract_access_log_fields(latest)
    person = fields["person"] or fields["company"]
    gate = fields["gate"]
    if person and gate:
        return f"{person} @ {gate}"
    return str(person or gate or latest.get("status") or "Access")


def _last_access_attrs(hh: HouseholdSnapshot) -> dict[str, Any]:
    if not hh.access_logs:
        return {"recent_logs": []}
    return {
        "latest_log": sanitize_access_log_summary(hh.access_logs[0]),
        "recent_logs": [
            sanitize_access_log_summary(row, compact=True)
            for row in hh.access_logs[:10]
        ],
    }


def _active_visitors_attrs(hh: HouseholdSnapshot) -> dict[str, Any]:
    visitors_out: list[dict[str, Any]] = []
    for v in hh.active_visitors[:25]:
        entry: dict[str, Any] = {
            "id": v.get("id"),
            "name": (str(v.get("name") or "").strip() or None),
            "type": v.get("visitor_type_name") or v.get("type"),
            "validity": v.get("validity")
            or ("Temporary" if v.get("end_date") else "Permanent"),
        }
        for opt_key in ("license_plate", "pin", "start_date", "end_date"):
            if v.get(opt_key) is not None:
                entry[opt_key] = v.get(opt_key)
        if v.get("id") is not None:
            entry["pass_url"] = visitor_public_pass_url(v["id"])
        visitors_out.append({k: val for k, val in entry.items() if val is not None})
    return {
        "total_visitors": len(hh.visitors),
        "visitors": visitors_out,
    }


def _unpaid_citations_count(hh: HouseholdSnapshot) -> int:
    count = 0
    for item in hh.payments:
        status = str(item.get("status") or "").lower()
        if status not in {"paid", "dismissed", "void", "resolved"}:
            count += 1
    return count


HOUSEHOLD_SENSORS: tuple[HouseholdSensorDescription, ...] = (
    HouseholdSensorDescription(
        key="active_visitors",
        translation_key="active_visitors",
        native_unit_of_measurement="visitors",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda hh: len(hh.active_visitors),
        attrs_fn=_active_visitors_attrs,
    ),
    HouseholdSensorDescription(
        key="last_access",
        translation_key="last_access",
        value_fn=_last_access_value,
        attrs_fn=_last_access_attrs,
    ),
    HouseholdSensorDescription(
        key="vehicles",
        translation_key="vehicles",
        native_unit_of_measurement="vehicles",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda hh: len(hh.vehicles),
        attrs_fn=lambda hh: {
            "vehicles": [
                {
                    "id": v.get("id"),
                    "plate": v.get("plate") or v.get("license_plate"),
                    "make": v.get("make"),
                    "model": v.get("model"),
                    "color": v.get("color"),
                    "permit": v.get("permit"),
                }
                for v in hh.vehicles[:20]
            ]
        },
    ),
    HouseholdSensorDescription(
        key="household_events",
        translation_key="household_events",
        native_unit_of_measurement="events",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda hh: len([e for e in hh.household_events if not e.get("archive")]),
        attrs_fn=lambda hh: {
            "events": [
                {
                    "id": e.get("id"),
                    "name": e.get("name") or e.get("title"),
                    "start_date": e.get("start_date"),
                    "end_date": e.get("end_date"),
                }
                for e in hh.household_events[:15]
            ]
        },
        feature_check=lambda f: bool(f.get("enable_household_events")),
    ),
    HouseholdSensorDescription(
        key="safelists",
        translation_key="safelists",
        native_unit_of_measurement="entries",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda hh: len(hh.safelists),
        attrs_fn=lambda hh: {
            "safelists": [
                {
                    "id": s.get("id"),
                    "guest_name": s.get("guest_name"),
                    "license_plate": s.get("license_plate"),
                    "date": s.get("date"),
                }
                for s in hh.safelists[:20]
            ]
        },
        feature_check=lambda f: bool(f.get("enable_safelist")),
    ),
    HouseholdSensorDescription(
        key="pets",
        translation_key="pets",
        native_unit_of_measurement="pets",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda hh: len(hh.pets),
        attrs_fn=lambda hh: {
            "pets": [
                {
                    "id": p.get("id"),
                    "name": p.get("name"),
                    "species": p.get("species") or p.get("type"),
                    "breed": p.get("breed"),
                }
                for p in hh.pets[:15]
            ]
        },
        feature_check=lambda f: not f.get("disable_pets"),
    ),
    HouseholdSensorDescription(
        key="unpaid_citations",
        translation_key="unpaid_citations",
        native_unit_of_measurement="citations",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_unpaid_citations_count,
        attrs_fn=lambda hh: {
            "citations": [
                {
                    "id": c.get("id"),
                    "reason": c.get("reason"),
                    "amount": c.get("amount"),
                    "status": c.get("status"),
                    "unread": c.get("unread"),
                }
                for c in hh.payments[:15]
            ]
        },
    ),
    HouseholdSensorDescription(
        key="access_pass",
        translation_key="access_pass",
        value_fn=lambda hh: (
            (hh.access_pass or {}).get("status")
            or ("ready" if hh.access_pass else "not_fetched")
        ),
        attrs_fn=lambda hh: dict(hh.access_pass or {}),
    ),
)


HUB_SENSORS: tuple[HubSensorDescription, ...] = (
    HubSensorDescription(
        key="open_service_requests",
        translation_key="open_service_requests",
        native_unit_of_measurement="requests",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: len(
            [
                r
                for r in d.service_requests
                if str(r.get("status") or "").lower() != "resolved"
            ]
        ),
        attrs_fn=lambda d: {
            "requests": [
                {
                    "id": r.get("id"),
                    "title": r.get("title"),
                    "status": r.get("status"),
                    "location": r.get("location"),
                    "created_at": r.get("created_at"),
                }
                for r in d.service_requests[:15]
            ]
        },
        feature_check=lambda d: bool(d.features.get("enable_service_requests")),
    ),
    HubSensorDescription(
        key="community_posts",
        translation_key="community_posts",
        native_unit_of_measurement="posts",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: len(d.posts),
        attrs_fn=lambda d: {
            "posts": [
                {
                    "id": p.get("id"),
                    "title": p.get("title"),
                    "category": p.get("category"),
                    "created_at": p.get("created_at"),
                }
                for p in d.posts[:15]
            ]
        },
        feature_check=lambda d: bool(d.features.get("enable_community_marketplace")),
    ),
    HubSensorDescription(
        key="amenity_bookings",
        translation_key="amenity_bookings",
        native_unit_of_measurement="bookings",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: len(
            [
                b
                for b in d.amenity_bookings
                if str(b.get("status") or "").lower() not in {"cancelled", "canceled"}
            ]
        ),
        attrs_fn=lambda d: {
            "bookings": [
                {
                    "id": b.get("id"),
                    "amenity": b.get("amenity_name") or (b.get("amenity") or {}).get("name"),
                    "start_time": b.get("start_time") or b.get("start_date"),
                    "end_time": b.get("end_time") or b.get("end_date"),
                    "status": b.get("status"),
                }
                for b in d.amenity_bookings[:15]
            ]
        },
        feature_check=lambda d: bool(
            d.features.get("enable_amenities") or d.features.get("enable_tennis")
        ),
    ),
    HubSensorDescription(
        key="onsite_vehicles",
        translation_key="onsite_vehicles",
        native_unit_of_measurement="vehicles",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: len(d.onsite_vehicles),
        attrs_fn=lambda d: {
            "vehicles": [
                {
                    "plate": v.get("license_plate") or v.get("plate"),
                    "guest_name": v.get("guest_name") or v.get("visitor_name"),
                    "gate_name": v.get("gate_name"),
                    "created_at": v.get("created_at"),
                }
                for v in d.onsite_vehicles[:20]
            ]
        },
        feature_check=lambda d: bool(
            d.is_admin and d.features.get("enable_onsite_tracking")
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GoAccessConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up GoAccess sensor entities."""
    coordinator = entry.runtime_data
    data = coordinator.data
    entities: list[SensorEntity] = []

    for hub_desc in HUB_SENSORS:
        if hub_desc.feature_check is None or hub_desc.feature_check(data):
            entities.append(GoAccessHubSensor(coordinator, hub_desc))

    for household_id in data.households:
        for hh_desc in HOUSEHOLD_SENSORS:
            if hh_desc.feature_check is None or hh_desc.feature_check(data.features):
                entities.append(GoAccessHouseholdSensor(coordinator, household_id, hh_desc))

    async_add_entities(entities)


class GoAccessHouseholdSensor(GoAccessHouseholdEntity, SensorEntity):
    """Per-household GoAccess sensor."""

    entity_description: HouseholdSensorDescription

    def __init__(
        self,
        coordinator: GoAccessCoordinator,
        household_id: str,
        description: HouseholdSensorDescription,
    ) -> None:
        super().__init__(coordinator, household_id)
        self.entity_description = description
        self._attr_unique_id = f"goaccess_{household_id}_{description.key}"

    @property
    def native_value(self) -> Any:
        hh = self.household
        return self.entity_description.value_fn(hh) if hh else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        hh = self.household
        if not hh or not self.entity_description.attrs_fn:
            return None
        return self.entity_description.attrs_fn(hh)


class GoAccessHubSensor(GoAccessHubEntity, SensorEntity):
    """Community-level GoAccess sensor."""

    entity_description: HubSensorDescription

    def __init__(
        self,
        coordinator: GoAccessCoordinator,
        description: HubSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = (
            f"goaccess_{coordinator.data.community_id}_{description.key}"
        )

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if not self.entity_description.attrs_fn:
            return None
        return self.entity_description.attrs_fn(self.coordinator.data)
