"""Calendar entity combining GoAccess community events, amenity bookings, and household events."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import GoAccessApiError
from .coordinator import GoAccessConfigEntry, GoAccessCoordinator
from .entity import GoAccessHubEntity
from .models import get_zoneinfo, normalize_calendar_items


def _as_cmp_dt(val: date | datetime, tz: Any) -> datetime:
    if isinstance(val, datetime):
        return val.astimezone(tz) if val.tzinfo else val.replace(tzinfo=tz)
    return datetime(val.year, val.month, val.day, tzinfo=tz)


def _to_calendar_event(item: dict[str, Any]) -> CalendarEvent:
    return CalendarEvent(
        start=item["start"],
        end=item["end"],
        summary=item["summary"],
        description=item.get("description"),
        location=item.get("location"),
        uid=item.get("uid"),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GoAccessConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the GoAccess community & household calendar entity."""
    coordinator = entry.runtime_data
    async_add_entities([GoAccessCalendarEntity(coordinator)])


class GoAccessCalendarEntity(GoAccessHubEntity, CalendarEntity):
    """Calendar entity for community events, amenity bookings, and household events."""

    _attr_translation_key = "community_calendar"

    def __init__(self, coordinator: GoAccessCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"goaccess_{coordinator.data.community_id}_calendar"

    def _collect_household_events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for hh in self.coordinator.data.households.values():
            events.extend(hh.household_events)
        return events

    @property
    def event(self) -> CalendarEvent | None:
        """Return the current or next upcoming event."""
        data = self.coordinator.data
        tz = get_zoneinfo(data.timezone)
        now = datetime.now(tz)
        items = normalize_calendar_items(
            data.calendar_events,
            data.amenity_bookings,
            self._collect_household_events(),
            data.timezone,
        )
        for item in items:
            if _as_cmp_dt(item["end"], tz) > now:
                return _to_calendar_event(item)
        return None

    async def async_get_events(
        self,
        hass: HomeAssistant,
        start_date: datetime,
        end_date: datetime,
    ) -> list[CalendarEvent]:
        """Return calendar events overlapping [start_date, end_date)."""
        data = self.coordinator.data
        tz = get_zoneinfo(data.timezone)

        calendar_events = list(data.calendar_events)
        if data.features.get("enable_calendar") and self.coordinator.enable_community_data:
            # Fetch any months inside the requested window not yet cached
            cur = start_date.astimezone(tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            limit_end = end_date.astimezone(tz)
            months: list[str] = []
            while cur <= limit_end and len(months) < 6:
                months.append(cur.strftime("%Y-%m"))
                cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)

            seen_ids = {
                str(ev.get("id") or f"{ev.get('title')}:{ev.get('start_date')}")
                for ev in calendar_events
            }
            for month in months:
                try:
                    fetched = await self.coordinator.client.async_get_calendar_events(month)
                except GoAccessApiError:
                    continue
                for ev in fetched:
                    if not isinstance(ev, dict):
                        continue
                    eid = str(ev.get("id") or f"{ev.get('title')}:{ev.get('start_date')}")
                    if eid not in seen_ids:
                        seen_ids.add(eid)
                        calendar_events.append(ev)

        items = normalize_calendar_items(
            calendar_events,
            data.amenity_bookings,
            self._collect_household_events(),
            data.timezone,
        )

        s_bound = _as_cmp_dt(start_date, tz)
        e_bound = _as_cmp_dt(end_date, tz)
        result: list[CalendarEvent] = []
        for item in items:
            item_start = _as_cmp_dt(item["start"], tz)
            item_end = _as_cmp_dt(item["end"], tz)
            if item_end > s_bound and item_start < e_bound:
                result.append(_to_calendar_event(item))
        return result
